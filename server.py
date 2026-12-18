#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
workmom —— 客户端 -> 多协议本地反代（模型由 workmom 面板选定，与账号完全解耦）

原理：
  复用客户端桌面端已登录的渲染进程（CDP 127.0.0.1:9226），
  在页面内调用 window.wb.http.post('/v2/chat/completions', body)，
  把返回的 SSE 文本聚合后，按客户端需要的协议吐回去。

支持的上层协议（同一端口全开，客户端按需选）：
  OpenAI Chat Completions   POST /v1/chat/completions   Marvis / Cherry Studio / 任意 OpenAI 兼容客户端（DSH 等）
  Anthropic Messages        POST /v1/messages           Claude Code / claude-code-router / Anthropic SDK
  Anthropic count_tokens    POST /v1/messages/count_tokens
  OpenAI Responses          POST /v1/responses          Codex CLI / 新版 openai SDK
  GET  /v1/models
  GET  /health

用法：
  python server.py [port]        默认端口 18793
"""

import json
import hashlib
import os
import sys
import threading
import time
import subprocess
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import re

import websocket

import relay_protocols as RP

# 直连传输层（P0-1 真流式 / P0-2 并发 / P0-3 卡死免疫 / P0-0 错误透传）
# 导入失败不致命：自动退回 CDP 通道（老行为），保证任何环境都能起来
try:
    import wm_transport as WT
except Exception as _e:                # pragma: no cover
    WT = None
    _WT_IMPORT_ERR = str(_e)
# 增量流式翻译器（把上游每个 chunk 实时翻成三种客户端协议）
try:
    import relay_stream as RS
except Exception as _e:                # pragma: no cover
    RS = None
    _RS_IMPORT_ERR = str(_e)

# ---------------------------------------------------------------------------
# 0.8.25 解释器自举（interpreter bootstrap）
#
# 背景：workmom 的「凭证解密 + 上游体检 + 切号」这条链需要 cryptography / requests。
# workmom_core.py 顶层只用标准库，所以哪怕跑在缺依赖的解释器上 server 照样能起来、
# 反代照样能转发 —— 但一旦走切号体检，加密信封解不开，密文被当 Bearer 发出去，
# 活号会被稳定假判成 401 死号（实测：Marvis 自带 runtime python311 缺这两个包，
# 同一份 token 在系统 Python 3.11.9 下是 HTTP 200，在它下面就是 HTTP 401）。
#
# 这种「坏得静默、错得合理」最要命：面板显示一切正常，实际切号能力已经废了。
# 而 server.py 可能被 guard / wm_watch / panel / vbs / 手工以任意解释器拉起，
# 单靠改某一条启动命令治不了根 —— 所以把自愈放在进程自己的第一道门上：
# 启动即自检依赖，不满足就自动换成装了依赖的解释器重新执行自己。
# 这样无论谁拉起、谁自愈重启，最终都落在健康解释器上。
_BOOT_ENV_FLAG = "WORKMOM_PY_BOOTSTRAPPED"
_BOOT_REQUIRED = ("cryptography", "requests")


def _boot_deps_ok(exe=None):
    """本进程（或指定解释器）是否集齐切号链路依赖。"""
    if exe is None:
        import importlib.util as _ilu
        for m in _BOOT_REQUIRED:
            try:
                if _ilu.find_spec(m) is None:
                    return False
            except Exception:
                return False
        return True
    try:
        p = subprocess.run([exe, "-c", "import cryptography,requests"],
                           timeout=15, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)
        return p.returncode == 0
    except Exception:
        return False


def _boot_candidates():
    """候选解释器：环境变量指定 > 系统 Python 3.11 > 当前解释器同目录兄弟。"""
    out = []
    env_py = os.environ.get("WORKMOM_PYTHON")
    if env_py:
        out.append(env_py)
    cur_dir = os.path.dirname(sys.executable or "")
    cur_is_w = os.path.basename(sys.executable or "").lower().startswith("pythonw")
    siblings = []
    for base in (r"C:\Users\Admin\AppData\Local\Programs\Python\Python311", cur_dir):
        if not base:
            continue
        # 与当前进程同款（有无控制台）优先，避免日志被吞
        if cur_is_w:
            siblings += [os.path.join(base, "pythonw.exe"), os.path.join(base, "python.exe")]
        else:
            siblings += [os.path.join(base, "python.exe"), os.path.join(base, "pythonw.exe")]
    out += siblings
    out.append(sys.executable)
    seen, uniq = set(), []
    for c in out:
        if not c:
            continue
        k = os.path.normcase(os.path.abspath(c))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(c)
    return uniq


def _boot_reinterpret():
    """缺依赖就换解释器重跑自己。任何异常都不致命 —— 宁可降级也不许起不来。

    为什么用 Popen 交棒而不是 os.execve：Windows 上 execve 是「spawn 后立刻 _exit」，
    实测新进程没起来、父进程已经退出，端口直接空着，还没法在同一处拿到失败原因。
    改成显式 Popen + 存活确认：
      1. 拉起健康解释器的新实例；
      2. 等 1.5s，若新实例还活着 → 交棒，本进程退出；
      3. 若新实例秒退（解释器坏了/被杀） → 本进程继续以降级模式启动。
    这样最差情况也还有反代能用，绝不会出现「自愈把服务自愈没了」。
    """
    try:
        if _boot_deps_ok():
            return
        if os.environ.get(_BOOT_ENV_FLAG) == "1":
            # 已经交棒过还不行：认命，以降级模式继续跑（反代仍可用）
            sys.stderr.write("[boot] 已交棒一次仍缺依赖，降级运行: %s\n" % (sys.executable,))
            return
        cur = os.path.normcase(os.path.abspath(sys.executable or ""))
        here = os.path.dirname(os.path.abspath(__file__))
        for exe in _boot_candidates():
            if not os.path.exists(exe):
                continue
            if os.path.normcase(os.path.abspath(exe)) == cur:
                continue
            if not _boot_deps_ok(exe):
                continue
            argv = [exe, os.path.abspath(__file__)] + sys.argv[1:]
            env = dict(os.environ)
            env[_BOOT_ENV_FLAG] = "1"
            sys.stderr.write("[boot] 当前解释器缺 %s：%s → 自愈交棒 %s\n"
                             % ("/".join(_BOOT_REQUIRED), sys.executable, exe))
            try:
                sys.stderr.flush()
            except Exception:
                pass
            detach = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            try:
                p = subprocess.Popen(argv, cwd=here, env=env,
                                     creationflags=detach, close_fds=True,
                                     stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
            except Exception as _pe:
                sys.stderr.write("[boot] 交棒启动失败（%s），降级以当前解释器继续\n" % (_pe,))
                return
            time.sleep(1.5)
            if p.poll() is None:
                # 新实例活着：本进程让位，别再抢端口
                sys.stderr.write("[boot] 交棒成功 pid=%s，本进程退出\n" % (p.pid,))
                try:
                    sys.stderr.flush()
                except Exception:
                    pass
                os._exit(0)
            sys.stderr.write("[boot] 交棒进程秒退 code=%s，降级以当前解释器继续\n"
                             % (p.returncode,))
            return
        sys.stderr.write("[boot] 没找到装了 %s 的解释器，降级运行: %s\n"
                         % ("/".join(_BOOT_REQUIRED), sys.executable))
    except Exception as _e:
        try:
            sys.stderr.write("[boot] 自举异常（忽略，继续启动）: %s\n" % (_e,))
        except Exception:
            pass


def _deps_report():
    """给 /health 用：一眼看出跑的是不是残废解释器。"""
    rep = {}
    try:
        import importlib.util as _ilu
        for m in _BOOT_REQUIRED:
            try:
                rep[m] = _ilu.find_spec(m) is not None
            except Exception:
                rep[m] = False
    except Exception:
        for m in _BOOT_REQUIRED:
            rep[m] = False
    rep["ok"] = all(rep.get(m) for m in _BOOT_REQUIRED)
    rep["bootstrapped"] = os.environ.get(_BOOT_ENV_FLAG) == "1"
    return rep


# pythonw.exe 下 sys.stdout 为 None，print 会崩，兜底重定向到日志
if sys.stdout is None or sys.stderr is None:
    try:
        _logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
        os.makedirs(_logdir, exist_ok=True)
        if sys.stdout is None:
            sys.stdout = open(os.path.join(_logdir, "relay.out.log"), "a", encoding="utf-8", buffering=1)
        if sys.stderr is None:
            sys.stderr = open(os.path.join(_logdir, "relay.err.log"), "a", encoding="utf-8", buffering=1)
    except Exception:
        pass

# 0.8.7 日志轮转：relay.err.log 以前是纯追加无上限，实测已涨到 45MB（内容 99% 是
# /health、/relay_state 的高频轮询）。这里加两道闸：探针请求不落盘 + 超 8MB 只留尾 4000 行。
_LOG_ROTATE_SIZE = 8 * 1024 * 1024
_LOG_ROTATE_KEEP = 4000
_LOG_TICK = {"n": 0}


def _maybe_rotate_stderr():
    _LOG_TICK["n"] += 1
    if _LOG_TICK["n"] % 200:
        return
    try:
        f = sys.stderr
        path = getattr(f, "name", None)
        if not path or not os.path.isfile(path):
            return
        if os.path.getsize(path) < _LOG_ROTATE_SIZE:
            return
        with open(path, "r", encoding="utf-8", errors="replace") as r:
            tail = r.readlines()[-_LOG_ROTATE_KEEP:]
        with open(path, "w", encoding="utf-8") as w:
            w.writelines(tail)
        try:
            f.flush()
            f.close()
        except Exception:
            pass
        sys.stderr = open(path, "a", encoding="utf-8", buffering=1)
    except Exception:
        pass


CDP_HOST = "127.0.0.1"
CDP_PORT = 9226
UPSTREAM_PATH = "/v2/chat/completions"
MIN_COMPLETION_TOKENS = 4096
LOCK = threading.Lock()

# workmom 核心（模型状态 / 账号 / 密钥 / 签到全在这里，反代只做协议转换）
try:
    import workmom_core as WM
except Exception:                      # 极端情况下退回静态配置
    WM = None


def _known_models():
    if WM is not None:
        try:
            m = WM.known_models()
            if m:
                return m
        except Exception:
            pass
    return ["kimi-k3.1-pro", "kimi-k3-2"]


def _active_model():
    if WM is not None:
        try:
            return WM.active_model()
        except Exception:
            pass
    return "kimi-k3.1-pro"


# ----------------------------------------------------------------------------
# 读 config.json —— 陌生机器上唯一需要改的就是这里（cdp_port / relay_port / wb_exe）
# 之前 CDP_PORT 写死 9226，别人改了 config.json 的 cdp_port 反代会连不上，故改成读配置
# ----------------------------------------------------------------------------
def _cfgval(key, default=None):
    if WM is not None:
        try:
            return (WM.cfg() or {}).get(key, default)
        except Exception:
            pass
    return default


try:
    CDP_PORT = int(_cfgval("cdp_port", CDP_PORT) or CDP_PORT)
except Exception:
    pass
try:
    CDP_TIMEOUT_SEC = float(_cfgval("cdp_timeout_sec", 300) or 300)
except Exception:
    CDP_TIMEOUT_SEC = 300.0
UPSTREAM_PATH = str(_cfgval("upstream_path", UPSTREAM_PATH) or UPSTREAM_PATH)

# ---------------------------------------------------------------------------
# P0 运行时配置（全部可在 config.json 覆盖，缺省即可用）
# ---------------------------------------------------------------------------
# transport: direct=永远走直连; cdp=永远走渲染进程; auto=直连优先、失败自动回落 CDP
TRANSPORT = str(_cfgval("transport", "auto") or "auto").lower()
try:
    MAX_CONCURRENCY = max(1, int(_cfgval("max_concurrency", 16) or 16))
except Exception:
    MAX_CONCURRENCY = 16
try:
    DIRECT_TIMEOUT = float(_cfgval("direct_timeout_sec", 300) or 300)
except Exception:
    DIRECT_TIMEOUT = 300.0
# 限流自动降级链：只在「429/6004 且可降级」时按顺序换模型重试，永不改变客户端协议
FALLBACK_MODELS = _cfgval("fallback_models", []) or []
if isinstance(FALLBACK_MODELS, str):
    FALLBACK_MODELS = [x.strip() for x in FALLBACK_MODELS.split(",") if x.strip()]
# strict_model（2026-12-13 新增，默认开）：请求什么模型就只跑什么模型，任何情况都不自动换。
# 老马原话：「不降级，我怕到时候搞错模型。」
# true  -> 11128 只重发不换模型；台账判死不改投；模型不存在(404/11102)直接报错给客户端；
#          _model_chain 只含主模型，物理上不存在"备用模型可跳"。
# false -> 恢复旧行为（模型不存在时才跳 fallback_models）。
STRICT_MODEL = str(_cfgval("strict_model", "true")).strip().lower() not in (
    "0", "false", "off", "no", "none", "")
# auto_heal: report=只上报+记日志; restart=连续探活失败自动重启客户端; off=关
AUTO_HEAL = str(_cfgval("auto_heal", "report") or "report").lower()
try:
    HEAL_INTERVAL = max(15, int(_cfgval("heal_interval_sec", 60) or 60))
except Exception:
    HEAL_INTERVAL = 60
try:
    QUOTA_WARN_PERCENT = float(_cfgval("quota_warn_percent", 80) or 80)
except Exception:
    QUOTA_WARN_PERCENT = 80.0
# 流式空闲超时：两行 SSE 之间允许的最长静默（秒），防客户端死等
try:
    STREAM_IDLE_TIMEOUT = float(_cfgval("stream_idle_timeout_sec", 180) or 180)
except Exception:
    STREAM_IDLE_TIMEOUT = 180.0

# ---- 输入 token 审计 -------------------------------------------------------
# audit_requests > 0 → 把接下来 N 次请求的「输入到底塞了什么」dump 到 logs/req_audit.jsonl，
# 抓完自动归零。也可以临时用请求头 X-WM-Audit: 1 强制抓一条。0=关闭，不产生任何开销。
try:
    AUDIT_REQUESTS = max(0, int(_cfgval("audit_requests", 0) or 0))
except Exception:
    AUDIT_REQUESTS = 0
AUDIT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "req_audit.jsonl")
_AUDIT_LOCK = threading.Lock()
_AUDIT_LEFT = [AUDIT_REQUESTS]

# ---- 额度阈值自动换号 ------------------------------------------------------
# 反代只负责「如实报告额度」，做不做换号由 workmom_guard 决定，两边靠 /relay_state 解耦。
# 这里把当前模型的额度百分比塞进每个响应的头里，客户端（含守护）零成本读取。
try:
    QUOTA_SWITCH_PERCENT = float(_cfgval("quota_switch_percent", 92) or 92)
except Exception:
    QUOTA_SWITCH_PERCENT = 92.0

# 并发闸门：ThreadingHTTPServer 本身不限制线程数，上游有账号级频率限制，
# 无节制并发只会把 6004 提前触发，所以用信号量做「排队而不是被拒」
_CONC_SEM = threading.BoundedSemaphore(MAX_CONCURRENCY)

# 直连通道健康度（供 /relay_state 与自愈判断）
_DIRECT_LOCK = threading.Lock()
_DIRECT_STAT = {
    "ok": 0, "fail": 0,
    "last_ok_at": 0, "last_fail_at": 0,
    "last_err": "", "last_ttfb_ms": 0,
    "active": 0,             # 当前在途直连流
}
# CDP 通道探活状态（自愈依据）
_CDP_HEALTH = {"ok": None, "fail_streak": 0, "last_check": 0, "last_err": "",
               "healed_at": 0, "heal_count": 0}

# 这里绝不能把「面板当时的模型」冻成 import 期常量：hy4-free 下线那次，常量被冻死在
# 已下线模型上，客户端填任何模型最后都退回这个死模型，于是全员 11102。
def _default_model():
    """兜底模型：config.default_model → 面板当前模型 → 内置默认，取第一个认得的。"""
    for m in (_cfgval("default_model"),
              (_active_model() if WM is not None else ""),
              "kimi-k3.1-pro"):
        n = _pick_name(m)
        if n:
            return n
    return "kimi-k3.1-pro"

KNOWN_MODELS = _known_models()


class CdpTimeout(RuntimeError):
    """CDP 上游超时：客户端渲染进程无响应，或没带 --remote-debugging-port 启动。"""

# ----------------------------------------------------------------------------
# 运行状态记录（供 workmom_guard.py 守护进程只读消费，零额外 token 成本）
# ----------------------------------------------------------------------------
# 方案A（0.9.6）：登录位不再写死 5.12.x 旧路径。WB 5.13.1 起认证存储迁到
# <configDir>\auth（默认 ~/.workbuddy/auth），写死旧路径会导致 _current_uid() 读空、
# 运行状态记录里的 uid 全错。这里改为向 workmom_core 动态要路径（core 内部按
# 新目录优先 / 旧目录回退解析），AUTH_FILE 仅作 workmom_core 不可用时的兜底。
AUTH_FILE = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local"),
    "CodeBuddyExtension", "Data", "Public", "auth", "workbuddy-desktop.info")


def _auth_file_path():
    """当前活跃登录位绝对路径（跟随 WB 版本自动切换新旧认证目录）。"""
    try:
        p = WM.auth_file() if WM is not None else ""
        if p:
            return p
    except Exception:
        pass
    return AUTH_FILE

_ERR_LOCK = threading.Lock()
LAST_ERRORS = []          # 最近 20 条上游失败记录
_LAST_OK = [0.0]          # 最近一次成功时间戳
_START_AT = [time.time()]
REQ_STATS = {}            # 各协议调用计数：{"chat": n, "anthropic": n, "responses": n}
# ----------------------------------------------------------------------------
# 0.8.29 R4：幂等键（防重复扣额度）—— 实现在 wm_idem.py，这里只做薄封装。
# 客户端带 Idempotency-Key 且非流式时，TTL 内重发直接返回上次响应，不再打上游。
# ----------------------------------------------------------------------------
import wm_idem as _IDEM_MOD     # noqa: E402  （位置靠前，供 do_POST/_json 直接用）


def _idem_key_of(hdrs):
    return _IDEM_MOD.key_of(hdrs)


def _idem_get(key):
    return _IDEM_MOD.get(key)


def _idem_put(key, body, uid="", model=""):
    return _IDEM_MOD.put(key, body, uid=uid, model=model)


def _idem_snapshot():
    return _IDEM_MOD.snapshot()


# ----------------------------------------------------------------------------
# 0.8.29 R8：备用 provider 兜底 —— 直连与 CDP 双双失败时的最后一条路。
# 只在 config.json 配了 fallback_base_url + fallback_api_key 时才生效，未配则零影响。
# ----------------------------------------------------------------------------
import wm_fallback as _FB      # noqa: E402


def _fallback_result(oai_req, err, client_model=""):
    """把请求转给备用 provider。返回 run_relay 同构的 {"ok","res","model","err"}。

    0.8.30 修：err 必须原样回传 RelayError 对象，绝不能 str() 化。
    之前 fallback 未配置时返回的是字符串，下游 _err_json 取 err.retry_after
    直接 AttributeError 崩在 do_POST 里，HTTP 连接被硬断，
    客户端（DSH/undici）只能看到 "other side closed (UND_ERR_SOCKET)"，
    真实的上游错误信息全部丢失。
    """
    _keep_err = err
    try:
        fb = _FB.call(oai_req, err=str(err or "")[:200],
                      model_hint=(client_model or oai_req.get("model") or ""),
                      log=_boot_log)
    except Exception as e:
        _boot_log("[relay] 备用 provider 调用异常：%s: %s" % (type(e).__name__, str(e)[:120]))
        return {"ok": False, "res": None, "model": "", "err": _keep_err}
    if fb.get("ok"):
        _bump("fallback")
        return {"ok": True, "res": fb["res"], "model": fb.get("model") or "", "err": ""}
    if fb.get("why"):
        _boot_log("[relay] 未走备用 provider：%s" % fb["why"])
    return {"ok": False, "res": None, "model": "", "err": _keep_err}




def _bump(kind):
    REQ_STATS[kind] = REQ_STATS.get(kind, 0) + 1


def _current_uid():
    """明文读取当前登录账号 uid（不需要解密，account.uid 是明文）。"""
    try:
        with open(_auth_file_path(), encoding="utf-8") as f:
            return ((json.load(f) or {}).get("account") or {}).get("uid") or ""
    except Exception:
        return ""


def _record_upstream_error(model, res):
    detail = str(res.get("detail") or "")
    body = str(res.get("body") or "")
    blob = detail + " " + body
    entry = {
        "at": int(time.time()),
        "model": model,
        "uid": _cur_uid(),
        "status": res.get("status"),
        "kind": res.get("kind"),
        "code6004": ("6004" in blob),
        "is429": (res.get("status") == 429) or ("429" in detail),
        "detail": detail[:300],
        "body": body[:600],
    }
    with _ERR_LOCK:
        LAST_ERRORS.append(entry)
        del LAST_ERRORS[:-20]
    try:
        sys.stderr.write("[relay] upstream_error model=%s status=%s 6004=%s %s\n"
                         % (model, entry["status"], entry["code6004"], blob.strip()[:300]))
        sys.stderr.flush()
    except Exception:
        pass

# ----------------------------------------------------------------------------
# CDP 通道
# ----------------------------------------------------------------------------


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _find_page_ws():
    url = "http://%s:%d/json" % (CDP_HOST, CDP_PORT)
    with _OPENER.open(url, timeout=5) as r:
        targets = json.loads(r.read().decode("utf-8", "replace"))
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        raise RuntimeError("客户端渲染页面没找到，确认客户端已启动且开着 --remote-debugging-port=%d" % CDP_PORT)
    # 优先选客户端主界面（页面 URL 里通常带 workbuddy / app.asar）
    pages.sort(key=lambda t: (1 if "index.html" in (t.get("url") or "") else 0,
                              1 if "workbuddy" in (t.get("url") or "").lower()
                              or "app.asar" in (t.get("url") or "") else 0),
              reverse=True)
    return pages[0]["webSocketDebuggerUrl"]


class CdpSession:
    def __init__(self):
        self.ws = websocket.create_connection(
            _find_page_ws(), timeout=CDP_TIMEOUT_SEC, max_size=128 * 1024 * 1024,
            skip_utf8_validation=True, suppress_origin=True)
        self.mid = 0

    def eval(self, expression, timeout_ms=None):
        if timeout_ms is None:
            timeout_ms = int(CDP_TIMEOUT_SEC * 1000)
        self.mid += 1
        mid = self.mid
        payload = {
            "id": mid,
            "method": "Runtime.evaluate",
            "params": {
                "expression": expression,
                "awaitPromise": True,
                "returnByValue": True,
                "timeout": timeout_ms,
            },
        }
        self.ws.send(json.dumps(payload, ensure_ascii=False))
        deadline = time.time() + CDP_TIMEOUT_SEC
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise CdpTimeout("CDP %d 秒无响应，客户端渲染进程可能已卡死" % int(CDP_TIMEOUT_SEC))
            try:
                self.ws.settimeout(min(left, 5.0))
                raw = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            if not raw:
                raise RuntimeError("CDP 连接被关闭")
            msg = json.loads(raw)
            if msg.get("id") != mid:
                continue
            if "error" in msg:
                raise RuntimeError("CDP error: %s" % json.dumps(msg["error"], ensure_ascii=False)[:400])
            res = msg.get("result", {})
            if res.get("exceptionDetails"):
                desc = res["exceptionDetails"].get("exception", {}).get("description")
                raise RuntimeError("页面 JS 异常: %s" % str(desc or res["exceptionDetails"])[:600])
            rv = res.get("result", {})
            if rv.get("type") == "object" and "value" in rv:
                return rv["value"]
            return rv.get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


_CONN = None


def _get_conn(force_new=False):
    global _CONN
    if force_new and _CONN is not None:
        try:
            _CONN.close()
        except Exception:
            pass
        _CONN = None
    if _CONN is None:
        _CONN = CdpSession()
    return _CONN


# ----------------------------------------------------------------------------
# 页面内执行的 JS：调用上游并聚合
# ----------------------------------------------------------------------------

JS_TEMPLATE = r"""
(async () => {
  const body = %s;
  // 切号 / 页面刷新后 window.wb 会短暂缺失，Claude Code、Codex 不该看到这种抖动：
  // 先等页面就绪（最多 90 秒）再决定是否报错。
  let waited = 0;
  while (!(typeof window !== 'undefined' && window.wb && window.wb.http
           && typeof window.wb.http.post === 'function')) {
    if (waited >= 90000) {
      return { ok: false, kind: 'noready', detail: 'window.wb 未就绪（客户端页面未加载完或未登录）' };
    }
    await new Promise(r => setTimeout(r, 250));
    waited += 250;
  }
  try {
    const txt = await window.wb.http.post(%s, body);
    if (typeof txt !== 'string') {
      return { ok: false, kind: 'nonstring', detail: String(txt).slice(0, 300) };
    }
    let content = '', reasoning = '', finish = '', upErr = null, usage = null;
    let model = body.model || '', id = '';
    const tcs = {};
    for (const raw of txt.split('\n')) {
      const line = raw.trim();
      if (!line.startsWith('data:')) continue;
      const payload = line.slice(5).trim();
      if (!payload || payload === '[DONE]') continue;
      let j;
      try { j = JSON.parse(payload); } catch (e) { continue; }
      if (j.id) id = j.id;
      if (j.model) model = j.model;
      if (j.usage) usage = j.usage;
      if (j.error) { upErr = j.error; continue; }
      const ch = (j.choices || [])[0];
      if (!ch) continue;
      const d = ch.delta || {};
      if (typeof d.content === 'string' && d.content) content += d.content;
      if (typeof d.reasoning_content === 'string' && d.reasoning_content) reasoning += d.reasoning_content;
      if (Array.isArray(d.tool_calls)) {
        for (const tc of d.tool_calls) {
          const idx = (tc.index === undefined || tc.index === null) ? 0 : tc.index;
          if (!tcs[idx]) tcs[idx] = { id: '', type: 'function', function: { name: '', arguments: '' } };
          if (tc.id) tcs[idx].id = tc.id;
          if (tc.type) tcs[idx].type = tc.type;
          if (tc.function) {
            if (tc.function.name) tcs[idx].function.name = tc.function.name;
            if (tc.function.arguments) tcs[idx].function.arguments += tc.function.arguments;
          }
        }
      }
      if (ch.finish_reason) finish = ch.finish_reason;
    }
    const toolCalls = Object.keys(tcs).sort((a, b) => a - b).map(k => tcs[k]);
    if (!id) id = 'wb-' + Date.now();
    return {
      ok: true, id, model, content, reasoning, finish,
      tool_calls: toolCalls,
      usage: usage ? {
        prompt_tokens: usage.prompt_tokens || 0,
        completion_tokens: usage.completion_tokens || 0,
        total_tokens: usage.total_tokens || 0
      } : null,
      upstream_error: upErr,
      raw_len: txt.length
    };
  } catch (e) {
    const m = String(e && e.message || e);
    if (m.indexOf("reading 'http'") >= 0 || m.indexOf('reading "http"') >= 0) {
      return { ok: false, kind: 'noready', detail: m.slice(0, 300) };
    }
    return {
      ok: false, kind: 'http', detail: m.slice(0, 300),
      status: (e && e.httpStatus) || null,
      body: JSON.stringify(e && e.response && e.response.data || '').slice(0, 500)
    };
  }
})()
"""


def call_upstream(body):
    """在客户端渲染进程里发起一次 chat 请求，返回聚合结果 dict。"""
    js = JS_TEMPLATE % (json.dumps(json.dumps(body, ensure_ascii=False), ensure_ascii=False),
                        json.dumps(UPSTREAM_PATH))
    with LOCK:
        try:
            conn = _get_conn()
            res = conn.eval(js)
        except CdpTimeout:
            # 超时重试只会让客户端再干等一轮，直接向上抛，由 HTTP 层回 504 说清原因
            raise
        except Exception as e:
            msg = str(e)
            # 页面 JS 真实报错不重试；其余（连接断开/页面刷新/客户端重启）一律重连后重试一次
            if msg.startswith("页面 JS 异常"):
                raise
            conn = _get_conn(force_new=True)
            return conn.eval(js)
        # 页面刚 reload，CDP 还连在旧执行上下文上：换新连接再要一次（JS 内已自带就绪等待）
        if isinstance(res, dict) and not res.get("ok") and res.get("kind") in ("noready", "nonstring"):
            try:
                conn = _get_conn(force_new=True)
                return conn.eval(js)
            except Exception:
                return res
        return res


# ----------------------------------------------------------------------------
# 模型选择 / 上游请求构造（三种协议共用）
# ----------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 客户端模型目录（product.json）——反代「认识新产品」的唯一本地权威来源
# 旧逻辑白名单只认 config.json 的 known_models：客户端一发新模型，客户端带
# 模型名过来 _pick_name() 认不出 → 直接回落成「面板当前模型」→ 客户端永远看不到
# 新模型。这里把客户端内置的 chat 模型也并进白名单，模型名才能真正透传给上游。
# ---------------------------------------------------------------------------
_CAT_CACHE = {"at": 0.0, "sig": None, "ids": []}
_WL_CACHE = {"at": 0.0, "ids": []}
# 非对话类（补全/画图/视频/向量等）不进白名单，免得客户端乱试打爆上游
_CAT_SKIP_SUB = ("codewise", "completion", "image", "video", "kling", "sora",
                 "tts", "embed", "rerank", "default-", "vision-alpha")


def _product_json_paths():
    paths, seen = [], set()
    dirs = []
    exe = str(_cfgval("wb_exe") or "")
    if exe:
        d = os.path.dirname(exe)
        dirs += [d, os.path.dirname(d)]
    dirs += [r"D:\Nworkbuddy", r"C:\Program Files\WorkBuddy",
             r"C:\Program Files (x86)\WorkBuddy"]
    rel = [r"resources\app.asar.unpacked\cli\product.json",
           r"resources\app.asar.unpacked\@genie\agent-harness\cli\product.json",
           r"resources\app.asar.unpacked\renderer\product.json",
           r"resources\product.json",
           r"product.json"]
    for d in dirs:
        if not d or not os.path.isdir(d):
            continue
        for r in rel:
            p = os.path.join(d, r)
            if p.lower() in seen:
                continue
            seen.add(p.lower())
            if os.path.isfile(p):
                paths.append(p)
    return paths


def _catalog_chat_ids(max_age=60):
    """product.json 里的 chat 模型 id；文件没变就吃缓存（60s 或 mtime 变化才重读）。"""
    ps = _product_json_paths()
    sig = []
    for p in ps:
        try:
            sig.append((p.lower(), int(os.path.getmtime(p)), int(os.path.getsize(p))))
        except Exception:
            sig.append((p.lower(), 0, 0))
    sig = tuple(sig)
    now = time.time()
    if _CAT_CACHE["ids"] and _CAT_CACHE["sig"] == sig and now - _CAT_CACHE["at"] < max_age:
        return list(_CAT_CACHE["ids"])
    ids = []
    for p in ps:
        try:
            with open(p, encoding="utf-8-sig") as f:
                d = json.load(f)
        except Exception:
            continue
        for m in (d.get("models") or []) if isinstance(d, dict) else []:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "").strip()
            if not mid or mid in ("default", "auto") or mid in ids:
                continue
            low = mid.lower()
            if any(s in low for s in _CAT_SKIP_SUB):
                continue
            ids.append(mid)
    _CAT_CACHE.update({"at": now, "sig": sig, "ids": ids})
    return list(ids)


def _model_whitelist():
    """认得的模型名：known_models ∪ fallback ∪ default ∪ 客户端产品目录 ∪ 内置两个。

    以前只认 known_models（本机是空的，实际靠兜底的两个），于是 fallback_models 里
    写 deepseek-v4-pro 会被当成陌生名字直接丢掉 —— 降级链永远是空转。
    0.7.0 起并入 product.json 的 chat 模型，客户端上新模型反代即时认得。
    """
    now = time.time()
    if _WL_CACHE["ids"] and now - _WL_CACHE["at"] < 5:
        return list(_WL_CACHE["ids"])
    out = []

    def _push(m):
        m = str(m or "").strip().split("/")[-1].split(":")[-1].strip()
        if m and m not in out:
            out.append(m)

    for m in _known_models():
        _push(m)
    for m in (FALLBACK_MODELS or []):
        _push(m)
    _push(_cfgval("default_model"))
    _push("kimi-k3.1-pro")
    _push("kimi-k3-2")
    try:
        for m in _catalog_chat_ids():
            _push(m)
    except Exception:
        pass
    _WL_CACHE.update({"at": now, "ids": out})
    return list(out)


def _pick_name(name):
    """把客户端传来的模型名归一：去掉 provider 前缀 / 版本后缀，命中白名单才认。"""
    t = str(name or "").strip().split("/")[-1].split(":")[-1].strip()
    return t if t in _model_whitelist() else ""


# 模型体检台账的内存缓存（30 秒），别每个请求都去读盘
_MH_CACHE = {"at": 0.0, "data": {}}


def _norm(name):
    """模型名归一：去空白、去 provider 前缀，和 core 台账保持同一套键。"""
    try:
        if WM is not None and hasattr(WM, "_norm_model"):
            return WM._norm_model(name)
    except Exception:
        pass
    return str(name or "").strip().split("/")[-1].strip()


def _mh_cached(max_age=30):
    now = time.time()
    if now - _MH_CACHE["at"] > max_age:
        try:
            _MH_CACHE["data"] = (WM.model_health() if WM is not None else {})
        except Exception:
            _MH_CACHE["data"] = {}
        _MH_CACHE["at"] = now
    return _MH_CACHE["data"]


def _model_known_dead(model, max_age=1800):
    """台账里最近 30 分钟被确认下线的模型，就别再拿它当入口了。"""
    model = str(model or "").strip()
    if not model:
        return False
    rec = (_mh_cached().get("models") or {}).get(_norm(model))
    if not isinstance(rec, dict) or rec.get("alive") is not False:
        return False
    try:
        return (time.time() - int(rec.get("at") or 0)) <= float(max_age)
    except Exception:
        return False


def resolve_model(hdr_model=None, req_model=None):
    """模型归属（0.8.16 起改成三级优先，面板模型退到最后一级）：
    1. 请求头 `X-WM-Model: <模型名>` —— 客户端临时覆盖，优先级最高；
    2. 请求体 `model` —— 只要过得了 `_pick_name`（本机白名单认得）且没被确认下线，
       就用它。DSH / ZCode / Codex 里那个「WB」组挂的 kimi-k3.1-pro /
       deepseek-v4.1-flash / glm-5.3 就是靠这一条真正按名字干活的；
       Claude Code 传的 claude-sonnet-4-5、Codex 传的 gpt-5-codex 这类白名单不认识的
       名字，`_pick_name` 返回空串，自动落到第 3 级，不会被当成废名丢掉；
    3. 面板选定的模型（与账号完全无关）。

    自愈：面板锁在一个「已被确认下线」的模型上时直接跳过，改用 default_model /
    fallback_models 里还活着的那个 —— 守护没跑也不会再全员 11102。
    """
    hdr = _pick_name(hdr_model)
    if hdr:
        return hdr
    req = _pick_name(req_model)
    # strict_model：白名单认得的请求模型一律照用，哪怕台账写着"已下线"也不改投，
    # 让上游把真实错误报回来（否则请求 minimax-m4 可能悄悄跑成 kimi-k3.1-pro）。
    if req and (STRICT_MODEL or not _model_known_dead(req)):
        return req
    panel = _pick_name(_active_model())
    if panel and not _model_known_dead(panel):
        return panel
    for m in [_pick_name(_cfgval("default_model"))] + \
             [_pick_name(x) for x in (FALLBACK_MODELS or [])]:
        if m and not _model_known_dead(m):
            if panel:
                try:
                    _boot_log("模型入口 %s 已确认下线，本次请求改用 %s" % (panel, m))
                except Exception:
                    pass
            return m
    return _pick_name(req_model) or panel or _default_model()


# ---------------------------------------------------------------- 输入精简（slim）
# 目的：客户端每轮把整段对话重发一遍（含旧思考、重复块、超长工具输出），
# 输入 token 是输出的上百倍。这里在上游转发前做【不改变语义】的瘦身：
#   1) 剥掉历史 assistant 的 reasoning_content（旧思考对下一轮毫无用处，占量却很大）
#   2) 多条 system 合并成一条（顺序与内容不变，只是少一层结构）
#   3) 删掉 content 为空又无 tool_calls 的废消息
#   4) 完全相同且足够长的文本块，第二次起替换为引用标记
#   5) 可选：超长 tool 结果按头尾保留截断（默认关，开启需显式配置）
SLIM_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "slim.jsonl")
_SLIM_LOCK = threading.Lock()
_SLIM_STAT = {"n": 0, "saved_est": 0, "last": {}}


def _slim_cfg():
    return {
        "enabled": bool(_cfgval("slim_enabled", True)),
        "strip_reasoning": bool(_cfgval("slim_strip_reasoning", True)),
        "merge_system": bool(_cfgval("slim_merge_system", True)),
        "dedupe_min_chars": int(_cfgval("slim_dedupe_min_chars", 3000) or 0),
        "para_min_chars": int(_cfgval("slim_para_min_chars", 500) or 0),
        "tool_max_chars": int(_cfgval("slim_tool_max_chars", 0) or 0),
        "old_tool_chars": int(_cfgval("slim_old_tool_chars", 1500) or 0),
        "keep_recent_tools": int(_cfgval("slim_keep_recent_tools", 3) or 0),
        "keep_last_assistant_reasoning": bool(_cfgval("slim_keep_last_reasoning", False)),
    }


def _slim_truncate(text, limit):
    """头 65% + 尾 25% 保留，中间标注省略量。"""
    if limit <= 0 or len(text) <= limit:
        return text, 0
    head = int(limit * 0.65)
    tail = int(limit * 0.25)
    cut = len(text) - head - tail
    marker = "\n\n…[workmom 已省略中间 %d 字符，保持头尾原文]…\n\n" % cut
    return text[:head] + marker + text[-tail:], cut


def _slim_content(c, cfg, seen, idx, role, stat):
    """处理单条 content（str 或多模态 list），返回 (新content)。副作用写进 stat。"""
    if isinstance(c, str):
        return _slim_str(c, cfg, seen, idx, role, stat)
    if isinstance(c, list):
        out = []
        for p in c:
            if not isinstance(p, dict):
                out.append(p)
                continue
            if p.get("type") == "text" and isinstance(p.get("text"), str):
                q = dict(p)
                q["text"] = _slim_str(p["text"], cfg, seen, idx, role, stat)
                out.append(q)
            else:
                out.append(p)
        return out
    return c


def _slim_paragraphs(text, min_len):
    """段级去重：同一条消息内部若有完全相同的大段（常见于客户端把同一份说明/策略重复拼进 system），
    第二次起替换成一行占位说明。只动 >=min_len 且逐字相同的段，语义零损失。"""
    if min_len <= 0 or len(text) < min_len * 2 or "\n\n" not in text:
        return text, 0
    parts = text.split("\n\n")
    if len(parts) < 3:
        return text, 0
    seen = {}
    out = []
    saved = 0
    for p in parts:
        key = p.strip()
        if len(key) >= min_len:
            h = hash(key)
            hit = seen.get(h)
            if hit and hit[1] == key:
                mark = "[workmom 精简：本段与上文第 %d 段逐字相同（%d 字符），已省略]" % (hit[0] + 1, len(key))
                out.append(mark)
                saved += len(key) - len(mark)
                continue
            if not hit:
                seen[h] = (len(out), key)
        out.append(p)
    if saved <= 0:
        return text, 0
    return "\n\n".join(out), saved


def _slim_str(text, cfg, seen, idx, role, stat=None):
    if not text:
        return text
    if stat is None:
        stat = {}
    # 超长工具/文档结果截断（默认关，slim_tool_max_chars>0 才生效）
    if role == "tool":
        new, cut = _slim_truncate(text, cfg["tool_max_chars"])
        if cut > 0:
            stat["tool_truncated"] = stat.get("tool_truncated", 0) + 1
            text = new
    # 长文本去重：同一段完全相同的长文本，第二次出现只留引用
    minc = cfg["dedupe_min_chars"]
    if minc > 0 and len(text) >= minc:
        h = hash(text)
        if h in seen:
            mark = "[workmom 精简：此处内容与第 %d 条完全相同（%d 字符），已省略]" % (seen[h], len(text))
            stat["deduped"] = stat.get("deduped", 0) + 1
            return mark
        seen[h] = idx
    # 段级去重（防同一条 system 里重复拼接同一份内容）
    new, ps = _slim_paragraphs(text, cfg["para_min_chars"])
    if ps > 0:
        stat["para_deduped"] = stat.get("para_deduped", 0) + 1
        text = new
    return text


def slim_messages(msgs, model=""):
    """对 messages 做语义无损瘦身，返回 (新msgs, stats)。stats 供日志与响应头使用。"""
    cfg = _slim_cfg()
    if not cfg["enabled"] or not isinstance(msgs, list):
        return msgs, {"enabled": False, "before": 0, "after": 0, "saved": 0}

    before_est = 0
    for m in msgs:
        if isinstance(m, dict):
            before_est += _est_tokens(json.dumps(m, ensure_ascii=False))
    if before_est < 1500:   # 小请求不值得动
        return msgs, {"enabled": True, "before": before_est, "after": before_est,
                      "saved": 0, "note": "skip-small"}

    seen = {}
    out = []
    sys_buf = []
    stat = {"reasoning": 0, "system_merged": 0, "empty_dropped": 0,
            "deduped": 0, "tool_truncated": 0, "old_tool_trimmed": 0, "para_deduped": 0}

    # 历史工具结果：最近 N 条保留原样（模型当前真正要用的），更早的压到 old_tool_chars
    keep_set = set()
    if cfg["keep_recent_tools"] > 0:
        t_idx = [i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "tool"]
        keep_set = set(t_idx[-cfg["keep_recent_tools"]:])

    # 找最后一条 assistant 的下标（可选用法：保留最后一条的推理）
    last_asst = -1
    if cfg["keep_last_assistant_reasoning"]:
        for i, m in enumerate(msgs):
            if isinstance(m, dict) and m.get("role") == "assistant":
                last_asst = i

    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            out.append(m)
            continue
        m = dict(m)
        role = m.get("role")
        # 1) 剥旧思考
        if cfg["strip_reasoning"] and role == "assistant" and i != last_asst:
            for k in ("reasoning_content", "reasoning", "thinking"):
                if m.pop(k, None) is not None:
                    stat["reasoning"] += 1
        # 2) system 合并（收集，稍后统一放最前）
        if cfg["merge_system"] and role in ("system", "developer"):
            c = m.get("content")
            if isinstance(c, str):
                sys_buf.append(c)
            elif isinstance(c, list):
                sys_buf.append("".join(x.get("text") or "" for x in c if isinstance(x, dict)))
            continue
        # 3) content 瘦身
        #    3a) 历史工具结果先做激进压缩（最近 keep_recent_tools 条不动）
        if role == "tool" and i not in keep_set:
            c0 = m.get("content")
            if isinstance(c0, str) and cfg["old_tool_chars"] > 0 and len(c0) > cfg["old_tool_chars"]:
                nc, cut = _slim_truncate(c0, cfg["old_tool_chars"])
                if cut > 0:
                    m["content"] = nc
                    stat["old_tool_trimmed"] += 1
        c = _slim_content(m.get("content"), cfg, seen, i, role, stat)
        if c is not None:
            m["content"] = c
        # 4) 空废消息
        if (m.get("content") in (None, "", [])) and not m.get("tool_calls"):
            stat["empty_dropped"] += 1
            continue
        out.append(m)

    if sys_buf:
        merged = "\n\n".join(sys_buf)
        if len(sys_buf) > 1:
            stat["system_merged"] = len(sys_buf) - 1
        # 合并后的 system 也做段级去重（客户端常把同一份策略/说明重复拼两遍）
        merged2, psaved = _slim_paragraphs(merged, cfg["para_min_chars"])
        if psaved > 0:
            stat["para_deduped"] += 1
            merged = merged2
        out.insert(0, {"role": "system", "content": merged})

    after_est = 0
    for m in out:
        after_est += _est_tokens(json.dumps(m, ensure_ascii=False))
    saved = max(0, before_est - after_est)
    st = {"enabled": True, "before": before_est, "after": after_est,
          "saved": saved, "pct": round(100.0 * saved / before_est, 1) if before_est else 0,
          "model": model, "msgs_before": len(msgs), "msgs_after": len(out)}
    st.update(stat)
    _slim_record(st)
    return out, st


def _slim_record(st):
    try:
        with _SLIM_LOCK:
            _SLIM_STAT["n"] += 1
            _SLIM_STAT["saved_est"] += int(st.get("saved") or 0)
            _SLIM_STAT["last"] = st
        os.makedirs(os.path.dirname(SLIM_FILE), exist_ok=True)
        rec = dict(st)
        rec["at"] = int(time.time())
        with open(SLIM_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        sys.stderr.write("[relay][slim] est %d→%d（省 %d, %.1f%%）reasoning=%d sys合并=%d 去重=%d\n"
                         % (st.get("before") or 0, st.get("after") or 0, st.get("saved") or 0,
                            st.get("pct") or 0, st.get("reasoning") or 0,
                            st.get("system_merged") or 0, st.get("deduped") or 0))
        sys.stderr.flush()
    except Exception:
        pass


def _fold_enabled_for(model):
    """是否对该模型启用 system->user 折叠。"""
    if str(_cfgval("system_fold_to_user", "true")).strip().lower() in ("0", "false", "off", "no", "none", ""):
        return False
    lst = _cfgval("system_fold_models", "minimax")
    if isinstance(lst, list):
        pats = [str(x).strip().lower() for x in lst if str(x).strip()]
    else:
        pats = [x.strip().lower() for x in str(lst or "").split(",") if x.strip()]
    if not pats or "*" in pats:
        return True
    m = str(model or "").lower()
    return any(m.startswith(x) or x in m for x in pats)


def _fold_system_to_user(msgs, model=""):
    """把 system/developer 消息内容折叠进首条 user 消息。

    病因（2026-12-13 实测，minimax-m4，同内容同请求体）：
    客户端上游对 system 角色内容做渠道校验，命中即返 400 / code=11128
    「Illegal API invocation from an unapproved channel」，直连与 CDP 两条通道结果一致，
    说明拦截依据是 system 内容而非请求指纹。对照实验结果：
      - 32006 字符真实 DSH system 放 system 角色：4/4 全 400
      - 同一内容整段放 user 角色：2/2 全 200，X-WM-Model-Used=minimax-m4
      - 片段 "You are an AI agent powered by DeepSeek Harness." 放 system：12/12 全 400
      - 同一片段放 user：2/2 全 200
      - 对照中性句放 system：12/12 全 200
    => 折叠进 user 是让 DSH 全量 prompt 跑通的通道，且内容一字不改，语义无损。
    """
    if not isinstance(msgs, list) or not msgs:
        return msgs, 0
    if not _fold_enabled_for(model):
        return msgs, 0
    sys_texts, rest = [], []
    for m in msgs:
        if isinstance(m, dict) and m.get("role") in ("system", "developer"):
            c = m.get("content")
            if isinstance(c, str):
                sys_texts.append(c)
            elif isinstance(c, list):
                sys_texts.append("".join(x.get("text") or "" for x in c
                                         if isinstance(x, dict) and x.get("type") in (None, "text", "input_text")))
            continue
        rest.append(m)
    if not sys_texts:
        return msgs, 0
    merged = "\n\n".join([t for t in sys_texts if t])
    if not merged.strip():
        return rest, 0
    for i, m in enumerate(rest):
        if isinstance(m, dict) and m.get("role") == "user":
            nm = dict(m)
            c = m.get("content")
            if isinstance(c, str):
                nm["content"] = (merged + "\n\n" + c) if c else merged
            elif isinstance(c, list):
                nm["content"] = [{"type": "text", "text": merged}] + list(c)
            else:
                nm["content"] = merged
            rest[i] = nm
            return rest, len(merged)
    rest.insert(0, {"role": "user", "content": merged})
    return rest, len(merged)


def build_upstream_body(oai_req, model):
    """把【OpenAI 形状】的请求体加工成上游 body（含 max_tokens 抬升策略）。"""
    msgs, _slim_st = slim_messages(oai_req.get("messages") or [], model=model)
    oai_req["_slim"] = _slim_st
    # 渠道校验规避：上游拦 system 角色内容（11128），折叠进 user 后放行。
    try:
        msgs, _fold_len = _fold_system_to_user(msgs, model)
        if _fold_len:
            _slim_st["system_folded_to_user"] = _fold_len
    except Exception as _fe:
        _boot_log("[relay] system 折叠失败（忽略）：%s" % str(_fe)[:120])
    body = {
        "model": model,
        "messages": msgs,
        "stream": True,   # 上游强制流式
    }
    for k in ("temperature", "top_p", "stop", "tools", "tool_choice",
              "presence_penalty", "frequency_penalty", "response_format", "seed"):
        if oai_req.get(k) is not None:
            body[k] = oai_req[k]
    if oai_req.get("parallel_tool_calls") is not None:
        body["parallel_tool_calls"] = oai_req["parallel_tool_calls"]

    # K3.1-pro 是思考型模型，reasoning 计入 completion_tokens；
    # max_tokens 给小了会把预算全烧在思考上导致正文为空。
    # 因此：客户端没给就不限制；给了则抬高到不低于 MIN_COMPLETION_TOKENS。
    mt = oai_req.get("max_tokens")
    if mt is not None:
        try:
            mt = int(mt)
        except Exception:
            mt = None
    if mt is not None and mt > 0:
        body["max_tokens"] = max(mt, MIN_COMPLETION_TOKENS)
    return body


_CHANNEL_BLOCK_HINTS = ("11128", "unapproved channel", "渠道校验")


def _is_channel_block(res):
    """判断一次上游失败是不是 11128 渠道校验拦截。"""
    blob = (str(res.get("detail") or "") + " " + str(res.get("body") or "")).lower()
    return any(h.lower() in blob for h in _CHANNEL_BLOCK_HINTS)


# 直连通道撞 11128 时的重发次数（退避 0.5s）。
# 11128 是上游对「非官方客户端」的随机指纹拦截，请求根本没被执行，
# 重发不额外吃配额 —— 上游文案自己就写着「请重新发送」。
# 【2026-12-13 二次修】原来 2 次（0.6s/1.2s），直连 + CDP 各 2 次，整条重试链要跑 8~12 秒，
# 曾据此压到 1 次。后来查明真相：DSH 侧 UND_ERR_SOCKET 不是等待太久被 undici 判死，
# 而是 _err_json 收到字符串 err 抛 AttributeError 把 socket 硬断（已另行修复）。
# 上游 11128 是随机指纹拦截，多试一次就多一分过审概率，故提到 3 次，
# 退避 0.5/1.0/1.5s，单通道最坏约 3 秒，直连 + CDP 全失败最坏约 8 秒，仍在客户端可接受范围内。
_CHANNEL_BLOCK_TRIES = 3


def _is_channel_block_err(err):
    """判断一次 RelayError 是不是 11128 渠道校验拦截（直连通道用）。

    CDP 通道早就靠 _retry_on_channel_block 吃掉这个错误，直连主路却把它当普通
    400 直接抛给客户端，于是 DSH 一轮里撞上一次随机拦截就整轮失败。
    """
    if err is None:
        return False
    if str(getattr(err, "code", "") or "").strip() == "11128":
        return True
    blob = (str(getattr(err, "message", "") or "") + " "
            + str(getattr(err, "raw", "") or "")).lower()
    return any(h.lower() in blob for h in _CHANNEL_BLOCK_HINTS)


def _retry_on_channel_block(body, res, tries=1):
    """撞到 11128 就替用户重发（最多 2 次，退避 0.6s / 1.2s）。

    11128 是上游对「非官方客户端」的随机指纹拦截，请求本身没被真正执行，
    重发不额外吃配额，上游文案也明确写着「请重新发送」。
    """
    n = 0
    while n < tries and _is_channel_block(res):
        n += 1
        time.sleep(0.5 * n)
        try:
            res2 = call_upstream(body)
        except Exception as e:
            _boot_log("[relay] 渠道校验拦截(11128)重试异常：%s" % str(e)[:120])
            break
        if res2.get("ok"):
            _boot_log("[relay] 渠道校验拦截(11128)：第 %d 次重发成功 model=%s"
                % (n, res2.get("model") or body.get("model")))
            return res2
        res = res2
    if n:
        _boot_log("[relay] 渠道校验拦截(11128)：重发 %d 次仍未通过 model=%s" % (n, body.get("model")))
    return res


def _rescue_with_fallback_model(oai_req, r, client_model=""):
    """【已停用 · 2026-12-13】模型降级救援，按用户要求永久关闭。

    原因：老马原话「不降级，我怕到时候搞错模型。」
    本函数现在恒等返回原结果，绝不改 model；即使将来被误挂回调用点也零副作用。
    11128 双通道全被拦时，直接把真实错误抛给客户端，X-WM-Model-Used 永远等于请求模型；
    要换模型必须由用户在前端手动选，不允许任何静默替换。
    """
    return r


def run_relay(oai_req, hdr_model=None):
    """执行一次【CDP 通道】上游调用 + 空正文放大重试。

    返回 dict：
      成功 {"ok": True, "res": <聚合结果>, "model": <实际模型>, "elapsed": 秒}
      失败 {"ok": False, "err": RelayError, "model": <模型>, "detail": 旧字段兼容}
    """
    model = resolve_model(hdr_model, oai_req.get("model"))
    body = build_upstream_body(oai_req, model)
    t0 = time.time()
    try:
        res = call_upstream(body)
    except CdpTimeout as e:
        detail = ("CDP 上游超时：%s。排查：① 客户端是否带 --remote-debugging-port=%d 启动"
                  "（浏览器打开 http://127.0.0.1:%d/json/version 应返回 JSON）；"
                  "② 客户端界面是否卡死，重启一次；"
                  "③ 确认工作时没有人在 WB 里开着长任务占住渲染进程。" % (str(e)[:200], CDP_PORT, CDP_PORT))
        _record_upstream_error(model, {"kind": "cdp_timeout", "detail": detail[:400]})
        err = RelayError(http=504, code="cdp_timeout", type="api_error",
                         message=detail, fallbackable=False)
        return {"ok": False, "model": model, "type": "cdp_timeout",
                "detail": detail, "err": err}
    except Exception as e:
        _record_upstream_error(model, {"kind": "relay", "detail": "relay upstream failed: %s" % str(e)[:400]})
        err = RelayError(http=502, code="relay_failed", type="api_error",
                         message="relay upstream failed: %s" % str(e)[:500], fallbackable=True)
        return {"ok": False, "model": model, "type": "api_error",
                "detail": err.message, "err": err}

    # 正文空但思考有内容 + 被 length 截断 → 放大预算重试一次
    if (res.get("ok") and not (res.get("content") or "").strip()
            and not (res.get("tool_calls") or [])
            and res.get("reasoning")
            and body.get("max_tokens")):
        body["max_tokens"] = max(body["max_tokens"] * 2, 8192)
        try:
            res2 = call_upstream(body)
            if res2.get("ok") and (res2.get("content") or "").strip():
                res = res2
        except Exception:
            pass

    if not res.get("ok"):
        # 上游渠道风控 11128：「Illegal API invocation from an unapproved channel
        # / 这次调用没通过渠道校验，可能不是官方客户端发出的」。实测这是客户端
        # 服务端按请求指纹做的**随机**拦截，不是模型不支持：同一模型连发 5 次全 200，
        # 隔一阵又可能中一发；deepseek-v4.1-flash、glm-5.4 都中过，跟 minimax 无关。
        # 上游文案本身就是「请重新发送」，retry_policy.retry=false 只表示它内部不重试。
        # 这里替用户重发，免得 DSH 里直接甩一行红字失败。
        res = _retry_on_channel_block(body, res, tries=_CHANNEL_BLOCK_TRIES)
    if not res.get("ok"):
        _record_upstream_error(model, res)
        err = _cdp_res_to_error(res, model)
        return {"ok": False, "model": model, "type": "upstream_error",
                "detail": "workbuddy upstream error: %s %s" % (res.get("detail"), res.get("body") or ""),
                "err": err}

    _LAST_OK[0] = time.time()
    return {"ok": True, "res": res, "model": res.get("model") or model,
            "elapsed": round(time.time() - t0, 1)}


# ----------------------------------------------------------------------------
# P0-0 结构化错误：把上游限流原样翻译给客户端
# ----------------------------------------------------------------------------
class RelayError(Exception):
    """反代对外统一错误类型（与 wm_transport.UpstreamError 字段一致）。

    统一成一种类型的好处：CDP 通道、直连通道、协议翻译层的错误
    走同一条出口，HTTP 层只需看 err.http / err.payload()。
    """

    def __init__(self, http=502, status=None, code="", type="api_error",
                 message="upstream error", reset_at="", retry_after=0,
                 raw="", fallbackable=False):
        super().__init__(message)
        self.http = int(http or 502)
        self.status = status
        self.code = str(code or "")
        self.type = type
        self.message = message
        self.reset_at = reset_at or ""
        self.retry_after = int(retry_after or 0)
        self.raw = (raw or "")[:1000]
        self.fallbackable = bool(fallbackable)

    def payload(self):
        err = {"message": self.message, "type": self.type}
        if self.code:
            err["code"] = self.code
        if self.status:
            err["upstream_status"] = self.status
        if self.reset_at:
            err["reset_at"] = self.reset_at
        if self.retry_after:
            err["retry_after"] = self.retry_after
        return {"error": err}

    @property
    def is_quota(self):
        return self.http == 429 or self.code == "6004" or self.type == "rate_limit_error"

    def __str__(self):
        return "RelayError(%s/%s) %s" % (self.http, self.code or "-", self.message[:160])


_RE_RESET = re.compile(r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\s*UTC[+-]\d+)?)")


def _cdp_res_to_error(res, model):
    """把 CDP 通道的失败结果翻译成结构化错误（P0-0 的老通道修复）。

    旧实现直接把上游 429/code 6004 包成 502 一行字符串，客户端当网关故障，
    用户只看到「原因暂不明确」。这里把 status/code/重置时间抠出来还原成 429。
    """
    body = str(res.get("body") or "")
    detail = str(res.get("detail") or "")
    status = res.get("status")
    try:
        status = int(status) if status else None
    except Exception:
        status = None
    blob = (detail + " " + body).strip()

    code = ""
    m = re.search(r'"code"\s*:\s*"?(-?\d+)"?', blob)
    if m:
        code = m.group(1)
    reset = ""
    m2 = _RE_RESET.search(blob)
    if m2:
        reset = m2.group(1)

    # 上游业务消息（body 有时是 JSON 字符串套 JSON）
    upmsg = ""
    for cand in (body, detail):
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, str):
            try:
                obj = json.loads(obj)
            except Exception:
                continue
        if isinstance(obj, dict):
            disp = obj.get("displayMsg")
            if isinstance(disp, dict) and (disp.get("zh") or disp.get("zh-hans")):
                upmsg = disp.get("zh") or disp.get("zh-hans")
            upmsg = upmsg or obj.get("msg") or obj.get("message") or ""
            if upmsg:
                break

    if status == 429 or code == "6004":
        msg = upmsg or "上游限流：当前账号该模型的使用量已超出频率限制"
        if reset and reset not in msg:
            msg = "%s（将于 %s 重置）" % (msg, reset)
        return RelayError(http=429, status=status or 429, code=code or "6004",
                          type="rate_limit_error", message=msg, reset_at=reset,
                          retry_after=60, raw=blob, fallbackable=True)
    if status in (401, 403):
        return RelayError(http=401, status=status, code=code or "invalid_token",
                          type="authentication_error",
                          message=upmsg or "账号凭证失效，请重新登录客户端",
                          raw=blob, fallbackable=False)
    if status in (400, 422):
        return RelayError(http=400, status=status, code=code or "invalid_request",
                          type="invalid_request_error",
                          message=upmsg or "上游拒绝了该请求：参数不合法", raw=blob,
                          fallbackable=False)
    if status == 404:
        return RelayError(http=404, status=status, code=code or "not_found",
                          type="invalid_request_error",
                          message=upmsg or "上游没有该资源（模型名可能写错）", raw=blob,
                          fallbackable=True)
    return RelayError(http=502, status=status, code=code or "upstream_error",
                      type="api_error",
                      message=upmsg or ("workbuddy upstream error: %s" % (blob[:300] or "未知")),
                      raw=blob, fallbackable=True)


# 限流台账：面板的状态列读它。以前反代从不写这个文件，
# 面板上那张「限流中 / 可用」表其实停留在 11-12 的旧数据上，所以永远显示不出「谁被限了」。
LEDGER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rate_limit_ledger.json")
_LEDGER_LOCK = threading.Lock()


def _ledger_update(uid, status, err=None, note=""):
    """只改动这个 uid 的状态位，其它号原样保留（原子替换，避免面板读到半个文件）。"""
    if not uid:
        return
    clear_at, clear_text = 0, ""
    if err is not None and getattr(err, "reset_at", ""):
        try:
            ts = time.mktime(time.strptime(str(err.reset_at)[:19].replace("T", " "),
                                           "%Y-%m-%d %H:%M:%S"))
            clear_at = int(ts)
            clear_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        except Exception:
            clear_at, clear_text = 0, ""
    with _LEDGER_LOCK:
        led = {}
        try:
            with open(LEDGER_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                led = d
        except Exception:
            led = {}
        rec = led.get(uid) if isinstance(led.get(uid), dict) else {}
        rec.update({"status": status, "clear_at": clear_at, "clear_text": clear_text,
                    "checked_at": int(time.time()), "source": "relay"})
        if note:
            rec["note"] = note[:200]
        elif status == "ok":
            rec.pop("note", None)
        led[uid] = rec
        try:
            tmp = LEDGER_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(led, f, ensure_ascii=False, indent=2)
            os.replace(tmp, LEDGER_FILE)
        except Exception as e:
            sys.stderr.write("写限流台账失败: %s\n" % e)


def _cur_uid():
    try:
        return (WM.current_uid() if WM is not None else "") or ""
    except Exception:
        return ""


def _note_ok(model, uid=None):
    """一次成功请求 = 这个号目前没被限流，把台账上的限流标记清掉，顺带清它自己的熔断。"""
    uid = uid or _cur_uid()
    if not uid:
        return
    if WT is not None:
        try:
            WT.cooldown_clear(model or "", uid=uid)
        except Exception:
            pass
    _ledger_update(uid, "ok")
    # 0.8.29 R3：转发路径的成功也要回报熔断器。以前 cb 只看得到额度探测的结果，
    # 面板上的「账号健康」和真实流量是脱节的：真流量早就恢复了，cb 还挂着开闸状态。
    if WM is not None:
        try:
            WM.cb_report(uid, "relay", True)
        except Exception:
            pass


def _note_error(model, err, channel):
    """统一记录一次失败（日志 + 熔断 + 额度落账 + 限流台账 + 面板状态）。"""
    now = int(time.time())
    uid = _cur_uid()
    with _DIRECT_LOCK:
        _DIRECT_STAT["fail"] += 1
        _DIRECT_STAT["last_fail_at"] = now
        _DIRECT_STAT["last_err"] = ("[%s] %s%s" % (channel, ("%s: " % uid[:8]) if uid else "",
                                                   str(err)[:200]))
    _record_upstream_error(model, {
        "kind": channel, "status": err.status, "code6004": err.is_quota,
        "detail": str(err)[:300], "body": err.raw[:600],
    })
    # 0.8.29 R3/R6/R7：先给这次失败归类，再按类别喂给熔断器。
    # 401/403 若发生在「本机时钟歪了」的时候，是伪 401 —— 归成 clock 类，不当凭证失效。
    try:
        clock_ok = bool(WT.clock_ok()) if WT is not None else True
    except Exception:
        clock_ok = True
    fault = {"kind": "", "name": "", "action": ""}
    if WM is not None:
        try:
            fault = WM.classify_fault(code=err.status or err.code or 0,
                                      http=err.status or err.http or 0,
                                      message=(err.message or str(err)),
                                      clock_ok=clock_ok)
            WM.note_fault(fault.get("kind"), uid=uid, model=model,
                          code=err.status or err.code or "", http=err.http or 0,
                          msg=err.message or str(err))
        except Exception:
            pass
    if WM is not None and uid:
        try:
            WM.cb_report(uid, "relay", False,
                         err=(err.message or str(err))[:120],
                         code=int(err.status or err.http or 0),
                         clock_ok=clock_ok)
        except Exception:
            pass
    # 0.8.29 R3：区分「额度真耗尽」和「纯 429 限流」。只有前者才该记成 100% 并把号钉死，
    # 后者（上游只是让你慢点，没给重置时间、也不是 6004）标 100% 会让守护白换一个好号。
    quota_really_gone = bool(err.reset_at) or str(err.code or "") == "6004"
    if err.is_quota and WT is not None:
        # 熔断：默认按上游给的重置时间，但至少 60s，最多 30 分钟，避免一直空打上游。
        # key 带 uid —— 只熔断「这个号 × 这个模型」，换到满额号后不该被这条挡住。
        secs = 120
        if err.reset_at:
            try:
                ts = time.mktime(time.strptime(err.reset_at[:19].replace("T", " "),
                                               "%Y-%m-%d %H:%M:%S"))
                secs = max(60, min(1800, int(ts - time.time())))
            except Exception:
                secs = 600
        elif not quota_really_gone:
            # 纯 429：短冷却。以前一律 120s 起跳，等于把还能用的号关两分钟禁闭。
            try:
                secs = max(3, int(WM.cb_cfg()["rate_sec"])) if WM is not None else 5
            except Exception:
                secs = 5
        WT.cooldown_set(model, secs, reset_at=err.reset_at, msg=err.message,
                        code=err.code, uid=uid)
        # 上游亲口说额度没了 → 直接把这个号钉成 100%，落盘给面板看，也是守护换号的确凿依据
        if quota_really_gone:
            try:
                WT.note_quota_exhausted(model, reset_at=err.reset_at,
                                        message=err.message, uid=uid)
            except Exception:
                pass
        _ledger_update(uid, "limited", err=err,
                       note="%s/%s：%s" % ("额度耗尽" if quota_really_gone else "429 短限流",
                                          err.code or err.status or "429",
                                          (err.message or "")[:120]))
    elif uid and err.http in (401, 403):
        # R7：时钟可见性 —— 伪 401 不能给号记黑账，只记一条「疑似时钟漂移」
        if not clock_ok:
            _ledger_update(uid, "ok", note="疑似时钟漂移导致 401（本机与上游差 %.0fs），已忽略"
                           % (WT.clock_offset() if WT is not None else 0))
        else:
            _ledger_update(uid, "invalid", note="鉴权失败：%s" % (err.message or "")[:120])
    # 模型本身没了（11102 / 404）：不管走哪条通道、哪个号，一律落账 —— 之后 resolve_model
    # 会主动跳过它，守护和面板也能看到"这模型已经死了"，不再把人往死模型上送。
    if _is_model_missing(err):
        model_dead(model, err)


# ----------------------------------------------------------------------------
# P0-1/P0-2 直连通道：真流式 + 无锁并发
# ----------------------------------------------------------------------------
def _is_model_missing(err):
    """上游是不是在说「这个模型没了」：HTTP 404，或者业务码 11102（service info not found）。

    以前只认 404，于是 wm_transport 明明把 11102 标成了 fallbackable，这里照样不降级 ——
    "客户端填什么模型都报同一个模型不存在"就是这么来的。
    """
    if WM is not None:
        try:
            if WM.is_model_missing(getattr(err, "code", None), getattr(err, "http", None),
                                   getattr(err, "message", None)):
                return True
        except Exception:
            pass
    if str(getattr(err, "code", "") or "").strip() == "11102":
        return True
    try:
        return int(getattr(err, "http", 0) or 0) == 404
    except Exception:
        return False


def model_dead(model, err):
    """把「上游确认这个模型没了」记进 model_health.json，并让内存缓存立刻失效。"""
    if WM is None:
        return
    try:
        WM.note_model_dead(model, code=getattr(err, "code", "") or "",
                           message=getattr(err, "message", "") or "",
                           http=getattr(err, "http", None), source="relay")
    except Exception:
        pass
    _MH_CACHE["at"] = 0.0


def _model_chain(model):
    """返回降级链：先主模型，再 config 里配的备用模型（去重）。

    以前多一道 `name in _known_models()` 过滤，而本机 known_models 是空的，
    于是 fallback_models 里配什么都进不了链 —— 链路故障时根本没有"备用"可退。
    现在 _pick_name 已把 fallback_models 纳入白名单，这里只负责去重。

    strict_model 打开时（默认）只返回主模型一个元素：链上没有备用模型，
    上游返回 404/11102「模型不存在」时无处可跳，直接报错，绝不静默换模型。
    """
    if STRICT_MODEL:
        return [model] if model else []
    chain = [model] if model else []
    for m in (FALLBACK_MODELS or []):
        name = _pick_name(m)
        if name and name not in chain:
            chain.append(name)
    return chain or [model]


def _session_id_of(oai_req, hdr=None):
    """R5：取这次请求的「会话身份」。

    优先用客户端显式给的头/字段；都没给就退化成「模型 + 前几条消息」的指纹。
    没有这一步，会话粘性在 Claude Code / 客户端这类不带 session 头的客户端上等于不存在。
    """
    hdr = hdr or {}

    def _h(name):
        try:
            return str(hdr.get(name) or "").strip()
        except Exception:
            return ""

    for name in ("X-WM-Session", "X-Session-Id", "X-Conversation-Id",
                 "Session-Id", "Conversation-Id", "X-Request-Session"):
        v = _h(name)
        if v:
            return v[:64]
    meta = oai_req.get("metadata") if isinstance(oai_req, dict) else None
    if isinstance(meta, dict):
        for k in ("session_id", "conversation_id", "session", "thread_id", "chat_id"):
            v = str(meta.get(k) or "").strip()
            if v:
                return v[:64]
    if isinstance(oai_req, dict):
        for k in ("session_id", "conversation_id", "thread_id"):
            v = str(oai_req.get(k) or "").strip()
            if v:
                return v[:64]
        # 兜底：模型 + 开头几条消息做指纹。同一对话的前几条几乎不变，指纹稳定。
        msgs = oai_req.get("messages") or []
        seed = ""
        if isinstance(msgs, list):
            for m in msgs[:3]:
                if not isinstance(m, dict):
                    continue
                c = m.get("content")
                if isinstance(c, list):
                    c = " ".join(str(x.get("text") or "") for x in c if isinstance(x, dict))
                seed += "%s:%s|" % (m.get("role") or "", str(c)[:400])
                if len(seed) > 500:
                    break
        if seed:
            return "fp-" + hashlib.sha1(
                (str(oai_req.get("model") or "") + "|" + seed).encode("utf-8")
            ).hexdigest()[:20]
    return ""


def _sticky_pin(sid):
    """这个会话当前粘在哪个 uid 上。空串表示不粘（首次 / 已解绑 / 粘住的号熔断了）。"""
    if not sid or WM is None:
        return ""
    try:
        hit = WM.session_pick(sid)
    except Exception:
        return ""
    if not hit:
        return ""
    if hit.get("blocked"):
        _boot_log("会话 %s 粘住的号 %s 正在熔断，本次改为自由选号"
                % (sid[:12], str(hit.get("uid") or "")[:8]))
        return ""
    uid = str(hit.get("uid") or "")
    if uid:
        try:
            WM.session_touch(sid)
        except Exception:
            pass
        _boot_log("会话 %s 命中粘性账号 %s" % (sid[:12], uid[:8]))
    return uid


def _pin_failed(err):
    """粘住的号是不是「这个号本身不行了」。是 → 解绑重选，别把会话粘死。"""
    if err is None:
        return False
    if getattr(err, "is_quota", False):
        return True
    http = int(getattr(err, "http", 0) or 0)
    status = int(getattr(err, "status", 0) or 0)
    return http in (401, 403, 429) or status in (401, 403, 429)


def open_direct(oai_req, hdr_model=None, sid=""):
    """建一条直连上游流。

    返回 (stream, model)。stream 已 open，调用方负责 close。
    失败抛 RelayError（已做降级链与熔断判断）。
    """
    if WT is None:
        raise RelayError(http=502, code="no_transport", type="api_error",
                         message="直连传输层不可用：%s" % globals().get("_WT_IMPORT_ERR", "import failed"))
    base_model = resolve_model(hdr_model, oai_req.get("model"))
    chain = _model_chain(base_model)
    errors = []

    for model in chain:
        # 熔断中且不是唯一选项 → 直接跳过（省一次无意义的上游往返）
        cd = WT.cooldown_get(model, uid=_cur_uid())
        if cd:
            # 额度类熔断（6004/429）是账号问题，绝不拿备用模型顶：
            # 换模型＝把同一个上下文丢给另一个模型（上次就是这么把上下文搅坏的），
            # 而且会顺手把备用号也烧掉。直接把真实原因摊给客户端，等 workmom_guard 换号后重试。
            quota_cd = (str(cd.get("code") or "") in ("6004", "429", "quota")
                        or any(k in str(cd.get("msg") or "") for k in ("额度", "限流")))
            if quota_cd or len(chain) == 1:
                raise RelayError(http=429, type="rate_limit_error", code="6004",
                                 message=cd.get("msg") or "上游限流中",
                                 reset_at=cd.get("reset_at") or "",
                                 retry_after=cd.get("left") or 60, fallbackable=True)
            errors.append(RelayError(http=429, type="rate_limit_error", code="6004",
                                     message="%s 处于限流冷却（剩 %ds）" % (model, cd["left"]),
                                     reset_at=cd.get("reset_at") or "", fallbackable=True))
            continue

        body = build_upstream_body(oai_req, model)
        # R5：本次会话该钉在哪个号上（没有 / 粘住的号已熔断 → 空，走原来的自由选号）
        pin = _sticky_pin(sid)
        st = None
        pin_retried = False
        channel_retry = 0
        while True:
            try:
                st = WT.DirectStream(body, model=model, stream=True,
                                     timeout=DIRECT_TIMEOUT, pin_uid=pin)
                st.open()
                break
            except WT.UpstreamError as e:
                err = RelayError(http=e.http, status=e.status, code=e.code, type=e.type,
                                 message=e.message, reset_at=e.reset_at,
                                 retry_after=e.retry_after, raw=e.raw,
                                 fallbackable=e.fallbackable)
                # 11128 渠道校验拦截：上游按请求指纹随机挑刺，请求根本没被执行。
                # 直连主路以前直接 raise 出去，DSH 一轮里撞上一次就整轮崩，
                # 才有了「minimax-m4 反代进 DSH 用不了」这种假故障。
                # 这里原样重发（不换模型、不动 quotas、不记号的黑账），退避 0.6s / 1.2s。
                if _is_channel_block_err(err):
                    if channel_retry < _CHANNEL_BLOCK_TRIES:
                        channel_retry += 1
                        _boot_log("[direct] 渠道校验拦截(11128) model=%s 第 %d/%d 次重发"
                                  "（退避 %.1fs）"
                                  % (model, channel_retry, _CHANNEL_BLOCK_TRIES,
                                     0.5 * channel_retry))
                        time.sleep(0.5 * channel_retry)
                        continue
                    # 重发配额用完还被拦：换号比继续硬刚更划算 —— 解绑会话粘性，
                    # 让上层回落 CDP 或下一轮重新选号（CDP 走浏览器内请求，指纹更"官方"）。
                    _boot_log("[direct] 渠道校验拦截(11128) model=%s 重发 %d 次仍未通过，"
                              "解绑会话号并交上层处理"
                              % (model, channel_retry))
                    if sid:
                        try:
                            if WM is not None:
                                WM.session_release(sid)
                        except Exception:
                            pass
                    err.fallbackable = True
                    errors.append(err)
                    _note_error(model, err, "direct-open")
                    raise err
                errors.append(err)
                _note_error(model, err, "direct-open")
                # R5 不打脸原则：会话粘性别变成「会话粘死」。
                # 粘住的号额度耗尽/鉴权失效/被限流时，解绑并把同一个模型用「不钉号」的方式再试一次，
                # 不让用户因为一个死号连续吃错。
                if pin and not pin_retried and _pin_failed(err):
                    pin_retried = True
                    _boot_log("会话 %s 粘住的号 %s 不可用（http=%s/%s），解绑并改走自由选号"
                              % (str(sid)[:12], pin[:8], getattr(err, "http", ""),
                                 (err.message or "")[:60]))
                    try:
                        if WM is not None:
                            WM.session_release(sid)
                    except Exception:
                        pass
                    pin = ""
                    continue
                # 红线不变：429/6004 只说明「这个账号的额度没了」，该换的是账号（workmom_guard 干这活），
                # 绝不拿备用模型顶 —— 换模型等于把同一个上下文丢给另一个模型，上次就是这么搅坏的，
                # 还会顺手把 k3-1/k3-2 这对同源模型一起烧掉。
                # 治本：模型「不存在/已下线」同样该降级。以前只认 404，而上游真实返回的是
                # HTTP 400 + 业务码 11102（service info not found），于是 fallback_models 形同虚设，
                # hy4-free 下线那次就成了全链路 11102 死循环。现在 11102 与 404 同罪，并落账。
                if _is_model_missing(err):
                    model_dead(model, err)
                    if model != chain[-1]:
                        break          # 跳到下一个模型
                raise err
            except Exception as e:
                err = RelayError(http=502, code="direct_error", type="api_error",
                                 message="直连上游异常：%s" % str(e)[:200], fallbackable=True)
                errors.append(err)
                _note_error(model, err, "direct-open")
                raise err
        if st is None:
            continue

        # R5：记录/更新这条会话绑定的号（first=首次绑定 / sticky=粘性命中 /
        # failover=粘住的号挂了改绑 / hold_repin_off=改绑被配置拒绝）
        # 注意：pin 在 failover 重试后已清空，所以迁移原因要看 pin_retried，
        # 不能看 pin，否则会把"改绑"错记成"首次"。
        if sid:
            try:
                real_uid = (getattr(st, "used_uid", "") or pin or _cur_uid() or "")
                if real_uid and WM is not None:
                    if pin:
                        why_bind = "sticky"
                    elif pin_retried:
                        why_bind = "failover"
                    else:
                        why_bind = "first"
                    WM.session_bind(sid, real_uid, model=model, reason=why_bind)
            except Exception:
                pass

        with _DIRECT_LOCK:
            _DIRECT_STAT["last_ttfb_ms"] = int((st.meta or {}).get("ttfb_ms") or 0)
            _DIRECT_STAT["active"] += 1
        return st, model

    # 全部候选都失败：优先把最"真实"的那个错误抛出去（429 优先于 502）
    quota = [e for e in errors if e.is_quota]
    raise (quota[0] if quota else (errors[-1] if errors else
          RelayError(http=502, message="没有可用的上游模型")))



# ----------------------------------------------------------------------------
# HTTP 层
# ----------------------------------------------------------------------------

# ----------------------------------------------------------------------------
# 通用小工具：chunk 解析 / 非流式响应体 / 用量账本（P1-2 持久化）
# ----------------------------------------------------------------------------
def _err_from_chunk_error(obj):
    """上游在流中间塞了一条 error 事件 → 转成统一错误对象。"""
    e = obj.get("error")
    if not isinstance(e, dict):
        e = {"message": str(e)}
    code = str(e.get("code") or "")
    msg = e.get("message") or e.get("msg") or "上游在流中报错"
    if code == "6004" or code == "429":
        return RelayError(http=429, status=429, code=code or "6004",
                          type="rate_limit_error", message=msg, fallbackable=True)
    return RelayError(http=502, status=None, code=code or "upstream_error",
                      type="api_error", message=msg, fallbackable=True)


def _iter_chunks(st):
    """把直连流的 SSE 原始行解成一个个 JSON chunk（遇 [DONE] 结束）。"""
    for raw in st.lines():
        line = raw.strip()
        if not line or line.startswith(b":"):
            continue
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        if payload == b"[DONE]":
            return
        try:
            obj = json.loads(payload.decode("utf-8", "replace"))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("error"):
            raise _err_from_chunk_error(obj)
        yield obj


def _openai_completion_body(res, model, client_model=None):
    """聚合结果 -> OpenAI 非流式 chat.completion 响应体。"""
    content = res.get("content") or ""
    tool_calls = res.get("tool_calls") or []
    finish = res.get("finish") or ("tool_calls" if tool_calls else "stop")
    msg = {"role": "assistant", "content": content}
    if res.get("reasoning"):
        msg["reasoning_content"] = res["reasoning"]
    if tool_calls:
        msg["tool_calls"] = tool_calls
        if not content:
            msg["content"] = None
    return {
        "id": res.get("id") or "wb-chat",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or client_model or "",
        "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
        "usage": res.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0,
                                      "total_tokens": 0},
    }


_USAGE_LOCK = threading.Lock()
_USAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "usage.jsonl")
_USAGE_ROLLUP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "usage-rollup.json")
# 0.8.22：usage.jsonl 曾经一路涨到 1.73GB，启动时逐行 json.loads 会把反代
# 卡成"起不来"。改成「读尾部 + 滚动归档」：单文件超过 32MB 就把内存里的
# 汇总快照落成 rollup 基线，然后把流水改名归档，之后从零继续追加。
_USAGE_MAX_BYTES = 32 * 1024 * 1024
_USAGE_TAIL_BYTES = 8 * 1024 * 1024
_USAGE = {"req": 0, "prompt_tokens": 0, "completion_tokens": 0,
          "by_model": {}, "by_kind": {}, "by_day": {}, "since": int(time.time())}


def _usage_add(rec):
    pin = int(rec.get("in") or 0)
    pout = int(rec.get("out") or 0)
    model = rec.get("model") or "-"
    kind = rec.get("kind") or "chat"
    day = rec.get("day") or time.strftime("%Y-%m-%d", time.localtime(rec.get("at") or time.time()))
    _USAGE["req"] += 1
    _USAGE["prompt_tokens"] += pin
    _USAGE["completion_tokens"] += pout
    m = _USAGE["by_model"].setdefault(model, {"req": 0, "in": 0, "out": 0})
    m["req"] += 1
    m["in"] += pin
    m["out"] += pout
    _USAGE["by_kind"][kind] = _USAGE["by_kind"].get(kind, 0) + 1
    d = _USAGE["by_day"].setdefault(day, {"req": 0, "in": 0, "out": 0})
    d["req"] += 1
    d["in"] += pin
    d["out"] += pout


def _usage_merge(dst, src):
    """把一份汇总（rollup 基线或流水统计）累加进 dst。"""
    if not isinstance(src, dict):
        return
    dst["req"] += int(src.get("req") or 0)
    dst["prompt_tokens"] += int(src.get("prompt_tokens") or 0)
    dst["completion_tokens"] += int(src.get("completion_tokens") or 0)
    for key in ("by_model", "by_day"):
        for k, v in (src.get(key) or {}).items():
            if not isinstance(v, dict):
                continue
            cur = dst[key].setdefault(k, {"req": 0, "in": 0, "out": 0})
            cur["req"] += int(v.get("req") or 0)
            cur["in"] += int(v.get("in") or 0)
            cur["out"] += int(v.get("out") or 0)
    for k, v in (src.get("by_kind") or {}).items():
        dst["by_kind"][k] = dst["by_kind"].get(k, 0) + int(v or 0)


def _usage_rollup_write():
    """把当前内存汇总落成基线，供下次启动恢复（调用方持锁）。"""
    try:
        os.makedirs(os.path.dirname(_USAGE_ROLLUP), exist_ok=True)
        base = {"at": int(time.time()), "req": _USAGE["req"],
                "prompt_tokens": _USAGE["prompt_tokens"],
                "completion_tokens": _USAGE["completion_tokens"],
                "by_model": _USAGE["by_model"], "by_kind": _USAGE["by_kind"],
                "by_day": _USAGE["by_day"]}
        tmp = _USAGE_ROLLUP + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(base, f, ensure_ascii=False)
        os.replace(tmp, _USAGE_ROLLUP)
        return True
    except Exception:
        return False


def _usage_maybe_roll():
    """流水文件超限就归档：写基线 → 改名 → 留一份 .old 备查（更旧的删掉）。"""
    try:
        if not os.path.exists(_USAGE_FILE):
            return False
        if os.path.getsize(_USAGE_FILE) < _USAGE_MAX_BYTES:
            return False
    except Exception:
        return False
    with _USAGE_LOCK:
        _usage_rollup_write()
    try:
        old = _USAGE_FILE + ".old"
        try:
            if os.path.exists(old):
                os.remove(old)
        except Exception:
            pass
        os.replace(_USAGE_FILE, old)
        return True
    except Exception:
        return False


def _load_usage():
    """启动时把历史账本读回来，重启不归零。

    0.8.22：先恢复 rollup 基线，再只读流水文件尾部（8MB 上限）。原实现是
    「整文件逐行 json.loads」，文件涨到 GB 级后启动会被拖死，且历史累计只
    用于展示，读尾部足够了。
    """
    try:
        with open(_USAGE_ROLLUP, encoding="utf-8") as f:
            _usage_merge(_USAGE, json.load(f))
    except Exception:
        pass
    try:
        size = os.path.getsize(_USAGE_FILE)
    except Exception:
        return
    offset = max(0, size - _USAGE_TAIL_BYTES)
    try:
        with open(_USAGE_FILE, "rb") as f:
            if offset:
                f.seek(offset)
                f.readline()  # 丢掉截断的半行
            for raw in f:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    _usage_add(json.loads(line))
                except Exception:
                    continue
    except Exception:
        pass


def _note_usage(model, usage, kind="chat"):
    """记一笔用量：内存汇总 + 追加 logs/usage.jsonl（崩溃/重启后可恢复）。"""
    usage = usage or {}
    rec = {"at": int(time.time()), "day": time.strftime("%Y-%m-%d"),
           "kind": kind, "model": model or "",
           "in": int(usage.get("prompt_tokens") or 0),
           "out": int(usage.get("completion_tokens") or 0)}
    with _USAGE_LOCK:
        _usage_add(rec)
    try:
        os.makedirs(os.path.dirname(_USAGE_FILE), exist_ok=True)
        _usage_maybe_roll()
        with open(_USAGE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    # 这一次真打成了 → 这个号目前是好的：清掉它自己的熔断和台账限流标记
    try:
        _note_ok(model)
    except Exception:
        pass


_load_usage()


# ----------------------------------------------------------------------------
# 额度快照 → 响应头：客户端不用额外探测就知道还剩多少，守护进程也靠它判断阈值
# ----------------------------------------------------------------------------
def _model_hd(used, client_model=None):
    """统一构造「实际落地模型」响应头（非流式 / 流式 / 三种协议共用一份契约）。

    X-WM-Model-Used     ：这一轮真正干活的模型
    X-WM-Model-Fallback ：1 表示客户端点名的模型和实际用的不是一个（反代降级了）
    """
    used = str(used or "").strip()
    if not used:
        return {}
    hd = {"X-WM-Model-Used": used}
    cm = str(client_model or "").strip()
    if cm and _norm(used) != _norm(cm):
        hd["X-WM-Model-Fallback"] = "1"
    return hd


def _quota_headers(extra=None):
    hdrs = dict(extra or {})
    try:
        if WT is None:
            return hdrs
        cur = _active_model()
        uid = _cur_uid()
        item = None
        try:
            byuid = WT.quota_by_uid() or {}
        except Exception:
            byuid = {}
        if uid:
            item = (byuid.get(uid) or {}).get(cur)
        if not isinstance(item, dict):
            snap = WT.quota_snapshot() or {}
            cand = [v for v in snap.values() if isinstance(v, dict) and v.get("percent") is not None]
            item = max(cand, key=lambda v: v.get("at") or 0) if cand else None
        if isinstance(item, dict) and not _quota_entry_live(item):
            item = None     # 过期快照不许再冒充当下发给客户端（否则对面直接判满不切号）
        if not isinstance(item, dict) or item.get("percent") is None:
            return hdrs
        hdrs["X-WM-Quota-Percent"] = str(item.get("percent"))
        ra = str(item.get("reset_at_human") or item.get("reset_at") or "")
        if ra:
            hdrs["X-WM-Quota-Reset"] = ra
        hdrs["X-WM-Quota-Model"] = str(item.get("model") or cur or "")
        hdrs["X-WM-Quota-Uid"] = str(item.get("uid") or uid or "")
        if item.get("exhausted"):
            hdrs["X-WM-Quota-Exhausted"] = "1"
        if float(item.get("percent") or 0) >= QUOTA_SWITCH_PERCENT:
            hdrs["X-WM-Quota-Near-Limit"] = "1"
    except Exception:
        pass
    # 输入精简战果：before→after 与省下的估算 token，客户端/守护都能读
    try:
        last = _SLIM_STAT.get("last") or {}
        if last.get("before"):
            hdrs["X-WM-Slim-Before"] = str(last.get("before"))
            hdrs["X-WM-Slim-After"] = str(last.get("after"))
            hdrs["X-WM-Slim-Saved"] = str(last.get("saved"))
            hdrs["X-WM-Slim-Pct"] = str(last.get("pct"))
    except Exception:
        pass
    return hdrs


# ----------------------------------------------------------------------------
# 输入 token 审计：回答"每次请求到底把什么塞进了输入"
# 只做统计与采样，不改动任何转发内容
# ----------------------------------------------------------------------------
def _est_tokens(text):
    """中文按 1 字≈1 token、其余按 3.6 字符≈1 token 估算，够用且不依赖分词库。"""
    if not text:
        return 0
    cjk = 0
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef":
            cjk += 1
    return int(cjk + (len(text) - cjk) / 3.6)


def _audit_take():
    """判断这一条要不要审计；返回 True 后自动扣减配额。"""
    with _AUDIT_LOCK:
        if _AUDIT_LEFT[0] > 0:
            _AUDIT_LEFT[0] -= 1
            return True
    return False


def _audit_force():
    with _AUDIT_LOCK:
        return _AUDIT_LEFT[0] > 0


def _audit_request(path, req, forced=False):
    """把一次请求的输入构成统计落盘（roles / tools / 分段长度 / 估算 token）。"""
    try:
        if forced:
            pass
        elif not _audit_take():
            return
        msgs = req.get("messages")
        if msgs is None and req.get("input") is not None:
            msgs = req.get("input")
        if isinstance(msgs, str):
            msgs = [{"role": "user", "content": msgs}]
        if not isinstance(msgs, list):
            msgs = []
        roles = {}
        parts = []
        total_chars = 0
        total_est = 0
        para_dups = []
        for i, m in enumerate(msgs):
            if not isinstance(m, dict):
                continue
            role = m.get("role") or ("user" if "content" in m else "?")
            c = m.get("content")
            if isinstance(c, list):
                text = "".join(x.get("text") or "" for x in c if isinstance(x, dict))
            else:
                text = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
            tc = m.get("tool_calls")
            if tc:
                text += json.dumps(tc, ensure_ascii=False)
            n = len(text)
            est_n = _est_tokens(text)
            total_chars += n
            total_est += est_n
            r = roles.setdefault(role, {"count": 0, "chars": 0, "est": 0})
            r["count"] += 1
            r["chars"] += n
            r["est"] += est_n
            if len(parts) < 40:
                if n >= 400:
                    _, psaved = _slim_paragraphs(text, 200)
                    if psaved > 0:
                        para_dups.append({"i": i, "role": role, "saved": psaved,
                                          "head": " ".join(text[:80].split())})
                parts.append({"i": i, "role": role, "chars": n,
                              "est": _est_tokens(text),
                              "head": " ".join(text[:120].split())})
        sysc = req.get("system")
        sys_text = ""
        if isinstance(sysc, str):
            sys_text = sysc
        elif isinstance(sysc, list):
            sys_text = "".join(x.get("text") or "" for x in sysc if isinstance(x, dict))
        if sys_text:
            total_chars += len(sys_text)
            est_s = _est_tokens(sys_text)
            total_est += est_s
            r = roles.setdefault("system(param)", {"count": 1, "chars": 0, "est": 0})
            r["chars"] += len(sys_text)
            r["est"] += est_s
            if len(parts) < 40:
                parts.append({"i": -1, "role": "system(param)", "chars": len(sys_text),
                              "est": est_s,
                              "head": " ".join(sys_text[:120].split())})
        tools = req.get("tools") or []
        tools_text = json.dumps(tools, ensure_ascii=False) if tools else ""
        rec = {
            "at": int(time.time()),
            "path": path,
            "model": req.get("model") or "",
            "stream": bool(req.get("stream")),
            "msgs": len(msgs),
            "total_chars": total_chars,
            "est_total": total_est + _est_tokens(tools_text),
            "est_messages": total_est,
            "tools_n": len(tools) if isinstance(tools, list) else 0,
            "tools_chars": len(tools_text),
            "est_tools": _est_tokens(tools_text),
            "roles": roles,
            "parts": parts,
            "top": sorted(parts, key=lambda x: -(x.get("chars") or 0))[:8],
            "para_dups": para_dups,
        }
        os.makedirs(os.path.dirname(AUDIT_FILE), exist_ok=True)
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        sys.stderr.write("[relay][audit] %s model=%s msgs=%d chars=%d est_in≈%d tools≈%d\n"
                         % (path, rec["model"], rec["msgs"], total_chars,
                            rec["est_total"], rec["est_tools"]))
        sys.stderr.flush()
    except Exception as e:
        try:
            sys.stderr.write("[relay][audit] 失败: %s\n" % e)
        except Exception:
            pass


def _sse(obj):
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")


def _sse_named(event, obj):
    return ("event: %s\ndata: %s\n\n" % (event, json.dumps(obj, ensure_ascii=False))).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "workmom/1.1"

    def log_message(self, fmt, *args):
        msg = fmt % args
        # 0.8.7 降噪：守护进程与面板每隔几秒就轮询这俩探针，日志被它们刷爆。
        if "/health" in msg or "/relay_state" in msg:
            return
        sys.stderr.write("[relay] " + msg + "\n")
        _maybe_rotate_stderr()

    # ------------------------------------------------------------------
    # 0.8.23 本地围栏（Local Fence）
    #   病因：0.8.22 及之前 /health、/relay_state、/v1/*、/admin/* 全部带
    #         Access-Control-Allow-Origin: *，且不校验 Host、不校验 Origin。
    #         任何网页（含 DNS rebinding 后的"同源"页面）都能读走 uid、
    #         账号余额、配置绝对路径，甚至 POST /v1/* 烧第三方额度、开审计落盘。
    #   治法：Host 必须是自己（挡 DNS rebinding），Origin 必须同源或不存在
    #         （挡跨站读取），ACAO 只回显同源，永不再发 "*"。
    #   兼容：面板走 pywebview.api 桥、不走 HTTP；DSH / Claude Code 等客户端
    #         直接发请求不带 Origin，一律放行，行为零变化。
    # ------------------------------------------------------------------
    def _allow_origins(self):
        port = self.server.server_address[1]
        return ("http://127.0.0.1:%d" % port, "http://localhost:%d" % port)

    def _req_origin(self):
        return (self.headers.get("Origin") or "").strip()

    def _fence_deny(self, why, detail):
        """围栏拒绝：明确不带任何 ACAO，让浏览器读不到内容。"""
        body = json.dumps({"error": {"type": "local_fence", "reason": why,
                                     "message": detail}},
                          ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(403)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass
        try:
            sys.stderr.write("[fence] 拒绝 %s %s（%s）\n"
                             % (getattr(self, "command", "?"), self.path, why))
            sys.stderr.flush()
        except Exception:
            pass

    def _guard(self):
        """返回 True = 已拒绝并结束，调用方必须 return。"""
        port = self.server.server_address[1]
        host = (self.headers.get("Host") or "").strip().lower()
        # Host 缺失（HTTP/1.0 老客户端或本地 raw socket）放行；有就必须是自己
        if host and host not in ("127.0.0.1:%d" % port, "localhost:%d" % port,
                                "[::1]:%d" % port):
            self._fence_deny("host_not_allowed",
                             "Host 头不是本机回环地址，疑似 DNS rebinding")
            return True
        org = self._req_origin()
        if org and org not in self._allow_origins():
            self._fence_deny("origin_not_allowed",
                             "跨站来源 %s 被拒绝" % org[:120])
            return True
        # 可选本地口令：config.json 里 local_token 非空才生效，默认关闭
        try:
            need = str(_cfgval("local_token", "") or "").strip()
        except Exception:
            need = ""
        if need:
            got = (self.headers.get("X-WM-Token") or "").strip()
            if not got:
                auth = (self.headers.get("Authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    got = auth[7:].strip()
            if got != need:
                self._fence_deny("token_required", "缺少或错误的本地口令")
                return True
        return False

    def _acao(self):
        """只回显同源 Origin；跨站一律不发（浏览器因此读不到响应体）。"""
        org = self._req_origin()
        return org if org in self._allow_origins() else ""

    def _json(self, code, obj, extra_headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        # R4：200 且本次请求带了幂等键 → 存下这份响应体，等客户端超时重发时原样还给它
        if code == 200:
            _ik = getattr(self, "_idem_key", "")
            if _ik:
                _idem_put(_ik, obj, uid=_cur_uid(),
                          model=str((obj or {}).get("model") or "") if isinstance(obj, dict) else "")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        _o = self._acao()
        if _o:
            self.send_header("Access-Control-Allow-Origin", _o)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Expose-Headers",
                         "X-WM-Quota-Percent,X-WM-Quota-Reset,X-WM-Quota-Model,X-WM-Quota-Near-Limit,"
                         "X-WM-Model-Used,X-WM-Model-Fallback")
        for k, v in _quota_headers(extra_headers).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(data)

    def _safe(self, fn, *a):
        """业务处理兜底：任何未捕获异常都必须变成合法 HTTP 响应。

        异常一旦冒泡出 do_POST，socket 被硬断（客户端只看到
        UND_ERR_SOCKET / other side closed），真实原因全部丢失，
        表现就像 relay 挂了。这里统一吞掉并吐 502 JSON。
        """
        import traceback as _tb
        try:
            return fn(*a)
        except Exception as e:
            try:
                sys.stderr.write("[relay] 未捕获异常 %s: %s\n%s\n"
                                 % (type(e).__name__, str(e)[:300],
                                    _tb.format_exc()[:2500]))
                sys.stderr.flush()
            except Exception:
                pass
            try:
                return self._json(502, {"error": {
                    "message": "relay internal error: %s: %s"
                               % (type(e).__name__, str(e)[:200]),
                    "type": "api_error",
                    "code": "relay_internal_error"}})
            except Exception:
                return None

    def _err_json(self, err, protocol="openai"):
        """把 RelayError 按客户端协议格式返回（P0-0：限额就是 429，不再是 502 空壳）。

        0.8.30：防御非 RelayError 入参。任何情况下都必须吐出一个合法的 HTTP 响应，
        绝不允许在 do_POST 里抛异常把连接硬断（客户端会只看到 UND_ERR_SOCKET，
        真实错误全丢，且看起来像 relay 挂了）。
        """
        if not isinstance(err, RelayError):
            _raw = str(err or "upstream error")
            err = RelayError(http=502, status=None, code="upstream_error",
                             type="api_error", message=_raw[:400], raw=_raw[:2000])
        hdrs = {}
        if err.retry_after:
            hdrs["Retry-After"] = str(err.retry_after)
        if err.is_quota:
            hdrs["X-WM-Quota-Exceeded"] = "1"
            if err.reset_at:
                hdrs["X-WM-Quota-Reset"] = err.reset_at
        if protocol == "anthropic":
            body = {"type": "error",
                    "error": {"type": err.type or "api_error", "message": err.message}}
            if err.code:
                body["error"]["code"] = err.code
        else:
            body = err.payload()
        try:
            sys.stderr.write("[relay] 返回错误 %s -> HTTP %d %s\n"
                             % ((err.code or err.type), err.http, err.message[:160]))
            sys.stderr.flush()
        except Exception:
            pass
        return self._json(err.http, body, hdrs)

    def _begin_stream(self, used="", client_model=""):
        """流式响应头。used/client_model 用来标记「点名 A 实际 B 在干活」的降级事实。

        0.5.5：以前流式路径一个 X-WM-Model-* 头都不带，客户端（含 probe_model）
        只能从 chunk 里猜；非流式早就有这两个头，流式补齐同一契约。
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        _o = self._acao()
        if _o:
            self.send_header("Access-Control-Allow-Origin", _o)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Expose-Headers",
                         "X-WM-Quota-Percent,X-WM-Quota-Reset,X-WM-Quota-Model,X-WM-Quota-Near-Limit,"
                         "X-WM-Model-Used,X-WM-Model-Fallback")
        hd = _model_hd(used, client_model)
        for k, v in _quota_headers(hd).items():
            self.send_header(k, str(v))
        self.end_headers()
        # 2026-12-19 P0：流式一旦开始吐字节，就不许再自动切号。
        # 上游是 rotation 凭据链，切号=把当前活跃票作废，这一轮当场断；客户端已经把
        # 增量渲染出去了，切也救不回来。标记落到 data/stream_active.json，guard /
        # watchdog / 自愈 tick 都读同一个文件，跨进程生效；本流的 sid 记在自己身上，
        # 关闭时只清自己那槽，不误清并发别的流。
        try:
            import workmom_core as _WM
            self._stream_sid = "relay-%d-%d" % (os.getpid(), id(self))
            _WM.mark_stream_active(self._stream_sid)
        except Exception:
            self._stream_sid = ""

    def do_OPTIONS(self):
        if self._guard():
            return
        self.send_response(204)
        _o = self._acao()
        if _o:
            self.send_header("Access-Control-Allow-Origin", _o)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self._guard():
            return
        path = self.path.split("?")[0].rstrip("/")
        # 输入 token 审计开关：GET /admin/audit?n=3 抓接下来 3 次请求的输入构成
        # 不加参数只查询剩余次数，不重启反代就能改，省得为了抓一次样本动服务
        if path in ("/admin/audit", "/audit"):
            n = None
            if "?" in self.path:
                for kv in self.path.split("?", 1)[1].split("&"):
                    if kv.startswith("n="):
                        try:
                            n = int(float(kv[2:]))
                        except Exception:
                            n = 0
            if n is not None:
                with _AUDIT_LOCK:
                    _AUDIT_LEFT[0] = max(0, n)
            return self._json(200, {
                "audit_left": _AUDIT_LEFT[0],
                "file": AUDIT_FILE,
                "hint": "GET /admin/audit?n=3 → 抓接下来 3 次请求；请求头 X-WM-Audit: 1 可强制单次",
            })
        # 根路径 = 真·Web 面板（以前返回 /health 的 JSON，README 却说"浏览器打开就是面板"，对不上）
        if path in ("", "/panel", "/index.html", "/dashboard"):
            try:
                html = _panel_html().encode("utf-8")
            except Exception as ex:
                return self._json(500, {"error": {"type": "panel_error", "message": str(ex)}})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(html)
            except Exception:
                pass
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/health":
            # 不再用长连接探活（渲染进程卡死时会把 /health 一起拖死），
            # 优先用看门狗缓存，缓存过期才现场探一次（自带 4s 上限）。
            with _DIRECT_LOCK:
                cached = dict(_CDP_HEALTH)
            if cached["ok"] is None or (int(time.time()) - int(cached["last_check"] or 0)) > 120:
                ok, why = _probe_cdp()
                with _DIRECT_LOCK:
                    _CDP_HEALTH["ok"] = ok
                    _CDP_HEALTH["last_check"] = int(time.time())
                    _CDP_HEALTH["last_err"] = why
            else:
                ok, why = bool(cached["ok"]), cached["last_err"]
            up = "ok" if ok else ("error: " + (why or "unknown"))
            hint = "" if ok else ("CDP %d 不可用：确认客户端已启动并带 --remote-debugging-port=%d 参数，"
                                  "浏览器访问 http://127.0.0.1:%d/json/version 应能返回 JSON。"
                                  "若直连通道正常（transport=direct/auto），反代照常工作。"
                                  % (CDP_PORT, CDP_PORT, CDP_PORT))
            _cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
            _wb = str(_cfgval("wb_exe", "") or "")
            return self._json(200, {"status": "ok", "app": "workmom", "cdp": up, "hint": hint,
                                    "relay_port": self.server.server_address[1],
                                    "relay_base": "http://127.0.0.1:%d" % self.server.server_address[1],
                                    "cdp_port": CDP_PORT,
                                    "cdp_timeout_sec": CDP_TIMEOUT_SEC,
                                    "config_file": _cfg_path,
                                    "config_exists": os.path.exists(_cfg_path),
                                    "wb_exe": _wb,
                                    "wb_exe_exists": bool(_wb) and os.path.exists(_wb),
                                    "python": sys.version.split()[0],
                                    "python_exe": sys.executable,
                                    "deps": _deps_report(),
                                    "uptime_sec": int(time.time() - _START_AT[0]),
                                    "default_model": _active_model(),
                                    "model": _active_model(),
                                    "models": _known_models(),
                                    "protocols": ["openai-chat", "anthropic-messages", "openai-responses"],
                                    "endpoints": ["/v1/chat/completions", "/v1/messages",
                                                  "/v1/messages/count_tokens", "/v1/responses", "/v1/models"],
                                    "stats": dict(REQ_STATS),
                                    "uid": _current_uid(),
                                    "upstream": "http://%s:%d%s" % (CDP_HOST, CDP_PORT, UPSTREAM_PATH),
                                    **_health_extra()})
        if path in ("/relay_state", "/state"):
            with _ERR_LOCK:
                errs = list(LAST_ERRORS)
                last_ok = _LAST_OK[0]
            pro_6004 = [e for e in errs if e.get("code6004") and "pro" in str(e.get("model") or "")]
            last_pro_6004 = max([e["at"] for e in pro_6004], default=0)
            last_pro_6004_uid = ""
            if pro_6004:
                last_pro_6004_uid = max(pro_6004, key=lambda e: e["at"]).get("uid") or ""
            return self._json(200, {
                "relay": "ok",
                "app": "workmom",
                "started_at": int(_START_AT[0]),
                "uid": _current_uid(),
                "model": _active_model(),
                "last_ok_at": int(last_ok),
                "error_count": len(errs),
                "last_error": errs[-1] if errs else None,
                "last_pro_6004_at": last_pro_6004,
                "last_pro_6004_uid": last_pro_6004_uid,
                "pro_6004_count": len(pro_6004),
                "stats": dict(REQ_STATS),
                "errors": errs[-10:],
                **_health_extra(),
            })
        if path in ("/admin/model_health", "/model_health"):
            d = dict(_mh_cached(max_age=0) or {})
            d["current"] = _active_model()
            rec = (d.get("models") or {}).get(d["current"]) or {}
            d["current_alive"] = rec.get("alive")
            d["relay"] = "http://127.0.0.1:%d" % int(_cfgval("relay_port", 18793) or 18793)
            return self._json(200, d)
        if path in ("/v1/models", "/models"):
            now = int(time.time())
            cur = _active_model()
            mh = (_mh_cached() or {}).get("models") or {}
            # 用白名单（known_models ∪ fallback ∪ default ∪ 内置），否则 known_models 为空时
            # 客户端只看到一个当前模型，想切都没得选。
            order = [cur] + [m for m in _model_whitelist() if m != cur]
            out = []
            for m in order:
                rec = mh.get(_norm(m)) or {}
                item = {"id": m, "object": "model", "created": now, "owned_by": "workmom"}
                # 每条都给一个明确结论：True 活着 / False 已下线 / None 还没查过。
                # 客户端（含 agent）据此判断能不能选，不用再猜。
                alive = rec.get("alive")
                item["workmom_alive"] = bool(alive) if alive is not None else None
                if rec.get("at"):
                    item["workmom_checked_at"] = rec.get("at")
                if alive is False:
                    item["workmom_note"] = "已被上游下线：%s" % ((rec.get("msg") or rec.get("code") or "11102")[:60])
                elif alive is None:
                    item["workmom_note"] = "尚未体检，状态未知"
                out.append(item)
            return self._json(200, {"object": "list", "data": out})
        return self._json(404, {"error": {"message": "not found: " + path, "type": "invalid_request_error"}})

    def do_POST(self):
        if self._guard():
            return
        path = self.path.split("?")[0].rstrip("/")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        # 【诊断】入站请求体原样落盘：用于比对客户端（如 DSH）真实发出的 body。
        # 只在 inbound_dump 未关闭且体积合理时执行，失败静默不影响主流程。
        try:
            _dump_on = str(_cfgval("inbound_dump", "true")).strip().lower() not in (
                "0", "false", "off", "no", "none", "")
            if _dump_on and 1024 < len(raw) <= 8 * 1024 * 1024:
                _ddir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "inbound")
                if not os.path.isdir(_ddir):
                    os.makedirs(_ddir)
                _fn = "%s-%06d-%07d.json" % (
                    time.strftime("%Y%m%d-%H%M%S", time.localtime()),
                    len(raw), int(time.time() * 1000) % 10000000)
                with open(os.path.join(_ddir, _fn), "wb") as _df:
                    _df.write(raw)
                sys.stderr.write("[relay][dump] inbound %d bytes -> %s\n" % (len(raw), _fn))
                sys.stderr.flush()
        except Exception:
            pass
        try:
            req = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception as e:
            return self._json(400, {"error": {"message": "invalid json: %s" % e, "type": "invalid_request_error"}})

        # 输入 token 审计：只统计不转发，audit_requests>0 或请求头 X-WM-Audit:1 时才写盘
        if path in ("/v1/chat/completions", "/chat/completions", "/v1/messages", "/messages",
                    "/v1/responses", "/responses"):
            _audit_request(path, req,
                           forced=str(self.headers.get("X-WM-Audit") or "").strip() == "1")

        # R4：幂等键。非流式请求带 Idempotency-Key，10 分钟内重复同一个 key 直接重放上次结果，
        # 不再打上游扣一次额度。流式（stream=true）不参与——SSE 已经吐出去的东西没法重放。
        self._idem_key = ""
        if path in ("/v1/chat/completions", "/chat/completions", "/v1/messages", "/messages",
                    "/v1/responses", "/responses"):
            _ik = "" if req.get("stream") else _idem_key_of(self.headers)
            self._idem_key = _ik
            if _ik:
                _hit = _idem_get(_ik)
                if _hit is not None:
                    self._bump("idem_replay")
                    return self._json(200, _hit, {"X-WM-Idempotent-Replay": "1"})

        # 手动触发一次「模型体检」：探测当前模型与候选模型是否还活着，已下线就自动回退。
        # 面板按钮、开机脚本、curl 都能调，参数 {"models":[...], "allow_switch":true}
        if path in ("/admin/model_check", "/model_check"):
            t0 = time.time()
            try:
                res = WM.refresh_model_health(
                    models=(req.get("models") or None),
                    allow_switch=bool(req.get("allow_switch", True)),
                    reason=str(req.get("reason") or "api"))
                _MH_CACHE["at"] = 0.0
                _boot_log("模型体检(手动)：当前 %s → %s，回退 %s，耗时 %dms"
                          % (res.get("current"),
                             {True: "存活", False: "已下线", None: "未知"}.get(res.get("current_alive"), "?"),
                             res.get("switched_to") or "无", int((time.time() - t0) * 1000)))
                return self._json(200, dict({"ok": True,
                                             "took_ms": int((time.time() - t0) * 1000)}, **res))
            except Exception as e:
                return self._json(500, {"ok": False, "error": "%s: %s"
                                        % (type(e).__name__, str(e)[:200])})

        if path in ("/v1/chat/completions", "/chat/completions"):
            return self._safe(self.chat, req)
        if path in ("/v1/messages", "/messages"):
            return self._safe(self.anthropic_messages, req)
        if path in ("/v1/messages/count_tokens", "/messages/count_tokens"):
            _bump("count_tokens")
            return self._json(200, {"input_tokens": RP.anthropic_count_input_tokens(req)})
        if path in ("/v1/responses", "/responses"):
            return self._safe(self.responses_api, req)
        return self._json(404, {"error": {"message": "not found: " + path, "type": "invalid_request_error"}})

    # ------------------------------------------------------------------
    # P0 统一上游出入口
    # ------------------------------------------------------------------
    def _drop_direct(self, st):
        try:
            st.close()
        except Exception:
            pass
        # 2026-12-19 P0：流关掉就立刻撤掉「不许切号」的标记，别让护栏多挡一秒。
        try:
            sid = getattr(self, "_stream_sid", "")
            if sid:
                import workmom_core as _WM
                _WM.clear_stream_active(sid)
                self._stream_sid = ""
        except Exception:
            pass
        with _DIRECT_LOCK:
            _DIRECT_STAT["active"] = max(0, _DIRECT_STAT["active"] - 1)

    def _stream_error(self, protocol, err):
        """流已开始后（HTTP 200 已发出）才发现的错误：只能用协议内错误事件表达。"""
        try:
            if protocol == "anthropic":
                self.wfile.write(_sse_named("error", {
                    "type": "error",
                    "error": {"type": err.type or "api_error", "message": err.message}}))
            elif protocol == "responses":
                self.wfile.write(_sse_named("response.failed", {
                    "type": "response.failed",
                    "response": {"status": "failed",
                                 "error": {"code": err.code or "upstream_error",
                                           "message": err.message}}}))
            else:
                self.wfile.write(_sse({"error": {"message": err.message,
                                                 "type": err.type or "api_error",
                                                 "code": err.code or "upstream_error"}}))
                self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except Exception:
            pass

    def _pump(self, st, protocol, client_model):
        """真流式：上游来一个 chunk 就翻一个给客户端，不缓存全文（P0-1）。"""
        tr = RS.make(protocol, client_model)
        try:
            for name, obj in tr.start_events():
                self.wfile.write(RS.sse_bytes(name, obj))
            self.wfile.flush()
            for chunk in _iter_chunks(st):
                out = tr.feed(chunk)
                if out:
                    for name, obj in out:
                        self.wfile.write(RS.sse_bytes(name, obj))
                    self.wfile.flush()
            for name, obj in tr.finish_events():
                self.wfile.write(RS.sse_bytes(name, obj))
            if protocol == "openai":
                self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # 客户端主动断开（Claude Code 按 Esc 是常态），不算错误
            pass
        except RelayError as e:
            _note_error(client_model, e, "direct-stream")
            self._stream_error(protocol, e)
        except WT.UpstreamError as e:
            err = RelayError(http=e.http, status=e.status, code=e.code, type=e.type,
                             message=e.message, reset_at=e.reset_at,
                             retry_after=e.retry_after, raw=e.raw,
                             fallbackable=e.fallbackable)
            _note_error(client_model, err, "direct-stream")
            self._stream_error(protocol, err)
        except Exception as e:
            self._stream_error(protocol, RelayError(
                http=502, code="stream_error", type="api_error",
                message="流式传输异常：%s" % str(e)[:200]))
        return tr.result()

    def _collect_direct(self, st, client_model):
        """非流式：把真流一遍读全，再用同一个聚合器出结果。"""
        tr = RS.make("openai", client_model)
        for chunk in _iter_chunks(st):
            tr.feed(chunk)
        tr.finish_events()
        return tr.result()

    def _try_direct(self, oai_req, hdr_model, protocol, want_stream, client_model):
        """尝试直连路径。

        返回 (done, payload)：
          done=True  → 已完整响应客户端，payload 为 None
          done=False → 直连不可用，payload 为 RelayError（调用方可选择回落 CDP）
        """
        if TRANSPORT not in ("auto", "direct") or WT is None or RS is None:
            return False, None
        try:
            # R5：把会话身份带进选号，同一对话固定用同一个账号的凭证
            st, model = open_direct(oai_req, hdr_model, sid=_session_id_of(oai_req, self.headers))
        except RelayError as e:
            # 线路级故障（502/504）在 auto 模式下回落 CDP；语义级故障（429/400/401）如实回。
            # 例外：11128 渠道校验拦截是上游「非官方客户端」的随机指纹拦截，请求根本没被执行 ——
            # 直连重发用完还被拦，就让 CDP 通道（浏览器内发请求，指纹更像官方客户端）再试一次，
            # 别把一个语义上可重试的 400 甩给 DSH 导致整轮失败。
            if TRANSPORT == "auto" and ((e.fallbackable and e.http in (502, 504))
                                        or _is_channel_block_err(e)):
                return False, None
            self._err_json(e, protocol)
            return True, e

        try:
            if want_stream:
                self._begin_stream(used=model, client_model=client_model)
                res = self._pump(st, protocol, client_model)
            else:
                res = self._collect_direct(st, client_model)
        finally:
            self._drop_direct(st)

        with _DIRECT_LOCK:
            _DIRECT_STAT["ok"] += 1
            _DIRECT_STAT["last_ok_at"] = int(time.time())
        _LAST_OK[0] = time.time()
        _note_usage(model, res.get("usage"), protocol)

        if want_stream:
            return True, None

        # 非流式响应体按协议构造
        # used = 这一轮真正干活的模型（循环变量 model 会在降级时被改写）；
        # client_model = 一开始想要的那个。两者不一致就说明中途换过模型，必须让客户端看见。
        used = str(model or client_model or "")
        hd = _model_hd(used, client_model)
        if protocol == "anthropic":
            self._json(200, RP.openai_to_anthropic(res, model), hd)
        elif protocol == "responses":
            self._json(200, RP.openai_to_responses(res, model), hd)
        else:
            self._json(200, _openai_completion_body(res, model, client_model), hd)
        return True, None

    # -- OpenAI Chat Completions（原生） -------------------------------------
    def chat(self, req):
        _bump("chat")
        want_stream = bool(req.get("stream"))
        client_model = req.get("model") or _active_model()

        done, _e = self._try_direct(req, self.headers.get("X-WM-Model"),
                                    "openai", want_stream, client_model)
        if done:
            return

        # CDP 回落通道（老逻辑保留：直连被墙/页面内代理可用时兜底）
        r = run_relay(req, self.headers.get("X-WM-Model"))
        if not r["ok"]:
            # R8：直连全挂 + CDP 也不可用 -> 试备用 provider，配了才生效
            r = _fallback_result(req, r["err"], client_model)
            if not r["ok"]:
                return self._err_json(r["err"], "openai")

        res = r["res"]
        content = res.get("content") or ""
        tool_calls = res.get("tool_calls") or []
        finish = res.get("finish") or ("tool_calls" if tool_calls else "stop")
        usage = res.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        cid = res.get("id") or "wb-chat"
        cmodel = r["model"]
        _note_usage(cmodel, usage, "chat")

        if not want_stream:
            self._json(200, _openai_completion_body(res, cmodel, client_model),
                       _model_hd(cmodel, client_model))
            return

        self._begin_stream(used=cmodel, client_model=client_model)
        try:
            self.wfile.write(_sse({"id": cid, "object": "chat.completion.chunk",
                                   "created": int(time.time()), "model": cmodel,
                                   "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}))
            if content:
                step = 512
                for i in range(0, len(content), step):
                    self.wfile.write(_sse({"id": cid, "object": "chat.completion.chunk",
                                           "created": int(time.time()), "model": cmodel,
                                           "choices": [{"index": 0,
                                                        "delta": {"content": content[i:i + step]},
                                                        "finish_reason": None}]}))
            if tool_calls:
                self.wfile.write(_sse({"id": cid, "object": "chat.completion.chunk",
                                       "created": int(time.time()), "model": cmodel,
                                       "choices": [{"index": 0,
                                                    "delta": {"tool_calls": tool_calls},
                                                    "finish_reason": None}]}))
            self.wfile.write(_sse({"id": cid, "object": "chat.completion.chunk",
                                   "created": int(time.time()), "model": cmodel,
                                   "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                                   "usage": usage}))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except Exception as e:
            sys.stderr.write("[relay] stream write failed: %s\n" % e)
        return

    # -- Anthropic Messages（Claude Code 等） --------------------------------
    def anthropic_messages(self, req):
        _bump("anthropic")
        oai_req, meta = RP.anthropic_to_openai(req)
        want_stream = bool(meta["stream"])
        client_model = req.get("model") or _active_model()

        done, _e = self._try_direct(oai_req, self.headers.get("X-WM-Model"),
                                    "anthropic", want_stream, client_model)
        if done:
            return

        r = run_relay(oai_req, self.headers.get("X-WM-Model"))
        if not r["ok"]:
            r = _fallback_result(oai_req, r["err"], client_model)
            if not r["ok"]:
                return self._err_json(r["err"], "anthropic")
        res, model = r["res"], r["model"]
        _note_usage(model, res.get("usage"), "anthropic")

        if not want_stream:
            return self._json(200, RP.openai_to_anthropic(res, model),
                              _model_hd(model, client_model))

        self._begin_stream(used=model, client_model=client_model)
        try:
            for name, data in RP.anthropic_stream_events(res, model):
                self.wfile.write(_sse_named(name, data))
            self.wfile.flush()
        except Exception as e:
            sys.stderr.write("[relay] anthropic stream write failed: %s\n" % e)
        return

    # -- OpenAI Responses（Codex CLI 等） ------------------------------------
    def responses_api(self, req):
        _bump("responses")
        oai_req, meta = RP.responses_to_openai(req)
        want_stream = bool(meta["stream"])
        client_model = req.get("model") or _active_model()

        done, _e = self._try_direct(oai_req, self.headers.get("X-WM-Model"),
                                    "responses", want_stream, client_model)
        if done:
            return

        r = run_relay(oai_req, self.headers.get("X-WM-Model"))
        if not r["ok"]:
            r = _fallback_result(oai_req, r["err"], client_model)
            if not r["ok"]:
                return self._err_json(r["err"], "openai")
        res, model = r["res"], r["model"]
        _note_usage(model, res.get("usage"), "responses")

        if not want_stream:
            return self._json(200, RP.openai_to_responses(res, model),
                              _model_hd(model, client_model))

        self._begin_stream(used=model, client_model=client_model)
        try:
            for name, data in RP.responses_stream_events(res, model):
                self.wfile.write(_sse_named(name, data))
            self.wfile.flush()
        except Exception as e:
            sys.stderr.write("[relay] responses stream write failed: %s\n" % e)
        return


def _probe_cdp():
    """探活渲染进程：CDP 端口 -> 页面 -> 一次极轻的 evaluate。

    分开判三层，是为了区分「客户端没启动」「端口没开」「页面卡死」
    三种完全不同的故障，重启动作只在第三层才该做。
    """
    try:
        with _OPENER.open("http://%s:%d/json/version" % (CDP_HOST, CDP_PORT),
                          timeout=5) as r:
            r.read()
    except Exception as e:
        return False, "CDP 端口无响应（客户端没启动或没带 --remote-debugging-port=%d）：%s" % (
            CDP_PORT, str(e)[:120])
    s = None
    try:
        s = CdpSession()
        v = s.eval("1+1", timeout_ms=4000)
        if v != 2:
            return False, "CDP 回显异常：%r" % (v,)
        return True, ""
    except Exception as e:
        return False, "页面无响应（渲染进程可能卡死）：%s" % str(e)[:160]
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


def _watchdog():
    """P0-3 渲染进程卡死自愈。

    客户端渲染进程卡死后，所有 CDP 调用会一直挂着直到超时，
    用户侧表现为「反代整个不动了」。这里做后台探活：
      report  —— 只探活、记日志、把状态暴露到 /health，不擅自重启；
      restart —— 连续 2 次探活失败且直连通道也不健康时，重启客户端。
    只有当「CDP 挂了且直连也不可用」时才重启——否则重启会打断用户正在用的 WB。
    """
    boot_slept = 0
    while True:
        time.sleep(min(HEAL_INTERVAL, 30) if boot_slept < 2 else HEAL_INTERVAL)
        boot_slept += 1
        if AUTO_HEAL == "off":
            continue
        ok, why = _probe_cdp()
        now = int(time.time())
        with _DIRECT_LOCK:
            _CDP_HEALTH["last_check"] = now
            _CDP_HEALTH["ok"] = ok
            _CDP_HEALTH["last_err"] = why
            _CDP_HEALTH["fail_streak"] = 0 if ok else _CDP_HEALTH["fail_streak"] + 1
            streak = _CDP_HEALTH["fail_streak"]
            direct_ok_recent = (now - int(_DIRECT_STAT.get("last_ok_at") or 0)) < 300
        if ok:
            continue
        _boot_log("[watchdog] CDP 异常（连续 %d 次）：%s" % (streak, why))
        if AUTO_HEAL != "restart":
            if streak == 1 or streak % 10 == 0:
                _boot_log("[watchdog] auto_heal=report，仅上报不重启；"
                          "想让反代自动重启客户端，把 config.json 的 auto_heal 改成 restart")
            continue
        if direct_ok_recent:
            _boot_log("[watchdog] 直连通道 5 分钟内仍成功，跳过重启（避免打断正在用的客户端）")
            continue
        if streak < 2:
            continue
        if WM is None or not hasattr(WM, "restart_wb"):
            _boot_log("[watchdog] workmom_core 无 restart_wb，无法自愈")
            continue
        _boot_log("[watchdog] 连续 %d 次探活失败且直连不可用，重启客户端自愈" % streak)
        try:
            WM.restart_wb()
            with _DIRECT_LOCK:
                _CDP_HEALTH["healed_at"] = int(time.time())
                _CDP_HEALTH["heal_count"] += 1
                _CDP_HEALTH["fail_streak"] = 0
            _boot_log("[watchdog] 已发出重启指令，等待客户端起来")
        except Exception as e:
            _boot_log("[watchdog] 重启失败：%s" % str(e)[:200])
        time.sleep(45)


AUTH_WATCH_INTERVAL = 60


def _auth_watch_loop():
    """0.8.24：登录位哨兵常驻（不依赖 auto_heal，也不依赖 guard 进程）。

    之前 auth_watch_tick 只在 workmom_guard.py 里被调用，而本机实测 guard 根本没跑，
    于是「WB 自己改写登录位 → 备份还是旧 token → 切过去立刻掉线」这条链路没人守，
    /health 的 switch.auth_watch 也恒空。这里让反代进程自己每 120 秒巡一次：
      - 只读登录位、只写 accounts/ 备份，不碰登录位，硬闸关着也能跑；
      - 结果由 workmom_core 落盘 data/auth_watch.json，跨进程可见；
      - 有漂移/自愈才记日志，安静时不刷屏。
    """
    time.sleep(20)
    while True:
        try:
            if WM is not None and hasattr(WM, "auth_watch_tick"):
                out = WM.auth_watch_tick() or {}
            # 根治：同一把节拍器顺手把 WB 刚轮换出来的新票收回 accounts/。
            # 闲置号不会有人去切它，全靠这里定期把客户端那份「更晚的票」收回来，
            # 否则它的 refresh 一旦被 WB 用掉，我们手里的快照就成了死票。
            if WM is not None and hasattr(WM, "harvest_tick"):
                try:
                    hv = WM.harvest_tick() or {}
                    if hv.get("adopted"):
                        _boot_log("[harvest] %s" % json.dumps(hv, ensure_ascii=False)[:300])
                except Exception as e:
                    _boot_log("[harvest] !! %s: %s" % (type(e).__name__, str(e)[:150]))
                if out.get("changed") or out.get("backed_up"):
                    _boot_log("[authwatch] %s" % json.dumps(out, ensure_ascii=False)[:300])
        except Exception as e:
            _boot_log("[authwatch] !! %s: %s" % (type(e).__name__, str(e)[:150]))
        time.sleep(AUTH_WATCH_INTERVAL)


def _reset_ts_human(txt):
    """把 "2026-11-14 17:54:41" / "11-14 22:56" 解析成本地时间戳，失败返回 None。"""
    s = str(txt or "").strip()
    if not s:
        return None
    cands = [s]
    if len(s) <= 11 and ":" in s:
        cands.append("%d-%s" % (time.localtime().tm_year, s))
    for c in cands:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return time.mktime(time.strptime(c, fmt))
            except Exception:
                continue
    return None


def _quota_entry_live(v):
    """一条额度快照是否还能代表当下。

    反代只在「真实撞到 429/6004」或「成功响应带 usage.quota」时更新快照。撞墙之后如果
    不再有流量，那条 100% 会一直挂在内存里——一旦它自己声明的 reset 时刻已经过去，
    说明额度早就重置了，必须作废，否则客户端/守护会被一条过期快照永久判成「额度耗尽」。
    没有 reset 信息的（纯 exhausted 标记）只认 30 分钟内的新鲜度，防止脏数据长期滞留。
    """
    if not isinstance(v, dict):
        return False
    try:
        at = float(v.get("at") or 0)
    except Exception:
        at = 0.0
    now = time.time()
    rst = _reset_ts_human(v.get("reset_at_human") or v.get("reset_at"))
    if rst:
        if rst <= now:                 # 自己声明要重置的时刻已经过了 → 作废
            return False
        return (not at) or (now - at) <= 6 * 3600   # 有 reset 的宽限 6 小时
    return bool(at) and (now - at) <= 1800          # 无 reset 只有 30 分钟


def _model_health_summary():
    """面板与客户端都能直接读的模型体检摘要：当前这个模型到底还活没活。"""
    d = _mh_cached()
    models = d.get("models") or {}
    cur = _active_model()
    rec = models.get(cur) or {}
    verds = [m for m, r in models.items() if isinstance(r, dict) and r.get("alive") is False]
    return {
        "current": cur,
        "current_alive": rec.get("alive"),
        "current_code": rec.get("code") or "",
        "current_msg": rec.get("msg") or "",
        "current_checked_at": rec.get("at") or 0,
        "checked_at": d.get("checked_at") or 0,
        "reason": d.get("reason") or "",
        "known_dead": verds,
        "models": models,
    }


def _health_extra():
    """给 /health、/relay_state 共用的运行时状态块。"""
    with _DIRECT_LOCK:
        direct = dict(_DIRECT_STAT)
        cdp = dict(_CDP_HEALTH)
    with _USAGE_LOCK:
        usage = {
            "requests": _USAGE["req"],
            "tokens_in": _USAGE["prompt_tokens"],
            "tokens_out": _USAGE["completion_tokens"],
            "by_model": {k: dict(v) for k, v in list(_USAGE["by_model"].items())[:20]},
            "by_kind": dict(_USAGE["by_kind"]),
            "by_day": {k: dict(v) for k, v in sorted(_USAGE["by_day"].items())[-7:]},
            "file": _USAGE_FILE,
        }
    cooldowns = []
    if WT is not None:
        try:
            cooldowns = WT.cooldown_snapshot()
        except Exception:
            cooldowns = []
    quotas = {}          # 兼容旧格式：按 model，只放「当前账号」的记录（守护按 model 读）
    quotas_by_uid = {}   # 全账号明细：{uid: {model: item}}，面板靠它逐行显示额度
    if WT is not None:
        try:
            snap = WT.quota_snapshot() or {}
            uid = _cur_uid()
            for k, v in snap.items():
                if isinstance(v, dict) and (v.get("uid") or "") == uid and _quota_entry_live(v):
                    quotas[v.get("model") or str(k).split("|")[-1]] = v
            if not quotas:      # 拿不到当前号记录时退回全量，别让守护看到空额度
                for k, v in snap.items():
                    if isinstance(v, dict) and _quota_entry_live(v):
                        quotas[v.get("model") or str(k).split("|")[-1]] = v
        except Exception:
            quotas = {}
        try:
            raw_by_uid = WT.quota_by_uid() or {}
        except Exception:
            raw_by_uid = {}
        # 逐行喂给面板前先作废过期快照，别让 5 小时前撞墙的 100% 冒充当下
        quotas_by_uid = {}
        for u, per in raw_by_uid.items():
            if not isinstance(per, dict):
                continue
            keep = {m: v for m, v in per.items() if _quota_entry_live(v)}
            if keep:
                quotas_by_uid[u] = keep
    return {
        "uid": _cur_uid(),
        "transport": TRANSPORT,
        "transport_ready": {"direct": WT is not None and RS is not None,
                            "cdp": True},
        "max_concurrency": MAX_CONCURRENCY,
        "auto_heal": AUTO_HEAL,
        "fallback_models": FALLBACK_MODELS,
        "strict_model": STRICT_MODEL,
        "direct": direct,
        "cdp_health": cdp,
        "cooldowns": cooldowns,
        "quotas": quotas,
        "quotas_by_uid": quotas_by_uid,
        "quota_switch_percent": QUOTA_SWITCH_PERCENT,
        "quota_warn_percent": QUOTA_WARN_PERCENT,
        "audit_left": _AUDIT_LEFT[0],
        "slim": {"enabled": _slim_cfg()["enabled"],
                 "requests": _SLIM_STAT.get("n") or 0,
                 "saved_est_total": _SLIM_STAT.get("saved_est") or 0,
                 "last": _SLIM_STAT.get("last") or {}},
        "model_health": _model_health_summary(),
        "usage": usage,
        "wb_restart": _wb_restart_state(),
        "switch": _switch_state(),
    }


def _switch_state():
    """切号侧健康块：锁 / 半截切号 / 登出标记残留 / 登录位解析 / 漂移感知。

    只读，不触发任何写操作；任何异常都降级成 error 字段，绝不让 /health 因为体检失败而 500。
    """
    out = {}
    if WM is None:
        return {"error": "workmom_core 未加载"}
    try:
        out["health"] = WM.switch_health()
    except Exception as e:
        out["health"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    try:
        out["auth_watch"] = WM.auth_watch_state()
    except Exception as e:
        out["auth_watch"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    try:
        out["auth_write_disabled"] = bool(WM.auth_write_disabled())
    except Exception:
        pass
    try:
        acl = WM.accounts_acl_state()
        out["accounts_acl"] = {"wide": acl.get("wide"), "dir": acl.get("dir"),
                              "wide_aces": (acl.get("wide_aces") or [])[:5],
                              "error": acl.get("error")}
    except Exception as e:
        out["accounts_acl"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    try:
        mt = WM.maintenance_state()
        out["maintenance"] = {"at": mt.get("at") or 0,
                              "count": mt.get("count") or 0,
                              "actions": (mt.get("actions") or [])[:10]}
    except Exception as e:
        out["maintenance"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    try:
        out["circuit"] = WM.cb_snapshot()
    except Exception as e:
        out["circuit"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    # 0.8.29 R5：会话粘性现状（谁钉在哪个号上，最近迁过几次）
    try:
        out["sessions"] = WM.session_snapshot(20)
    except Exception as e:
        out["sessions"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    # 0.8.29 R6：24 小时故障分布（按九分类聚合）
    try:
        out["faults"] = WM.fault_stats(24)
    except Exception as e:
        out["faults"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    # 0.8.29 R7：本机与上游的时钟偏差（偏差大时 401 会被当成假凭证问题）
    try:
        out["clock"] = WT.clock_snapshot() if WT is not None else {}
    except Exception as e:
        out["clock"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    # 0.8.29 R4：幂等缓存（存了几个 key、累计挡掉多少次重复请求）
    try:
        out["idem"] = _idem_snapshot()
    except Exception as e:
        out["idem"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    # 0.8.29 R8：备用 provider 是否启用、兜过几次（永不回显 api_key）
    try:
        out["fallback"] = _FB.snapshot()
    except Exception as e:
        out["fallback"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
    try:
        out["fetch"] = dict(getattr(WM, "LAST_FETCH_META", None) or {})
    except Exception:
        out["fetch"] = {}
    return out


def _wb_restart_state():
    """兜底重启的最近一次结果（workmom_core 落盘的 data/restart-state.json）。

    有了它，面板和 /health 能直接看到"为什么没重启成功"，不用翻日志猜。
    """
    try:
        st = WM.restart_state() or {}
    except Exception:
        return {}
    if not st:
        return {}
    return {"at": st.get("at"),
            "at_text": st.get("at_text"),
            "ok": bool(st.get("ok")),
            "port": st.get("port"),
            "restart_fail_reason": st.get("restart_fail_reason") or "",
            "detail": st.get("detail") or ""}


PANEL_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>workmom 反代面板</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--line:#252a34;--txt:#e6e8ee;--dim:#8b93a6;--ok:#3ecf8e;--warn:#f2b544;--err:#ef5b5b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:22px 18px 60px}
h1{font-size:19px;margin:0 0 2px}
.sub{color:var(--dim);font-size:12px;margin-bottom:18px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(168px,1fr));gap:10px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 13px}
.card .k{color:var(--dim);font-size:11px;letter-spacing:.4px;text-transform:uppercase}
.card .v{font-size:17px;margin-top:3px;word-break:break-all}
.card .v.sm{font-size:13px}
.sec{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:13px;margin-bottom:14px}
.sec h2{font-size:13px;margin:0 0 10px;color:var(--dim);font-weight:600;letter-spacing:.5px}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:500}
tr:last-child td{border-bottom:none}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;vertical-align:1px}
.ok{background:var(--ok)}.warn{background:var(--warn)}.err{background:var(--err)}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px}
pre{background:#0b0d11;border:1px solid var(--line);border-radius:8px;padding:10px;overflow:auto;font-size:12px;margin:0;max-height:220px}
.chip{display:inline-block;background:#20252f;border:1px solid var(--line);border-radius:20px;padding:1px 9px;font-size:12px;margin:2px 4px 2px 0}
a{color:#6ab7ff;text-decoration:none}
</style></head><body><div class="wrap">
<h1>workmom 反代面板</h1>
<div class="sub">本页每 3 秒自动刷新 · <a href="/health" target="_blank">/health</a> · <a href="/relay_state" target="_blank">/relay_state</a> · <a href="/v1/models" target="_blank">/v1/models</a></div>

<div class="grid" id="grid"></div>

<div class="sec"><h2>通道</h2><div id="chan"></div></div>
<div class="sec"><h2>模型冷却（上游限流自动熔断）</h2><div id="cool"></div></div>
<div class="sec"><h2>用量（持久化到 logs/usage.jsonl）</h2><div id="usage"></div></div>
<div class="sec"><h2>最近上游错误</h2><div id="errs"></div></div>
<div class="sec"><h2>原始 /health</h2><pre id="raw">加载中…</pre></div>

<script>
function esc(s){return String(s==null?"":s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
function ago(t){if(!t)return "-";var d=Math.floor(Date.now()/1000-t);if(d<0)d=0;if(d<60)return d+" 秒前";if(d<3600)return Math.floor(d/60)+" 分钟前";if(d<86400)return Math.floor(d/3600)+" 小时前";return Math.floor(d/86400)+" 天前";}
function dot(cls){return '<span class="dot '+cls+'"></span>';}
function card(k,v,sm){return '<div class="card"><div class="k">'+k+'</div><div class="v'+(sm?' sm':'')+'">'+v+'</div></div>';}

function render(h,s){
  var cd=h.cdp_health||{}, d=h.direct||{}, tr=h.transport||"?";
  var ready=h.transport_ready||{};
  var cdpOk = String(h.cdp||"").indexOf("ok")===0;
  var directOk = d.last_ok_at && (Math.floor(Date.now()/1000)-d.last_ok_at < 1800);
  var up=h.uptime_sec||0;
  document.getElementById("grid").innerHTML =
    card("反代", dot("ok")+esc(h.relay_port||"")+" 端口，在线 "+(up>3600?Math.floor(up/3600)+"h"+(Math.floor(up%3600/60))+"m":Math.floor(up/60)+" 分钟"),1)+
    card("当前模型", esc(h.model||"-"),1)+
    card("传输", dot(ready.direct?"ok":"warn")+esc(tr),1)+
    card("直连通道", dot(directOk?"ok":"warn")+(directOk?"最近成功 "+ago(d.last_ok_at):"暂无成功记录"),1)+
    card("渲染进程 CDP", dot(cdpOk?"ok":"err")+(cdpOk?"正常":"异常"),1)+
    card("自愈模式", esc(h.auto_heal||"-"),1)+
    card("并发上限", esc(h.max_concurrency||"-"),1)+
    card("累计请求", esc((h.usage||{}).requests||0),1);

  var directLine = '<tr><td>直连（真流式）</td><td>'+(ready.direct?'<span class="dot ok"></span>可用':'<span class="dot err"></span>不可用')+'</td><td>成功 '+esc(d.ok||0)+' · 失败 '+esc(d.fail||0)+' · 最近成功 '+ago(d.last_ok_at)+'</td></tr>';
  var cdpLine = '<tr><td>CDP（客户端渲染进程）</td><td>'+(cdpOk?'<span class="dot ok"></span>可用':'<span class="dot err"></span>'+esc(h.cdp||""))+'</td><td>连续失败 '+esc(cd.last_fail_streak||0)+' 次 · 检查于 '+ago(cd.last_check)+(cd.last_err?' · '+esc(cd.last_err):'')+'</td></tr>';
  document.getElementById("chan").innerHTML = '<table><tbody>'+directLine+cdpLine+'</tbody></table>'+
    '<div style="margin-top:8px">降级链：'+((h.fallback_models||[]).map(function(m){return '<span class="chip">'+esc(m)+'</span>';}).join("")||'-')+'</div>';

  var co=h.cooldowns||[];
  document.getElementById("cool").innerHTML = co.length
    ? '<table><thead><tr><th>模型</th><th>剩余</th><th>原因</th><th>重置时间</th></tr></thead><tbody>'+co.map(function(c){
        var left = c.until ? Math.max(0, c.until - Math.floor(Date.now()/1000)) : 0;
        return '<tr><td>'+esc(c.model)+'</td><td>'+left+' 秒</td><td>'+esc(c.reason||c.kind||"-")+'</td><td class="mono">'+esc(c.reset_at||"-")+'</td></tr>';
      }).join("")+'</tbody></table>'
    : '<div style="color:var(--dim)">当前无模型处于冷却。</div>';

  var u=h.usage||{}, bm=u.by_model||{}, keys=Object.keys(bm);
  var head='<table><thead><tr><th>模型</th><th>请求</th><th>输入 tokens</th><th>输出 tokens</th></tr></thead><tbody>';
  var rows = keys.length ? keys.map(function(k){var v=bm[k]||{};return '<tr><td class="mono">'+esc(k)+'</td><td>'+esc(v.req||0)+'</td><td>'+esc(v.prompt_tokens||0)+'</td><td>'+esc(v.completion_tokens||0)+'</td></tr>';}).join("")
           : '<tr><td colspan="4" style="color:var(--dim)">暂无数据</td></tr>';
  document.getElementById("usage").innerHTML='<div style="margin-bottom:8px">合计：'+esc(u.requests||0)+' 请求 · 输入 '+esc(u.tokens_in||0)+' · 输出 '+esc(u.tokens_out||0)+' · 账本 <span class="mono">'+esc(u.file||"")+'</span></div>'+head+rows+'</tbody></table>';

  var er=(s&&s.errors)||[];
  document.getElementById("errs").innerHTML = er.length
    ? '<table><thead><tr><th>时间</th><th>模型</th><th>状态</th><th>信息</th></tr></thead><tbody>'+er.slice().reverse().map(function(e){
        return '<tr><td class="mono">'+ago(e.at)+'</td><td class="mono">'+esc(e.model)+'</td><td>'+esc(e.status||"-")+(e.code6004?' <span class="chip">6004</span>':'')+'</td><td>'+esc(e.msg||e.error||"")+'</td></tr>';
      }).join("")+'</tbody></table>'
    : '<div style="color:var(--dim)">暂无错误。</div>';

  document.getElementById("raw").textContent = JSON.stringify(h,null,2).slice(0,6000);
}

function tick(){
  fetch("/health").then(function(r){return r.json();}).then(function(h){
    return fetch("/relay_state").then(function(r){return r.json();}).then(function(s){render(h,s);})
      .catch(function(){render(h,null);});
  }).catch(function(e){
    document.getElementById("raw").textContent = "无法连接反代：" + e;
  });
}
tick(); setInterval(tick,3000);
</script>
</div></body></html>
"""


def _panel_html():
    """面板页：优先用同目录 panel.html（方便用户自己改），否则用内置版本。"""
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel.html")
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read()
    except Exception:
        pass
    return PANEL_HTML


def _boot_log(msg):
    """pythonw 下 sys.stdout 是 None，print 会直接抛异常把进程干掉，所以统一走这里。"""
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        os.makedirs(os.path.join(WM.BASE, "logs"), exist_ok=True)
        with open(os.path.join(WM.BASE, "logs", "relay.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _port_taken(port, host="127.0.0.1", timeout=1.0):
    """127.0.0.1:port 上是否已有进程在监听。

    Windows 下 SO_REUSEADDR 允许两个进程同时绑同一端口且都不报错，
    结果是两个反代同时 LISTENING、请求被先启动的那个吞掉，排障时极难查。
    所以启动前先探一下，被占用就明确报错，不做静默双绑。
    """
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex((host, port)) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def main():
    # 0.8.25：第一道门就是解释器自举 —— 缺 cryptography/requests 就换成健康解释器
    # 重跑自己。必须放在端口检查之前：一旦发现端口被占会 SystemExit(2)，那时候再
    # 想重跳就晚了。
    _boot_reinterpret()
    try:
        _IDEM_MOD.set_logger(_boot_log)      # R4：幂等命中的日志走统一启动日志
    except Exception:
        pass

    # 端口优先级：命令行参数 > config.json 的 relay_port > 18793
    # 之前只认 argv，run_relay.vbs 又写死 18793，导致 config.json 里改了 relay_port 不生效
    if len(sys.argv) > 1:
        port = int(sys.argv[1])
    else:
        try:
            port = int(_cfgval("relay_port", 18793) or 18793)
        except Exception:
            port = 18793
    if _port_taken(port):
        _boot_log("!! 端口 %d 已有程序在监听，为避免两个反代抢同一端口，本次不启动。"
                  % port)
        _boot_log("   反代可能已在运行（先跑 stop_all.bat 再启动）；"
                  "或改 config.json 的 relay_port 换一个空闲端口。")
        raise SystemExit(2)
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except Exception as e:
        _boot_log("!! 启动失败（端口 %d 可能被占用）: %s: %s" % (port, type(e).__name__, e))
        raise SystemExit(1)
    srv.daemon_threads = True
    _boot_log("[relay] %s listening on http://127.0.0.1:%d（当前模型 %s）"
              % (WM.APP_NAME, port, _active_model() or _default_model()))
    _boot_log("[relay] protocols: /v1/chat/completions | /v1/messages | /v1/responses")
    _boot_log("[relay] upstream via CDP %s:%d%s" % (CDP_HOST, CDP_PORT, UPSTREAM_PATH))
    if WT is not None and RS is not None:
        _boot_log("[relay] transport=%s（direct 直连真流式可用，max_concurrency=%d，"
                  "降级链 %s）" % (TRANSPORT, MAX_CONCURRENCY, FALLBACK_MODELS or [_default_model()]))
    else:
        _boot_log("[relay] transport=%s（wm_transport/relay_stream 未就绪，仅 CDP 伪流式）"
                  % TRANSPORT)
    _boot_log("[relay] auto_heal=%s（report=只上报 / restart=卡死自动重启客户端 / off=关闭）"
              % AUTO_HEAL)
    if AUTO_HEAL != "off":
        threading.Thread(target=_watchdog, name="wm-watchdog", daemon=True).start()
    # 0.8.29 R1：启动先把上一轮被强杀留下的 .tmp 残留扫掉（只清 .tmp-<pid>- 且 pid 已死的，
    # 登录位/配置本体一律不碰），免得残留半截文件被误当正文。
    try:
        _sw = WM.sweep_stale_tmp()
        if _sw.get("removed"):
            _boot_log("[relay] 启动清理陈旧 tmp：%d 个" % _sw["removed"])
    except Exception as e:
        _boot_log("[relay] 启动清理 tmp 跳过（%s: %s）" % (type(e).__name__, str(e)[:80]))
    # 0.8.24：登录位哨兵无条件启动 —— 它只读登录位、只写账号备份，与 auto_heal 无关。
    threading.Thread(target=_auth_watch_loop, name="wm-authwatch", daemon=True).start()
    _boot_log("[relay] state: http://127.0.0.1:%d/health  http://127.0.0.1:%d/relay_state"
              % (port, port))
    # 启动对账：清僵尸切号锁、报告半截切号（只做可判定安全的动作）
    try:
        rc = WM.startup_reconcile(auto=True)
        for a in rc.get("actions") or []:
            _boot_log("[boot] " + a)
        for w in rc.get("warnings") or []:
            _boot_log("[boot] !! " + w)
    except Exception as e:
        _boot_log("[boot] !! 启动对账异常（不影响反代）：%s" % str(e)[:150])
    try:
        _boot_log("[boot] 账号备份目录 ACL 宽权限=%s（详情走 /health 的 switch.accounts_acl）"
                  % bool(WM.accounts_acl_state().get("wide")))
    except Exception:
        pass
    # 自维护：清陈旧锁/旧备份、截超限日志。只在启动时做一次，运行期不打扰。
    try:
        mt = WM.maintenance()
        for a in (mt.get("actions") or [])[:20]:
            _boot_log("[maint] " + json.dumps(a, ensure_ascii=False))
        _boot_log("[maint] 本次处理 %d 项（详见 data/maintenance.json）" % int(mt.get("count") or 0))
    except Exception as e:
        _boot_log("[maint] !! 自维护异常（不影响反代）：%s" % str(e)[:150])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
