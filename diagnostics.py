"""面向客户的具体校验信息；不是模型生成的付款决策。"""
from __future__ import annotations
import copy
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from ai_client import AIError
from intent_parser import NUM, PAYEES, normalize_payee, numeric_value, parse_draft


def safe_data(value, secret=""):
    """展示/导出前脱敏，尤其不把配置Key或模型回显Key放进错误诊断。"""
    if isinstance(value, str):
        if secret:
            value = value.replace(secret, "[API_KEY已隐藏]")
        return re.sub(r"\bsk[-_][A-Za-z0-9_-]{8,}", "[API_KEY已隐藏]", value)
    if isinstance(value, dict):
        return {safe_data(str(k), secret): safe_data(v, secret) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe_data(v, secret) for v in value]
    return value


def preview(value, maximum=1200):
    try:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(type(value).__name__)
    return text if len(text) <= maximum else text[:maximum] + "…（已截断）"


def inspect_output(source, model):
    """一次收集独立问题；仅规范数值表示，不补任何缺失授权条件。"""
    issues, normalizations = [], []
    m = copy.deepcopy(model)
    def issue(path, code, message, expected, actual, suggestion, label=None):
        if len(issues) < 40:
            issues.append({"path": path, "label": label or path, "code": code, "message": message,
                           "expected": expected, "actual": preview(actual), "suggestion": suggestion,
                           "origin": "local_validator", "target": "model_output"})
    def keys(value, path, required, allowed=None):
        if not isinstance(value, dict):
            issue(path, "object_required", "模型返回的这一部分不是JSON对象", "JSON对象", value, "重新生成，让模型按固定结构输出。")
            return False
        missing = sorted(required-set(value))
        extra = sorted(set(value)-(allowed or required))
        if missing:
            issue(path, "missing_keys", "模型漏掉了规定的JSON字段", "必须包含："+"、".join(sorted(required)), {"缺少": missing}, "这是模型输出结构缺失，不等于用户没写这些条件；请重新生成。")
        if extra:
            issue(path, "extra_keys", "模型返回了协议之外的字段", "仅允许："+"、".join(sorted(allowed or required)), {"多出": extra}, "重新生成，模型应把解释写入feedback，不能自创付款字段。")
        return not missing
    def quote(value, path, within, label):
        if not isinstance(value, str) or not value.strip():
            issue(path, "evidence_missing", "模型给出了字段值，却没有可核对的原话证据", "原文中的连续文字片段", value, "重新生成并要求模型引用原话，不能自行补证据。", label)
            return False
        if len(value)>3000:
            issue(path, "evidence_too_long", "原话证据过长", "不超过3000字的相关片段", value, "重新生成，引用与该字段直接相关的短片段。", label)
            return False
        if value not in source:
            issue(path, "evidence_not_in_source", "这段所谓原话在你的输入中找不到，可能被模型改写或编造", "逐字复制输入中的连续片段", value, "重新生成；证据不能用同义改写替代原文。", label)
            return False
        if value not in within:
            issue(path, "evidence_wrong_requirement", "证据属于输入的其他部分，不在这一笔需求的原话范围内", "应在此需求内："+preview(within,300), value, "重新生成，让每笔金额对应自己的需求，不能借用其他账单的金额。", label)
            return False
        return True
    def datum(item, key, path, within, label):
        if not keys(item,path,{"value","evidence"}):
            return
        value,evidence=item["value"],item["evidence"]
        if value is None:
            if evidence is not None:
                issue(path+".evidence","null_pair_mismatch","字段值为空，但模型仍返回了证据","缺失字段的value/evidence同时为null",evidence,"重新生成，模型应一致标记缺失字段。",label)
            return
        has_quote=quote(evidence,path+".evidence",within,label)
        if key in ("payee","reference"):
            if not isinstance(value,str) or not 1<=len(value.strip())<=200:
                issue(path+".value","invalid_text","模型返回的名称/标识不是有效文本","1至200字的字符串",value,"重新生成；收款人或账单标识不能是列表、对象或空文字。",label)
                return
            if not has_quote:
                return
            if key=="reference" and value not in evidence:
                issue(path+".value","reference_not_grounded","账单标识与所引用原话不一致","原话中的真实标识文字",value,"核对原话里的账单号或月份，重新生成；没有标识时应留空。",label)
            if key=="payee":
                normalized=normalize_payee(value)
                aliases=next((p["aliases"] for p in PAYEES if p["name"]==normalized),(value,))
                if normalized!=normalize_payee(evidence) and not any(a.casefold() in evidence.casefold() for a in aliases):
                    issue(path+".value","payee_not_grounded","模型给出的收款人与原话证据无法对应","原文明确对象或已定义的演示映射",value,"重新生成并核对收款人，不能凭空指定另一家机构。",label)
            return
        if key=="valid_days":
            if isinstance(value,str) and re.fullmatch(r"\d{1,3}",value):
                item["value"]=int(value);value=item["value"]
                normalizations.append({"path":path+".value","message":"模型将天数写成数字字符串，已规范为整数；未改变数值。"})
            if type(value) is not int or not 1<=value<=365:
                issue(path+".value","invalid_days","有效天数的类型或范围不合格","1至365之间的整数，例如1",value,"在输入中说明具体天数；模型不能把一个月猜成30天。",label)
                return
            if has_quote and not re.search(rf"{NUM}\s*天",evidence):
                issue(path+".evidence","days_not_explicit","证据没有明确的天数，不能换算或猜期限","原话应有明确的N天",evidence,"若原话只有一个月，请补充准确天数后重新生成。",label)
        else:
            if type(value) in (int,float):
                try:
                    number=Decimal(str(value))
                    if number.is_finite() and 0<=number<=Decimal("1000000000") and number*100==(number*100).to_integral_value():
                        item["value"]=format(number,"f");value=item["value"]
                        normalizations.append({"path":path+".value","message":"模型返回JSON数值，已规范为金额字符串；未改变金额。"})
                except InvalidOperation:
                    pass
            if not isinstance(value,str) or not re.fullmatch(r"\d+(?:\.\d{1,2})?",value):
                issue(path+".value","invalid_money_format","金额不是可接受的普通数值或精度超过两位小数",'非负金额字符串，例如"500"或"500.00"',value,"原话请使用明确金额；模型输出不能含货币符号、科学计数法或超过两位小数。",label)
                return
        try:
            number=Decimal(str(value))
            if not number.is_finite() or not 0<=number<=Decimal("1000000000"):
                issue(path+".value","number_out_of_range","数值超过原型支持范围","0至十亿元以内",value,"核对单位和小数点，重新输入明确金额。",label)
                return
            if has_quote:
                try:
                    values=[numeric_value(x.group()) for x in re.finditer(NUM,unicodedata.normalize("NFKC",evidence))]
                except ValueError as error:
                    issue(path+".evidence","invalid_number_evidence","证据里的数字有歧义或格式异常",str(error),evidence,"把省略数字、错误分隔符等改为完整普通数字后重新生成。",label)
                    return
                if number not in values:
                    issue(path+".value","number_not_grounded","模型返回的数值不在所引用的原话中",{"证据内可识别数值":[str(v) for v in values]},value,"重新生成并核对金额对应关系；不允许推算或编造数字。",label)
        except (InvalidOperation,ValueError):
            issue(path+".value","invalid_number","数值无法解析","有效普通数值",value,"核对金额写法，重新生成。",label)
    root={"intent","requirements","constraints","unsupported_conditions"}
    if not keys(m,"$",root,root|{"feedback"}):
        return m,issues,normalizations
    if m["intent"] not in ("authorize","not_authorize","unclear"):
        issue("intent","invalid_intent","模型返回了未定义的意图类别","authorize / not_authorize / unclear",m["intent"],"重新生成，不能用自由文本代替意图枚举。")
    if keys(m["constraints"],"constraints",{"total_budget","min_balance","valid_days"}):
        for key,label in (("total_budget","本批累计预算"),("min_balance","最低保留余额"),("valid_days","有效天数")):
            datum(m["constraints"][key],key,"constraints."+key,source,label)
    requirements=m["requirements"]
    if not isinstance(requirements,list) or len(requirements)>20:
        issue("requirements","invalid_requirements","需求列表类型不正确或超过20项","最多20项的JSON数组",requirements,"需求过多请拆批；模型不能截断或把列表写成对象。")
    else:
        for i,r in enumerate(requirements):
            path=f"requirements[{i}]";label=f"需求{i+1}"
            if not keys(r,path,{"kind","evidence","payee","amount","reference","issue"}):
                continue
            kind=r["kind"]
            if kind not in ("payment","excluded","unsupported"):
                issue(path+".kind","invalid_kind","需求分类不符合约定","payment / excluded / unsupported",kind,"重新生成，明确区分付款、排除和不支持的需求。",label)
            quote(r["evidence"],path+".evidence",source,label+"原话")
            within=r["evidence"] if isinstance(r["evidence"],str) else ""
            for key,name in (("payee","收款人"),("amount","付款金额"),("reference","账单标识")):
                datum(r[key],key,path+"."+key,within,label+"的"+name)
            explanation=r["issue"]
            if explanation is not None and (not isinstance(explanation,str) or not 1<=len(explanation)<=500):
                issue(path+".issue","invalid_explanation","模型的问题说明为空文字或格式不正确","null或1至500字的说明",explanation,"模型没有问题要说明时应使用null，而不是空字符串。",label)
            if kind in ("excluded","unsupported"):
                if any(isinstance(r[k],dict) and r[k].get("value") is not None for k in ("payee","amount","reference")):
                    issue(path,"excluded_has_payment_fields","不应付款的需求仍包含正向付款字段","三个字段的value/evidence均null",r,"重新生成，取消或不支持的需求不能携带可执行付款。",label)
                if not explanation:
                    issue(path+".issue","missing_explanation","模型没有解释为什么排除或不支持该需求","明确的原因说明",explanation,"重新生成并说明原因，避免静默遗漏。",label)
    extra=m["unsupported_conditions"]
    if not isinstance(extra,list) or len(extra)>30:
        issue("unsupported_conditions","invalid_conditions","额外条件必须是列表","最多30项的JSON数组",extra,"重新生成，保留不能表达的条件及原因。")
    else:
        for i,item in enumerate(extra):
            path=f"unsupported_conditions[{i}]"
            if keys(item,path,{"evidence","reason"}):
                quote(item["evidence"],path+".evidence",source,"额外条件的原话")
                if not isinstance(item["reason"],str) or not 1<=len(item["reason"])<=500:
                    issue(path+".reason","invalid_condition_reason","额外条件缺少有效原因说明","1至500字的原因",item["reason"],"重新生成，要求模型具体解释不能支持哪里。")
    if "feedback" in m:
        f=m["feedback"]
        if keys(f,"feedback",{"summary","questions"}):
            if not isinstance(f["summary"],str) or len(f["summary"])>800:
                issue("feedback.summary","invalid_feedback","模型反馈摘要格式不正确","不超过800字的文本",f["summary"],"重新生成结构化反馈。")
            if not isinstance(f["questions"],list) or len(f["questions"])>30 or any(not isinstance(q,str) or not 1<=len(q)<=500 for q in f["questions"]):
                issue("feedback.questions","invalid_questions","模型补充问题格式不正确","最多30条文本问题，每条1至500字",f["questions"],"重新生成简短明确的补充问题。")
    return m,issues,normalizations


