#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
客户端账号自动轮换守护进程（配合 wb-k3relay 反代）
=========================================================

干什么：
  反代 18793 一旦把上游的 429 / code:6004（kimi-k3.1-pro 额度墙）暴露出来，
  本守护进程会自动按队列把客户端切到下一个还有额度的账号：
      选号 → node switch.js <uid> → 重启客户端(带 9226) → 等 CDP → 探 pro 验证
  验证通过就停手；下一个号也爆就继续往下走；整队全爆则退避 15 分钟再来。

为什么零成本：
  不主动轮询探测（那样会烧 token）。反代新增了 GET /relay_state，
  只在真的失败过之后才记录错误，守护进程 5 秒读一次这个本地接口即可。

入口：
  run_guard.vbs                  # 推荐：无黑框常驻（pythonw 拉起本文件）
  python workmom_guard.py        # 前台常驻

用法：
  python workmom_guard.py                # 常驻守护
  python workmom_guard.py --status       # 只看当前状态，不动作
  python workmom_guard.py --next         # 手动立刻切下一个号
  python workmom_guard.py --once         # 常驻循环但只跑一轮检查（调试）
  python workmom_guard.py --dry-run      # 配 --next/--once 用，只打印不执行
  python workmom_guard.py --quota-check [--probe]  # 额度阈值换号规则自检
  python workmom_guard.py --sweep [--hard]         # 手动巡检全队列额度

（历史笔误：早期文档把这行写成 auto_switch.py，项目里从来没有那个文件，本次更正。）

配置：
  同目录 config.json（可选，覆盖默认值）：
      {"queue":["uid1","uid2"], "poll_interval":5, "cooldown":120}
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
LOGDIR = os.path.join(BASE, "logs")
os.makedirs(LOGDIR, exist_ok=True)

if BASE not in sys.path:
    sys.path.insert(0, BASE)
try:
    import workmom_core as WM      # 只为了让守护能跟随面板选定的模型
except Exception:                  # 单人可跑，缺模块也不影响守护本体
    WM = None


def _active_model(default):
    """守护探测/轮换时用的模型：一律跟随面板当前选定模型，面板换模型即刻生效。"""
    try:
        if WM:
            m = WM.active_model()
            if m:
                return m
    except Exception:
        pass
    return default

# ---------------------------------------------------------------- 默认配置
DEF = {
    # 反代
    "relay_base": "http://127.0.0.1:18793",
    "probe_model": "kimi-k3.1-pro",
    "probe_timeout": 150,
    # 客户端（本机路径请写进 config.json，或保留空串让核心模块自动探测）
    "wb_exe": "",
    "cdp_port": 9226,
    "cdp_wait": 120,
    # 兜底重启的安全边界（与 workmom_core.DEF 保持一致）：
    # 带别家调试端口的实例默认不碰，无端口的普通实例可以接管；
    # 一次重启失败后冷却 10 分钟，避免和别家守护反复互杀。
    "restart_kill_foreign": False,
    "restart_kill_portless": True,
    "restart_fail_cooldown": 600,
    # 外部切号服务（可选的切号退路工具，留空表示不用）
    "wd_dir": "",
    # 轮换队列：按额度由多到少、按最近使用由少到多排的
    # 本机实际队列请写到 data/guard_queue.json（格式见下），源码里不放任何账号信息：
    #   ["uid-1", "uid-2"]
    # 或带备注：
    #   [{"uid": "uid-1", "note": "备注 ~2456"}]
    "queue": [],
    # 节奏
    "poll_interval": 5,        # 读 /relay_state 的间隔（秒）
    "cooldown": 120,           # 两次切号之间最小间隔（秒）
    "backoff": 900,            # 整队全爆后的退避时间（秒）
    "switch_cooldown": 0,      # 单个号被判定失败的记忆时长（秒），0=不记忆
    # 额度阈值主动换号：当前号该模型用量百分比 >= 阈值就换，不等撞 6004
    # 0 = 关闭（退回老逻辑：只有真限流了才换）
    "quota_switch_percent": 92,
    "quota_switch_min_secs": 900,   # 两次「额度换号」最小间隔，防抖
    # 0.6.0 移植外部切号服务的 credit-rotation：切号时优先烧快到期的积分。
    # 同一额度档内，最近到期早的号排前面；到期未知/不限量的排最后。
    # false 则退回「只看额度、按队列顺序」的老行为。
    "credit_expiry_first": True,
    # 0.8.7 实测结论：上游 SSE 的 usage.quota 恒为 null（deepseek-v4.1-flash 与
    # kimi-k3.1-pro 都实测过），探针只能靠撞 429/6004 才有值，等于白打请求。
    # 默认关掉自动巡检；想手动探可在面板「立即巡检额度」(hard=True) 或把它设 true。
    "quota_probe_enabled": False,
}

LOG_FILE = os.path.join(LOGDIR, "workmom_guard.log")
STATE_FILE = os.path.join(BASE, "guard_state.json")
LOCK_FILE = os.path.join(BASE, ".guard.lock")

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------- 基础设施
def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        # 超过 2MB 就截断，避免日志无限膨胀
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 2 * 1024 * 1024:
            with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                tail = f.readlines()[-2000:]
            with open(LOG_FILE, "w", encoding="utf-8") as f:
                f.writelines(tail)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _load_queue(cfg):
    """轮换队列：优先 config.json 的 queue；为空则读 data/guard_queue.json。

    两种文件都支持 ["uid1","uid2"] 与 [{"uid":"uid1","note":"备注"}] 两种写法，
    统一归一化成纯 uid 字符串列表；源码里不含任何真实账号。
    """
    raw = cfg.get("queue") or []
    if not raw:
        qp = os.path.join(BASE, "data", "guard_queue.json")
        if os.path.exists(qp):
            try:
                with open(qp, encoding="utf-8") as f:
                    raw = json.load(f) or []
            except Exception as e:
                log("guard_queue.json 读取失败: %s" % e)
                raw = []
    out = []
    for it in raw:
        uid = it.get("uid") if isinstance(it, dict) else it
        if isinstance(uid, str) and uid.strip():
            out.append(uid.strip())
    return out


def load_cfg():
    cfg = dict(DEF)
    p = os.path.join(BASE, "config.json")
    raw = {}
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8-sig") as f:
                raw = json.load(f) or {}
            cfg.update(raw)
        except Exception as e:
            log("config.json 读取失败，用默认配置: %s" % e)
    # 反代地址跟着 relay_port 走：config.json 里没显式写 relay_base 时，
    # 用 relay_port 拼。之前 relay_base 写死 18793，别人改了端口守护模块会一直报反代不可达。
    if "relay_base" not in raw:
        try:
            _p = int(raw.get("relay_port") or cfg.get("relay_port") or 18793)
        except Exception:
            _p = 18793
        cfg["relay_base"] = "http://127.0.0.1:%d" % _p
    if not cfg.get("wb_exe"):
        # 没手填路径就复用核心模块的探测（注册表 → 常见目录 → 运行中进程）
        try:
            import workmom_core as _wm
            cfg["wb_exe"] = _wm._guess_wb_exe()
        except Exception:
            pass
    cfg["queue"] = _load_queue(cfg)
    return cfg


def http_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with _OPENER.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception:
            pass
    return {}


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- 单实例
def already_running():
    try:
        with open(LOCK_FILE, encoding="utf-8") as f:
            pid = int((f.read() or "0").strip() or 0)
    except Exception:
        return False
    if not pid:
        return False
    try:
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, creationflags=0x08000000).stdout or ""
        return str(pid) in out
    except Exception:
        return False


def take_lock():
    with open(LOCK_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))


def drop_lock():
    try:
        os.remove(LOCK_FILE)
    except Exception:
        pass


# ---------------------------------------------------------------- 状态查询
def relay_state(cfg):
    try:
        return http_json(cfg["relay_base"] + "/relay_state", timeout=8)
    except Exception:
        return None


def relay_health(cfg):
    try:
        return http_json(cfg["relay_base"] + "/health", timeout=8)
    except Exception:
        return None


