# -*- coding: utf-8 -*-
"""workmom HTML 面板（0.8.0 批1）—— pywebview + WebView2 自渲染，不注入客户端。

设计要点
--------
1. 数据全部在进程内直接复用 dashboard.py 的模块级取数函数（sync_accounts / load_* /
   quota_of / checkin_state / credit_tip_text ...），口径与旧 Tk 面板 100% 一致，
   不存在"两套算法对不上"的问题。
2. 不开新端口、不走 HTTP、不做注入、不碰客户端进程。
3. 不写登录文件。唯一会写登录态的动作是用户双击切号，走的是和旧面板同一个
   workmom_core.seamless_switch()。
4. 报错不再不可见：excepthook / threading.excepthook / 前端 onerror 全部落到
   logs/panel_html.log；另有渲染心跳守护，渲染进程假死会自动记日志并尝试重载。
5. 远程截图不再黑屏：启动即注入 WebView2 抗遮挡参数，窗口被遮挡/最小化也照常绘制。
"""
import json
import os
import re
import sys
import threading
import time
import traceback

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

LOGDIR = os.path.join(BASE, "logs")
DATADIR = os.path.join(BASE, "data")
WEBDIR = os.path.join(BASE, "web")
LOG_FILE = os.path.join(LOGDIR, "panel_html.log")
GEOM_FILE = os.path.join(DATADIR, "ui_geom_html.json")
WEBVIEW_DATA = os.path.join(DATADIR, "webview2")
INDEX_HTML = os.path.join(WEBDIR, "index.html")

FE_FILES = ("index.html", "app.js", "style.css", "dsh.js")
_FE_STAMP_CACHE = {"at": 0.0, "stamp": ""}


def _fe_stamp():
    """前端资源戳：index.html / app.js / style.css / dsh.js 任一改动就换数字。

    0.9.9：WebView2 对 file:// 页面的「子资源」也会强缓存——`app.js?v=0.9.8` 这种
    固定查询串只要版本号不变，改完 js/css 打开窗口看到的还是旧界面（用户反馈的
    「日期还是没显示完全」就是旧 app.js 在跑，宽表逻辑根本没生效）。所以戳要跟着
    文件 mtime 走，而不是跟着 VERSION 走。
    """
    now = time.time()
    if _FE_STAMP_CACHE["stamp"] and now - _FE_STAMP_CACHE["at"] < 5:
        return _FE_STAMP_CACHE["stamp"]
    t = 0
    for name in FE_FILES:
        try:
            t = max(t, int(os.path.getmtime(os.path.join(WEBDIR, name))))
        except Exception:
            continue
    stamp = str(t or int(now))
    _FE_STAMP_CACHE["at"] = now
    _FE_STAMP_CACHE["stamp"] = stamp
    return stamp


def _boot_html():
    """按「版本号 + 前端文件戳」复制一份启动页给 WebView2 用。

    WebView2 会强缓存 file:// 页面，index.html 改了也不生效（实测：新加的按钮/脚本
    在窗口里根本看不到）。文件名带上前端戳，任何一个前端文件被改就等于换了 URL，
    缓存自然失效，不用去清 AppData 缓存；同时把页面里 app.js/style.css 的 ?v=
    查询串一并换成本次戳，避免子资源仍命中旧缓存。
    """
    stamp = _fe_stamp()
    dst = os.path.join(WEBDIR, "_boot_%s_%s.html" % (VERSION.replace(".", "_"), stamp))
    try:
        if not os.path.exists(dst):
            with open(INDEX_HTML, "rb") as f:
                data = f.read().decode("utf-8", "replace")
            data = re.sub(r"((?:app|dsh)\.js|style\.css)\?v=[\w.\-]+",
                          lambda m: m.group(1) + "?v=" + stamp, data)
            tmp = dst + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data.encode("utf-8"))
            os.replace(tmp, dst)
    except Exception as e:
        log("[boot] 生成启动页副本失败，回退用 index.html：%s" % e)
        return INDEX_HTML
    return dst


def _index_url():
    """页面 URL 带版本戳：WebView2 会缓存 file:// 页面，改 index.html 后必须换 URL 才生效。"""
    p = INDEX_HTML.replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return "file://" + p + "?v=" + VERSION + "." + _fe_stamp()
# 0.8.31：面板窗口/任务栏图标（此前 winforms 后端回落到 pythonw.exe 自带的 Python 图标）
# 0.9.0：前端布局可调——分区高度拖动 + 表头列宽拖动（纯 web 侧，状态存 localStorage）
ICON_FILE = os.path.join(BASE, "assets", "workmom_panel.ico")
APP_USER_MODEL_ID = "Workmom.Panel"

VERSION = "0.9.11"

# 0.9.6：方案A 双认证目录适配（WorkBuddy 5.13.1 把登录位迁到 ~/.workbuddy/auth）
#   workmom 现在同时认新旧两个认证目录，写回时双写并逐份指纹核对，升级前后都能无感切号

# 0.8.6：防重复拉起旧 Tk 面板（"两个框体又消失"的根因）
#   旧面板自己用这个命名的互斥体做单实例锁，这里用同一个名字反查它是否已在跑
OLD_PANEL_MUTEX = "Local\\workmom_dashboard_panel"
OLD_PANEL_COOLDOWN = 5.0
_OLD_LOCK = threading.Lock()
_OLD_LAST = {"at": 0.0}


def _old_panel_running():
    """旧 Tk 面板是否已在运行：打开它的命名互斥体，ERROR_ALREADY_EXISTS 说明有实例。"""
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.restype = wintypes.HANDLE
        k.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k.CreateMutexW(None, False, OLD_PANEL_MUTEX)
        err = ctypes.get_last_error()
        if not h:
            return False
        k.CloseHandle(h)
        return err == 183          # ERROR_ALREADY_EXISTS
    except Exception:
        return False

# ---------------------------------------------------------------------------
# WebView2：关掉"窗口被遮挡就暂停渲染"—— 手机远程截图黑屏的根因就在这
# 必须在 import webview 之前设置
# ---------------------------------------------------------------------------
_FEATURES = ("--disable-backgrounding-occluded-windows "
             "--disable-renderer-backgrounding "
             "--disable-background-timer-throttling "
             "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling")
# 自检用：设了 WORKMOM_CDP_PORT=9222 才开远程调试端口，平时一律不开（不额外暴露端口）
_CDP_PORT = os.environ.get("WORKMOM_CDP_PORT", "").strip()
if _CDP_PORT.isdigit():
    _FEATURES += " --remote-debugging-port=%s" % _CDP_PORT
os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", _FEATURES)
os.environ.setdefault("WEBVIEW2_USER_DATA_FOLDER", WEBVIEW_DATA)


def log(msg):
    """所有报错/关键动作都写这里。pythonw 没控制台，这是唯一的证据链。"""
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1024 * 1024:
            bak = LOG_FILE + ".1"
            try:
                if os.path.exists(bak):
                    os.remove(bak)
                os.rename(LOG_FILE, bak)
            except Exception:
                pass
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        text = msg if isinstance(msg, str) else repr(msg)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (ts, text))
    except Exception:
        pass


def _install_hooks():
    _old = sys.excepthook

    def _hook(exc_type, exc, tb):
        log("✘ 未捕获异常\n" + "".join(traceback.format_exception(exc_type, exc, tb)))
        try:
            _old(exc_type, exc, tb)
        except Exception:
            pass

    sys.excepthook = _hook

    def _thook(args):
        try:
            name = getattr(getattr(args, "thread", None), "name", "?")
        except Exception:
            name = "?"
        log("✘ 线程异常 [%s]\n%s" % (name, "".join(
            traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))))

    try:
        threading.excepthook = _thook
    except Exception:
        pass


_install_hooks()

# ---------------------------------------------------------------------------
# 复用旧面板的取数与格式化（同一个模块，不是复制粘贴的第二套）
# ---------------------------------------------------------------------------
try:
    import workmom_core as WM
    import dashboard as D
    log("[boot] 复用 dashboard 模块成功")
except Exception:
    log("[boot] ✘ 导入 dashboard/workmom_core 失败\n" + traceback.format_exc())
    raise

try:
    import panel_actions as A
    log("[boot] 批2 动作层 panel_actions 载入成功")
except Exception:
    A = None
    log("[boot] ✘ 载入 panel_actions 失败（批2 功能将不可用）\n" + traceback.format_exc())


# ---------------------------------------------------------------------------
# 账号名：客户端 5.12.3 起把 nickname/phone 换成了 $wbEncrypted 信封，
# workmom_core 取不到密钥就把它 str() 成了 "{'$wbEncrypted': 1, 'envelope': ...}"。
# 明文只在 meta（load_meta）里还留着，所以名字以 meta 为准，加密串一律拒绝显示。
# ---------------------------------------------------------------------------
_ENC_MARKS = ("$wbEncrypted", "envelope")


def plain_str(v):
    if isinstance(v, str):
        s = v.strip()
        if s and not any(m in s for m in _ENC_MARKS):
            return s
    return ""


def nick_of(uid, meta=None):
    if meta is None:
        try:
            meta = WM.load_meta() or {}
        except Exception:
            meta = {}
    ent = meta.get(uid) if isinstance(meta, dict) else None
    if isinstance(ent, dict):
        n = plain_str(ent.get("nickname"))
        if n:
            return n
    n = plain_str((D.NAME or {}).get(uid))
    if n:
        return n
    return (uid or "")[:8]


