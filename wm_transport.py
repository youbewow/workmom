# -*- coding: utf-8 -*-
"""wm_transport.py — workmom 直连传输层（P0 架构升级核心）

背景
----
旧实现把上游调用塞进客户端渲染进程（CDP -> window.wb.http.post），
带来四个硬伤：

  P0-1 伪流式：wb.http.post 是「整段 await 回字符串」，页面里既不走 XHR 也不走
       window.fetch（实测两者 hook 计数恒为 0，走的是 Electron 主进程 IPC），
       所以页面侧根本挂不到传输层；Python 侧只能等全文到齐再按 512 字符切片吐。
  P0-2 恒串行：server.py 用一个全局 LOCK 包住整个 CDP eval 往返，并发恒为 1。
  P0-3 卡死：渲染进程主线程一卡，所有请求一起挂，只能重启客户端。
  P0-0 错误失真：上游 429/code 6004 被统一翻成 502 空壳，客户端当网关故障处理，
       用户看不到「额度超限、X 点重置」。

本模块用账号凭证直接打上游 HTTPS API（与 WB 主进程同一条路），
一次解决上述四点：真流式、无锁并发、不依赖渲染进程、状态码原样结构化。

对外接口
--------
    resolve_token(force=False)  -> access token 字符串（带缓存/自动刷新）
    DirectStream(...)           -> 上下文管理器，真流式逐行产出上游 SSE
    parse_error(status, body, headers) -> UpstreamError（结构化错误）
    note_quota(model, quota)    -> 记录配额百分比与重置时间
    quota_snapshot()            -> 供 /relay_state 展示
    cooldown_*                  -> 模型级熔断（6004 后快速失败，不乱打上游）
"""

import json
import os
import re
import sys
import time
import threading
import urllib.error
import urllib.request

# workmom_core 与本文件同目录，直接 import
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import workmom_core as WM  # noqa: E402


# ====================================================================== 常量
DEFAULT_TIMEOUT = 300          # socket 级 idle 超时（真流式下等于「两行之间最长静默」）
CONNECT_TIMEOUT = 30           # 建连超时
TOKEN_MIN_TTL_MS = 6 * 3600 * 1000   # 剩余有效期低于 6h 就顺势刷新
QUOTA_TTL = 1800               # 配额快照保留 30 分钟

