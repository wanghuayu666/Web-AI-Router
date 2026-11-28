#!/usr/bin/env python3
"""测试连接的故障归因解析器（标准库，纯函数，便于单测）。

把「HTTP 状态码 + 响应体 + SSE 错误事件 + 底层异常」翻译成一句中文原因。
分类固定为：
  ok                  正常拿到模型回复
  no_model            未选择模型 / 模型 ID 无效
  rate_limited        HTTP 429 限流
  quota_exhausted     HTTP 402 或额度/余额耗尽
  auth_failed         HTTP 401/403 网关或上游鉴权失败
  empty_output        建连成功但模型无内容返回
  unreachable         网络/服务不可达
  http_error          其它 HTTP 错误
"""
import json
import re

# 响应体里出现这些字样时，即使状态码不是 402 也判为额度问题
QUOTA_RE = re.compile(r"(insufficient[_ ]?quota|quota[ _]?(exceeded|exhausted)|余额不足|额度不足|额度已用完|"
                      r"credit balance is too low|exceeded your current quota|billing)", re.I)
AUTH_RE = re.compile(r"(invalid[_ ]?api[_ ]?key|unauthorized|authentication|鉴权失败|api key|"
                     r"invalid token|forbidden|permission denied)", re.I)
RATE_RE = re.compile(r"(rate[_ ]?limit|too many requests|请求过于频繁|限流)", re.I)
MODEL_RE = re.compile(r"(model[ _]?not[ _]?found|no such model|model .*does not exist|"
                      r"model .*not .*exist|unknown model|invalid model|unsupported model|"
                      r"模型不存在|模型不可用|未选择模型|no model selected)", re.I)


def _short(text, n=300):
    s = str(text or "").strip().replace("\n", " ")
    s = re.sub(r"\s{2,}", " ", s)
    return s[:n] + ("…" if len(s) > n else "")


def _body_message(body):
    """从各家错误体里抠出人类可读的那一句。"""
    if not body:
        return ""
    raw = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    try:
        obj = json.loads(raw) if isinstance(body, str) else body
    except Exception:
        return _short(raw)
    if isinstance(obj, dict):
        for key in ("error", "message", "detail", "msg"):
            v = obj.get(key)
            if isinstance(v, str) and v.strip():
                return _short(v)
            if isinstance(v, dict):
                for k2 in ("message", "detail", "type", "code"):
                    if isinstance(v.get(k2), str) and v[k2].strip():
                        return _short(v[k2])
        if isinstance(obj.get("errors"), list) and obj["errors"]:
            return _short(obj["errors"][0])
    return _short(raw)


def _available_models_hint(models):
    if not models:
        return ""
    ids = []
    for m in models[:8]:
        if isinstance(m, dict):
            ids.append(str(m.get("id") or m.get("model") or m.get("name") or ""))
        elif isinstance(m, str):
            ids.append(m)
    ids = [i for i in ids if i]
    return ("可用模型：" + "、".join(ids) + ("…" if len(models) > 8 else "")) if ids else ""