def probe(cfg, model=None):
    """走反代打一次极简请求，返回 (ok, info)。ok=True 表示该账号该模型可用。
    model 缺省时跟随面板当前选定模型（不再死磕 kimi-k3.1-pro）。"""
    model = model or _active_model(cfg["probe_model"])
    body = {
        "model": model,
        "stream": False,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "只回一个字：好"}],
    }
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(cfg["relay_base"] + "/v1/chat/completions",
                                 data=data, headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with _OPENER.open(req, timeout=cfg["probe_timeout"]) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        ch = (d.get("choices") or [{}])[0]
        content = ((ch.get("message") or {}).get("content") or "").strip()
        return True, {"http": 200, "secs": round(time.time() - t0, 1),
                      "model": d.get("model"), "content": content[:60]}
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        nailed = ("6004" in txt) or ("429" in txt)
        return False, {"http": e.code, "secs": round(time.time() - t0, 1),
                       "limit": nailed, "body": txt[:400]}
    except Exception as e:
        return False, {"http": None, "secs": round(time.time() - t0, 1),
                       "error": "%s: %s" % (type(e).__name__, e)}


# ---------------------------------------------------------------- 切号动作
def node_exe(cfg):
    p = os.path.join(cfg["wd_dir"], "scripts", "runtime", "node", "node.exe")
    return p if os.path.exists(p) else "node"


def do_switch(cfg, uid, dry=False):
    """调外部切号服务的 switch.js 把登录信息换成目标账号。"""
    js = os.path.join(cfg["wd_dir"], "scripts", "switch.js")
    if not os.path.exists(js):
        log("!! 找不到 switch.js: %s" % js)
        return False
    cmd = [node_exe(cfg), js, uid]
    if dry:
        log("[dry-run] 将执行: %s" % " ".join(cmd))
        return True
    try:
        r = subprocess.run(cmd, cwd=cfg["wd_dir"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, creationflags=0x08000000)
    except Exception as e:
        log("!! 执行 switch.js 异常: %s" % e)
        return False
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    if r.returncode == 0:          # switch.js 成功即 exit 0，失败 exit 1
        log("   切号成功: %s" % out.replace("\n", " | ")[:240])
        return True
    log("!! 切号失败 rc=%s out=%s err=%s" % (r.returncode, out[:200], err[:200]))
    return False


# ------------------------------------------------------- 无感切号（不重启客户端）
# 为什么能不重启：客户端的登录态是渲染进程从 auth 文件 + URL 的 accountSnapshot
# 首屏 hydrate 的。换掉登录文件后，只要经 CDP 让页面重新加载（并清掉 URL 里的旧
# accountSnapshot），渲染进程就会用新号重建 window.wb，反代的下一次请求重连即可。
# 两条路：① 优先复用外部切号服务常驻 daemon 的本地 API（/api/switch，它内部已经处理
# 了原生登录态切换、accountSnapshot、Page.reload、定时任务同步）；② daemon 不在时
# 自己来（switch.js 换文件 + 自研 CDP 刷新）。
WD_API_PORTS = (47832, 47833, 47834, 47835)
_WD_API_BASE = {"base": None}

PROFILE_JS = r"""(async function () {
  try {
    var a = globalThis.wb && globalThis.wb.account;
    if (a && typeof a.profile === 'function') {
      var p = await a.profile();
      if (p) return { uid: String(p.uid || ''), nickname: String(p.nickname || ''),
                      isPro: !!p.isPro, href: String(location.href) };
    }
  } catch (e) {}
  return null;
})()"""

CLEAR_SNAPSHOT_JS = r"""(function () {
  try {
    var url = new URL(location.href);
    url.searchParams.delete('accountSnapshot');
    history.replaceState(history.state, '', url.href);
    return !new URL(location.href).searchParams.has('accountSnapshot');
  } catch (e) { return false; }
})()"""


def wd_api_token(cfg):
    """读外部切号服务 daemon 的本地 API token（64 位 hex，只落在用户数据目录）。"""
    appdata = os.environ.get("APPDATA", "") or ""
    local = os.environ.get("LOCALAPPDATA", "") or ""
    cands = [
        os.path.join(appdata, "WorkDaddy", ".api-token"),
        os.path.join(appdata, "workdaddy", ".api-token"),
        os.path.join(local, "WorkDaddy", ".api-token"),
    ]
    for p in cands:
        try:
            with open(p, encoding="utf-8-sig") as f:
                tok = (f.read() or "").strip()
            if len(tok) == 64:
                return tok
        except Exception:
            continue
    return ""


def _wd_api_get(url, tok, timeout=5):
    req = urllib.request.Request(url, headers={"X-WorkDaddy-Token": tok,
                                               "Accept": "application/json"})
    with _OPENER.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def wd_api_base(cfg, refresh=False, timeout=3):
    """探出外部切号服务 daemon 的本地 API 端口（默认 47832 起）。"""
    if not refresh and _WD_API_BASE.get("base"):
        return _WD_API_BASE["base"]
    tok = wd_api_token(cfg)
    if not tok:
        _WD_API_BASE["base"] = None
        return None
    for port in WD_API_PORTS:
        base = "http://127.0.0.1:%d" % port
        try:
            d = _wd_api_get(base + "/api/accounts", tok, timeout=timeout)
            if d.get("ok"):
                _WD_API_BASE["base"] = base
                return base
        except Exception:
            continue
    _WD_API_BASE["base"] = None
    return None


def wd_api_current_uid(cfg):
    base = wd_api_base(cfg)
    if not base:
        return ""
    try:
        d = _wd_api_get(base + "/api/accounts", wd_api_token(cfg), timeout=8)
        return str((d.get("current") or {}).get("uid") or "")
    except Exception:
        return ""


def wd_api_switch(cfg, uid, reload_page=True, timeout=180):
    """走外部切号服务本地 API 切号：daemon 内部做原生/文件切换 + CDP 刷新页面，不重启客户端。"""
    base = wd_api_base(cfg)
    if not base:
        return False, {"mode": "workdaddy-api",
                       "error": "外部切号服务本地 API 不可达（daemon 未运行或 token 读不到）"}
    body = {"uid": uid, "reload": bool(reload_page)}
    req = urllib.request.Request(
        base + "/api/switch", data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"X-WorkDaddy-Token": wd_api_token(cfg),
                 "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        return False, {"mode": "workdaddy-api", "error": "HTTP %s %s" % (e.code, txt[:200])}
    except Exception as e:
        return False, {"mode": "workdaddy-api", "error": "%s: %s" % (type(e).__name__, e)}
    ok = bool(d.get("ok")) and str(d.get("uid") or "") == uid
    info = {"mode": "workdaddy-api", "uid": d.get("uid"), "nickname": d.get("nickname"),
            "reloaded": bool(d.get("reloaded")), "hint": d.get("hint") or ""}
    if not ok:
        info["error"] = str(d.get("error") or d.get("hint") or "切换未成功")[:200]
    return ok, info


def _wb_page_ws(cfg, timeout=8):
    url = "http://127.0.0.1:%d/json" % cfg["cdp_port"]
    with _OPENER.open(url, timeout=timeout) as r:
        targets = json.loads(r.read().decode("utf-8", "replace"))
    pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        raise RuntimeError("CDP 里没有可用页面（客户端是否带 --remote-debugging-port=%d 启动？）"
                           % cfg["cdp_port"])
    pages.sort(key=lambda t: 1 if "index.html" in (t.get("url") or "") else 0, reverse=True)
    return pages[0]["webSocketDebuggerUrl"]


class _Cdp(object):
    """极简 CDP 客户端：只用 Runtime.evaluate / Page.reload，够刷新页面就行。"""

    def __init__(self, ws_url, timeout=20):
        import websocket
        self.ws = websocket.create_connection(ws_url, timeout=timeout, max_size=16 * 1024 * 1024,
                                              skip_utf8_validation=True, suppress_origin=True)
        self.mid = 0

    def call(self, method, params=None, timeout=15):
        self.mid += 1
        mid = self.mid
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}},
                                ensure_ascii=False))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv()
            if not raw:
                raise RuntimeError("CDP 连接被关闭")
            msg = json.loads(raw)
            if msg.get("id") != mid:
                continue
            if "error" in msg:
                raise RuntimeError("CDP error: %s" % json.dumps(msg["error"], ensure_ascii=False)[:300])
            res = msg.get("result", {}) or {}
            if res.get("exceptionDetails"):
                d = res["exceptionDetails"].get("exception", {}).get("description")
                raise RuntimeError("页面 JS 异常: %s" % str(d or res["exceptionDetails"])[:300])
            rv = res.get("result", {}) or {}
            return rv.get("value")
        raise RuntimeError("CDP %s 超时" % method)

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def wb_profile(cfg, timeout=12):
    """读渲染进程当前账号（window.wb.account.profile()）。"""
    c = _Cdp(_wb_page_ws(cfg))
    try:
        return c.call("Runtime.evaluate",
                      {"expression": PROFILE_JS, "awaitPromise": True, "returnByValue": True},
                      timeout) or {}
    finally:
        c.close()


def reload_wb_page(cfg, uid="", wait=45):
    """A3 硬化：CDP 预检 → 登出标记前置闸 → 清 snapshot + reload → 双采样确认。"""
    try:
        ws = _wb_page_ws(cfg)
    except Exception as e:
        return False, {"mode": "self-cdp", "cdp_down": True,
                       "error": "CDP 不可用（%s），没做刷新" % str(e)[:120]}
    try:
        mst = WM.logout_marker_state()
    except Exception:
        mst = {}
    if mst.get("exists"):
        done, why = WM.retire_logout_marker()
        if not done:
            return False, {"mode": "self-cdp", "marker_blocked": True,
                           "error": "登出标记清不掉（%s），放弃刷新" % why}
        log("   刷新前发现登出标记，已清理（%s）" % why)
    c = _Cdp(ws)
    try:
        c.call("Runtime.evaluate", {"expression": CLEAR_SNAPSHOT_JS, "returnByValue": True}, 10)
        c.call("Page.reload", {"ignoreCache": False}, 15)
    finally:
        c.close()
    time.sleep(3)
    deadline = time.time() + wait
    err = "页面刷新后没读到目标账号 profile"
    hit = 0
    while time.time() < deadline:
        try:
            p = wb_profile(cfg)
            pu = str(p.get("uid") or "")
            if pu:
                if not uid or pu == uid:
                    hit += 1
                    if hit >= 2:      # 双采样，躲开刷新过渡态
                        return True, {"mode": "self-cdp", "uid": pu,
                                      "nickname": p.get("nickname", ""),
                                      "isPro": p.get("isPro"), "samples": hit}
                    time.sleep(1.2)
                    continue
                hit = 0
                err = "刷新后仍是 %s" % pu[:8]
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, str(e)[:120])
        time.sleep(1.5)
    return False, {"mode": "self-cdp", "error": err}



def do_switch_headless(cfg, uid, dry=False, allow_restart=False, source="guard"):
    """无感切号总入口：daemon API 优先，失败退自研 CDP 刷新，全程不杀客户端。
    allow_restart=True 时两条无感路都失败才退到重启（给无人值守的自动守护用）。

    0.5.8 起切之前先体检快照登录态：上游 401 的直接跳过该号，绝不写进官方登录位
    —— 自动巡检半夜切到一个已注销的号，比不切更糟（当场掉线 + 号被清）。

    selfheal v1（2026-12-19）：A 开关默认关闭一切非人工来源的自动切号。
    自动换号是「一次对话掉线」和「界面账号被顶掉」的放大器：relay 侧的票是切号那刻的快照，
    切号写盘后 relay 缓存立刻失真，客户端渲染进程又会被 changed 触发 reload。
    要切号请从面板/命令行手动点（source=manual），无人值守不再自己动登录位。
    """
    src = str(source or "guard")
    try:
        allowed = WM.auto_switch_allowed(src) if hasattr(WM, "auto_switch_allowed") else True
    except Exception:
        allowed = True
    if not allowed:
        log("!! 自动切号已被自愈开关 A 关闭（source=%s），拒绝切到 %s" % (src, uid[:8]))
        return False, {"skip": "auto_switch_disabled", "source": src, "uid": uid,
                       "why": "自愈开关 A 生效：非人工来源的切号一律不做"}
    if dry:
        log("[dry-run] 无感切号到 %s（外部切号服务 API 优先，退自研 CDP 刷新）" % uid)
        return True, {"mode": "dry-run"}
    try:
        pr = WM.probe_backup_token(uid)
    except Exception as e:
        pr = {"alive": None, "msg": "%s: %s" % (type(e).__name__, str(e)[:100])}
    if pr.get("alive") is False:
        msg = "快照登录态已失效（%s），已跳过，请重新登录该号" % (pr.get("msg") or "上游 401")
        log("!! 拒绝切到 %s：%s" % (uid[:8], msg))
        return False, {"skip": "snapshot_stale", "error": msg,
                       "need_relogin": True, "uid": uid}
    if pr.get("alive") is None:
        log("   快照 %s 体检没结论（%s），按原逻辑继续切" % (uid[:8], pr.get("msg") or "?"))
    else:
        log("   快照 %s 体检通过（%s，%sms）" % (uid[:8], pr.get("msg"), pr.get("ms")))
    ok, info = wd_api_switch(cfg, uid)
    if ok:
        log("   无感切号成功（外部切号服务 API，reloaded=%s）" % info.get("reloaded"))
        return True, info
    log("   外部切号服务 API 切号没成（%s），改用自研 CDP 刷新" % str(info.get("error"))[:160])
    if not do_switch(cfg, uid):
        return False, {"mode": "switch.js", "error": "switch.js 换登录文件失败"}
    ok2, info2 = reload_wb_page(cfg, uid)
    if ok2:
        log("   无感切号成功（自研 CDP 刷新，%s）" % info2.get("nickname"))
        return True, info2
    if allow_restart:
        log("   两条无感路都没成（%s），退到重启客户端" % str(info2.get("error"))[:120])
        if restart_wb(cfg):
            return True, {"mode": "restart-wb"}
    return False, info2


