# -*- coding: utf-8 -*-
"""wm_fallback —— 备用 provider 兜底（0.8.29 R8）

问题：账号池全挂（额度全满 / 全 401 / 上游大面积 5xx / WorkBuddy 卡死）时，反代只会
回一个错误，调用方直接断粮。R8 要做的是：直连全失败且 CDP 回落也失败时，把这次请求
转发给一个外部 OpenAI 兼容端点（DeepSeek / 智谱 / 任意中转），把回答捞回来。

设计原则（关键，别乱改）：
1. **配了才用**。`fallback_base_url` 与 `fallback_api_key` 任一为空 = 本模块彻底关闭，
   行为和 0.8.28 完全一致。绝不在用户没配的情况下偷偷往外发请求（可能带隐私）。
2. **只兜"没得用"**。客户端自己的请求错（400/422/参数非法）不兜——那是调用方的问题，
   转发出去也一样错，还白烧一份额度。
3. **不动主链路**。本模块只在 server 已经判定失败之后被调用一次，不参与选号、不写
   登录位、不碰熔断台账（它消耗的是别的账号体系，混进主池统计只会污染判断）。
4. **凭证只进内存**。api_key 从 config.json 读，不写日志、不回显、不进 /health。
5. **一次性转发，失败即返回**。不重试、不排队、不做流式透传（SSE 真流式由上游保证，
   备用通道只保证"有答案"，客户端拿到的是完整结果再分块下发）。
"""

import json
import time
import urllib.error
import urllib.request

_LOCK_STAT = {"hits": 0, "ok": 0, "fail": 0, "last_at": 0.0, "last_model": "", "last_err": ""}

# 这些错误说明"是调用方自己请求错了"，不该烧备用额度
_NO_FALLBACK_HINTS = (
    "400", "invalid_request", "invalid request", "参数", "messages 为空",
    "不支持的", "unsupported", "40011",
)

_OPENAI_KEYS = (
    "messages", "temperature", "top_p", "max_tokens", "max_completion_tokens",
    "stop", "tools", "tool_choice", "response_format", "presence_penalty",
    "frequency_penalty", "seed", "n", "user", "logit_bias",
)


def _cfg():
    """读 config.json。失败返回 {}（= 关闭），不让配置异常把兜底搞崩。"""
    try:
        import workmom_core as WM
        c = WM.cfg() or {}
        return c if isinstance(c, dict) else {}
    except Exception:
        return {}


def settings():
    """解析备用 provider 配置。enabled 由 base_url / api_key / 开关共同决定。"""
    c = _cfg()

    def _s(k, d=""):
        v = c.get(k)
        return str(v).strip() if v is not None else d

    base = _s("fallback_base_url").rstrip("/")
    key = _s("fallback_api_key")
    on = str(c.get("fallback_enabled", "1")).strip().lower() not in ("0", "false", "off", "no")
    model = _s("fallback_model", "deepseek-chat")
    try:
        timeout = float(c.get("fallback_timeout_sec", 120) or 120)
    except Exception:
        timeout = 120.0
    try:
        max_tokens = int(c.get("fallback_max_tokens", 0) or 0)
    except Exception:
        max_tokens = 0
    models = c.get("fallback_models") or {}
    if not isinstance(models, dict):
        models = {}
    return {
        "enabled": bool(on and base and key),
        "base": base, "key": key, "model": model,
        "models": {str(k): str(v) for k, v in models.items()},
        "timeout": max(10.0, min(600.0, timeout)),
        "max_tokens": max(0, max_tokens),
        "why": "" if (on and base and key) else (
            "未配置 fallback_base_url" if not base else
            "未配置 fallback_api_key" if not key else "fallback_enabled=0"),
    }


def pick_model(want, cfg=None):
    """把 WorkBuddy 侧模型名映射到备用侧模型名。没配映射就用 fallback_model。"""
    cfg = cfg or settings()
    want = str(want or "").strip()
    if want and want in cfg["models"]:
        return cfg["models"][want]
    # 模糊匹配：k3.1-pro -> fallback_models 里有 key 命中前缀也认
    for k, v in cfg["models"].items():
        if want and k and (k in want or want in k):
            return v
    return cfg["model"]


def should_fallback(err_text, gate_err=None):
    """是否值得兜。返回 (bool, 原因)。"""
    t = ("%s %s" % (err_text or "", gate_err or "")).lower()
    for h in _NO_FALLBACK_HINTS:
        if h and h in t:
            return False, "调用方请求本身有错（%s），转出去也一样错" % h
    return True, ""


