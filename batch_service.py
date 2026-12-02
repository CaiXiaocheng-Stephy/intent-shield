"""一次确认，多笔顺序执行。每笔付款与批次进度在同一SQLite事务提交。"""
from __future__ import annotations
import hashlib
import json
import re
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from intent_shield import Ledger, PASS, iso, now, yuan
from intent_parser import normalize_payee
from batch_parser import MAX_PLANS, CONSTRAINT_LABELS, validate_output, global_blockers

SCHEMA = """
CREATE TABLE IF NOT EXISTS batch (
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, draft_json TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'DRAFT', confirmation_json TEXT, confirmation_hash TEXT,
 total_budget_cents INTEGER, min_balance_cents INTEGER, used_cents INTEGER NOT NULL DEFAULT 0,
 valid_until TEXT, next_index INTEGER NOT NULL DEFAULT 0, confirmed_at TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batch_plan (
 batch_id TEXT NOT NULL REFERENCES batch(id), position INTEGER NOT NULL, plan_id TEXT NOT NULL,
 payee TEXT NOT NULL, amount_cents INTEGER NOT NULL, reference TEXT NOT NULL DEFAULT '',
 authorization_id TEXT NOT NULL REFERENCES authorization(id), request_id TEXT NOT NULL UNIQUE,
 status TEXT NOT NULL DEFAULT 'PENDING', result_json TEXT,
 PRIMARY KEY(batch_id,position), UNIQUE(batch_id,plan_id)
);
CREATE TABLE IF NOT EXISTS batch_event (
 id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL REFERENCES batch(id),
 action TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settled_reference (
 payee TEXT NOT NULL, reference TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE REFERENCES payment(request_id),
 PRIMARY KEY(payee, reference)
);
"""


class BatchError(Exception):
    def __init__(self, message, code="invalid_input", status=400):
        self.message, self.code, self.status = message, code, status
        super().__init__(message)


