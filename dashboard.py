# -*- coding: utf-8 -*-
"""
workmom —— WorkBuddy 账号 / 模型 总控面板

功能（全部自研，不依赖 WorkDaddy 桌面 UI）：
  · 无感登录 WorkBuddy 账号：面板里点「+ 无感登录新号」，浏览器授权完自动入库
  · 无感切换账号：双击账号行，写登录文件 + CDP 刷新页面，不重启 WorkBuddy
  · 自动领积分：启动时自动补领今日积分，也可一键领全部 / 双击单号领
  · 模型切换：双击模型行即切模型，与账号完全解耦
        —— 模型状态存 data/model_state.json，切账号不动它
        —— 账号状态是 WB 登录文件，切模型不动它
        结果：选完模型，切哪个号都是这个模型；选完账号，换哪个模型都还在这个号
  · 积分有效期（0.6.0）：余额按到期日分段解析，面板显示每号「积分最近到期」并按近远分级；
        顶部统计 24h / 7d 内到期积分；「积分到期分布」弹窗看分桶与明细
  · 喵喵旅行（0.6.0）：「一键派喵喵旅游」把各号的喵喵派去成长中心，
        「领喵喵礼物」领回站礼物；账号表「喵旅行」列显示在家 / 旅行中 X 分钟 / 可领

数据源：workmom 自己的 data/credit-live-cache.json（积分分段与到期）、
        data/credit-usage.db + rate_limit_ledger.json + 反代 /relay_state + data/*.json。
        0.6.0 起积分由 workmom 直接向上游查询，不再只读复用 WorkDaddy 的缓存
"""
import json
import os
import queue
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import workmom_core as WM          # 账号 / 密钥 / 切号 / 签到 / 登录 / 模型状态

# 0.7.0 T0 移植：成长中心 / 积分日账 / Token 统计 / 逐号保活 / 刷新模型目录
try:
    import workmom_extras as X
except Exception as _e:            # 缺这个模块面板照常开，只是新按钮会提示不可用
    X = None
    X_ERR = "%s: %s" % (type(_e).__name__, _e)
else:
    X_ERR = ""

_FB_TIPS = (
    ("adoption agreement", "需先在客户端同意领养协议"),
    ("energy", "能量不够"),
    ("already", "已有 Buddy"),
    ("not arrived", "旅行还没回来"),
)


def _short_brief(txt):
    """把 models_brief 压缩成一行短标签：模型：可用 21｜未验 6｜目录 42 个"""
    s = str(txt or "")
    keep = []
    for part in s.split("｜"):
        part = part.strip()
        if part.startswith("目录"):
            part = part.split("（")[0].strip()
        if part.startswith(("可用", "未验", "不可用", "直连不支持", "目录")):
            keep.append(part)
    return ("模型：" + "｜".join(keep)) if keep else s


def _fb_tip(err):
    """成长中心/首喵的英文业务报错翻成人话，避免弹窗里一列英文。"""
    e = str(err or "")
    low = e.lower()
    for k, v in _FB_TIPS:
        if k in low:
            return v
    return e[:16]

WD = WM.cfg().get("wd_dir") or ""     # WorkDaddy 目录（可选），留空则该部分数据不展示
CREDIT_CACHE = os.path.join(WD, "data", "account-credit-cache.json") if WD else ""
USAGE_DB = os.path.join(WD, "data", "credit-usage.db") if WD else ""
LEDGER = os.path.join(BASE, "rate_limit_ledger.json")
STATE = os.path.join(BASE, "guard_state.json")   # 与 workmom_guard.py 的 STATE_FILE 保持一致
PORT = int(WM.cfg().get("relay_port") or 18793)
RELAY = "http://127.0.0.1:%d/relay_state" % PORT

ACCOUNTS = []          # [(uid, 显示名)]
NAME = {}


def display_name(rec):
    nm = (rec.get("nickname") or "").strip()
    if nm:
        return nm
    ph = (rec.get("phone") or "").strip()
    if ph:
        return "***" + ph[-4:] if len(ph) >= 4 else ph
    return (rec.get("uid") or "")[:8]


def sync_accounts():
    """从 workmom 自己的账号库（accounts/*.info）拉列表，昵称是解密出来的真名。"""
    global ACCOUNTS, NAME
    rows = WM.list_accounts()
    ACCOUNTS = [(r["uid"], display_name(r)) for r in rows]
    NAME = {u: n for u, n in ACCOUNTS}
    return len(ACCOUNTS)


# 0.6.0：整套配色对标 WorkDaddy 面板（暗色 + 紫色主色），避免两套工具观感割裂
BG = "#f4f5f7"        # 窗口底色：浅灰白
PANEL = "#ffffff"     # 表格 / 卡片底：纯白
HEAD = "#e8ebf0"      # 表头 / 按钮底：浅灰
FG = "#1d2129"        # 主文字：近黑
MUTED = "#6b7280"     # 次要文字：中灰
GREEN = "#15803d"     # 正常 / 可用
RED = "#d13438"       # 限流 / 异常
YELLOW = "#b26a00"    # 临近到期
BLUE = "#1a56db"      # 模型 / 链接
ACCENT = "#6455d6"    # 品牌紫
CYAN = "#0e7490"      # 30天内到期
LINE = "#d0d5dd"      # 分隔线 / 选中底

# 0.8.10 到期紧迫度配色：照 WorkDaddy，只保留一个主绿，不分色相
# 与 web/style.css 的 --credit-theme / --credit-label 同一口径，改一处要同步另一处
CREDIT_GREEN = "#22c55e"   # WorkDaddy --wbs-primary，积分条与到期文字主色
CREDIT_TEXT = "#8a8f99"    # WorkDaddy --wb-color-text-secondary，到期文字次要灰
COOL_INDIGO = CREDIT_TEXT  # 兼容旧引用：已过期以外的常规档位统一中性灰
COOL_BLUE = CREDIT_TEXT
COOL_CYAN = CREDIT_TEXT
COOL_LT_CYAN = CREDIT_TEXT
COOL_TEAL = CREDIT_TEXT
COOL_LT_GREEN = CREDIT_GREEN

# 0.7.5 圆角按钮的软形态 / 禁用态配色（直角换成圆弧后需要一套中性色把层次拉开）
SOFT = "#f1f3f7"      # 软按钮底色（标题栏小按钮 / 菜单按钮）
SOFT_HOVER = "#e5e8ef"  # 软按钮悬停
DIS_BG = "#f2f4f7"    # 禁用底
DIS_EDGE = "#e6e9ef"  # 禁用描边
DIS_FG = "#aeb4bf"    # 禁用文字


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


CREDIT_STALE = set(); CREDIT_ASOF = {}
CREDIT_INFO = {}     # uid -> {credits, segments, nearestExpiry, days, unlimited, at, stale}
BUDDY_INFO = {}      # uid -> buddy_probe 结果（0.6.0：喵喵旅行状态）
BUDDY_AT = {"at": 0}


def load_credits(budget=None):
    """实时余额优先（官方 get-user-resource），取不到才回落 WorkDaddy 旧缓存。

    0.6.0 起同时把每个账号的积分段（余量 + 到期时间）带出来，写进 CREDIT_INFO，
    面板据此展示「最近到期」列与到期分布，口径对齐 WorkDaddy credit-segments.js。
    0.8.20：budget 秒是整批硬预算，到点未回的号直接按 stale 处理，用旧值顶上。
    """
    out = {}; stale = set(); asof = {}; info = {}
    try:
        if budget is None:
            many = WM.fetch_credits_many([u for u, _n in ACCOUNTS])
        else:
            many = WM.fetch_credits_many([u for u, _n in ACCOUNTS], budget=budget)
    except Exception:
        many = {}
    for uid, _n in ACCOUNTS:
        r = many.get(uid) or {}
        c = r.get("credits")
        if isinstance(c, (int, float)):
            out[uid] = float(c); asof[uid] = int(r.get("at") or 0)
            segs = r.get("segments") or []
            ne = r.get("nearestExpiry")
            if ne is None and segs:
                ne = WM.nearest_expiry(segs)
            info[uid] = {"credits": float(c), "segments": segs, "nearestExpiry": ne,
                         "days": WM.credit_expiry_days(ne) if ne else None,
                         "unlimited": bool(r.get("unlimited")), "at": asof[uid],
                         "stale": False, "from": r.get("from") or ""}
        else:
            stale.add(uid)
    old = read_json(CREDIT_CACHE, {})
    for u in stale:
        v = old.get(u); c = (v.get("credits") if isinstance(v, dict) else None)
        if isinstance(c, (int, float)):
            out[u] = float(c)
        # 0.7.6：workmom 自己的缓存写的是 segments，只有 WorkDaddy 旧缓存用 creditSegments，两个都认
        segs0 = ((v.get("segments") if isinstance(v, dict) else None)
                 or (v.get("creditSegments") if isinstance(v, dict) else None) or [])
        segs = []
        for s in segs0:
            if not isinstance(s, dict):
                continue
            try:
                rem = float(s.get("remaining") or 0)
            except Exception:
                continue
            if rem <= 0:
                continue
            segs.append({"remaining": round(rem, 2),
                         "total": s.get("total"),
                         "expiresAt": WM.parse_timestamp(s.get("expiresAt")),
                         "source": s.get("source") or "cache",
                         "packageCode": s.get("packageCode") or ""})
        segs = WM.merge_credit_segments(segs) if segs else []
        ne = WM.nearest_expiry(segs)
        info[u] = {"credits": (float(c) if isinstance(c, (int, float)) else None),
                   "segments": segs, "nearestExpiry": ne,
                   "days": WM.credit_expiry_days(ne) if ne else None,
                   "unlimited": bool(v.get("creditUnlimited")) if isinstance(v, dict) else False,
                   "at": int((v or {}).get("at") or 0) if isinstance(v, dict) else 0,
                   "stale": True, "from": "wd-cache"}
    CREDIT_STALE.clear(); CREDIT_STALE.update(stale)
    CREDIT_ASOF.clear(); CREDIT_ASOF.update(asof)
    CREDIT_INFO.clear(); CREDIT_INFO.update(info)
    return out


def load_buddy(force=False, budget=None):
    """批量拉喵喵旅行状态（TTL 由 cfg.buddy_ttl 控制），写 BUDDY_INFO。

    失败不抛错：面板宁可显示"未知"，也不能因为一个号接口抽风把整个刷新卡死。
    0.8.20：budget 秒为整批硬预算，超时的号标 pending，等下一轮再补。
    """
    now = time.time()
    if (not force) and BUDDY_INFO and (now - BUDDY_AT["at"]) < int(WM.cfg().get("buddy_ttl") or 90):
        return BUDDY_INFO
    uids = [u for u, _n in ACCOUNTS]
    if not uids:
        return BUDDY_INFO
    try:
        if budget is None:
            snap = WM.buddy_snapshot_many(uids)
        else:
            snap = WM.buddy_snapshot_many(uids, budget=budget)
    except Exception:
        snap = {}
    if snap:
        BUDDY_INFO.clear(); BUDDY_INFO.update(snap)
        BUDDY_AT["at"] = now
    return BUDDY_INFO


def load_usage():
    """uid -> {total, count, models:{model:[credit,count]}}"""
    out = {}
    if not os.path.exists(USAGE_DB):
        return out
    try:
        con = sqlite3.connect("file:%s?mode=ro" % USAGE_DB.replace("\\", "/"), uri=True)
        rows = con.execute(
            "select uid, model, sum(credit), count(*) from credit_usage_records "
            "group by uid, model").fetchall()
        con.close()
    except Exception:
        return out
    for uid, model, credit, cnt in rows:
        rec = out.setdefault(uid, {"total": 0.0, "count": 0, "models": {}})
        credit = credit or 0
        rec["total"] += credit
        rec["count"] += cnt
        rec["models"][model or "-"] = [credit, cnt]
    return out


_RELAY_CACHE = {"at": 0.0, "data": {}}


def load_relay(max_age=0.0):
    """读反代 /relay_state。

    max_age>0 表示「这么久以内已经读过就直接复用」——自动刷新每 5 秒一次，
    每次都同步 HTTP 会卡住 Tk 主线程，表现出来就是点了刷新半天没反应。
    """
    now = time.time()
    if max_age and (now - _RELAY_CACHE["at"]) <= max_age:
        return _RELAY_CACHE["data"] or {}
    data = {}
    try:
        req = urllib.request.Request(RELAY, headers={"Accept": "application/json"})
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with op.open(req, timeout=1.2) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        data = {}
    _RELAY_CACHE["at"] = now
    _RELAY_CACHE["data"] = data if isinstance(data, dict) else {}
    return _RELAY_CACHE["data"]


PROBE_FILE = os.path.join(BASE, "data", "quota_probe_cache.json")


def load_qprobe():
    """守护进程探测其它号额度时落的缓存：{"uid|model": {percent, at, reset, note}}"""
    d = read_json(PROBE_FILE, {})
    return d if isinstance(d, dict) else {}


def _reset_ts(txt):
    """把 "2026-11-14 17:54:41" / "11-14 22:56" 解析成本地时间戳，失败返回 None。"""
    s = (txt or "").strip()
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


def _quota_live(item, ttl=1800):
    """反代实测的额度快照是否还能代表当下：既没过 TTL，也没跨过它自己声明的重置时刻。

    反代只在真实撞 429/6004 或成功响应带 usage.quota 时才更新快照，撞墙后如果不再
    有流量，那条 100% 会一直挂在那儿；一旦它声明的 reset 时间已过，说明额度早重置了，
    必须作废，否则面板会永远显示「额度耗尽」。
    """
    if not isinstance(item, dict):
        return False
    try:
        at = float(item.get("at") or 0)
    except Exception:
        at = 0.0
    now = time.time()
    rst = _reset_ts(item.get("reset_at_human") or item.get("reset_at"))
    if rst:
        if rst <= now:                 # 它自己声明的重置时刻已过 → 这条快照作废
            return False
        return (not at) or (now - at) <= 6 * 3600
    return bool(at) and (now - at) <= ttl