def validate_contract(source, model):
    normalized,issues,changes=inspect_output(source,model)
    if issues:
        summary="；".join(f"{x['label']}：{x['message']}" for x in issues[:3])
        raise AIError("模型输出未通过校验："+summary+f"。共{len(issues)}项，详见下方明细。",details={
            "stage":"field_validation","origin":"local_validator","issues":issues,
            "normalizations":changes,"model_output":preview(model,20000)})
    return normalized,changes


def draft_feedback(draft,model):
    issues=[]
    def add(path,label,message,suggestion,origin="local_validator",target="user_input"):
        issues.append({"path":path,"label":label,"message":message,"suggestion":suggestion,"origin":origin,"target":target})
    rules=parse_draft(draft["source_text"])
    for key,label in (("total_budget","本批累计预算"),("min_balance","最低保留余额"),("valid_days","有效天数")):
        if draft["constraints"][key] is None:
            raw=model.get("constraints",{}).get(key,{}) if isinstance(model,dict) else {}
            rule_key="budget" if key=="total_budget" else key
            if raw.get("value") is not None:
                reason="模型给出了数值，但本地发现范围、歧义或规则冲突，已清空，不能自动选一个结果。"
            elif rules["fields"][rule_key] is not None:
                reason="原话中本地规则可识别该条件，但模型未返回；这不代表你没有提供。请核对或重新生成。"
            else:
                reason="未提取到明确值；请对照原话检查是否未说明、表述含糊或被模型漏提。"
            add("constraints."+key,label,reason,{
                "total_budget":"请补充整批付款共同允许的最高总金额；单笔金额不自动当预算。",
                "min_balance":"请填写付款后至少要保留多少澳门元，不能只写留够生活费。",
                "valid_days":"请填写从确认起有效的具体天数（1至365天）。"}[key])
    for i,p in enumerate(draft["plans"]):
        for key,label in (("payee","收款人"),("amount","付款金额")):
            if p[key] is None:
                add(f"plans[{i}].{key}",f"计划{i+1}的{label}","未获得明确、可确认的字段值。", "请填写这一笔准确要付的金额（大于0、最多两位小数）。" if key=="amount" else "请填写原话对应的明确模拟收款人，不能只写他/那家公司。")
    suggestions={"unsupported_currency":"本演示仅支持澳门元MOP；核对币种，不能把其他币种当澳门元。",
                 "scheduled_payment_unsupported":"本版不支持定时或事件触发；若要当前付款，请明确改为本次确认后立即执行。",
                 "negative_requirement":"如果你是取消付款，不要新建授权；如果确实要付款，请重述明确的肯定要求。",
                 "negation_scope_conflict":"请分清哪些对象不付款、哪些对象需要付款，重新生成后核对需求列表。",
                 "possible_omitted_requirement":"对照完整输入重新生成，确认所有提及的付款/排除对象都在需求列表中。"}
    for b in draft["blocking_issues"]:
        add("source_text",b["code"],b["message"],suggestions.get(b["code"],"请改写原话并重新生成；被阻断的原话不能靠补字段直接付款。"))
    for r in draft["requirements"]:
        if r.get("issue"):
            add("requirements."+r["id"],"模型对该需求的说明",r["issue"],"对照原话核对该问题；补充明确条件后再确认。","model")
    f=model.get("feedback",{}) if isinstance(model,dict) else {}
    return {"model_summary":f.get("summary"),"model_questions":f.get("questions",[]),"issues":issues,
            "notice":"模型说明属于建议；本地校验单独列出。它们都不会修改已确认条件或直接执行付款。"}
