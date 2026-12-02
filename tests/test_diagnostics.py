import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
from urllib.error import HTTPError
from ai_client import AIError, request_json
from app import create_app
from batch_parser import validate_output, extract_batch, system_prompt
from diagnostics import safe_data
from fixtures import SOURCE, output, envelope
from intent_shield import Ledger


class DiagnosticTests(unittest.TestCase):
    def assert_issue(self,m,path,code):
        with self.assertRaises(AIError) as result:validate_output(SOURCE,m)
        issues=result.exception.details["issues"]
        self.assertTrue(any(x["path"]==path and x["code"]==code for x in issues),issues)
        self.assertTrue(all(x.get("suggestion") and x.get("expected") for x in issues))
        return result.exception

    def test_missing_schema_field_is_named(self):
        m=output();del m["requirements"][1]["amount"]
        e=self.assert_issue(m,"requirements[1]","missing_keys")
        self.assertIn("amount",json.dumps(e.details,ensure_ascii=False))

    def test_actual_amount_and_evidence_mismatch_named(self):
        m=output();m["requirements"][1]["amount"]["value"]="9999"
        e=self.assert_issue(m,"requirements[1].amount.value","number_not_grounded")
        self.assertEqual(e.details["issues"][0]["actual"],"9999")

    def test_multiple_independent_issues_collected(self):
        m=output();m["requirements"][0]["amount"]["value"]="9999";m["constraints"]["valid_days"]["value"]=366
        with self.assertRaises(AIError) as e:validate_output(SOURCE,m)
        self.assertEqual(len(e.exception.details["issues"]),2)

    def test_wrong_requirement_quote_is_identified(self):
        m=output();m["requirements"][0]["amount"]={"value":"200","evidence":"200元"}
        self.assert_issue(m,"requirements[0].amount.evidence","evidence_wrong_requirement")

    def test_invented_quote_is_identified(self):
        m=output();m["constraints"]["total_budget"]["evidence"]="最高预算为1000元"
        self.assert_issue(m,"constraints.total_budget.evidence","evidence_not_in_source")

    def test_missing_evidence_is_identified(self):
        m=output();m["requirements"][0]["amount"]["evidence"]=None
        self.assert_issue(m,"requirements[0].amount.evidence","evidence_missing")

    def test_extra_keys_not_generic_failure(self):
        m=output();m["balance"]=9000
        self.assert_issue(m,"$","extra_keys")

    def test_native_json_amount_safely_normalized(self):
        m=output();m["requirements"][0]["amount"]["value"]=500
        d=validate_output(SOURCE,m)
        self.assertEqual(d["plans"][0]["amount"],"500")
        self.assertTrue(d["normalizations"])
        self.assertEqual(m["requirements"][0]["amount"]["value"],500)

    def test_numeric_days_string_safely_normalized(self):
        m=output();m["constraints"]["valid_days"]["value"]="1"
        self.assertEqual(validate_output(SOURCE,m)["constraints"]["valid_days"],1)

    def test_boolean_amount_still_rejected(self):
        m=output();m["requirements"][0]["amount"]["value"]=True
        self.assert_issue(m,"requirements[0].amount.value","invalid_money_format")

    def test_numeric_json_not_used_without_evidence(self):
        m=output();m["requirements"][0]["amount"]["value"]=900
        self.assert_issue(m,"requirements[0].amount.value","number_not_grounded")

    def test_native_json_excessive_precision_not_silently_rounded(self):
        m=output();m["requirements"][0]["amount"]["value"]=500.123
        self.assert_issue(m,"requirements[0].amount.value","invalid_money_format")

    def test_model_feedback_separate_from_local_feedback(self):
        m=output();m["feedback"]={"summary":"已拆分3笔，请核对保留余额。","questions":["至少保留多少澳门元？"]};m["constraints"]["min_balance"]={"value":None,"evidence":None}
        d=validate_output(SOURCE,m)
        self.assertEqual(d["feedback"]["model_summary"],m["feedback"]["summary"])
        self.assertTrue(any(x["path"]=="constraints.min_balance" for x in d["feedback"]["issues"]))
        self.assertIsNone(d["constraints"]["min_balance"])

    def test_model_omission_not_presented_as_user_omission(self):
        m=output();m["constraints"]["min_balance"]={"value":None,"evidence":None}
        d=validate_output(SOURCE,m)
        issue=next(x for x in d["feedback"]["issues"] if x["path"]=="constraints.min_balance")
        self.assertIn("不代表你没有提供",issue["message"])

    def test_malformed_feedback_is_explained(self):
        m=output();m["feedback"]={"summary":[],"questions":"错误类型"}
        self.assert_issue(m,"feedback.summary","invalid_feedback")

    def test_error_keeps_model_and_prompt_provenance(self):
        m=output();m["requirements"][0]["amount"]["value"]="9999"
        with patch("batch_parser.request_json",return_value=(m,{"configured_model":"fixture","prompt_version":"v2"})),self.assertRaises(AIError) as e:
            extract_batch(SOURCE,{})
        self.assertEqual(e.exception.details["ai"]["configured_model"],"fixture")
        self.assertIn("9999",e.exception.details["model_output"])

    def test_secret_redaction_is_recursive(self):
        key="dummy-private-token"
        value={"message":key,"nested":[{"actual":"sk-12345678901234567890"}]}
        sanitized=json.dumps(safe_data(value,key))
        self.assertNotIn(key,sanitized);self.assertNotIn("sk-12345678901234567890",sanitized)

    def test_api_error_has_safe_diagnostics_and_no_business_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/"test.sqlite3")
            app=create_app({"DATABASE":path,"SECRET_KEY":"test-only","AI_API_KEY":"dummy-private-token"});client=app.test_client();csrf=client.get("/api/session").json["data"]["csrf_token"]
            m=output();m["extra"]= "dummy-private-token"
            with patch("batch_parser.request_json",return_value=(m,{"configured_model":"fixture"})):
                r=client.post("/api/batches",json={"text":SOURCE,"mode":"ai","external_processing_accepted":True},headers={"X-CSRF-Token":csrf})
            self.assertEqual(r.status_code,502)
            self.assertIn("issues",r.json["error"]["details"])
            self.assertTrue(r.json["error"]["details"]["diagnostic_id"].startswith("DIAG-"))
            self.assertNotIn("dummy-private-token",json.dumps(r.json))
            e=Ledger(path,initialize=False)
            try:
                self.assertEqual(e.conn.execute("SELECT COUNT(*) FROM batch").fetchone()[0],0)
                self.assertEqual(e.conn.execute("SELECT COUNT(*) FROM payment").fetchone()[0],0)
            finally:e.close()

    def test_provider_error_reason_retained_without_echoing_key_in_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            key="dummy-private-token";app=create_app({"DATABASE":str(Path(tmp)/"test.sqlite3"),"SECRET_KEY":"test-only","AI_API_KEY":key,"AI_BASE_URL":"https://model.example/v1","AI_MODEL":"fixture"})
            c=app.test_client();token=c.get("/api/session").json["data"]["csrf_token"]
            opener=MagicMock();raw=json.dumps({"error":{"message":"Invalid model: "+key,"code":"invalid_model"}}).encode()
            opener.open.side_effect=HTTPError("https://model.example/v1",400,"bad",{},io.BytesIO(raw))
            with patch("ai_client.build_opener",return_value=opener):
                r=c.post("/api/batches",json={"text":SOURCE,"mode":"ai","external_processing_accepted":True},headers={"X-CSRF-Token":token})
            self.assertEqual(r.json["error"]["details"]["origin"],"provider")
            self.assertIn("invalid_model",json.dumps(r.json));self.assertNotIn(key,json.dumps(r.json))

    def test_deepseek_thinking_disabled_only_for_official_host(self):
        for base,expected in (("https://api.deepseek.com",True),("https://model.example/v1",False)):
            opener=MagicMock();opener.open.return_value.__enter__.return_value.read.return_value=envelope()
            with patch("ai_client.build_opener",return_value=opener):
                request_json(SOURCE,{"AI_BASE_URL":base,"AI_API_KEY":"dummy","AI_MODEL":"fixture"},system_prompt())
            sent=json.loads(opener.open.call_args.args[0].data)
            self.assertEqual("thinking" in sent,expected)
            if expected:self.assertEqual(sent["thinking"],{"type":"disabled"})

    def test_json_parse_error_includes_position(self):
        opener=MagicMock();opener.open.return_value.__enter__.return_value.read.return_value=envelope(choices=[{"finish_reason":"stop","message":{"content":'{"intent":}'}}])
        with patch("ai_client.build_opener",return_value=opener),self.assertRaises(AIError) as e:
            request_json(SOURCE,{"AI_BASE_URL":"https://model.example/v1","AI_API_KEY":"dummy","AI_MODEL":"fixture"},system_prompt())
        self.assertEqual(e.exception.details["stage"],"model_json")
        self.assertIn("第1行",e.exception.message)
