"""规则解析 v2：不猜缺失字段，阻止否定/未支持条件，提供逐字段证据。"""
from __future__ import annotations
import hashlib
import re
import unicodedata
from decimal import Decimal, InvalidOperation

FIELD_LABELS = {"payee": "收款人", "budget": "累计预算", "min_balance": "最低保留余额", "valid_days": "有效天数"}
PAYEES = (
    {"name": "CEM电费", "id": "SIM-CEM", "aliases": ("cem电费", "cem", "电费")},
    {"name": "澳门自来水", "id": "SIM-WATER", "aliases": ("澳门自来水", "自来水", "水费")},
    {"name": "CTM网络费", "id": "SIM-CTM", "aliases": ("ctm网络费", "ctm网费", "ctm", "澳门电讯", "网络费", "网费", "话费", "宽带")},
    {"name": "燃气费", "id": "SIM-GAS", "aliases": ("燃气费", "煤气费", "燃气", "煤气")},
    {"name": "物业费", "id": "SIM-PROPERTY", "aliases": ("物业费", "管理费")},
    {"name": "房租", "id": "SIM-RENT", "aliases": ("房租", "租金")},
    {"name": "学费", "id": "SIM-TUITION", "aliases": ("学费", "教育费")},
)
DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")}
DIGITS.update({"〇": 0, "两": 2})
UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}
NUM = r"[+-]?(?:\d[\d,，]*(?:\.\d+)?(?:[eE][+-]?\d+)?(?:[十百千万亿])?|[零〇一二两三四五六七八九十百千万亿]+(?:点[零〇一二两三四五六七八九]+)?)"
NUM_CHARS = set("0123456789零〇一二两三四五六七八九十百千万亿点.,，eE+-")
CONNECTOR = r"\s*(?:(?:为|是|共|累计|支付|付|缴费|交|至少|不少于|不低于|不能低于|不超过|最多|:|：)\s*)*"


def normalize_payee(value):
    value = unicodedata.normalize("NFKC", value or "").strip()
    compact = re.sub(r"\s+", "", value).casefold()
    for p in PAYEES:
        if compact in [re.sub(r"\s+", "", a).casefold() for a in p["aliases"]]:
            return p["name"]
    return value


def recipient_info(value):
    name = normalize_payee(value)
    for p in PAYEES:
        if name == p["name"]:
            return {"name": name, "id": p["id"], "mode": "simulation", "known_demo_payee": True}
    return {"name": name, "id": "SIM-" + hashlib.sha256(name.encode()).hexdigest()[:12],
            "mode": "simulation", "known_demo_payee": False}


def chinese_integer(value):
    if not value or any(c not in DIGITS and c not in UNITS for c in value):
        raise ValueError("中文数值格式未能识别")
    if all(c in DIGITS for c in value):
        return int("".join(str(DIGITS[c]) for c in value))
    if re.search(r"[百千万亿][一二两三四五六七八九]$", value):
        raise ValueError("数值有歧义，请写成完整数字，如三千五百或3500")
    total, section, number, previous_small = 0, 0, 0, 10000
    for char in value:
        if char in DIGITS:
            number = DIGITS[char]
        else:
            unit = UNITS[char]
            if unit < 10000:
                if unit >= previous_small:
                    raise ValueError("中文数值单位顺序不正确")
                section += (number or 1) * unit
                previous_small = unit
            else:
                section = (section + number) * unit
                total += section
                section = 0
                previous_small = 10000
            number = 0
    return total + section + number