def classify(*, status=None, body=None, sse_error=None, exception=None, model_id="",
             content=None, models=None):
    """返回结构化归因：{kind, ok, reason, model_id, detail, models}。"""
    detail = ""
    raw = ""
    if exception is not None:
        name = type(exception).__name__
        err = str(exception)
        if isinstance(exception, (ConnectionError, TimeoutError)) or "timed out" in err.lower() \
                or "refused" in err.lower() or "unreachable" in err.lower() \
                or name in ("URLError", "ConnectionRefusedError", "ConnectTimeout", "NewConnectionError"):
            return {"kind": "unreachable", "ok": False, "model_id": model_id,
                    "reason": "网络/服务不可达：连不上目标地址，请检查地址、端口、服务是否在运行",
                    "detail": _short(f"{name}: {err}"), "models": models or []}
        return {"kind": "http_error", "ok": False, "model_id": model_id,
                "reason": f"请求异常：{name}", "detail": _short(err), "models": models or []}

    if sse_error:
        raw = sse_error if isinstance(sse_error, str) else json.dumps(sse_error, ensure_ascii=False)
        if QUOTA_RE.search(raw):
            return {"kind": "quota_exhausted", "ok": False, "model_id": model_id,
                    "reason": "额度不足/余额耗尽：响应里报告了配额或计费问题", "detail": _short(raw),
                    "models": models or []}
        if AUTH_RE.search(raw):
            return {"kind": "auth_failed", "ok": False, "model_id": model_id,
                    "reason": "鉴权失败：网关或上游拒绝了凭证", "detail": _short(raw), "models": models or []}
        if MODEL_RE.search(raw):
            return {"kind": "no_model", "ok": False, "model_id": model_id,
                    "reason": "模型不可用：" + (_available_models_hint(models) or "请在配置里选择模型"),
                    "detail": _short(raw), "models": models or []}
        return {"kind": "http_error", "ok": False, "model_id": model_id,
                "reason": "流式响应报错", "detail": _short(raw), "models": models or []}

    msg = _body_message(body)
    blob = f"{msg} {body if isinstance(body, str) else ''}"

    if status is not None:
        if status == 200:
            if content is None or not str(content).strip():
                return {"kind": "empty_output", "ok": False, "model_id": model_id,
                        "reason": "建连成功但模型没有返回任何内容（可能模型名指向了空实现，或上游静默失败）",
                        "detail": msg, "models": models or []}
            return {"kind": "ok", "ok": True, "model_id": model_id, "reason": "连接正常",
                    "detail": _short(str(content), 200), "models": models or []}
        if status == 429 or RATE_RE.search(blob):
            return {"kind": "rate_limited", "ok": False, "model_id": model_id,
                    "reason": "HTTP 429 限流：请求太频繁，稍后重试或降低并发", "detail": msg,
                    "models": models or []}
        if status == 402 or QUOTA_RE.search(blob):
            return {"kind": "quota_exhausted", "ok": False, "model_id": model_id,
                    "reason": "HTTP 402 / 额度不足：余额或配额已耗尽", "detail": msg, "models": models or []}
        if status in (401, 403) or AUTH_RE.search(blob):
            return {"kind": "auth_failed", "ok": False, "model_id": model_id,
                    "reason": f"HTTP {status} 鉴权失败：API Key 无效、缺失或无权限", "detail": msg,
                    "models": models or []}
        if status == 404 and MODEL_RE.search(blob):
            return {"kind": "no_model", "ok": False, "model_id": model_id,
                    "reason": "未选择模型或模型 ID 无效。" + (_available_models_hint(models) or ""),
                    "detail": msg, "models": models or []}
        if MODEL_RE.search(blob):
            return {"kind": "no_model", "ok": False, "model_id": model_id,
                    "reason": "未选择模型或模型 ID 无效。" + (_available_models_hint(models) or ""),
                    "detail": msg, "models": models or []}
        return {"kind": "http_error", "ok": False, "model_id": model_id,
                "reason": f"HTTP {status}：服务返回错误", "detail": msg, "models": models or []}

    if not msg:
        return {"kind": "empty_output", "ok": False, "model_id": model_id,
                "reason": "没有任何响应内容", "detail": "", "models": models or []}
    return {"kind": "http_error", "ok": False, "model_id": model_id,
            "reason": "无法判定原因（无 HTTP 状态）", "detail": msg, "models": models or []}


def extract_sse_error(text):
    """从 SSE / 流式文本里找出错误事件（各家格式不同，做宽松匹配）。"""
    for line in str(text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        payload = s[5:].strip() if s.startswith("data:") else s
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        t = str(obj.get("type") or obj.get("event") or "")
        if t in ("error", "run.failed", "response.failed") or "error" in obj:
            v = obj.get("error") or obj.get("message") or payload
            if not isinstance(v, str):
                v = json.dumps(v, ensure_ascii=False)     # 调用方统一按字符串处理
            return v
    return ""


def parse_models_payload(obj):
    """兼容 OpenAI {data:[...]} 与 Hermes {models:[...]} 两种模型列表格式。"""
    if isinstance(obj, dict):
        for key in ("data", "models", "items"):
            v = obj.get(key)
            if isinstance(v, list):
                return v
    if isinstance(obj, list):
        return obj
    return []