# ---------------------------------------------------------------------------
# 积分条：width = 金额占比，颜色 = 到期紧迫度
#   0.8.10 起不再自己发明配色，整条 1:1 照抄外部切号服务：
#     · 色：单一主绿 #22c55e（= inject.js 的 --wbs-primary），全条同一色相；
#     · alpha：creditOpacity(days) = 0.05 + 0.95*clamp(days-1,0,29)/29，
#       剩余天数少 → 淡，剩余天数多 → 实（近到期 0.05，30 天+ 1.00）；
#     · 条形背景：color-mix(#e8e8eb 70%, transparent)，同 --wb-bg-tertiary。
#   weight（分段宽度）= max(0.008, 金额 / 该号总积分)
# ---------------------------------------------------------------------------
TIER_DAYS = (("exp0", 0.0), ("exp1", 1.0), ("exp3", 3.0), ("exp7", 7.0),
             ("exp14", 14.0), ("exp30", 30.0))

TIER_TEXT = {
    "exp0": "已过期", "exp1": "1 天内", "exp3": "3 天内", "exp7": "7 天内",
    "exp14": "14 天内", "exp30": "30 天内", "exp99": "30 天以上", "na": "长期有效",
}


def credit_tier(exp_ms, days=None):
    """到期紧迫度分档（前端上色用，跟标签 cr_exp_tag 同口径）。"""
    if not exp_ms:
        return "na"
    if days is None:
        try:
            days = WM.credit_expiry_days(exp_ms)
        except Exception:
            return "na"
    if days is None:
        return "na"
    try:
        d = float(days)
    except Exception:
        return "na"
    for name, edge in TIER_DAYS:
        if d <= edge:
            return name
    return "exp99"


def credit_alpha(exp_ms):
    """1:1 照抄外部切号服务 inject.js 的 creditOpacity(days)：

        return 0.05 + 0.95 * Math.max(0, Math.min(29, Number(days) - 1)) / 29;

    含义：剩余天数越少 → 越淡（1 天内 0.05，几乎贴到槽底色）；剩余天数越多
    → 越实（30 天及以上 1.00 全实）。无到期时间（长期有效）外部切号服务直接
    返回 1，这里保持一致。不引入任何红 / 橙 / 黄色相，只有同一种绿在深浅。
    """
    if not exp_ms:
        return 1.0
    try:
        days = WM.credit_expiry_days(exp_ms)
    except Exception:
        return 1.0
    if days is None:
        return 1.0
    try:
        d = float(days)
    except Exception:
        return 1.0
    if d <= 1.0:
        return 0.05
    v = 0.05 + 0.95 * min(29.0, d - 1.0) / 29.0
    return round(max(0.05, min(1.0, v)), 3)


def seg_amount(seg):
    try:
        v = float(seg.get("remaining") or 0)
    except Exception:
        return 0.0
    return v if v > 0 else 0.0


def credit_segments(uid, ent):
    """把缓存里的 segments 转成前端要的 [{w, alpha, tip}]，排序照抄外部切号服务：
    有到期时间的按时间升序在前，无到期时间的排最后。"""
    if not isinstance(ent, dict):
        return []
    raw = [s for s in (ent.get("segments") or []) if isinstance(s, dict)]
    segs = [s for s in raw if seg_amount(s) > 0]
    if not segs:
        return []
    total = sum(seg_amount(s) for s in segs) or 1.0
    segs.sort(key=lambda s: (1 if s.get("expiresAt") is None else 0, s.get("expiresAt") or 0))
    out = []
    for s in segs[:64]:
        amt = seg_amount(s)
        exp = s.get("expiresAt")
        w = max(0.008, amt / total)
        if exp:
            left = D.fmt_left_precise(WM.credit_expiry_days(exp))
            when = "%s　%s" % (D.fmt_cr_exp(exp), "已过期" if left == "已过期" else "剩" + left)
        else:
            when = "长期有效"
        src = str(s.get("packageCode") or s.get("source") or "")
        if src in ("other", "cache", "wd-cache", "meter"):
            src = ""
        elif "code_" in src:
            src = "code_" + src.split("code_")[-1].split("_")[0]
        tier = credit_tier(exp, WM.credit_expiry_days(exp) if exp else None)
        tip = "%s credits\n%s%s\n紧迫度 %s（alpha=%s，剩余越多越实）" % (
            D.fmt_credits(amt), when, ("　" + src) if src else "",
            TIER_TEXT.get(tier, "—"), credit_alpha(exp))
        out.append({"w": round(w, 4), "alpha": credit_alpha(exp), "tier": tier, "tip": tip})
    return out


def build_dist(credit_info):
    """「积分到期分布」弹窗数据。"""
    buckets_src = [
        ("expired", "已过期", "已经过期，等于没了", "c-red"),
        ("h24", "24 小时内", "马上要烧完，优先用它们", "c-red"),
        ("d7", "7 天内", "这周内会过期", "c-yellow"),
        ("d30", "30 天内", "这个月内会过期", "c-cyan"),
        ("later", "更久", "暂时安全", "c-green"),
        ("unknown", "无到期时间", "长期有效", "c-muted"),
    ]
    try:
        bk = WM.summarize_credit_days(credit_info) or {}
    except Exception:
        log("[dist] summarize_credit_days 失败\n" + traceback.format_exc())
        bk = {}
    grand = 0.0
    for k, _, _, _ in buckets_src:
        try:
            grand += float(bk.get(k) or 0)
        except Exception:
            pass
    grand = grand or 1.0

    buckets = []
    for key, label, hint, cls in buckets_src:
        try:
            val = float(bk.get(key) or 0)
        except Exception:
            val = 0.0
        if key in ("expired", "unknown") and val <= 0:
            continue
        buckets.append({
            "label": label,
            "hint": hint,
            "cls": cls if val > 0 else "c-muted",
            "amount": D.fmt_credits(val),
            "pct": "%.0f%%" % (val / grand * 100.0) if val > 0 else "—",
        })

    top = []
    items = []
    for uid, ent in (credit_info or {}).items():
        if not isinstance(ent, dict):
            continue
        ne = ent.get("nearestExpiry")
        if not ne:
            continue
        try:
            nv = float(ne)
        except Exception:
            continue
        amt = ent.get("credits")
        items.append((nv, uid, amt, ne))
    items.sort(key=lambda x: x[0])
    for _, uid, amt, ne in items[:8]:
        try:
            left = D.fmt_left_precise(WM.credit_expiry_days(ne))
        except Exception:
            left = "—"
        top.append({
            "name": nick_of(uid),
            "when": "%s　%s" % (D.fmt_cr_exp(ne), "已过期" if left == "已过期" else "剩" + left),
            "amount": (D.fmt_credits(amt) + " credits") if isinstance(amt, (int, float)) else "余额未知",
        })

    # load_credit_live() 的结构是 {uid: {credits, at, from, url, err, segments}}，
    # 不是统一的 {at: ...}，所以取各账号里最新的那个时间当「数据时间」。
    live = WM.load_credit_live() or {}
    asof = ""
    try:
        ats = [float(v.get("at") or 0) for v in live.values() if isinstance(v, dict)]
        at = max(ats) if ats else 0.0
        if at > 0:
            asof = time.strftime("%m-%d %H:%M", time.localtime(at))
            age = time.time() - at
            if age > 1800:
                asof += "（%.1f 小时前，非实时）" % (age / 3600.0)
    except Exception:
        pass
    return {"buckets": buckets, "top": top, "asof": asof}


# ---------------------------------------------------------------------------
# 0.9.11：喵喵（Buddy）旅行状态改成「缓存优先 + 后台补刷」
#   实测（面板真实解释器 Python311）：buddy 单号约 6s，12 号并发 3 → 12.11s，
#   并发 12 → 6.36s；而 credits 并发 8 只要 1.96s。原来手动刷新同步等 buddy，
#   日志里 13.01s 有 12s 都花在这。现在 build 只用现有缓存、不阻塞，
#   后台补到再推第二帧覆盖，前端体验是「秒出旧数据 → 半秒后变成最新」。
_BUDDY_KICK = {"busy": False, "at": 0.0, "cool": 8.0}
_SEG = {"credits": 0.0, "buddy": "cache"}


def _kick_buddy(reason="stale"):
    """后台单飞补刷 Buddy 状态，补完轻量重跑一帧推给前端。

    单飞 + 8s 冷却，避免慢号/掉线时反复打上游。
    """
    now = time.time()
    with _RF_LOCK:
        if _BUDDY_KICK["busy"]:
            return False
        if (now - float(_BUDDY_KICK["at"] or 0)) < float(_BUDDY_KICK["cool"]):
            return False
        _BUDDY_KICK["busy"] = True
        _BUDDY_KICK["at"] = now

    def work():
        t0 = time.time()
        try:
            D.load_buddy(force=True, budget=20)
            log("[buddy] 后台补刷完成 %.2fs (%s)" % (time.time() - t0, reason))
        except Exception:
            log("[buddy] 后台补刷失败\n" + traceback.format_exc())
        finally:
            with _RF_LOCK:
                _BUDDY_KICK["busy"] = False
        # 补到数据后重推一帧。此刻 credits 命中 TTL 缓存、buddy 已 fresh，
        # 重跑一般 < 0.5s；若正好有一轮刷新在跑（start_refresh 返回 False）就等一等再试。
        for _ in range(3):
            try:
                if start_refresh("buddy", light=False):
                    break
            except Exception:
                break
            time.sleep(1.5)

    threading.Thread(target=work, name="buddy-bg", daemon=True).start()
    return True