def quota_of(uid, model, qby, probe, ttl=1800):
    """某个账号在某模型上的「已用额度」百分比。

    来源优先级：反代实测（最准，来自上游 usage.quota）> 守护探测缓存（2 小时内有效）。
    返回 (percent|None, 来源说明, 重置时间文本, 是否已判死)。
    """
    item = None
    if isinstance(qby, dict):
        per = qby.get(uid)
        if isinstance(per, dict):
            item = per.get(model)
    if _quota_live(item, ttl):
        try:
            if item.get("percent") is not None:
                return (float(item.get("percent")), "实测",
                        str(item.get("reset_at_human") or item.get("reset_at") or ""),
                        bool(item.get("exhausted")))
        except Exception:
            pass
        if item.get("exhausted"):
            return 100.0, "实测", str(item.get("reset_at_human") or ""), True
    hit = (probe or {}).get("%s|%s" % (uid, model))
    if isinstance(hit, dict) and hit.get("percent") is not None:
        try:
            at = float(hit.get("at") or 0)
            rst = _reset_ts(hit.get("reset") or hit.get("reset_at"))
            fresh = (time.time() - at) <= ttl
            if rst and rst <= time.time():
                fresh = False     # 探测记录自己声明的重置时刻已过，这条 100% 不再代表当下
            if fresh:
                return (float(hit.get("percent")), "探测",
                        str(hit.get("reset") or hit.get("reset_at") or ""),
                        float(hit.get("percent")) >= 99.5)
        except Exception:
            pass
    return None, "", "", False


def probe_alive(uid, model, probe, ttl=1800):
    """探测缓存里有没有一条「新鲜、且证明这个号是活的」记录。

    0.9.4：上游新版 SSE 不再吐 usage.quota，探针经常只能拿到「流正常但没 quota」
    （percent=None）。旧的 limited 判定只认 percent<99.5 才肯放行，于是真探过、真出流、
    根本没被额度墙拦住的号，会被永久钉在「待复测」上（raymond-B 今天就是这样）。
    这里把判定补齐：探测日志说它是活的，就当它是活的。
    """
    hit = (probe or {}).get("%s|%s" % (uid, model))
    if not isinstance(hit, dict):
        return False
    try:
        at = float(hit.get("at") or 0)
    except Exception:
        return False
    if not at or (time.time() - at) > ttl:
        return False              # 探测结果过期，别拿两小时前的结论撑场面
    rst = _reset_ts(hit.get("reset") or hit.get("reset_at"))
    if rst and rst <= time.time():
        return False              # 它自己声明的重置时刻已过，这条不再代表当下
    if hit.get("alive") is True:
        return True
    if hit.get("percent") is not None:
        try:
            return float(hit.get("percent")) < 99.5
        except Exception:
            return False
    n = str(hit.get("note") or "")
    return n.startswith("流里没有 quota") or n == "流式探测"


def port_alive(port=PORT):
    s = socket.socket()
    s.settimeout(0.6)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def fmt_credits(v):
    if v is None:
        return "—"
    return "{:,.2f}".format(v)


def fmt_left(clear_at):
    if not clear_at:
        return "—"
    left = clear_at - time.time()
    if left <= 0:
        return "已解禁"
    h, r = divmod(int(left), 3600)
    m, s = divmod(r, 60)
    if h:
        return "剩 %d时%02d分" % (h, m)
    return "剩 %d分%02d秒" % (m, s)


def fmt_exp(exp_ms):
    """accessToken 过期时间 → 本地时间文本。"""
    try:
        n = float(exp_ms)
    except Exception:
        return "—"
    if n <= 0:
        return "—"
    if n > 1e11:
        n = n / 1000.0
    if n < time.time() - 86400:
        return "已过期"
    return time.strftime("%m-%d %H:%M", time.localtime(n))


def fmt_cr_exp(exp_ms):
    """积分最近一次蒸发的时刻 → "12-17 00:52"（对齐 WorkDaddy 的到期显示）。"""
    if not exp_ms:
        return "—"
    try:
        n = float(exp_ms) / 1000.0
    except Exception:
        return "—"
    return time.strftime("%m-%d %H:%M", time.localtime(n))


def fmt_cr_days(days, exp_ms=None):
    """距最近一次到期还有多久：已过期 / 5.2时 / 3.1天。"""
    if days is None:
        return "无限期" if not exp_ms else "—"
    if days <= 0:
        return "已过期"
    if days < 1:
        return "%.1f时" % (days * 24)
    if days < 30:
        return "%.1f天" % days
    return "%d天" % int(days)


def cr_exp_tag(ent):
    """到期紧迫度 → 颜色档（0.8.7 细分）。

    老档位只有 1/7/30 三档，13 天和 3 天在「7~30 天」这个同色区间里长得一样
    （用户吐槽「13天的颜色怎么跟3天差不多」）。现在拆成 7 档：
    已过期 → 1 天内 → 3 天内 → 7 天内 → 14 天内 → 30 天内 → 更久。
    分档口径与 panel_html.credit_tier 必须一致，改一处要同步另一处。
    """
    if not isinstance(ent, dict):
        return ""
    days = ent.get("days")
    if days is None:
        return ""
    if days <= 0:
        return "exp0"
    if days <= 1:
        return "exp1"
    if days <= 3:
        return "exp3"
    if days <= 7:
        return "exp7"
    if days <= 14:
        return "exp14"
    if days <= 30:
        return "exp30"
    return "exp99"


BUDDY_TEXT = {
    "idle": "在家待着", "traveling": "旅行中", "arrived": "到站待领",
    "needs_selection": "待选喵", "locked": "未解锁", "unknown": "未知",
}


def fmt_buddy(rec):
    """喵喵旅行状态 → 一行短文本（对齐 WorkDaddy 旅行状态文案）。"""
    if not isinstance(rec, dict) or not rec:
        return "—"
    if rec.get("err"):
        return "查询失败"
    st = rec.get("state") or "unknown"
    if st == "unknown" and rec.get("hasBuddy") is False:
        return "未领喵喵"
    txt = BUDDY_TEXT.get(st, st)
    if st == "arrived":
        try:
            cr = float(((rec.get("reward") or {}).get("credits")) or 0)
        except Exception:
            cr = 0.0
        return "到站待领%s" % ((" +%g" % cr) if cr else "")
    if st == "traveling" and rec.get("arriveAt"):
        try:
            left = float(rec["arriveAt"]) / 1000.0 - time.time()
        except Exception:
            left = 0
        if left > 0:
            return "旅行中 %.0f分" % (left / 60)
        return "旅行中"
    if st == "idle" and rec.get("dailyLimitReached"):
        return "今日已派完"
    return txt


def cr_exp_cell(ent):
    """积分最近到期单元格：12-17 13.1天 / 无限期 / —。"""
    if not isinstance(ent, dict) or not ent:
        return "—"
    if ent.get("unlimited"):
        return "无限期"
    ne = ent.get("nearestExpiry")
    if not ne:
        return "—"
    try:
        d = time.strftime("%m-%d", time.localtime(float(ne) / 1000.0))
    except Exception:
        return "—"
    return "%s %s" % (d, fmt_cr_days(ent.get("days"), ne))


def fmt_left_precise(days):
    """距到期还有多久（比 fmt_cr_days 更细）：2天3小时 / 5小时22分 / 已过期。"""
    if days is None:
        return "—"
    if days <= 0:
        return "已过期"
    hours = float(days) * 24.0
    if hours < 48:
        h = int(hours)
        return "%d小时%d分" % (h, int((hours - h) * 60))
    return "%d天%d小时" % (int(hours // 24), int(hours % 24))


def credit_tip_text(uid, ent, name=""):
    """「积分最近到期」悬浮明细（0.7.6）：这号有多少积分、还有多久到期、逐段到期分布。

    口径对齐 WorkDaddy 的积分段 tooltip：总额 + 每段金额 / 到期时刻 / 剩余时间。
    """
    title = name or (uid or "")[:8]
    if not isinstance(ent, dict) or not ent:
        return "%s\n余额还没拉到 · 点「立即刷新」重试" % title
    credits = ent.get("credits")
    segs = []
    for s in (ent.get("segments") or []):
        if not isinstance(s, dict):
            continue
        try:
            if float(s.get("remaining") or 0) <= 0:
                continue
        except Exception:
            continue
        segs.append(s)
    if ent.get("unlimited"):
        head = "不限量"
    elif isinstance(credits, (int, float)):
        head = "%s credits" % fmt_credits(credits)
    else:
        head = "余额未知"
    lines = ["%s　%s　%d 段" % (title, head, len(segs))]
    ne = ent.get("nearestExpiry")
    if ne:
        lf = fmt_left_precise(WM.credit_expiry_days(ne))
        lines.append("最近到期：%s（%s）" % (fmt_cr_exp(ne), lf if lf == "已过期" else lf + "后"))
    elif ent.get("unlimited") or not segs:
        lines.append("最近到期：无限期 / 无到期时间")
    else:
        lines.append("最近到期：无到期时间（长期有效）")
    if segs:
        lines.append("─" * 26)
        ored = sorted(segs, key=lambda s: (1 if s.get("expiresAt") is None else 0,
                                           s.get("expiresAt") or 0))
        for s in ored[:12]:
            try:
                amt = fmt_credits(float(s.get("remaining") or 0))
            except Exception:
                amt = "?"
            exp = s.get("expiresAt")
            if exp:
                lf = fmt_left_precise(WM.credit_expiry_days(exp))
                when = "%s　%s" % (fmt_cr_exp(exp), "已过期" if lf == "已过期" else "剩" + lf)
            else:
                when = "长期有效"
            src = str(s.get("packageCode") or s.get("source") or "")
            if src in ("other", "cache", "wd-cache", "meter"):
                src = ""
            elif "code_" in src:
                src = "code_" + src.split("code_")[-1].split("_")[0]
            lines.append("· %s　%s%s" % (amt, when, ("　" + src) if src else ""))
        if len(ored) > 12:
            lines.append("… 另有 %d 段（按到期先后排，最近的在上面）" % (len(ored) - 12))
        try:
            bk = WM.summarize_credit_days([{"segments": segs}])
            parts = []
            for key, label in (("expired", "已过期"), ("h24", "24h内"), ("d7", "7天内"),
                               ("d30", "30天内"), ("later", "更久"), ("unknown", "无到期")):
                val = float(bk.get(key) or 0)
                if val > 0:
                    parts.append("%s %s" % (label, fmt_credits(val)))
            if parts:
                lines.append("合计分布：" + " · ".join(parts))
        except Exception:
            pass
    at = ent.get("at")
    if at:
        try:
            at_ms = int(at) * 1000 if int(at) < 100000000000 else int(at)
            lines.append("数据时间：%s" % fmt_cr_exp(at_ms))
        except Exception:
            pass
    if ent.get("stale"):
        lines.append("（旧缓存，非实时）")
    return "\n".join(lines)


def _tb():
    """当前异常栈的可读文本（CellTip 排查用）。"""
    try:
        import traceback
        return "".join(traceback.format_exc())[-1200:]
    except Exception:
        return ""


def _tip_log(msg):
    """把悬浮提示的异常 / 空内容写进 logs/panel_tip.log。

    正常情况一行都不会写；只有"该弹却没弹"时才留证据，方便下次排查。
    """
    try:
        fp = os.path.join(BASE, "logs", "panel_tip.log")
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


class CellTip:
    """表格单元格悬浮提示（0.7.6）：鼠标停在格子上，弹出这块数据的明细。

    Tk 没有原生 tooltip，这里用无边框 Toplevel 自绘：停 320ms 弹出，位置跟鼠标走，
    自动避开屏幕右/下边缘；换格子、点击、滚轮都收掉，鼠标离开表格后由轮询兜底收掉。
    """

    def __init__(self, tree, provider, columns=None, delay=320):
        self.tree = tree
        self.provider = provider            # func(iid, 列名) -> 文本 / None
        self.columns = set(columns or [])   # 空集合 = 所有列都可弹
        self.delay = int(delay)
        self.tip = None
        self._after = None
        self._watch_id = None
        self._key = None
        tree.bind("<Motion>", self._on_motion, add="+")
        tree.bind("<Button-1>", lambda e: self.hide(), add="+")
        tree.bind("<Button-4>", lambda e: self.hide(), add="+")
        tree.bind("<Button-5>", lambda e: self.hide(), add="+")
        tree.bind("<MouseWheel>", lambda e: self.hide(), add="+")

    def _cell(self, event):
        iid = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        if not iid or not col:
            return None, None
        try:
            idx = int(str(col).replace("#", "")) - 1
            name = tuple(self.tree["columns"])[idx]
        except Exception:
            return None, None
        if self.columns and name not in self.columns:
            return None, None
        return iid, name

    def _on_motion(self, event):
        iid, name = self._cell(event)
        if not iid:
            self.hide()
            return
        key = (iid, name)
        if self.tip is not None and self._key == key:
            self._place(event.x_root, event.y_root)
            return
        if self._key != key:
            self.hide()
            self._key = key
            x, y = event.x_root, event.y_root
            self._after = self.tree.after(
                self.delay, lambda: self._show(iid, name, x, y))

    def _place(self, x, y):
        if self.tip is None:
            return
        try:
            self.tip.update_idletasks()
            w = self.tip.winfo_reqwidth()
            h = self.tip.winfo_reqheight()
            sw = self.tip.winfo_screenwidth()
            sh = self.tip.winfo_screenheight()
            px, py = x + 16, y + 20
            if px + w > sw - 8:
                px = max(8, sw - w - 8)
            if py + h > sh - 44:
                py = max(8, y - h - 18)
            self.tip.geometry("+%d+%d" % (px, py))
        except Exception:
            pass

    def _show(self, iid, name, x, y):
        self._after = None
        try:
            txt = self.provider(iid, name)
        except Exception:
            _tip_log("provider 异常 iid=%s col=%s\n%s" % (iid, name, _tb()))
            txt = None
        if not txt:
            _tip_log("无内容可弹 iid=%s col=%s" % (iid, name))
            return
        self.hide()
        self._key = (iid, name)
        try:
            tip = tk.Toplevel(self.tree)
            tip.wm_overrideredirect(True)
            tip.attributes("-topmost", True)
            tip.configure(bg=LINE)
            box = tk.Frame(tip, bg="#ffffff", bd=0)
            box.pack(fill="both", expand=True, padx=1, pady=1)
            tk.Label(box, text=txt, justify="left", anchor="w", bg="#ffffff", fg=FG,
                     font=("Microsoft YaHei UI", 9), padx=10, pady=7).pack(fill="both")
            self.tip = tip
            self._place(x, y)
            self._watch_id = self.tree.after(700, self._watch)
        except Exception:
            self.tip = None

    def _watch(self):
        """提示框显示期间每 600ms 看一眼鼠标还在不在表格里，出去就收掉（不靠 <Leave> 防闪烁）。"""
        self._watch_id = None
        if self.tip is None:
            return
        try:
            px, py = self.tree.winfo_pointerxy()
            rx, ry = self.tree.winfo_rootx(), self.tree.winfo_rooty()
            inside = (rx <= px <= rx + self.tree.winfo_width()
                      and ry <= py <= ry + self.tree.winfo_height())
        except Exception:
            inside = False
        if not inside:
            self.hide()
            return
        self._watch_id = self.tree.after(600, self._watch)

    def hide(self):
        for attr in ("_after", "_watch_id"):
            aid = getattr(self, attr, None)
            if aid is not None:
                try:
                    self.tree.after_cancel(aid)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._key = None
        if self.tip is not None:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None


# ---------------------------------------------------------------- 圆角控件（0.7.4）
def _parent_bg(w, default=None):
    """取父容器底色，用来填充圆角外的四个死角，保证圆角边缘不露白。"""
    try:
        return str(w.cget("bg"))
    except Exception:
        return default or "#f4f5f7"


def _shade(color, k=0.88):
    """把颜色按比例调暗（k<1）/调亮（k>1）——给实心按钮算悬停色和描边色用。"""
    try:
        c = str(color).lstrip("#")
        if len(c) != 6:
            return color
        r, g, b = (int(c[i:i + 2], 16) for i in (0, 2, 4))
        r, g, b = [max(0, min(255, int(v * k))) for v in (r, g, b)]
        return "#%02x%02x%02x" % (r, g, b)
    except Exception:
        return color


class RoundBtn(tk.Canvas):
    """圆角按钮。

    tk.Button 就算 relief="flat" 也是四个直角，用户要的是圆弧。Tk 原生没有圆角控件，
    这里用 Canvas 自绘：1px 描边 + 圆角实心 + 居中文字 + 悬停变色 + 禁用变灰。
    为了不动面板里上百处 `self.btn_x.config(state="disabled")`，把 tk.Button 那套常用
    接口（config/configure 的 state/text/command/bg/fg、cget、invoke、flash）全部代理出来，
    老代码一行都不用改。
    """

    def __init__(self, master, text="", command=None, bg=None, fg=FG, hover=None,
                 edge=LINE, font=("Microsoft YaHei UI", 9), padx=13, pady=5,
                 radius=11, cursor="hand2", **kw):
        self._pbg = _parent_bg(master, BG)
        tk.Canvas.__init__(self, master, highlightthickness=0, bd=0, bg=self._pbg,
                           cursor=cursor, takefocus=0, **kw)
        if bg is None:
            # 父容器是浅灰就白底按钮，父容器是白条就浅灰底按钮 —— 保证有对比不糊成一片
            bg = PANEL if self._pbg.upper() == BG.upper() else "#f2f4f7"
        self._text = str(text)
        self._command = command
        self._bg = bg
        self._fg = fg
        self._edge = edge or LINE
        self._hover = hover or HEAD
        self._font = font
        self._padx = padx
        self._pady = pady
        self._radius = radius
        self._state = "normal"
        self._inside = False
        self._cw = self._ch = 0
        self._bbox = None
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_click)
        self._resize()

    # ---------------- 尺寸 / 绘制 ----------------
    def _resize(self):
        try:
            f = tkfont.Font(font=self._font)
            w = max(28, f.measure(self._text or " ") + 2 * self._padx)
            h = max(22, f.metrics("linespace") + 2 * self._pady)
        except Exception:
            w, h = 80, 26
        # 注意：千万别用 self._w/_h —— tkinter 把 widget 的 Tcl 路径名存在 self._w 上，
        # 覆盖它会报 `invalid command name "72"`。这里用 _cw/_ch 单独记尺寸。
        self._cw, self._ch = int(w), int(h)
        tk.Canvas.config(self, width=self._cw, height=self._ch)
        self._paint()

    def _fill(self):
        if self._state == "disabled":
            # 0.7.5：禁用态统一成浅灰实心，别在实心主色按钮上留出一块透明洞
            return DIS_BG
        return self._hover if self._inside else self._bg

    def _rr(self, x1, y1, x2, y2, r, fill):
        """实心圆角矩形：四角扇形 + 两条矩形拼出来（Tk 无原生圆角）。"""
        r = max(1, min(int(r), int((x2 - x1) / 2), int((y2 - y1) / 2)))
        d = 2 * r
        arc = self.create_arc
        arc(x1, y1, x1 + d, y1 + d, start=90, extent=90, style="pieslice",
            fill=fill, outline=fill)
        arc(x2 - d, y1, x2, y1 + d, start=0, extent=90, style="pieslice",
            fill=fill, outline=fill)
        arc(x2 - d, y2 - d, x2, y2, start=270, extent=90, style="pieslice",
            fill=fill, outline=fill)
        arc(x1, y2 - d, x1 + d, y2, start=180, extent=90, style="pieslice",
            fill=fill, outline=fill)
        self.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline=fill)
        self.create_rectangle(x1, y1 + r, x2, y2 - r, fill=fill, outline=fill)

    def _paint(self):
        try:
            self.delete("all")
            w, h = self._cw - 1, self._ch - 1
            if w <= 2 or h <= 2:
                return
            dis = self._state == "disabled"
            edge = DIS_EDGE if dis else self._edge
            self._rr(0, 0, w, h, self._radius, edge)
            self._rr(1, 1, w - 1, h - 1, self._radius - 1, self._fill())
            fg = DIS_FG if dis else self._fg
            self.create_text(w / 2.0, h / 2.0, text=self._text, fill=fg,
                             font=self._font)
        except Exception:
            pass

    # ---------------- 事件 ----------------
    def _on_enter(self, _e=None):
        self._inside = True
        self._paint()

    def _on_leave(self, _e=None):
        self._inside = False
        self._paint()

    def _on_press(self, _e=None):
        self._paint()

    def _on_click(self, _e=None):
        self.invoke()

    def invoke(self):
        if self._state == "disabled":
            return None
        cb = self._command
        if callable(cb):
            return cb()
        return None

    def flash(self):
        self._inside = True
        self._paint()
        try:
            self.after(120, self._on_leave)
        except Exception:
            pass

    # ---------------- tk.Button 接口代理 ----------------
    def config(self, **kw):
        redraw = False
        if "text" in kw:
            self._text = str(kw.pop("text"))
            redraw = True
        if "state" in kw:
            self._state = str(kw.pop("state"))
            redraw = True
        if "command" in kw:
            self._command = kw.pop("command")
        for k, attr in (("bg", "_bg"), ("background", "_bg"), ("fg", "_fg"),
                        ("foreground", "_fg"), ("hover", "_hover"),
                        ("edge", "_edge"), ("font", "_font")):
            if k in kw:
                setattr(self, attr, kw.pop(k))
                redraw = True
        if "padx" in kw:
            self._padx = int(kw.pop("padx"))
            redraw = True
        if "pady" in kw:
            self._pady = int(kw.pop("pady"))
            redraw = True
        # tk.Button 那堆形状参数直接吞掉，别让它们掉进 Canvas 报 TclError
        for k in ("relief", "activebackground", "activeforeground", "overrelief",
                  "highlightbackground", "highlightcolor", "borderwidth", "bd",
                  "anchor", "justify", "wraplength"):
            kw.pop(k, None)
        if kw:
            try:
                tk.Canvas.config(self, **kw)
            except Exception:
                pass
        if redraw:
            self._resize()

    configure = config

    def cget(self, key):
        if key == "text":
            return self._text
        if key == "state":
            return self._state
        if key in ("bg", "background"):
            return self._bg
        if key in ("fg", "foreground"):
            return self._fg
        return tk.Canvas.cget(self, key)