def restart_wb(cfg, dry=False, force=False):
    """兜底重启：委托核心模块按端口归属安全重启。

    只杀属于本应用 CDP 端口的实例（带别家端口的实例默认不碰，避免和外部切号服务互杀）；
    taskkill 返回码、进程复查、失败原因落盘统一由 workmom_core 处理，
    和面板 / server 共用同一套实现和同一份 restart-state.json。
    """
    exe = str(cfg.get("wb_exe") or "")
    if not exe or not os.path.exists(exe):
        detail = "WorkBuddy.exe 不存在: %s" % (exe or "(未配置)")
        log("!! %s" % detail)
        try:
            import workmom_core as _wm
            _wm._save_restart_state(False, "exe_missing", detail, cfg.get("cdp_port"))
        except Exception:
            pass
        return False
    if dry:
        log("[dry-run] 将重启客户端: %s --remote-debugging-port=%d" % (exe, cfg["cdp_port"]))
        return True
    try:
        import workmom_core as _wm
    except Exception as e:
        log("!! 核心模块不可用，无法重启客户端: %s" % e)
        return False
    ok = _wm.restart_wb(cfg, force=force)
    if not ok:
        st = _wm.restart_state()
        if st:
            log("   重启未成功：%s（%s）" % (st.get("restart_fail_reason"),
                                          str(st.get("detail"))[:160]))
    return ok


def wait_cdp(cfg):
    url = "http://127.0.0.1:%d/json/version" % cfg["cdp_port"]
    deadline = time.time() + cfg["cdp_wait"]
    while time.time() < deadline:
        try:
            http_json(url, timeout=3)
            log("   CDP %d 就绪" % cfg["cdp_port"])
            return True
        except Exception:
            time.sleep(1)
    log("!! 等 CDP 超时（%ss）" % cfg["cdp_wait"])
    return False


def rate_limited_until(cfg, uid):
    """查外部切号服务的 model_rate_limit_records，返回该号 kimi 系被锁到的 unix 秒（无则 0）。"""
    db = os.path.join(cfg["wd_dir"], "data", "credit-usage.db")
    if not os.path.exists(db):
        return 0
    try:
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % db.replace("\\", "/"), uri=True)
        row = con.execute(
            "select max(reset_at) from model_rate_limit_records "
            "where uid=? and (model_id like '%kimi%' or model_name like '%kimi%')", (uid,)).fetchone()
        con.close()
        v = int(row[0] or 0) if row else 0
        return v // 1000 if v > 10 ** 11 else v    # 毫秒 → 秒
    except Exception:
        return 0


def verify(cfg, rounds=3, gap=8):
    """切号后验证 pro 可用性。
    注意：WB 重启后反代的 CDP 长连接要先坏一次才会重连，所以第一发探测失败很正常，
    只有确认是 6004 才判该号已死，其余（relay/CDP 抖动）一律重试。"""
    info = {}
    for i in range(rounds):
        ok, info = probe(cfg)
        if ok:
            return True, info
        if info.get("limit"):
            log("   -> 确认 6004（额度墙），该号作废")
            return False, info
        if i < rounds - 1:
            brief = info.get("body") or info.get("error") or ("http=%s" % info.get("http"))
            log("   -> 探测异常（%s），%ds 后重试 %d/%d" % (str(brief)[:120], gap, i + 1, rounds))
            time.sleep(gap)
    return False, info


def try_one(cfg, uid, dry=False):
    """切到指定 uid 并验证 pro 是否可用。返回 (ok, info)
    无感优先：换登录态 + 刷新页面即可，不重启客户端；只有两条无感路都废了才退重启。"""
    log("→ 尝试账号 %s" % uid)
    until = rate_limited_until(cfg, uid)
    if until and until > time.time():
        log("   跳过：本地限流记录显示锁到 %s" %
            time.strftime("%m-%d %H:%M:%S", time.localtime(until)))
        return False, {"skip": "rate_limited", "until": until}
    if dry:
        ok, info = do_switch_headless(cfg, uid, dry=True, allow_restart=True)
    else:
        # 节律闸（与面板共用同一份状态）：自动换号最容易一轮连扫多个号，
        # 那正是上游判「批量登录」的头号特征，先按最小间隔 + 小时上限拦住。
        rc = WM.switch_rhythm_check(uid, reason="guard", advance=True)
        if not rc.get("ok"):
            log("   跳过：切号节律 —— %s" % rc.get("why"))
            return False, {"skip": "rhythm", "wait_s": rc.get("wait_s"),
                           "why": rc.get("why"), "rhythm": True}
        # A1：guard 自动换号也必须持有与面板同一把切号锁，否则两边会交叉写登录位
        with WM.switch_guard("guard_switch:%s" % (uid[:8] or "-")) as (got, why):
            if not got:
                log("   跳过：%s" % why)
                return False, {"skip": "switch_busy", "error": why, "busy": True}
            ok, info = do_switch_headless(cfg, uid, dry=False, allow_restart=True)
    if not ok:
        return False, info
    if dry:
        return True, {"dry": True}
    time.sleep(2)          # 页面刚刷新，给渲染进程和反代重连留点时间
    ok, info = verify(cfg)
    log("   探测 %s: %s %s" % (cfg["probe_model"], "可用" if ok else "不可用",
                             str(info)[:200]))
    return ok, info