def build_snapshot(light=False):
    """一次完整取数 + 组装前端要的 JSON。逻辑照抄 dashboard.refresh_all 的数据部分。

    light=True 时（自动刷新用）不重拉喵喵旅行状态：缓存 10 分钟内直接复用，
    省掉每个号一次的网络往返；手动刷新仍走完整取数。

    0.9.11：Buddy 不再同步等（见 _kick_buddy），任何模式下都只读缓存，
           过期就丢后台线程补，build 本身不再被上游 6~12s 拖住。
    """
    t0 = time.time()
    D.sync_accounts()
    try:
        # 0.8.22 修：cb_cfg() 内部键名是 budget（数据源 refresh_budget_sec），
        # 原来读 "refresh_budget_sec" 永远拿 None，导致面板一直用硬编码 25s，
        # config.json 改预算对面板无效。
        _bud = float(WM.cb_cfg().get("budget") or 25)
    except Exception:
        _bud = 25.0
    if light:
        # 自动刷新要快：给整批一个更紧的硬预算，宁可少几个实时值也不让面板转圈
        _bud = max(6.0, _bud * 0.4)
    t_cred0 = time.time()
    credits = D.load_credits(budget=_bud)
    _SEG["credits"] = round(time.time() - t_cred0, 3)
    # 0.9.11：Buddy 只读缓存，过期丢后台补刷，不再让 build 等上游网络。
    #   冷启动（进程内还没有任何 buddy 数据）时先给空表，第二帧会补上。
    buddy = None
    try:
        _buddy_age = time.time() - float((D.BUDDY_AT or {}).get("at") or 0)
    except Exception:
        _buddy_age = 1e9
    if D.BUDDY_INFO:
        buddy = dict(D.BUDDY_INFO)
        _SEG["buddy"] = "cache %.0fs" % _buddy_age
        # 0.9.11：TTL 跟配置走（默认已从 90s 提到 600s）。原来 90s < 自动刷新
        # 周期 120s，等于每轮自动刷新都要在后台重拉一次 10s 的 buddy，纯浪费。
        try:
            _buddy_ttl = int(WM.cfg().get("buddy_ttl") or 600)
        except Exception:
            _buddy_ttl = 600
        if _buddy_age >= _buddy_ttl:
            _kick_buddy("stale")
    else:
        buddy = {}
        _SEG["buddy"] = "cold"
        _kick_buddy("cold")
    usage = D.load_usage()
    # 0.9.10：用量库可能整个停更（守护没起时 credit-usage.db 不再写入），
    # 以前面板照样把旧数字当"现在"显示，看着就是"我明明用过却没显示"。
    # 这里单独取库里最新一条记录的时间，前端挂到"请求数/累计消耗"上做截止标注。
    usage_asof = 0.0
    usage_rows = 0
    try:
        if D.USAGE_DB and os.path.exists(D.USAGE_DB):
            import sqlite3 as _sq
            _c = _sq.connect("file:%s?mode=ro" % D.USAGE_DB.replace("\\", "/"), uri=True)
            _r = _c.execute("select max(request_time), count(*) from credit_usage_records").fetchone()
            _c.close()
            if _r and _r[0]:
                usage_asof = float(_r[0]) / 1000.0
            if _r and _r[1]:
                usage_rows = int(_r[1])
    except Exception:
        usage_asof = 0.0
        usage_rows = 0
    usage_asof_txt = time.strftime("%m-%d %H:%M", time.localtime(usage_asof)) if usage_asof else ""
    usage_stale = bool(usage_asof and (time.time() - usage_asof) > 6 * 3600)
    usage_gap_h = int((time.time() - usage_asof) / 3600.0) if usage_asof else 0
    ledger = D.read_json(D.LEDGER, {})
    relay = D.load_relay(max_age=1.0)
    cur_uid = WM.current_uid()
    cur_model = WM.active_model()
    qby = (relay or {}).get("quotas_by_uid") or (relay or {}).get("quotas") or {}
    probe = D.load_qprobe()
    try:
        th = float((relay or {}).get("quota_switch_percent")
                   or WM.cfg().get("quota_switch_percent") or 92)
    except Exception:
        th = 92.0

    credit_info = D.CREDIT_INFO or {}
    stale_set = D.CREDIT_STALE or set()
    try:
        meta = WM.load_meta() or {}
    except Exception:
        meta = {}

    rows = []
    total_credits = 0.0
    n_ok = n_lim = n_exh = n_claimed = 0

    for uid, name in D.ACCOUNTS:
        cr = credits.get(uid)
        ci = credit_info.get(uid) or {}
        bst = buddy.get(uid) or {}
        u = usage.get(uid, {"total": 0.0, "count": 0, "models": {}})
        led = ledger.get(uid, {}) or {}
        status = led.get("status", "unknown")
        clear_at = led.get("clear_at") or 0
        checked = led.get("checked_at") or 0
        checked_txt = time.strftime("%H:%M:%S", time.localtime(checked)) if checked else "—"
        try:
            ck = WM.checkin_state(uid)
        except Exception:
            ck = {}
        if ck.get("ok"):
            n_claimed += 1
        if cr:
            total_credits += cr

        pct, qsrc, qreset, qdead = D.quota_of(uid, cur_model, qby, probe)
        q_txt = "—"
        if pct is not None:
            if pct >= 99.5:
                q_txt = "%.0f%% 满" % pct
            elif pct >= th:
                q_txt = "%.0f%% 接近" % pct
            else:
                q_txt = "%.0f%%" % pct
            if qsrc == "探测":
                q_txt += "*"
            if pct >= 99.5:
                qdead = True

        if status == "ok":
            st_txt = "可用"
        elif status == "limited":
            if pct is not None and pct < 99.5:
                st_txt = "可用"
            elif D.probe_alive(uid, cur_model, probe):
                # 0.9.4：上游不再吐 usage.quota，探测只能拿到「流正常但没 quota」，
                # pct 恒为 None。只认 pct 的话，真探过、真出流的号会被永久钉在
                # 「待复测」（raymond-B 卡了 7 天就是这个）。探测说活着就算可用。
                st_txt = "可用"
            elif clear_at and clear_at <= time.time():
                st_txt = "待复测"
            else:
                st_txt = "限流中"
        else:
            st_txt = "未测"
        if qdead and st_txt != "限流中":
            st_txt = "额度耗尽"

        if st_txt == "可用":
            n_ok += 1
        elif st_txt == "限流中":
            n_lim += 1
        elif st_txt == "额度耗尽":
            n_exh += 1

        is_cur = (uid == cur_uid)
        is_stale = bool((meta.get(uid) or {}).get("stale"))
        nick = plain_str(name) or nick_of(uid, meta)
        show_name = ("▶ " if is_cur else "") + ("⚠ " if is_stale else "") + nick

        try:
            cr_tip = D.credit_tip_text(uid, ci, nick)
        except Exception:
            cr_tip = ""
            log("[snapshot] credit_tip_text 失败 %s\n%s" % (uid[:8], traceback.format_exc()))

        rows.append({
            "uid": uid,
            "name": show_name,
            "cur": is_cur,
            "stale": is_stale,
            "limited": st_txt in ("限流中", "额度耗尽"),
            "credits_txt": D.fmt_credits(cr) + ("*" if uid in stale_set else ""),
            "credits_tip": cr_tip,
            # 0.8.24：stale 账号的到期日是旧缓存算的，不能当成现在的到期日上色/报警，
            # 否则 401 死号拿着几天前的快照排到最前面、红着脸喊「已过期」，
            # 用户看到的就是「几个账号都要过期了」，一刷新又「好了」——纯属自己吓自己。
            "cr_exp_txt": (D.cr_exp_cell(ci) + "~") if uid in stale_set else D.cr_exp_cell(ci),
            "cr_exp_tag": "" if uid in stale_set else (D.cr_exp_tag(ci) or ""),
            "_exp": (None if ci.get("unlimited") else ci.get("nearestExpiry")),
            "unlimited": bool(ci.get("unlimited")),
            "segs": credit_segments(uid, ci),
            "cr_tip": cr_tip,
            "total_txt": D.fmt_credits(u["total"]) if u["total"] else "0.00",
            "cnt_txt": str(u["count"]) if u["count"] else "未用过",
            "model_cnt_txt": ("%d 个" % len(u["models"])) if u["models"] else "未用过",
            "share": ("%.0f%%" % (u["total"] / (u["total"] + cr) * 100)) if (cr and u["total"] + cr) else "",
            "st_txt": st_txt,
            "q_txt": q_txt,
            "q_warn": bool(pct is not None and pct >= 99.5),
            "clear_txt": D.fmt_left(clear_at) if st_txt == "限流中" else "—",
            "ck_txt": ck.get("text") or "-",
            "buddy_txt": D.fmt_buddy(bst),
            "exp_txt": D.fmt_exp(WM.account_summary(uid).get("expiresAt")),
            "checked_txt": checked_txt,
            "_total": u["total"],
        })

    # 0.8.7 排序（用户要求「排序快过期的放前面」）：
    #   有到期时间的按到期时刻升序排最前 → 无到期/不限量的排最后 → 同档按累计消耗降序。
    def _exp_key(r):
        e = r.get("_exp")
        try:
            e = float(e)
        except (TypeError, ValueError):
            e = None
        return (1 if e is None else 0, e if e is not None else 0.0,
                -(r.get("_total") or 0.0))

    rows.sort(key=_exp_key)
    for r in rows:
        r.pop("_total", None)
        r.pop("_exp", None)

    # -------- 模型表 --------
    models = {}
    for uid, rec in usage.items():
        for m, pair in (rec.get("models") or {}).items():
            try:
                credit, cnt = pair
            except Exception:
                continue
            mm = models.setdefault(m, {"credit": 0.0, "count": 0, "who": []})
            mm["credit"] += credit
            mm["count"] += cnt
            mm["who"].append(nick_of(uid, meta))
    grand_req = sum(v["count"] for v in usage.values())
    grand_used = sum(v["total"] for v in usage.values())

    try:
        known = list(WM.known_models())
    except Exception:
        known = []
    order = [cur_model] + [m for m in known if m != cur_model]
    for m in list(models.keys()):
        if m not in order:
            order.append(m)
    try:
        mh = (WM.model_health() or {}).get("models") or {}
    except Exception:
        mh = {}

    model_rows = []
    for m in order:
        v = models.get(m)
        is_cur = (m == cur_model)
        dead = ((mh.get(m) or {}).get("alive") is False)
        if v:
            who = "、".join(v["who"][:8]) + ("…" if len(v["who"]) > 8 else "")
            model_rows.append({
                "model": m, "cur": is_cur, "dead": dead,
                "label": m + ("（已下线）" if dead else ""),
                "cnt_ratio": "%d / %d" % (len(v["who"]), len(D.ACCOUNTS)),
                "who": who,
                "credit": D.fmt_credits(v["credit"]),
                "count": str(v["count"]),
            })
        else:
            model_rows.append({
                "model": m, "cur": is_cur, "dead": dead,
                "label": m + ("（已下线）" if dead else ""),
                "cnt_ratio": "0 / %d" % len(D.ACCOUNTS),
                "who": "没人用过",
                "credit": "—",
                "count": "0",
            })

    # -------- 统计条 --------
    try:
        bk = WM.summarize_credit_days(credit_info) or {}
    except Exception:
        bk = {}
    h24 = float(bk.get("h24") or 0)
    d7 = float(bk.get("d7") or 0)
    n_trav = sum(1 for r in (buddy or {}).values() if isinstance(r, dict) and r.get("state") == "traveling")
    n_arr = sum(1 for r in (buddy or {}).values() if isinstance(r, dict) and r.get("state") == "arrived")

    cur_pct, cur_src, cur_reset, cur_dead = D.quota_of(cur_uid, cur_model, qby, probe)
    try:
        port_ok = D.port_alive()
    except Exception:
        port_ok = False

    if cur_uid:
        cur_name = nick_of(cur_uid, meta)
    else:
        cur_name = ""

    quota_kind = "m"
    if cur_pct is not None:
        quota_kind = "r" if cur_pct >= 99.5 else ("y" if cur_pct >= th else "g")

    stats = {
        "exp1": D.fmt_credits(h24) if h24 else "0.00",
        "exp7": D.fmt_credits(d7) if d7 else "0.00",
        "total": D.fmt_credits(total_credits) + ((" 旧缓存%d个" % len(stale_set)) if stale_set else ""),
        "ok": "%d / %d" % (n_ok, len(D.ACCOUNTS)),
        "limited": "%d 个" % n_lim,
        "exhausted": "%d 个" % n_exh,
        "quota": ("%.0f%%" % cur_pct) if cur_pct is not None else "—",
        "quota_kind": quota_kind,
        "claim": "%d / %d" % (n_claimed, len(D.ACCOUNTS)),
        "usage": D.fmt_credits(grand_used),
        "req": str(grand_req),
        "usage_asof_txt": usage_asof_txt,
        "usage_stale": usage_stale,
        "usage_rows": str(usage_rows),
        "relay": "运行中" if port_ok else "未运行",
    }

    cur_quota_txt = ""
    if cur_pct is not None:
        cur_quota_txt = "额度已用 %.0f%%%s" % (
            cur_pct, ("（%s 重置）" % cur_reset) if cur_reset else "")

    # 0.8.24：stale_note 以前恒为空串 —— 前端 app.js 里那段 toast 逻辑等于死代码，
    # 用户只能看到日期自己变来变去，没有任何解释。这里把它填实：谁失效、快照是哪一刻的。
    if stale_set:
        _parts = []
        for _u in sorted(stale_set)[:6]:
            _nm = plain_str((meta.get(_u) or {}).get("nickname")) or nick_of(_u, meta)
            _at = (D.CREDIT_INFO.get(_u) or {}).get("at") or 0
            _tm = time.strftime("%m-%d %H:%M", time.localtime(_at)) if _at else "时间未知"
            _parts.append("%s(快照 %s)" % (_nm or _u[:8], _tm))
        stale_note = ("%d 个账号凭证已失效，带 ~ 的积分/到期是旧缓存快照、不代表现在：%s"
                      % (len(stale_set), "、".join(_parts)))
        if len(stale_set) > 6:
            stale_note += " 等"
    else:
        stale_note = ""

    foot = ("反代 127.0.0.1:%d · 账号库 %s（%d 个）· 模型状态 %s · 更新于 %s · 面板 %s"
            % (D.PORT, WM.ACCOUNTS_DIR, len(D.ACCOUNTS), WM.MODEL_FILE,
               time.strftime("%H:%M:%S"), VERSION))
    if usage_asof_txt:
        foot += (" · 用量库截至 %s" % usage_asof_txt) + (
            "（已停更 %d 小时，数字偏旧）" % usage_gap_h if usage_stale else "")

    snap = {
        "asof": time.strftime("%H:%M:%S"),
        "elapsed": round(time.time() - t0, 2),
        "ver": VERSION,
        "cur_uid": cur_uid or "",
        "cur_name": cur_name,
        "cur_model": cur_model,
        "cur_quota_txt": cur_quota_txt,
        "cur_dead": bool(cur_pct is not None and cur_pct >= 99.5),
        "port_ok": port_ok,
        "stats": stats,
        "rows": rows,
        "models": model_rows,
        "dist": build_dist(credit_info),
        "foot": foot,
        "stale_note": stale_note,
        "buddy_note": "在途%d 待领%d" % (n_trav, n_arr),
    }
    return snap


