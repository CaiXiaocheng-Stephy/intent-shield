"""协议测试样本；不是独立真实模型准确率测试集。"""
import json

SOURCE = "帮我交电费500元、水费200元、网费150元，本批总预算1000元，账户至少保留3000元，授权有效1天，现在确认后付款。"


def output():
    return {"intent": "authorize", "requirements": [
        {"kind": "payment", "evidence": f"{name}{amount}元", "payee": {"value": name, "evidence": name},
         "amount": {"value": amount, "evidence": amount + "元"}, "reference": {"value": None, "evidence": None}, "issue": None}
        for name, amount in (("电费", "500"), ("水费", "200"), ("网费", "150"))],
        "constraints": {"total_budget": {"value": "1000", "evidence": "本批总预算1000元"},
                        "min_balance": {"value": "3000", "evidence": "账户至少保留3000元"},
                        "valid_days": {"value": 1, "evidence": "授权有效1天"}}, "unsupported_conditions": []}


def envelope(model=None, **updates):
    value={"model": "local-fixture", "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(model or output(), ensure_ascii=False)}}],
           "usage": {"prompt_tokens": 150, "completion_tokens": 250, "total_tokens": 400}}
    value.update(updates)
    return json.dumps(value, ensure_ascii=False).encode()


def confirmation():
    return {"accepted": True, "plans": [
        {"id": f"req-{i+1}", "payee": name, "amount": amount, "reference": ""}
        for i, (name, amount) in enumerate((("CEM电费", "500"), ("澳门自来水", "200"), ("CTM网络费", "150")))],
        "constraints": {"total_budget": "1000", "min_balance": "3000", "valid_days": 1}}