class RoundMenuBtn(RoundBtn):
    """圆角下拉菜单按钮（tk.Menubutton 同样做不出圆角）。点一下就弹 tk.Menu。"""

    def __init__(self, master, text="", menu=None, **kw):
        kw.setdefault("fg", ACCENT)
        RoundBtn.__init__(self, master, text=text, **kw)
        self._menu = menu

    def config(self, **kw):
        if "menu" in kw:
            self._menu = kw.pop("menu")
        RoundBtn.config(self, **kw)

    configure = config

    def _on_click(self, _e=None):
        self.popup()

    def popup(self):
        m = getattr(self, "_menu", None)
        if m is None:
            return self.invoke()
        try:
            m.tk_popup(self.winfo_rootx(),
                       self.winfo_rooty() + self.winfo_height() + 2)
        except Exception:
            pass


class _MenuItem:
    """把下拉菜单里的一项包装成「像按钮一样能禁用」的对象。

    0.7.3 面板重构：原来平铺在顶部的十几个 tk.Button 收进了菜单，但面板别处的
    self.btn_xxx.config(state="disabled"/"normal") 还在（防止同一个后台任务被连点两次），
    所以菜单项要能接住 config()，否则一改布局就会漏掉禁用、任务并发跑两遍。
    """

    def __init__(self, menu, index):
        self._m = menu
        self._i = index

    def config(self, **kw):
        if self._i is None:
            return
        try:
            if "state" in kw:
                self._m.entryconfigure(self._i, state=kw.pop("state"))
            if "text" in kw:
                self._m.entryconfigure(self._i, label=kw.pop("text"))
        except Exception:
            pass

    configure = config