def numeric_value(raw):
    value = unicodedata.normalize("NFKC", raw).strip().rstrip(",，")
    if not value or value.startswith(("+", "-")) or "e" in value.casefold():
        raise ValueError("请用非负的普通数字，科学计数法不作为自然语言金额解析")
    try:
        if re.fullmatch(r"\d[\d,]*(?:\.\d+)?[十百千万亿]?", value):
            multiplier = UNITS.get(value[-1], 1)
            base = value[:-1] if value[-1] in UNITS else value
            if "," in base and not re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", base):
                raise ValueError("千位分隔符格式不正确")
            result = Decimal(base.replace(",", "")) * multiplier
        else:
            parts = value.split("点")
            if len(parts) > 2:
                raise ValueError("中文小数格式不正确")
            result = Decimal(chinese_integer(parts[0]))
            if len(parts) == 2:
                if not parts[1] or any(c not in DIGITS for c in parts[1]):
                    raise ValueError("中文小数格式不正确")
                result += Decimal("0." + "".join(str(DIGITS[c]) for c in parts[1]))
    except InvalidOperation as exc:
        raise ValueError("无法识别这个数值") from exc
    if not result.is_finite() or not 0 <= result <= Decimal("1000000000"):
        raise ValueError("数值超出支持范围")
    return result


def _raw_number(match, text, group="number"):
    start, end = match.span(group)
    while end < len(text) and text[end] in NUM_CHARS:
        end += 1
    return text[start:end].rstrip(",，")


