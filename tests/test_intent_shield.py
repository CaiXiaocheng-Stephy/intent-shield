"""Intent Shield 引擎回归测试。

重点覆盖三件容易出错、且直接对应用户关心的规则：
1. 付款必须显式携带授权编号，系统不自动选择「最新授权」。
2. 同一 request_id 的幂等语义：同参数返回原始结论（暂停仍是暂停），
   不同参数判编号冲突。
3. 暂停（PAUSE）不扣款、不占预算，且只能收尾为 CLOSED 或 SUPERSEDED。

运行：python -m unittest discover -s tests -v
风险评分在这些原始断言中固定为低风险；高风险和时段评分另由 test_api.py 验证。
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from intent_shield import (
    CLOSED,
    NOT_RECORDED,
    PASS,
    PAUSE,
    REJECT,
    REJECTED,
    SETTLED,
    SUPERSEDED,
    Ledger,
    request_fingerprint,
)


class IntentShieldTest(unittest.TestCase):
    """每个用例都用独立的内存账本，避免相互污染。"""

    def setUp(self) -> None:
        risk_patch = patch("intent_shield.risk_score", return_value=0)
        risk_patch.start()
        self.addCleanup(risk_patch.stop)
        self.ledger = Ledger(":memory:")
        self.addCleanup(self.ledger.close)
        self.auth_id = self.ledger.get_state()["authorization"]["id"]

    # -- 授权编号 ---------------------------------------------------------

    def test_missing_authorization_id_is_rejected_without_recording(self) -> None:
        result = self.ledger.process_payment(
            request_id="REQ-NO-AUTH", payee="CEM电费", amount=500
        )
        self.assertEqual(result["result"], REJECT)
        self.assertEqual(result["status"], NOT_RECORDED)
        self.assertFalse(result["recorded"])
        self.assertEqual(result["reason_code"], "authorization_id_required")
        # 未落库：同一编号修正后仍可使用。
        self.assertEqual(self.ledger.list_payments(), [])

        retry = self.ledger.process_payment(
            request_id="REQ-NO-AUTH",
            payee="CEM电费",
            amount=500,
            authorization_id=self.auth_id,
        )
        self.assertEqual(retry["result"], PASS)
        self.assertTrue(retry["recorded"])

    def test_unknown_authorization_id_is_rejected(self) -> None:
        result = self.ledger.process_payment(
            request_id="REQ-BAD-AUTH",
            payee="CEM电费",
            amount=500,
            authorization_id="auth-does-not-exist",
        )
        self.assertEqual(result["result"], REJECT)
        self.assertEqual(result["status"], REJECTED)
        self.assertEqual(result["reason_code"], "authorization_not_found")

    def test_foreign_customer_authorization_is_rejected(self) -> None:
        foreign = self.ledger.create_authorization(
            payee="CEM电费",
            budget=1000,
            min_balance=0,
            customer_id="C999",
        )
        result = self.ledger.process_payment(
            request_id="REQ-FOREIGN",
            payee="CEM电费",
            amount=100,
            authorization_id=foreign["id"],
        )
        self.assertEqual(result["result"], REJECT)
        self.assertEqual(result["reason_code"], "authorization_not_owned")

    # -- 通过、拒绝、暂停三种结论 -----------------------------------------

    def test_pass_settles_and_debits(self) -> None:
        result = self.ledger.process_payment(
            request_id="REQ-PASS",
            payee="CEM电费",
            amount=1500,
            authorization_id=self.auth_id,
        )
        self.assertEqual(result["result"], PASS)
        self.assertEqual(result["status"], SETTLED)
        self.assertTrue(result["settled"])
        state = self.ledger.get_state()
        self.assertEqual(state["account"]["balance_cents"], 500_000 - 150_000)
        self.assertEqual(state["authorization"]["used_cents"], 150_000)

    def test_payee_mismatch_is_rejected(self) -> None:
        result = self.ledger.process_payment(
            request_id="REQ-PAYEE",
            payee="澳门自来水",
            amount=100,
            authorization_id=self.auth_id,
        )
        self.assertEqual(result["result"], REJECT)
        self.assertEqual(result["reason_code"], "payee_not_authorized")

    def test_over_budget_is_rejected(self) -> None:
        result = self.ledger.process_payment(
            request_id="REQ-BUDGET",
            payee="CEM电费",
            amount=3500,
            authorization_id=self.auth_id,
        )
        self.assertEqual(result["result"], REJECT)
        self.assertEqual(result["reason_code"], "over_budget")

    def test_invalid_amount_is_rejected(self) -> None:
        result = self.ledger.process_payment(
            request_id="REQ-AMOUNT",
            payee="CEM电费",
            amount=0,
            authorization_id=self.auth_id,
        )
        self.assertEqual(result["result"], REJECT)
        self.assertEqual(result["reason_code"], "invalid_amount")

    def test_pause_does_not_debit_or_occupy_budget(self) -> None:
        result = self.ledger.process_payment(
            request_id="REQ-PAUSE",
            payee="CEM电费",
            amount=2500,
            authorization_id=self.auth_id,
        )
        self.assertEqual(result["result"], PAUSE)
        self.assertEqual(result["reason_code"], "below_min_balance")
        self.assertFalse(result["settled"])
        state = self.ledger.get_state()
        self.assertEqual(state["account"]["balance_cents"], 500_000)
        self.assertEqual(state["authorization"]["used_cents"], 0)
        self.assertEqual([p["request_id"] for p in state["open_pauses"]], ["REQ-PAUSE"])

    # -- 幂等 -------------------------------------------------------------

    def test_idempotent_replay_returns_original_pass(self) -> None:
        first = self.ledger.process_payment(
            request_id="REQ-IDEM",
            payee="CEM电费",
            amount=1500,
            authorization_id=self.auth_id,
        )
        replay = self.ledger.process_payment(
            request_id="REQ-IDEM",
            payee="CEM电费",
            amount=1500,
            authorization_id=self.auth_id,
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["result"], first["result"])
        # 不重复扣款。
        self.assertEqual(self.ledger.get_state()["account"]["balance_cents"], 350_000)
        self.assertEqual(len(self.ledger.list_payments()), 1)

    def test_idempotent_replay_of_pause_stays_paused(self) -> None:
        self.ledger.process_payment(
            request_id="REQ-IDEM-PAUSE",
            payee="CEM电费",
            amount=2500,
            authorization_id=self.auth_id,
        )
        replay = self.ledger.process_payment(
            request_id="REQ-IDEM-PAUSE",
            payee="CEM电费",
            amount=2500,
            authorization_id=self.auth_id,
        )
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["result"], PAUSE)
        self.assertEqual(replay["status"], "PAUSED")
        self.assertEqual(len(self.ledger.list_open_pauses()), 1)

    def test_same_request_id_with_different_params_conflicts(self) -> None:
        self.ledger.process_payment(
            request_id="REQ-CONFLICT",
            payee="CEM电费",
            amount=1500,
            authorization_id=self.auth_id,
        )
        conflict = self.ledger.process_payment(
            request_id="REQ-CONFLICT",
            payee="CEM电费",
            amount=200,
            authorization_id=self.auth_id,
        )
        self.assertTrue(conflict["conflict"])
        self.assertFalse(conflict["recorded"])
        self.assertEqual(conflict["reason_code"], "idempotency_conflict")
        # 冲突不改动账本。
        self.assertEqual(self.ledger.get_state()["account"]["balance_cents"], 350_000)

    def test_fingerprint_is_stable_and_param_sensitive(self) -> None:
        self.assertEqual(
            request_fingerprint("a", "p", 100),
            request_fingerprint("a", "p", 100),
        )
        self.assertNotEqual(
            request_fingerprint("a", "p", 100),
            request_fingerprint("a", "p", 101),
        )

    # -- 暂停后的收尾 -----------------------------------------------------

    def _pause(self, request_id: str = "REQ-PAUSE") -> None:
        result = self.ledger.process_payment(
            request_id=request_id,
            payee="CEM电费",
            amount=2500,
            authorization_id=self.auth_id,
        )
        self.assertEqual(result["result"], PAUSE)

    def test_close_paused_payment(self) -> None:
        self._pause()
        closed = self.ledger.close_paused_payment("REQ-PAUSE")
        self.assertTrue(closed["updated"])
        self.assertEqual(closed["status"], CLOSED)
        self.assertEqual(self.ledger.list_open_pauses(), [])
        self.assertEqual(self.ledger.get_state()["account"]["balance_cents"], 500_000)

    def test_supersede_paused_payment(self) -> None:
        self.ledger.process_payment(
            request_id="REQ-OLD",
            payee="CEM电费",
            amount=2500,
            authorization_id=self.auth_id,
        )
        new = self.ledger.process_payment(
            request_id="REQ-NEW",
            payee="CEM电费",
            amount=1500,
            authorization_id=self.auth_id,
            supersedes_request_id="REQ-OLD",
        )
        self.assertEqual(new["superseded_request_id"], "REQ-OLD")
        old = next(
            p for p in self.ledger.list_payments() if p["request_id"] == "REQ-OLD"
        )
        self.assertEqual(old["status"], SUPERSEDED)
        self.assertEqual(old["superseded_by"], "REQ-NEW")
        self.assertEqual(self.ledger.list_open_pauses(), [])
        # 只有新请求扣款。
        self.assertEqual(self.ledger.get_state()["account"]["balance_cents"], 350_000)

    def test_close_non_paused_request_is_rejected(self) -> None:
        self.ledger.process_payment(
            request_id="REQ-PASS",
            payee="CEM电费",
            amount=1500,
            authorization_id=self.auth_id,
        )
        result = self.ledger.close_paused_payment("REQ-PASS")
        self.assertFalse(result["updated"])
        self.assertEqual(result["reason_code"], "payment_not_paused")

    def test_close_missing_request_is_rejected(self) -> None:
        result = self.ledger.close_paused_payment("REQ-NOPE")
        self.assertFalse(result["updated"])
        self.assertEqual(result["reason_code"], "payment_not_found")

    def test_close_is_not_idempotent_after_success(self) -> None:
        self._pause()
        self.assertTrue(self.ledger.close_paused_payment("REQ-PAUSE")["updated"])
        again = self.ledger.close_paused_payment("REQ-PAUSE")
        self.assertFalse(again["updated"])
        self.assertEqual(again["reason_code"], "payment_not_paused")


if __name__ == "__main__":
    unittest.main(verbosity=2)
