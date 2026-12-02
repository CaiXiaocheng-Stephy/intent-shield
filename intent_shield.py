"""意图盾 Intent Shield —— 授权核验与模拟账本核心引擎。

对应《方案计划》里的技术路线：
    第一步 规则程序 -> 第二步 模拟账本(SQLite) -> 第三步 轻量页面 -> 第四步 AI 字段提取

本模块只负责规则与账本，不依赖任何界面框架，
可以被网页后端、测试脚本或命令行复用。

三条设计原则：
1. 职责分离：自然语言解析只能产出"授权草案"，客户确认后才成为执行依据。
2. 事务一致：核验与记账在同一个 SQLite 事务内完成，避免"检查通过但没记账"或重复记账。
3. 金额精确：所有金额以"分"(int) 参与存储与比较，不使用浮点数比较。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 结果与原因
# ---------------------------------------------------------------------------

PASS = "通过"
PAUSE = "暂停"
REJECT = "拒绝"

# 付款状态：result 说明"核验结论"，status 说明"这笔请求是否已经收尾"。
SETTLED = "SETTLED"          # 通过，已扣款并计入预算
REJECTED = "REJECTED"        # 拒绝，终态，未扣款
PAUSED = "PAUSED"            # 暂停，未扣款、未占预算，等待客户处理
CLOSED = "CLOSED"            # 暂停后客户主动放弃
SUPERSEDED = "SUPERSEDED"    # 暂停后被新的付款请求替代
NOT_RECORDED = "NOT_RECORDED"  # 请求格式错误，未落库，可用同一 request_id 重试

STATUS_BY_RESULT: dict[str, str] = {PASS: SETTLED, REJECT: REJECTED, PAUSE: PAUSED}

DEFAULT_CUSTOMER_ID = "C001"

REASON_TEXT: dict[str, str] = {
    "ok": "付款通过，账本已更新",
    "idempotency_conflict": "该请求 ID 已用于另一笔参数不同的付款，编号冲突，已拒绝",
    "authorization_id_required": "付款请求必须显式携带授权编号；系统不会自动选择最新授权",
    "authorization_not_found": "找不到该授权编号，请先完成授权确认",
    "authorization_not_owned": "该授权不属于当前客户，不能用于本账户付款",
    "authorization_unconfirmed": "授权尚未经客户确认，不能作为执行依据",
    "authorization_revoked": "授权已被撤销，不能继续使用",
    "authorization_expired": "授权已过期，不能继续使用",
    "payee_not_authorized": "收款人不在已确认的授权范围内",
    "invalid_amount": "付款金额非法，必须大于 0",
    "over_budget": "本次付款会超出授权的累计预算",
    "below_min_balance": "执行后会低于最低保留余额，本次不扣款，已暂停等待客户处理",
    "high_risk": "风险评分超过暂停阈值，本次不扣款，已暂停等待客户处理",
    "pause_closed": "客户已放弃该暂停请求，未扣款",
    "pause_superseded": "该暂停请求已被新的付款请求替代，未扣款",
    "payment_not_found": "找不到该付款请求",
    "payment_not_paused": "该请求当前不是暂停状态，不能执行此操作",
}

RULE_LABELS: dict[str, str] = {
    "authorization_id_present": "付款请求已携带授权编号",
    "authorization_owned": "授权属于当前客户",
    "authorization_active": "授权状态有效",
    "authorization_confirmed": "授权已经客户确认",
    "authorization_validity": "授权在有效期内",
    "payee_match": "收款人在授权范围内",
    "amount_valid": "金额合法",
    "within_budget": "未超出累计预算",
    "min_balance_kept": "执行后不低于最低保留余额",
    "risk_within_threshold": "风险评分未超过暂停阈值",
    "debit_applied": "账本在同一事务内更新",
    "request_fingerprint_match": "请求参数与首次提交一致",
    "idempotent_replay": "同一请求 ID 返回原始结果",
}

# 风险评分达到该阈值时，付款从"直接通过"降级为"暂停待确认"。
RISK_PAUSE_THRESHOLD = 50

# ---------------------------------------------------------------------------
# 时间与金额工具
# ---------------------------------------------------------------------------

TZ = timezone(timedelta(hours=8))


def now() -> datetime:
    return datetime.now(TZ)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ)


def to_cents(value: Any) -> int:
    """把元转换成整数分，四舍五入到分。"""
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError) as exc:
        raise ValueError(f"无法解析金额: {value!r}") from exc
    if not amount.is_finite() or abs(amount) > Decimal("1000000000"):
        raise ValueError("金额必须为有限数字，且绝对值不超过十亿元")
    try:
        return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation as exc:
        raise ValueError("金额精度非法") from exc


def yuan(cents: int) -> str:
    return f"{(Decimal(cents) / 100):.2f}"


def request_fingerprint(authorization_id: str, payee: str, amount_cents: int) -> str:
    """同一请求 ID 是否对应同一笔付款，用参数指纹判断。

    只有指纹一致才允许作为幂等重放返回原始结果；指纹不同说明客户端
    复用了请求编号却改了参数，必须按编号冲突拒绝。
    """
    raw = f"{(authorization_id or '').strip()}\x1f{(payee or '').strip()}\x1f{amount_cents}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# 模拟账本
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE account (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    balance_cents INTEGER NOT NULL,
    currency      TEXT    NOT NULL DEFAULT 'MOP',
    customer_id   TEXT    NOT NULL DEFAULT 'C001'
);

CREATE TABLE authorization (
    id                 TEXT PRIMARY KEY,
    customer_id        TEXT    NOT NULL DEFAULT 'C001',
    payee              TEXT    NOT NULL,
    budget_cents       INTEGER NOT NULL,
    min_balance_cents  INTEGER NOT NULL,
    used_cents         INTEGER NOT NULL DEFAULT 0,
    valid_until        TEXT,
    active             INTEGER NOT NULL DEFAULT 1,
    confirmed_at       TEXT,
    source_text        TEXT,
    parser             TEXT,
    created_at         TEXT NOT NULL
);

CREATE TABLE payment (
    request_id           TEXT PRIMARY KEY,
    authorization_id     TEXT,
    payee                TEXT NOT NULL,
    amount_cents         INTEGER NOT NULL,
    result               TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'REJECTED',
    reason_code          TEXT NOT NULL,
    reason               TEXT NOT NULL,
    request_fingerprint  TEXT NOT NULL DEFAULT '',
    balance_before_cents INTEGER NOT NULL,
    balance_after_cents  INTEGER NOT NULL,
    checks_json          TEXT NOT NULL DEFAULT '[]',
    superseded_by        TEXT,
    closed_at            TEXT,
    created_at           TEXT NOT NULL,
    FOREIGN KEY (authorization_id) REFERENCES authorization(id)
);

CREATE INDEX idx_payment_created ON payment (created_at DESC);
"""


