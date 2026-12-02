"""AI只生成草案。兼容Chat Completions的HTTP适配器与独立输出校验。"""
from __future__ import annotations

import json
import re
import socket
import time
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener


PROMPT_VERSION = "intent-shield-batch-v2-feedback"
MAX_RESPONSE_BYTES = 131072


class AIError(Exception):
    def __init__(self, message, code="ai_invalid_output", status=502, *, details=None):
        self.message, self.code, self.status = message, code, status
        self.details = details or {}
        super().__init__(message)


def _endpoint(config):
    base = str(config.get("AI_BASE_URL") or "").strip().rstrip("/")
    try:
        u = urlsplit(base)
        if u.username or u.password or u.query or u.fragment or not u.hostname:
            return None
        if u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1")):
            return None
        _ = u.port
    except ValueError:
        return None
    return base + "/chat/completions"


def ai_status(config):
    missing = [key for key in ("AI_BASE_URL", "AI_MODEL", "AI_API_KEY") if not str(config.get(key) or "").strip()]
    invalid = not missing and _endpoint(config) is None
    return {"configured": not missing and not invalid, "missing_settings": missing,
            "model": str(config.get("AI_MODEL") or ""), "prompt_version": PROMPT_VERSION,
            "message": "配置已填写；尚未验证远程连接" if not missing and not invalid else
            "AI地址须为HTTPS，或本机HTTP地址" if invalid else "请在.env填写：" + "、".join(missing)}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _json_object(raw, stage="model_json"):
    def unique_pairs(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("重复JSON字段：" + key)
            obj[key] = value
        return obj
    try:
        value = json.loads(raw, object_pairs_hook=unique_pairs,
                           parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    except (ValueError, TypeError, RecursionError) as error:
        position = f"第{error.lineno}行、第{error.colno}列" if isinstance(error,json.JSONDecodeError) else "JSON结构"
        reason = str(error)[:300]
        raise AIError("AI返回的JSON不能解析（"+position+"）："+reason+"。未创建草案。", details={
            "stage":stage,"origin":"local_validator","model_output":str(raw)[:20000],"issues":[{
                "path":"$","label":"模型JSON输出","code":"invalid_json","message":reason,
                "expected":"无Markdown围栏、无重复键的完整JSON对象","actual":str(raw)[:800],
                "suggestion":"这是模型输出格式问题，先重新生成；若反复出现，请检查JSON模式和模型支持情况。",
                "origin":"local_validator","target":"model_output"}]}) from None
    if not isinstance(value, dict):
        raise AIError("AI返回的是列表或其他类型，要求为顶层JSON对象；未创建草案。", details={"stage":stage,"origin":"local_validator","issues":[{
            "path":"$","label":"模型JSON输出","message":"顶层不是对象","expected":"JSON对象","actual":type(value).__name__,
            "suggestion":"重新生成，让模型按固定对象结构返回。","origin":"local_validator","target":"model_output"}]})
    return value


def request_json(source, config, system_prompt):
    status = ai_status(config)
    if not status["configured"]:
        raise AIError(status["message"] + "。AI未调用；可选择手工/规则模式。", "ai_not_configured", 503)
    try:
        timeout = float(config.get("AI_TIMEOUT_SECONDS", 30))
        if not 1 <= timeout <= 60:
            raise ValueError()
    except (TypeError, ValueError):
        raise AIError("AI_TIMEOUT_SECONDS须为1至60秒", "ai_configuration_error", 503) from None
    payload = {"model": config["AI_MODEL"], "messages": [
        {"role": "system", "content": system_prompt}, {"role": "user", "content": source}],
        "temperature": 0, "max_tokens": 6000, "stream": False}
    if urlsplit(config["AI_BASE_URL"]).hostname == "api.deepseek.com":
        payload["thinking"] = {"type": "disabled"}
    if config.get("AI_JSON_MODE", True):
        payload["response_format"] = {"type": "json_object"}
    key = str(config["AI_API_KEY"]).strip()
    if "\n" in key or "\r" in key:
        raise AIError("AI_API_KEY格式不正确", "ai_configuration_error", 503)
    req = Request(_endpoint(config), data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                  headers={"Content-Type": "application/json", "Accept": "application/json", "Authorization": "Bearer " + key}, method="POST")
    start = time.monotonic()
    try:
        with build_opener(_NoRedirect()).open(req, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        # 不返回供应商错误正文，以免泄露密钥、输入或内部信息。自动重试会产生额外调用，不启用。
        status_code = exc.code
        provider = {}
        try:
            parsed = json.loads(exc.read(8192).decode("utf-8"))
            error = parsed.get("error",{}) if isinstance(parsed,dict) else {}
            if isinstance(error,dict):
                provider = {k:str(error[k])[:1200] for k in ("message","code","type") if k in error}
        except (OSError,ValueError,UnicodeError):
            pass
        exc.close()
        details={"stage":"provider_http","origin":"provider","http_status":status_code,"provider_error":provider,
                 "issues":[{"path":"AI服务","label":"供应商接口错误","message":provider.get("message",f"HTTP {status_code}"),
                             "expected":"服务商正常返回模型响应","actual":f"HTTP {status_code}",
                             "suggestion":"核对Key权限、模型、账户额度和请求参数。","origin":"provider","target":"settings"}]}
        if status_code in (401, 403):
            raise AIError("AI身份验证或权限失败，请检查API Key、模型和服务地域。", "ai_auth_failed", 502,details=details) from None
        if status_code == 402:
            raise AIError("AI服务提示账户余额或额度不足，请检查供应商账户。", "ai_insufficient_balance", 503,details=details) from None
        if status_code == 429:
            raise AIError("AI服务限流或额度不足；本次未创建草案。", "ai_rate_limited", 503,details=details) from None
        raise AIError(f"AI服务返回HTTP {status_code}，请核对模型、地址和JSON模式兼容性；未创建草案。", "ai_http_error", 502,details=details) from None
    except (TimeoutError, socket.timeout):
        raise AIError("AI请求超时；未创建草案、未创建授权、未付款。请重试或选择手工模式。", "ai_timeout", 504) from None
    except URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise AIError("AI请求超时；未创建草案。", "ai_timeout", 504) from None
        raise AIError("无法连接AI服务；未创建草案。请检查网络和接口地址。", "ai_connection_failed", 502) from None
    except OSError:
        raise AIError("无法连接AI服务；未创建草案。请检查网络和接口地址。", "ai_connection_failed", 502) from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise AIError("AI响应过大，未创建草案。")
    try:
        outer = _json_object(raw.decode("utf-8"),"provider_response")
        choice = outer["choices"][0]
        if choice.get("finish_reason") != "stop":
            finish=choice.get("finish_reason")
            raise AIError("AI输出未完整结束：finish_reason="+str(finish)+"，未创建草案。",details={"stage":"model_completion","origin":"provider","issues":[{
                "path":"choices[0].finish_reason","label":"模型结束原因","message":"模型没有正常完整结束","actual":finish,"expected":"stop",
                "suggestion":"若为length则输出被截断，请减少单批需求数量；若为content_filter则核对输入内容。","origin":"provider","target":"model_output"}]})
        message = choice["message"]
        if message.get("refusal") or message.get("tool_calls"):
            raise AIError("AI拒绝或返回了工具调用，未创建草案。")
        content = message["content"]
        if not isinstance(content, str):
            raise AIError("AI没有返回文本JSON，未创建草案。")
        result = _json_object(content)
    except (UnicodeError, KeyError, IndexError, TypeError, AttributeError):
        raise AIError("AI响应结构不符合接口约定，未创建草案。") from None
    model = outer.get("model")
    usage = outer.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    metadata = {"configured_model": config["AI_MODEL"], "returned_model": model if isinstance(model, str) else None,
                "prompt_version": PROMPT_VERSION, "latency_ms": round((time.monotonic() - start) * 1000),
                "usage": {k: v for k, v in usage.items() if k in ("prompt_tokens", "completion_tokens", "total_tokens") and type(v) is int}}
    return result, metadata
