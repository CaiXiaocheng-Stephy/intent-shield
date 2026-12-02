import copy
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from app import create_app
from batch_service import BatchService, BatchError
from batch_parser import validate_output, manual_draft
from intent_shield import Ledger, iso, now
from datetime import timedelta
from fixtures import SOURCE, output, confirmation


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=str(Path(self.tmp.name)/"test.sqlite3")
        self.config={"TESTING":True,"DATABASE":self.path,"SECRET_KEY":"test-only","AI_BASE_URL":"","AI_API_KEY":"","AI_MODEL":""}
        self.app=create_app(self.config);self.client=self.app.test_client()
        self.csrf=self.client.get("/api/session").json["data"]["csrf_token"]
        with self.client.session_transaction() as s:self.owner=s["owner"]
        self.risk=patch("intent_shield.risk_score",return_value=0);self.risk.start();self.addCleanup(self.risk.stop)

    def engine(self):
        e=Ledger(self.path,initialize=False);self.addCleanup(e.close);return e

    def service(self):return BatchService(self.engine())

    def draft(self,model=None,source=SOURCE):
        d=validate_output(source,model or output());d["ai"]={"configured_model":"fixture","prompt_version":"fixture","latency_ms":1};d["model_output"]=model or output()
        return self.service().create(self.owner,d)

    def post(self,path,data):return self.client.post(path,json=data,headers={"X-CSRF-Token":self.csrf})
    def confirm(self,b,data=None):return self.post(f"/api/batches/{b['id']}/confirm",data or confirmation())
    def balance(self):return self.client.get("/api/state").json["data"]["account"]["balance"]

    def test_assets_and_headers(self):
        for path in ("/","/static/app.js","/static/style.css"):
            r=self.client.get(path);self.assertEqual(r.status_code,200);self.assertIn("script-src 'self'",r.headers["Content-Security-Policy"]);r.close()

    def test_no_chain_tables_or_initial_auth(self):
        conn=self.engine().conn
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM authorization").fetchone()[0],0)
        self.assertNotIn("sim_block",{r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")})

    def test_draft_never_debits(self):
        b=self.draft();self.assertEqual(b["status"],"DRAFT");self.assertEqual(self.balance(),"5000.00")
        self.assertEqual(self.engine().conn.execute("SELECT COUNT(*) FROM authorization").fetchone()[0],0)

    def test_one_confirmation_automatically_executes_all(self):
        b=self.draft();r=self.confirm(b);self.assertEqual(r.status_code,200,r.json)
        d=r.json["data"];self.assertEqual(d["status"],"COMPLETED");self.assertEqual(d["paid_count"],3)
        self.assertEqual(self.balance(),"4150.00");self.assertEqual(d["used"],"850.00")

    def test_duplicate_confirmation_never_double_debits(self):
        b=self.draft();a=self.confirm(b).json["data"];r=self.confirm(b).json["data"]
        self.assertTrue(r["confirmation_replayed"]);self.assertEqual(a["confirmation_hash"],r["confirmation_hash"])
        self.assertEqual(self.balance(),"4150.00");self.assertEqual(self.engine().conn.execute("SELECT COUNT(*) FROM payment").fetchone()[0],3)

    def test_resume_completed_is_noop(self):
        b=self.draft();self.confirm(b)
        r=self.post(f"/api/batches/{b['id']}/resume",{})
        self.assertEqual(r.json["data"]["paid_count"],3);self.assertEqual(self.balance(),"4150.00")

    def test_missing_explicit_confirmation_rejected(self):
        b=self.draft();data=confirmation();data["accepted"]=False
        self.assertEqual(self.confirm(b,data).status_code,400);self.assertEqual(self.balance(),"5000.00")

    def test_unconfirmed_resume_rejected(self):
        b=self.draft();self.assertEqual(self.post(f"/api/batches/{b['id']}/resume",{}).status_code,409)

    def test_other_session_cannot_confirm_or_view(self):
        b=self.draft();other=self.app.test_client();token=other.get("/api/session").json["data"]["csrf_token"]
        self.assertEqual(other.get(f"/api/batches/{b['id']}").status_code,404)
        self.assertEqual(other.post(f"/api/batches/{b['id']}/confirm",json=confirmation(),headers={"X-CSRF-Token":token}).status_code,404)

    def test_csrf_required(self):
        b=self.draft();self.assertEqual(self.client.post(f"/api/batches/{b['id']}/confirm",json=confirmation()).status_code,403)

    def test_ai_plan_count_cannot_be_silently_reduced(self):
        b=self.draft();data=confirmation();data["plans"].pop()
        self.assertEqual(self.confirm(b,data).status_code,409);self.assertEqual(self.balance(),"5000.00")

    def test_plan_order_cannot_change_implicitly(self):
        b=self.draft();data=confirmation();data["plans"].reverse()
        self.assertEqual(self.confirm(b,data).status_code,409)

    def test_changed_confirmed_amount_rejected(self):
        b=self.draft();self.confirm(b);data=confirmation();data["plans"][0]["amount"]="499"
        self.assertEqual(self.confirm(b,data).status_code,409);self.assertEqual(self.balance(),"4150.00")

    def test_missing_and_invalid_amounts_rejected(self):
        b=self.draft()
        for value in (None,"",0,"-1","NaN","Infinity","1.234",True,"1e2"):
            with self.subTest(value=value):
                data=confirmation();data["plans"][0]["amount"]=value
                self.assertEqual(self.confirm(b,data).status_code,400)
        self.assertEqual(self.balance(),"5000.00")

    def test_invalid_days_rejected(self):
        b=self.draft()
        for value in (0,366,True,1.2,"1"):
            data=confirmation();data["constraints"]["valid_days"]=value
            self.assertEqual(self.confirm(b,data).status_code,400)

    def test_total_budget_is_shared_not_per_plan(self):
        b=self.draft();data=confirmation();data["constraints"]["total_budget"]="800"
        self.assertEqual(self.confirm(b,data).json["error"]["code"],"planned_over_budget")
        self.assertEqual(self.balance(),"5000.00")

    def test_exact_budget_and_floor_boundary(self):
        b=self.draft();data=confirmation();data["constraints"].update(total_budget="850",min_balance="4150")
        self.assertEqual(self.confirm(b,data).json["data"]["status"],"COMPLETED");self.assertEqual(self.balance(),"4150.00")

    def test_latest_balance_and_stop_after_pause(self):
        b=self.draft();self.engine().conn.execute("UPDATE account SET balance_cents=360000 WHERE id=1")
        d=self.confirm(b).json["data"]
        self.assertEqual(d["status"],"PAUSED");self.assertEqual(d["paid_count"],1);self.assertEqual(d["used"],"500.00")
        self.assertEqual([p["status"] for p in d["plans"]],["SETTLED","PAUSED","PENDING"])
        self.assertEqual(self.balance(),"3100.00")
        self.confirm(b);self.assertEqual(self.balance(),"3100.00")

    def test_toy_high_risk_pause(self):
        b=self.draft()
        with patch("intent_shield.risk_score",return_value=50):d=self.confirm(b).json["data"]
        self.assertEqual(d["status"],"PAUSED");self.assertEqual(d["paid_count"],0);self.assertEqual(self.balance(),"5000.00")

    def test_expired_authorization_before_resume(self):
        b=self.draft();s=self.service();s.confirm(b["id"],self.owner,confirmation())
        s.conn.execute("UPDATE authorization SET valid_until=?",(iso(now()-timedelta(days=1)),))
        d=s.execute(b["id"],self.owner)
        self.assertEqual(d["status"],"REJECTED");self.assertEqual(d["plans"][0]["result"]["reason_code"],"authorization_expired")
        self.assertEqual(self.balance(),"5000.00")

    def test_revoked_plan_before_execution(self):
        b=self.draft();s=self.service();s.confirm(b["id"],self.owner,confirmation());s.conn.execute("UPDATE authorization SET active=0")
        self.assertEqual(s.execute(b["id"],self.owner)["status"],"REJECTED");self.assertEqual(self.balance(),"5000.00")

    def test_cancel_confirmed_but_not_yet_executed(self):
        b=self.draft();s=self.service();s.confirm(b["id"],self.owner,confirmation());s.cancel(b["id"],self.owner)
        d=s.execute(b["id"],self.owner);self.assertEqual(d["status"],"CANCELLED");self.assertEqual(self.balance(),"5000.00")

    def test_cancel_draft_never_authorizes(self):
        b=self.draft();self.post(f"/api/batches/{b['id']}/cancel",{"accepted":True})
        self.assertEqual(self.confirm(b).status_code,409);self.assertEqual(self.balance(),"5000.00")

    def test_completed_batch_cannot_be_reversed(self):
        b=self.draft();self.confirm(b)
        self.assertEqual(self.post(f"/api/batches/{b['id']}/cancel",{"accepted":True}).status_code,409)

    def test_pause_then_cancel_preserves_paid_items(self):
        b=self.draft();self.engine().conn.execute("UPDATE account SET balance_cents=360000 WHERE id=1")
        self.confirm(b);d=self.post(f"/api/batches/{b['id']}/cancel",{"accepted":True}).json["data"]
        self.assertEqual([p["status"] for p in d["plans"]],["SETTLED","PAUSED","CANCELLED"]);self.assertEqual(self.balance(),"3100.00")

    def test_blocked_draft_cannot_be_completed_by_filling_fields(self):
        m=output();m["intent"]="not_authorize";b=self.draft(m)
        self.assertEqual(self.confirm(b).status_code,409);self.assertEqual(self.balance(),"5000.00")

    def test_missing_fields_can_be_completed_once_by_customer(self):
        m=output();m["requirements"][0]["amount"]={"value":None,"evidence":None};b=self.draft(m)
        self.assertEqual(b["draft"]["status"],"NEEDS_INPUT")
        self.assertEqual(self.confirm(b).json["data"]["paid_count"],3)

    def test_atomic_rollback_when_progress_event_fails(self):
        b=self.draft();s=self.service();s.confirm(b["id"],self.owner,confirmation())
        with patch.object(s,"event",side_effect=RuntimeError("injected write failure")):
            with self.assertRaises(RuntimeError):s.execute(b["id"],self.owner)
        self.assertEqual(self.balance(),"5000.00");self.assertEqual(s.conn.execute("SELECT COUNT(*) FROM payment").fetchone()[0],0)
        self.assertEqual(s.conn.execute("SELECT SUM(used_cents) FROM authorization").fetchone()[0],0)
        self.assertEqual(s.get(b["id"],self.owner)["next_index"],0)
        self.assertEqual(s.execute(b["id"],self.owner)["paid_count"],3)

    def test_crash_after_one_payment_and_restart_resume(self):
        b=self.draft();s=self.service();s.confirm(b["id"],self.owner,confirmation());original=s.event
        def fail_second(batch_id,action,payload):
            if action=="plan_evaluated" and payload["position"]==1:raise RuntimeError("injected interruption")
            return original(batch_id,action,payload)
        with patch.object(s,"event",side_effect=fail_second):
            with self.assertRaises(RuntimeError):s.execute(b["id"],self.owner)
        self.assertEqual(self.balance(),"4500.00");self.assertEqual(s.get(b["id"],self.owner)["next_index"],1)
        restarted=create_app(self.config);other=restarted.test_client()
        with other.session_transaction() as sess:sess["owner"]=self.owner;sess["csrf"]="restarted-token"
        r=other.post(f"/api/batches/{b['id']}/resume",json={},headers={"X-CSRF-Token":"restarted-token"})
        self.assertEqual(r.json["data"]["paid_count"],3);self.assertEqual(self.balance(),"4150.00")
        self.assertEqual(s.conn.execute("SELECT COUNT(*) FROM payment").fetchone()[0],3)

    def test_parallel_confirmation_and_execution_no_double_debit(self):
        b=self.draft();barrier=threading.Barrier(5)
        def worker(_):
            e=Ledger(self.path,initialize=False);s=BatchService(e)
            try:barrier.wait();s.confirm(b["id"],self.owner,confirmation());return s.execute(b["id"],self.owner)["status"]
            finally:e.close()
        with ThreadPoolExecutor(max_workers=5) as pool:results=list(pool.map(worker,range(5)))
        self.assertTrue(all(r=="COMPLETED" for r in results));self.assertEqual(self.balance(),"4150.00")
        self.assertEqual(self.engine().conn.execute("SELECT COUNT(*) FROM authorization").fetchone()[0],3)

    def test_duplicate_same_payee_amount_requires_distinct_references(self):
        b=self.service().create(self.owner,manual_draft("手工填写付款计划"));data=confirmation();data["plans"]=[data["plans"][0],{**data["plans"][0],"id":"different"}]
        self.assertEqual(self.confirm(b,data).status_code,400)
        data["plans"][0]["reference"]="十月";data["plans"][1]["reference"]="十一月"
        self.assertEqual(self.confirm(b,data).json["data"]["paid_count"],2)

    def test_repeated_settled_bill_reference_blocks_new_batch(self):
        data=confirmation();data["plans"][0]["reference"]="账单001";data["constraints"]["min_balance"]="0"
        b=self.draft();self.confirm(b,data);second=self.draft();d=self.confirm(second,data).json["data"]
        self.assertEqual(d["status"],"REJECTED");self.assertEqual(d["paid_count"],0)
        self.assertEqual(d["plans"][0]["result"]["reason_code"],"duplicate_bill_reference");self.assertEqual(self.balance(),"4150.00")

    def test_shared_budget_checked_again_at_execution(self):
        b=self.draft();s=self.service();s.confirm(b["id"],self.owner,confirmation())
        s.conn.execute("UPDATE batch SET total_budget_cents=60000 WHERE id=?",(b["id"],))
        d=s.execute(b["id"],self.owner);self.assertEqual(d["status"],"REJECTED");self.assertEqual(d["paid_count"],1)
        self.assertEqual(d["used"],"500.00");self.assertEqual(self.balance(),"4500.00")

    def test_export_includes_source_confirmed_plan_and_events(self):
        b=self.draft();self.confirm(b);e=self.client.get(f"/api/batches/{b['id']}/export").json
        expected=confirmation()["plans"]
        for p in expected:p["amount"]=f"{float(p['amount']):.2f}"
        self.assertEqual(e["batch"]["draft"]["source_text"],SOURCE);self.assertEqual(e["batch"]["confirmation"]["plans"],expected)
        self.assertEqual(sum(x["action"]=="batch_confirmed" for x in e["events"]),1)

    def test_get_never_executes_confirmed_batch(self):
        b=self.draft();self.service().confirm(b["id"],self.owner,confirmation())
        self.client.get(f"/api/batches/{b['id']}");self.client.get("/api/state");self.client.get(f"/api/batches/{b['id']}/export")
        self.assertEqual(self.balance(),"5000.00")

    def test_old_nonempty_database_is_not_silently_reused(self):
        other=str(Path(self.tmp.name)/"old.sqlite3");e=Ledger(other);e.close()
        with self.assertRaises(ValueError):create_app({**self.config,"DATABASE":other})