def switch_next(cfg, st, reason="6004", dry=False):
    """按队列找下一个能用的号。当前 uid 会被跳过，已失败过的号本轮不重复。"""
    queue = list(cfg["queue"])
    cur = st.get("current_uid") or ""
    tried = set(st.get("tried_this_round") or [])
    if not st.get("round_started_at") or time.time() - st.get("round_started_at", 0) > 6 * 3600:
        tried = set()
        st["round_started_at"] = time.time()

    # 挑号顺序按额度升序（缓存版），别让队列里排在前面的满额号白白吃掉一轮尝试
    try:
        ranked = [u for u, _p, _n in _queue_quota_rank(cfg, st.get("model") or "", cur)]
        if ranked:
            queue = ranked
    except Exception as e:
        log("按额度排序候选号失败（%s），退回原始队列顺序" % str(e)[:80])

    for uid in queue:
        if uid == cur:
            continue
        if uid in tried:
            continue
        ok, info = try_one(cfg, uid, dry)
        tried.add(uid)
        if ok:
            st["current_uid"] = uid
            st["tried_this_round"] = []
            st["last_switch_at"] = time.time()
            st["history"] = (st.get("history") or [])[-30:] + [{
                "at": int(time.time()), "to": uid, "reason": reason, "ok": True}]
            save_state(st)
            if dry:
                log("✔ [dry-run] 流程可走通，目标账号 %s（未真实切换/验证）" % uid)
            else:
                log("✔ 已切到 %s，pro 验证通过" % uid)
            return True
        st["tried_this_round"] = sorted(tried)
        save_state(st)
        if info.get("skip") == "rhythm":
            # 节律到顶就收手：接着试下一个号，等于继续连环登录，反而更容易被风控盯上
            log("!! 切号节律触顶（%s），本轮停止连切，等 %ss 后再试"
                % (str(info.get("why"))[:80], info.get("wait_s")))
            st["history"] = (st.get("history") or [])[-30:] + [{
                "at": int(time.time()), "to": None, "reason": reason, "ok": False,
                "note": "rhythm_hold"}]
            save_state(st)
            return False
        log("✘ %s 不可用（%s），继续下一个" % (uid, info.get("skip") or info.get("fail") or "probe_failed"))

    st["tried_this_round"] = []
    # 整队退避加抖动：固定 900s 会让每次「全爆-重试」落在完全相同的节律上，
    # 上游做行为分析时这种等间隔重试本身就是个显眼特征。抖动 0.85~1.15，
    # 按当前时间戳稳定取值（同一轮算出来一样，方便排查），并保住 60s 下限。
    _bk = float(cfg["backoff"] or 0)
    _jit = 0.85 + (((int(time.time()) * 37) % 300) / 1000.0)
    _bk_real = max(60.0, _bk * _jit)
    st["backoff_until"] = time.time() + _bk_real
    st["history"] = (st.get("history") or [])[-30:] + [{
        "at": int(time.time()), "to": None, "reason": reason, "ok": False,
        "note": "整队全爆", "backoff_sec": int(_bk_real)}]
    save_state(st)
    log("!! 队列里所有账号都不可用，退避 %d 分钟（基准 %d 分钟 ×%.2f 抖动）"
        % (int(_bk_real) // 60, int(_bk) // 60, _jit))
    return False


def _active_sessions_block_switch(cfg):
    """R5：有活跃会话正钉在「当前登录号」上时，额度预警阶段别硬切。

    为什么要这条：反代侧同一对话已经被绑定在某个账号上，切号那一刻正在跑的请求会被踢成 401/429，
    用户体感就是「聊到一半突然报错」。额度只是预警（没到 100%）时，让粘性优先，等这轮对话落地再说。
    100% 硬满不走这条路 —— 号都空了，留着也打不出东西。

    返回 True 表示「有活跃会话，暂缓切号」。读的是本地 sessions.json，零上游成本。
    """
    try:
        if not bool(cfg.get("switch_respect_sessions", True)):
            return False
        uid = ""
        try:
            uid = WM.current_uid() or ""
        except Exception:
            uid = ""
        if not uid:
            return False
        holders = WM.session_holders(uid) or {}
        n = int(holders.get("count") or 0)
        if n <= 0:
            return False
        log("额度预警，但当前号 %s 上还有 %d 条活跃会话钉着（%s），本轮不切，避免打断对话"
            % (uid[:8], n, ", ".join(holders.get("sids") or [])[:60] or "-"))
        return True
    except Exception as e:
        log("会话粘性检查失败，按原逻辑继续：%s" % str(e)[:120])
        return False


def current_quota(cfg, rs, stale_since=0):
    """从 /relay_state 的 quotas 里取「当前账号 + 当前模型」的额度百分比。

    返回 (percent|None, model, reset_human)。
    quotas 是反代从上游响应尾部 usage.quota 顺手记下来的，读它零 token 成本。
    两层过滤，缺一不可：
      1) uid 不符 → 是换号前那个号的旧记录，直接丢（额度按账号×模型算，key 只有 model）；
      2) at 早于 stale_since → 本轮换号之后还没收到过新响应，不能拿旧数字判死刑。
    """
    q = (rs or {}).get("quotas") or {}
    want = (rs or {}).get("model") or ""
    cur_uid = (rs or {}).get("uid") or ""
    # 0.8.11：上游已不再在响应流尾部回传 usage.quota，sweep 探回来的也全是
    # 「流里没有 quota」（percent=null/failed），/relay_state.quotas 长期是 {}。
    # 这里原本遇到空 quotas 直接 return None，于是 quota_switch_percent 的
    # 「撞墙前主动换号」等于静默失效——面板看着有开关，实际永远不触发。
    # 现在 quotas 缺数就回落到面板实时余额缓存（_credit_cache_quota），口径不变。
    cands = []
    if isinstance(q, dict) and q:
        cands = [v for v in q.values() if isinstance(v, dict) and v.get("percent") is not None]
    if not cands:
        return _credit_cache_quota(cfg, cur_uid, stale_since)
    item = q.get(want) if want else None
    if not isinstance(item, dict) or item.get("percent") is None:
        item = max(cands, key=lambda v: v.get("at") or 0)
    if not isinstance(item, dict) or item.get("percent") is None:
        return None, want, ""
    m = item.get("model") or want
    iuid = item.get("uid") or ""
    if cur_uid and iuid and iuid != cur_uid:
        return None, m, _reset_text(item)
    if (item.get("at") or 0) <= (stale_since or 0):
        return None, m, _reset_text(item)
    try:
        pct = float(item.get("percent"))
    except Exception:
        return None, m, _reset_text(item)
    return pct, m, _reset_text(item)


def _reset_text(item):
    return str(item.get("reset_at_human") or item.get("reset_at") or "")


# --------------------------------------------------------------- 候选号额度探测
# 队列里其他号现在还剩多少额度，反代不知道（quota 只记当前号）。不探测就只能"盲切"，
# 可能切到另一个也满的号，白折腾一轮还把 6004 撞出来。
# 探测方式：拿该号自己的 token 直连发一条 max_tokens=1 的请求，读回 usage.quota。
# 每个号的结果缓存 PROBE_TTL 秒，避免每次轮询都烧请求。
PROBE_TTL = 1800
# 0.7.3 失败节流：探不到 quota 的号（流里没有 quota / 取不到凭证 / 上游报错）以前不写缓存，
# 于是每次巡检都重新真探一遍，白烧请求。现在失败结果也落盘打时间戳，QUOTA_FAIL_TTL 秒内
# 不再重探；手动 force 巡检同样受它约束（force 只表示"无视成功缓存 TTL"），
# 真要硬探得显式 --sweep --hard。可用 config 的 quota_fail_ttl 覆盖。
QUOTA_FAIL_TTL = 1800
# 上一轮巡检的统计（面板/CLI 回执用）：探了几个、因失败节流跳过几个
_LAST_SWEEP_STAT = {"probed": 0, "skipped_fail": 0, "fail_ttl": QUOTA_FAIL_TTL}
DATADIR = os.path.join(BASE, "data")
QPROBE_FILE = os.path.join(DATADIR, "quota_probe_cache.json")

# 0.8.11：额度兜底源。
# 上游 2026-12 起不再在响应流里回传 usage.quota，于是 sweep 探回来全是「流里没有 quota」，
# /relay_state.quotas 也是空的 —— 主动轮换的判据彻底断供。
# 面板刷余额走的是官方 meter/get-user-resource，结果落在 credit-live-cache.json，
# 里面有每个号 segments 的 remaining/total，用它反算「已用百分比」与内部分 quotas 同口径：
# 0=一点没用，100=全用完。零上游请求、零 token，而且面板每轮刷新都会更新它。
CREDIT_CACHE_FILE = os.path.join(DATADIR, "credit-live-cache.json")
QUOTA_CREDIT_TTL = 600          # 余额缓存多久内仍可用来判额度（秒），0=不看新旧


def _credit_reset_text(nearest_ms):
    """毫秒时间戳 → "12-31 23:59"；拿不到就空串（沿用 quotas 的文案口径）。"""
    try:
        ts = int(nearest_ms) / 1000.0
        if ts <= 0:
            return ""
        return time.strftime("%m-%d %H:%M", time.localtime(ts))
    except Exception:
        return ""


def _credit_cache_quota(cfg, uid, stale_since=0):
    """从 data/credit-live-cache.json 反算当前号「已用额度百分比」。

    返回 (used_pct|None, "", reset_human)，与 current_quota 的返回形态一致。
    下面三种情况一律返回 (None, "", "")，让调用方维持「额度未知 → 不主动换」：
      · 拿不到 uid / 文件读不出来 / 缓存里没有这个号
      · 数据比 config 的 quota_credit_fallback_ttl 还旧
      · 数据时间点早于本轮换号的 stale_since（换了号还没刷过的新读数不能用旧号数字判死刑）
    """
    if not uid:
        return None, "", ""
    try:
        with open(CREDIT_CACHE_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return None, "", ""
    ent = raw.get(uid) if isinstance(raw, dict) else None
    if not isinstance(ent, dict):
        return None, "", ""
    try:
        ttl = float((cfg or {}).get("quota_credit_fallback_ttl") or QUOTA_CREDIT_TTL)
    except Exception:
        ttl = QUOTA_CREDIT_TTL
    try:
        at = float(ent.get("at") or 0)
    except Exception:
        at = 0.0
    if ttl > 0 and at and (time.time() - at) > ttl:
        return None, "", ""
    if at and stale_since and at <= float(stale_since):
        return None, "", ""
    reset = _credit_reset_text(ent.get("nearestExpiry") or 0)
    if ent.get("unlimited"):
        return 0.0, "", reset
    segs = ent.get("segments")
    rem = 0.0
    tot = 0.0
    if isinstance(segs, list):
        for s in segs:
            if not isinstance(s, dict):
                continue
            try:
                t = float(s.get("total") or 0)
                r = float(s.get("remaining") or 0)
            except Exception:
                continue
            if t > 0:
                tot += t
                rem += max(0.0, min(r, t))
    if tot <= 0:
        return None, "", reset
    used = (1.0 - rem / tot) * 100.0
    return round(max(0.0, min(100.0, used)), 1), "", reset


def _qprobe_load():
    try:
        with open(QPROBE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _qprobe_save(d):
    try:
        os.makedirs(DATADIR, exist_ok=True)
        tmp = QPROBE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, QPROBE_FILE)
    except Exception as e:
        log("写额度探测缓存失败: %s" % e)


def _qreset_ts(txt):
    """把 "11-15 02:28" / "2026-11-15 02:28:39" 解析成本地时间戳，失败返回 None。"""
    s = str(txt or "").strip()
    if not s:
        return None
    cands = [s]
    if len(s) <= 11 and ":" in s:          # 无年份，补当前年
        cands.append("%d-%s" % (time.localtime().tm_year, s))
    for c in cands:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return time.mktime(time.strptime(c, fmt))
            except Exception:
                continue
    return None


def _qcache_live(hit, now=None, ttl=PROBE_TTL):
    """缓存里的额度还能不能代表当下：既没过 PROBE_TTL，也没跨过它自己声明的重置时刻。

    撞墙那一刻写进去的 100% 会一直躺在缓存里，一旦它声明的 reset 时间过了，额度其实
    早就回来了；只认 TTL 的话，面板和挑号逻辑会在这段时间里继续把好号当满额。
    """
    if not isinstance(hit, dict):
        return False
    now = now or time.time()
    try:
        if now - int(hit.get("at") or 0) > ttl:
            return False
    except Exception:
        return False
    rst = _qreset_ts(hit.get("reset_at") or hit.get("reset"))
    if rst and rst <= now:
        return False
    return True


def _qfail_recent(hit, now=None, fail_ttl=QUOTA_FAIL_TTL):
    """这条缓存是不是「最近刚探过、但探不到」的失败记录。
    失败条目 percent=None + failed=True，只受 quota_fail_ttl 管；用来给巡检做节流，
    别让同一批探不到的号每次都被白探一遍。
    """
    if not isinstance(hit, dict) or hit.get("percent") is not None:
        return False
    if not (hit.get("failed") or hit.get("note")):
        return False
    now = now or time.time()
    try:
        return (now - int(hit.get("at") or 0)) <= fail_ttl
    except Exception:
        return False


def probe_note_alive(note, pct=None):
    """这次探测的结论能不能证明「号是活的」：真打进去、真出流、没撞 429/6004、没鉴权报错。

    0.8.7 之后上游 SSE 基本不再吐 usage.quota，探针经常只拿到 note="流里没有 quota"、
    percent=None —— 这在旧口径里被当成「失败」，其实那是最健康的信号：请求真的发出去了、
    流真的回来了、没有被额度墙拦住。台账自愈就靠它，不再傻等 percent 出现。
    """
    if pct is not None:
        try:
            return float(pct) < 99.5
        except Exception:
            return False
    n = str(note or "")
    if not n:
        return False
    if "429" in n or "6004" in n or "已满" in n:
        return False
    if n.startswith("取凭证失败") or n == "取不到凭证" or n == "参数缺失":
        return False
    if n.startswith("探测异常") or n.startswith("无缓存") or n.startswith("缓存"):
        return False
    if n.startswith("上游错误"):
        low = n.lower()
        return not ("401" in n or "403" in n or "invalid" in low or "unauthor" in low)
    if n.startswith("HTTP "):
        return False        # 401/403/5xx 一律不算健康，宁可不写
    return n.startswith("流里没有 quota") or n == "流式探测"


def probe_quota(cfg, uid, model, ttl=PROBE_TTL, dry=False):
    """探测某个账号在某模型上的已用额度百分比。返回 (pct|None, reset_str, note)。

    pct=100.0 且 note 含 6004 表示该号已经撞墙——这本身就是最可靠的"满额"证据。
    dry=True 只读缓存不发请求。
    """
    if not uid or not model:
        return None, "", "参数缺失"
    cache = _qprobe_load()
    key = "%s|%s" % (uid, model)
    hit = cache.get(key)
    now = int(time.time())
    fail_ttl = int(cfg.get("quota_fail_ttl") or QUOTA_FAIL_TTL)
    # 0.7.3：失败条目单独按 quota_fail_ttl 节流，先于成功缓存 TTL 判断，
    # 免得"当前号 3600s 成功 TTL"把失败节流口径放大成 1 小时。
    if isinstance(hit, dict) and _qfail_recent(hit, now, fail_ttl):
        return None, "", "缓存(上次探不到，%d 秒内不重探)" % fail_ttl
    if isinstance(hit, dict) and now - int(hit.get("at") or 0) <= ttl:
        return hit.get("percent"), hit.get("reset_at") or "", "缓存"
    if dry:
        return None, "", "无缓存(dry)"

    def _fail(note):
        """0.7.3：失败也落盘打时间戳，fail_ttl 内不再重探这个号。
        之前失败直接 return，什么也不写，于是每次巡检都把同一批探不到的号重探一遍，白烧请求。
        成功缓存和满额缓存仍由下方正常分支写入。
        """
        prev = hit if isinstance(hit, dict) else {}
        cache[key] = {"percent": None, "reset_at": "", "at": now, "note": note,
                      "failed": True,
                      # 0.9.4：把「这次探测到底证明没证明号还活着」单独记下来。
                      # 面板判定 limited 号要不要翻成「可用」就靠这一位，
                      # 否则 percent 永远是 None，好号会被永久钉在「待复测」。
                      "alive": probe_note_alive(note, None),
                      "last_percent": prev.get("last_percent", prev.get("percent"))}
        _qprobe_save(cache)
        log("探测额度 %s @%s 探不到（%s）—— %d 秒内不再重探这个号"
            % (uid[:12], model, note, fail_ttl))
        return None, "", note

    token = ""
    try:
        r = WM.ensure_fresh_token(uid)
        if isinstance(r, (tuple, list)):
            for x in r:
                if isinstance(x, str) and len(x) > 100:
                    token = x
                    break
        elif isinstance(r, str):
            token = r
    except Exception as e:
        return _fail("取凭证失败: %s" % str(e)[:80])
    if not token or len(token) < 100:
        return _fail("取不到凭证")

    host = (cfg.get("api_host") or "https://www.workbuddy.cn").rstrip("/")
    # 上游只吃流式：非流式会被 400 11101「Non-stream chat request is currently not supported」
    # 顶回来 —— 之前面板一直显示不出额度就是因为这个，探测一个号都没成过。
    body = json.dumps({"model": model,
                       "messages": [{"role": "user", "content": "hi"}],
                       "max_tokens": 1, "stream": True},
                      ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        host + "/v2/chat/completions", data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + token,
                 "User-Agent": "Mozilla/5.0 workmom-guard",
                 "Accept": "text/event-stream",
                 "Accept-Encoding": "identity"})
    pct, reset_at, note = None, "", ""
    try:
        with _OPENER.open(req, timeout=40) as resp:
            quota_hit, err_obj, lines = None, None, 0
            for raw_line in resp:
                lines += 1
                if lines > 5000:      # max_tokens=1，正常几行就完，防呆上限
                    break
                line = raw_line.strip()
                if not line.startswith(b"data:"):
                    continue
                payload = line[5:].strip()
                if not payload:
                    continue
                if payload == b"[DONE]":
                    break
                try:
                    obj = json.loads(payload.decode("utf-8", "replace"))
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("error"):
                    err_obj = obj.get("error")
                q = (obj.get("usage") or {}).get("quota")
                if isinstance(q, dict) and q.get("percent") is not None:
                    quota_hit = q
        if quota_hit:
            pct = float(quota_hit["percent"])
            ra = str(quota_hit.get("reset_at") or "")
            reset_at = (time.strftime("%m-%d %H:%M", time.localtime(int(ra)))
                        if ra.isdigit() else ra)
            note = "流式探测"
        elif err_obj:
            code = str((err_obj or {}).get("code") or "")
            if code in ("6004", "429"):
                pct, note = 100.0, "429/6004 已满"
            else:
                note = "上游错误 %s: %s" % (code or "-",
                                          str((err_obj or {}).get("message") or "")[:70])
        else:
            note = "流里没有 quota"
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            raw = ""
        if e.code == 429 or "6004" in raw:
            pct, reset_at, note = 100.0, "", "429/6004 已满"
            m = re.search(r'"?reset[^"]*"?\s*[:=]\s*"?([^",}]+)', raw)
            if m:
                reset_at = m.group(1)[:40]
        else:
            note = "HTTP %s: %s" % (e.code, raw[:80])
    except Exception as e:
        note = "探测异常: %s" % str(e)[:80]

    if pct is not None or note in ("429/6004 已满",):
        cache[key] = {"percent": pct, "reset_at": reset_at,
                      "at": now, "note": note,
                      "alive": probe_note_alive(note, pct)}
        _qprobe_save(cache)
        log("探测额度 %s @%s = %s（%s）" % (uid[:12], model,
                                          "满" if pct == 100.0 else "%s%%" % pct if pct is not None else "?",
                                          note))
    else:
        # 流里没有 quota / HTTP 报错等：走失败落盘 + 节流
        return _fail(note)
    return pct, reset_at, note


# ---------------------------------------------------------------- 限流台账自愈
# 0.9.4（B 方案·治本）：台账只在「真实转发路径」回写 —— server.py 的 _note_ok()
# 要等一次真请求成功才写 ok。非当前号（比如 12-05 之后的 raymond-B）根本没有流量经过，
# 那条 429 就一直挂到今天，面板永远显示「待复测」。
# 这里让守护定期「真探一次」这种滞留号：探得出流（哪怕上游不吐 usage.quota）就把台账
# 翻成 ok；探到 429/6004 就把 clear_at 换成上游新给的重置时刻，继续如实显示限流。
LEDGER_FILE = os.path.join(BASE, "rate_limit_ledger.json")
_LEDGER_LOCK = threading.Lock()
_HEALING = False


def _ledger_read():
    with _LEDGER_LOCK:
        try:
            with open(LEDGER_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}


def _ledger_write(uid, status, clear_at=0, clear_text="", note="", source="guard-heal"):
    """只动这一个 uid 的状态位，其它号原样保留（原子替换，避免面板读到半个文件）。"""
    if not uid:
        return False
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
        rec.update({"status": status, "clear_at": int(clear_at or 0),
                    "clear_text": clear_text or "",
                    "checked_at": int(time.time()), "source": source})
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
            return True
        except Exception as e:
            log("!! 写限流台账失败: %s" % e)
            return False


def _heal_targets(cur_uid=""):
    """挑出「台账写着 limited、但它记的重置时刻早就过了」的号 —— 这些才是假滞留。

    当前登录号也照样算滞留（它可能压根没在跑真实请求，relay 也就没机会回写 ok），
    只是排到最后再探，先把别的号收拾干净。
    """
    now = time.time()
    led = _ledger_read()
    out = []
    for uid, rec in led.items():
        if not isinstance(rec, dict) or rec.get("status") != "limited":
            continue
        try:
            ca = int(rec.get("clear_at") or 0)
        except Exception:
            ca = 0
        if ca and ca > now:
            continue          # 还没到它自己声明的重置时刻，不算滞留，老实显示限流中
        out.append((uid, ca, rec.get("name") or "", bool(cur_uid) and uid == cur_uid))
    out.sort(key=lambda x: x[3])      # 当前号排最后
    return out


def heal_ledger_once(cfg, st=None, model=None, dry=False, max_probe=None):
    """把「重置时刻已过、但台账还挂着 limited」的号真探一遍，并按探测结论回写台账。

    返回 {"targets":n, "scanned":n, "healed":[uid], "still":[uid], "skipped":[str]}
    """
    global _HEALING
    out = {"targets": 0, "scanned": 0, "healed": [], "still": [], "skipped": []}
    if _HEALING:
        out["skipped"].append("上一轮自愈还没跑完")
        return out
    _HEALING = True
    try:
        cur_uid = ""
        try:
            if st:
                cur_uid = st.get("current_uid") or ""
            if not cur_uid and WM:
                cur_uid = WM.current_uid() or ""
        except Exception:
            cur_uid = ""
        model = model or _active_model(cfg.get("probe_model") or "kimi-k3.1-pro")
        targets = _heal_targets(cur_uid)
        out["targets"] = len(targets)
        if not targets:
            return out
        if max_probe is None:
            try:
                max_probe = int(cfg.get("ledger_heal_max_probe") or 3)
            except Exception:
                max_probe = 3
        try:
            gap = float(cfg.get("ledger_heal_gap") or 3)
        except Exception:
            gap = 3.0
        log("限流台账自愈：%d 个号「重置时刻已过但仍挂 limited」，本轮最多探 %d 个（模型 %s）"
            % (len(targets), max_probe, model))
        # 自愈要的是「此刻」的结论，不吃上次失败节流（quota_fail_ttl），否则刚探失败过的号
        # 半小时内都会被 probe_quota 直接顶回来，等于没探。
        pcfg = dict(cfg)
        pcfg["quota_fail_ttl"] = 0
        first = True
        for uid, ca, name, is_cur in targets:
            if out["scanned"] >= max_probe:
                out["skipped"].append("%s(本轮配额用完)" % uid[:8])
                continue
            if dry:
                out["skipped"].append("%s(dry)" % uid[:8])
                continue
            if gap > 0 and not first:
                time.sleep(gap)
            first = False
            out["scanned"] += 1
            try:
                pct, rst, note = probe_quota(pcfg, uid, model, ttl=0)
            except Exception as e:
                out["still"].append(uid)
                log("台账自愈：%s(%s) 探测异常 %s: %s"
                    % (uid[:12], name or "-", type(e).__name__, str(e)[:100]))
                continue
            if probe_note_alive(note, pct):
                _ledger_write(uid, "ok")
                out["healed"].append(uid)
                log("台账自愈：%s(%s) 上半月的滞留记录早过期，真实探测出流正常（%s）→ 台账翻回可用"
                    % (uid[:12], name or "-", note or ("pct=%s" % pct)))
            else:
                new_ca, new_txt = 0, ""
                ts = _qreset_ts(rst)
                if ts:
                    new_ca = int(ts)
                    new_txt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
                _ledger_write(uid, "limited", new_ca, new_txt,
                              note="复测：仍不可用（%s）" % (note or "-"))
                out["still"].append(uid)
                log("台账自愈：%s(%s) 复测仍不可用（%s）→ 保留限流标记%s"
                    % (uid[:12], name or "-", note or "-",
                       "，重置 %s" % new_txt if new_txt else ""))
        log("台账自愈完成：扫到 %d 个滞留号，探了 %d 个，翻回可用 %d 个，仍不可用 %d 个"
            % (out["targets"], out["scanned"], len(out["healed"]), len(out["still"])))
        return out
    finally:
        _HEALING = False


_SWEEPING = False
_MCHECKING = False
# 0.7.2：额度巡检改为「启动跑一次 + 手动开关」。
# _SWEEP_DONE 只在本进程内记一次：启动首轮判断完立刻置 True，
# 之后是否再自动巡检完全由 config.json 的 quota_sweep_auto 决定。
_SWEEP_DONE = False


def model_check_once(cfg, allow_switch=True, reason="guard"):
    """探一次「模型还活着没」。

    这次 hy4-free 被上游下线的教训：面板把 current_model.json 钉死在一个已经不存在的模型上，
    反代照旧拿它当入口，请求一律 400/11102，谁都不知道到底怎么了。
    所以守护每隔一段（以及每次启动）就探一次；当前模型确认下线 → 自动回退到 default_model
    或降级链里第一个还活着的模型，并把告警写进日志与 data/model_health.json。
    """
    out = {"ok": False, "current": "", "current_alive": None, "switched_to": "", "results": []}
    try:
        out = WM.refresh_model_health(allow_switch=bool(allow_switch), reason=reason) or out
    except Exception as e:
        log("模型自检异常: %s: %s" % (type(e).__name__, e))
        return out
    cur = out.get("current") or ""
    alive = out.get("current_alive")
    sw = out.get("switched_to") or ""
    dead = [x.get("model") for x in (out.get("results") or []) if x.get("alive") is False]
    if alive is False:
        log("!! 当前模型 %s 已被上游下线（%s），%s" %
            (cur, (out.get("current_msg") or out.get("current_code") or "11102")[:80],
             ("已自动回退到 %s" % sw) if sw else
             ("本次只探不切（--no-switch）" if not allow_switch else "没有可用替代，需人工处理")))
    else:
        log("模型自检：当前 %s %s%s" %
            (cur, {True: "存活", None: "状态未知"}.get(alive, "?"),
             ("；已下线 %s" % "、".join([d for d in dead if d]) if dead else "")))
    return out


def _probe_hard_fail(note):
    """判断探额度失败是不是「模型/上游这条链坏了」，坏了才值得换下一个便宜模型重试。

    探不到 quota（流里没有 usage）属于业务事实，换模型也一样的，别浪费请求；
    429 / 5xx / 限流 / 模型不可用才是链的问题。
    """
    s = str(note or "").lower()
    if not s:
        return False
    keys = ("http 429", "http 5", "http 502", "http 503", "http 504", "rate limit",
            "too many", "限流", "频率", "model not", "模型不存在", "模型不可用",
            "invalid model", "overload", "并发")
    return any(k in s for k in keys)


def sweep_quotas(cfg, rs=None, force=False, hard=False):
    """把队列里每个号在当前模型上的额度都探一遍，落进 data/quota_probe_cache.json。

    面板靠它显示「哪个号额度已经耗尽」——只靠反代实测的话，没被请求过的号永远是空白。
    只探缓存过期（> PROBE_TTL）的号，且每个号就 1 个 token 的请求，烧不了多少。

    0.7.1 防再犯：默认不拿当前登录账号当探针（quota_skip_current=true）。当前账号正在
    跑业务，额外往它身上打额度探针最容易把会话打成风控；它排到最后，且缓存有效期放宽到
    quota_current_probe_ttl（默认 3600s）。备份号全探完再考虑它。

    0.7.2：force=True 时无视缓存 TTL（面板「立即巡检额度」/ CLI --sweep 用），
    但仅限用户手动触发——自动路径一律走缓存，别把 TTL 逻辑废掉。
    """
    # 0.8.7：探针默认停用（见 DEFAULTS 说明），只有手动硬探才绕过去
    if cfg.get("quota_probe_enabled") is not True and not hard:
        _LAST_SWEEP_STAT["probed"] = 0
        _LAST_SWEEP_STAT["probe_disabled"] = True
        return 0
    _LAST_SWEEP_STAT["probe_disabled"] = False
    rs = rs if rs is not None else relay_state(cfg)
    live_model = (rs or {}).get("model") or _active_model(cfg.get("default_model") or "")
    # 0.7.4 省钱：巡检只为了拿回一个 usage.quota，1 个 token 的请求没必要挂在当前最贵的
    # 对话模型（kimi-k3.1-pro）上烧钱。这里改走便宜链路 quota_probe_model → cheap_model_chain，
    # 当前号实际在用的模型（live_model）保持不动。
    chain = [m for m in (WM.cheap_chain("probe") or []) if m]
    model = chain[0] if chain else (WM.cheap_model("probe") or live_model)
    if not model:
        return 0
    if live_model and model != live_model:
        log("额度巡检模型：%s（省钱口径；当前对话模型 %s 不动）" % (model, live_model))
    q = list(cfg.get("queue") or _load_queue(cfg))
    try:
        cur = WM.current_uid()
    except Exception:
        cur = ""
    skip_cur = cfg.get("quota_skip_current", True) is not False
    cur_ttl = int(cfg.get("quota_current_probe_ttl") or 3600)
    try:
        gap = max(0.0, float(cfg.get("probe_gap_ms") if cfg.get("probe_gap_ms") is not None else 400) / 1000.0)
    except Exception:
        gap = 0.4
    if cur and skip_cur:
        q = [u for u in q if u != cur] + [u for u in q if u == cur]
    cache = _qprobe_load()
    now = int(time.time())
    fail_ttl = int(cfg.get("quota_fail_ttl") or QUOTA_FAIL_TTL)
    n = 0
    first = True
    skipped_fail = 0
    for uid in q:
        key = "%s|%s" % (uid, model)
        hit = cache.get(key)
        ttl = cur_ttl if (cur and uid == cur) else PROBE_TTL
        # 0.7.3 失败节流：上次真探过但探不到（流里没有 quota / 取不到凭证 / 上游报错）的号，
        # fail_ttl 内直接跳过，force 也照跳。force 只表示"无视成功缓存 TTL"，
        # 想硬探用 hard=True（面板「强制重探额度」/ CLI --sweep --hard）。
        if not hard and _qfail_recent(hit, now, fail_ttl):
            skipped_fail += 1
            continue
        if not force and not hard and _qcache_live(hit, now, ttl):
            continue
        if gap > 0 and not first:
            time.sleep(gap)
        first = False
        pct, rst, note = probe_quota(cfg, uid, model)
        # 0.7.5：首选便宜模型被限流 / 5xx / 模型下线时，自动换链上下一个再探一次。
        if pct is None and _probe_hard_fail(note) and len(chain) > 1:
            for alt in chain[1:]:
                pct2, rst2, note2 = probe_quota(cfg, uid, alt)
                if pct2 is not None or not _probe_hard_fail(note2):
                    log("额度巡检降级：%s → %s（原报错 %s）" % (model, alt, note))
                    model = alt
                    pct, rst, note = pct2, rst2, note2
                    break
        n += 1
        if pct is not None and pct >= 99.5:
            log("额度巡检：号 %s 已耗尽（%.0f%%%s）—— 面板会标红" %
                (uid[:12], pct, ("，" + rst + " 重置") if rst else ""))
        elif pct is None:
            log("额度巡检：号 %s 探不到（%s）" % (uid[:12], note))
    if n:
        log("额度巡检完成：本轮探了 %d 个号（模型 %s）" % (n, model))
    if skipped_fail:
        log("额度巡检节流：%d 个号上次探不到，%d 秒内不重探（硬探：--sweep --hard）"
            % (skipped_fail, fail_ttl))
    _LAST_SWEEP_STAT["probed"] = n
    _LAST_SWEEP_STAT["skipped_fail"] = skipped_fail
    _LAST_SWEEP_STAT["fail_ttl"] = fail_ttl
    return n


def _credit_expiry_map():
    """读本地积分缓存（data/credit-live-cache.json），拿每个号的「最近到期时间」。

    0.6.0：这是外部切号服务 credit-rotation 的移植点。积分是**会过期**的资源，
    挑号只看额度不看到期，等于把快到期的分放着烂掉、去烧有效期长的分。
    这里只读面板已经刷好的本地缓存，零上游请求、零 token。

    返回 {uid: 最近到期毫秒时间戳}；0 / 缺失表示到期未知或不限量。
    """
    try:
        with open(os.path.join(BASE, "data", "credit-live-cache.json"), encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    out = {}
    if not isinstance(raw, dict):
        return out
    for uid, ent in raw.items():
        if not isinstance(ent, dict):
            continue
        ne = 0
        try:
            ne = int(ent.get("nearestExpiry") or 0)
        except Exception:
            ne = 0
        if not ne and isinstance(ent.get("segments"), list):
            vals = []
            for s in ent["segments"]:
                if not isinstance(s, dict):
                    continue
                try:
                    v = int(s.get("expiresAt") or 0)
                except Exception:
                    v = 0
                if v > 0:
                    vals.append(v)
            if vals:
                ne = min(vals)
        out[uid] = ne
    return out


def _queue_quota_rank(cfg, model, cur=""):
    """把队列里的候选号按「额度从低到高」排好：已知干净的排前面、额度未知的居中、满额的最后。

    只读 quota_probe_cache.json（后台巡检线程负责刷新缓存），不在此处发上游请求，
    所以全队列扫描的成本只是一次文件读。
    """
    q = list(cfg.get("queue") or _load_queue(cfg) or [])
    cache = _qprobe_load() or {}
    now = int(time.time())
    tm = model or ""
    known, unknown, full = [], [], []
    # 0.6.0：到期优先（外部切号服务 credit-rotation 移植）。额度档内先烧快到期的分。
    exp = _credit_expiry_map() if cfg.get("credit_expiry_first", True) else {}
    FAR = 4102416000000          # 2100-01-01：到期未知 / 不限量一律当最远，排最后

    def _exp_key(uid):
        try:
            v = int(exp.get(uid) or 0)
        except Exception:
            v = 0
        return v if v > 0 else FAR
    for idx, uid in enumerate(q):
        if not uid or uid == cur:
            continue
        hit = cache.get("%s|%s" % (uid, tm)) if tm else None
        pct = None
        if _qcache_live(hit, now):
            try:
                pct = float(hit.get("percent"))
            except Exception:
                pct = 100.0 if hit.get("exhausted") else None
        item = (idx, uid, pct)
        if pct is None:
            unknown.append(item)
        elif pct >= 99.5:
            full.append(item)
        else:
            known.append(item)
    known.sort(key=lambda x: (x[2], _exp_key(x[1]), x[0]))
    full.sort(key=lambda x: (x[2], _exp_key(x[1]), x[0]))
    unknown.sort(key=lambda x: (_exp_key(x[1]), x[0]))
    ordered = known + unknown + full
    out = []
    for _i, uid, pct in ordered:
        note = "缓存" if pct is not None else "无缓存"
        v = _exp_key(uid)
        if exp and v < FAR:
            note += " · %.1f天到期" % ((v / 1000.0 - time.time()) / 86400.0)
        out.append((uid, pct, note))
    return out


def _all_quota_low(cfg, rs, th, st):
    """判断队列里是不是已经没有比阈值更干净的号了（扫全队列，不再只看前 3 个）。

    返回 True = 没有更干净的号，别切（切了也是撞墙，还会把 6004 引出来、把别的号也染上冷却）。
    返回 False = 有干净号（或全部未知），可以切。
    探测不到的号按"未知"处理，当作可以切——交给 6004 兜底，总比一动不动强。
    """
    model = (rs or {}).get("model") or st.get("model") or ""
    cur = (rs or {}).get("uid") or st.get("current_uid") or ""
    rank = _queue_quota_rank(cfg, model, cur)
    if not rank:
        log("队列里没有别的候选号（共 %d 个），保持当前号" % len(cfg.get("queue") or []))
        return True

    unknown = []
    for uid, pct, note in rank:
        if pct is None:
            unknown.append(uid)
            continue
        if pct < th:
            log("候选号 %s 额度 %.1f%% < 阈值 %.0f%%（全队列 %d 个候选已扫完），可以切"
                % (uid[:12], pct, th, len(rank)))
            return False

    known = [(u, pct) for u, pct, _n in rank if pct is not None]
    if known:
        bu, bp = min(known, key=lambda x: x[1])
        log("全队列 %d 个候选都扫过：最干净的 %s 也有 %.1f%%（>= 阈值 %.0f%%），当前号先扛着"
            % (len(rank), bu[:12], bp, th))
    if unknown:
        log("另有 %d 个候选号额度未知（缓存未覆盖：%s），允许切过去交给 6004 兜底"
            % (len(unknown), ",".join(u[:8] for u in unknown[:4])))
        return False
    return True


def sync_current_uid(cfg, st):
    """从反代 /relay_state 或 auth 文件同步当前账号，避免切号目标算错。"""
    rs = relay_state(cfg)
    if rs and rs.get("uid"):
        if st.get("current_uid") != rs["uid"]:
            log("同步当前账号: %s" % rs["uid"])
        st["current_uid"] = rs["uid"]
        return st
    return st


# ---------------------------------------------------------------- 主循环
def do_status(cfg, st):
    rs = relay_state(cfg)
    hl = relay_health(cfg)
    print("=" * 60)
    print("反代 /health  :", "OK" if hl else "不可达")
    if hl:
        print("   cdp        :", hl.get("cdp"))
        print("   默认模型    :", hl.get("default_model"))
    print("反代 /state   :", "OK" if rs else "不可达（反代未更新到带状态的版本？）")
    if rs:
        print("   当前 uid    :", rs.get("uid"))
        print("   最近成功    :", time.strftime("%m-%d %H:%M:%S", time.localtime(rs["last_ok_at"]))
              if rs.get("last_ok_at") else "-")
        print("   pro 6004 次数:", rs.get("pro_6004_count"),
              "最近:", time.strftime("%m-%d %H:%M:%S", time.localtime(rs["last_pro_6004_at"]))
              if rs.get("last_pro_6004_at") else "-")
        le = rs.get("last_error")
        if le:
            print("   最近错误    :", le.get("model"), "status=", le.get("status"),
                  "6004=", le.get("code6004"))
            print("                 ", (le.get("body") or le.get("detail") or "")[:160])
        # 额度视图：当前号的百分比来自反代顺手记的 quota；其他号来自探测缓存（可能没有）
        th = float(cfg.get("quota_switch_percent") or 0)
        pct, qmodel, qreset = current_quota(cfg, rs)
        print("额度阈值      :", ("%.0f%%（超过就主动换号）" % th) if th > 0 else "已关闭")
        if pct is None:
            print("   当前号额度  : 未知（本进程还没发过带 quota 的请求）")
        else:
            flag = "  ← 已超阈值" if th > 0 and pct >= th else ""
            print("   当前号额度  : %s 已用 %.1f%%%s%s" % (
                qmodel or "-", pct, ("，%s 重置" % qreset) if qreset else "", flag))
        cache = _qprobe_load()
        cur_uid = rs.get("uid") if rs else st.get("current_uid")
        mine = {k: v for k, v in cache.items() if not k.startswith("%s|" % (cur_uid or "@@"))}
        if mine:
            print("   其他号探测  :")
            now = int(time.time())
            for k, v in list(mine.items())[:8]:
                uid, _, mid = k.partition("|")
                age = int(now - int(v.get("at") or 0))
                print("      %-14s %-18s %s%%   %ds前  %s" % (
                    uid[:12], mid, v.get("percent"), age, v.get("note") or ""))
    print("守护状态      :", STATE_FILE)
    print("   当前记录账号:", st.get("current_uid") or "-")
    print("   上次切号    :", time.strftime("%m-%d %H:%M:%S", time.localtime(st["last_switch_at"]))
          if st.get("last_switch_at") else "-")
    print("   退避到      :", time.strftime("%m-%d %H:%M:%S", time.localtime(st["backoff_until"]))
          if st.get("backoff_until") else "-")
    print("=" * 60)


def do_quota_check(cfg, st, probe=False):
    """零副作用自检：把 B 规则（额度阈值主动换号）的每个判断环节打印出来，绝不切号。"""
    rs = relay_state(cfg)
    print("=" * 60)
    print("【B 规则自检】额度阈值主动换号 —— 只判断，不执行")
    if not rs:
        print("反代 /relay_state 不可达，无法判断")
        return 1
    try:
        th = float(cfg.get("quota_switch_percent") or 0)
    except Exception:
        th = 0.0
    try:
        min_gap = float(cfg.get("quota_switch_min_secs") or 900)
    except Exception:
        min_gap = 900.0
    print("1) 阈值        :", ("%.0f%%" % th) if th > 0 else "已关闭（quota_switch_percent=0）")
    print("   换号最小间隔:", "%.0fs" % min_gap)
    pct, qmodel, qreset = current_quota(cfg, rs, st.get("quota_stale_since") or 0)
    print("2) 当前号      :", (rs.get("uid") or "?")[:12], "| 模型:", qmodel or rs.get("model") or "?")
    print("   已用额度    :", ("%.1f%%（%s 重置）" % (pct, qreset or "-")) if pct is not None else "未知")
    if th <= 0:
        print("→ 结论：阈值功能关闭，永不主动换号（仍保留 6004 兜底切号）")
        return 0
    if pct is None:
        print("→ 结论：额度未知，不主动换号（等反代下一次成功请求把 quota 记下来）")
        return 0
    if pct < th:
        print("→ 结论：额度 %.1f%% < 阈值 %.0f%%，保持当前号" % (pct, th))
        return 0
    print("3) 已达阈值，逐项检查是否允许切换：")
    last_at = st.get("last_quota_switch_at") or 0
    since = (time.time() - last_at) if last_at else 10 ** 9
    print("   距上次额度换号: %s（需 %.0fs）%s" % (
        "从未换过" if not last_at else "%.0fs" % since, min_gap,
        "✓" if since >= min_gap else "✗ 冷却中"))
    backoff_ok = time.time() > (st.get("backoff_until") or 0)
    left = int((st.get("backoff_until") or 0) - time.time())
    print("   整队退避期    : %s" % ("无 ✓" if backoff_ok else "剩 %ds ✗" % left))
    if probe:
        low = _all_quota_low(cfg, rs, th, st)
        print("   队列是否有更干净号:", "无（全队列已扫）✗" if low else "有 ✓")
    else:
        low = None
        cache = _qprobe_load()
        print("   队列探测      : 未开启（加 --probe 用缓存扫全队列额度；缓存未命中的号会各消耗 1 token 真探测）")
        for k, v in list(cache.items())[:5]:
            print("      %s → %s%%  %ds前" % (k.replace("|", " | "), v.get("percent"),
                                            int(time.time() - int(v.get("at") or 0))))
    if since < min_gap:
        print("→ 结论：冷却中，暂不换号")
    elif not backoff_ok:
        print("→ 结论：整队退避中，暂不换号")
    elif low:
        print("→ 结论：别的号也不干净，不换（避免原地打转），等 6004 兜底")
    else:
        print("→ 结论：条件全部满足，下一轮轮询会主动换到下一个干净号")
    return 0


def main():
    cfg = load_cfg()
    args = sys.argv[1:]
    st = load_state()
    st = sync_current_uid(cfg, st)
    save_state(st)

    if "--status" in args:
        do_status(cfg, st)
        return 0

    if "--quota-check" in args:
        return do_quota_check(cfg, st, probe="--probe" in args)

    dry = "--dry-run" in args

    if "--next" in args:
        log("手动切下一个账号（reason=manual）")
        ok = switch_next(cfg, st, reason="manual", dry=dry)
        return 0 if ok else 1

    # 手动模型自检：python workmom_guard.py --model-check
    # 加 --no-switch 则只探不切（只看结论）。面板的「模型体检」按钮走的是同一套逻辑。
    if "--model-check" in args:
        log("手动模型自检（reason=cli%s）" % ("，只探不切" if "--no-switch" in args else ""))
        r = model_check_once(cfg, allow_switch="--no-switch" not in args,
                             reason="cli" + ("-probe-only" if "--no-switch" in args else ""))
        print("当前模型: %s" % (r.get("current") or "?"))
        print("存活判定: %s" % {True: "存活", False: "已下线", None: "未知"}.get(r.get("current_alive"), "?"))
        if r.get("switched_to"):
            print("已自动回退到: %s" % r["switched_to"])
        for x in (r.get("results") or []):
            print("  - %-24s %s %dms" % (x.get("model") or "?",
                                         {True: "存活", False: "已下线", None: "未知"}.get(x.get("alive"), "?"),
                                         int(x.get("ms") or 0)))
        return 0 if r.get("current_alive") is not False else 2

    # 手动额度巡检：python workmom_guard.py --sweep [--no-force] [--hard]
    # 面板「立即巡检额度」按钮走这里。默认 force（无视成功缓存 TTL，真探一遍），
    # 加 --no-force 只补缓存过期的号；加 --hard 连"上次探不到"的失败节流一起无视。
    # 守护进程在跑也能单独执行（不抢锁）。
    if "--sweep" in args:
        force = "--no-force" not in args
        hard = "--hard" in args
        log("手动额度巡检（%s%s）" % ("强制全探" if force else "只补过期",
                                    "·无视失败节流" if hard else ""))
        n = sweep_quotas(cfg, None, force=force, hard=hard)
        st["last_sweep_at"] = time.time()
        save_state(st)
        print("本轮探了 %d 个号" % n)
        if _LAST_SWEEP_STAT.get("skipped_fail"):
            print("节流跳过 %d 个号（上次探不到，%d 秒内不重探；要硬探加 --hard）"
                  % (_LAST_SWEEP_STAT["skipped_fail"], _LAST_SWEEP_STAT.get("fail_ttl") or QUOTA_FAIL_TTL))
        return 0

    # 手动台账自愈：python workmom_guard.py --heal-ledger [--dry-run]
    # 专门清「重置时刻已过、但台账还挂着 limited」的假滞留（面板显示「待复测」那种）。
    # 有真实探测做依据才写，探不通就保留原状，不会把真限流的号洗白。
    if "--heal-ledger" in args:
        log("手动限流台账自愈（%s）" % ("演练，不发请求" if dry else "真探一遍"))
        r = heal_ledger_once(cfg, st, dry=dry)
        print("滞留号 %d 个，探了 %d 个，翻回可用 %d 个，仍不可用 %d 个"
              % (r["targets"], r["scanned"], len(r["healed"]), len(r["still"])))
        for u in r["healed"]:
            print("  + 自愈可用: %s" % u)
        for u in r["still"]:
            print("  - 仍不可用: %s" % u)
        for u in r["skipped"]:
            print("  · 跳过: %s" % u)
        return 0

    if already_running():
        log("已有守护进程在跑（%s），退出" % LOCK_FILE)
        return 0
    take_lock()
    log("======== 自动切号守护启动 pid=%d ========" % os.getpid())
    log("队列 %d 个号，轮询 %ss，冷却 %ss" % (len(cfg["queue"]),
                                        cfg["poll_interval"], cfg["cooldown"]))
    # 每次启动先把自检时间清零 → 首轮循环必然探一次模型，
    # 「人手动切到已下线模型 + 重启守护/机器」这种场景，开机就把坑填了。
    st["last_model_check_at"] = 0
    save_state(st)

    handled = st.get("handled_6004_at") or 0
    try:
        while True:
            # 0) 凭证保活：每 10 天全账号轮刷一次，滚动续期避免 refresh 过期失效
            try:
                WM.keepalive_tick(log=log)
            except Exception as e:
                log("!! 凭证保活异常: %s" % str(e)[:120])
            if "--once" in args:
                pass

            # 0.5) 登录位漂移感知：WB 内部轮换 token / 用户手动重登 / 重启后重写登录文件时，
            #      把更新的那份同步成 accounts/<uid>.info，避免「切回来用的是过期凭证」。
            #      只读登录位、只写备份，不动登录位，也不受 auth_write_disabled 硬闸影响。
            if not dry:
                try:
                    aw = WM.auth_watch_tick()
                    if aw.get("backed_up"):
                        log("登录位漂移：已把 %s 的最新凭证同步进备份（%s）"
                            % ((aw.get("uid") or "")[:8], WM.auth_watch_state().get("last_reason") or ""))
                except Exception as e:
                    log("!! 登录位漂移检查异常: %s" % str(e)[:120])

            # 1) 反代在不在
            rs = relay_state(cfg)
            if rs is None:
                hl = relay_health(cfg)
                if hl is None:
                    log("反代 18793 不可达，尝试拉起 run_relay.bat")
                    bat = os.path.join(BASE, "run_relay.bat")
                    if os.path.exists(bat) and not dry:
                        try:
                            subprocess.Popen(["cmd", "/c", bat], cwd=BASE,
                                             # 2026-12-19：DETACHED_PROCESS 只免继承控制台，
                                             # 叠加 CREATE_NO_WINDOW 才能真正不弹窗
                                             creationflags=0x08000008,
                                             stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        except Exception as e:
                            log("!! 拉起反代失败: %s" % e)
                    time.sleep(15)
                    if "--once" in args:
                        break
                    continue

            # 2) CDP 掉了 → 重启 WB（同样的冷却约束）
            if (hl := relay_health(cfg)) and str(hl.get("cdp", "")).startswith("error"):
                if time.time() - (st.get("last_wb_fix_at") or 0) > cfg["cooldown"]:
                    log("CDP 异常(%s)，重启客户端" % str(hl.get("cdp"))[:80])
                    st["last_wb_fix_at"] = time.time()
                    save_state(st)
                    restart_wb(cfg, dry)
                if "--once" in args:
                    break
                time.sleep(cfg["poll_interval"])
                continue

            # 3) 6004 检测 —— 上游亲口说「这个号额度没了」，属于紧急事件，不吃额度冷却
            if rs:
                ruid = rs.get("uid") or ""
                if ruid and ruid != (st.get("current_uid") or ""):
                    # 插队换号：面板双击、手动 --next、上一轮 switch_next 成功，反代的 uid 都会先变。
                    # 这里立刻同步基线，否则守护会拿"旧号 + 新号"混着判断，刚切过去就又判死。
                    log("检测到已切到新号 %s（原 %s），同步基线" %
                        (ruid[:12], (st.get("current_uid") or "-")[:12]))
                    st["current_uid"] = ruid
                    st["quota_stale_since"] = time.time()   # 旧号额度从此刻起一律不算数
                    save_state(st)
                hit_at = rs.get("last_pro_6004_at") or 0
                hit_uid = rs.get("last_pro_6004_uid") or ""
                try:
                    min_6004 = float(cfg.get("switch_6004_min_secs") or 45)
                except Exception:
                    min_6004 = 45.0
                since_6004 = time.time() - (st.get("last_6004_switch_at") or 0)
                backoff_ok = time.time() > (st.get("backoff_until") or 0)
                if hit_at and hit_at > handled:
                    if hit_uid and ruid and hit_uid != ruid:
                        log("6004 属于旧号 %s，现在已经在 %s 上了，不切" % (hit_uid[:12], ruid[:12]))
                        handled = hit_at
                        st["handled_6004_at"] = handled
                        save_state(st)
                    elif not backoff_ok:
                        left = int((st.get("backoff_until") or 0) - time.time())
                        log("检测到 pro 6004，但整队退避中（剩 %ds），先不处理（不吃掉这条）" % left)
                    elif since_6004 < min_6004:
                        log("检测到 pro 6004，但距上次 6004 换号仅 %.0fs（需 %.0fs），等下一轮"
                            % (since_6004, min_6004))
                    else:
                        log("检测到 pro 6004（%s，号 %s）→ 紧急换号，不等常规冷却 %.0fs" % (
                            time.strftime("%m-%d %H:%M:%S", time.localtime(hit_at)),
                            (hit_uid or ruid or "-")[:12], cfg["cooldown"]))
                        st["last_6004_switch_at"] = time.time()
                        save_state(st)
                        switch_next(cfg, st, reason="6004", dry=dry)
                        st["quota_stale_since"] = time.time()
                        handled = hit_at
                        st["handled_6004_at"] = handled
                        save_state(st)
                        if "--once" in args:
                            break

            # 4) 额度阈值主动换号（B 规则）
            #    不再等撞 6004 —— 撞墙那一次请求本身已经废了，而且撞完才知道墙在哪。
            #    改为读反代从上游 usage.quota 顺手记下的百分比，超过阈值就提前换到下一个干净号。
            if rs:
                try:
                    th = float(cfg.get("quota_switch_percent") or 0)
                except Exception:
                    th = 0.0
                try:
                    min_gap = float(cfg.get("quota_switch_min_secs") or 900)
                except Exception:
                    min_gap = 900.0
                pct, qmodel, qreset = current_quota(cfg, rs, st.get("quota_stale_since") or 0)
                if th > 0 and pct is not None and pct >= th:
                    since = time.time() - (st.get("last_quota_switch_at") or 0)
                    backoff_ok = time.time() > (st.get("backoff_until") or 0)
                    # 100% 是硬事实（额度真的没了），不再讲究"距上次换号够不够久"，
                    # 也不再顾忌候选号干不干净 —— 反正留着也打不出东西来。
                    hard_full = pct >= 99.5
                    eff_gap = 0 if hard_full else min_gap
                    if hard_full:
                        log("当前号 %s 额度已耗尽（%.1f%%，%s 重置）→ 立即换号" %
                            (qmodel or "?", pct, qreset or "-"))
                    if since < eff_gap:
                        log("额度 %.1f%% 超阈值 %.0f%%，但距上次额度换号仅 %.0fs（需 %.0fs），暂不动"
                            % (pct, th, since, eff_gap))
                    elif not backoff_ok:
                        left = int((st.get("backoff_until") or 0) - time.time())
                        log("额度 %.1f%% 超阈值，但整队在退避期（剩 %ds），暂不动" % (pct, left))
                    elif (not hard_full) and _active_sessions_block_switch(cfg):
                        pass
                    elif (not hard_full) and _all_quota_low(cfg, rs, th, st):
                        log("额度 %.1f%% 超阈值，但队列里没有更干净的号，保守不动（等 6004 兜底）" % pct)
                    else:
                        log("额度预警：当前号 %s 已用 %.1f%% >= 阈值 %.0f%%（%s 重置），主动换下一个号"
                            % (qmodel or "?", pct, th, qreset or "-"))
                        st["last_quota_switch_at"] = time.time()
                        save_state(st)
                        switch_next(cfg, st, reason="quota_%.0f%%" % pct, dry=dry)
                        st["quota_stale_since"] = time.time()
                        save_state(st)
                        if "--once" in args:
                            break

            # 5) 额度巡检 —— 把所有号的额度都探一遍写进缓存，面板才能说出「哪个号耗尽」。
            #    0.7.2 起默认不再周期性自动巡检：每次巡检都会真实触碰上游 8 个号，
            #    旧快照 token 被上游 401 后反复探，等于自己把号探掉登录。
            #    现在是「启动首轮跑一次（quota_sweep_on_start）+ 面板手动开关
            #    （quota_sweep_auto，开了才按 quota_sweep_secs 周期跑）」。
            if not dry:
                try:
                    sweep_gap = float(cfg.get("quota_sweep_secs") or 600)
                except Exception:
                    sweep_gap = 600.0
                # 面板开关要即时生效：guard 只在启动时 load_cfg 一次，
                # 这里单独重读一次配置，只取两个巡检开关（读文件，零上游成本）
                try:
                    live_cfg = load_cfg()
                except Exception:
                    live_cfg = cfg
                global _SWEEPING, _SWEEP_DONE
                need_sweep = False
                if not _SWEEP_DONE:
                    # 启动首轮：只在进程启动后判一次，跑不跑都记下，避免每轮循环反复判
                    _SWEEP_DONE = True
                    if live_cfg.get("quota_sweep_on_start", True) is not False:
                        need_sweep = True
                        log("额度巡检：本次启动执行一次（之后不自动，除非面板打开「额度自动巡检」）")
                elif live_cfg.get("quota_sweep_auto", False) is True:
                    need_sweep = (time.time() - (st.get("last_sweep_at") or 0)) >= sweep_gap
                if need_sweep and not _SWEEPING:
                    _SWEEPING = True
                    st["last_sweep_at"] = time.time()
                    save_state(st)

                    def _sweep_bg(c=cfg, r=rs):
                        global _SWEEPING
                        try:
                            sweep_quotas(c, r)
                        except Exception as e:
                            log("额度巡检异常: %s: %s" % (type(e).__name__, e))
                        finally:
                            _SWEEPING = False

                    threading.Thread(target=_sweep_bg, daemon=True).start()

            # 5.6) 限流台账自愈 —— 台账只在真实流量经过时才会被 relay 写回 ok，
            #      非当前号（今天的 raymond-B 就是）没有流量，12-05 那条 429 会一直挂着，
            #      面板于是永远显示「待复测」。这里定期把「重置时刻已过」的滞留号
            #      真探一遍，按探测结论回写台账，账本自己会修好，不用人肉改 JSON。
            if not dry:
                try:
                    heal_gap = float(cfg.get("ledger_heal_secs") or 1800)
                except Exception:
                    heal_gap = 1800.0
                global _HEALING
                if (heal_gap > 0
                        and time.time() - (st.get("last_ledger_heal_at") or 0) >= heal_gap
                        and not _HEALING):
                    st["last_ledger_heal_at"] = time.time()
                    save_state(st)

                    def _heal_bg(c=cfg):
                        try:
                            heal_ledger_once(c, None)
                        except Exception as e:
                            log("台账自愈异常: %s: %s" % (type(e).__name__, e))

                    threading.Thread(target=_heal_bg, name="wm-ledger-heal", daemon=True).start()

            # 6) 模型存活自检 —— 面板把 current_model 钉在一个已被上游下线的模型上时（hy4-free 那次），
            #    反代会一直吐 11102。这里定期探一次，还活着就啥也不干，死了就自动回退并告警。
            if not dry and rs is not None:
                mc_raw = cfg.get("model_check_secs")
                try:
                    mc_gap = 1800.0 if mc_raw is None else float(mc_raw)
                except Exception:
                    mc_gap = 1800.0
                global _MCHECKING
                if (mc_gap > 0
                        and time.time() - (st.get("last_model_check_at") or 0) >= mc_gap
                        and not _MCHECKING):
                    _MCHECKING = True
                    st["last_model_check_at"] = time.time()
                    save_state(st)

                    def _mcheck_bg(c=cfg):
                        global _MCHECKING
                        try:
                            model_check_once(c, allow_switch=True, reason="periodic")
                        except Exception as e:
                            log("模型自检异常: %s: %s" % (type(e).__name__, e))
                        finally:
                            _MCHECKING = False

                    threading.Thread(target=_mcheck_bg, name="wm-mcheck", daemon=True).start()

            if "--once" in args:
                break
            time.sleep(cfg["poll_interval"])
    except KeyboardInterrupt:
        log("收到中断，守护退出")
    finally:
        drop_lock()
    return 0


if __name__ == "__main__":
    sys.exit(main())