def parse_draft(text):
    source = text or ""
    text = unicodedata.normalize("NFKC", source)
    fields = dict.fromkeys(FIELD_LABELS)
    meta = {key: {"status": "missing", "raw": [], "message": f"未提供或未识别{label}，请填写"} for key, label in FIELD_LABELS.items()}
    warnings, blockers = [], []
    def block(code, message):
        blockers.append({"code": code, "message": message})
    # 否定、取消和撤销不是新付款授权。复杂否定也要求重述，绝不丢掉“不”。
    negative = re.search(r"(?:不要|不想|不需要|无需|别|禁止|不许|暂不|不再|不能|不可|停止|取消|撤销)(?!低于|少于|超过)(?:.{0,12}?)(?:交|缴|付|支付|扣款|授权)|不\s*(?:交|缴|付|支付|扣款|授权)", text)
    if negative:
        block("negative_payment_intent", "检测到拒绝、停止或取消付款的意思，不能生成新的付款授权。请重新输入明确的肯定要求；取消已有授权请使用撤销按钮。")
    if re.search(r"每(?:月|周|天|日|笔|次)|每隔|定时|工作日|周末|除.+(?:外|之外)|(?:只|仅|最多|限)\s*(?:一|两|二|\d+)次|单笔(?:上限|限额)|第.+天(?:交|付)", text):
        block("unsupported_condition", "原话包含频率、例外、单笔上限或付款日期等额外条件，本版四字段授权无法表达。请拆分或重述，不能忽略这些条件。")
    if re.search(r"人民币|港币|美元|\b(?:CNY|RMB|HKD|USD)\b", text, re.I):
        block("unsupported_currency", "当前模拟账户只支持MOP；请明确澳门元金额，不能把其他币种当作澳门元。")
    if not negative:
        explicit = re.search(r"收款人\s*[:：]?\s*([^\s，,。；;]{2,60})", text)
        if explicit:
            raw = re.split(r"(?:累计预算|预算|最低余额|保留|有效期)", explicit.group(1))[0]
            if raw:
                fields["payee"] = normalize_payee(raw)
                meta["payee"] = {"status": "extracted", "raw": [raw], "message": "从明确收款人字段提取；请核对模拟收款方"}
        else:
            matched = []
            for p in PAYEES:
                hits = [a for a in p["aliases"] if a.casefold() in text.casefold()]
                if hits:
                    matched.append((p["name"], hits[0]))
            if len(matched) == 1:
                fields["payee"] = matched[0][0]
                meta["payee"] = {"status": "extracted", "raw": [matched[0][1]], "message": "按演示商户映射识别，并非真实商户身份核验"}
            elif len(matched) > 1:
                meta["payee"] = {"status": "ambiguous", "raw": [m[1] for m in matched], "message": "检测到多个收款对象，一份授权只能选择一个，请拆分输入"}
                block("multiple_payees", meta["payee"]["message"])
    else:
        meta["payee"]["status"] = "blocked"
        meta["payee"]["message"] = "否定或取消付款，不指定正向收款人"
    patterns = {
        "budget": rf"(?:累计(?:支付|付款|缴费)?(?:预算|上限|限额)|预算|总额|总预算|总上限|总共(?:最多|不超过)?(?:支付|付|缴费|交)?|最多|不超过|上限|限额){CONNECTOR}(?P<number>{NUM})",
        "min_balance": rf"(?:最低(?:保留)?余额|最低保留(?:金额)?|至少(?:保留|留存|留)|保留|留存|账户至少余额|余额(?:至少|不能低于|不低于|不少于)){CONNECTOR}(?P<number>{NUM})",
        "valid_days": rf"(?P<number>{NUM})\s*天",
    }
    for key, pattern in patterns.items():
        hits = list(re.finditer(pattern, text))
        if not hits:
            continue
        raw_values, values, problems = [], [], []
        for hit in hits:
            raw = _raw_number(hit, text)
            raw_values.append(raw)
            try:
                value = numeric_value(raw)
                if key == "valid_days":
                    if value != value.to_integral_value() or not 1 <= value <= 365:
                        raise ValueError("有效天数必须是1至365的整数")
                    values.append(int(value))
                else:
                    if value * 100 != (value * 100).to_integral_value():
                        raise ValueError("金额最多支持两位小数")
                    if key == "budget" and value <= 0:
                        raise ValueError("累计预算必须大于0")
                    values.append(format(value.normalize(), "f"))
            except ValueError as exc:
                problems.append(str(exc))
        unique = set(values)
        if problems:
            meta[key] = {"status": "invalid", "raw": raw_values, "message": "；".join(dict.fromkeys(problems))}
        elif len(unique) > 1:
            meta[key] = {"status": "ambiguous", "raw": raw_values, "message": f"{FIELD_LABELS[key]}出现多个不同数值，请改写或明确填写"}
        else:
            fields[key] = values[0]
            meta[key] = {"status": "extracted", "raw": raw_values, "message": "已提取，请与原话核对"}
    # 单笔账单金额不等于累计授权预算；显示提取结果，但不擅自填入预算。
    payment_amount = None
    invoice_names = "|".join(re.escape(v) for v in sorted({v for p in PAYEES for v in (*p["aliases"], p["name"])}, key=len, reverse=True))
    invoice = re.search(rf"(?:缴纳|交|缴|支付|付)\s*(?:{invoice_names})\s*(?P<number>{NUM})\s*(?:澳门元|元|块|MOP)", text, re.I)
    if invoice:
        try:
            invoice_value = numeric_value(_raw_number(invoice, text))
            if invoice_value * 100 != (invoice_value * 100).to_integral_value():
                raise ValueError("单笔付款金额最多支持两位小数")
            payment_amount = format(invoice_value, "f")
            if invoice_value <= 0:
                block("invalid_payment_amount", "原话中的单笔付款金额为0，不能作为付款要求。请修改原话；最低保留余额为0则是允许的。")
            else:
                warnings.append(f"已识别单笔账单金额{payment_amount} MOP，但它不等于累计授权预算，请另行明确预算。")
        except ValueError as exc:
            block("invalid_payment_amount", str(exc))
    if re.fullmatch(r"[\s\d.,，+-]+", text) or not text.strip():
        block("not_a_payment_intent", "只有数字或空内容不足以表达付款授权，请写明付款对象和条件。")
    missing = [key for key, value in fields.items() if value is None]
    for key in missing:
        warnings.append(f"{FIELD_LABELS[key]}：{meta[key]['message']}")
    if missing and not blockers:
        warnings.append("缺失或未明确的字段需人工补全；未给出的条件不会自动猜测。")
    warnings = [b["message"] for b in blockers] + warnings
    return {"status": "BLOCKED" if blockers else "NEEDS_INPUT" if missing else "DRAFT", "parser": "rule-v2",
            "fields": fields, "field_meta": meta, "missing_fields": missing, "warnings": warnings,
            "blocking_issues": blockers, "can_confirm": not blockers and not missing,
            "payment_amount": payment_amount, "source_text": source}