class Ledger:
    """单账户的授权 + 付款 + 模拟账本。

    第一版限定单账户、单处理队列；不宣称已经解决生产环境的大规模并发。
    """

    def __init__(
        self, path: str = ":memory:", *, initialize: bool = True,
        seed_authorization: bool = True,
    ) -> None:
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
        if initialize:
            tables = {row[0] for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )}
            if not tables:
                self.reset(seed_authorization=seed_authorization)
            else:
                required = {
                    "account": {"balance_cents", "customer_id"},
                    "authorization": {"id", "confirmed_at", "customer_id", "used_cents"},
                    "payment": {"request_fingerprint", "status", "checks_json"},
                }
                for table, columns in required.items():
                    actual = {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}
                    if not columns <= actual:
                        self.close()
                        raise ValueError("数据库结构与当前引擎不兼容；请使用新的数据库路径，原文件未清空")

    # -- 基础 -------------------------------------------------------------

    def close(self) -> None:
        self.conn.close()

    def reset(
        self,
        *,
        balance: Any = 5000,
        payee: str = "CEM电费",
        budget: Any = 3000,
        min_balance: Any = 3000,
        valid_days: int = 30,
        active: bool = True,
        confirmed: bool = True,
        seed_authorization: bool = True,
        customer_id: str = DEFAULT_CUSTOMER_ID,
    ) -> None:
        """清空并重建演示数据。"""
        cur = self.conn
        cur.executescript(
            "DROP TABLE IF EXISTS payment;"
            "DROP TABLE IF EXISTS authorization;"
            "DROP TABLE IF EXISTS account;"
        )
        cur.executescript(SCHEMA)
        cur.execute("BEGIN IMMEDIATE")
        try:
            cur.execute(
                "INSERT INTO account (id, balance_cents, currency, customer_id)"
                " VALUES (1, ?, 'MOP', ?)",
                (to_cents(balance), customer_id),
            )
            if seed_authorization:
                self._insert_authorization(
                    customer_id=customer_id,
                    payee=payee,
                    budget_cents=to_cents(budget),
                    min_balance_cents=to_cents(min_balance),
                    valid_days=valid_days,
                    active=active,
                    confirmed=confirmed,
                    source_text="演示初始授权（人工填写）",
                    parser="manual",
                )
            cur.execute("COMMIT")
        except Exception:
            cur.execute("ROLLBACK")
            raise

    # -- 授权 -------------------------------------------------------------

    def _insert_authorization(
        self,
        *,
        customer_id: str = DEFAULT_CUSTOMER_ID,
        payee: str,
        budget_cents: int,
        min_balance_cents: int,
        valid_days: int,
        active: bool,
        confirmed: bool,
        source_text: Optional[str],
        parser: Optional[str],
    ) -> sqlite3.Row:
        auth_id = f"auth-{uuid.uuid4().hex[:12]}"
        created = now()
        valid_until = iso(created + timedelta(days=max(0, int(valid_days))))
        self.conn.execute(
            """
            INSERT INTO authorization (
                id, customer_id, payee, budget_cents, min_balance_cents, used_cents,
                valid_until, active, confirmed_at, source_text, parser, created_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
            """,
            (
                auth_id,
                customer_id,
                payee,
                budget_cents,
                min_balance_cents,
                valid_until,
                1 if active else 0,
                iso(created) if confirmed else None,
                source_text,
                parser,
                iso(created),
            ),
        )
        return self.conn.execute(
            "SELECT * FROM authorization WHERE id = ?", (auth_id,)
        ).fetchone()

    def create_authorization(
        self,
        *,
        payee: str,
        budget: Any,
        min_balance: Any,
        valid_days: int = 30,
        source_text: Optional[str] = None,
        parser: Optional[str] = None,
        confirmed: bool = True,
        customer_id: str = DEFAULT_CUSTOMER_ID,
    ) -> dict[str, Any]:
        payee = (payee or "").strip()
        if not payee:
            raise ValueError("收款人不能为空")
        budget_cents = to_cents(budget)
        min_balance_cents = to_cents(min_balance)
        if budget_cents <= 0:
            raise ValueError("累计预算必须大于 0")
        if min_balance_cents < 0:
            raise ValueError("最低保留余额不能为负数")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._insert_authorization(
                customer_id=customer_id,
                payee=payee,
                budget_cents=budget_cents,
                min_balance_cents=min_balance_cents,
                valid_days=valid_days,
                active=True,
                confirmed=confirmed,
                source_text=source_text,
                parser=parser,
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self._auth_dict(row)

    def latest_authorization(self) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM authorization ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        return self._auth_dict(row) if row else None

    def revoke_authorization(self, auth_id: str) -> bool:
        cur = self.conn.execute(
            "UPDATE authorization SET active = 0 WHERE id = ? AND active = 1", (auth_id,)
        )
        return cur.rowcount > 0

    def expire_authorization(self, auth_id: str, *, days_ago: int = 1) -> None:
        """演示用：把授权有效期改到过去。"""
        past = iso(now() - timedelta(days=days_ago))
        self.conn.execute(
            "UPDATE authorization SET valid_until = ? WHERE id = ?", (past, auth_id)
        )

    # -- 付款核验 ---------------------------------------------------------

    def process_payment(
        self,
        *,
        request_id: str,
        payee: str,
        amount: Any,
        authorization_id: Optional[str] = None,
        supersedes_request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """核验一笔付款请求，并把结果记入账本。

        幂等与暂停语义：
        - 同一 request_id + 同一参数：返回第一次的原始结果，不新增记录、不重复扣款。
          第一次是「暂停」的，重提仍然是「暂停」。
        - 同一 request_id + 不同参数：拒绝，原因 idempotency_conflict。
        - 未携带 authorization_id：拒绝，原因 authorization_id_required；这属于
          请求格式错误，不落库，修正后可以用同一个 request_id 重试。
        - 暂停请求不扣款、不占预算，状态为 PAUSED，可转为 CLOSED 或 SUPERSEDED。
        - supersedes_request_id：新请求受理后，把指定的旧暂停请求标记为 SUPERSEDED。
        """
        request_id = (request_id or "").strip()
        if not request_id:
            raise ValueError("请求 ID 不能为空")
        payee = (payee or "").strip()
        authorization_id = (authorization_id or "").strip()
        try:
            amount_cents = to_cents(amount)
        except ValueError:
            amount_cents = 0

        fingerprint = request_fingerprint(authorization_id, payee, amount_cents)
        conn = self.conn
        nested = conn.in_transaction
        conn.execute("SAVEPOINT payment_write" if nested else "BEGIN IMMEDIATE")
        def commit_payment():
            conn.execute("RELEASE SAVEPOINT payment_write" if nested else "COMMIT")
        def rollback_payment():
            if nested:
                conn.execute("ROLLBACK TO SAVEPOINT payment_write")
                conn.execute("RELEASE SAVEPOINT payment_write")
            else:
                conn.execute("ROLLBACK")
        try:
            account = conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
            balance_before = int(account["balance_cents"])

            # 幂等：同一请求 ID 只允许存在一条记录，重提返回原始结论。
            existing = conn.execute(
                "SELECT * FROM payment WHERE request_id = ?", (request_id,)
            ).fetchone()
            if existing:
                rollback_payment()
                return self._idempotent_replay(
                    existing=existing,
                    fingerprint=fingerprint,
                    request_id=request_id,
                    balance_before=balance_before,
                )

            # 请求格式错误：不落库，修正后可用同一个 request_id 重试。
            if not authorization_id:
                rollback_payment()
                return self._unrecorded_reject(
                    request_id=request_id,
                    payee=payee,
                    amount_cents=amount_cents,
                    reason_code="authorization_id_required",
                    balance_before=balance_before,
                )

            auth = conn.execute(
                "SELECT * FROM authorization WHERE id = ?", (authorization_id,)
            ).fetchone()

            result, reason_code, checks = self._evaluate(
                auth=auth,
                current_customer=account["customer_id"],
                balance_before=balance_before,
                payee=payee,
                amount_cents=amount_cents,
            )

            balance_after = balance_before
            if result == PASS:
                balance_after = balance_before - amount_cents
                conn.execute(
                    "UPDATE account SET balance_cents = ? WHERE id = 1", (balance_after,)
                )
                conn.execute(
                    "UPDATE authorization SET used_cents = used_cents + ? WHERE id = ?",
                    (amount_cents, auth["id"]),
                )
                checks.append(
                    {
                        "rule": "debit_applied",
                        "label": RULE_LABELS["debit_applied"],
                        "status": "pass",
                        "detail": (
                            f"余额 {yuan(balance_before)} -> {yuan(balance_after)} 元，"
                            "记账与核验在同一事务内提交"
                        ),
                    }
                )

            status = STATUS_BY_RESULT[result]
            created_at = iso(now())
            conn.execute(
                """
                INSERT INTO payment (
                    request_id, authorization_id, payee, amount_cents, result,
                    status, reason_code, reason, request_fingerprint,
                    balance_before_cents, balance_after_cents, checks_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    auth["id"] if auth else None,
                    payee,
                    amount_cents,
                    result,
                    status,
                    reason_code,
                    REASON_TEXT[reason_code],
                    fingerprint,
                    balance_before,
                    balance_after,
                    json.dumps(checks, ensure_ascii=False),
                    created_at,
                ),
            )

            # 新请求受理后，把被它替代的旧暂停请求自动标记为 SUPERSEDED。
            superseded = None
            if supersedes_request_id and result in (PASS, PAUSE):
                superseded = self._mark_superseded(
                    supersedes_request_id, by_request_id=request_id, conn=conn
                )

            commit_payment()
        except Exception:
            rollback_payment()
            raise

        return {
            "request_id": request_id,
            "payee": payee,
            "amount": yuan(amount_cents),
            "result": result,
            "status": status,
            "settled": result == PASS,
            "replayed": False,
            "recorded": True,
            "reason_code": reason_code,
            "reason": REASON_TEXT[reason_code],
            "authorization_id": auth["id"] if auth else None,
            "balance_before": yuan(balance_before),
            "balance_after": yuan(balance_after),
            "checks": checks,
            "superseded_request_id": superseded,
            "created_at": created_at,
        }

    @staticmethod
    def _idempotent_replay(
        *,
        existing: sqlite3.Row,
        fingerprint: str,
        request_id: str,
        balance_before: int,
    ) -> dict[str, Any]:
        """同一 request_id 再次提交：参数一致返回原始结果，不一致判编号冲突。"""
        stored_fingerprint = existing["request_fingerprint"] or ""
        if stored_fingerprint and stored_fingerprint != fingerprint:
            return {
                "request_id": request_id,
                "payee": existing["payee"],
                "amount": yuan(existing["amount_cents"]),
                "result": REJECT,
                "status": existing["status"],
                "settled": existing["result"] == PASS,
                "replayed": False,
                "recorded": False,
                "conflict": True,
                "reason_code": "idempotency_conflict",
                "reason": REASON_TEXT["idempotency_conflict"],
                "authorization_id": existing["authorization_id"],
                "balance_before": yuan(balance_before),
                "balance_after": yuan(balance_before),
                "checks": [
                    {
                        "rule": "request_fingerprint_match",
                        "label": RULE_LABELS["request_fingerprint_match"],
                        "status": "fail",
                        "detail": (
                            f"请求 ID {request_id} 已在 {existing['created_at']} 受理，"
                            "本次参数与首次提交不一致"
                        ),
                    }
                ],
                "original_result": existing["result"],
                "original_created_at": existing["created_at"],
                "created_at": iso(now()),
            }

        checks = json.loads(existing["checks_json"] or "[]")
        checks.append(
            {
                "rule": "idempotent_replay",
                "label": RULE_LABELS["idempotent_replay"],
                "status": "pass",
                "detail": (
                    f"请求 ID {request_id} 已于 {existing['created_at']} 以"
                    f"「{existing['result']}」受理，本次返回原始结果，未重复扣款"
                ),
            }
        )
        return {
            "request_id": existing["request_id"],
            "payee": existing["payee"],
            "amount": yuan(existing["amount_cents"]),
            "result": existing["result"],
            "status": existing["status"],
            "settled": existing["result"] == PASS,
            "replayed": True,
            "recorded": True,
            "conflict": False,
            "reason_code": existing["reason_code"],
            "reason": existing["reason"],
            "authorization_id": existing["authorization_id"],
            "balance_before": yuan(existing["balance_before_cents"]),
            "balance_after": yuan(existing["balance_after_cents"]),
            "checks": checks,
            "original_result": existing["result"],
            "original_created_at": existing["created_at"],
            "closed_at": existing["closed_at"],
            "superseded_by": existing["superseded_by"],
            "created_at": existing["created_at"],
        }

    @staticmethod
    def _unrecorded_reject(
        *,
        request_id: str,
        payee: str,
        amount_cents: int,
        reason_code: str,
        balance_before: int,
    ) -> dict[str, Any]:
        """请求格式不完整时的拒绝：不写 payment 表，避免占用 request_id。"""
        return {
            "request_id": request_id,
            "payee": payee,
            "amount": yuan(amount_cents),
            "result": REJECT,
            "status": NOT_RECORDED,
            "settled": False,
            "replayed": False,
            "recorded": False,
            "reason_code": reason_code,
            "reason": REASON_TEXT[reason_code],
            "authorization_id": None,
            "balance_before": yuan(balance_before),
            "balance_after": yuan(balance_before),
            "checks": [
                {
                    "rule": "authorization_id_present",
                    "label": RULE_LABELS["authorization_id_present"],
                    "status": "fail",
                    "detail": REASON_TEXT[reason_code],
                }
            ],
            "created_at": iso(now()),
        }

    @staticmethod
    def _evaluate(
        *,
        auth: Optional[sqlite3.Row],
        current_customer: str,
        balance_before: int,
        payee: str,
        amount_cents: int,
    ) -> tuple[str, str, list[dict[str, Any]]]:
        """按顺序核验规则，命中第一条不通过的规则即返回。"""
        checks: list[dict[str, Any]] = []

        def add(rule: str, status: str, detail: str) -> None:
            checks.append(
                {"rule": rule, "label": RULE_LABELS[rule], "status": status, "detail": detail}
            )

        if auth is None:
            add("authorization_active", "fail", "找不到该授权编号")
            return REJECT, "authorization_not_found", checks

        if auth["customer_id"] != current_customer:
            add(
                "authorization_owned",
                "fail",
                f"授权属于客户 {auth['customer_id']}，当前账户客户为 {current_customer}",
            )
            return REJECT, "authorization_not_owned", checks
        add("authorization_owned", "pass", f"授权属于当前客户 {current_customer}")

        if auth["confirmed_at"] is None:
            add("authorization_confirmed", "fail", "授权草案尚未经客户确认")
            return REJECT, "authorization_unconfirmed", checks
        add("authorization_confirmed", "pass", f"确认时间 {auth['confirmed_at']}")

        if not int(auth["active"]):
            add("authorization_active", "fail", "授权已被撤销")
            return REJECT, "authorization_revoked", checks
        add("authorization_active", "pass", "授权处于生效状态")

        valid_until = auth["valid_until"]
        if valid_until and parse_iso(valid_until) < now():
            add("authorization_validity", "fail", f"有效期至 {valid_until}，已过期")
            return REJECT, "authorization_expired", checks
        add("authorization_validity", "pass", f"有效期至 {valid_until or '不限'}")

        if payee != auth["payee"]:
            add(
                "payee_match",
                "fail",
                f"请求收款人「{payee or '(空)'}」不等于授权收款人「{auth['payee']}」",
            )
            return REJECT, "payee_not_authorized", checks
        add("payee_match", "pass", f"收款人「{payee}」在授权范围内")

        if amount_cents <= 0:
            add("amount_valid", "fail", f"请求金额为 {yuan(amount_cents)} 元")
            return REJECT, "invalid_amount", checks
        add("amount_valid", "pass", f"请求金额 {yuan(amount_cents)} 元")

        used = int(auth["used_cents"])
        budget = int(auth["budget_cents"])
        if used + amount_cents > budget:
            add(
                "within_budget",
                "fail",
                f"已用 {yuan(used)} + 本次 {yuan(amount_cents)} 元 > 累计预算 {yuan(budget)} 元",
            )
            return REJECT, "over_budget", checks
        add(
            "within_budget",
            "pass",
            f"已用 {yuan(used)} + 本次 {yuan(amount_cents)} 元 <= 预算 {yuan(budget)} 元",
        )

        min_balance = int(auth["min_balance_cents"])
        if balance_before - amount_cents < min_balance:
            add(
                "min_balance_kept",
                "fail",
                f"执行后余额 {yuan(balance_before - amount_cents)} 元 < 最低保留 {yuan(min_balance)} 元",
            )
            return PAUSE, "below_min_balance", checks
        add(
            "min_balance_kept",
            "pass",
            f"执行后余额 {yuan(balance_before - amount_cents)} 元 >= 最低保留 {yuan(min_balance)} 元",
        )

        # 风险评分放在硬性规则之后：超预算、越权等应当"拒绝"，
        # 只有全部合规但风险偏高的付款才降级为"暂停待确认"。
        score = risk_score(amount_cents)
        if score >= RISK_PAUSE_THRESHOLD:
            add(
                "risk_within_threshold",
                "fail",
                f"风险评分 {score} >= 阈值 {RISK_PAUSE_THRESHOLD}（大额或非常规时段）",
            )
            return PAUSE, "high_risk", checks
        add(
            "risk_within_threshold",
            "pass",
            f"风险评分 {score} < 阈值 {RISK_PAUSE_THRESHOLD}",
        )

        return PASS, "ok", checks

    # -- 查询 -------------------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        account = self.conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
        auth = self.latest_authorization()
        payments = self.list_payments(limit=100)
        open_pauses = [p for p in payments if p["status"] == PAUSED]
        summary: dict[str, Any] = {}
        if auth:
            summary = {
                "used": yuan(auth["used_cents"]),
                "remaining_budget": yuan(max(0, auth["budget_cents"] - auth["used_cents"])),
                "spendable_now": yuan(
                    max(0, min(
                        auth["budget_cents"] - auth["used_cents"],
                        int(account["balance_cents"]) - auth["min_balance_cents"],
                    ))
                ),
            }
        return {
            "account": {
                "balance": yuan(int(account["balance_cents"])),
                "balance_cents": int(account["balance_cents"]),
                "currency": account["currency"],
            },
            "authorization": auth,
            "summary": summary,
            "payments": payments,
            "open_pauses": open_pauses,
            "server_time": iso(now()),
        }

    def list_payments(
        self, limit: int = 100, *, status: Optional[str] = None
    ) -> list[dict[str, Any]]:
        if status:
            rows = self.conn.execute(
                "SELECT * FROM payment WHERE status = ?"
                " ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM payment ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._payment_dict(row) for row in rows]

    # -- 暂停请求的收尾 ---------------------------------------------------

    def list_open_pauses(self) -> list[dict[str, Any]]:
        """所有仍然处于 PAUSED、等待客户处理的付款请求。"""
        return self.list_payments(status=PAUSED)

    def close_paused_payment(self, request_id: str) -> dict[str, Any]:
        """客户放弃一笔暂停付款：PAUSED -> CLOSED。不扣款、不占预算。"""
        return self._finish_paused_payment(
            request_id, new_status=CLOSED, reason_code="pause_closed"
        )

    def supersede_paused_payment(
        self, request_id: str, *, superseded_by: str
    ) -> dict[str, Any]:
        """一笔暂停请求被新的付款请求替代：PAUSED -> SUPERSEDED。"""
        return self._finish_paused_payment(
            request_id,
            new_status=SUPERSEDED,
            reason_code="pause_superseded",
            superseded_by=superseded_by,
        )

    def _finish_paused_payment(
        self,
        request_id: str,
        *,
        new_status: str,
        reason_code: str,
        superseded_by: Optional[str] = None,
    ) -> dict[str, Any]:
        request_id = (request_id or "").strip()
        if not request_id:
            raise ValueError("请求 ID 不能为空")
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM payment WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return self._pause_action_result(
                    request_id, False, "payment_not_found", None, None
                )
            if row["status"] != PAUSED:
                conn.execute("ROLLBACK")
                return self._pause_action_result(
                    request_id, False, "payment_not_paused", row["status"], None
                )
            finished_at = iso(now())
            conn.execute(
                "UPDATE payment SET status = ?, closed_at = ?, superseded_by = ?"
                " WHERE request_id = ? AND status = ?",
                (new_status, finished_at, superseded_by, request_id, PAUSED),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return self._pause_action_result(
            request_id, True, reason_code, new_status, finished_at, superseded_by
        )

    @staticmethod
    def _pause_action_result(
        request_id: str,
        updated: bool,
        reason_code: str,
        status: Optional[str],
        finished_at: Optional[str],
        superseded_by: Optional[str] = None,
    ) -> dict[str, Any]:
        return {
            "request_id": request_id,
            "updated": updated,
            "status": status,
            "reason_code": reason_code,
            "reason": REASON_TEXT[reason_code],
            "closed_at": finished_at,
            "superseded_by": superseded_by,
            "created_at": iso(now()),
        }

    def _mark_superseded(
        self, request_id: str, *, by_request_id: str, conn: sqlite3.Connection
    ) -> Optional[str]:
        """在已有事务内把暂停请求标记为 SUPERSEDED；成功返回被替代的 request_id。"""
        request_id = (request_id or "").strip()
        if not request_id:
            return None
        cur = conn.execute(
            "UPDATE payment SET status = ?, closed_at = ?, superseded_by = ?"
            " WHERE request_id = ? AND status = ?",
            (SUPERSEDED, iso(now()), by_request_id, request_id, PAUSED),
        )
        return request_id if cur.rowcount > 0 else None

    @staticmethod
    def _auth_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "short_id": row["id"].split("-")[-1],
            "customer_id": row["customer_id"],
            "payee": row["payee"],
            "budget": yuan(row["budget_cents"]),
            "budget_cents": row["budget_cents"],
            "min_balance": yuan(row["min_balance_cents"]),
            "min_balance_cents": row["min_balance_cents"],
            "used": yuan(row["used_cents"]),
            "used_cents": row["used_cents"],
            "valid_until": row["valid_until"],
            "active": bool(row["active"]),
            "confirmed": row["confirmed_at"] is not None,
            "confirmed_at": row["confirmed_at"],
            "source_text": row["source_text"],
            "parser": row["parser"],
            "created_at": row["created_at"],
        }

    @staticmethod
    def _payment_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "request_id": row["request_id"],
            "authorization_id": row["authorization_id"],
            "payee": row["payee"],
            "amount": yuan(row["amount_cents"]),
            "amount_cents": row["amount_cents"],
            "result": row["result"],
            "status": row["status"],
            "reason_code": row["reason_code"],
            "reason": row["reason"],
            "request_fingerprint": row["request_fingerprint"],
            "balance_before": yuan(row["balance_before_cents"]),
            "balance_after": yuan(row["balance_after_cents"]),
            "checks": json.loads(row["checks_json"] or "[]"),
            "superseded_by": row["superseded_by"],
            "closed_at": row["closed_at"],
            "created_at": row["created_at"],
        }


# ---------------------------------------------------------------------------
# 自然语言 -> 授权草案
#
# 解析器只产出"草案"，不写账本；客户确认后才调用
# Ledger.create_authorization() 落库。提取不到的字段走默认值，
# 并在 defaults 中如实标注，避免把猜测当成客户的意思。
# ---------------------------------------------------------------------------

PAYEE_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("电费",), "CEM电费"),
    (("水费",), "澳门自来水"),
    (("话费", "宽带", "网络"), "CTM网络费"),
)


def _first_amount(pattern: str, text: str) -> Optional[float]:
    match = re.search(pattern, text)
    if not match:
        return None
    value = Decimal(match.group(1))
    return int(value) if value == value.to_integral_value() else float(value)


def draft_authorization(text: str, *, default_payee: str = "CEM电费") -> dict:
    """把客户的一句话转换成授权草案 JSON。"""
    text = text or ""

    budget = _first_amount(r"预算\D{0,4}(\d+(?:\.\d+)?)", text)
    min_balance = _first_amount(r"(?:保留|最低余额|留存)\D{0,4}(\d+(?:\.\d+)?)", text)
    valid_days = _first_amount(r"(\d+)\s*天", text)

    payee = default_payee
    explicit = re.search(r"收款人\s*[:：]?\s*([^\s，,。；;]{2,20})", text)
    if explicit:
        payee = explicit.group(1)
    else:
        for words, name in PAYEE_HINTS:
            if any(word in text for word in words):
                payee = name
                break

    extracted: dict[str, float] = {}
    if budget is not None:
        extracted["budget"] = budget
    if min_balance is not None:
        extracted["min_balance"] = min_balance
    if valid_days is not None:
        extracted["valid_days"] = valid_days
    defaults = [key for key in ("budget", "min_balance", "valid_days") if key not in extracted]

    return {
        "status": "草案",
        "payee": payee,
        "budget": 3000 if budget is None else budget,
        "min_balance": 3000 if min_balance is None else min_balance,
        "valid_days": 30 if valid_days is None else valid_days,
        "extracted": extracted,
        "defaults": defaults,
        "source_text": text,
        "note": "草案必须经客户确认后才能作为执行依据",
    }


# ---------------------------------------------------------------------------
# 风险评分
# ---------------------------------------------------------------------------

def risk_score(amount_cents: int, *, hour: Optional[int] = None) -> int:
    """极简风险评分：大额 + 深夜时段。

    后续可扩展设备、频次、商户等因子；阈值见 RISK_PAUSE_THRESHOLD。
    """
    score = 0
    if amount_cents > 100000:
        score += 30
    current_hour = now().hour if hour is None else hour
    if current_hour < 6:
        score += 20
    return score


# ---------------------------------------------------------------------------
# 演示入口
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("=" * 60)
    print("Intent Shield 演示")
    print("=" * 60)

    print("\n自然语言 -> 授权草案（不写账本）：")
    print(
        json.dumps(
            draft_authorization("未来30天帮我交电费，预算3000元，账户保留3000元"),
            ensure_ascii=False,
            indent=2,
        )
    )

    ledger = Ledger("ledger.db")
    print("\n当前状态：")
    print(json.dumps(ledger.get_state(), ensure_ascii=False, indent=2))

    # 付款必须显式携带授权编号；系统不会自动选择"最新授权"。
    authorization_id = ledger.get_state()["authorization"]["id"]

    print("\n付款 1：500元 -> CEM电费（未带授权编号，应被拒绝且不落库）\n")
    print(
        json.dumps(
            ledger.process_payment(request_id="REQ000", payee="CEM电费", amount=500),
            ensure_ascii=False,
            indent=2,
        )
    )

    print("\n付款 2：500元 -> CEM电费（带授权编号，应通过并扣款）\n")
    result = ledger.process_payment(
        request_id="REQ001",
        payee="CEM电费",
        amount=500,
        authorization_id=authorization_id,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))

    print("\n付款后状态：")
    print(json.dumps(ledger.get_state(), ensure_ascii=False, indent=2))

    print("\n付款 3：2500元 -> CEM电费（会跌破最低保留余额，应暂停且不扣款）\n")
    paused = ledger.process_payment(
        request_id="REQ002",
        payee="CEM电费",
        amount=2500,
        authorization_id=authorization_id,
    )
    print(json.dumps(paused, ensure_ascii=False, indent=2))

    print("\n重提 REQ002（同一编号、同一参数，应返回原始「暂停」结论）：\n")
    print(
        json.dumps(
            ledger.process_payment(
                request_id="REQ002",
                payee="CEM电费",
                amount=2500,
                authorization_id=authorization_id,
            ),
            ensure_ascii=False,
            indent=2,
        )
    )

    print("\n客户放弃 REQ002（暂停 -> 已关闭，不扣款）：\n")
    print(
        json.dumps(ledger.close_paused_payment("REQ002"), ensure_ascii=False, indent=2)
    )

    print("\n开放的暂停请求：")
    print(json.dumps(ledger.list_open_pauses(), ensure_ascii=False, indent=2))

    ledger.close()