# ---------------------------------------------------------------------------
# 快照缓存 + 后台刷新推送
# load_credits 要联网拉 9 个账号（实测 8~9s）、load_buddy 还要 2s 左右，
# 直接等就把窗口堵成「10 秒白屏」。所以：先渲染上次落盘的快照（秒开），
# 再后台线程跑完整取数，完事用 evaluate_js 把新快照推给页面。
# ---------------------------------------------------------------------------
SNAP_CACHE = os.path.join(DATADIR, "panel_snap.json")
_WIN = {"w": None, "geom": None}
_RF_LOCK = threading.Lock()
_RF_STATE = {"n": 0, "reason": "", "last_ok": 0.0, "last_err": ""}


def save_snap_cache(snap):
    try:
        os.makedirs(DATADIR, exist_ok=True)
        tmp = SNAP_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, SNAP_CACHE)
        return True
    except Exception:
        log("[cache] 快照落盘失败\n" + traceback.format_exc())
        return False


def load_snap_cache():
    try:
        with open(SNAP_CACHE, "r", encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else None
    except Exception:
        return None


def push_to_front(obj):
    """把数据推给页面。窗口没就绪或已关闭时静默失败，只记日志。"""
    w = _WIN.get("w")
    if not w:
        log("[push] 窗口还没就绪，跳过推送")
        return False
    try:
        payload = json.dumps(obj, ensure_ascii=False)
        w.evaluate_js("window.__push && window.__push(%s);" % payload)
        return True
    except Exception:
        log("[push] evaluate_js 失败\n" + traceback.format_exc())
        return False


def refresh_state():
    with _RF_LOCK:
        return dict(_RF_STATE)


def start_refresh(reason="manual", light=False):
    """后台跑一次取数，完事把快照推给前端。已经在跑就直接返回 False。

    light=True 由自动刷新使用，跳过喵喵状态的重复网络拉取。
    """
    with _RF_LOCK:
        if _RF_STATE["n"] > 0:
            return False
        _RF_STATE["n"] = 1
        _RF_STATE["reason"] = reason

    def work():
        t0 = time.time()
        try:
            # 0.9.11：手动/boot 刷新先把上次快照垫上去，界面立刻有数看，
            # 真实取数完再推第二帧覆盖。取数语义没变，只是不让眼睛干等。
            if reason in ("manual", "boot"):
                try:
                    _prev = load_snap_cache()
                    if _prev and _prev.get("rows"):
                        _prev["from_cache"] = True
                        _prev["refreshing"] = True
                        push_to_front({"type": "snapshot", "snapshot": _prev,
                                       "partial": True})
                        log("[refresh] %s 先推缓存帧 asof=%s，真实数据随后覆盖"
                            % (reason, _prev.get("fetched_at") or "?"))
                except Exception:
                    log("[refresh] 推缓存帧失败\n" + traceback.format_exc())
            snap = build_snapshot(light=light)
            t_build = time.time() - t0
            snap["from_cache"] = False
            snap["light"] = bool(light)
            snap["fetched_at"] = time.strftime("%m-%d %H:%M:%S")
            save_snap_cache(snap)
            t_save = time.time() - t0 - t_build
            push_to_front({"type": "snapshot", "snapshot": snap})
            t_push = time.time() - t0 - t_build - t_save
            with _RF_LOCK:
                _RF_STATE["last_ok"] = time.time()
                _RF_STATE["last_err"] = ""
            log("[refresh] %s%s ok %.2fs rows=%d models=%d [build %.2f / 落盘 %.2f / 推送 %.2f]"
                % (reason, "(light)" if light else "", time.time() - t0,
                   len(snap.get("rows") or []), len(snap.get("models") or []),
                   t_build, t_save, t_push))
            log("[refresh] %s 分段 credits=%.2fs buddy=%s"
                % (reason, float(_SEG.get("credits") or 0), _SEG.get("buddy") or "?"))
        except Exception as e:
            msg = "%s: %s" % (type(e).__name__, e)
            with _RF_LOCK:
                _RF_STATE["last_err"] = msg
            log("[refresh] %s 失败 %s\n%s" % (reason, msg, traceback.format_exc()))
            push_to_front({"type": "error", "error": msg})
        finally:
            with _RF_LOCK:
                _RF_STATE["n"] = 0

    threading.Thread(target=work, name="refresh", daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# Windows 窗口操作：绕开 pywebview 的 GUI 队列，直接对 HWND 下手
# ---------------------------------------------------------------------------
def _panel_hwnd():
    """找本进程里标题含 workmom 的可见顶层窗口。置顶不走 pywebview 的 on_top，
    免得它挤 GUI 队列把 js 桥卡住（实测启动阶段会卡到 CDP 调用超时）。"""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    pid = os.getpid()
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            wpid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            if wpid.value != pid:
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if "workmom" in (buf.value or "").lower():
                found.append(hwnd)
        except Exception:
            pass
        return True

    user32.EnumWindows(_cb, 0)
    return found[0] if found else None


def _win32_topmost(on):
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                    ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.SetWindowPos.restype = wintypes.BOOL
    hwnd = _panel_hwnd()
    if not hwnd:
        raise RuntimeError("没找到面板窗口句柄")
    HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
    SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
    ok = user32.SetWindowPos(hwnd, HWND_TOPMOST if on else HWND_NOTOPMOST,
                             0, 0, 0, 0,
                             SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
    if not ok:
        raise RuntimeError("SetWindowPos 返回失败")
    return hwnd


# 0.9.2：一键收起（窗口卷成一条标题栏）
_COLLAPSE = {"on": False, "rect": None}


def _win32_rect(hwnd):
    import ctypes
    from ctypes import wintypes
    r = wintypes.RECT()
    if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r)):
        raise RuntimeError("GetWindowRect 返回失败")
    return int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top)


