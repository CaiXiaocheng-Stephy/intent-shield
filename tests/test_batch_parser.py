import copy
import unittest
from unittest.mock import patch
from ai_client import AIError
from batch_parser import validate_output, extract_batch, manual_draft
from fixtures import SOURCE, output


class ParserTests(unittest.TestCase):
    def test_three_requirements_three_plans(self):
        d=validate_output(SOURCE, output())
        self.assertEqual(d["requirement_count"],3)
        self.assertEqual(d["payment_plan_count"],3)
        self.assertEqual(d["status"],"READY")

    def test_excluded_requirement_is_not_a_payment(self):
        m=output();source=SOURCE+"不要交房租。"
        m["requirements"].append({"kind":"excluded","evidence":"不要交房租","payee":{"value":None,"evidence":None},"amount":{"value":None,"evidence":None},"reference":{"value":None,"evidence":None},"issue":"明确排除"})
        d=validate_output(source,m)
        self.assertEqual((d["requirement_count"],d["payment_plan_count"],d["excluded_count"]),(4,3,1))
        self.assertFalse(d["blocking_issues"])

    def test_missing_amount_not_invented(self):
        m=output();m["requirements"][0]["amount"]={"value":None,"evidence":None}
        d=validate_output(SOURCE,m)
        self.assertIsNone(d["plans"][0]["amount"])
        self.assertEqual(d["status"],"NEEDS_INPUT")

    def test_missing_global_conditions_stay_empty(self):
        m=output();m["constraints"]={k:{"value":None,"evidence":None} for k in m["constraints"]}
        d=validate_output(SOURCE,m)
        self.assertTrue(all(v is None for v in d["constraints"].values()))

    def test_single_amount_is_not_automatically_total_budget(self):
        m=output();m["constraints"]["total_budget"]={"value":None,"evidence":None}
        self.assertIsNone(validate_output(SOURCE,m)["constraints"]["total_budget"])

    def test_number_without_evidence_rejected(self):
        m=output();m["requirements"][0]["amount"]["value"]="900"
        with self.assertRaises(AIError):validate_output(SOURCE,m)

    def test_evidence_must_be_in_own_requirement(self):
        m=output();m["requirements"][0]["amount"]={"value":"200","evidence":"200元"}
        with self.assertRaises(AIError):validate_output(SOURCE,m)

    def test_fabricated_requirement_rejected(self):
        m=output();m["requirements"][0]["evidence"]="交保险费900元"
        with self.assertRaises(AIError):validate_output(SOURCE,m)

    def test_invented_payee_rejected(self):
        m=output();m["requirements"][0]["payee"]["value"]="另一家公司"
        with self.assertRaises(AIError):validate_output(SOURCE,m)

    def test_hallucinated_count_field_rejected(self):
        m=output();m["requirement_count"]=99
        with self.assertRaises(AIError):validate_output(SOURCE,m)

    def test_too_many_requirements_not_silently_truncated(self):
        m=output();m["requirements"]*=8
        with self.assertRaises(AIError):validate_output(SOURCE,m)

    def test_zero_payment_blocks(self):
        m=output();m["requirements"][0]["evidence"]="电费0元";m["requirements"][0]["amount"]={"value":"0","evidence":"0元"}
        self.assertEqual(validate_output(SOURCE.replace("电费500元","电费0元"),m)["status"],"BLOCKED")

    def test_negative_intent_blocks_even_valid_fields(self):
        m=output();m["intent"]="not_authorize"
        self.assertEqual(validate_output(SOURCE,m)["status"],"BLOCKED")

    def test_negation_omitted_from_local_quote_cannot_authorize(self):
        d=validate_output("不要交电费500元。"+SOURCE,output())
        self.assertTrue(any(x["code"]=="negation_scope_conflict" for x in d["blocking_issues"]))

    def test_omitted_known_recipient_detected(self):
        m=output();m["requirements"].pop()
        self.assertTrue(any(x["code"]=="possible_omitted_requirement" for x in validate_output(SOURCE,m)["blocking_issues"]))

    def test_future_date_blocks(self):
        self.assertEqual(validate_output(SOURCE+"明天再付款",output())["status"],"BLOCKED")

    def test_recurring_conditions_block(self):
        self.assertEqual(validate_output(SOURCE+"以后每月都这样付",output())["status"],"BLOCKED")

    def test_currency_not_silently_converted(self):
        self.assertEqual(validate_output(SOURCE+"金额使用港币",output())["status"],"BLOCKED")

    def test_model_reported_extra_condition_blocks(self):
        m=output();m["unsupported_conditions"]=[{"evidence":"到账时付款","reason":"不支持事件触发"}]
        self.assertEqual(validate_output(SOURCE+"到账时付款",m)["status"],"BLOCKED")

    def test_unknown_requirement_preserved_and_blocked(self):
        m=output();m["requirements"].append({"kind":"unsupported","evidence":"查余额","payee":{"value":None,"evidence":None},"amount":{"value":None,"evidence":None},"reference":{"value":None,"evidence":None},"issue":"不支持账户查询指令"})
        d=validate_output(SOURCE+"查余额",m)
        self.assertEqual(d["requirement_count"],4)
        self.assertEqual(d["status"],"BLOCKED")

    def test_global_role_conflict_requires_manual_review(self):
        m=output();m["constraints"]["total_budget"]={"value":"3000","evidence":"保留3000元"}
        self.assertIsNone(validate_output(SOURCE,m)["constraints"]["total_budget"])

    def test_month_does_not_become_thirty_days(self):
        m=output();m["constraints"]["valid_days"]={"value":30,"evidence":"授权有效一个月"}
        with self.assertRaises(AIError):validate_output(SOURCE.replace("授权有效1天","授权有效一个月"),m)

    def test_manual_mode_not_claimed_as_ai(self):
        d=manual_draft("填写水费和电费计划")
        self.assertEqual(d["parser"],"manual")
        self.assertEqual(d["plans"],[])

    def test_metadata_and_raw_output_retained(self):
        with patch("batch_parser.request_json",return_value=(output(),{"prompt_version":"fixture"})):
            d=extract_batch(SOURCE,{})
        self.assertEqual(d["model_output"],output())
        self.assertEqual(d["ai"]["prompt_version"],"fixture")