# 429/code 6004 消息里抓重置时间，例：将在 2026-11-13 05:56:45 UTC+8 重置
_RE_RESET = re.compile(r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")

_LOG = lambda *_a: None        # 由 server.py 注入


def set_logger(fn):
    global _LOG
    _LOG = fn or (lambda *_a: None)


# ====================================================================== 错误
class UpstreamError(Exception):
    """上游错误的结构化表达。

    http     建议回给客户端的 HTTP 状态码（429/401/400/502/504）
    status   上游真实状态码（可能为 None，表示未拿到响应）
    code     上游业务码字符串，如 "6004" / "11102"
    type     OpenAI 风格 error.type，如 rate_limit_error
    message  给用户看的中文原文（优先上游 displayMsg.zh / msg）
    reset_at 限流重置时间（人可读字符串）
    retry_after 建议等待秒数
    raw      上游原始 body（截断）
    """

    def __init__(self, http=502, status=None, code="", type="api_error",
                 message="upstream error", reset_at="", retry_after=0, raw="",
                 fallbackable=False):
        super().__init__(message)
        self.http = http
        self.status = status
        self.code = str(code or "")
        self.type = type
        self.message = message
        self.reset_at = reset_at or ""
        self.retry_after = int(retry_after or 0)
        self.raw = raw or ""
        # fallbackable=True 表示「换个模型/换条通道还有救」，上层可尝试降级
        self.fallbackable = bool(fallbackable)

    def payload(self):
        err = {"message": self.message, "type": self.type}
        if self.code:
            err["code"] = self.code
        if self.status:
            err["upstream_status"] = self.status
        if self.reset_at:
            err["reset_at"] = self.reset_at
        return {"error": err}

    def __str__(self):
        bits = ["http=%s" % self.http]
        if self.status:
            bits.append("upstream=%s" % self.status)
        if self.code:
            bits.append("code=%s" % self.code)
        return "UpstreamError(%s) %s" % (", ".join(bits), self.message[:160])


def _extract_json(body_bytes):
    """尽力把上游 body 解析成 dict（上游有的错误是 JSON，有的是 openresty HTML）。"""
    if not body_bytes:
        return {}
    try:
        txt = body_bytes.decode("utf-8", "replace").strip()
    except Exception:
        return {}
    if not txt:
        return {}
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def parse_error(status, body_bytes, headers=None):
    """把上游任意错误响应翻译成 UpstreamError。"""
    headers = headers or {}
    obj = _extract_json(body_bytes)
    raw = (body_bytes or b"")[:800].decode("utf-8", "replace")
    code = obj.get("code") if obj.get("code") is not None else ""
    msg = obj.get("msg") or obj.get("message") or ""

    # 上游给了本地化提示就用本地化提示（displayMsg.zh），比 msg 更像人话
    disp = obj.get("displayMsg") or {}
    if isinstance(disp, dict):
        zh = disp.get("zh") or disp.get("zh-hans") or ""
        tips = obj.get("displayTips") or {}
        tip_zh = tips.get("zh") if isinstance(tips, dict) else ""
        if zh:
            msg = zh if not tip_zh else "%s（%s）" % (zh, tip_zh)

    reset_at = ""
    m = _RE_RESET.search(str(obj.get("msg") or ""))
    if m:
        reset_at = m.group(1)

    retry_after = 0
    try:
        retry_after = int(headers.get("Retry-After") or 0)
    except Exception:
        retry_after = 0

    # --- 401/403：凭证问题 ---------------------------------------------
    if status in (401, 403):
        wa = headers.get("WWW-Authenticate") or ""
        detail = "凭证已失效或无权访问上游"
        if "invalid_token" in wa:
            detail = "账号凭证失效（invalid_token），请重新登录客户端或让中转刷新 token"
        return UpstreamError(http=401, status=status, code=code or "invalid_token",
                             type="authentication_error", message=detail, raw=raw,
                             fallbackable=False)

    # --- 429 / 6004：限流（本项目的核心场景） ---------------------------
    if status == 429 or str(code) == "6004":
        if not msg:
            msg = "上游限流：当前账号该模型的使用量已超出频率限制"
        if reset_at:
            msg_cn = "%s（将于 %s 重置）" % (msg, reset_at)
        else:
            msg_cn = msg
        return UpstreamError(http=429, status=status or 429, code=code or "6004",
                             type="rate_limit_error", message=msg_cn,
                             reset_at=reset_at, retry_after=retry_after or 60,
                             raw=raw, fallbackable=True)

    # --- 400 / 422：请求非法 -------------------------------------------
    if status in (400, 422):
        if not msg:
            msg = "上游拒绝了该请求：参数不合法"
        return UpstreamError(http=400, status=status, code=code or "invalid_request",
                             type="invalid_request_error", message=msg, raw=raw,
                             fallbackable=(str(code) == "11102"))

    # --- 404：模型不存在 -----------------------------------------------
    if status == 404:
        return UpstreamError(http=404, status=status, code=code or "not_found",
                             type="invalid_request_error",
                             message=msg or "上游不存在该资源（模型名可能写错）",
                             raw=raw, fallbackable=True)

    # --- 5xx / 其它 ----------------------------------------------------
    if not msg:
        msg = "上游服务异常（HTTP %s）" % status
    return UpstreamError(http=502, status=status, code=code or "upstream_5xx",
                         type="api_error", message=msg, raw=raw, fallbackable=True)


# ====================================================================== 凭证
def _ensure_token(uid, force=False):
    """取票统一入口（selfheal v1）。

    以前这里直连 WM.ensure_fresh_token：AT 一临期就由反代自己打上游 refresh，
    而上游 refresh_token 一次一换，反代刷完客户端手里那份立刻变死票，
    客户端 → 401 → session_expired → 写 .logged-out → 反代读不到 uid → 502 no_account。
    现在改走 workmom_core.token_for_relay：
      客户端在线 → 只消费客户端产出的票，绝不代刷；
      客户端离线且真临期 → 才代刷一次，并把新票回写登录位。
    core 没升级（没有该函数）时回退老逻辑，保证不把反代搞挂。
    """
    fn = getattr(WM, "token_for_relay", None)
    if callable(fn):
        try:
            return fn(uid, force=force)
        except Exception as e:
            _LOG("token_for_relay 异常，回退 ensure_fresh_token：%s: %s"
                 % (type(e).__name__, str(e)[:120]))
    return WM.ensure_fresh_token(uid, force=force)


class _TokenManager(object):
    """access token 缓存：同一 uid 复用，临期自动刷新，刷新失败则强制重试一次。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._token = ""
        self._uid = ""
        self._got_at = 0.0

    def _load(self, force=False):
        uid = WM.current_uid()
        if not uid:
            raise UpstreamError(http=502, code="no_account",
                                type="api_error",
                                message="未找到客户端登录账号，请先登录客户端桌面端",
                                fallbackable=False)
        r = _ensure_token(uid, force=force)
        token = ""
        err = ""
        if isinstance(r, (tuple, list)):
            for x in r:
                if isinstance(x, str) and len(x) > 200:
                    token = x
                elif isinstance(x, str) and not err:
                    err = x
        elif isinstance(r, str):
            token = r
        if not token:
            raise UpstreamError(http=401, code="token_unavailable",
                                type="authentication_error",
                                message="取不到可用凭证：%s" % (err or "备份不存在"),
                                fallbackable=False)
        self._token = token
        self._uid = uid
        self._got_at = time.time()
        return token

    def get(self, force=False, stale_token=""):
        """stale_token 非空表示「这个 token 刚被上游拒绝」，需要强制换新。"""
        with self._lock:
            uid_now = WM.current_uid()
            need = (force or not self._token or self._uid != uid_now
                    or (stale_token and stale_token == self._token)
                    # R7：用校准后的时间判断 token 是否该换，本机慢/快 5 分钟不该提前作废凭证
                    or (server_now() - self._got_at) > 3600)
            if need:
                self._load(force=bool(force or stale_token))
            return self._token

    def invalidate(self, token=""):
        with self._lock:
            if not token or token == self._token:
                self._token = ""
                self._got_at = 0.0
            if token:
                for k in [k for k, v in _PINNED.items() if v[0] == token]:
                    _PINNED.pop(k, None)

    # ---------------- R5：指定账号取凭证（会话粘性用） ----------------
    def get_for(self, uid="", force=False, stale_token=""):
        """按指定 uid 取 token。uid 为空或就是当前账号 → 走原 get()。

        会话粘性的核心需求：某个会话一开始落在哪个号上，后续就继续用那个号的凭证，
        不要因为守护把「当前登录位」切走了，导致同一会话在多个号之间来回跳。
        """
        uid = str(uid or "").strip()
        if not uid:
            return self.get(force=force, stale_token=stale_token)
        try:
            if uid == (WM.current_uid() or ""):
                return self.get(force=force, stale_token=stale_token)
        except Exception:
            return self.get(force=force, stale_token=stale_token)
        with self._lock:
            tok, at = _PINNED.get(uid) or ("", 0.0)
            need = (force or not tok or (stale_token and stale_token == tok)
                    or (server_now() - float(at or 0)) > _PINNED_TTL)
            if not need:
                return tok
            r = _ensure_token(uid, force=bool(force or stale_token))
            token, err = "", ""
            # 按位置解析，别按字符串长度猜 —— 真实 token 长短没有保证，
            # 用「长度 > 200 才算 token」这种土办法，遇到短 token 就会把凭证当成错误信息丢掉。
            if isinstance(r, (tuple, list)) and len(r) >= 2:
                if isinstance(r[0], bool):
                    token = str(r[1] or "")
                    err = str(r[2]) if len(r) > 2 and r[2] else ""
                else:
                    token = str(r[0] or "")
                    err = str(r[1] or "")
            elif isinstance(r, str):
                token = r
            if not token:
                _PINNED.pop(uid, None)
                raise UpstreamError(http=401, code="token_unavailable",
                                    type="authentication_error",
                                    message="账号 %s 取不到可用凭证：%s"
                                            % (uid[:8], err or "备份不存在"),
                                    fallbackable=False)
            _PINNED[uid] = (token, time.time())
            if len(_PINNED) > 64:
                for k in sorted(_PINNED, key=lambda x: _PINNED[x][1])[:16]:
                    _PINNED.pop(k, None)
            return token


# 指定账号的 token 缓存（uid -> (token, at)）。和当前登录位缓存分开存，
# 否则切换登录位时会把「会话粘住的号」的凭证一起冲掉。
_PINNED = {}
_PINNED_TTL = 1800.0


TOKEN = _TokenManager()


def resolve_token(force=False):
    return TOKEN.get(force=force)


# ================================================================== 时钟漂移
# R7：本机时钟一歪，上游按「签发时间/过期时间」校验就会给一串幽灵 401，
# 而 0.8.29 的 R3 把 401 归成 fatal 长静默 —— 等于因为本机时间不准，把好号封 30 分钟。
# 这里用上游响应头 Date 做校准：偏差超阈值就告警并把 skew 记进状态，
# 401 判断时先看是不是时钟歪了（clock_ok=False 就不当凭证问题）。
CLOCK_LOCK = threading.Lock()
CLOCK = {"offset": 0.0, "skew": 0.0, "checked_at": 0.0,
         "warn": False, "sample": "", "n": 0}


def _parse_http_date(dstr):
    """解析 RFC1123 / RFC850 两种 HTTP Date。失败返回 None。"""
    s = str(dstr or "").strip()
    if not s:
        return None
    for fmt in ("%a, %d %b %Y %H:%M:%S GMT", "%A, %d-%b-%y %H:%M:%S GMT",
                "%a %b %d %H:%M:%S %Y"):
        try:
            return time.mktime(time.strptime(s, fmt)) - time.timezone
        except Exception:
            continue
    try:
        import email.utils
        dt = email.utils.parsedate_to_datetime(s)
        if dt is None:
            return None
        return dt.timestamp()
    except Exception:
        return None


def note_server_date(dstr, src=""):
    """用上游 Date 头更新时钟偏差。返回 skew 秒（正=本机慢）。"""
    srv = _parse_http_date(dstr)
    if srv is None:
        return None
    now = time.time()
    skew = srv - now
    warn_sec = 120.0
    try:
        warn_sec = float(WM.cfg().get("clock_skew_warn_sec") or 120)
    except Exception:
        pass
    with CLOCK_LOCK:
        CLOCK["n"] = int(CLOCK.get("n") or 0) + 1
        # 首次采样直接采纳；之后做一阶平滑，避免个别网关返回过期缓存头把 offset 带偏
        if CLOCK["n"] == 1:
            CLOCK["offset"] = skew
        else:
            CLOCK["offset"] = 0.7 * float(CLOCK.get("offset") or 0) + 0.3 * skew
        CLOCK["skew"] = round(skew, 1)
        CLOCK["checked_at"] = now
        was = bool(CLOCK.get("warn"))
        CLOCK["warn"] = abs(CLOCK["offset"]) > warn_sec
        CLOCK["sample"] = str(dstr or "")[:40]
        if CLOCK["warn"] and not was:
            _LOG("时钟漂移告警：本机与上游差 %.0fs（%s，阈值 %.0fs），"
                 "token 时间判断改用校准时间" % (CLOCK["offset"], src or "-", warn_sec))
        elif was and not CLOCK["warn"]:
            _LOG("时钟漂移已恢复：当前偏差 %.0fs" % CLOCK["offset"])
    return skew


def clock_offset():
    return float(CLOCK.get("offset") or 0.0)


def clock_ok(max_skew=None):
    """时钟是否可信。未采样过视为可信（不能因为没数据就否定）。"""
    with CLOCK_LOCK:
        if not CLOCK.get("checked_at"):
            return True
        lim = float(max_skew if max_skew is not None else 120)
        return abs(float(CLOCK.get("offset") or 0.0)) <= lim


def server_now():
    """校准后的「现在是几点」—— 所有和上游比时间的判断都该用它。"""
    return time.time() + clock_offset()


def clock_snapshot():
    with CLOCK_LOCK:
        return dict(CLOCK)


# ====================================================================== 配额
_QUOTA_LOCK = threading.Lock()
_QUOTA = {}   # "uid|model" -> {"percent":..,"reset_at":..,"at":ts,...}

# 落盘额度：反代一重启内存就空，面板就再也说不出「哪个号打满了」。
# 这里把每个「账号×模型」最后一次额度写进 data/quota_last.json，跨重启、跨进程（面板/守护）都能读。
QUOTA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "quota_last.json")
_QUOTA_PERSIST = {}


def _qkey(uid, model):
    """额度键 = 账号 × 模型。只按 model 当键会让换号后的旧百分比盖住新号，判死新号。"""
    return "%s|%s" % (uid or "-", model or "-")


def _qpersist_load():
    global _QUOTA_PERSIST
    if _QUOTA_PERSIST:
        return _QUOTA_PERSIST
    try:
        with open(QUOTA_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            _QUOTA_PERSIST = d
    except Exception:
        _QUOTA_PERSIST = {}
    return _QUOTA_PERSIST


def _qpersist_save():
    try:
        d = os.path.dirname(QUOTA_FILE)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = QUOTA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_QUOTA_PERSIST, f, ensure_ascii=False, indent=1)
        os.replace(tmp, QUOTA_FILE)
    except Exception as e:
        _LOG("写额度文件失败: %s" % e)


def _qfill(item):
    """补人可读字段，供面板/守护直接用。"""
    it = dict(item)
    ra = str(it.get("reset_at") or "")
    if ra.isdigit():
        it["reset_at_human"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                             time.localtime(int(ra)))
    else:
        it["reset_at_human"] = it.get("reset_at_human") or ra
    try:
        it["exhausted"] = bool(float(it.get("percent")) >= 100)
    except Exception:
        it["exhausted"] = bool(it.get("exhausted"))
    return it


def note_quota(model, quota):
    """从响应尾部的 usage.quota 记录配额，供面板展示与预警。

    记下 uid 很关键：额度是按「账号×模型」算的，key 必须带 uid，
    否则换号之后同一个 key 上挂的还是上一个号的旧百分比，守护会把旧号的 92% 当成新号的额度，
    刚切过去就又被判死。
    """
    if not isinstance(quota, dict) or not quota:
        return
    mname = quota.get("model") or model or ""
    try:
        uid = WM.current_uid() or ""
    except Exception:
        uid = ""
    item = {
        "model": mname,
        "percent": quota.get("percent"),
        "reset_at": quota.get("reset_at"),
        "shared_models": quota.get("shared_models") or [],
        "uid": uid,
        "at": int(time.time()),
    }
    key = _qkey(uid, mname)
    with _QUOTA_LOCK:
        _QUOTA[key] = item
        per = _qpersist_load()
        per[key] = item
        _qpersist_save()


def note_quota_exhausted(model, reset_at="", message="", uid=None):
    """上游明确回 6004/429：把这个「账号×模型」直接钉成已用 100%，并落盘。

    这是「哪个号额度耗尽」最可靠的证据 —— 比任何探测都准，因为它就是上游的原话。
    """
    if uid is None:
        try:
            uid = WM.current_uid() or ""
        except Exception:
            uid = ""
    mname = model or ""
    item = {"model": mname, "percent": 100.0, "reset_at": reset_at or "",
            "shared_models": [], "uid": uid, "at": int(time.time()),
            "note": (message or "上游额度耗尽 6004")[:160]}
    key = _qkey(uid, mname)
    with _QUOTA_LOCK:
        _QUOTA[key] = item
        per = _qpersist_load()
        per[key] = item
        _qpersist_save()
    _LOG("额度耗尽落账 %s @%s（重置 %s）" % (str(uid)[:12], mname, reset_at or "-"))


def quota_snapshot():
    out = {}
    now = int(time.time())
    with _QUOTA_LOCK:
        for k, v in _QUOTA.items():
            if now - int(v.get("at") or 0) > QUOTA_TTL:
                continue
            out[k] = _qfill(v)
    return out


def quota_by_uid():
    """uid -> {model: item}：内存实时值 + 落盘历史值合并，面板按账号逐行展示额度用。"""
    out = {}
    merged = {}
    with _QUOTA_LOCK:
        for k, v in _qpersist_load().items():
            if isinstance(v, dict):
                merged[k] = dict(v)
        for k, v in _QUOTA.items():   # 内存值比落盘新，直接覆盖
            merged[k] = dict(v)
    for k, v in merged.items():
        it = _qfill(v)
        uid = it.get("uid") or (k.split("|")[0] if "|" in k else "")
        mname = it.get("model") or (k.split("|")[1] if "|" in k else "")
        if not uid or uid == "-":
            continue
        out.setdefault(uid, {})[mname or "-"] = it
    return out


# ====================================================================== 熔断
_COOLDOWN_LOCK = threading.Lock()
_COOLDOWN = {}   # "uid|model" -> {"until":ts,"reset_at":str,"msg":str,"code":str}


def _ckey(model, uid=None):
    """熔断键 = 账号 × 模型。

    老版本只按 model 熔断：A 号撞了 6004 → 熔断 kimi-k3.1-pro → 换到满额的 B 号，
    结果 B 号也被这条属于 A 号的熔断挡住，反代直接跳过它去换别的模型（就是那次上下文被换坏的起因）。
    """
    return ("%s|%s" % (uid, model)) if uid else (model or "")


def cooldown_set(model, secs, reset_at="", msg="", code="", uid=None):
    key = _ckey(model, uid)
    if not key or secs <= 0:
        return
    with _COOLDOWN_LOCK:
        _COOLDOWN[key] = {"until": time.time() + secs,
                          "reset_at": reset_at or "", "msg": msg or "",
                          "code": str(code or ""),
                          "uid": uid or "", "model": model or ""}
    _LOG("熔断 %s%s：%.0fs 内不再打上游（%s）"
         % ((str(uid)[:8] + " @") if uid else "", model, secs, reset_at or (msg or "")[:40]))


def cooldown_get(model, uid=None):
    key = _ckey(model, uid)
    with _COOLDOWN_LOCK:
        v = _COOLDOWN.get(key)
        if not v:
            return None
        if v["until"] <= time.time():
            _COOLDOWN.pop(key, None)
            return None
        item = dict(v)
        item["left"] = max(0, int(v["until"] - time.time()))
        return item


def cooldown_clear(model="", uid=None):
    """清熔断：传 uid 只清这个号；不传 uid 清该模型在所有号上的熔断；都为空清全部。"""
    with _COOLDOWN_LOCK:
        if not model and not uid:
            _COOLDOWN.clear()
            return
        if model and uid:
            _COOLDOWN.pop(_ckey(model, uid), None)
            return
        if model:
            for k in [k for k in _COOLDOWN if k == model or k.endswith("|" + model)]:
                _COOLDOWN.pop(k, None)
            return
        for k in [k for k in _COOLDOWN if k.startswith(str(uid) + "|")]:
            _COOLDOWN.pop(k, None)


def cooldown_snapshot():
    with _COOLDOWN_LOCK:
        now = time.time()
        return {k: {"left": max(0, int(v["until"] - now)),
                    "reset_at": v.get("reset_at", ""),
                    "msg": v.get("msg", "")[:120]}
                for k, v in _COOLDOWN.items() if v["until"] > now}


# ====================================================================== 域名
def _hosts():
    """主域名 + 备用域名（国内版 workbuddy.cn / 国际版 workbuddy.ai / 同源 codebuddy.cn）。"""
    try:
        primary = (WM.cfg().get("api_host") or "https://www.workbuddy.cn").rstrip("/")
    except Exception:
        primary = "https://www.workbuddy.cn"
    cands = [primary]
    for h in ("https://www.workbuddy.cn", "https://www.codebuddy.cn",
              "https://www.workbuddy.ai"):
        if h not in cands:
            cands.append(h)
    return cands


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
HOST_STATE = {"good": ""}      # 记住最后一次成功的域名，减少切换成本


def _headers(token, stream=True, extra=None):
    h = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + token,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept": "text/event-stream" if stream else "application/json",
        # 不要压缩：压缩流会让逐行读变成整块解压，真流式就没了
        "Accept-Encoding": "identity",
    }
    if extra:
        h.update(extra)
    return h


# ====================================================================== 流式
class DirectStream(object):
    """真流式上游调用。

    用法：
        with DirectStream(body_bytes, model="kimi-k3.1-pro", stream=True) as st:
            st.meta           # {"status":200,"host":...,"headers":{...}}
            for line in st.lines():   # bytes，逐行，实时
                ...
            st.usage / st.quota

    非流式：
        with DirectStream(...) as  st:
            data = st.read_all()      # bytes（完整 JSON）
    """

    def __init__(self, body, model="", stream=True, timeout=DEFAULT_TIMEOUT, path=None,
                 pin_uid="", reuse_token=""):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.model = model or ""
        self.stream = bool(stream)
        self.timeout = timeout or DEFAULT_TIMEOUT
        self.path = path or "/v2/chat/completions"
        self.meta = {}
        self.usage = None
        self.quota = None
        self.token = ""
        # R5：pin_uid 非空表示这条流固定用这个账号的凭证（会话粘性）
        self.pin_uid = str(pin_uid or "")
        self.reuse_token = str(reuse_token or "")
        self.used_uid = ""
        self._resp = None
        self._host = ""
        self._retried_token = False
        self._retried_host = 0

    # ---------------- 上下文管理 ----------------
    def __enter__(self):
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        r, self._resp = self._resp, None
        if r is not None:
            try:
                r.close()
            except Exception:
                pass

    # ---------------- 建连 ----------------
    def open(self):
        """建连；401 会自动刷新 token 重试一次，域名连接失败会顺延备用域名。"""
        hosts = _hosts()
        if HOST_STATE["good"] in hosts:
            hosts.remove(HOST_STATE["good"])
            hosts.insert(0, HOST_STATE["good"])

        last_err = None
        for host in hosts:
            try:
                self._open_one(host)
                HOST_STATE["good"] = host
                return self
            except UpstreamError as e:
                last_err = e
                if e.fallbackable and e.http == 502:
                    # 网络层问题：换域名再试
                    _LOG("直连 %s 失败（%s），尝试下一个域名" % (host, e.message[:60]))
                    continue
                raise
            except Exception as e:
                last_err = UpstreamError(
                    http=502, status=None, code="connect_failed", type="api_error",
                    message="连接上游失败：%s" % str(e)[:160], fallbackable=True)
                _LOG("直连 %s 异常：%s" % (host, str(e)[:120]))
                continue
        raise last_err or UpstreamError(http=502, message="无法连接上游")

    def _open_one(self, host):
        token = ""
        if self.reuse_token:
            token = self.reuse_token
        else:
            # R5：指定了 pin_uid 就用那个号的凭证，不跟着「当前登录位」漂
            token = TOKEN.get_for(self.pin_uid) if self.pin_uid else TOKEN.get()
        url = host + self.path
        req = urllib.request.Request(
            url, data=self.body, method="POST",
            headers=_headers(token, stream=self.stream))
        t0 = time.time()
        try:
            resp = _OPENER.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            # 4xx/5xx：读 body 解析成结构化错误
            try:
                body = e.read()
            except Exception:
                body = b""
            hdrs = dict(e.headers.items()) if e.headers else {}
            err = parse_error(e.code, body, hdrs)
            # token 过期：强制刷新后原地重试一次
            if err.http == 401 and not self._retried_token:
                self._retried_token = True
                TOKEN.invalidate(token)
                if self.pin_uid:
                    # R5：粘住的号凭证过期时，要刷新「那个号」的凭证；
                    # 只刷当前登录位的凭证，粘着的号会拿着同一张废票一直撞墙。
                    try:
                        TOKEN.get_for(self.pin_uid, force=True)
                    except Exception:
                        pass
                _LOG("凭证被上游拒绝，刷新后重试一次")
                return self._open_one(host)
            raise err
        except urllib.error.URLError as e:
            raise UpstreamError(http=502, status=None, code="connect_failed",
                                type="api_error",
                                message="连接上游失败：%s" % str(e.reason)[:160],
                                fallbackable=True)
        except Exception as e:
            raise UpstreamError(http=502, status=None, code="connect_failed",
                                type="api_error",
                                message="连接上游异常：%s" % str(e)[:160],
                                fallbackable=True)

        self._resp = resp
        self._host = host
        self.token = token
        # R5：把「这一枪实际是用哪个号打的」记下来。自由选号时上层拿不到 uid，
        # 只靠当前登录位猜会在切号瞬间记错人，会话粘性台账就跟着错。
        try:
            self.used_uid = self.pin_uid or (WM.current_uid() if WM else "")
        except Exception:
            self.used_uid = self.pin_uid
        hdrs = {}
        try:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
        except Exception:
            pass
        self.meta = {"status": getattr(resp, "status", 200), "host": host,
                     "ctype": hdrs.get("content-type", ""),
                     "headers": hdrs,
                     "ttfb_ms": int((time.time() - t0) * 1000)}
        # R7：每一次成功建连都顺手校准本机时钟（上游 Date 头是免费的校准源）
        try:
            note_server_date(hdrs.get("date"), src=host)
        except Exception:
            pass
        _LOG("直连 %s 建连成功 ttfb=%dms" % (host, self.meta["ttfb_ms"]))

    # ---------------- 读流 ----------------
    def lines(self):
        """逐行产出上游 SSE 原始字节行（实时，不缓存）。

        顺带从 chunk 里捞 usage / quota，供配额面板使用。
        """
        resp = self._resp
        if resp is None:
            return
        try:
            for raw in resp:
                if not raw:
                    continue
                # 捞配额：只有含 quota 的行才解析，避免每行都 json.loads
                if b"quota" in raw or b"usage" in raw:
                    self._sniff(raw)
                yield raw
        except Exception as e:
            # 流中途断开要显式抛出，让上层能生成一条「上游中断」错误事件
            raise UpstreamError(http=502, status=self.meta.get("status"),
                                code="stream_interrupted", type="api_error",
                                message="上游流式响应中断：%s" % str(e)[:160],
                                fallbackable=False)

    def read_all(self):
        """非流式：把 body 读完（bytes）。"""
        resp = self._resp
        if resp is None:
            return b""
        try:
            data = resp.read()
        except Exception as e:
            raise UpstreamError(http=502, status=self.meta.get("status"),
                                code="read_failed", type="api_error",
                                message="读取上游响应失败：%s" % str(e)[:160])
        if b"quota" in data or b"usage" in data:
            for ln in data.split(b"\n"):
                if ln.startswith(b"data:"):
                    self._sniff(ln)
        return data

    def _sniff(self, raw):
        """从一行 SSE 里抽取 usage.quota。"""
        try:
            s = raw.decode("utf-8", "replace").strip()
            if s.startswith("data:"):
                s = s[5:].strip()
            if not s or s == "[DONE]" or not s.startswith("{"):
                return
            obj = json.loads(s)
        except Exception:
            return
        u = obj.get("usage")
        if isinstance(u, dict):
            self.usage = u
            note_quota(self.model, u.get("quota"))


# ====================================================================== 便捷
def stream_chat(body, model="", timeout=DEFAULT_TIMEOUT):
    """便捷入口：返回已建连的 DirectStream（调用方负责 close / with）。"""
    return DirectStream(body, model=model, stream=True, timeout=timeout)


def post_json(body, model="", timeout=CONNECT_TIMEOUT + 240):
    """非流式一次取全（内部仍走 SSE 读取后聚合，调用方一般不用）。"""
    st = DirectStream(body, model=model, stream=False, timeout=timeout)
    st.open()
    return st


def health(timeout=8):
    """轻量探活：验证 token 可用（打一个极小请求，失败也算拿到状态码）。"""
    ok = True
    detail = {}
    try:
        tok = resolve_token()
        detail["token_len"] = len(tok)
        detail["uid"] = WM.current_uid()
    except UpstreamError as e:
        return False, {"error": e.message, "code": e.code}
    except Exception as e:
        return False, {"error": str(e)[:160]}
    # 用 wb-lite（最省的模型）试一发
    try:
        body = json.dumps({"model": "wb-lite",
                           "messages": [{"role": "user", "content": "hi"}],
                           "stream": True, "max_tokens": 8}).encode()
        with DirectStream(body, model="wb-lite", stream=True, timeout=timeout) as st:
            n = 0
            for _ in st.lines():
                n += 1
                if n >= 2:
                    break
        detail["probe"] = "ok"
    except UpstreamError as e:
        ok = e.http in (429,)   # 限流也说明链路通
        detail["probe"] = {"http": e.http, "code": e.code, "msg": e.message[:160]}
    except Exception as e:
        ok = False
        detail["probe"] = str(e)[:160]
    return ok, detail
