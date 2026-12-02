import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from ai_client import AIError
from app import create_app
from fixtures import SOURCE, output, envelope, confirmation
from intent_shield import Ledger


class AIAPITests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=str(Path(self.tmp.name)/"api.sqlite3")
        self.app=create_app({"TESTING":True,"DATABASE":self.path,"SECRET_KEY":"test-only","AI_BASE_URL":"","AI_API_KEY":"","AI_MODEL":""})
        self.client=self.app.test_client();self.csrf=self.client.get("/api/session").json["data"]["csrf_token"]

    def post(self,path,data):return self.client.post(path,json=data,headers={"X-CSRF-Token":self.csrf})
    def generate(self):return self.post("/api/batches",{"text":SOURCE,"mode":"ai","external_processing_accepted":True})

    def assert_empty(self):
        e=Ledger(self.path,initialize=False)
        try:
            for table in ("batch","authorization","payment"):
                self.assertEqual(e.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0],0)
            self.assertEqual(e.conn.execute("SELECT balance_cents FROM account").fetchone()[0],500000)
        finally:e.close()

    def test_no_key_no_fake_fallback(self):
        r=self.generate();self.assertEqual(r.status_code,503);self.assertEqual(r.json["error"]["code"],"ai_not_configured");self.assert_empty()

    def test_external_consent_required(self):
        with patch("app.extract_batch") as p:r=self.post("/api/batches",{"text":SOURCE,"mode":"ai"})
        self.assertEqual(r.status_code,400);p.assert_not_called();self.assert_empty()

    def test_ai_failure_creates_nothing(self):
        with patch("app.extract_batch",side_effect=AIError("timeout","ai_timeout",504)):
            self.assertEqual(self.generate().status_code,504)
        self.assert_empty()

    def test_invalid_model_evidence_creates_nothing(self):
        m=output();m["requirements"][0]["amount"]["value"]="9999"
        with patch("batch_parser.request_json",return_value=(m,{})):
            self.assertEqual(self.generate().status_code,502)
        self.assert_empty()

    def test_manual_mode_works_without_provider(self):
        with patch("app.extract_batch") as p:r=self.post("/api/batches",{"text":"手工填写付款计划","mode":"manual"})
        p.assert_not_called();self.assertEqual(r.status_code,201);b=r.json["data"]
        with patch("intent_shield.risk_score",return_value=0):
            r=self.post(f"/api/batches/{b['id']}/confirm",confirmation())
        self.assertEqual(r.json["data"]["paid_count"],3)

    def test_long_empty_and_nonobject_requests(self):
        self.assertEqual(self.post("/api/batches",[]).status_code,400)
        for text in ("", "x"*6001):
            self.assertEqual(self.post("/api/batches",{"text":text,"mode":"manual"}).status_code,400)
        self.assert_empty()

    def test_post_resume_cannot_change_amounts(self):
        b=self.post("/api/batches",{"text":"手工填写","mode":"manual"}).json["data"]
        self.assertEqual(self.post(f"/api/batches/{b['id']}/resume",{"amount":1}).status_code,400)

    def test_real_local_http_once_to_three_plans_then_auto_payment(self):
        seen=[]
        class Model(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                seen.append({"path":self.path,"key":self.headers.get("Authorization"),"body":json.loads(self.rfile.read(int(self.headers["Content-Length"])))})
                raw=envelope();self.send_response(200);self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
        server=ThreadingHTTPServer(("127.0.0.1",0),Model);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            self.app.config.update(AI_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",AI_API_KEY="dummy-test-key",AI_MODEL="local-fixture")
            self.assertNotIn("dummy-test-key",json.dumps(self.client.get("/api/session").json))
            b=self.generate().json["data"];self.assertEqual(b["draft"]["payment_plan_count"],3)
            self.assertEqual(b["draft"]["requirement_count"],3);self.assertEqual(b["status"],"DRAFT")
            with patch("intent_shield.risk_score",return_value=0):
                r=self.post(f"/api/batches/{b['id']}/confirm",confirmation())
                self.assertEqual(r.json["data"]["paid_count"],3)
                self.post(f"/api/batches/{b['id']}/confirm",confirmation())
                self.post(f"/api/batches/{b['id']}/resume",{})
            e=self.client.get(f"/api/batches/{b['id']}/export").json
            self.assertNotIn("dummy-test-key",json.dumps(e));self.assertEqual(len(seen),1)
            self.assertEqual(seen[0]["path"],"/v1/chat/completions")
            self.assertEqual(seen[0]["body"]["messages"][1]["content"],SOURCE)
            self.assertEqual(seen[0]["key"],"Bearer dummy-test-key")
            self.assertEqual(seen[0]["body"]["max_tokens"],6000)
        finally:server.shutdown();server.server_close();thread.join(2)