def money_cents(value, label, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise BatchError(f"{label}必须填写金额")
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", str(value).strip()):
        raise BatchError(f"{label}须为非负普通数字，最多两位小数")
    try:
        number = Decimal(str(value).strip())
        if not number.is_finite() or number > Decimal("1000000000") or (positive and number <= 0):
            raise BatchError(f"{label}超出有效范围")
        return int(number * 100)
    except InvalidOperation:
        raise BatchError(f"{label}格式错误") from None


def plain_text(value, label, *, required=True, maximum=200):
    if not isinstance(value, str) or len(value.strip()) > maximum or (required and not value.strip()):
        raise BatchError(f"{label}必须为{'非空' if required else ''}文本且不超过{maximum}字")
    return value.strip()


class BatchService:
    def __init__(self, engine: Ledger):
        self.engine, self.conn = engine, engine.conn

    def event(self, batch_id, action, payload):
        self.conn.execute("INSERT INTO batch_event(batch_id,action,payload,created_at) VALUES(?,?,?,?)",
                          (batch_id, action, json.dumps(payload, ensure_ascii=False), iso(now())))

    def row(self, batch_id, owner):
        row = self.conn.execute("SELECT * FROM batch WHERE id=? AND owner=?", (batch_id, owner)).fetchone()
        if row is None:
            raise BatchError("批次不存在或不属于当前会话", "batch_not_found", 404)
        return row

    def create(self, owner, draft):
        batch_id = "BATCH-" + uuid.uuid4().hex
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("INSERT INTO batch(id,owner,draft_json,created_at) VALUES(?,?,?,?)",
                              (batch_id, owner, json.dumps(draft, ensure_ascii=False), iso(now())))
            self.event(batch_id, "draft_created", {"parser": draft["parser"], "payment_plan_count": draft["payment_plan_count"]})
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self.get(batch_id, owner)

    def get(self, batch_id, owner):
        # 一个读事务保证批次进度与付款结果来自同一时刻。
        nested = self.conn.in_transaction
        if not nested:
            self.conn.execute("BEGIN")
        try:
            row = self.row(batch_id, owner)
            draft = json.loads(row["draft_json"])
            confirmed = json.loads(row["confirmation_json"]) if row["confirmation_json"] else None
            plans = []
            for p in self.conn.execute("SELECT * FROM batch_plan WHERE batch_id=? ORDER BY position", (batch_id,)):
                plans.append({"id": p["plan_id"], "position": p["position"], "payee": p["payee"], "amount": yuan(p["amount_cents"]),
                              "reference": p["reference"], "authorization_id": p["authorization_id"], "request_id": p["request_id"],
                              "status": p["status"], "result": json.loads(p["result_json"]) if p["result_json"] else None})
            result = {"id": batch_id, "status": row["status"], "draft": draft, "confirmation": confirmed,
                      "confirmation_hash": row["confirmation_hash"], "confirmed_at": row["confirmed_at"], "valid_until": row["valid_until"],
                      "created_at": row["created_at"], "used": yuan(row["used_cents"]), "next_index": row["next_index"], "plans": plans,
                      "paid_count": sum(p["status"] == "SETTLED" for p in plans), "pending_count": sum(p["status"] == "PENDING" for p in plans),
                      "execution_policy": "STOP_ON_FIRST_NON_PASS"}
            if not nested:
                self.conn.execute("COMMIT")
            return result
        except Exception:
            if not nested:
                self.conn.execute("ROLLBACK")
            raise

    def _canonical_confirmation(self, draft, data):
        if data.get("accepted") is not True:
            raise BatchError("必须一次明确确认全部计划、顺序和授权条件", "confirmation_required")
        if set(data) != {"accepted", "plans", "constraints"}:
            raise BatchError("确认请求包含缺失或不支持的字段")
        # 保存的AI输出也需重新验证，不能靠人工填字段绕过已知否定/额外条件。
        if draft.get("blocking_issues") or global_blockers(draft["source_text"]):
            raise BatchError("原话含不能执行的条件，请重新生成计划", "draft_blocked", 409)
        if draft["parser"] == "ai-batch-v1":
            check = validate_output(draft["source_text"], draft.get("model_output"))
            if check["blocking_issues"]:
                raise BatchError("AI识别的条件不能在本版完整执行，请重述", "draft_blocked", 409)
        fields = data.get("constraints")
        if not isinstance(fields, dict) or set(fields) != set(CONSTRAINT_LABELS):
            raise BatchError("请完整填写累计预算、最低保留余额、有效天数")
        budget = money_cents(fields.get("total_budget"), "累计预算", positive=True)
        floor = money_cents(fields.get("min_balance"), "最低保留余额")
        days = fields.get("valid_days")
        if type(days) is not int or not 1 <= days <= 365:
            raise BatchError("有效天数须为1至365的整数")
        plans = data.get("plans")
        if not isinstance(plans, list) or not 1 <= len(plans) <= MAX_PLANS:
            raise BatchError(f"请填写1至{MAX_PLANS}笔单次付款计划")
        required_ids = [p["id"] for p in draft["plans"]]
        output, seen_ids, duplicate_groups, seen_references = [], set(), {}, set()
        for i, p in enumerate(plans):
            if not isinstance(p, dict) or set(p) != {"id", "payee", "amount", "reference"}:
                raise BatchError("付款计划字段不完整")
            plan_id = plain_text(p["id"], "计划编号", maximum=80)
            if plan_id in seen_ids:
                raise BatchError("计划编号不能重复")
            seen_ids.add(plan_id)
            payee = normalize_payee(plain_text(p["payee"], f"计划{i+1}收款人"))
            amount = money_cents(p["amount"], f"计划{i+1}金额", positive=True)
            reference = plain_text(p["reference"], "账单识别信息", required=False)
            if reference and (payee, reference) in seen_references:
                raise BatchError("同一收款人的同一账单标识重复，请核对")
            seen_references.add((payee, reference))
            duplicate_groups.setdefault((payee, amount), []).append(reference)
            output.append({"id": plan_id, "payee": payee, "amount": yuan(amount), "reference": reference})
        if draft["parser"] != "manual" and [p["id"] for p in output] != required_ids:
            raise BatchError("AI计划数量或顺序已改变；请保留所有识别的付款计划，必要时重述原话", "plan_set_changed", 409)
        if any(len(refs) > 1 and (not all(refs) or len(set(refs)) != len(refs)) for refs in duplicate_groups.values()):
            raise BatchError("相同收款人和金额出现多次，请填写不同账单号/月份以区分，避免重复付款")
        total = sum(money_cents(p["amount"], "金额") for p in output)
        if total > budget:
            raise BatchError("本批计划合计超过累计预算，请修改后重新核对", "planned_over_budget")
        return {"plans": output, "constraints": {"total_budget": yuan(budget), "min_balance": yuan(floor), "valid_days": days},
                "currency": "MOP", "execution_policy": "STOP_ON_FIRST_NON_PASS"}

    def confirm(self, batch_id, owner, data):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.row(batch_id, owner)
            draft = json.loads(row["draft_json"])
            canonical = self._canonical_confirmation(draft, data)
            serialized = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if row["confirmation_json"]:
                if row["confirmation_json"] != serialized:
                    raise BatchError("该批次已确认；不能改变计划或条件。修改须新建批次", "confirmation_conflict", 409)
                self.conn.execute("COMMIT")
                return True
            if row["status"] != "DRAFT":
                raise BatchError("此批次不能再确认", "invalid_batch_state", 409)
            budget = money_cents(canonical["constraints"]["total_budget"], "累计预算")
            floor = money_cents(canonical["constraints"]["min_balance"], "最低余额")
            days = canonical["constraints"]["valid_days"]
            stamp = iso(now())
            deadline = iso(now() + timedelta(days=days))
            fingerprint = hashlib.sha256(serialized.encode()).hexdigest()
            for position, p in enumerate(canonical["plans"]):
                amount = money_cents(p["amount"], "金额")
                # 每笔金额是单次授权上限，另有全批共享预算；不开放任意付款API。
                a = self.engine._insert_authorization(customer_id="C001", payee=p["payee"], budget_cents=amount,
                    min_balance_cents=floor, valid_days=days, active=True, confirmed=True,
                    source_text=draft["source_text"], parser=draft["parser"] + "+batch-confirmed")
                self.conn.execute("UPDATE authorization SET valid_until=? WHERE id=?", (deadline, a["id"]))
                self.conn.execute("INSERT INTO batch_plan(batch_id,position,plan_id,payee,amount_cents,reference,authorization_id,request_id) VALUES(?,?,?,?,?,?,?,?)",
                                  (batch_id, position, p["id"], p["payee"], amount, p["reference"], a["id"], batch_id + f"-PAY-{position+1}"))
            self.conn.execute("UPDATE batch SET status='CONFIRMED',confirmation_json=?,confirmation_hash=?,total_budget_cents=?,min_balance_cents=?,valid_until=?,confirmed_at=? WHERE id=?",
                              (serialized, fingerprint, budget, floor, deadline, stamp, batch_id))
            self.event(batch_id, "batch_confirmed", {"confirmation_hash": fingerprint, "conditions": canonical})
            self.conn.execute("COMMIT")
            return False
        except Exception:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def _precheck_reject(self, p, code, reason):
        balance = self.conn.execute("SELECT balance_cents FROM account WHERE id=1").fetchone()[0]
        return {"request_id": p["request_id"], "authorization_id": p["authorization_id"], "payee": p["payee"],
                "amount": yuan(p["amount_cents"]), "result": "拒绝", "decision": "REJECT", "status": "REJECTED",
                "reason_code": code, "reason": reason, "balance_before": yuan(balance), "balance_after": yuan(balance),
                "checks": [{"rule": code, "label": reason, "status": "fail", "detail": "本笔及后续计划未扣款"}], "recorded": False, "replayed": False, "debited_this_attempt": False}

    def execute(self, batch_id, owner):
        """同步自动执行；每笔都有确定性request_id，中断后同批次恢复。"""
        while True:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                b = self.row(batch_id, owner)
                if b["status"] not in ("CONFIRMED", "RUNNING"):
                    self.conn.execute("COMMIT")
                    return self.get(batch_id, owner)
                p = self.conn.execute("SELECT * FROM batch_plan WHERE batch_id=? AND position=?", (batch_id, b["next_index"])).fetchone()
                if p is None:
                    self.conn.execute("UPDATE batch SET status='COMPLETED' WHERE id=?", (batch_id,))
                    self.event(batch_id, "batch_completed", {"used": yuan(b["used_cents"])})
                    self.conn.execute("COMMIT")
                    return self.get(batch_id, owner)
                self.conn.execute("UPDATE batch SET status='RUNNING' WHERE id=?", (batch_id,))
                if p["status"] != "PENDING":
                    raise BatchError("批次进度与计划状态不一致，已停止执行", "inconsistent_progress", 409)
                if b["used_cents"] + p["amount_cents"] > b["total_budget_cents"]:
                    r = self._precheck_reject(p, "batch_budget_exceeded", "付款会超出本批累计预算")
                elif p["reference"] and self.conn.execute("SELECT 1 FROM settled_reference WHERE payee=? AND reference=?", (p["payee"], p["reference"])).fetchone():
                    r = self._precheck_reject(p, "duplicate_bill_reference", "该收款人和账单标识已有成功付款，请核对")
                else:
                    r = self.engine.process_payment(request_id=p["request_id"], authorization_id=p["authorization_id"],
                                                    payee=p["payee"], amount=yuan(p["amount_cents"]))
                    r["decision"] = {"通过": "PASS", "暂停": "PAUSE", "拒绝": "REJECT"}[r["result"]]
                    r["debited_this_attempt"] = r["result"] == PASS and not r.get("replayed") and not r.get("conflict")
                # 不只依靠内存队列：结果、预算与进度和实际扣款在同一外层事务。
                self.conn.execute("UPDATE batch_plan SET status=?,result_json=? WHERE batch_id=? AND position=?",
                                  (r["status"], json.dumps(r, ensure_ascii=False), batch_id, p["position"]))
                paid = r["decision"] == "PASS" and not r.get("conflict")
                self.conn.execute("UPDATE batch SET used_cents=used_cents+?,next_index=?,status=? WHERE id=?",
                                  (p["amount_cents"] if paid else 0, p["position"] + 1, "RUNNING" if paid else "PAUSED" if r["decision"] == "PAUSE" else "REJECTED", batch_id))
                if paid and p["reference"]:
                    self.conn.execute("INSERT INTO settled_reference(payee,reference,request_id) VALUES(?,?,?)", (p["payee"], p["reference"], p["request_id"]))
                self.event(batch_id, "plan_evaluated", {"position": p["position"], "request_id": p["request_id"], "decision": r["decision"], "reason_code": r["reason_code"]})
                self.conn.execute("COMMIT")
                if not paid:
                    return self.get(batch_id, owner)
            except Exception:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise

    def cancel(self, batch_id, owner):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            b = self.row(batch_id, owner)
            if b["status"] == "COMPLETED":
                raise BatchError("该批次已经完成，不能撤销已完成付款", "already_completed", 409)
            self.conn.execute("UPDATE authorization SET active=0 WHERE id IN (SELECT authorization_id FROM batch_plan WHERE batch_id=?)", (batch_id,))
            self.conn.execute("UPDATE batch_plan SET status='CANCELLED' WHERE batch_id=? AND status='PENDING'", (batch_id,))
            self.conn.execute("UPDATE batch SET status='CANCELLED' WHERE id=?", (batch_id,))
            if b["status"] != "CANCELLED":
                self.event(batch_id, "batch_cancelled", {"message": "未执行计划取消，已成功的付款保留"})
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self.get(batch_id, owner)