class App:
    def __init__(self, root):
        self.root = root
        self.auto = tk.BooleanVar(value=True)
        self.auto_claim = tk.BooleanVar(value=True)
        # 0.7.2 额度巡检开关：默认关（只在 guard 启动时跑一次），
        # 勾上才恢复「每 quota_sweep_secs 自动巡检全账号额度」的老行为
        self.auto_sweep = tk.BooleanVar(value=self._cfg_get("quota_sweep_auto", False) is True)
        # 双击切号相关
        self.busy = False                 # 正在切号，禁止并发
        self.busy_model = False           # 正在切模型
        self.pending_force = None         # （uid, ts）：双击限流号时的强制确认窗口
        self.msgq = queue.Queue()         # 工作线程 → UI 线程的消息队列
        self.rowmap = {}
        self.mmodel = {}                  # 模型表 iid -> model

        root.title("%s · WorkBuddy 账号与模型总控" % WM.APP_NAME)
        root.geometry("1420x820")
        root.configure(bg=BG)
        root.minsize(1180, 680)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                        foreground=FG, rowheight=27, borderwidth=0, font=("Microsoft YaHei UI", 9))
        style.configure("Treeview.Heading", background=HEAD, foreground=FG,
                        relief="flat", font=("Microsoft YaHei UI", 9, "bold"))
        style.map("Treeview.Heading", background=[("active", LINE)])
        style.map("Treeview", background=[("selected", LINE)], foreground=[("selected", FG)])

        # ---------- 顶部标题栏（0.7.3 重构：只留标题 + 当前号/模型 + 刷新/重启） ----------
        top = tk.Frame(root, bg=BG)
        top.pack(fill="x", padx=16, pady=(12, 4))

        tk.Label(top, text=WM.APP_NAME, bg=BG, fg=ACCENT,
                 font=("Microsoft YaHei UI", 16, "bold")).pack(side="left")
        # 0.7.5 极简：标题后面那行"账号 · 模型 · 积分"副标题删掉，下面的表头已经写清楚了

        self.lbl_now = tk.Label(top, text="", bg=BG, fg=GREEN,
                                font=("Microsoft YaHei UI", 10, "bold"))
        self.lbl_now.pack(side="left", padx=(18, 0))
        self.lbl_model = tk.Label(top, text="", bg=BG, fg=BLUE,
                                  font=("Microsoft YaHei UI", 10, "bold"))
        self.lbl_model.pack(side="left", padx=(14, 0))

        # 0.7.4 省钱口径一眼可见：巡检 / 保活各自用的便宜模型，点了直接进设置菜单改
        self.lbl_cheap = tk.Label(top, text=self._cheap_text(), bg=BG, fg=MUTED,
                                  font=("Microsoft YaHei UI", 9), cursor="hand2")
        self.lbl_cheap.pack(side="left", padx=(16, 0))
        self.lbl_cheap.bind("<Button-1>", lambda e: self.set_bar(
            "省钱口径：额度巡检与逐号保活走便宜模型，当前对话模型不受影响；"
            "可在「设置 ▾ → 额度巡检用模型 / 逐号保活用模型」里改", MUTED))

        def mkbtn(parent, text, cmd, color=FG, pad=12):
            # 0.7.4：原生 tk.Button 是直角，换成自绘的圆角按钮
            # 0.7.5：标题栏小按钮走软形态（浅灰底 + 极浅描边 + 语义色文字），不抢主按钮的注意力
            b = RoundBtn(parent, text=text, command=cmd, fg=color, padx=pad, pady=4,
                         bg=SOFT, hover=SOFT_HOVER, edge=LINE, radius=10)
            return b

        self.btn_refresh = mkbtn(top, "立即刷新", self.safe_refresh)
        self.btn_refresh.pack(side="right")
        mkbtn(top, "重启 WB", self.restart_wb_manual, YELLOW, 10).pack(side="right", padx=(0, 6))
        # 模型目录原本独占第三行右侧，现在收到标题栏：只显示数量，点一下看清单
        self.lbl_models = tk.Label(top, text="模型目录：读取中…", bg=BG, fg=MUTED,
                                   font=("Microsoft YaHei UI", 9), cursor="hand2")
        self.lbl_models.pack(side="right", padx=(0, 18))
        self.lbl_models.bind("<Button-1>", lambda e: self.show_models_list())

        # 0.7.6：默认不置顶（老马要求）——面板不再压在别的程序上面，需要时在「设置 ▾ → 窗口置顶」手动勾
        self.on_top = tk.BooleanVar(value=False)
        self._toggle_top()

        # ---------- 动作条（0.7.3 重构：原三行 17 个按钮 → 3 个高频直按钮 + 4 个分组菜单） ----------
        bar = tk.Frame(root, bg=PANEL)
        bar.pack(fill="x", padx=16, pady=(6, 10))
        inner = tk.Frame(bar, bg=PANEL)
        inner.pack(fill="x", padx=10, pady=7)

        def mkbtn2(text, cmd, color=FG):
            # 0.7.5：高频动作按钮做成实心主色 + 白字，跟下面一排软形态菜单按钮拉开主次
            b = RoundBtn(inner, text=text, command=cmd, bg=color, fg="#ffffff",
                         hover=_shade(color, 0.86), edge=_shade(color, 0.94),
                         padx=14, pady=5, radius=11)
            b.pack(side="left", padx=(0, 8))
            return b

        def mkmenu(text, color=ACCENT):
            # 0.7.5：菜单按钮改成白底细描边，比浅灰实心更像"导航"而不是"按钮"
            mb = RoundMenuBtn(inner, text=text, fg=color, padx=14, pady=5,
                              bg=PANEL, hover=SOFT, edge=LINE, radius=11)
            mb.pack(side="left", padx=(0, 8))
            m = tk.Menu(mb, tearoff=0, bg=PANEL, fg=FG, activebackground=ACCENT,
                        activeforeground="#ffffff", selectcolor=BG, relief="flat", bd=1,
                        font=("Microsoft YaHei UI", 9))
            mb.config(menu=m)
            return m

        def add(m, label, cmd):
            m.add_command(label=label, command=cmd)
            return _MenuItem(m, m.index("end"))

        # 右侧只留一行短提示，长说明统一放底部状态条，避免顶部被文字撑乱
        self.lbl_hint = tk.Label(bar, text="双击账号行切号 · 双击模型行切模型", bg=PANEL,
                                 fg=MUTED, font=("Microsoft YaHei UI", 9), anchor="e",
                                 width=34)
        self.lbl_hint.pack(side="right", padx=(6, 12))

        # 高频动作直按钮：手机上点一次就能干完的事
        self.btn_claim = mkbtn2("一键领全部积分", self.claim_all_accounts, GREEN)
        self.btn_login = mkbtn2("+ 无感登录新号", self.start_oauth, CYAN)
        self.btn_sweep = mkbtn2("立即巡检额度", self.sweep_quota_manual, BLUE)

        m_acc = mkmenu("账号 ▾")
        self.btn_keep = add(m_acc, "逐号保活发消息", self.keepchat_all)
        m_acc.add_separator()
        m_acc.add_checkbutton(label="启动时自动领今日积分", variable=self.auto_claim)

        m_model = mkmenu("模型 ▾")
        self.btn_models = add(m_model, "刷新可用模型（探活）", self.refresh_models_manual)
        self.btn_model_list = add(m_model, "模型清单", self.show_models_list)
        self.btn_mcheck = add(m_model, "模型体检 + 自动回退", self.check_models_manual)

        m_cr = mkmenu("积分 ▾")
        self.btn_cr_pop = add(m_cr, "积分到期分布", self.show_credit_popup)
        self.btn_cr_daily = add(m_cr, "每日积分消耗", self.show_credit_daily)
        self.btn_growth = add(m_cr, "成长中心一键", self.growth_all)
        self.btn_token = add(m_cr, "Token 用量", self.show_token_stats)

        m_cat = mkmenu("喵喵 ▾")
        self.btn_cat = add(m_cat, "一键派喵喵旅游", self.cat_travel_all)
        self.btn_cat_claim = add(m_cat, "领喵喵礼物", self.cat_claim_all)

        m_set = mkmenu("设置 ▾", MUTED)
        m_set.add_checkbutton(label="自动刷新（5 秒）", variable=self.auto)
        m_set.add_checkbutton(label="窗口置顶", variable=self.on_top, command=self._toggle_top)
        m_set.add_checkbutton(label="额度自动巡检（每 10 分钟）", variable=self.auto_sweep,
                              command=self._toggle_auto_sweep)
        m_set.add_separator()
        m_set.add_command(label="硬探额度（忽略失败节流）", command=self.sweep_quota_hard)

        # 0.7.4 省钱口径：巡检 / 保活各挑一个便宜模型，别跟着当前对话模型（kimi-k3.1-pro）烧钱
        self._probe_model_var = tk.StringVar(value=str(self._cheap_of("probe")))
        self._keep_model_var = tk.StringVar(value=str(self._cheap_of("keepchat")))

        def _cheap_menu(kind, var):
            mm = tk.Menu(m_set, tearoff=0, bg=PANEL, fg=FG, activebackground=ACCENT,
                         activeforeground="#ffffff", selectcolor=BG, relief="flat", bd=1,
                         font=("Microsoft YaHei UI", 9))
            for mn in self._cheap_choices():
                mm.add_radiobutton(label=mn, value=mn, variable=var,
                                   command=lambda k=kind, m=mn: self._set_cheap_model(k, m))
            return mm

        m_set.add_cascade(label="额度巡检用模型（省钱）", menu=_cheap_menu("probe", self._probe_model_var))
        m_set.add_cascade(label="逐号保活用模型（省钱）", menu=_cheap_menu("keepchat", self._keep_model_var))

        # 开机先做一次纯目录发现（不探活，秒级），保证面板一打开就是最新模型清单
        threading.Thread(target=self._boot_models_scan, daemon=True).start()

        # ---------- 统计条 ----------
        stat = tk.Frame(root, bg=PANEL)
        stat.pack(fill="x", padx=16, pady=(0, 10))
        self.stat_labels = {}
        for key, text in [("total", "总余额"), ("exp1", "24h内过期"), ("exp7", "7天内过期"),
                          ("ok", "可用账号"), ("limited", "限流中"),
                          ("exhausted", "额度耗尽"), ("quota", "当前号额度"),
                          ("usage", "累计消耗 credits"), ("req", "总请求数"),
                          ("claim", "今日签到"), ("cat", "喵喵旅行"), ("relay", "反代")]:
            box = tk.Frame(stat, bg=PANEL)
            box.pack(side="left", padx=(14, 14), pady=10)
            tk.Label(box, text=text, bg=PANEL, fg=MUTED,
                     font=("Microsoft YaHei UI", 8)).pack(anchor="w")
            lb = tk.Label(box, text="—", bg=PANEL, fg=FG,
                          font=("Microsoft YaHei UI", 12, "bold"))
            lb.pack(anchor="w")
            self.stat_labels[key] = lb

        # ---------- 账号表 ----------
        tk.Label(root, text="账号额度 · 积分到期 · 喵喵旅行　（双击某一行 = 无感切到那个号，不重启 WorkBuddy）",
                 bg=BG, fg=FG, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", padx=16, pady=(2, 4))

        wrap1 = tk.Frame(root, bg=BG)
        wrap1.pack(fill="both", expand=True, padx=16)
        cols1 = ("name", "credits", "cr_exp", "used", "req", "models", "flow", "state", "quota",
                 "left", "checkin", "cat", "expire", "checked")
        heads1 = ("账号", "余额 credits", "积分最近到期", "累计消耗", "请求数", "用过模型", "占比",
                  "pro 状态", "额度已用", "限流倒计时", "今日签到", "喵喵旅行", "凭证到期", "上次检测")
        widths1 = (122, 100, 118, 86, 62, 72, 56, 78, 86, 96, 74, 106, 86, 74)
        anchors1 = ("w", "e", "center", "e", "e", "center", "e", "center", "center",
                    "center", "center", "center", "center", "center")
        self.t1 = ttk.Treeview(wrap1, columns=cols1, show="headings", height=8)
        for c, h, w, a in zip(cols1, heads1, widths1, anchors1):
            self.t1.heading(c, text=h)
            self.t1.column(c, width=w, anchor=a)
        sb1 = ttk.Scrollbar(wrap1, orient="vertical", command=self.t1.yview)
        self.t1.configure(yscrollcommand=sb1.set)
        self.t1.pack(side="left", fill="both", expand=True)
        sb1.pack(side="right", fill="y")
        self.t1.tag_configure("ok", foreground=GREEN)
        self.t1.tag_configure("limited", foreground=RED)
        self.t1.tag_configure("now", background=HEAD)
        # 到期紧迫度配色：0.8.10 照 WorkDaddy —— 只有一个主绿 + 中性灰，不分色相；
        # 已过期用警示红加粗，与 web/style.css 的 .credit-label.exp0 保持一致
        self.t1.tag_configure("exp0", foreground=RED)
        self.t1.tag_configure("exp1", foreground=CREDIT_TEXT)
        self.t1.tag_configure("exp3", foreground=CREDIT_TEXT)
        self.t1.tag_configure("exp7", foreground=CREDIT_TEXT)
        self.t1.tag_configure("exp14", foreground=CREDIT_TEXT)
        self.t1.tag_configure("exp30", foreground=CREDIT_TEXT)
        self.t1.tag_configure("exp99", foreground=CREDIT_TEXT)
        # 0.7.6：指到「余额 / 积分最近到期」上，弹出这号的积分明细（总额 + 逐段到期 + 还剩多久）
        try:
            self.tip1 = CellTip(self.t1, self._credit_tip_for, columns=("credits", "cr_exp"))
        except Exception:
            self.tip1 = None

        # ---------- 模型表 ----------
        tk.Label(root, text="模型使用情况　（双击某一行 = 把全部请求切到这个模型，跟换账号完全无关）",
                 bg=BG, fg=FG, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", padx=16, pady=(12, 4))

        wrap2 = tk.Frame(root, bg=BG)
        wrap2.pack(fill="both", expand=True, padx=16, pady=(0, 14))
        cols2 = ("state", "model", "accounts", "who", "used", "req")
        heads2 = ("当前", "模型", "使用账号数", "哪些账号用过", "累计消耗", "请求数")
        widths2 = (60, 190, 92, 470, 110, 80)
        anchors2 = ("center", "w", "center", "w", "e", "e")
        self.t2 = ttk.Treeview(wrap2, columns=cols2, show="headings", height=7)
        for c, h, w, a in zip(cols2, heads2, widths2, anchors2):
            self.t2.heading(c, text=h)
            self.t2.column(c, width=w, anchor=a)
        sb2 = ttk.Scrollbar(wrap2, orient="vertical", command=self.t2.yview)
        self.t2.configure(yscrollcommand=sb2.set)
        self.t2.pack(side="left", fill="both", expand=True)
        sb2.pack(side="right", fill="y")
        self.t2.tag_configure("pro", foreground=BLUE)
        self.t2.tag_configure("dead", foreground=RED)
        self.t2.tag_configure("cur", background=HEAD, foreground=CYAN)

        # ---------- 状态条 ----------
        self.switch_bar = tk.Label(
            root, text="双击账号行=无感切号（写登录文件+CDP刷新页面）　双击模型行=切模型（持久化，跨账号保持不变）",
            bg=PANEL, fg=MUTED, font=("Microsoft YaHei UI", 9), anchor="w",
            padx=10, pady=5)
        self.switch_bar.pack(fill="x", padx=16, pady=(0, 6))

        self.t1.bind("<Double-1>", self.on_double_click)
        self.t2.bind("<Double-1>", self.on_double_click_model)

        self.foot = tk.Label(root, text="", bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 8))
        self.foot.pack(anchor="w", padx=16, pady=(0, 10))

        self.cache = {}
        self.refresh_all()
        self.tick()
        self.root.after(2500, self._auto_claim_once)
        self.root.after(1200, self._dump_geom)

    def _dump_geom(self):
        """把窗口和「立即刷新」按钮的屏幕坐标落到 data/ui_geom.json。

        排查"点了没反应"时可以直接拿真实坐标做点击测试，不用靠肉眼估位置；
        面板换了布局也顺手刷新这份坐标。
        """
        try:
            # 窗口这里才真正映射完成，置顶必须在映射后再设一次（构造期设会被丢弃）
            if bool(self.on_top.get()):
                self.root.attributes("-topmost", True)
                self.root.lift()
            w = self.btn_refresh
            geo = {
                "window": [self.root.winfo_rootx(), self.root.winfo_rooty(),
                           self.root.winfo_width(), self.root.winfo_height()],
                "btn_refresh": [w.winfo_rootx() + w.winfo_width() // 2,
                                w.winfo_rooty() + w.winfo_height() // 2],
                "topmost": bool(self.on_top.get()),
                "at": time.time(),
            }
            # 0.7.6：顺手把账号表「余额 / 积分最近到期」首行格子中心也落盘，
            # 排查悬浮提示时可以直接拿坐标去挪鼠标，不用再靠肉眼估列位置。
            try:
                kids = self.t1.get_children()
                if kids:
                    iid = kids[0]
                    trx, try_ = self.t1.winfo_rootx(), self.t1.winfo_rooty()
                    for col in ("credits", "cr_exp"):
                        bb = self.t1.bbox(iid, col)
                        if bb:
                            geo["t1_%s" % col] = [trx + bb[0] + bb[2] // 2,
                                                  try_ + bb[1] + bb[3] // 2]
                    geo["t1_first"] = [trx, try_,
                                       self.t1.winfo_width(), self.t1.winfo_height()]
            except Exception:
                pass
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "data", "ui_geom.json"), "w", encoding="utf-8") as f:
                json.dump(geo, f, ensure_ascii=False)
        except Exception:
            pass

    # ------------------------------------------------------------------ 刷新
    def safe_refresh(self, silent=False):
        """刷新兜底：任何一次异常都不许把界面刷新链打断（断了就是"点了没反应"）。

        silent=True 给自动刷新用：不抢按钮态、不覆盖状态栏，只默默更数据。
        手动点按钮时先立刻画出「刷新中…」，数据回来再报耗时，点击必有回执。
        """
        t0 = time.time()
        btn = getattr(self, "btn_refresh", None)
        if not silent:
            try:
                if btn is not None:
                    btn.config(text="刷新中…", state="disabled")
                self.set_bar("正在刷新数据…", YELLOW)
                self.root.update_idletasks()
            except Exception:
                pass
        try:
            self.refresh_all()
            self._auto_cnt = getattr(self, "_auto_cnt", 0) + 1
            if not silent:
                self._manual_cnt = getattr(self, "_manual_cnt", 0) + 1
                try:
                    self.set_bar("✔ 已刷新 %s · 耗时 %.2fs · 手动第 %d 次"
                                 % (time.strftime("%H:%M:%S"), time.time() - t0,
                                    self._manual_cnt), GREEN)
                except Exception:
                    pass
                # 每次手动刷新都留一行凭据，"点了没反应"这种扯皮可以直接翻日志
                try:
                    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                           "data", "panel_actions.log"), "a",
                              encoding="utf-8") as _f:
                        _f.write("[%s] 手动刷新 #%d · 耗时 %.2fs\n"
                                 % (time.strftime("%Y-%m-%d %H:%M:%S"),
                                    self._manual_cnt, time.time() - t0))
                except Exception:
                    pass
            return True
        except Exception as e:
            import traceback
            msg = "%s: %s" % (type(e).__name__, e)
            try:
                self.set_bar("刷新失败（已写 logs/panel_error.log）：%s" % msg[:110], RED)
            except Exception:
                pass
            try:
                fp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "logs", "panel_error.log")
                with open(fp, "a", encoding="utf-8") as f:
                    f.write("[%s] 刷新异常\n%s\n" %
                            (time.strftime("%Y-%m-%d %H:%M:%S"), traceback.format_exc()))
            except Exception:
                pass
            return False
        finally:
            if btn is not None:
                try:
                    btn.config(text="立即刷新", state="normal")
                except Exception:
                    pass

    def refresh_all(self):
        t0 = time.time()
        sync_accounts()
        credits = load_credits()
        buddy = load_buddy()
        usage = load_usage()
        ledger = read_json(LEDGER, {})
        relay = load_relay(max_age=1.0)
        cur_uid = WM.current_uid()
        cur_model = WM.active_model()
        qby = (relay or {}).get("quotas_by_uid") or (relay or {}).get("quotas") or {}
        probe = load_qprobe()
        try:
            th = float((relay or {}).get("quota_switch_percent")
                       or WM.cfg().get("quota_switch_percent") or 92)
        except Exception:
            th = 92.0

        self.t1.delete(*self.t1.get_children())
        self.rowmap = {}
        total_credits = 0.0
        n_ok = n_lim = n_exh = 0
        n_claimed = 0

        rows = []
        for uid, name in ACCOUNTS:
            cr = credits.get(uid)
            ci = CREDIT_INFO.get(uid) or {}
            bst = buddy.get(uid) or {}
            u = usage.get(uid, {"total": 0.0, "count": 0, "models": {}})
            led = ledger.get(uid, {})
            status = led.get("status", "unknown")
            clear_at = led.get("clear_at") or 0
            clear_text = led.get("clear_text") or "—"
            checked = led.get("checked_at") or 0
            checked_txt = time.strftime("%H:%M:%S", time.localtime(checked)) if checked else "—"
            ck = WM.checkin_state(uid)
            if ck.get("ok"):
                n_claimed += 1
            if cr:
                total_credits += cr
            # 额度：反代实测优先（它每次成功响应都会记下上游 usage.quota），
            # 没实测过就看守护探测缓存（带 * 号标记，最多 2 小时有效）。
            pct, qsrc, qreset, qdead = quota_of(uid, cur_model, qby, probe)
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
            qtip = qreset or ""
            if status == "ok":
                st_txt = "可用"
            elif status == "limited":
                if pct is not None and pct < 99.5:
                    st_txt = "可用"      # 已有新鲜额度数据证明它没满，旧的限流标记作废
                elif probe_alive(uid, cur_model, probe):
                    # 0.9.4：上游不吐 usage.quota 时 pct 永远是 None，光等 pct 会把
                    # 「真探过、真出流」的号永久钉在「待复测」。探测说它活着就算可用。
                    st_txt = "可用"
                elif clear_at and clear_at <= time.time():
                    st_txt = "待复测"
                else:
                    st_txt = "限流中"
            else:
                st_txt = "未测"
            if qdead and st_txt != "限流中":
                st_txt = "额度耗尽"   # 额度打满比"可用"更该被看见
            if st_txt == "可用":
                n_ok += 1
            elif st_txt == "限流中":
                n_lim += 1
            elif st_txt == "额度耗尽":
                n_exh += 1
            rows.append((u["total"], uid, name, cr, u, st_txt, clear_at,
                         checked_txt, status, ck, q_txt, qtip, ci, bst))

        rows.sort(key=lambda x: -x[0])
        try:
            _meta = WM.load_meta() or {}
        except Exception:
            _meta = {}
        for (total, uid, name, cr, u, st_txt, clear_at, checked_txt, status, ck,
             q_txt, qtip, ci, bst) in rows:
            share = ""
            if cr and cr > 0:
                share = "%.0f%%" % (total / (total + cr) * 100) if (total + cr) else ""
            tag = "limited" if st_txt in ("限流中", "额度耗尽") else ("ok" if st_txt == "可用" else "")
            tags = [tag]
            # 0.6.0：积分最近到期的临近度上色（24h 内红 / 7 天内黄 / 30 天内青）
            et = cr_exp_tag(ci)
            if et and tag != "limited":
                tags.insert(0, et)
            # 0.5.8：快照被判死（写回前体检 401）的号打醒目标记，别再去双击切它
            if (_meta.get(uid) or {}).get("stale"):
                name = "⚠ " + name
                tags.append("limited")
            if uid == cur_uid:
                tags.append("now")
                name = "▶ " + name
            iid = self.t1.insert("", "end", values=(
                name, fmt_credits(cr) + ("*" if uid in CREDIT_STALE else ""), cr_exp_cell(ci),
                fmt_credits(total) if total else "0.00",
                u["count"] if u["count"] else "未用过",
                ("%d 个" % len(u["models"])) if u["models"] else "未用过", share, st_txt,
                q_txt,
                fmt_left(clear_at) if st_txt == "限流中" else "—",
                ck.get("text") or "-",
                fmt_buddy(bst),
                fmt_exp(WM.account_summary(uid).get("expiresAt")),
                checked_txt), tags=tuple(tags))
            self.rowmap[iid] = uid

        # 模型汇总（把 known_models 全列出来，没用过的也列，方便直接双击切）
        self.t2.delete(*self.t2.get_children())
        self.mmodel = {}
        models = {}
        for uid, rec in usage.items():
            for m, (credit, cnt) in rec["models"].items():
                mm = models.setdefault(m, {"credit": 0.0, "count": 0, "who": []})
                mm["credit"] += credit
                mm["count"] += cnt
                mm["who"].append(NAME.get(uid, uid[:8]))
        grand_req = sum(v["count"] for v in usage.values())
        grand_used = sum(v["total"] for v in usage.values())

        order = [cur_model] + [m for m in WM.known_models() if m != cur_model]
        for m in list(models.keys()):
            if m not in order:
                order.append(m)
        # 模型存活台账（data/model_health.json）：谁被上游下线了，表里直接标红，一眼就能看出来
        try:
            mh = (WM.model_health() or {}).get("models") or {}
        except Exception:
            mh = {}
        for m in order:
            v = models.get(m)
            is_cur = (m == cur_model)
            rec_mh = mh.get(m) or {}
            is_dead = (rec_mh.get("alive") is False)
            label = m + ("（已下线）" if is_dead else "")
            if v:
                who = "、".join(v["who"][:8]) + ("…" if len(v["who"]) > 8 else "")
                vals = ("▶" if is_cur else "", label, "%d / %d" % (len(v["who"]), len(ACCOUNTS)),
                        who, fmt_credits(v["credit"]), v["count"])
            else:
                vals = ("▶" if is_cur else "", label, "0 / %d" % len(ACCOUNTS), "没人用过", "—", "0")
            tags = ["cur"] if is_cur else (["dead"] if is_dead else (["pro"] if "kimi" in m else []))
            iid = self.t2.insert("", "end", values=vals, tags=tuple(tags))
            self.mmodel[iid] = m

        # 统计条
        try:
            bk = WM.summarize_credit_days(CREDIT_INFO)
        except Exception:
            bk = {}
        h24 = float(bk.get("h24") or 0)
        d7 = float(bk.get("d7") or 0)
        self.stat_labels["exp1"].config(text=fmt_credits(h24) if h24 else "0.00",
                                        fg=RED if h24 else MUTED)
        self.stat_labels["exp7"].config(text=fmt_credits(d7) if d7 else "0.00",
                                        fg=YELLOW if d7 else MUTED)
        n_trav = sum(1 for r in (buddy or {}).values()
                     if isinstance(r, dict) and r.get("state") == "traveling")
        n_arr = sum(1 for r in (buddy or {}).values()
                    if isinstance(r, dict) and r.get("state") == "arrived")
        self.stat_labels["cat"].config(text="在途%d 待领%d" % (n_trav, n_arr),
                                       fg=YELLOW if n_arr else (GREEN if n_trav else MUTED))
        self.stat_labels["total"].config(text=fmt_credits(total_credits) + ((" 旧缓存%d个" % len(CREDIT_STALE)) if CREDIT_STALE else ""))
        self.stat_labels["ok"].config(text="%d / %d" % (n_ok, len(ACCOUNTS)), fg=GREEN)
        self.stat_labels["limited"].config(text="%d 个" % n_lim, fg=RED if n_lim else MUTED)
        self.stat_labels["exhausted"].config(text="%d 个" % n_exh, fg=RED if n_exh else MUTED)
        cur_pct, cur_src, cur_reset, cur_dead = quota_of(cur_uid, cur_model, qby, probe)
        if cur_pct is None:
            self.stat_labels["quota"].config(text="—", fg=MUTED)
        else:
            self.stat_labels["quota"].config(
                text="%.0f%%" % cur_pct,
                fg=RED if cur_pct >= 99.5 else (YELLOW if cur_pct >= th else GREEN))
        self.stat_labels["usage"].config(text=fmt_credits(grand_used))
        self.stat_labels["req"].config(text=str(grand_req))
        self.stat_labels["claim"].config(
            text="%d / %d" % (n_claimed, len(ACCOUNTS)),
            fg=GREEN if n_claimed else MUTED)

        if cur_uid:
            nm = NAME.get(cur_uid) or WM.current_account().get("nickname") or cur_uid[:8]
            self.stat_labels["relay"].config(text="运行中", fg=GREEN if port_alive() else RED)
            qt = ""
            if cur_pct is not None:
                qt = "，额度已用 %.0f%%%s" % (cur_pct, ("（%s 重置）" % cur_reset) if cur_reset else "")
            self.lbl_now.config(text="在用账号：%s%s" % (nm, qt),
                                fg=RED if (cur_pct is not None and cur_pct >= 99.5) else GREEN)
        else:
            self.stat_labels["relay"].config(text="未运行", fg=RED)
            self.lbl_now.config(text="没读到登录态", fg=RED)
        self.lbl_model.config(text="当前模型：%s" % cur_model, fg=BLUE)

        self.cache = {"ledger": ledger, "relay": relay, "usage": usage,
                      "credits": credits, "model": cur_model,
                      "credit_info": CREDIT_INFO, "buddy": buddy}
        self.foot.config(
            text="反代 127.0.0.1:%d · 账号库 %s（%d 个）· 模型状态 %s · 更新于 %s"
                 % (PORT, WM.ACCOUNTS_DIR, len(ACCOUNTS), WM.MODEL_FILE,
                    time.strftime("%H:%M:%S")))

    # ---------------------------------------------------------------- 双击切号
    def set_bar(self, text, color=MUTED):
        try:
            self.switch_bar.config(text=text, fg=color)
        except Exception:
            pass

    def _uid_of_row(self, iid):
        try:
            vals = self.t1.item(iid, "values")
        except Exception:
            return None, None
        if not vals:
            return None, None
        return (getattr(self, "rowmap", {}).get(iid), str(vals[0]).replace("▶ ", "").strip())

    def _start_busy(self, what, text, color=YELLOW):
        self.busy = True
        self.set_bar(text, color)
        try:
            self.lbl_hint.config(text=what)
        except Exception:
            pass

    def on_double_click(self, event):
        iid = self.t1.identify_row(event.y)
        if not iid:
            return
        uid, name = self._uid_of_row(iid)
        if not uid:
            return
        if self.busy:
            self.set_bar("正在切号中，等这次跑完再点……", YELLOW)
            return
        if uid == WM.current_uid():
            self.set_bar("现在用的就是 %s，已经在这个号上了。" % name, GREEN)
            return
        led = ((self.cache.get("ledger") or {}).get(uid) or {})
        clear_at = led.get("clear_at") or 0
        if led.get("status") == "limited" and clear_at > time.time():
            pf = self.pending_force
            if pf and pf[0] == uid and time.time() - pf[1] < 5:
                self.pending_force = None
                self.start_switch(uid, name, force=True)
            else:
                self.pending_force = (uid, time.time())
                self.set_bar("%s 本地记录限流到 %s，切过去多半也是 6004。真要用就 5 秒内再双击这一行。"
                             % (name, time.strftime("%m-%d %H:%M:%S", time.localtime(clear_at))), YELLOW)
            return
        self.pending_force = None
        self.start_switch(uid, name)

    def start_switch(self, uid, name, force=False):
        self._start_busy("切号中…",
                         "→ 无感切到 %s%s（写登录文件 + CDP 刷新页面，不重启 WorkBuddy）"
                         % (name, "（强制）" if force else ""))
        threading.Thread(target=self._switch_worker, args=(uid, name, force), daemon=True).start()

    def _switch_worker(self, uid, name, force):
        def bar(t, c=YELLOW):
            self.msgq.put(("bar", t, c))
        try:
            bar("1/3 备份当前登录态 → 写 %s 的登录文件 ……" % name)
            # 注意：这里刻意不把 force 传成"跳过体检"。双击第二下的语义是"限流号也切"，
            # 不是"明知快照已死也要写"——真死号写回去当场掉线，手滑一下代价太大。
            ok, info = WM.seamless_switch(uid)
            if not ok:
                if info.get("need_relogin"):
                    self.msgq.put(("done", "✘ 没切：%s 的快照登录态已被服务端注销，写回去你现在就掉线，"
                                           "已拦住。要切它，先在 WorkBuddy 里重新登录这个号。"
                                   % (info.get("nickname") or name), RED))
                    return
                self.msgq.put(("done", "无感切号没成：%s —— 想走老路就点右上「重启 WB(兜底)」"
                               % str(info.get("error") or info)[:150], RED))
                return
            bar("2/3 页面已切到 %s（%s），反代 CDP 会自动重连 ……"
                % (info.get("nickname") or name, "跳过" if info.get("skipped") else
                   ("daemon" if info.get("fallback") else "自研刷新")))
            time.sleep(1.5)
            ok2 = port_alive()
            bar("3/3 反代 %s" % ("在线，切号完成" if ok2 else "离线（点右上角重启 WB 或手动启反代）"),
                GREEN if ok2 else YELLOW)
            self.msgq.put(("done", "✔ 切好了：现在用 %s（%s）%s。模型仍是 %s，没被换掉。"
                           % (name, (info.get("secs") or 0), "",
                              (self.cache.get("model") or WM.active_model())),
                           GREEN))
        except Exception as e:
            self.msgq.put(("done", "切号过程炸了: %s: %s" % (type(e).__name__, e), RED))

    # ---------------------------------------------------------------- 双击切模型
    def on_double_click_model(self, event):
        iid = self.t2.identify_row(event.y)
        if not iid:
            return
        model = (getattr(self, "mmodel", {}) or {}).get(iid)
        if not model:
            return
        if self.busy_model:
            self.set_bar("正在切模型，等一下……", YELLOW)
            return
        cur = self.cache.get("model") or WM.active_model()
        if model == cur:
            self.set_bar("当前模型就是 %s，不用切。" % model, GREEN)
            return
        self.busy_model = True
        self.set_bar("→ 切换模型：%s → %s（与账号无关，账号不会动）" % (cur, model), YELLOW)
        threading.Thread(target=self._model_worker, args=(model,), daemon=True).start()

    def _model_worker(self, model):
        try:
            # 切之前先验一次：目标模型要是已被上游下线，就别把人往火坑里送（这次 hy4-free 的教训）
            self.msgq.put(("bar", "→ 正在校验 %s 还活着没……" % model, YELLOW))
            try:
                pr = WM.probe_model(model)
            except Exception as e:
                pr = {"alive": None, "msg": "%s: %s" % (type(e).__name__, e), "ms": 0}
            if pr.get("alive") is False:
                try:
                    WM.note_model_dead(model, code=pr.get("code"), message=pr.get("msg"),
                                       http=pr.get("http"), source="panel")
                except Exception:
                    pass
                self.msgq.put(("model",
                               "✘ %s 已经不可用了（%s），没切。当前仍是 %s。"
                               % (model, (pr.get("msg") or pr.get("code") or "")[:100],
                                  WM.active_model()), RED))
                return
            WM.set_active_model(model)
            hint = {True: "探活通过", None: "探活没拿到确凿结论"}.get(pr.get("alive"), "")
            self.msgq.put(("model",
                           "✔ 模型已切到 %s（%s %dms）。当前账号 %s 保持不变，以后换任何账号都还是这个模型。"
                           % (model, hint, int(pr.get("ms") or 0),
                              WM.current_account().get("nickname") or WM.current_uid()[:8]), GREEN))
        except Exception as e:
            self.msgq.put(("model", "切模型失败: %s: %s" % (type(e).__name__, e), RED))

    # ---------------------------------------------------------------- 模型体检
    def check_models_manual(self):
        if getattr(self, "_mcheck_busy", False):
            self.set_bar("模型体检还在跑，等它出结果……", YELLOW)
            return
        self._mcheck_busy = True
        self.btn_mcheck.config(state="disabled")
        self.set_bar("→ 正在逐个探活模型（每个一次 1 token 请求，十几秒）……", YELLOW)
        threading.Thread(target=self._mcheck_worker, daemon=True).start()

    def _mcheck_worker(self):
        try:
            r = WM.refresh_model_health(reason="manual")
            cur = r.get("current") or ""
            alive = r.get("current_alive")
            sw = r.get("switched_to") or ""
            dead = [x["model"] for x in (r.get("results") or []) if x.get("alive") is False]
            msg = "模型体检完成：当前 %s %s" % (
                cur, {True: "存活", False: "已下线", None: "状态未知"}.get(alive, "?"))
            if sw:
                msg += "，已自动回退到 %s" % sw
            if dead:
                msg += "；已下线：%s" % "、".join(dead)
            self.msgq.put(("model", msg, GREEN if alive is not False else YELLOW))
            self.msgq.put(("refresh", "↑ 模型状态已刷新", MUTED))
        except Exception as e:
            self.msgq.put(("bar", "模型体检失败: %s: %s" % (type(e).__name__, e), RED))
        finally:
            self._mcheck_busy = False
            try:
                self.btn_mcheck.config(state="normal")
            except Exception:
                pass

    # ---------------------------------------------------------------- 无感登录
    # ================================================== 0.7.0 T0 移植（对标 WorkDaddy）
    def _boot_models_scan(self):
        """开机只刷客户端模型目录（不探活、不改 known_models），几百毫秒出结果。"""
        if X is None:
            return
        try:
            X.catalog_only_scan()
            self.msgq.put(("models", _short_brief(X.models_brief()), CYAN))
        except Exception:
            pass

    def _need_extras(self):
        """extras 模块没加载上时给一句明确失败原因，不让按钮点了没反应。"""
        if X is None:
            self.set_bar("workmom_extras 加载失败，该功能不可用：" + X_ERR, RED)
            return False
        return True

    def _fmt_tok(self, n):
        try:
            n = float(n)
        except Exception:
            return "0"
        if n >= 1e9:
            return "%.2fB" % (n / 1e9)
        if n >= 1e6:
            return "%.2fM" % (n / 1e6)
        if n >= 1e3:
            return "%.1fK" % (n / 1e3)
        return "%d" % n

    def _popup_table(self, title, note, cols, heads, rows, widths=None):
        """通用弹窗表格：0.7.0 新增的几个统计入口共用同一套观感。"""
        win = tk.Toplevel(self.root)
        win.title("%s · %s" % (title, WM.APP_NAME))
        win.configure(bg=PANEL)
        win.geometry("900x560")
        try:
            win.attributes("-topmost", bool(self.on_top.get()))
        except Exception:
            pass
        fm = ("Microsoft YaHei UI", 9)
        tk.Label(win, text=title, bg=PANEL, fg=FG,
                 font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w", padx=14, pady=(12, 0))
        tk.Label(win, text=note, bg=PANEL, fg=MUTED, font=fm,
                 justify="left").pack(anchor="w", padx=14, pady=(2, 8))
        wrap = tk.Frame(win, bg=PANEL)
        wrap.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        t = ttk.Treeview(wrap, columns=cols, show="headings", height=16)
        for i, (c, h) in enumerate(zip(cols, heads)):
            t.heading(c, text=h)
            t.column(c, width=(widths[i] if widths and i < len(widths) else 110),
                     anchor="w" if i == 0 else "center")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        t.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        for r in rows:
            t.insert("", "end", values=tuple(r))
        return win

    # ------------------------------------------------ 模型清单（随时看有哪些可用）
    def show_models_list(self):
        """直接摊开上次的探活台账，不重新探活，秒开。"""
        if not self._need_extras():
            return
        self._models_popup()

    def _models_popup(self, rep=None):
        try:
            if rep:
                cat = {"alive": rep.get("alive") or [], "unknown": rep.get("unknown") or [],
                       "dead": rep.get("dead") or [], "current": rep.get("current") or "",
                       "health": rep.get("health") or {}, "n_catalog": rep.get("n_catalog") or 0,
                       "probe_via": rep.get("probe_via") or "",
                       "direct_dead": rep.get("direct_dead") or [],
                       "at": rep.get("at") or int(time.time()), "probe_used": rep.get("probe_used")}
            else:
                cat = X.model_catalog() or {}
        except Exception as e:
            self.set_bar("读模型台账失败: %s: %s" % (type(e).__name__, e), RED)
            return
        if not cat:
            self.set_bar("还没刷新过模型，先点『刷新可用模型』", YELLOW)
            return
        health = cat.get("health") or {}
        alive = list(cat.get("alive") or [])
        unknown = list(cat.get("unknown") or [])
        dead = list(cat.get("dead") or [])
        ddead = set(cat.get("direct_dead") or [])
        cur = cat.get("current") or ""
        via = str(cat.get("probe_via") or "")

        def _row(m, state):
            h = health.get(m) or {}
            ms = h.get("ms")
            return (("%s ★当前" % m) if m == cur else m, state,
                    str(h.get("code") or h.get("http") or "-"),
                    ("%d" % ms) if isinstance(ms, int) else "-",
                    (h.get("msg") or "")[:60])

        rows = []
        for m in alive:
            rows.append(_row(m, "可用"))
        for m in unknown:
            rows.append(_row(m, "直连不支持" if m in ddead else "未验"))
        for m in dead:
            rows.append(_row(m, "不可用"))
        if via == "relay":
            channel = "本机反代（WorkBuddy 当前登录态）"
        elif via.startswith("direct"):
            channel = "备份账号直连官方（%s）" % via.split(":")[-1]
        else:
            channel = "未探活"
        try:
            known_n = len(WM.cfg().get("known_models") or [])
        except Exception:
            known_n = -1
        note = ("清单时间 %s　探活通道：%s　当前模型：%s\n"
                "客户端目录 %d 个 · 反代白名单 %d 个 · 本次确认可用 %d 个\n"
                "★当前 = 反代正在用的模型；『可用』= 真实发过 ping 并拿到回包；"
                "『直连不支持』= 这条链路不支持，反代可能还能用" % (
                    time.strftime("%m-%d %H:%M", time.localtime(int(cat.get("at") or 0))), channel,
                    cur or "-", int(cat.get("n_catalog") or 0), known_n, len(alive)))
        self._popup_table("可用模型清单（%d 个可用）" % len(alive), note,
                          ("m", "st", "c", "ms", "k"),
                          ("模型", "状态", "回包", "耗时ms", "备注"),
                          rows, widths=(240, 96, 70, 78, 380))

    # ------------------------------------------------ 刷新可用模型（随时看有哪些模型）
    def refresh_models_manual(self):
        """重新读 WorkBuddy 客户端模型目录 + 逐个探活，回写 known_models，面板随即可见。"""
        if not self._need_extras():
            return
        if getattr(self, "_mrefresh_busy", False):
            self.set_bar("刷新模型还在跑，等它出结果……", YELLOW)
            return
        self._mrefresh_busy = True
        try:
            self.btn_models.config(state="disabled")
        except Exception:
            pass
        self.set_bar("→ 正在读 WorkBuddy 模型目录 + 逐个探活（约 20~30 秒）……", YELLOW)
        threading.Thread(target=self._mrefresh_worker, daemon=True).start()

    def _mrefresh_worker(self):
        try:
            r = X.refresh_models(apply=True, probe=True)
            alive = r.get("alive") or []
            added = r.get("added") or []
            dropped = r.get("dropped") or []
            msg = "刷新模型完成：可用 %d 个 / 客户端目录 %d 个" % (len(alive), int(r.get("n_catalog") or 0))
            if added:
                msg += "；新增 %s%s" % ("、".join(added[:5]), "…" if len(added) > 5 else "")
            if dropped:
                msg += "；下线移除 %s%s" % ("、".join(dropped[:5]), "…" if len(dropped) > 5 else "")
            via = str(r.get("probe_via") or "")
            if via == "relay":
                msg += "（探活通道：本机反代）"
            elif via.startswith("direct"):
                msg += "（反代没登录态，已用备份账号 %s 直连官方探活）" % via.split(":")[-1]
            if r.get("error"):
                self.msgq.put(("bar", "刷新模型未完成：%s" % r.get("error"), RED))
            else:
                if not r.get("probe_used"):
                    msg += "（反代和直连都没探通，只做了目录发现）"
                self.msgq.put(("bar", msg, GREEN))
                if r.get("probe_used"):
                    self.msgq.put(("popup", lambda rr=r: self._models_popup(rr), MUTED))
            try:
                self.msgq.put(("models", _short_brief(X.models_brief()), CYAN))
            except Exception:
                pass
        except Exception as e:
            self.msgq.put(("bar", "刷新模型失败: %s: %s" % (type(e).__name__, e), RED))
        finally:
            self._mrefresh_busy = False
            try:
                self.btn_models.config(state="normal")
            except Exception:
                pass

    # ------------------------------------------------ 成长中心一键（抽奖/任务/首喵/盲盒）
    def growth_all(self):
        if not self._need_extras():
            return
        if getattr(self, "_growth_busy", False):
            self.set_bar("成长中心还在跑，等它出结果……", YELLOW)
            return
        self._growth_busy = True
        try:
            self.btn_growth.config(state="disabled")
        except Exception:
            pass
        self.set_bar("→ 逐号跑成长中心：抽奖 + 接成长任务 + 首喵 + 开盲盒……", YELLOW)
        threading.Thread(target=self._growth_worker, daemon=True).start()

    def _growth_worker(self):
        try:
            r = X.growth_run_many(workers=3)
            rows = r.get("rows") or []
            self.msgq.put(("bar", r.get("summary") or "成长中心跑完了", GREEN))
            self.msgq.put(("popup", lambda: self._growth_popup(rows), MUTED))
        except Exception as e:
            self.msgq.put(("bar", "成长中心失败: %s: %s" % (type(e).__name__, e), RED))
        finally:
            self._growth_busy = False
            try:
                self.btn_growth.config(state="normal")
            except Exception:
                pass

    def _growth_popup(self, rows):
        out = []
        for r in rows:
            uid = r.get("uid") or ""
            nm = NAME.get(uid) or display_name({"uid": uid})
            lo = r.get("lottery") or {}
            tk_ = r.get("tasks") or {}
            bx = r.get("box") or {}
            fb = r.get("first_buddy") or {}
            try:
                cr = float(lo.get("credit") or 0)
            except Exception:
                cr = 0.0
            out.append((
                nm,
                ("抽 %d 次 %s" % (lo.get("drawn") or 0, ("+%g" % cr) if cr else "")) if lo.get("drawn") else "无抽奖机会",
                len(tk_.get("accepted") or []),
                len(bx.get("opened") or []),
                (fb.get("name") or "已领") if fb.get("ok") else _fb_tip(fb.get("err") or "—"),
                (r.get("err") or "")[:22] if not r.get("ok", True) else "",
            ))
        self._popup_table(
            "成长中心一键执行结果",
            "抽奖用官方 lottery 次数、任务是接取（进度需自己去客户端做）、首喵只对没有 Buddy 的号有效、盲盒要能量够 10 点。",
            ("acc", "lot", "task", "box", "first", "err"),
            ("账号", "抽奖", "接任务数", "开盲盒", "首喵", "备注"),
            out, (150, 190, 92, 78, 150, 190))

    # ------------------------------------------------ 每日积分消耗（官方 usage 账单）
    def show_credit_daily(self):
        if not self._need_extras():
            return
        try:
            d = X.daily_summary(7)
        except Exception as e:
            self.set_bar("读每日积分账本失败: %s: %s" % (type(e).__name__, e), RED)
            return
        tb = d.get("table") or []
        rows = [(str(r.get("day") or ""), fmt_credits(r.get("credit")),
                 int(r.get("requests") or 0), int(r.get("accounts") or 0)) for r in tb]
        bm = (d.get("by_model") or [])[:6]
        today = d.get("today") or {}
        note = ("近 %s 天合计 %s 积分｜日均 %s｜今日 %s（%s 次请求）\n按模型 TOP：%s\n"
                "数据源：/billing/meter/get-user-request-usage 按天分页拉取，过去的天只写一次不再改（不可变日账）。"
                % (d.get("days"), fmt_credits(d.get("total")), fmt_credits(d.get("avg")),
                   fmt_credits(today.get("credit")), today.get("requests") or 0,
                   "、".join("%s %s" % (m.get("model"), fmt_credits(m.get("credit"))) for m in bm) or "—"))
        self._popup_table("每日积分消耗（官方 usage 账单）", note,
                          ("day", "credit", "req", "acc"),
                          ("日期", "消耗 credits", "请求数", "账号数"),
                          rows, (150, 160, 110, 100))

    # ------------------------------------------------ Token 用量（本地会话 jsonl 聚合）
    def show_token_stats(self):
        if not self._need_extras():
            return
        try:
            t = X.token_report(30)
        except Exception as e:
            self.set_bar("Token 统计失败: %s: %s" % (type(e).__name__, e), RED)
            return
        tb = t.get("table") or []
        rows = []
        for r in tb:
            rows.append((str(r.get("day") or ""), self._fmt_tok(r.get("in")), self._fmt_tok(r.get("out")),
                         self._fmt_tok(r.get("cache_read")), self._fmt_tok(r.get("cache_write")),
                         "%.1f%%" % float(r.get("cache_hit") or 0), int(r.get("requests") or 0)))
        tt = t.get("total") or {}
        note = ("近 %s 天：输入 %s｜输出 %s｜缓存命中读取 %s｜缓存写入 %s｜请求 %s 次\n"
                "扫描本地会话 %s 个文件（%.1fs），按账号/模型/天聚合，缓存命中越高越省钱。"
                % (t.get("days"), self._fmt_tok(tt.get("in")), self._fmt_tok(tt.get("out")),
                   self._fmt_tok(tt.get("cread")), self._fmt_tok(tt.get("cwrite")),
                   tt.get("requests") or 0, t.get("files") or 0, float(t.get("cost_sec") or 0)))
        self._popup_table("Token 用量（本地 WorkBuddy/CodeBuddy 会话）", note,
                          ("day", "in", "out", "cread", "cwrite", "hit", "req"),
                          ("日期", "输入", "输出", "缓存读", "缓存写", "命中率", "请求"),
                          rows, (120, 96, 96, 96, 86, 78, 70))

    # ------------------------------------------------ 逐号保活发固定提示词
    def keepchat_all(self):
        if not self._need_extras():
            return
        if getattr(self, "_keep_busy", False):
            self.set_bar("保活消息还在发，等它出结果……", YELLOW)
            return
        c = X.keepchat_config()
        now = time.time()
        if now - float(getattr(self, "_keep_confirm", 0) or 0) > 8:
            self._keep_confirm = now
            self.set_bar("⚠ 逐号保活会给每个账号各发一条「%s」（真实会话，会耗一点额度、并刷新该号 token）。"
                         "确认就 8 秒内再点一次这个按钮。" % (c.get("prompt") or "1+1="), YELLOW)
            return
        self._keep_confirm = 0
        self._keep_busy = True
        try:
            self.btn_keep.config(state="disabled")
        except Exception:
            pass
        self.set_bar("→ 逐号发保活消息「%s」（模型 %s）……" % (c.get("prompt") or "1+1=", c.get("model") or "默认"), YELLOW)
        threading.Thread(target=self._keep_worker, daemon=True).start()

    def _keep_worker(self):
        try:
            import concurrent.futures as cf
            uids = [a["uid"] for a in WM.list_accounts()]
            c = X.keepchat_config()
            with cf.ThreadPoolExecutor(max_workers=3) as ex:
                res = list(ex.map(lambda u: X.keepchat_send(u), uids))
            rows = []
            for u, r in zip(uids, res):
                rows.append({"uid": u, "ok": bool(r.get("ok")), "ms": r.get("ms"),
                             "answer": r.get("answer") or "", "err": r.get("err") or "",
                             "model": r.get("model") or c.get("model") or ""})
            ok = sum(1 for x in rows if x["ok"])
            self.msgq.put(("bar", "逐号保活完成：成功 %d / 共 %d 个号" % (ok, len(rows)),
                           GREEN if ok == len(rows) else YELLOW))
            self.msgq.put(("popup", lambda: self._keep_popup(rows), MUTED))
        except Exception as e:
            self.msgq.put(("bar", "逐号保活失败: %s: %s" % (type(e).__name__, e), RED))
        finally:
            self._keep_busy = False
            try:
                self.btn_keep.config(state="normal")
            except Exception:
                pass

    def _keep_popup(self, rows):
        out = []
        for r in rows:
            uid = r.get("uid") or ""
            out.append((NAME.get(uid) or display_name({"uid": uid}),
                        "成功" if r.get("ok") else "失败",
                        (str(r.get("ms")) + " ms") if r.get("ms") else "—",
                        (r.get("answer") or "")[:20],
                        (r.get("err") or "")[:40]))
        self._popup_table("逐号保活发消息结果",
                          "每个账号各发一条固定提示词，只刷新 token 与活跃度，不切换当前账号。",
                          ("acc", "st", "ms", "ans", "err"),
                          ("账号", "结果", "耗时", "模型回复", "错误"),
                          out, (140, 80, 100, 180, 300))

    def start_oauth(self):
        if getattr(self, "_oauth_busy", False):
            self.set_bar("授权流程还在跑，先等它出结果……", YELLOW)
            return
        self._oauth_busy = True
        self.set_bar("→ 正在申请授权链接（不会打断当前 WorkBuddy 登录）……", YELLOW)
        self.btn_login.config(state="disabled")
        threading.Thread(target=self._oauth_worker, daemon=True).start()

    def _oauth_worker(self):
        try:
            state, url = WM.oauth_start()
            WM.open_url(url)
            self.msgq.put(("bar", "浏览器已打开授权页（state=%s…），请在网页里登录目标 WorkBuddy 账号，登录完会自动入库……"
                           % state[:8], YELLOW))
            deadline = time.time() + 300
            while time.time() < deadline:
                time.sleep(3)
                try:
                    r = WM.oauth_poll_once(state)
                except Exception as e:
                    r = {"done": False, "error": str(e)}
                if r.get("done"):
                    uid = r.get("uid") or ""
                    nm = r.get("nickname") or (uid[:8] if uid else "新号")
                    self.msgq.put(("oauth", "✔ 无感登录成功：%s 已写入账号库（%s）" % (nm, WM.ACCOUNTS_DIR), GREEN))
                    # 首次登录（新号上来）顺手做一次模型体检：新号往往换了一批可用模型，
                    # 顺带把「当前模型已下线却还在用」这种事挡在第一步。
                    self.msgq.put(("bar", "→ 登录完成，顺便验一次模型状态……", YELLOW))
                    try:
                        r2 = WM.refresh_model_health(reason="first-login")
                        cur2 = r2.get("current") or ""
                        al2 = r2.get("current_alive")
                        sw2 = r2.get("switched_to") or ""
                        m2 = "首次登录体检：当前 %s %s" % (
                            cur2, {True: "存活", False: "已下线", None: "状态未知"}.get(al2, "?"))
                        if sw2:
                            m2 += "，已自动回退到 %s" % sw2
                        self.msgq.put(("model", m2, GREEN if al2 is not False else YELLOW))
                    except Exception as e:
                        self.msgq.put(("bar", "模型体检没跑成（不影响登录）：%s" % e, YELLOW))
                    return
            self.msgq.put(("oauth", "授权超时（5 分钟没检测到登录完成）。可以再点一次「+ 无感登录新号」。", YELLOW))
        except Exception as e:
            self.msgq.put(("oauth", "无感登录失败: %s: %s" % (type(e).__name__, e), RED))

    # ---------------------------------------------------------------- 领积分
    def claim_all_accounts(self):
        if getattr(self, "_claim_busy", False):
            self.set_bar("正在领积分，别急……", YELLOW)
            return
        self._claim_busy = True
        self.btn_claim.config(state="disabled")
        self.set_bar("→ 开始给全部账号领今日积分（凭证过期会自动刷新）……", YELLOW)
        threading.Thread(target=self._claim_worker, args=(list(NAME.keys()), False), daemon=True).start()

    def _claim_worker(self, uids, quiet):
        try:
            res = WM.claim_all(uids)
            ok_n = sum(1 for r in res if r.get("ok"))
            already = sum(1 for r in res if r.get("already"))
            bad = [r for r in res if not r.get("ok")]
            txt = "✔ 领积分完成：%d 个成功（其中 %d 个今天早领过了）" % (ok_n, already)
            if bad:
                first = "%s…%s" % (NAME.get(str(bad[0]["uid"])[:8], str(bad[0]["uid"])[:8]),
                                   str(bad[0].get("message") or "")[:60])
                txt += "，%d 个失败（例：%s）" % (len(bad), first)
            self.msgq.put(("claim", txt, GREEN if ok_n else YELLOW))
        except Exception as e:
            self.msgq.put(("claim", "领积分失败: %s: %s" % (type(e).__name__, e), RED))

    def _auto_claim_once(self):
        """启动后自动补领今日积分：只对今天还没领过的号动手，避免重复请求。"""
        if not self.auto_claim.get():
            return
        try:
            todo = [u for u in NAME.keys() if not WM.checkin_state(u).get("today")]
        except Exception:
            todo = []
        if not todo:
            self.set_bar("今日积分：全部账号都已领过，无需重复请求。", MUTED)
            return
        self.set_bar("启动自检：发现 %d 个账号今天还没领积分，后台自动领……" % len(todo), YELLOW)
        self._claim_busy = True
        threading.Thread(target=self._claim_worker, args=(todo, True), daemon=True).start()

    # ---------------------------------------------------------------- 额度巡检开关（0.7.2）
    def _cfg_get(self, key, default=None):
        """读 config.json 的单个键——面板的巡检开关要和 guard 共用同一份配置"""
        try:
            with open(WM.CONFIG_FILE, encoding="utf-8-sig") as f:
                return (json.load(f) or {}).get(key, default)
        except Exception:
            return default

    def _cfg_set(self, key, val):
        """写 config.json 的单个键，保留其它键。

        guard 主循环每轮都会重读这两个开关，所以这里写完即时生效，不用重启守护进程。
        """
        path = WM.CONFIG_FILE
        try:
            with open(path, encoding="utf-8-sig") as f:
                c = json.load(f) or {}
        except Exception:
            c = {}
        c[key] = val
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    # ---------------------------------------------------------------- 省钱模型（0.7.4）
    def _cheap_of(self, kind):
        """当前巡检 / 保活用的模型：config 显式值优先，否则由 WM.cheap_model 挑便宜的。"""
        try:
            if kind == "keepchat":
                v = str((self._cfg_get("keepchat") or {}).get("model") or "").strip()
            else:
                v = str(self._cfg_get("quota_probe_model") or "").strip()
            return v or WM.cheap_model(kind)
        except Exception:
            return ""

    def _cheap_choices(self):
        """下拉里可选模型：当前生效的 + 内置便宜链 + 配置里的链，去重（当前生效的排第一）。"""
        out = []
        try:
            base = [self._cheap_of("probe"), self._cheap_of("keepchat")]
            base += list(getattr(WM, "CHEAP_CHAIN_DEF", []) or [])
            base += list(self._cfg_get("cheap_model_chain") or [])
        except Exception:
            base = []
        for m in base:
            m = str(m or "").strip()
            if m and m not in out:
                out.append(m)
        return out or ["deepseek-v4.1-flash"]

    def _cheap_text(self):
        p, k = self._cheap_of("probe"), self._cheap_of("keepchat")
        if not p and not k:
            return ""
        return "巡检 %s ｜ 保活 %s" % (p or "—", k or "—") if not (p and k and p == k) \
            else "省钱模型 %s（巡检 / 保活）" % p

    def _set_cheap_model(self, kind, model):
        """切巡检 / 保活用的模型：写 config.json 即时生效（guard 每轮重读配置，不用重启）。"""
        model = str(model or "").strip()
        if not model:
            return
        try:
            if kind == "keepchat":
                kc = dict(self._cfg_get("keepchat") or {})
                kc["model"] = model
                self._cfg_set("keepchat", kc)
            else:
                self._cfg_set("quota_probe_model", model)
        except Exception as e:
            self.set_bar("省钱模型写入失败: %s: %s" % (type(e).__name__, e), RED)
            return
        what = "逐号保活" if kind == "keepchat" else "额度巡检"
        self.set_bar("→ %s改用 %s（便宜口径；当前对话模型不动）" % (what, model), GREEN)
        try:
            self.lbl_cheap.config(text=self._cheap_text())
        except Exception:
            pass

    def _toggle_auto_sweep(self):
        on = bool(self.auto_sweep.get())
        try:
            self._cfg_set("quota_sweep_auto", on)
        except Exception as e:
            self.set_bar("额度自动巡检开关写入失败: %s: %s" % (type(e).__name__, e), RED)
            return
        if on:
            try:
                mins = int((self._cfg_get("quota_sweep_secs", 600) or 600) / 60)
            except Exception:
                mins = 10
            self.set_bar("已开启额度自动巡检：每 %d 分钟探一次全账号（会真实触碰上游）" % mins, YELLOW)
        else:
            self.set_bar("已关闭额度自动巡检：只在 guard 启动时跑一次，需要时点「立即巡检额度」", GREEN)

    def sweep_quota_manual(self, hard=False):
        """手动跑一轮额度巡检，等价 `workmom_guard.py --sweep`（force 探，不看成功缓存 TTL）。

        hard=True 连「上次探不到 → fail_ttl 内不重探」的失败节流一起无视，
        等价 `--sweep --hard`；探不到的号也会真的再发一次请求。
        """
        if getattr(self, "_sweep_busy", False):
            self.set_bar("额度巡检还在跑，等这轮回来再点。", YELLOW)
            return
        self._sweep_busy = True
        try:
            self.btn_sweep.config(state="disabled")
        except Exception:
            pass
        if hard:
            self.set_bar("→ 开始硬探全账号额度（忽略失败节流，探不到的号也会真发请求）……", YELLOW)
        else:
            self.set_bar("→ 开始手动巡检全账号额度（上次探不到的号会被节流跳过）……", YELLOW)
        threading.Thread(target=self._sweep_worker, args=(hard,), daemon=True).start()

    def sweep_quota_hard(self):
        """设置菜单里的硬探入口：绕过失败节流，强行再探一次。"""
        self.sweep_quota_manual(hard=True)

    def _sweep_worker(self, hard=False):
        try:
            guard = os.path.join(BASE, "workmom_guard.py")
            py = sys.executable or "python"
            # 面板是 pythonw 起的，子进程用 python.exe 才能正常拿到输出
            if py.lower().endswith("pythonw.exe"):
                alt = os.path.join(os.path.dirname(py), "python.exe")
                if os.path.exists(alt):
                    py = alt
            kw = {}
            if os.name == "nt":
                kw["creationflags"] = 0x08000000          # CREATE_NO_WINDOW，别弹黑框
            cmd = [py, guard, "--sweep"] + (["--hard"] if hard else [])
            p = subprocess.run(cmd, cwd=BASE, capture_output=True,
                               text=True, timeout=900, **kw)
            out = (p.stdout or "").strip().splitlines()
            # 0.7.3：guard 现在可能多打一行「节流跳过 X 个号」，两行一起回执才看得懂
            tail = "；".join(out[-2:]) if out else "（无输出）"
            err = (p.stderr or "").strip()
            if p.returncode == 0:
                self.msgq.put(("sweep", "✔ 额度巡检完成：%s" % tail, GREEN))
            else:
                self.msgq.put(("sweep", "额度巡检失败(rc=%s)：%s" % (p.returncode, (err or tail)[-160:]), RED))
        except Exception as e:
            self.msgq.put(("sweep", "额度巡检异常: %s: %s" % (type(e).__name__, e), RED))

    # ---------------------------------------------------------------- 喵喵旅行
    def _start_cat(self, mode):
        """mode=depart 批量派喵喵出门；mode=claim 只回收到了站的礼物。"""
        if getattr(self, "_cat_busy", False):
            self.set_bar("喵喵任务还在跑，等这批回来再点。", YELLOW)
            return
        self._cat_busy = True
        for b in (getattr(self, "btn_cat", None), getattr(self, "btn_cat_claim", None)):
            try:
                b.config(state="disabled")
            except Exception:
                pass
        tip = ("→ 开始给全部账号派喵喵去旅游（没领养喵喵的会跳过）……" if mode != "claim"
               else "→ 开始回收已经到站的喵喵礼物……")
        self.set_bar(tip, YELLOW)
        threading.Thread(target=self._cat_worker, args=(list(NAME.keys()), mode), daemon=True).start()

    def cat_travel_all(self):
        self._start_cat("depart")

    def cat_claim_all(self):
        self._start_cat("claim")

    def _cat_worker(self, uids, mode):
        try:
            res = WM.buddy_run_many(uids, mode=mode)
            ok_n = sum(1 for r in res if r.get("ok"))
            skip = [r for r in res if r.get("skip")]
            bad = [r for r in res if not r.get("ok") and not r.get("skip")]
            head = "派喵喵" if mode != "claim" else "喵喵领奖"
            txt = "✔ %s完成：%d 个成功" % (head, ok_n)
            if skip:
                txt += "，%d 个跳过（%s）" % (len(skip), str(skip[0].get("msg") or "")[:40])
            if bad:
                txt += "，%d 个失败（例：%s）" % (len(bad), str(bad[0].get("msg") or "")[:60])
            self.msgq.put(("cat", txt, GREEN if ok_n else YELLOW))
        except Exception as e:
            self.msgq.put(("cat", "喵喵任务失败: %s: %s" % (type(e).__name__, e), RED))

    # ---------------------------------------------------------------- 到期分布
    def show_credit_popup(self):
        """积分到期分布弹窗（对标 WorkDaddy 的「积分到期分布」）。"""
        try:
            bk = WM.summarize_credit_days(CREDIT_INFO)
        except Exception:
            bk = {}
        win = tk.Toplevel(self.root)
        win.title("积分到期分布 · %s" % WM.APP_NAME)
        win.configure(bg=PANEL)
        win.geometry("640x560")
        try:
            win.attributes("-topmost", bool(self.on_top.get()))
        except Exception:
            pass
        fm = ("Microsoft YaHei UI", 9)
        tk.Label(win, text="积分到期分布", bg=PANEL, fg=FG,
                 font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w", padx=14, pady=(12, 0))
        tk.Label(win, text="按剩余天数统计全部账号的可用积分；越靠上的越先蒸发，先花它。",
                 bg=PANEL, fg=MUTED, font=fm).pack(anchor="w", padx=14, pady=(2, 8))

        order = [("h24", "24小时内", RED), ("d7", "7天内", YELLOW),
                 ("d30", "30天内", CYAN), ("later", "更久", GREEN),
                 ("unknown", "有效期未知", MUTED), ("expired", "已过期", MUTED)]
        tot = 0.0
        for k, _l, _c in order:
            try:
                tot += float(bk.get(k) or 0)
            except Exception:
                pass
        for key, label, color in order:
            try:
                v = float(bk.get(key) or 0)
            except Exception:
                v = 0.0
            pct = (v / tot * 100.0) if tot else 0.0
            row = tk.Frame(win, bg=PANEL)
            row.pack(fill="x", padx=14, pady=2)
            tk.Label(row, text=label, width=9, anchor="w", bg=PANEL, fg=color, font=fm).pack(side="left")
            barw = max(2, int(300 * pct / 100.0))
            bar = tk.Frame(row, bg=color, width=barw, height=13)
            bar.pack_propagate(False)
            bar.pack(side="left", padx=8)
            tk.Label(row, text="%s（%.0f%%）" % (fmt_credits(v), pct),
                     bg=PANEL, fg=FG, font=fm).pack(side="left")

        tk.Frame(win, bg=HEAD, height=1).pack(fill="x", padx=14, pady=8)
        tk.Label(win, text="按最近到期排序（前面几个先过期，切号时优先上）",
                 bg=PANEL, fg=FG, font=fm).pack(anchor="w", padx=14)

        wrap = tk.Frame(win, bg=PANEL)
        wrap.pack(fill="both", expand=True, padx=14, pady=(4, 8))
        cols = ("name", "exp", "days", "bal", "segs", "src")
        heads = ("账号", "最近到期", "剩余", "余额 credits", "积分段数", "来源")
        t = ttk.Treeview(wrap, columns=cols, show="headings", height=10)
        for c, h, w, a in zip(cols, heads, (120, 104, 78, 96, 78, 76),
                              ("w", "center", "center", "e", "center", "center")):
            t.heading(c, text=h)
            t.column(c, width=w, anchor=a)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        t.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")

        rows = []
        for uid, ent in CREDIT_INFO.items():
            if not isinstance(ent, dict):
                continue
            ne = ent.get("nearestExpiry")
            rows.append((ne or 9e18, uid, ent))
        rows.sort(key=lambda x: x[0])
        n_uni = n_unknown = n_none = 0
        for _ne, uid, ent in rows:
            if ent.get("unlimited"):
                n_uni += 1
            if not ent.get("nearestExpiry"):
                n_unknown += 1
            if ent.get("credits") is None:
                n_none += 1
            t.insert("", "end", values=(
                NAME.get(uid, uid[:8]),
                fmt_cr_exp(ent.get("nearestExpiry")),
                fmt_cr_days(ent.get("days"), ent.get("nearestExpiry")),
                fmt_credits(ent.get("credits")),
                len(ent.get("segments") or []),
                ent.get("from") or "—"))

        tk.Label(win, text="账号 %d 个 · 未取到余额 %d 个 · 不限量 %d 个 · 有效期未知 %d 个 · 合计 %s"
                          % (len(rows), n_none, n_uni, n_unknown, fmt_credits(tot)),
                 bg=PANEL, fg=MUTED, font=fm).pack(anchor="w", padx=14)
        RoundBtn(win, text="关闭", command=win.destroy, bg=ACCENT, fg="#ffffff",
                 hover="#7a6ee0", edge=ACCENT, padx=20, pady=5,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(pady=10)

    # ---------------------------------------------------------------- 兜底重启
    def restart_wb_manual(self):
        if self.busy:
            self.set_bar("正在忙，等这次跑完再点。", YELLOW)
            return
        self._start_busy("重启 WB 中…",
                         "→ 兜底重启 WorkBuddy（约 20~90 秒，期间反代拿不到号）", YELLOW)
        threading.Thread(target=self._restart_worker, daemon=True).start()

    def _restart_worker(self):
        try:
            ok = WM.restart_wb()
            if ok:
                self.msgq.put(("done", "✔ WorkBuddy 已带 CDP %d 重启完成" % int(WM.cfg()["cdp_port"]), GREEN))
            else:
                st = WM.restart_state() if hasattr(WM, "restart_state") else {}
                why = (st.get("restart_fail_reason") or "未知原因")
                detail = str(st.get("detail") or "")
                self.msgq.put(("done", "重启失败：%s%s（详见 %s）"
                               % (why, ("｜" + detail[:80]) if detail else "", WM.LOG_FILE), RED))
        except Exception as e:
            self.msgq.put(("done", "重启炸了: %s: %s" % (type(e).__name__, e), RED))

    # ---------------------------------------------------------------- 消息 / 心跳
    def _drain_msgs(self):
        done = False
        while True:
            try:
                item = self.msgq.get_nowait()
            except queue.Empty:
                break
            kind, text, color = item[0], item[1], (item[2] if len(item) > 2 else FG)
            if kind == "bar":
                self.set_bar(text, color or YELLOW)
            elif kind == "models":
                try:
                    if hasattr(self, "lbl_models"):
                        self.lbl_models.config(text=str(text), fg=color or MUTED)
                except Exception:
                    pass
            elif kind == "popup":
                if callable(text):
                    try:
                        text()
                    except Exception as e:
                        self.set_bar("弹窗渲染失败: %s: %s" % (type(e).__name__, e), RED)
            elif kind in ("done", "model", "refresh"):
                if text:
                    self.set_bar(text, color or FG)
                self.busy = False
                self.busy_model = False
                done = True
            elif kind == "oauth":
                self.set_bar(text, color or FG)
                self._oauth_busy = False
                try:
                    self.btn_login.config(state="normal")
                except Exception:
                    pass
                done = True
            elif kind == "claim":
                self.set_bar(text, color or FG)
                self._claim_busy = False
                try:
                    self.btn_claim.config(state="normal")
                except Exception:
                    pass
                done = True
            elif kind == "cat":
                self.set_bar(text, color or FG)
                self._cat_busy = False
                for b in (getattr(self, "btn_cat", None), getattr(self, "btn_cat_claim", None)):
                    try:
                        b.config(state="normal")
                    except Exception:
                        pass
                done = True
            elif kind == "sweep":
                self.set_bar(text, color or FG)
                self._sweep_busy = False
                try:
                    self.btn_sweep.config(state="normal")
                except Exception:
                    pass
                done = True
        if done:
            try:
                self.lbl_hint.config(text="双击账号行=无感切号　双击模型行=切模型（互不影响）\n切号优先烧快到期的积分（credit_expiry_first）")
            except Exception:
                pass
            self.safe_refresh()

    def _credit_tip_for(self, iid, col):
        """给「余额 / 积分最近到期」列供悬浮文本（0.7.6）。"""
        uid = (getattr(self, "rowmap", {}) or {}).get(iid)
        if not uid:
            return None
        ent = CREDIT_INFO.get(uid) or {}
        return credit_tip_text(uid, ent, NAME.get(uid) or "")

    def _toggle_top(self):
        try:
            self.root.attributes("-topmost", bool(self.on_top.get()))
        except Exception:
            pass

    def tick(self):
        """每秒刷新倒计时，5 秒重载一次数据；顺带把后台线程进度搬到界面"""
        try:
            self._tick_body()
        except Exception:
            pass
        finally:
            # after 必须无条件续命：以前任何一次异常都会让这条链断掉，
            # 表现就是「点刷新没反应、界面冻在几十分钟前的样子」。
            self.root.after(1000, self.tick)

    def _tick_body(self):
        self._drain_msgs()
        ledger = self.cache.get("ledger") or {}
        cols = list(self.t1["columns"])
        i_state = cols.index("state") if "state" in cols else -1
        i_left = cols.index("left") if "left" in cols else -1
        if i_state >= 0 and i_left >= 0:
            for iid in self.t1.get_children():
                uid = (getattr(self, "rowmap", {}) or {}).get(iid)
                if not uid:
                    continue
                v = list(self.t1.item(iid, "values"))
                if len(v) <= i_left:
                    continue
                if v[i_state] == "限流中" and v[i_left] not in ("—", "已解禁"):
                    clear_at = (ledger.get(uid) or {}).get("clear_at") or 0
                    left = fmt_left(clear_at)
                    if left != v[i_left]:
                        v[i_left] = left
                        self.t1.item(iid, values=v)
        if self.auto.get():
            self._cnt = getattr(self, "_cnt", 0) + 1
            if self._cnt % 5 == 0:
                self.safe_refresh(silent=True)


def _ensure_stdio():
    """pythonw.exe 启动时 sys.stdout / sys.stderr 为 None，
    任何 print / 异常回溯都会抛 AttributeError 把窗口带崩，这里统一兜底到日志文件。"""
    try:
        logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
        os.makedirs(logdir, exist_ok=True)
        f = open(os.path.join(logdir, "dashboard.log"), "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = f
        if sys.stderr is None:
            sys.stderr = f
    except Exception:
        pass


_PANEL_MUTEX = None


def _single_instance_guard():
    """单实例锁：同一个命名互斥体只允许一个 Tk 面板实例。
    已有实例在跑时返回 None，调用方直接退出，不再创建第二个窗口。
    （双击图标 / 新面板重复触发"旧面板"都会撞在这里）"""
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.restype = wintypes.HANDLE
        k.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        h = k.CreateMutexW(None, False, "Local\\workmom_dashboard_panel")
        err = ctypes.get_last_error()
        if not h:
            return True            # 拿不到句柄：放行，宁可多开也别打不开
        if err == 183:             # ERROR_ALREADY_EXISTS
            return None
        return h                   # 句柄必须全局持有，否则会被回收释放掉锁
    except Exception:
        return True


def main():
    _ensure_stdio()
    global _PANEL_MUTEX
    _PANEL_MUTEX = _single_instance_guard()
    if _PANEL_MUTEX is None:
        try:
            print("[dashboard] 已有面板实例在运行，本次启动自动退出")
        except Exception:
            pass
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