def _post_json(url, payload, key, timeout):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer %s" % key)
    req.add_header("User-Agent", "workmom-relay/0.8.29-fallback")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8", "replace"))


def _normalize(js, model):
    """把 OpenAI 兼容响应整理成 relay 内部统一的 res 结构。"""
    if not isinstance(js, dict):
        raise ValueError("备用 provider 返回非 JSON 对象")
    if js.get("error"):
        e = js["error"]
        msg = e.get("message") if isinstance(e, dict) else str(e)
        raise ValueError("备用 provider 报错：%s" % str(msg)[:160])
    ch = (js.get("choices") or [{}])[0] or {}
    msg = ch.get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):     # 少数实现返回分段数组
        parts = []
        for p in content:
            if isinstance(p, dict):
                parts.append(str(p.get("text") or ""))
            else:
                parts.append(str(p or ""))
        content = "".join(parts)
    tool_calls = msg.get("tool_calls") or []
    finish = ch.get("finish_reason") or ("tool_calls" if tool_calls else "stop")
    usage = js.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    try:
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
    except Exception:
        prompt = completion = 0
    total = usage.get("total_tokens")
    try:
        total = int(total or (prompt + completion))
    except Exception:
        total = prompt + completion
    return {
        "id": js.get("id") or ("fb-%d" % int(time.time())),
        "content": content if isinstance(content, str) else str(content or ""),
        "tool_calls": tool_calls,
        "finish": finish,
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                  "total_tokens": total},
    }


def call(oai_req, err="", gate_err="", model_hint="", log=None):
    """尝试备用 provider。返回 {"ok":bool,"res":dict,"model":str,"err":str,"why":str}。

    只被 server 在直连+CDP 双失败后调用一次。
    """
    cfg = settings()
    if not cfg["enabled"]:
        return {"ok": False, "res": None, "model": "", "err": "", "why": cfg["why"] or "未启用"}
    ok, why = should_fallback(err, gate_err)
    if not ok:
        return {"ok": False, "res": None, "model": "", "err": "", "why": why}

    want = model_hint or oai_req.get("model") or ""
    model = pick_model(want, cfg)
    payload = {"model": model}
    for k in _OPENAI_KEYS:
        if k in oai_req and oai_req.get(k) is not None:
            payload[k] = oai_req[k]
    payload["stream"] = False          # 备用通道只要结果，流式由反代自己分块
    if cfg["max_tokens"] and not (payload.get("max_tokens") or payload.get("max_completion_tokens")):
        payload["max_tokens"] = cfg["max_tokens"]
    if not payload.get("messages"):
        return {"ok": False, "res": None, "model": "", "err": "",
                "why": "请求里没有 messages，无法兜底"}

    url = cfg["base"] + "/chat/completions"
    _LOCK_STAT["last_model"] = model
    try:
        t0 = time.time()
        js = _post_json(url, payload, cfg["key"], cfg["timeout"])
        res = _normalize(js, model)
        _LOCK_STAT["hits"] += 1
        _LOCK_STAT["ok"] += 1
        _LOCK_STAT["last_at"] = time.time()
        if log:
            log("[relay] 账号池+CDP 均不可用（%s），已走备用 provider %s/%s，耗时 %.1fs"
                % (str(err or "")[:80], cfg["base"].split("//")[-1], model, time.time() - t0))
        return {"ok": True, "res": res, "model": model, "err": "", "why": "备用 provider"}
    except Exception as e:
        _LOCK_STAT["hits"] += 1
        _LOCK_STAT["fail"] += 1
        _LOCK_STAT["last_at"] = time.time()
        msg = "%s: %s" % (type(e).__name__, str(e)[:200])
        _LOCK_STAT["last_err"] = msg
        if log:
            log("[relay] 备用 provider 也失败：%s" % msg)
        return {"ok": False, "res": None, "model": model, "err": msg, "why": "备用 provider 失败"}


def snapshot(with_key=False):
    """给 /health 用。永不回显 api_key。"""
    cfg = settings()
    out = {"enabled": cfg["enabled"], "why": cfg["why"] or "",
           "host": (cfg["base"].split("//")[-1] if cfg["base"] else ""),
           "model": cfg["model"], "hits": _LOCK_STAT["hits"],
           "ok": _LOCK_STAT["ok"], "fail": _LOCK_STAT["fail"],
           "last_at": _LOCK_STAT["last_at"], "last_model": _LOCK_STAT["last_model"],
           "last_err": _LOCK_STAT["last_err"][:160]}
    if with_key:   # 只在本地调试显式要求时给真假，永远不给明文
        out["key_set"] = bool(cfg["key"])
    return out