def _win32_client(hwnd):
    """客户区尺寸：窗口外框高 - 客户区高 = 标题栏+边框，收起时要减掉它。"""
    import ctypes
    from ctypes import wintypes
    r = wintypes.RECT()
    if not ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(r)):
        raise RuntimeError("GetClientRect 返回失败")
    return int(r.right - r.left), int(r.bottom - r.top)


def _win32_move(x, y, w, h):
    """直接改窗口矩形：不挤 GUI 队列，也不经过 pywebview 的属性 setter（那会撞桥）。"""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                    ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.SetWindowPos.restype = wintypes.BOOL
    hwnd = _panel_hwnd()
    if not hwnd:
        raise RuntimeError("没找到面板窗口句柄")
    SWP_NOZORDER, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0004, 0x0010, 0x0040
    ok = user32.SetWindowPos(hwnd, 0, int(x), int(y), int(w), int(h),
                             SWP_NOZORDER | SWP_NOACTIVATE | SWP_SHOWWINDOW)
    if not ok:
        raise RuntimeError("SetWindowPos 返回失败")
    return hwnd


# ---------------------------------------------------------------------------
# js_api
# ---------------------------------------------------------------------------
class Api(object):
    def __init__(self):
        self.t0 = time.time()
        self.last_beat = time.time()
        self.beat_count = 0
        self.closed = False
        self.reloads = 0
        self._busy = False
        self._state = {"busy": False, "msg": "就绪", "kind": "ok", "need_reload": False}
        self._slock = threading.Lock()
        self._busy_guard = threading.Lock()

    # ---- 状态通道 ----
    def _set_state(self, busy=None, msg=None, kind=None, need_reload=None):
        with self._slock:
            if busy is not None:
                self._state["busy"] = busy
            if msg is not None:
                self._state["msg"] = msg
            if kind is not None:
                self._state["kind"] = kind
            if need_reload is not None:
                self._state["need_reload"] = need_reload

    def get_state(self):
        with self._slock:
            return dict(self._state)

    # ---- 心跳 ----
    def heartbeat(self):
        self.last_beat = time.time()
        self.beat_count += 1
        return True

    def log(self, msg):
        log("[ui] " + str(msg)[:4000])
        return True

    # ---- 数据 ----
    def get_snapshot(self):
        """先给上次落盘的快照，窗口秒开；联网取数交给 start_refresh 后台跑。"""
        snap = load_snap_cache()
        if isinstance(snap, dict):
            snap["from_cache"] = True
            return snap
        return None

    def refresh(self, reason="manual"):
        """不阻塞：立刻返回上次快照，同时后台拉最新，好了推过来。

        reason="auto"（或「自动」）走轻量取数，复用喵喵缓存，给面板自动刷新用；
        其余按手动处理，走完整取数。
        """
        mode = "auto" if str(reason).lower() in ("auto", "自动") else "manual"
        snap = load_snap_cache()
        if isinstance(snap, dict):
            snap["from_cache"] = True
        started = start_refresh(mode, light=(mode == "auto"))
        return {"ok": True, "started": started, "reason": mode,
                "busy": refresh_state().get("n", 0) > 0,
                "snapshot": snap}

    def refresh_status(self):
        return refresh_state()

    # ---- 切号：和旧面板同一个 seamless_switch ----
    def switch_account(self, uid):
        if not uid:
            return {"started": False, "error": "uid 空"}
        if self._busy:
            return {"started": False, "error": "已经在跑一个动作了"}
        self._busy = True
        name = nick_of(uid)
        threading.Thread(target=self._switch_worker, args=(uid, name), daemon=True).start()
        return {"started": True}

    def _switch_worker(self, uid, name):
        try:
            self._set_state(busy=True, msg="1/3 备份当前登录态 → 写 %s 的登录文件……" % name, kind="warn")
            log("[switch] 开始切号 → %s" % name)
            ok, info = WM.seamless_switch(uid, source="panel_click")
            if not ok:
                info = info if isinstance(info, dict) else {}
                tgt = plain_str(info.get("nickname")) or name
                if info.get("busy"):
                    msg = ("✘ 没切：%s 正在被别的动作切（或守护正在自动换号），"
                           "同时写登录位会互相踩，已拦下。等它跑完再点。" % tgt)
                elif info.get("rhythm"):
                    msg = ("✘ 没切：切太勤了，%ds 后再切。连续快速登录多个号会被上游"
                           "判成批量登录，节律闸先替你挡住（真急着切可以长按强制切号）。"
                           % int(info.get("wait_s") or 0))
                elif info.get("need_relogin"):
                    msg = ("✘ 没切：%s 的快照登录态已被服务端注销，写回去你现在就掉线，已拦住。"
                           "要切它，先在客户端里重新登录这个号。" % tgt)
                else:
                    msg = "无感切号没成：%s —— 想走老路就点「重启 WB(兜底)」" % str(
                        info.get("error") or info)[:150]
                log("[switch] 失败：%s" % msg)
                self._set_state(busy=False, msg=msg, kind="err", need_reload=False)
                return

            tgt = plain_str(info.get("nickname")) or name
            self._set_state(busy=True, msg="2/3 页面已切到 %s（%s），反代 CDP 会自动重连……"
                            % (tgt,
                               "跳过" if info.get("skipped") else
                               ("daemon" if info.get("fallback") else "自研刷新")), kind="warn")
            time.sleep(1.5)
            try:
                ok2 = D.port_alive()
            except Exception:
                ok2 = False
            self._set_state(busy=True, msg="3/3 反代 %s" % ("在线，切号完成" if ok2 else "离线（点右上角重启 WB 或手动启反代）"),
                            kind="ok" if ok2 else "warn")
            msg = "✔ 切好了：现在用 %s（%s）。模型仍是 %s，没被换掉。" % (
                name, (info.get("secs") or 0), (WM.active_model() or ""))
            if isinstance(info, dict) and info.get("obs_warn"):
                msg = "△ 切到 %s 了，但 WB 内部没认账：%s" % (
                    name, str(info.get("obs_warn"))[:150])
                log("[switch] " + msg)
                self._set_state(busy=False, msg=msg, kind="err", need_reload=True)
                return
            log("[switch] " + msg)
            self._set_state(busy=False, msg=msg, kind="ok", need_reload=True)
        except Exception as e:
            log("[switch] 炸了\n" + traceback.format_exc())
            self._set_state(busy=False, msg="切号过程炸了: %s: %s" % (type(e).__name__, e),
                            kind="err", need_reload=False)
        finally:
            self._busy = False

    # =======================================================================
    # 批2：统一动作框架
    # 一切耗时的动作都走这里——后台线程跑，busy 期间按钮置灰，跑完推给前端。
    # 好处：pywebview 的 js_api 调用不会被长任务卡死，面板也不会“点了没反应”。
    # =======================================================================
    def _act(self, key, fn, busy_msg):
        if A is None:
            return {"ok": False, "error": "批2 动作层没载入（panel_actions 导入失败），看日志"}
        if self._busy:
            return {"ok": False, "error": "上一个动作还在跑，等它干完"}
        self._busy = True
        self._set_state(busy=True, msg=busy_msg, kind="busy", need_reload=False)

        def worker():
            try:
                log("[act:%s] 开始" % key)
                res = fn() or {}
                ok = bool(res.get("ok", True))
                msg = str(res.get("msg") or ("完成" if ok else "失败"))
                log("[act:%s] %s" % (key, msg))
                push_to_front({"type": "action", "key": key, "ok": ok, "msg": msg,
                               "payload": res.get("payload"),
                               "reload": bool(res.get("reload"))})
                self._set_state(busy=False, msg=msg, kind="ok" if ok else "err",
                                need_reload=bool(res.get("reload")))
            except Exception as e:
                log("[act:%s] 炸了\n%s" % (key, traceback.format_exc()))
                msg = "%s 失败: %s: %s" % (busy_msg, type(e).__name__, e)
                push_to_front({"type": "action", "key": key, "ok": False, "msg": msg})
                self._set_state(busy=False, msg=msg, kind="err", need_reload=False)
            finally:
                self._busy = False

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "started": True, "msg": busy_msg}

    def _sync(self, fn):
        """只读小动作：同步返回，不占 busy 锁（打开弹窗要立刻有东西看）。"""
        if A is None:
            return {"ok": False, "error": "批2 动作层没载入"}
        try:
            return fn() or {}
        except Exception as e:
            log("[sync] 失败\n" + traceback.format_exc())
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    # ---- 模型体检：allow_switch=False，绝不自动把当前模型换掉 ----
    def model_check(self):
        return self._act("model_check", A.do_model_check if A else None, "正在体检模型（不给切）…")

    # ---- 模型清单 / 刷新目录+探活 ----
    def models_list(self):
        return self._sync(A.models_payload)

    def refresh_models(self):
        return self._act("refresh_models", A.do_refresh_models, "读模型目录 + 逐个探活（20~30 秒）…")

    # ---- DSH 模型桥（0.9.7）：把 workmom 反代模型加/换/删进 DSH ----
    def dsh_snapshot(self, profile=None, provider=None):
        return self._sync(lambda: A.dsh_snapshot(profile, provider))

    def dsh_apply(self, add=None, replace=None, remove=None, provider=None, profile=None):
        return self._sync(lambda: A.do_dsh_apply(add, replace, remove, provider, profile))

    def dsh_probe(self, ids=None, provider=None, profile=None, limit=6):
        return self._sync(lambda: A.do_dsh_probe(ids, provider, profile, limit))

    def dsh_restart(self):
        return self._act("dsh_restart", A.do_dsh_restart, "正在重启 DSH（10~25 秒）…")

    def dsh_restore(self, backup=None, profile=None):
        return self._sync(lambda: A.dsh_restore(backup, profile))

    def dsh_backups(self):
        return self._sync(lambda: A.dsh_backups())
    def dsh_relay(self):
        return self._sync(lambda: A.dsh_relay_list())
    def dsh_whitelist(self):
        return self._sync(lambda: A.dsh_whitelist())
    def dsh_whitelist_add(self, ids=None, dry_run=False, to_dsh=False, provider=None, profile=None):
        return self._act("dsh_wl_add",
                         lambda: A.do_dsh_whitelist_add(ids, dry_run, to_dsh, provider, profile),
                         "探活 + 写白名单（每个模型 5~40 秒）…")
    def dsh_selftest(self, front="?"):
        return self._sync(lambda: A.dsh_selftest(front))

    # ---- 成长中心（抽奖/接任务/盲盒/首喵）----
    def growth(self):
        return self._act("growth", A.do_growth, "逐号跑成长中心（抽奖+任务+盲盒+首喵）…")

    # ---- 每日积分 / Token 用量 / 积分汇总 ----
    def credit_daily(self, days=7):
        try:
            days = max(1, min(90, int(days)))
        except Exception:
            days = 7
        return self._sync(lambda: A.credit_daily_payload(days))

    def token_stats(self, days=30):
        try:
            days = max(1, min(180, int(days)))
        except Exception:
            days = 30
        return self._sync(lambda: A.token_stats_payload(days))

    def credit_sync(self, days=7):
        # 现拉官方账单要扫全部账号，十几秒到一分钟，必须后台跑
        try:
            days = max(1, min(90, int(days)))
        except Exception:
            days = 7
        return self._act("credit_sync", lambda: A.credit_sync(days),
                         "拉官方积分账单（逐个账号，十几秒到一分钟）…")

    def credit_summary(self):
        # 现扫账号库 + 拉各号积分，十几秒起步，必须后台跑；同步会把整个界面卡住
        return self._act("credit_summary", A.credit_summary_payload, "汇总各号积分到期…")

    # ---- 逐号保活 ----
    def keepchat_preview(self):
        return self._sync(A.keepchat_preview)

    def keepchat(self):
        return self._act("keepchat", A.do_keepchat, "给每个号发保活消息…")

    # ---- 领今日积分 ----
    def claim_all(self):
        return self._act("claim", A.do_claim, "逐号领今日积分…")

    # ---- 额度巡检 ----
    def sweep(self, hard=False):
        return self._act("sweep", lambda: A.do_sweep(bool(hard)),
                         "额度巡检（硬探，忽略失败节流，可能要几分钟）…" if hard else "额度巡检…")

    # ---- 喵喵 ----
    def cat(self, mode="depart"):
        m = "claim" if str(mode) == "claim" else "depart"
        return self._act("cat_" + m, lambda: A.do_cat(m),
                         "只领喵喵奖励（逐号）…" if m == "claim" else "派喵喵去旅行 + 到站领奖…")

    # ---- 重启客户端 ----
    def restart_wb(self):
        return self._act("restart_wb", A.do_restart_wb, "重启客户端（20~90 秒）…")

    # ---- 清客户端登出标记（标记在 = WB 忽略登录文件，切号白切）----
    def clear_logout_marker(self):
        return self._act("clear_logout_marker", A.do_clear_logout_marker,
                         "清理登出标记…")

    def logout_marker_state(self):
        return self._sync(WM.logout_marker_state)

    # ---- 无感登录新号 ----
    def oauth(self):
        return self._act("oauth", A.do_oauth, "申请授权链接，等你在浏览器里登录…")

    # ---- 登录位快照 / 一键回滚（0.8.29 R2）----
    def snapshots(self):
        return self._sync(lambda: A.list_snapshots(20))

    def rollback(self, snap_id=""):
        return self._act("rollback", lambda: A.do_rollback(snap_id or ""),
                         "正在把登录位回滚到可用快照…")

    # ---- 稳定性汇总（0.8.29 R5/R6/R7）----
    def stability(self):
        """会话粘性 + 故障分布 + 时钟偏差，一次同步拿全。单项失败不影响其它项。"""
        def _one(fn, default):
            try:
                return fn()
            except Exception as e:
                return {"error": "%s: %s" % (type(e).__name__, str(e)[:120]), "_default": default}
        out = {}
        out["sessions"] = _one(lambda: WM.session_snapshot(12), {})
        out["faults"] = _one(lambda: WM.fault_stats(24), {})
        try:
            import wm_transport as _WT
            out["clock"] = _one(_WT.clock_snapshot, {})
        except Exception as e:
            out["clock"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
        # 0.8.29 R4/R8：幂等缓存与备用 provider（面板上要能看见有没有在生效）
        try:
            import wm_idem as _IDEM
            out["idem"] = _one(_IDEM.snapshot, {})
        except Exception as e:
            out["idem"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
        try:
            import wm_fallback as _FB2
            out["fallback"] = _one(_FB2.snapshot, {})
        except Exception as e:
            out["fallback"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
        return out

    # ---- 配置读写（省钱模型 / 巡检 / 保活）----
    def get_config(self):
        return self._sync(A.get_config)

    def set_config(self, key, val):
        return self._sync(lambda: A.set_config(key, val))

    def get_flags(self):
        return self._sync(A.get_flags)

    def set_flag(self, key, val):
        if str(key) == "auto_refresh_secs":
            try:
                val = max(30, min(3600, int(val)))
            except Exception:
                val = 120
        else:
            val = bool(val)
        return self._sync(lambda: A.set_flag(key, val))

    # ---- 一键反代：目标清单（只读，弹层立刻能画）+ 接入 / 断开（后台跑，避免卡界面）----
    def relay_targets(self):
        return self._sync(A.relay_targets)

    def relay_connect(self, key="dsh"):
        k = str(key or "").strip().lower()
        return self._act("relay_" + (k or "dsh"), (lambda: A.relay_connect(k)) if A else None,
                         "正在接入反代（必要时先拉起 18793）…")

    def relay_disconnect(self, key="dsh"):
        k = str(key or "").strip().lower()
        return self._act("relay_" + (k or "dsh"), (lambda: A.relay_disconnect(k)) if A else None,
                         "正在断开还原…")

    # ---- 日志 ----
    def tail_log(self, n=300):
        return self._sync(lambda: A.tail_log(n))

    # ---- 窗口置顶（窗口形态跟系统，不改边框）----
    def set_top(self, on):
        on = bool(on)
        if _WIN.get("w") is None:
            return {"ok": False, "error": "窗口还没起来"}
        # 置顶一律走 Win32 SetWindowPos：pywebview 的 on_top setter 要挤 GUI 队列，
        # 放在启动流程里会跟桥的首次调用撞车，直接把 js→py 桥卡死（实测 CDP 调用 20s 超时）。
        def _worker():
            try:
                hwnd = _win32_topmost(on)
                log("[top] 置顶 = %s hwnd=%s" % (on, hwnd))
            except Exception:
                log("[top] 置顶设置失败\n" + traceback.format_exc())
                return
            try:
                A.set_flag("on_top", on)
            except Exception:
                log("[top] 写置顶标记失败\n" + traceback.format_exc())
        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "on_top": on, "msg": "已置顶" if on else "已取消置顶"}

    # ---- 一键收起：窗口卷成一条标题栏，再点一次原地还原 ----
    def set_collapsed(self, on=True, bar_h=46):
        """bar_h 是收起后留给网页的可视高度（顶栏高），外框会自动加回标题栏+边框。"""
        on = bool(on)
        try:
            bar_h = max(40, min(200, int(bar_h or 46)))
        except Exception:
            bar_h = 46
        try:
            hwnd = _panel_hwnd()
            if not hwnd:
                return {"ok": False, "error": "没找到面板窗口句柄"}
            if on:
                if not _COLLAPSE.get("on"):
                    _COLLAPSE["rect"] = _win32_rect(hwnd)
                x, y, w, h0 = _COLLAPSE["rect"]
                _cw, ch0 = _win32_client(hwnd)
                nc_h = max(0, h0 - ch0)
                target = bar_h + nc_h
                _win32_move(x, y, w, target)
                real = _win32_rect(hwnd)
                _c2, ch2 = _win32_client(hwnd)
                _COLLAPSE["on"] = True
                log("[collapse] 收起 目标外框高=%d(可视%d+边框%d) 实际=%d 客户区=%d"
                    % (target, bar_h, nc_h, real[3], ch2))
                limited = abs(real[3] - target) > 2
                return {"ok": True, "collapsed": True, "bar_h": bar_h,
                        "win_h": real[3], "client_h": ch2, "limited": limited}
            rect = _COLLAPSE.get("rect")
            _COLLAPSE["on"] = False
            _COLLAPSE["rect"] = None
            if not rect:
                # 没记录过展开尺寸（比如面板重启后先点了展开）：按保存的几何兜底
                gx, gy, gw, gh = load_geom()
                sw, sh = _screen_size()
                gx = gx if gx >= 0 else max(20, (sw - gw) // 2)
                gy = gy if gy >= 0 else max(20, (sh - gh) // 3)
                rect = (gx, gy, min(gw, max(1000, sw - 80)), min(gh, max(600, sh - 100)))
            x, y, w, h = rect
            _win32_move(x, y, w, h)
            log("[collapse] 展开 -> %dx%d @%d,%d" % (w, h, x, y))
            return {"ok": True, "collapsed": False, "w": w, "h": h}
        except Exception as e:
            log("[collapse] 失败\n" + traceback.format_exc())
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    def collapse_state(self):
        return {"ok": True, "collapsed": bool(_COLLAPSE.get("on")),
                "rect": list(_COLLAPSE.get("rect") or [])}

    # ---- 打开旧面板（回退通道）----
    def open_old_panel(self):
        try:
            import subprocess
            vbs = os.path.join(BASE, "run_panel.vbs")
            if not os.path.exists(vbs):
                return {"ok": False, "error": "run_panel.vbs 不存在"}
            # 0.8.6 防重入：并发锁 + 冷却窗 + 互斥体反查，三重拦住重复拉起
            if not _OLD_LOCK.acquire(blocking=False):
                log("[ui] 旧面板正在启动中，忽略重复请求")
                return {"ok": True, "skipped": True, "msg": "旧面板正在启动中"}
            try:
                now = time.time()
                if now - _OLD_LAST["at"] < OLD_PANEL_COOLDOWN:
                    log("[ui] 旧面板 %.1fs 前刚拉起过，忽略重复请求" % (now - _OLD_LAST["at"]))
                    return {"ok": True, "skipped": True, "msg": "旧面板刚启动过"}
                if _old_panel_running():
                    log("[ui] 旧 Tk 面板已在运行，跳过重复拉起")
                    return {"ok": True, "skipped": True, "msg": "旧面板已在运行"}
                subprocess.Popen(["wscript.exe", vbs], cwd=BASE,
                                 creationflags=0x08000000)  # CREATE_NO_WINDOW
                _OLD_LAST["at"] = now
                log("[ui] 拉起旧 Tk 面板")
                return {"ok": True}
            finally:
                _OLD_LOCK.release()
        except Exception as e:
            log("[ui] 拉起旧面板失败\n" + traceback.format_exc())
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    # ---- 窗口几何 ----
    def save_geom(self, x, y, w, h):
        try:
            os.makedirs(DATADIR, exist_ok=True)
            with open(GEOM_FILE, "w", encoding="utf-8") as f:
                json.dump({"x": int(x), "y": int(y), "w": int(w), "h": int(h)}, f)
            return True
        except Exception:
            log("[geom] 保存失败\n" + traceback.format_exc())
            return False


def load_geom():
    try:
        with open(GEOM_FILE, "r", encoding="utf-8") as f:
            g = json.load(f)
        return int(g.get("x", -1)), int(g.get("y", -1)), int(g.get("w", 1280)), int(g.get("h", 840))
    except Exception:
        return -1, -1, 1280, 840


def _geom_sampler(window):
    """每 5s 采一次窗口几何：closed 回调触发时窗口已销毁，window.x 取不到，
    这里留一份最后的有效值兜底（0.8.7 修「几何保存失败」）。"""
    while _WIN.get("w") is not None:
        try:
            g = {}
            for k in ("x", "y", "width", "height"):
                v = getattr(window, k, None)
                if isinstance(v, (tuple, list)):
                    v = v[0] if v else None
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    g[k] = int(v)
            if len(g) == 4:
                _WIN["geom"] = g
        except Exception:
            pass
        time.sleep(5)


def _win_state(window):
    """窗口是否可见/最小化。拿不到就当作"可见"（宁可不重载也别乱刷界面）。

    2026-12-19：面板每 27 秒自己 reload 一次的元凶就在这里——pywebview 的
    JS→Python 调用会排队，主线程稍忙就会攒出 12s 以上的空档，watchdog 当成
    "渲染进程假死"直接 location.reload()，reload 后又重新计数，于是无限循环。
    现在只在窗口真的可见时才允许重载，最小化/后台一律放过。
    """
    try:
        hwnd = None
        for attr in ("native_handle", "hwnd"):
            try:
                hwnd = getattr(window, attr, None)
                if hwnd:
                    break
            except Exception:
                hwnd = None
        if hwnd:
            import ctypes
            u = ctypes.windll.user32
            hwnd = int(hwnd)
            if u.IsWindow(hwnd):
                return bool(u.IsWindowVisible(hwnd)), bool(u.IsIconic(hwnd))
        m = getattr(window, "minimized", None)
        if isinstance(m, bool):
            return (not m), m
    except Exception:
        pass
    return True, False


def _watchdog(window, api):
    """渲染进程活着没：前端每 2s 调 heartbeat。

    判定阈值放到 45s（原 12s 太紧，主线程忙一下就会连攒好几个心跳空档）；
    窗口最小化/不可见时直接跳过判定；连续重载 3 次后进入 5 分钟冷却，
    不再"清零计数 + sleep 30"那样无限循环刷界面。
    """
    GAP_LIMIT = 45.0
    COOLDOWN = 300.0
    time.sleep(6)
    api._last_reload_at = 0.0
    while not api.closed:
        time.sleep(5)
        try:
            gap = time.time() - api.last_beat
            if gap <= GAP_LIMIT:
                if api.reloads and gap < 6:
                    api.reloads = 0          # 心跳恢复正常，重新计数
                continue
            visible, iconic = _win_state(window)
            if not visible or iconic:
                # 用户看不见的时候不折腾，等他切回来再说
                api.last_beat = time.time()
                api.reloads = 0
                continue
            now = time.time()
            if now - getattr(api, "_last_reload_at", 0.0) < COOLDOWN:
                api.last_beat = time.time()
                continue
            api.reloads += 1
            log("[watchdog] ✘ 前端心跳断了 %.0fs（心跳总数 %d），第 %d 次尝试重载"
                % (gap, api.beat_count, api.reloads))
            if api.reloads <= 3:
                try:
                    window.evaluate_js("location.reload()")
                    api.last_beat = time.time()
                except Exception:
                    log("[watchdog] 重载失败\n" + traceback.format_exc())
            else:
                log("[watchdog] 已重载 3 次仍无心跳，进入 %.0f 秒冷却（界面若白屏，请看这里）"
                    % COOLDOWN)
                api.reloads = 0
                api._last_reload_at = time.time()
                api.last_beat = time.time()
        except Exception:
            log("[watchdog] 异常\n" + traceback.format_exc())


def _screen_size():
    """取主屏分辨率，用来算居中位置。"""
    try:
        import ctypes
        u = ctypes.windll.user32
        try:
            u.SetProcessDPIAware()
        except Exception:
            pass
        sw, sh = int(u.GetSystemMetrics(0)), int(u.GetSystemMetrics(1))
        if sw > 200 and sh > 200:
            return sw, sh
    except Exception:
        log("[boot] 取屏幕尺寸失败\n" + traceback.format_exc())
    return 1920, 1080


def _ensure_visible(window, tag=""):
    """兜底显示：pywebview 在 WinForms 消息循环未跑起来前调过 Show，
    实测会出现"窗口对象在、但 IsWindowVisible=False"的情况（远程桌面下尤其明显）。
    这里在页面加载后主动再 show 一次，并把结果写进日志，避免用户以为程序没启动。"""
    for i in range(5):
        time.sleep(0.6)
        try:
            window.show()
            log("[boot] 主动显示窗口第 %d 次成功%s" % (i + 1, tag))
            return True
        except Exception as e:
            log("[boot] 主动显示窗口第 %d 次失败：%s: %s" % (i + 1, type(e).__name__, e))
    log("[boot] ✘ 主动显示窗口连续 5 次失败，窗口可能是隐藏状态")
    return False


def _stamp_assets():
    """给 index.html 里的 css/js 引用打上 ?v=VERSION，破掉 WebView2 的静态缓存。

    pywebview 会把 web/ 当静态站点伺服，style.css / app.js 会被 WebView2 缓存；
    以前改完前端重启面板看不到变化，就是被旧缓存顶掉了。每次发版 bump VERSION 即可。

    0.8.19 起改成纯字节处理：历史上有过 index.html 被写坏（个别 UTF-8 字符丢尾字节），
    整体按 utf-8 解码直接抛 UnicodeDecodeError，打戳静默失败、前端继续吃旧缓存，
    顺带把 DOM 结构也搞坏（闭合标签被吃 → render 拿不到元素）。打戳只碰 href/src 的
    ASCII 片段，跟文件编码无关，所以这里按 bytes 正则处理，同时做一次编码体检。
    """
    try:
        with open(INDEX_HTML, "rb") as f:
            raw = f.read()
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError as _e:
            log("[boot] !! index.html 编码不合法（%s）— 已按字节继续打戳，建议从 git 恢复该文件" % _e)
        rep = b'\\1?v=' + VERSION.encode("ascii", "ignore") + b'"'
        new = re.sub(rb'(href="style\.css)(\?v=[0-9A-Za-z.\-]+)?"', rep, raw)
        new = re.sub(rb'(src="app\.js)(\?v=[0-9A-Za-z.\-]+)?"', rep, new)
        new = re.sub(rb'(src="dsh\.js)(\?v=[0-9A-Za-z.\-]+)?"', rep, new)
        if new != raw:
            tmp = INDEX_HTML + ".stamp.tmp"
            with open(tmp, "wb") as f:
                f.write(new)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, INDEX_HTML)
            log("[boot] 前端资源版本戳 -> v%s" % VERSION)
        else:
            log("[boot] 前端资源版本戳已是 v%s" % VERSION)
    except Exception:
        log("[boot] ✘ 资源版本戳失败\n" + traceback.format_exc())


def main():
    log("=" * 60)
    log("[boot] workmom HTML 面板 v%s 启动 · python=%s" % (VERSION, sys.version.split()[0]))
    if not os.path.exists(INDEX_HTML):
        log("[boot] ✘ 找不到 %s" % INDEX_HTML)
        raise SystemExit(2)
    _stamp_assets()
    try:
        os.makedirs(WEBVIEW_DATA, exist_ok=True)
    except Exception:
        pass

    import webview

    api = Api()

    # 长耗时动作（无感登录轮询等）的中间进度通道：动作层只能写日志，页面看不到，
    # 用户就会以为「点了没反应」。这里把进度推成 notice 消息，页面直接显示在状态栏。
    if A is not None:
        try:
            A.set_progress_hook(lambda m, lv="info": push_to_front(
                {"type": "notice", "msg": str(m), "level": str(lv or "info")}))
            log("[boot] 动作层进度通道已接通")
        except Exception:
            log("[boot] 动作层进度通道接通失败\n" + traceback.format_exc())

    x, y, w, h = load_geom()
    log("[boot] 保存的窗口几何 x=%s y=%s w=%s h=%s" % (x, y, w, h))
    # x/y 为 -1 表示"没存过"，改成具体居中坐标：把 -1 交给 WinForms 会导致
    # Location=(-1,-1) 且窗口不显示（实测 IsWindowVisible=False）
    sw, sh = _screen_size()
    w = min(int(w or 1300), max(1000, sw - 80))
    h = min(int(h or 880), max(600, sh - 100))
    if x is None or y is None or int(x) < 0 or int(y) < 0:
        x = max(20, (sw - w) // 2)
        y = max(20, (sh - h) // 3)
    x, y = int(x), int(y)
    log("[boot] 实际窗口位置 x=%s y=%s w=%s h=%s（屏幕 %sx%s）" % (x, y, w, h, sw, sh))

    window = webview.create_window(
        "workmom · 账号面板 %s" % VERSION,
        url=_boot_html(),
        js_api=api,
        width=w, height=h, x=x, y=y,
        min_size=(1000, 60),   # 0.9.2：高度下限放到 60，收起才能卷成一条工具栏（原来 600 会把收起顶回去）
        resizable=True,
        background_color="#f4f5f7",
        text_select=False,
    )

    def _on_closed():
        api.closed = True
        _WIN["w"] = None
        # 0.8.7：pywebview 在 closed 回调里取 window.x/y/width/height 时，底层
        # get_position(self.uid) 已经返回 None（窗口销毁了），直接解包必炸
        # 「cannot unpack non-iterable NoneType」。改成逐项取、取不到回落上次缓存。
        try:
            g = dict(_WIN.get("geom") or {})
            for k in ("x", "y", "width", "height"):
                try:
                    v = getattr(window, k, None)
                except Exception:
                    v = None
                if isinstance(v, (tuple, list)):
                    v = v[0] if v else None
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    continue
                g[k] = int(v)
            if all(k in g for k in ("x", "y", "width", "height")):
                api.save_geom(g["x"], g["y"], g["width"], g["height"])
                log("[boot] 窗口关闭，几何已保存 %s" % g)
            else:
                log("[boot] 窗口已销毁，几何取不到，沿用上次缓存 %s" % (g or "无"))
        except Exception:
            log("[boot] 几何保存失败（已忽略，不影响退出）\n" + traceback.format_exc())

    def _on_loaded():
        log("[boot] 页面已加载")
        _WIN["w"] = window
        # 兜底显示：日志能证明窗口是否真的可见，避免"启动了却看不见"
        threading.Thread(target=_ensure_visible, args=(window, " (loaded)"), daemon=True).start()
        threading.Thread(target=_geom_sampler, args=(window,), daemon=True).start()
        # 页面就绪后立刻在后台拉一次最新数据；前端先渲染缓存快照，不会白等 10 秒
        threading.Timer(0.4, lambda: start_refresh("boot")).start()

    try:
        window.events.closed += _on_closed
        window.events.loaded += _on_loaded
    except Exception:
        log("[boot] 事件挂载失败\n" + traceback.format_exc())

    threading.Thread(target=_watchdog, args=(window, api), daemon=True).start()

    debug = os.environ.get("WORKMOM_PANEL_DEBUG") == "1"
    # 远程调试端口只在自检时开（tools/cdp_probe.py 用），平时不开
    if _CDP_PORT.isdigit():
        try:
            import webview as _wv
            _wv.settings["REMOTE_DEBUGGING_PORT"] = int(_CDP_PORT)
            log("[boot] CDP 远程调试端口已开: %s" % _CDP_PORT)
        except Exception:
            log("[boot] CDP 端口设置失败\n" + traceback.format_exc())

    # 0.8.31：任务栏图标
    #   1) SetCurrentProcessExplicitAppUserModelID 给本进程一个独立身份，否则
    #      Windows 会把任务栏按钮归并到 pythonw.exe 分组、沿用它的 Python 图标；
    #   2) pywebview winforms 后端读 _state['icon']，start(icon=...) 会赋给 Form.Icon
    #      （WM_SETICON），窗口和任务栏按钮同时生效。
    _start_kwargs = {}
    if os.path.isfile(ICON_FILE):
        try:
            import ctypes as _ct
            _ct.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
            log("[boot] AppUserModelID 已设为 %s" % APP_USER_MODEL_ID)
        except Exception:
            log("[boot] AppUserModelID 设置失败（不影响启动）\n" + traceback.format_exc())
        _start_kwargs["icon"] = ICON_FILE
        log("[boot] 窗口图标使用 %s" % ICON_FILE)
    else:
        log("[boot] 未找到图标文件 %s，沿用默认 Python 图标" % ICON_FILE)

    try:
        webview.start(gui="edgechromium", debug=debug,
                      private_mode=False, storage_path=WEBVIEW_DATA,
                      **_start_kwargs)
    except Exception:
        log("[boot] ✘ webview.start 失败\n" + traceback.format_exc())
        raise
    log("[boot] 退出")


_PANEL_LOCK = None


def _single_instance_guard():
    """新面板自己的单实例锁（0.8.6）。

    以前只有旧 Tk 面板有锁，新面板没有：双击两次图标、或者开机脚本和手动各拉
    一次，就会同时挂两个 HTML 窗口——和"两个框体又消失"是同一类症状。
    这里用独立互斥体名，和旧面板的 Local\\workmom_dashboard_panel 互不干扰。
    """
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.restype = wintypes.HANDLE
        k.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        h = k.CreateMutexW(None, False, "Local\\workmom_panel_html")
        if not h:
            return True
        if ctypes.get_last_error() == 183:          # ERROR_ALREADY_EXISTS
            return None
        return h
    except Exception:
        return True


if __name__ == "__main__":
    _PANEL_LOCK = _single_instance_guard()
    if _PANEL_LOCK is None:
        log("[boot] 已有面板实例在运行，本次启动自动退出")
        sys.exit(0)
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        log("[boot] ✘ 启动崩了\n" + traceback.format_exc())
        raise
