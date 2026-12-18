# -*- coding: utf-8 -*-
"""workmom HTML 面板 · 批2 动作层（纯逻辑，无 GUI 依赖）。

设计原则
--------
1. 全部复用 workmom_core / workmom_extras / dashboard 的既有能力，不重写算法。
2. 每个动作返回统一结构：{ok: bool, msg: str, payload: {title,note,summary,cols,rows}?, reload: bool}
   payload 是给前端弹窗表格用的，字段和旧 Tk 面板 _popup_table(title,note,cols,heads,rows) 一一对应。
3. 批量动作的底层返回结构不完全统一，所以解析一律宽松：解析不出来就保留 raw，
   前端有「原始返回」可以看真身——绝不为了让表格好看而丢信息。
"""
import json
import os
import subprocess
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

LOGDIR = os.path.join(BASE, "logs")
LOG_FILE = os.path.join(LOGDIR, "panel_html.log")
DATADIR = os.path.join(BASE, "data")

import workmom_core as WM
import dashboard as D

XM = None
XM_ERR = ""
try:
    import workmom_extras as XM
except Exception as e:  # pragma: no cover
    XM_ERR = "%s: %s" % (type(e).__name__, e)


def log(msg):
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("[%s] [act] %s\n" % (ts, msg if isinstance(msg, str) else repr(msg)))
    except Exception:
        pass


# 长耗时动作的中间进度回调：由面板注入（panel_html 启动时调 set_progress_hook）。
# 没有面板（命令行/测试）时静默降级成只写日志，绝不因为没 UI 就报错。
_PROGRESS_HOOK = None


def set_progress_hook(fn):
    """注入中间进度接收器：fn(msg:str, level:str) -> None。传 None 卸载。"""
    global _PROGRESS_HOOK
    _PROGRESS_HOOK = fn


def _progress(msg, level="info"):
    log("[progress] %s" % msg)
    hook = _PROGRESS_HOOK
    if hook is None:
        return
    try:
        hook(str(msg), level)
    except Exception:
        log("进度回调失败\n" + traceback.format_exc())


# ---------------------------------------------------------------- 通用小工具

_ENC_MARKS = ("$wbEncrypted", "envelope")


def _plain(v):
    if isinstance(v, str):
        s = v.strip()
        if s and not any(m in s for m in _ENC_MARKS):
            return s
    return ""


def _meta():
    try:
        return WM.load_meta() or {}
    except Exception:
        return {}


def name_of(uid, meta=None):
    meta = meta if meta is not None else _meta()
    ent = meta.get(uid) if isinstance(meta, dict) else None
    if isinstance(ent, dict):
        n = _plain(ent.get("nickname"))
        if n:
            return n
    n = _plain((getattr(D, "NAME", {}) or {}).get(uid))
    if n:
        return n
    return (uid or "")[:8]


def all_uids():
    try:
        return [a.get("uid") for a in (WM.list_accounts() or []) if a.get("uid")]
    except Exception:
        log("list_accounts 失败\n" + traceback.format_exc())
        return []


def fmtc(v):
    try:
        return D.fmt_credits(v)
    except Exception:
        return str(v)


def _table(title, note, cols, rows, summary="", raw=None, reload=False,
           kpis=None, bars=None, layout="", note_title="口径说明", hbars=None):
    """统一表格 payload。

    可选可视化字段（老调用方不传，行为完全不变）：
      kpis   : [{label, value, sub}] 顶部大数字卡片
      bars   : [{label, value, text}] 迷你柱状趋势
      layout : "wide" 时前端按 cols[].w 定宽渲染，列内容不再被省略号截断
      hbars  : [{label, value, text, pct}] 横向条形排行（谁在烧钱一眼看出）
    """
    p = {"title": title, "note": note, "summary": summary, "cols": cols, "rows": rows}
    if kpis:
        p["kpis"] = kpis
    if bars:
        p["bars"] = bars
    if hbars:
        p["hbars"] = hbars
    if layout:
        p["layout"] = layout
        p["note_title"] = note_title
    if raw is not None:
        p["raw"] = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
    return p


def _col(k, label, w=120, align="center"):
    return {"k": k, "label": label, "w": w, "align": align}


def _pick(d, *keys, **kw):
    default = kw.get("default", "")
    if isinstance(d, dict):
        for k in keys:
            if k in d and d[k] not in (None, "", []):
                return d[k]
    return default


def batch_items(res):
    """把批量返回尽力摊平成 list[dict]。摊不平就返回 None。"""
    if isinstance(res, list):
        return [x if isinstance(x, dict) else {"raw": x} for x in res]
    if isinstance(res, dict):
        for k in ("results", "rows", "items", "accounts", "detail", "list"):
            v = res.get(k)
            if isinstance(v, list):
                return [dict(x, uid=_pick(x, "uid", "id", "account")) if isinstance(x, dict)
                        else {"uid": "", "raw": x} for x in v]
            if isinstance(v, dict):
                return [dict(val, uid=key) if isinstance(val, dict) else {"uid": key, "raw": val}
                        for key, val in v.items()]
        cand = [dict(v, uid=k) if isinstance(v, dict) else {"uid": k, "raw": v}
                for k, v in res.items()
                if isinstance(v, (dict, str, bool)) and not str(k).startswith("_")
                and k not in ("ok", "msg", "summary", "total", "n")
                and (isinstance(v, dict) or isinstance(v, bool) or isinstance(v, str))]
        if len(cand) >= 1 and all(_looks_uid(c.get("uid")) for c in cand):
            return cand
    return None


def _looks_uid(v):
    s = str(v or "")
    return len(s) >= 6 and all(c in "0123456789abcdefABCDEF-" for c in s)


def batch_summary(items):
    ok = bad = skip = 0
    for it in items or []:
        o = it.get("ok")
        if it.get("skipped") or it.get("skip"):
            skip += 1
        elif o is True:
            ok += 1
        elif o is False:
            bad += 1
    return ok, bad, skip


def batch_rows(items, meta=None):
    meta = meta if meta is not None else _meta()
    rows = []
    for it in (items or [])[:300]:
        uid = str(_pick(it, "uid", "id", "account") or "")
        o = it.get("ok")
        if it.get("skipped") or it.get("skip"):
            st, cls = "跳过", "c-muted"
        elif it.get("already") is True and o is not False:
            # 今天早领过了属于正常结果，标成“已领过”，别再混进失败的红色里
            st, cls = "✔ 已领过", "c-green"
        elif o is True:
            st, cls = "✔ 成功", "c-green"
        elif o is False:
            st, cls = "✘ 失败", "c-red"
        else:
            st, cls = "—", "c-muted"
        note = str(_pick(it, "error", "err", "msg", "reason", "note") or "")
        extra = str(_pick(it, "raw", default="") or "")
        rows.append({"name": name_of(uid, meta) if uid else "-", "st": st, "cls": cls,
                     "note": (note or extra)[:180]})
    return rows


BATCH_COLS = [_col("name", "账号", 150, "left"), _col("st", "结果", 90),
              _col("note", "说明", 460, "left")]


# ---------------------------------------------------------------- 1. 模型清单

def models_payload():
    if XM is None:
        return {"ok": False, "error": "workmom_extras 导入失败：%s" % XM_ERR}
    try:
        cat = XM.model_catalog() or {}
    except Exception as e:
        log("model_catalog 失败\n" + traceback.format_exc())
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    alive = set(cat.get("alive") or [])
    dead = set(cat.get("dead") or [])
    unknown = set(cat.get("unknown") or [])
    known = set(cat.get("known") or [])
    cur = str(cat.get("current") or "")
    names = []
    for src in (cat.get("catalog") or [], cat.get("known") or [], cat.get("alive") or [],
                cat.get("dead") or [], cat.get("unknown") or []):
        for m in src or []:
            if isinstance(m, str) and m not in names:
                names.append(m)
    rows = []
    for m in names:
        if m in alive:
            st, cls = "可用", "c-green"
        elif m in dead:
            st, cls = "已下线", "c-red"
        elif m in unknown:
            st, cls = "未验", "c-yellow"
        else:
            st, cls = "台账外", "c-muted"
        tags = []
        if m == cur:
            tags.append("当前在用")
        if m in known:
            tags.append("客户端目录")
        rows.append({"model": m, "st": st, "cls": cls, "tag": "　".join(tags)})
    rows.sort(key=lambda r: (0 if r["model"] == cur else 1, r["st"] != "可用", r["model"]))

    try:
        brief = XM.models_brief()
    except Exception:
        brief = ""
    at = cat.get("at")
    when = time.strftime("%m-%d %H:%M", time.localtime(float(at))) if at else "未知"
    note = ("%s\n清单时间 %s　当前模型 %s　目录 %s 个　可用 %d　下线 %d　未验 %d"
            % (brief or "", when, cur or "-", cat.get("n_catalog") or len(names),
               len(alive), len(dead), len(unknown)))
    if not cat.get("catalog_only") is False:
        note += "\n注：目录里的模型没真探活时状态可能是旧的，点「刷新模型+探活」才会更新。"
    return {"ok": True, "payload": _table(
        "模型清单", note,
        [_col("model", "模型", 240, "left"), _col("st", "状态", 90), _col("tag", "备注", 220, "left")],
        rows,
        summary="共 %d 个模型｜可用 %d｜已下线 %d｜未验 %d" % (len(rows), len(alive), len(dead), len(unknown)),
        raw=cat)}


def do_refresh_models():
    if XM is None:
        return {"ok": False, "msg": "workmom_extras 导入失败：%s" % XM_ERR}
    t0 = time.time()
    try:
        res = XM.refresh_models(apply=True, probe=True, keep_unknown=True)
    except Exception as e:
        log("refresh_models 失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "刷新模型失败：%s: %s" % (type(e).__name__, e)}
    secs = time.time() - t0
    try:
        brief = XM.models_brief()
    except Exception:
        brief = ""
    n_ok = n_dir = 0
    if isinstance(res, dict):
        n_ok = len(res.get("alive") or [])
        n_dir = res.get("n_catalog") or len(res.get("catalog") or [])
    msg = "模型目录刷新完成：可用 %s 个｜目录 %s 个｜耗时 %.1fs" % (n_ok or "?", n_dir or "?", secs)
    if brief:
        msg += "（%s）" % brief
    p = models_payload()
    return {"ok": True, "msg": msg, "payload": p.get("payload"), "reload": True}


def do_model_check():
    """模型体检：allow_switch=False，绝不自动换掉当前模型。"""
    t0 = time.time()
    res = WM.refresh_model_health(allow_switch=False, reason="panel_html", limit=0)
    alive = dead = 0
    models = (res or {}).get("models") if isinstance(res, dict) else None
    if isinstance(models, dict):
        for _, rec in models.items():
            if (rec or {}).get("alive") is False:
                dead += 1
            elif (rec or {}).get("alive") is True:
                alive += 1
    return {"ok": True, "reload": True,
            "msg": "模型体检完成：%d 个活着，%d 个已下线（当前模型没动）· 耗时 %.1fs"
                   % (alive, dead, time.time() - t0)}


# ---------------------------------------------------------------- 2. 成长中心

def do_growth():
    if XM is None:
        return {"ok": False, "msg": "workmom_extras 导入失败：%s" % XM_ERR}
    uids = all_uids()
    if not uids:
        return {"ok": False, "msg": "没有账号"}
    t0 = time.time()
    try:
        res = XM.growth_run_many(uids=uids, workers=3)
    except Exception as e:
        log("growth_run_many 失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "成长中心失败：%s: %s" % (type(e).__name__, e)}
    items = batch_items(res) or []
    meta = _meta()
    rows = []
    for it in items[:300]:
        uid = str(_pick(it, "uid", "id") or "")
        lot = it.get("lottery") if isinstance(it.get("lottery"), dict) else {}
        tsk = it.get("tasks") if isinstance(it.get("tasks"), dict) else {}
        box = it.get("box") if isinstance(it.get("box"), dict) else {}
        fb = it.get("first_buddy") if isinstance(it.get("first_buddy"), dict) else {}
        err = str(_pick(it, "error", "err") or "")
        note = err
        if not note and fb.get("err"):
            note = "首喵: " + str(fb.get("err"))[:80]
        rows.append({
            "name": name_of(uid, meta) if uid else "-",
            "lottery": str(lot.get("credit") if lot.get("credit") is not None else ("✓" if lot.get("drawn") else "—")),
            "tasks": str(tsk.get("accepted") if tsk.get("accepted") is not None else _pick(tsk, "count", default="—")),
            "box": ("✓" if box.get("opened") else "—"),
            "buddy": ("✓ " + str(fb.get("name") or "")) if fb.get("ok") else ("✘" if fb else "—"),
            "note": note[:120],
        })
    ok = bad = 0
    for it in items:
        if it.get("ok") is True:
            ok += 1
        elif it.get("ok") is False:
            bad += 1
    msg = "成长中心完成：%d 个号正常，%d 个有错 · 耗时 %.1fs" % (ok, bad, time.time() - t0)
    return {"ok": True, "msg": msg, "payload": _table(
        "成长中心", "逐号跑：每日抽奖 + 接任务 + 开盲盒 + 首喵\n本次 %d 个账号，耗时 %.1fs" % (len(items), time.time() - t0),
        [_col("name", "账号", 150, "left"), _col("lottery", "抽奖", 90),
         _col("tasks", "接任务", 80), _col("box", "盲盒", 80),
         _col("buddy", "首喵", 130, "left"), _col("note", "备注", 300, "left")],
        rows, summary=msg, raw=res)}


# ---------------------------------------------------------------- 3. 每日积分 / Token 用量

def _credit_ledger_freshness():
    """返回 (本地积分账本里最新的日期, 账本里的账号数)。读不到就当没记过账。"""
    try:
        with open(os.path.join(DATADIR, "credit_daily.json"), "r", encoding="utf-8") as f:
            led = json.load(f) or {}
    except Exception:
        return "", 0
    accs = led.get("accounts") or {}
    latest = ""
    for _uid, acc in accs.items():
        for day in ((acc or {}).get("days") or {}):
            if str(day) > latest:
                latest = str(day)
    return latest, len(accs)


def _usage_log_by_day(days=7):
    """反代记账兜底：按天统计真实请求数/模型数（日志里没有账号和 credits 字段）。"""
    path = _usage_log_path()
    out = {}
    if not os.path.exists(path):
        return out
    import datetime as _dt
    today = _dt.date.today()
    axis = set((today - _dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(int(days)))
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    d = json.loads(ln)
                except Exception:
                    continue
                if not isinstance(d, dict):
                    continue
                day = str(d.get("day") or "").strip()
                if day in axis:
                    a = out.setdefault(day, {"requests": 0, "models": set()})
                    a["requests"] += 1
                    a["models"].add(str(d.get("model") or "unknown"))
    except Exception:
        log("统计 usage.jsonl 失败\n" + traceback.format_exc())
    return out


# 同一进程 10 分钟内不重复拉官方账单，避免每点一次就联网扫 9 个号
_CREDIT_SYNC = {"at": 0.0}
CREDIT_SYNC_MIN_INTERVAL = 600


def credit_daily_payload(days=7, sync="auto"):
    if XM is None:
        return {"ok": False, "error": "workmom_extras 导入失败：%s" % XM_ERR}
    try:
        days = max(1, int(days or 7))
    except Exception:
        days = 7

    # 1) 账本过期就先拉一次官方账单；失败不影响返回，只是继续用本地数据
    sync_note = ""
    latest, n_acc = _credit_ledger_freshness()
    today_s = time.strftime("%Y-%m-%d")
    want_sync = str(sync).lower() not in ("0", "false", "no", "off")
    if want_sync and str(latest) < today_s and time.time() - _CREDIT_SYNC["at"] > CREDIT_SYNC_MIN_INTERVAL:
        _CREDIT_SYNC["at"] = time.time()
        try:
            _progress("正在拉官方 usage 账单（%d 天，逐个账号，可能十几秒）…" % min(days, 7))
            r = XM.usage_sync_many(days=min(days, 7), workers=3) or {}
            sync_note = "已同步官方账单：%d/%d 个账号成功，共 %d 条用量" % (
                r.get("ok") or 0, r.get("accounts") or 0, r.get("rows_total") or 0)
            latest, n_acc = _credit_ledger_freshness()
        except Exception as e:
            log("usage_sync_many 失败\n" + traceback.format_exc())
            sync_note = "拉官方账单失败（%s: %s），本次用本地账本 + 反代日志" % (
                type(e).__name__, e)

    try:
        rep = XM.daily_summary(days) or {}
    except Exception as e:
        log("daily_summary 失败\n" + traceback.format_exc())
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    # 2) 官方账本没覆盖的天，用反代真实记账的请求数顶上（credits 标「—」，不假造 0）
    fb_by_day = _usage_log_by_day(days)
    rows = []
    fallback_days = 0
    sum_credit = 0.0
    sum_req = 0
    today_row = {}
    for it in (rep.get("table") or []):
        day = str(it.get("day") or "")
        credit = float(it.get("credit") or 0)
        req = int(it.get("requests") or 0)
        acct = int(it.get("accounts") or 0)
        fb = fb_by_day.get(day) or {}
        if credit <= 0 and req <= 0 and (fb.get("requests") or 0) > 0:
            fallback_days += 1
            r = {"day": day, "credit": "—", "req": str(fb.get("requests") or 0), "acct": "—"}
            sum_req += int(fb.get("requests") or 0)
        else:
            r = {"day": day, "credit": fmtc(credit), "req": str(req), "acct": str(acct)}
            sum_credit += credit
            sum_req += req
        rows.append(r)
        today_row = r

    bars = []
    for it in (rep.get("table") or []):
        _c = float(it.get("credit") or 0)
        bars.append({"label": str(it.get("day") or "")[5:], "value": round(_c, 4),
                     "text": (fmtc(_c) if _c > 0 else "—")})

    total = float(rep.get("total") or 0)
    avg = float(rep.get("avg") or 0)
    td = rep.get("today") or {}
    kpis = [
        {"label": "近 %d 天消耗" % days, "value": fmtc(total), "sub": "credits"},
        {"label": "日均", "value": fmtc(avg), "sub": "credits/天"},
        {"label": "今日", "value": fmtc(td.get("credit") or 0),
         "sub": "%s ／ %d 次请求" % (today_s, int(td.get("requests") or 0))},
        {"label": "反代请求", "value": "{:,}".format(int(sum_req)), "sub": "近 %d 天（真实记账）" % days},
        {"label": "账本账号", "value": str(n_acc), "sub": "最后记账 %s" % (latest or "从未")},
        {"label": "数据完整度",
         "value": ("%d/%d 天" % (len(rows) - fallback_days, len(rows))) if rows else "—",
         "sub": ("官方账单；另 %d 天只有反代日志" % fallback_days) if fallback_days else "官方账单全覆盖"},
    ]

    note_lines = []
    if sync_note:
        note_lines.append(sync_note)
    note_lines.append("数据源：官方 usage 账单（workmom_extras.credit_daily.json 账本）")
    note_lines.append("账本最后记账 %s，覆盖 %d 个账号；近 %d 天官方账单覆盖 %d 天"
                      % (latest or "从未", n_acc, days, len(rows) - fallback_days))
    if fallback_days:
        note_lines.append("其中 %d 天官方账单没有数据：表格里 credits/账号数显示「—」，"
                          "请求数取自反代真实记账 logs/usage.jsonl，不是 0" % fallback_days)
    note_lines.append("要现拉一次官方账单：点「更多 → 报表 → 同步官方积分账单」；"
                      "本卡片在账本没过期时也会自动拉（同进程 10 分钟内只拉一次，避免频繁扫号）。")
    note = "\n".join(note_lines)

    top = rep.get("by_model") or []
    if fallback_days and total <= 0:
        summary = "近 %d 天：官方账单未覆盖（表里请求数来自反代真实记账）" % days
    else:
        summary = "近 %d 天：%s credits%s" % (
            rep.get("days") or days, fmtc(total),
            ("（%d 天缺官方账单）" % fallback_days) if fallback_days else "")

    return {"ok": True, "payload": _table(
        "每日积分消耗", note,
        [_col("day", "日期", 120, "left"), _col("credit", "消耗 credits", 128, "right"),
         _col("req", "请求数", 96, "right"), _col("acct", "账号数", 96, "right")],
        rows, summary=summary,
        kpis=kpis, bars=bars, layout="wide",
        note_title="数据来源与同步说明",
        raw={"days": days, "ledger_latest": latest, "ledger_accounts": n_acc,
             "sync": sync_note, "fallback_days": fallback_days,
             "by_model": top, "by_account": rep.get("by_account") or []})}


def credit_sync(days=7):
    """强制现拉一次官方积分账单（忽略 10 分钟节流），给面板「同步官方积分账单」用。

    拉完直接把 7 天报表 payload 一起返回，前端会顺手把卡片打开，省一次点击。
    """
    if XM is None:
        return {"ok": False, "msg": "workmom_extras 导入失败：%s" % XM_ERR}
    try:
        days = max(1, min(90, int(days or 7)))
    except Exception:
        days = 7
    _CREDIT_SYNC["at"] = 0.0
    before = _credit_ledger_freshness()
    try:
        _progress("正在拉官方 usage 账单（%d 天，逐个账号，十几秒到一分钟）…" % min(days, 7))
        r = XM.usage_sync_many(days=min(days, 7), workers=3) or {}
    except Exception as e:
        log("credit_sync 失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "拉官方账单失败：%s: %s" % (type(e).__name__, e)}
    _CREDIT_SYNC["at"] = time.time()
    latest, n_acc = _credit_ledger_freshness()
    msg = "已拉官方账单：%d/%d 个账号成功，%s 条用量；账本 %s → %s，共 %d 个账号" % (
        int(r.get("ok") or 0), int(r.get("accounts") or 0),
        "{:,}".format(int(r.get("rows_total") or 0)),
        before[0] or "从未", latest or "未更新", n_acc)
    if int(r.get("ok") or 0) <= 0:
        msg += "（全失败：多半是账号凭据解不开或官方接口不通，看面板日志）"
    out = {"ok": int(r.get("ok") or 0) > 0, "msg": msg}
    try:
        rep = credit_daily_payload(days, sync="0")
        if rep.get("ok") and rep.get("payload"):
            out["payload"] = rep["payload"]
    except Exception:
        log("credit_sync 取报表失败\n" + traceback.format_exc())
    return out


def _usage_log_path():
    return os.path.join(LOGDIR, "usage.jsonl")


def _pnum(d, keys):
    for k in keys:
        v = d.get(k)
        if v is None or v == "":
            continue
        try:
            return int(float(v))
        except Exception:
            continue
    return 0


# ---------------------------------------------------------------- Token 价值估算
# 单价口径：真实抓取到的官方 / 中转站公开价，单位 元 / 百万 tokens。
# 2026-12-17 实测来源（不是拍脑袋估的）：
#   · 中转站 https://api.mdapi.vip/models  —— 只售 DeepSeek / Claude / GPT / Grok / Gemini
#     deepseek-v4.1-flash：输入 0.70 / 输出 2.80 / 缓存读 0.014（7 折后价；工作日
#     09:00-12:00、14:00-18:00 北京时间另 ×2 加价）
#   · MiniMax 官网 https://platform.minimax.cn/docs/pricing/overview
#   · Kimi 官网   https://platform.kimi.com/docs/pricing/chat
#   · 智谱官网    https://docs.bigmodel.cn/cn/guide/start/pricing
#   · 阿里云百炼  https://help.aliyun.com/zh/model-studio/qwen-long
# 结构：模型 -> (输入, 输出, 缓存读或 None, 来源标签, 来源URL)
_PRICING_SRC = {
    # —— 中转站 mdapi.vip 实价（本机反代走的就是这条通道）
    "deepseek-v4.1-flash": (0.70, 2.80, 0.014,
                            "中转站 mdapi.vip（7折后；工作日高峰×2）",
                            "https://api.mdapi.vip/models"),
    "deepseek-v4.1-flash-1214": (0.70, 2.80, 0.014,
                                 "中转站 mdapi.vip（7折后）", "https://api.mdapi.vip/models"),
    "deepseek-v4.1-flash-1017": (0.70, 2.80, 0.014,
                                 "中转站 mdapi.vip（7折后）", "https://api.mdapi.vip/models"),
    # —— 中转站不售的型号，走各家官网
    "deepseek-v4-flash": (2.0, 8.0, 0.30, "DeepSeek 官网（中转站无此名）",
                          "https://api-docs.deepseek.com/zh-cn/quick_start/pricing"),
    "deepseek-v4-pro": (9.0, 27.0, 1.40, "DeepSeek 官网",
                        "https://api-docs.deepseek.com/zh-cn/quick_start/pricing"),
    "minimax-m4": (5.0, 20.0, 0.30, "MiniMax 官网",
                   "https://platform.minimax.cn/docs/pricing/overview"),
    "minimax-m3.1": (1.0, 4.0, 0.10, "MiniMax 官网（Flash 档近似）",
                     "https://platform.minimax.cn/docs/pricing/overview"),
    "minimax-m3": (2.10, 8.40, 0.42, "MiniMax 官网（永久五折后）",
                   "https://platform.minimax.cn/docs/pricing/overview"),
    "minimax-m2.7": (1.0, 4.0, 0.10, "MiniMax 官网（Flash 档近似）",
                     "https://platform.minimax.cn/docs/pricing/overview"),
    "minimax-m2.5": (1.0, 4.0, 0.10, "MiniMax 官网（Flash 档近似）",
                     "https://platform.minimax.cn/docs/pricing/overview"),
    "minimax-m2": (2.10, 8.40, 0.42, "MiniMax 官网（历史模型折后价）",
                   "https://platform.minimax.cn/docs/pricing/overview"),
    "kimi-k3.1-pro": (13.0, 68.0, 1.30, "Kimi 官网",
                      "https://platform.kimi.com/docs/pricing/chat"),
    "kimi-k3": (20.0, 100.0, 2.00, "Kimi 官网",
                "https://platform.kimi.com/docs/pricing/chat"),
    "glm-5.4": (8.0, 28.0, 2.00, "智谱官网",
                "https://docs.bigmodel.cn/cn/guide/start/pricing"),
    "glm-5.3-flash": (0.8, 2.8, 0.23, "智谱官网",
                      "https://docs.bigmodel.cn/cn/guide/start/pricing"),
    "glm-5.3": (8.0, 28.0, 2.00, "智谱官网",
                "https://docs.bigmodel.cn/cn/guide/start/pricing"),
    "qwen-long": (0.50, 2.00, None, "阿里云百炼官网（明确不支持缓存）",
                  "https://help.aliyun.com/zh/model-studio/qwen-long"),
    "qwen-long-latest": (0.50, 2.00, None, "阿里云百炼官网（明确不支持缓存）",
                         "https://help.aliyun.com/zh/model-studio/qwen-long"),
}
# 明确不支持 prompt 缓存的型号：下限就等于上限，不能凭空打折
_NO_CACHE_MODELS = ("qwen-long",)

_PRICING_BUILTIN = {k: (v[0], v[1]) for k, v in _PRICING_SRC.items()}
_PRICING_DEFAULT = (5.0, 20.0)
# 缓存命中时的输入单价（元/百万 tokens），用于给出「实际扣费下限」参考
_PRICING_CACHED = {k: v[2] for k, v in _PRICING_SRC.items() if v[2] is not None}

_PRICING_CACHE = {"at": 0.0, "table": None, "default": None}


def _pricing_table():
    """返回 (价格表, 兜底单价)。优先级：config.json 的 pricing 段 > 内置官方价。"""
    now = time.time()
    if _PRICING_CACHE["table"] is not None and now - _PRICING_CACHE["at"] < 30:
        return _PRICING_CACHE["table"], _PRICING_CACHE["default"]
    table = dict(_PRICING_BUILTIN)
    dft = _PRICING_DEFAULT
    cfg = {}
    try:
        with open(os.path.join(BASE, "config.json"), "r", encoding="utf-8") as f:
            cfg = json.load(f) or {}
    except Exception:
        cfg = {}
    pr = cfg.get("pricing") if isinstance(cfg, dict) else None
    if isinstance(pr, dict):
        d = pr.get("default")
        if isinstance(d, (list, tuple)) and len(d) >= 2:
            try:
                dft = (float(d[0]), float(d[1]))
            except Exception:
                pass
        ms = pr.get("models")
        if isinstance(ms, dict):
            for k, v in ms.items():
                if isinstance(v, (list, tuple)) and len(v) >= 2:
                    try:
                        table[str(k).strip().lower()] = (float(v[0]), float(v[1]))
                    except Exception:
                        continue
    _PRICING_CACHE["at"] = now
    _PRICING_CACHE["table"] = table
    _PRICING_CACHE["default"] = dft
    return table, dft


def _price_of(model, table=None, dft=None):
    """按模型名最长前缀匹配单价，返回 (输入价, 输出价, 是否命中官方价)。"""
    if table is None:
        table, dft = _pricing_table()
    if dft is None:
        dft = _PRICING_DEFAULT
    m = str(model or "").strip().lower()
    if not m:
        return dft[0], dft[1], False
    best = None
    for key in table:
        if m == key or m.startswith(key):
            if best is None or len(key) > len(best):
                best = key
    if best is None:
        return dft[0], dft[1], False
    p = table[best]
    return p[0], p[1], True


def _cost_cny(tin, tout, price):
    """按单价估算人民币价值（元），入参是原始整数 tokens。"""
    try:
        pin, pout = float(price[0]), float(price[1])
    except Exception:
        pin, pout = _PRICING_DEFAULT
    return (float(tin or 0) * pin + float(tout or 0) * pout) / 1000000.0


def _price_cached_of(model, table=None, dft=None):
    """缓存命中时的输入单价；未知模型按未命中价的 15% 粗估。"""
    if table is None:
        table, dft = _pricing_table()
    if dft is None:
        dft = _PRICING_DEFAULT
    m = str(model or "").strip().lower()
    for key in _NO_CACHE_MODELS:
        if m == key or m.startswith(key):
            return _price_of(model, table, dft)[0]
    best = None
    for key in _PRICING_CACHED:
        if m == key or m.startswith(key):
            if best is None or len(key) > len(best):
                best = key
    if best is not None:
        return _PRICING_CACHED[best]
    return round(_price_of(model, table, dft)[0] * 0.15, 4)


def _price_src_of(model):
    """返回该模型单价的来源标签与来源 URL（最长前缀匹配）。"""
    m = str(model or "").strip().lower()
    best = None
    for key in _PRICING_SRC:
        if m == key or m.startswith(key):
            if best is None or len(key) > len(best):
                best = key
    if best is None:
        return "兜底估算（未匹配到官方价）", ""
    v = _PRICING_SRC[best]
    return v[3], v[4]


def _money(v):
    """金额显示：上万用「万」，百元以上一位小数，其余两位。"""
    try:
        v = float(v or 0)
    except Exception:
        return "¥0"
    if v >= 10000:
        return "¥%.2f万" % (v / 10000.0)
    if v >= 100:
        return "¥%.1f" % v
    return "¥%.2f" % v


def token_stats_payload(days=30):
    """Token 用量报表：直接读反代真实记账 logs/usage.jsonl，按 天 x 模型 聚合，附价值估算。"""
    path = _usage_log_path()
    if not os.path.exists(path):
        return {"ok": False, "error": "找不到反代记账文件：%s" % path}

    def big(n):
        try:
            n = float(n or 0)
        except Exception:
            return "0"
        for unit in ("", "K", "M", "G"):
            if abs(n) < 1000:
                return ("%.1f%s" % (n, unit)) if unit else str(int(n))
            n /= 1000.0
        return "%.1fT" % n

    try:
        days = max(1, int(days or 30))
    except Exception:
        days = 30
    now = time.time()
    cutoff = time.strftime("%Y-%m-%d", time.localtime(now - (days - 1) * 86400))
    today = time.strftime("%Y-%m-%d", time.localtime(now))

    agg = {}
    by_model = {}
    by_day = {}
    lines_cnt = bad = hits = 0
    min_day = max_day = ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                lines_cnt += 1
                try:
                    d = json.loads(ln)
                except Exception:
                    bad += 1
                    continue
                if not isinstance(d, dict):
                    bad += 1
                    continue
                day = str(d.get("day") or "").strip()
                if not day:
                    day = str(d.get("at") or "").strip()[:10]
                if not day:
                    bad += 1
                    continue
                if not min_day or day < min_day:
                    min_day = day
                if not max_day or day > max_day:
                    max_day = day
                if day < cutoff:
                    continue
                ti = _pnum(d, ("in", "input", "input_tokens", "prompt_tokens"))
                to = _pnum(d, ("out", "output", "output_tokens", "completion_tokens"))
                model = str(d.get("model") or "").strip() or "unknown"
                hits += 1
                for box, key in ((agg, (day, model)), (by_model, model), (by_day, day)):
                    a = box.get(key)
                    if a is None:
                        a = box[key] = [0, 0, 0]
                    a[0] += ti
                    a[1] += to
                    a[2] += 1
    except Exception as e:
        log("读取 usage.jsonl 失败\n" + traceback.format_exc())
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    keys = sorted(agg.keys(), key=lambda k: (k[0], agg[k][0] + agg[k][1]), reverse=True)
    rows = []
    tot_in = tot_out = tot_req = 0
    tot_cost = 0.0
    tot_cost_lo = 0.0
    cost_by_model = {}
    cost_by_day = {}
    unknown_models = set()
    price_table, price_default = _pricing_table()
    for k in keys:
        a = agg[k]
        tot_in += a[0]
        tot_out += a[1]
        tot_req += a[2]
        pin, pout, matched = _price_of(k[1], price_table, price_default)
        cost = _cost_cny(a[0], a[1], (pin, pout))
        tot_cost += cost
        tot_cost_lo += _cost_cny(a[0], a[1], (_price_cached_of(k[1], price_table, price_default), pout))
        cost_by_model[k[1]] = cost_by_model.get(k[1], 0.0) + cost
        cost_by_day[k[0]] = cost_by_day.get(k[0], 0.0) + cost
        if not matched and (a[0] + a[1]) > 0:
            unknown_models.add(k[1])
        rows.append({
            "day": k[0],
            "model": k[1],
            "price": "%.2f/%.2f" % (pin, pout),
            "in": big(a[0]),
            "out": big(a[1]),
            "sum": big(a[0] + a[1]),
            "req": str(a[2]),
            "cost": _money(cost),
        })

    tk = sorted(by_model.items(), key=lambda kv: (kv[1][0] + kv[1][1], kv[1][2]), reverse=True)

    # 近 N 天日历轴：只从「最早有数据的这一天」开始画，避免几十根空棒把趋势压扁
    axis_start = time.strftime("%Y-%m-%d", time.localtime(now - (days - 1) * 86400))
    valid_days = [d for d in by_day.keys() if d >= axis_start]
    bars = []
    if valid_days:
        cur = max(axis_start, min(valid_days))
        while cur <= today:
            _a = by_day.get(cur)
            _c = cost_by_day.get(cur, 0.0)
            bars.append({"label": cur[5:], "value": round(_c, 4),
                         "text": (_money(_c) if _a else "—"),
                         "sub": (big((_a[0] + _a[1]) if _a else 0) + " tok") if _a else ""})
            try:
                _t = time.mktime(time.strptime(cur, "%Y-%m-%d")) + 86400
            except Exception:
                break
            cur = time.strftime("%Y-%m-%d", time.localtime(_t))

    avg_cost = tot_cost / float(max(1, len(by_day)))
    kpis = [
        {"label": "输入 tokens", "value": big(tot_in), "sub": "近 %d 天" % days},
        {"label": "输出 tokens", "value": big(tot_out), "sub": "近 %d 天" % days},
        {"label": "请求", "value": "{:,}".format(int(tot_req)), "sub": "次"},
        {"label": "日均约值", "value": _money(avg_cost), "sub": "按有记录的 %d 天算" % len(by_day)},
        {"label": "今日约值", "value": _money(cost_by_day.get(today, 0.0)), "sub": today},
        {"label": "约值区间", "value": _money(tot_cost),
         "sub": "%s ~ %s" % (_money(tot_cost_lo), _money(tot_cost))},
        {"label": "单价来源", "value": "官方/中转站",
         "sub": "6 家官网 + mdapi 实抓"},
    ]

    # 横向条形：哪个模型在烧钱，一眼看出（按金额降序，最多 8 条）
    hbars = []
    if cost_by_model:
        _top = sorted(cost_by_model.items(), key=lambda kv: kv[1], reverse=True)[:8]
        _mx = _top[0][1] if _top else 0.0
        for _name, _c in _top:
            hbars.append({
                "label": _name,
                "value": round(_c, 4),
                "text": _money(_c),
                "pct": round((_c / _mx * 100.0) if _mx > 0 else 0.0, 1),
                "sub": "%.1f%%" % ((_c / tot_cost * 100.0) if tot_cost > 0 else 0.0),
            })

    rest_txt = ""
    if len(tk) > 8:
        rest = [0, 0, 0]
        for _n, a in tk[8:]:
            rest[0] += a[0]
            rest[1] += a[1]
            rest[2] += a[2]
        rest_txt = "另有 %d 个模型合计：输入 %s ／ 输出 %s ／ 请求 %s 次。" % (
            len(tk) - 8, big(rest[0]), big(rest[1]), rest[2])

    # 明细已经全量在上面的表里，note 只留「数据从哪来、约值怎么算」
    note_lines = [
        "数据源：反代真实记账 %s（共 %d 条，%s ~ %s）"
        % (path, lines_cnt, min_day or "-", max_day or "-"),
        "近 %d 天命中 %d 条 ／ %d 天 ／ %d 个模型%s"
        % (days, hits, len(by_day), len(by_model),
           ("；跳过无法解析的行 %d 条" % bad) if bad else ""),
        "明细表排序：日期倒序，同一天按总 token 倒序。" + rest_txt,
        "约值口径：按各家官方 API 公开单价折算的「等价价值」（元/百万 tokens），"
        "真实消耗落在 %s（全程命中缓存·下限）~ %s（未命中缓存·上限）之间；"
        "它不是平台实际扣的积分（平台走 credits 计费，看「每日积分消耗」）。"
        % (_money(tot_cost_lo), _money(tot_cost)),
    ]
    if unknown_models:
        note_lines.append("未匹配到官方单价的模型按兜底 %g/%g 估算：%s"
                          % (price_default[0], price_default[1],
                             "、".join(sorted(unknown_models)[:6])))
    note_lines.append("—— 本报表实际使用的单价（元/百万 tokens，入/出）与来源 ——")
    for _name in sorted(cost_by_model.keys()):
        _pin, _pout, _hit = _price_of(_name, price_table, price_default)
        _tag, _url = _price_src_of(_name)
        note_lines.append("  %-26s 入 %.2f ／ 出 %.2f    ← %s%s"
                          % (_name, _pin, _pout, _tag, ("  " + _url) if _url else ""))
    if unknown_models:
        note_lines.append("  上表标「兜底估算」的型号没查到公开价，按 %g/%g 近似，别当真。"
                          % (price_default[0], price_default[1]))
    note_lines.append("单价会在面板启动时重读一次 config.json；要手工改就加 "
                      "\"pricing\": {\"default\": [输入价, 输出价], "
                      "\"models\": {\"模型名\": [输入价, 输出价]}}（覆盖上面任何一条）。")
    note = "\n".join(note_lines)

    return {"ok": True, "payload": _table(
        "Token 用量", note,
        [_col("day", "日期", 124, "left"), _col("model", "模型", 168, "left"),
         _col("price", "单价 入/出", 108, "right"),
         _col("in", "输入", 84, "right"), _col("out", "输出", 84, "right"),
         _col("sum", "合计", 86, "right"), _col("req", "请求", 70, "right"),
         _col("cost", "约值(元)", 100, "right")],
        rows,
        summary="近 %d 天：输入 %s ／ 输出 %s ／ 请求 %s 次 ／ 约值 %s"
                % (days, big(tot_in), big(tot_out), tot_req, _money(tot_cost)),
        kpis=kpis, bars=bars, hbars=hbars, layout="wide",
        note_title="口径说明（数据从哪来、单价从哪来、约值怎么算）",
        raw={"days": days, "source": path, "by_model": by_model, "by_day": by_day,
             "cost_total": round(tot_cost, 4),
             "cost_by_model": {k: round(v, 4) for k, v in cost_by_model.items()},
             "cost_by_day": {k: round(v, 4) for k, v in cost_by_day.items()},
             "pricing_default": list(price_default),
             "pricing_used": {n: list(_price_of(n, price_table, price_default)[:2])
                              for n in by_model.keys()},
             "pricing_unknown": sorted(unknown_models),
             "pricing_src": {n: _price_src_of(n) for n in by_model.keys()}})}




# ---------------------------------------------------------------- 4. 逐号保活

def keepchat_preview():
    cfg = {}
    if XM is not None:
        try:
            cfg = XM.keepchat_config() or {}
        except Exception:
            cfg = {}
    return {"ok": True, "prompt": cfg.get("prompt") or "1+1=",
            "model": cfg.get("model") or "默认（自动降级链）",
            "interval_days": cfg.get("interval_days"), "enabled": bool(cfg.get("enabled")),
            "n": len(all_uids())}


def do_keepchat():
    if XM is None:
        return {"ok": False, "msg": "workmom_extras 导入失败：%s" % XM_ERR}
    uids = all_uids()
    if not uids:
        return {"ok": False, "msg": "没有账号"}
    cfg = {}
    try:
        cfg = XM.keepchat_config() or {}
    except Exception:
        pass
    prompt = cfg.get("prompt") or "1+1="
    model = cfg.get("model")
    t0 = time.time()

    def one(u):
        t = time.time()
        try:
            r = XM.keepchat_send(u, prompt=prompt, model=model) or {}
            if not isinstance(r, dict):
                r = {"ok": True, "reply": str(r)}
            return {"uid": u, "ok": bool(r.get("ok", True)),
                    "secs": round(time.time() - t, 1),
                    "reply": str(_pick(r, "reply", "text", "content", "answer") or "")[:60],
                    "tries": r.get("tries"), "fallback_from": r.get("fallback_from"),
                    "error": str(_pick(r, "error", "err") or "")}
        except Exception as e:
            return {"uid": u, "ok": False, "secs": round(time.time() - t, 1),
                    "error": "%s: %s" % (type(e).__name__, e)}

    with ThreadPoolExecutor(max_workers=4) as ex:
        items = list(ex.map(one, uids))
    meta = _meta()
    rows = []
    for it in items:
        note = it.get("reply") or it.get("error") or ""
        if it.get("fallback_from"):
            note += "（从 %s 降级）" % it.get("fallback_from")
        rows.append({"name": name_of(it["uid"], meta),
                     "st": "✔ 成功" if it.get("ok") else "✘ 失败",
                     "cls": "c-green" if it.get("ok") else "c-red",
                     "secs": "%ss" % it.get("secs"),
                     "note": note[:150]})
    ok = sum(1 for i in items if i.get("ok"))
    msg = "保活完成：%d/%d 成功 · 模型 %s · 耗时 %.1fs" % (ok, len(items), model or "自动", time.time() - t0)
    return {"ok": True, "msg": msg, "payload": _table(
        "逐号保活", "给每个账号发一条固定消息：%s\n模型：%s（首选失败会自动降到便宜链）"
        % (prompt, model or "自动"), 
        [_col("name", "账号", 150, "left"), _col("st", "结果", 90), _col("secs", "耗时", 70),
         _col("note", "模型回复 / 错误", 420, "left")],
        rows, summary=msg, raw=items)}


# ---------------------------------------------------------------- 5. 领积分

def do_claim():
    uids = all_uids()
    if not uids:
        return {"ok": False, "msg": "没有账号"}
    t0 = time.time()
    try:
        res = WM.claim_all(uids)
    except Exception as e:
        log("claim_all 失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "领积分失败：%s: %s" % (type(e).__name__, e)}
    items = batch_items(res) or []
    ok, bad, skip = batch_summary(items)
    # 旧实现是拿整条结果 json 做子串匹配找 already —— 可字段名本身就叫 "already"，
    # 于是每条都会被算成“今天早领过”，9 个号全失败也照样写“9 个早领过”，纯误报。
    # 现在只认真字段，并把 401 单独点出来（凭证失效和“已领过”是两码事）。
    already = sum(1 for it in items if it.get("already") is True)
    dead = sum(1 for it in items
               if "401" in str(_pick(it, "message", "msg", "error", "err", "note") or ""))
    if items:
        msg = "领积分完成：%d 个成功（其中 %d 个今天早领过了），%d 个失败 · 耗时 %.1fs" % (
            ok, already, bad, time.time() - t0)
        if dead:
            msg += "｜%d 个号凭证失效(HTTP 401)，得先在客户端里重新登录这些号" % dead
        payload = _table("领今日积分", "只领今天的签到积分，已领过的会自动跳过\n" + msg,
                         BATCH_COLS, batch_rows(items), summary=msg, raw=res)
    else:
        msg = "领积分调用完成（底层没返回明细）：%s · 耗时 %.1fs" % (
            json.dumps(res, ensure_ascii=False, default=str)[:200], time.time() - t0)
        payload = None
    return {"ok": True, "msg": msg, "payload": payload, "reload": True}


# ---------------------------------------------------------------- 6. 额度巡检

def do_sweep(hard=False):
    guard = os.path.join(BASE, "workmom_guard.py")
    if not os.path.exists(guard):
        return {"ok": False, "msg": "workmom_guard.py 不存在"}
    py = sys.executable or "python.exe"
    cmd = [py, guard, "--sweep"]
    if hard:
        cmd.append("--hard")
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=BASE, capture_output=True, timeout=900,
                           creationflags=0x08000000)
    except subprocess.TimeoutExpired:
        return {"ok": False, "msg": "额度巡检超时（900 秒）"}
    except Exception as e:
        log("sweep 启动失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "额度巡检启动失败：%s: %s" % (type(e).__name__, e)}
    out = (p.stdout or b"").decode("utf-8", "replace")
    err = (p.stderr or b"").decode("utf-8", "replace")
    tail = [l for l in out.strip().splitlines() if l.strip()][-14:]
    secs = time.time() - t0
    ok = p.returncode == 0
    msg = ("额度巡检完成%s · 耗时 %.1fs" % ("（硬探，忽略失败节流）" if hard else "", secs)) if ok \
        else "额度巡检失败 rc=%s" % p.returncode
    rows = [{"line": l[:200]} for l in tail] or [{"line": "（无输出）"}]
    payload = _table("额度巡检" + ("（硬探）" if hard else ""),
                     msg + ("\nstderr: " + err[-400:] if err.strip() else ""),
                     [_col("line", "输出", 760, "left")], rows, summary=msg,
                     raw=(out + ("\n[stderr]\n" + err if err.strip() else "")))
    return {"ok": ok, "msg": msg, "payload": payload, "reload": True}


# ---------------------------------------------------------------- 7. 喵喵

def do_cat(mode="depart"):
    uids = all_uids()
    if not uids:
        return {"ok": False, "msg": "没有账号"}
    mode = "claim" if str(mode) == "claim" else "depart"
    t0 = time.time()
    try:
        res = WM.buddy_run_many(uids, mode=mode)
    except Exception as e:
        log("buddy_run_many 失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "喵喵失败：%s: %s" % (type(e).__name__, e)}
    items = batch_items(res) or []
    ok, bad, skip = batch_summary(items)
    what = "派喵喵（含到站领奖）" if mode == "depart" else "只领喵喵奖励"
    msg = "喵喵完成（%s）：%d 成功 / %d 跳过 / %d 失败 · 耗时 %.1fs" % (what, ok, skip, bad, time.time() - t0)
    payload = _table("喵喵 · " + what, msg, BATCH_COLS, batch_rows(items),
                     summary=msg, raw=res) if items else None
    return {"ok": True, "msg": msg, "payload": payload}


# ---------------------------------------------------------------- 8. 积分汇总（账号级）

def credit_summary_payload():
    try:
        D.sync_accounts()
    except Exception:
        log("sync_accounts 失败\n" + traceback.format_exc())
    try:
        # 注意：load_credits() 的返回值是 uid -> 余额（float），账号明细（segments/到期）
        # 只在模块级 CREDIT_INFO 里。取错对象会导致过滤后一行都没有。
        D.load_credits()
        credits = D.CREDIT_INFO or {}
    except Exception as e:
        return {"ok": False, "error": "读积分缓存失败：%s: %s" % (type(e).__name__, e)}
    meta = _meta()
    rows = []
    total = 0.0
    for uid, ent in credits.items():
        if not isinstance(ent, dict):
            continue
        amt = ent.get("credits")
        try:
            total += float(amt or 0)
        except Exception:
            pass
        ne = ent.get("nearestExpiry")
        if ne:
            try:
                left = D.fmt_left_precise(WM.credit_expiry_days(ne))
                when = "%s　%s" % (D.fmt_cr_exp(ne), "已过期" if left == "已过期" else "剩" + left)
            except Exception:
                when = str(ne)
        else:
            when = "无到期时间"
        segs = [s for s in (ent.get("segments") or []) if isinstance(s, dict)]
        pos = [s for s in segs if (s.get("remaining") or 0) > 0]
        src = str(ent.get("from") or ent.get("source") or "")
        rows.append({"name": name_of(uid, meta), "credit": fmtc(amt), "when": when,
                     "segs": str(len(pos) or len(segs)), "src": src[:30]})
    rows.sort(key=lambda r: -(float(str(r["credit"]).replace(",", "") or 0)))
    try:
        bk = WM.summarize_credit_days(credits) or {}
    except Exception:
        bk = {}
    def g(k):
        try:
            return fmtc(bk.get(k) or 0)
        except Exception:
            return "0"
    note = ("按账号汇总积分余额与最近到期。总盘：24 小时内 %s｜7 天内 %s｜30 天内 %s｜更久 %s｜无到期 %s"
            % (g("h24"), g("d7"), g("d30"), g("later"), g("unknown")))
    return {"ok": True, "payload": _table(
        "积分汇总（按账号）", note,
        [_col("name", "账号", 150, "left"), _col("credit", "余额", 120),
         _col("when", "最近到期", 240, "left"), _col("segs", "有效积分段", 100),
         _col("src", "来源", 140, "left")],
        rows, summary="合计 %s credits · %d 个账号" % (fmtc(total), len(rows)))}


# ---------------------------------------------------------------- 9. 重启客户端

def do_restart_wb():
    t0 = time.time()
    try:
        res = WM.restart_wb()
    except Exception as e:
        log("restart_wb 失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "重启 WB 失败：%s: %s" % (type(e).__name__, e)}
    ok = True
    if isinstance(res, dict) and res.get("ok") is False:
        ok = False
    msg = ("CDP 重启%s · 耗时 %.1fs" % ("完成" if ok else "失败", time.time() - t0))
    if isinstance(res, dict):
        extra = str(_pick(res, "msg", "error", "state") or "")
        if extra:
            msg += "｜" + extra[:120]
    return {"ok": ok, "msg": msg, "reload": True}


# ------------------------------------------------ 9.5 清客户端登出标记
# WB 只看 <auth>.logged-out 这个标记：标记在，登录文件写对了也没用（它直接忽略）。
# 事故/切号残留时一键清，比为了它去重启 WB 划算得多。

def do_clear_logout_marker(side=False):
    t0 = time.time()
    try:
        before = WM.logout_marker_state()
        done, why = WM.retire_logout_marker(side_files=bool(side))
    except Exception as e:
        log("clear_logout_marker 失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "清登出标记失败：%s: %s" % (type(e).__name__, e)}
    if done:
        msg = "已清登出标记（%s）· 耗时 %.1fs" % (why, time.time() - t0)
    elif before.get("exists"):
        msg = "登出标记还在（%s）——多半被 WB 占用，可先关掉 WB 再试" % why
    else:
        msg = "当前没有登出标记，无需清理（%s）" % why
    rows = []
    try:
        st = WM.logout_marker_state()
        rows.append(["标记文件", "%s" % ("存在" if st.get("exists") else "不存在")])
        rows.append(["路径", st.get("path") or "-"])
        rows.append(["落盘时间", time.strftime("%Y-%m-%d %H:%M:%S",
                                              time.localtime(st["mtime"])) if st.get("mtime") else "-"])
    except Exception:
        pass
    return {"ok": bool(done) or not before.get("exists"), "msg": msg, "reload": True,
            "payload": _table("登出标记", "标记存在期间 WB 会忽略登录文件，表现为切号无效/被踢登录",
                              [_col("k", "项", 120, "left"), _col("v", "值", 420, "left")],
                              rows, summary=msg, raw={"before": before, "detail": why})}


# ---------------------------------------------------------------- 10. 无感登录新号

def _oauth_parts(st):
    """把 oauth_start() 的返回摊成 (state, url)。

    workmom_core.oauth_start() 定死返回 tuple (state, url)，不是 dict。
    旧实现按 dict 解析，结果 url 恒为空（浏览器从来不弹）、state 拿到整个 tuple
    （拿错 state 去轮询，永远 done=False，只能干等 5 分钟超时）——这就是
    「无感登录点了没反应」的根因。这里对 tuple / list / dict / 单字符串全兼容。
    """
    if isinstance(st, dict):
        state = _pick(st, "state", "id", "authState")
        url = _pick(st, "url", "link", "authUrl", "auth_url")
        return str(state or ""), str(url or "")
    if isinstance(st, (tuple, list)):
        state = str(st[0]) if len(st) > 0 and st[0] else ""
        url = str(st[1]) if len(st) > 1 and st[1] else ""
        return state, url
    if isinstance(st, str):
        return st.strip(), ""
    return "", ""


def do_oauth():
    t0 = time.time()
    try:
        st = WM.oauth_start()
    except Exception as e:
        log("oauth_start 失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "申请授权链接失败：%s: %s" % (type(e).__name__, e)}
    state, url = _oauth_parts(st)
    log("[oauth] oauth_start 原始返回=%r" % (st,))
    log("[oauth] 解析后 state=%s url=%s" % (state, url))
    if (not state) or len(state) > 128:
        return {"ok": False, "msg": "oauth_start 没拿到合法 state：state=%r" % (state[:160],)}
    if url:
        try:
            opened = bool(WM.open_url(url))
        except Exception:
            log("[oauth] 打开授权页抛异常\n" + traceback.format_exc())
            opened = False
        log("[oauth] open_url 结果=%s" % opened)
        if opened:
            _progress("浏览器已打开授权页，等你登录（最多 5 分钟）…", "busy")
        else:
            _progress("浏览器没打开，请手动打开：%s" % url, "warn")
    else:
        log("[oauth] oauth_start 没给 url，无法自动打开浏览器")
        _progress("官方没返回授权链接，只能轮询登录态", "warn")
    deadline = time.time() + 300
    next_tick = time.time() + 45
    last = ""
    while time.time() < deadline:
        time.sleep(3)
        try:
            r = WM.oauth_poll_once(state) or {}
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, e)
            log("[oauth] 轮询异常：%s" % last)
            continue
        done = bool(_pick(r, "done", "ok", "logged_in", "success"))
        err = str(_pick(r, "error", "err") or "")
        if err:
            log("[oauth] 官方返回错误：%s" % err[:300])
            return {"ok": False, "msg": "登录失败：%s" % err[:200]}
        if done:
            log("[oauth] 轮询命中 done，耗时 %.1fs" % (time.time() - t0))
            return {"ok": True, "reload": True,
                    "msg": "无感登录完成 · 耗时 %.1fs（已拿到新号登录态）" % (time.time() - t0)}
        last = str(_pick(r, "state", "status", "msg") or "")
        if time.time() >= next_tick:
            next_tick = time.time() + 45
            left = int(deadline - time.time())
            _progress("仍在等授权…（剩 %d 秒%s）" % (left, ("，" + last) if last else ""), "busy")
    log("[oauth] 授权超时，最后状态=%r url=%s" % (last, url))
    tip = "授权超时（5 分钟没检测到登录完成）。"
    if url:
        tip += "授权链接（可手动打开重试）：%s" % url
    else:
        tip += "可以再点一次「+ 无感登录新号」。"
    return {"ok": False, "msg": tip}


# ---------------------------------------------------------------- 11. 配置 / 日志

def _cfg_read():
    try:
        with open(WM.CONFIG_FILE, encoding="utf-8-sig") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def get_config():
    c = _cfg_read()
    kc = c.get("keepchat") if isinstance(c.get("keepchat"), dict) else {}
    return {"ok": True,
            "quota_sweep_auto": bool(c.get("quota_sweep_auto")),
            "quota_sweep_secs": c.get("quota_sweep_secs") or 600,
            "quota_probe_model": c.get("quota_probe_model") or "",
            "keepchat": {"enabled": bool(kc.get("enabled")), "prompt": kc.get("prompt") or "1+1=",
                         "model": kc.get("model") or "", "interval_days": kc.get("interval_days") or 3},
            "raw": c}


def set_config(key, val):
    key = str(key or "").strip()
    if not key:
        return {"ok": False, "error": "key 空"}
    try:
        c = _cfg_read()
        if key == "keepchat" and isinstance(val, dict):
            kc = dict(c.get("keepchat") or {})
            kc.update(val)
            c["keepchat"] = kc
        else:
            c[key] = val
        tmp = WM.CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=2)
        os.replace(tmp, WM.CONFIG_FILE)
        log("[cfg] %s = %r" % (key, val))
        return {"ok": True, "msg": "已写入 config.json（guard 每轮重读，即时生效）"}
    except Exception as e:
        log("[cfg] 写入失败\n" + traceback.format_exc())
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def cheap_choices():
    """省钱模型候选：优先已知模型里便宜的链，取不到就用 alive 前 12 个。"""
    out = []
    try:
        m = WM.cheap_model()
        if m:
            out.append(str(m))
    except Exception:
        pass
    try:
        if XM is not None:
            cat = XM.model_catalog() or {}
            for m in (cat.get("alive") or []):
                if m not in out:
                    out.append(m)
    except Exception:
        pass
    return out[:16]


def tail_log(n=300):
    try:
        n = max(20, min(2000, int(n or 300)))
    except Exception:
        n = 300
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return {"ok": True, "payload": _table("面板日志", "还没有日志文件：" + LOG_FILE,
                                              [_col("line", "日志", 760, "left")],
                                              [{"line": "（空）"}], summary="0 行")}
    tail = lines[-n:]
    rows = [{"line": l.rstrip()[:400]} for l in tail]
    return {"ok": True, "payload": _table(
        "面板日志（尾部 %d 行）" % len(rows), LOG_FILE,
        [_col("line", "日志", 760, "left")], rows, summary="共 %d 行，显示最后 %d 行" % (len(lines), len(rows)))}


# ---------------------------------------------------------------- 12. 自动刷新/自动领积分开关（config 落盘）

def get_flags():
    c = _cfg_read()
    return {"ok": True,
            "auto_refresh": c.get("panel_auto_refresh", True),
            "auto_refresh_secs": c.get("panel_auto_refresh_secs", 120),
            "auto_claim": c.get("panel_auto_claim", False),
            "on_top": c.get("panel_on_top", False)}


def set_flag(key, val):
    mapping = {"auto_refresh": "panel_auto_refresh",
               "auto_refresh_secs": "panel_auto_refresh_secs",
               "auto_claim": "panel_auto_claim",
               "on_top": "panel_on_top"}
    if key not in mapping:
        return {"ok": False, "error": "未知开关：%s" % key}
    return set_config(mapping[key], val)


# ---------------------------------------------------------------- 13. 一键反代（ZCode / DSH / Claude Code / Codex CLI）
#
# 设计要点（0.8.14）：
# 1) 写前必备份：原文件整份拷到 data/relay_backup/<工具名>_<文件名>_<时间戳>.bak，
#    同时落 relay_state.json 记账（原路径 / 备份路径 / 写入前 sha256 / 写入后 sha256），
#    "断开还原"就靠这份账精确回滚，绝不靠猜。
# 2) 一律用 WM._atomic_write 落盘，避免和 server / guard 抢同一个句柄写坏配置。
# 3) 写完立刻回读校验，校验结论跟着返回给面板，不校验不算成功。
# 4) 已有 provider / 配置项一个字节都不动：DSH 走文本级插入（保住原有注释与缩进），
#    ZCode / Claude 走结构化 patch（只追加、只改 env 两个键），Codex 走文本追加。
import hashlib
import re
import socket
import urllib.request

RELAY_BAK_DIR = os.path.join(DATADIR, "relay_backup")
RELAY_STATE_FILE = os.path.join(RELAY_BAK_DIR, "relay_state.json")
RELAY_PROVIDER_ID = "wb"
RELAY_PROVIDER_NAME = "WB"
RELAY_ENV_KEY = "WB_RELAY_API_KEY"
# server.py 入站完全不读 Authorization / x-api-key（历史取证已确认），这里只是占位值
RELAY_TOKEN = "wb-relay"

# WB 组只放这三个模型（老马指定，顺序即写入顺序）
RELAY_WB_MODELS = ["kimi-k3.1-pro", "deepseek-v4.1-flash", "glm-5.3"]


def _relay_port():
    try:
        return int((WM.cfg() or {}).get("relay_port") or 18793)
    except Exception:
        return 18793


def _relay_base():
    return "http://127.0.0.1:%d" % _relay_port()


def _relay_alive(port=None):
    port = int(port or _relay_port())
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


def _ensure_relay(wait=25):
    """接入前确保反代在听：没听就复用 run_relay.vbs 后台拉起（和 start_all 一个路子）。"""
    port = _relay_port()
    if _relay_alive(port):
        return True, "反代 %d 已在监听" % port
    vbs = os.path.join(BASE, "run_relay.vbs")
    bat = os.path.join(BASE, "run_relay.bat")
    try:
        if os.path.exists(vbs):
            subprocess.Popen(["wscript.exe", "//nologo", vbs], cwd=BASE,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=0x08000000)
            how = "run_relay.vbs"
        elif os.path.exists(bat):
            subprocess.Popen(["cmd", "/c", bat], cwd=BASE,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             # 2026-12-19：补上 CREATE_NO_WINDOW，避免面板自愈拉起反代时闪控制台
                             stderr=subprocess.DEVNULL, creationflags=0x08000008)
            how = "run_relay.bat"
        else:
            return False, "找不到 run_relay.vbs / run_relay.bat，无法自动拉起反代"
    except Exception as e:
        return False, "拉起反代失败：%s" % e
    t0 = time.time()
    while time.time() - t0 < wait:
        if _relay_alive(port):
            return True, "反代 %d 已自动拉起（%s，%.1fs）" % (port, how, time.time() - t0)
        time.sleep(0.5)
    return False, "已用 %s 拉起，但 %d 秒内 %d 端口仍未监听" % (how, wait, port)


def _relay_models(limit=None):
    """WB 组模型清单：以 RELAY_WB_MODELS 为准，写盘前用反代真实 /v1/models 核验一次。
    反代能连上就只写核验通过的（缺失的记进 src，不静默替换）；反代连不上就按指定清单直写。"""
    avail = []
    try:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with op.open(_relay_base() + "/v1/models", timeout=5) as r:
            obj = json.loads(r.read().decode("utf-8", "replace"))
        if isinstance(obj, dict):
            for it in (obj.get("data") or []):
                if isinstance(it, dict) and it.get("id"):
                    avail.append(str(it["id"]))
    except Exception:
        avail = []
    want = list(RELAY_WB_MODELS)
    if avail:
        ok = [m for m in want if m in avail]
        miss = [m for m in want if m not in avail]
        if ok:
            ids = ok
            src = "WB 指定清单（反代核验 %d/%d%s）" % (
                len(ok), len(want), ("，反代无 " + "/".join(miss)) if miss else "")
        else:
            ids = want
            src = "WB 指定清单（反代核验全不命中，按清单直写）"
    else:
        ids = want
        src = "WB 指定清单（反代未连接，未核验）"
    if limit:
        ids = ids[:limit]
    return ids, src


# ---- 文件读写 / 备份 / 记账 ----
def _read_raw_text(path):
    """按字节读后再 utf-8 解码：BOM 会以 \\ufeff 留在首字符，写回时原样保留，不擅自去掉。"""
    with open(path, "rb") as f:
        return f.read().decode("utf-8", "replace")


def _read_json(path):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def _json_indent(text, dflt=2):
    for ln in (text or "").splitlines()[1:8]:
        if ln.strip():
            n = len(ln) - len(ln.lstrip(" "))
            if n:
                return n
    return dflt


def _relay_state_read():
    d = {}
    try:
        with open(RELAY_STATE_FILE, encoding="utf-8-sig") as f:
            d = json.load(f) or {}
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    if not isinstance(d.get("tools"), dict):
        d["tools"] = {}
    return d


def _relay_state_write(d):
    os.makedirs(RELAY_BAK_DIR, exist_ok=True)
    WM._atomic_write(RELAY_STATE_FILE, json.dumps(d, ensure_ascii=False, indent=2))


def _sha(raw):
    return hashlib.sha256(raw or b"").hexdigest()


def _relay_write(tool, path, new_text, recs):
    """备份 → 原子写 → 记一笔（返回备份文件路径）。"""
    os.makedirs(RELAY_BAK_DIR, exist_ok=True)
    raw_before = None
    bak = ""
    existed = os.path.exists(path)
    if existed:
        with open(path, "rb") as f:
            raw_before = f.read()
        ts = time.strftime("%Y%m%d-%H%M%S")
        stem = "%s_%s_%s.bak" % (tool, os.path.basename(path), ts)
        bak = os.path.join(RELAY_BAK_DIR, stem)
        n = 1
        while os.path.exists(bak):
            bak = os.path.join(RELAY_BAK_DIR, "%s.%d" % (stem, n))
            n += 1
        with open(bak, "wb") as f:
            f.write(raw_before)
            f.flush()
            os.fsync(f.fileno())
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    WM._atomic_write(path, new_text)
    with open(path, "rb") as f:
        raw_after = f.read()
    recs.append({"path": path, "backup": bak, "existed": bool(existed),
                 "before_sha": _sha(raw_before), "after_sha": _sha(raw_after),
                 "before_size": len(raw_before or b""), "after_size": len(raw_after)})
    return bak


def _target_defs():
    home = os.path.expanduser("~")
    return [
        {"key": "zcode", "name": "ZCode",
         "path": os.path.join(home, ".zcode", "v2", "provider_config.json"),
         "how": "config.providerConfigRules.providerRules[] 追加 WB，providerOrder 末尾加 WB"},
        {"key": "dsh", "name": "DSH",
         "path": os.path.join(home, ".dsh", "profiles", "desktop", "cordis.patch.yml"),
         "how": "llm-pi-ai 的 providers 下文本级插入 WB（api=openai-completions），凭据写 .credentials.yaml 的 refs"},
        {"key": "claude", "name": "Claude Code",
         "path": os.path.join(home, ".claude", "settings.json"),
         "how": "settings.json 的 env 写 ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN"},
        {"key": "codex", "name": "Codex CLI",
         "path": os.path.join(home, ".codex", "config.toml"),
         "how": "config.toml 追加 [model_providers.wb] 段"},
    ]


def _target_of(key):
    key = str(key or "").strip().lower()
    for t in _target_defs():
        if t["key"] == key:
            return t
    return None


# ---- DSH：文本级插入 ----
def _dsh_paths():
    home = os.path.expanduser("~")
    return (os.path.join(home, ".dsh", "profiles", "desktop", "cordis.patch.yml"),
            os.path.join(home, ".dsh", ".credentials.yaml"))


def _dsh_block(text):
    """取出 WB provider 这一块的原文（含首行与换行），遇到缩进 <=6 的下一个键就截断。"""
    m = re.search(r"(?m)^      %s:[ \t]*$" % re.escape(RELAY_PROVIDER_ID), text or "")
    if not m:
        return ""
    buf = [m.group(0) + "\n"]
    for ln in (text or "")[m.end():].splitlines(True):
        s = ln.rstrip("\r\n")
        if s.strip():
            ind = len(s) - len(s.lstrip(" "))
            if ind <= 6:
                break
        buf.append(ln)
    return "".join(buf).rstrip("\r\n") + "\n"


def _dsh_insert_provider(text, block):
    lines = text.splitlines(True)
    pi = -1
    for i, ln in enumerate(lines):
        s = ln.rstrip("\r\n")
        if s.strip() == "providers:" and (len(s) - len(s.lstrip(" "))) == 4:
            pi = i
            break
    if pi < 0:
        raise ValueError("cordis.patch.yml 里没找到 llm-pi-ai 的 providers: 段（缩进 4 空格）")
    end = len(lines)
    for j in range(pi + 1, len(lines)):
        s = lines[j].rstrip("\r\n")
        if not s.strip():
            continue
        if (len(s) - len(s.lstrip(" "))) <= 4:
            end = j
            break
    k = end
    while k > pi + 1 and not lines[k - 1].strip():
        k -= 1
    head = list(lines[:k])
    tail = list(lines[k:])
    if head and not head[-1].endswith("\n"):
        head[-1] = head[-1] + "\n"
    return "".join(head) + block + "".join(tail)


def _dsh_provider_block(models, base):
    out = ["      %s:\n" % RELAY_PROVIDER_ID,
           "        displayName: %s\n" % RELAY_PROVIDER_NAME,
           "        apiKeyEnv: %s\n" % RELAY_ENV_KEY,
           "        api: openai-completions\n",
           "        baseURL: %s/v1\n" % base,
           "        models:\n"]
    for m in models:
        out.append('          - id: "%s"\n' % m)
        out.append('            name: "%s"\n' % m)
    return "".join(out)


def _cred_insert_ref(text, env_key, value):
    """在 .credentials.yaml 的 refs: 段末尾追加一行；已有同名 key 则不动。"""
    if re.search(r"(?m)^  %s:" % re.escape(env_key), text or ""):
        return text, False
    lines = text.splitlines(True)
    ri = -1
    for i, ln in enumerate(lines):
        s = ln.rstrip("\r\n")
        if s.strip() == "refs:" and (len(s) - len(s.lstrip(" "))) == 0:
            ri = i
            break
    row = "  %s: %s\n" % (env_key, value)
    if ri < 0:
        new = text if (not text or text.endswith("\n")) else text + "\n"
        if new and not new.endswith("\n"):
            new += "\n"
        return new + "refs:\n" + row, True
    end = len(lines)
    for j in range(ri + 1, len(lines)):
        s = lines[j].rstrip("\r\n")
        if not s.strip():
            continue
        if (len(s) - len(s.lstrip(" "))) == 0:
            end = j
            break
    k = end
    while k > ri + 1 and not lines[k - 1].strip():
        k -= 1
    head = list(lines[:k])
    tail = list(lines[k:])
    if head and not head[-1].endswith("\n"):
        head[-1] = head[-1] + "\n"
    return "".join(head) + row + "".join(tail), True


def _verify_dsh(patch_path, creds_path, base):
    chk = []
    txt = _read_raw_text(patch_path)
    ok_block = bool(_dsh_block(txt))
    chk.append("patch 含 provider %s=%s" % (RELAY_PROVIDER_ID, "是" if ok_block else "否"))
    ok_base = ("baseURL: %s/v1" % base) in txt
    chk.append("patch baseURL=%s/v1=%s" % (base, "是" if ok_base else "否"))
    ok_env = ("apiKeyEnv: %s" % RELAY_ENV_KEY) in txt
    chk.append("patch apiKeyEnv=%s=%s" % (RELAY_ENV_KEY, "是" if ok_env else "否"))
    ok_api = ("        api: openai-completions" in txt)
    chk.append("patch api=openai-completions=%s" % ("是" if ok_api else "否"))
    ctxt = _read_raw_text(creds_path) if os.path.exists(creds_path) else ""
    ok_ref = bool(re.search(r"(?m)^  %s: \S" % re.escape(RELAY_ENV_KEY), ctxt))
    chk.append("credentials.refs.%s=%s" % (RELAY_ENV_KEY, "是" if ok_ref else "否"))
    try:
        import yaml as _yaml   # 可选：装了 pyyaml 就再做一次结构级校验
        obj = _yaml.safe_load(txt)
        hit = False
        for it in (obj or []):
            if isinstance(it, dict) and it.get("id") == "llm-pi-ai":
                hit = RELAY_PROVIDER_ID in (((it.get("config") or {}).get("providers")) or {})
        chk.append("YAML 语法可解析=是；llm-pi-ai.providers 命中 WB=%s" % ("是" if hit else "否"))
        ok_block = ok_block and hit
    except ImportError:
        chk.append("YAML 结构校验=跳过（未安装 pyyaml）")
    except Exception as e:
        chk.append("YAML 解析失败=%s" % e)
        ok_block = False
    return (ok_block and ok_base and ok_env and ok_api and ok_ref), chk


def _relay_connect_dsh(t):
    patch, creds = _dsh_paths()
    if not os.path.exists(patch):
        return {"ok": False, "msg": "找不到 DSH 配置：%s" % patch}
    base = _relay_base()
    raw = _read_raw_text(patch)
    if _dsh_block(raw):
        return {"ok": True, "msg": "DSH 已有 WB provider，未重复写入（baseURL %s/v1）" % base,
                "fields": {"providerId": RELAY_PROVIDER_ID, "baseURL": base + "/v1"}, "verify": []}
    models, src = _relay_models()
    block = _dsh_provider_block(models, base)
    new_patch = _dsh_insert_provider(raw, block)
    recs = []
    bak1 = _relay_write("dsh", patch, new_patch, recs)
    crow = _read_raw_text(creds) if os.path.exists(creds) else "version: 1\nrecords: {}\n"
    cnew, changed = _cred_insert_ref(crow, RELAY_ENV_KEY, RELAY_TOKEN)
    bak2 = ""
    if changed:
        bak2 = _relay_write("dsh", creds, cnew, recs)
    ok, chk = _verify_dsh(patch, creds, base)
    fields = {"providerId": RELAY_PROVIDER_ID, "displayName": RELAY_PROVIDER_NAME,
              "api": "openai-completions", "baseURL": base + "/v1",
              "apiKeyEnv": RELAY_ENV_KEY, "models": models, "models_src": src,
              "credentials": "refs.%s" % RELAY_ENV_KEY}
    d = _relay_state_read()
    d["tools"][t["key"]] = {"name": t["name"], "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "fields": fields, "files": recs}
    _relay_state_write(d)
    msg = ("DSH 接入%s：provider=WB models=%s（来源 %s）｜备份 %s%s｜回读校验：%s"
           % ("成功" if ok else "已写入但校验未全过", ",".join(models), src,
              os.path.basename(bak1), (" / " + os.path.basename(bak2)) if bak2 else "",
              "；".join(chk)))
    return {"ok": ok, "msg": msg, "fields": fields, "verify": chk,
            "backups": [b for b in (bak1, bak2) if b]}


# ---- ZCode：结构化追加（不动已有 provider）----
def _relay_connect_zcode(t):
    path = t["path"]
    if not os.path.exists(path):
        return {"ok": False, "msg": "找不到 ZCode 配置：%s" % path}
    txt = _read_raw_text(path)
    zbom = "\ufeff" if txt.startswith("\ufeff") else ""
    try:
        obj = json.loads(txt.lstrip("\ufeff") or "{}")
    except Exception as e:
        return {"ok": False, "msg": "ZCode provider_config.json 解析失败：%s" % e}
    cfgd = obj.get("config") if isinstance(obj.get("config"), dict) else {}
    rules = ((cfgd.get("providerConfigRules") or {}).get("providerRules")) or []
    ids = [r.get("providerId") for r in rules if isinstance(r, dict)]
    base = _relay_base()
    if RELAY_PROVIDER_ID in ids:
        url = ""
        for r in rules:
            if isinstance(r, dict) and r.get("providerId") == RELAY_PROVIDER_ID:
                url = ((r.get("config") or {}).get("api") or {}).get("baseUrl") or ""
        return {"ok": True, "msg": "ZCode 已有 WB provider，未重复写入（baseUrl %s）" % url,
                "fields": {"providerId": RELAY_PROVIDER_ID, "baseUrl": url}, "verify": []}
    models, src = _relay_models()
    rule = {"providerId": RELAY_PROVIDER_ID,
            "providerName": RELAY_PROVIDER_NAME,
            "config": {"group": "standard-personal",
                       "access": {"type": "api-key", "apiKey": RELAY_TOKEN},
                       "api": {"type": "openai-chat-completions", "baseUrl": base + "/v1"},
                       "personalModelIds": list(models),
                       "modelOrder": list(models),
                       "visibility": "visible"}}
    rules.append(rule)
    if not isinstance(cfgd.get("providerConfigRules"), dict):
        cfgd["providerConfigRules"] = {}
    cfgd["providerConfigRules"]["providerRules"] = rules
    order = cfgd.get("providerOrder") if isinstance(cfgd.get("providerOrder"), list) else []
    if RELAY_PROVIDER_ID not in order:
        order.append(RELAY_PROVIDER_ID)
    cfgd["providerOrder"] = order
    obj["config"] = cfgd
    ind = _json_indent(txt, 2)
    new = zbom + json.dumps(obj, ensure_ascii=False, indent=ind) + "\n"
    recs = []
    bak = _relay_write("zcode", path, new, recs)
    # 回读校验：结构可解析 + 新 provider 到位 + 老 provider 一个不少
    chk = []
    ok = True
    try:
        back = _read_json(path)
        brules = (((back.get("config") or {}).get("providerConfigRules") or {}).get("providerRules")) or []
        bids = [r.get("providerId") for r in brules if isinstance(r, dict)]
        hit = RELAY_PROVIDER_ID in bids
        chk.append("回读 providerRules 命中 %s=%s" % (RELAY_PROVIDER_ID, "是" if hit else "否"))
        same = [i for i in ids if i in bids]
        chk.append("原有 provider 保留 %d/%d" % (len(same), len(ids)))
        burl = ""
        for r in brules:
            if isinstance(r, dict) and r.get("providerId") == RELAY_PROVIDER_ID:
                burl = ((r.get("config") or {}).get("api") or {}).get("baseUrl") or ""
        chk.append("回读 baseUrl=%s" % (burl or "空"))
        border = (back.get("config") or {}).get("providerOrder") or []
        chk.append("providerOrder 末尾=%s" % (border[-1] if border else "空"))
        ok = bool(hit and same and burl == base + "/v1" and len(same) == len(ids))
    except Exception as e:
        chk.append("回读失败：%s" % e)
        ok = False
    fields = {"providerId": RELAY_PROVIDER_ID, "api.type": "openai-chat-completions",
              "api.baseUrl": base + "/v1", "models": models, "models_src": src}
    d = _relay_state_read()
    d["tools"][t["key"]] = {"name": t["name"], "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "fields": fields, "files": recs}
    _relay_state_write(d)
    return {"ok": ok, "backups": [bak], "fields": fields, "verify": chk,
            "msg": "ZCode 接入%s：baseUrl %s/v1 models=%s｜备份 %s｜回读校验：%s"
                   % ("成功" if ok else "已写入但校验未全过", base, ",".join(models),
                      os.path.basename(bak), "；".join(chk))}


# ---- Claude Code ----
def _claude_state(path):
    if not os.path.exists(path):
        return False, "", "配置文件不存在"
    try:
        obj = _read_json(path)
    except Exception as e:
        return False, "", "解析失败：%s" % e
    env = obj.get("env") if isinstance(obj.get("env"), dict) else {}
    url = str(env.get("ANTHROPIC_BASE_URL") or "")
    return bool(url), url, ("env.ANTHROPIC_AUTH_TOKEN=%s" % ("已设" if env.get("ANTHROPIC_AUTH_TOKEN") else "空"))


def _relay_connect_claude(t):
    path = t["path"]
    base = _relay_base()
    exists = os.path.exists(path)
    obj = {}
    ind = 4
    bom = ""
    if exists:
        txt = _read_raw_text(path)
        ind = _json_indent(txt, 4)
        if txt.startswith("\ufeff"):
            bom = "\ufeff"          # 原文件带 BOM 就原样留着，别擅自去掉
        try:
            obj = json.loads(txt.lstrip("\ufeff") or "{}") or {}
        except Exception as e:
            return {"ok": False, "msg": "Claude settings.json 解析失败：%s" % e}
    env = obj.get("env") if isinstance(obj.get("env"), dict) else {}
    old_url = str(env.get("ANTHROPIC_BASE_URL") or "")
    old_tok = str(env.get("ANTHROPIC_AUTH_TOKEN") or "")
    if old_url == base and old_tok:
        return {"ok": True, "msg": "Claude Code 已指向 %s，未重复写入" % base,
                "fields": {"ANTHROPIC_BASE_URL": old_url}, "verify": []}
    env["ANTHROPIC_BASE_URL"] = base
    env["ANTHROPIC_AUTH_TOKEN"] = old_tok or RELAY_TOKEN
    if "CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT" not in env:
        env["CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT"] = "1"
    obj["env"] = env
    new = bom + json.dumps(obj, ensure_ascii=False, indent=ind) + "\n"
    recs = []
    bak = _relay_write("claude", path, new, recs)
    chk = []
    ok = True
    try:
        back = _read_json(path)
        benv = back.get("env") or {}
        hit = str(benv.get("ANTHROPIC_BASE_URL") or "") == base
        chk.append("回读 ANTHROPIC_BASE_URL=%s=%s" % (base, "是" if hit else "否"))
        tok = str(benv.get("ANTHROPIC_AUTH_TOKEN") or "")
        chk.append("回读 ANTHROPIC_AUTH_TOKEN=%s" % ("已设" if tok else "空"))
        keep = all(k in back for k in ("model", "includeCoAuthoredBy"))
        chk.append("原有 model 等键保留=%s" % ("是" if keep else "否"))
        ok = bool(hit and tok)
    except Exception as e:
        chk.append("回读失败：%s" % e)
        ok = False
    fields = {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_AUTH_TOKEN": env["ANTHROPIC_AUTH_TOKEN"],
              "原 ANTHROPIC_BASE_URL": old_url or "(空)"}
    d = _relay_state_read()
    d["tools"][t["key"]] = {"name": t["name"], "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "fields": fields, "files": recs}
    _relay_state_write(d)
    return {"ok": ok, "backups": [bak], "fields": fields, "verify": chk,
            "msg": "Claude Code 接入%s：ANTHROPIC_BASE_URL=%s｜%s｜备份 %s｜回读校验：%s"
                   % ("成功" if ok else "已写入但校验未全过", base,
                      ("文件原本不存在，已新建" if not exists else "原值 %s" % (old_url or "(空)")),
                      os.path.basename(bak), "；".join(chk))}


# ---- Codex CLI ----
def _codex_state(path):
    if not os.path.exists(path):
        return False, "", "配置文件不存在"
    try:
        txt = _read_raw_text(path)
    except Exception as e:
        return False, "", "读取失败：%s" % e
    hit = ("[model_providers.%s]" % RELAY_PROVIDER_ID) in txt
    url = ""
    m = re.search(r"(?m)^base_url\s*=\s*\"([^\"]+)\"", _dsh_like_section(txt))
    if m:
        url = m.group(1)
    return hit, url, ""


def _dsh_like_section(txt):
    m = re.search(r"(?m)^\[model_providers\.%s\][^\n]*\n(.*?)(?=^\[|\Z)" % re.escape(RELAY_PROVIDER_ID),
                  txt or "", re.S)
    return m.group(0) if m else ""


def _relay_connect_codex(t):
    path = t["path"]
    base = _relay_base()
    exists = os.path.exists(path)
    raw = _read_raw_text(path) if exists else ""
    if ("[model_providers.%s]" % RELAY_PROVIDER_ID) in raw:
        return {"ok": True, "msg": "Codex CLI 已有 [model_providers.wb] 段，未重复写入",
                "fields": {"section": "[model_providers.wb]"}, "verify": []}
    models, src = _relay_models()
    m0 = models[0] if models else "kimi-k3.1-pro"
    add_top = ""
    if not re.search(r"(?m)^\s*model\s*=", raw):
        add_top += 'model = "%s"\n' % m0
    if not re.search(r"(?m)^\s*model_provider\s*=", raw):
        add_top += 'model_provider = "%s"\n' % RELAY_PROVIDER_ID
    new = raw
    if add_top:
        lines = new.splitlines(True)
        idx = None
        for i, ln in enumerate(lines):
            if ln.lstrip().startswith("["):
                idx = i
                break
        if idx is not None:
            head = "".join(lines[:idx])
            tail = "".join(lines[idx:])
            if head and not head.endswith("\n"):
                head += "\n"
            sep = "\n" if (head and not head.endswith("\n\n")) else ""
            new = head + sep + add_top + "\n" + tail
        else:
            if new and not new.endswith("\n"):
                new += "\n"
            new += add_top
    if new and not new.endswith("\n"):
        new += "\n"
    if new and not new.endswith("\n\n"):
        new += "\n"
    seg = ["[model_providers.%s]" % RELAY_PROVIDER_ID,
           'name = "WB relay"',
           'base_url = "%s/v1"' % base,
           'env_key = "%s"' % RELAY_ENV_KEY,
           'wire_api = "responses"']
    new += "\n".join(seg) + "\n"
    recs = []
    bak = _relay_write("codex", path, new, recs)
    chk = []
    ok = True
    back = _read_raw_text(path)
    hit = ("[model_providers.%s]" % RELAY_PROVIDER_ID) in back
    chk.append("回读 [model_providers.%s]=%s" % (RELAY_PROVIDER_ID, "是" if hit else "否"))
    ok_url = ('base_url = "%s/v1"' % base) in back
    chk.append("回读 base_url=%s/v1=%s" % (base, "是" if ok_url else "否"))
    keep = True
    if exists:
        keep = ("[model_providers.%s]" % RELAY_PROVIDER_ID) not in raw
    chk.append("原文件内容保留=%s" % ("是" if keep else "否"))
    chk.append("新增顶层键=%s" % (add_top.replace("\n", " ").strip() or "(文件已有，未改动)"))
    ok = bool(hit and ok_url and keep)
    fields = {"section": "[model_providers.wb]", "base_url": base + "/v1",
              "env_key": RELAY_ENV_KEY, "wire_api": "responses", "model": m0,
              "models_src": src}
    d = _relay_state_read()
    d["tools"][t["key"]] = {"name": t["name"], "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "fields": fields, "files": recs}
    _relay_state_write(d)
    return {"ok": ok, "backups": [bak], "fields": fields, "verify": chk,
            "msg": "Codex CLI 接入%s：%s/v1（%s）｜%s｜备份 %s｜回读校验：%s"
                   % ("成功" if ok else "已写入但校验未全过", base,
                      ("新建 " + path if not exists else "追加到现有文件"),
                      "model=" + m0, os.path.basename(bak), "；".join(chk))}


# ---- 对外动作 ----
def relay_targets():
    """目标清单 + 当前接入状态（只读，前端弹层用）。"""
    port = _relay_port()
    st = _relay_state_read().get("tools") or {}
    rows = []
    for t in _target_defs():
        exists = os.path.exists(t["path"])
        try:
            if t["key"] == "dsh":
                patch, creds = _dsh_paths()
                blk = _dsh_block(_read_raw_text(patch)) if os.path.exists(patch) else ""
                mm = re.search(r"(?m)^\s+baseURL:\s*(\S+)", blk)
                connected = bool(blk)
                url = (mm.group(1) if mm else "")
                note = "provider %s" % RELAY_PROVIDER_ID if connected else "未写入 provider"
            elif t["key"] == "zcode":
                connected, url, note = False, "", ""
                if exists:
                    obj = _read_json(t["path"])
                    rules = (((obj.get("config") or {}).get("providerConfigRules") or {})
                             .get("providerRules")) or []
                    for r in rules:
                        if isinstance(r, dict) and r.get("providerId") == RELAY_PROVIDER_ID:
                            connected = True
                            url = ((r.get("config") or {}).get("api") or {}).get("baseUrl") or ""
                            note = "providerRules 第 %d 条" % (rules.index(r) + 1)
                            break
                    if not connected:
                        note = "无 WB provider"
            elif t["key"] == "claude":
                connected, url, note = _claude_state(t["path"])
            else:
                connected, url, note = _codex_state(t["path"])
        except Exception as e:
            connected, url, note = False, "", "读取失败：%s" % e
        rec = st.get(t["key"]) or {}
        rows.append({"key": t["key"], "name": t["name"], "path": t["path"],
                     "how": t["how"], "exists": exists, "connected": bool(connected),
                     "base_url": url, "note": note,
                     "backup_at": rec.get("at", ""),
                     "has_backup": bool(rec.get("files"))})
    return {"ok": True, "port": port, "base": _relay_base(),
            "port_alive": _relay_alive(port), "backup_dir": RELAY_BAK_DIR,
            "targets": rows}


def relay_connect(key="dsh"):
    t = _target_of(key)
    if not t:
        return {"ok": False, "error": "未知目标：%s" % key}
    relayok, relaymsg = _ensure_relay()
    log("[relay] 接入 %s ｜ 反代：%s" % (t["key"], relaymsg))
    try:
        if t["key"] == "dsh":
            res = _relay_connect_dsh(t)
        elif t["key"] == "zcode":
            res = _relay_connect_zcode(t)
        elif t["key"] == "claude":
            res = _relay_connect_claude(t)
        else:
            res = _relay_connect_codex(t)
    except Exception as e:
        log("[relay] 接入 %s 异常：%s" % (t["key"], traceback.format_exc()))
        return {"ok": False, "error": "接入 %s 异常：%s" % (t["name"], e)}
    res["msg"] = "[%s] %s ｜（%s）" % (relaymsg, res.get("msg") or "", t["name"])
    out = {"ok": bool(res.get("ok")), "msg": res.get("msg") or "",
           "reload": False, "targets": relay_targets()["targets"]}
    if not out["ok"] and not res.get("msg"):
        out["error"] = "写入未完成"
    return out


def relay_disconnect(key="dsh"):
    """按记账精确还原：有备份的用备份整份写回，本次新建的删除（内容被动过就拒删）。"""
    t = _target_of(key)
    if not t:
        return {"ok": False, "error": "未知目标：%s" % key}
    d = _relay_state_read()
    rec = (d.get("tools") or {}).get(t["key"]) or {}
    files = rec.get("files") or []
    if not files:
        tip = ("%s 没有面板写入的记账（可能不是本面板接入的），为安全起见不自动还原。备份目录：%s"
               % (t["name"], RELAY_BAK_DIR))
        return {"ok": False, "msg": tip, "error": tip}
    okall = True
    lines = []
    for f in files:
        path = f.get("path") or ""
        bak = f.get("backup") or ""
        if f.get("existed"):
            if not bak or not os.path.exists(bak):
                okall = False
                lines.append("✘ %s 备份缺失，未还原" % path)
                continue
            with open(bak, "rb") as fh:
                raw = fh.read()
            WM._atomic_write(path, raw)
            with open(path, "rb") as fh:
                now = fh.read()
            same = _sha(now) == f.get("before_sha")
            okall = okall and bool(same)
            lines.append("%s %s ← %s（与写入前字节一致=%s，%d 字节）"
                         % ("✔" if same else "✘", path, os.path.basename(bak),
                            "是" if same else "否", len(now)))
        else:
            if not os.path.exists(path):
                lines.append("· %s 已不存在，无需还原" % path)
                continue
            with open(path, "rb") as fh:
                now = fh.read()
            if _sha(now) != f.get("after_sha"):
                okall = False
                lines.append("✘ %s 接入后被改动过，拒删，请人工处理" % path)
                continue
            os.remove(path)
            lines.append("✔ 删除本次新建的 %s" % path)
    if okall:
        (d.get("tools") or {}).pop(t["key"], None)
        _relay_state_write(d)
    log("[relay] 断开 %s：%s" % (t["key"], " / ".join(lines)))
    return {"ok": okall, "reload": False,
            "msg": "%s 断开还原%s：%s" % (t["name"], "成功" if okall else "未完全成功", "；".join(lines)),
            "targets": relay_targets()["targets"]}

# ---------------------------------------------------------------- 11. 登录位快照与一键回滚（0.8.29 R2）
# 场景：切号把活跃登录位写歪了，WB 掉线要重扫码。有了快照就能一键写回去，
# 不用求人重登。这里只做「列表 + 回滚」，快照本体由 core 在每次真写回前自动存。

def list_snapshots(limit=20):
    """列出可回滚的登录位快照（只读，弹层立刻能画）。"""
    try:
        snaps = WM.list_snapshots(limit=limit)
    except Exception as e:
        log("list_snapshots 失败: %s: %s" % (type(e).__name__, e))
        snaps = []
    meta = {}
    try:
        meta = _meta() or {}
    except Exception:
        meta = {}
    rows = []
    for s in snaps:
        rows.append([
            s.get("at_text") or "-",
            name_of(s.get("uid") or "", meta) if s.get("uid") else "-",
            "%d" % int(s.get("size") or 0),
            s.get("tag") or "-",
            "可用" if s.get("usable") else "残缺",
            s.get("id") or "-",
        ])
    note = ("快照在每次真实切号写回前自动存（data/snapshots），覆盖前还会再存一份。"
            "一键回滚 = 把选中的那份原字节写回活跃登录位，写完即刻核对指纹。")
    return _table("登录位快照（%d 份）" % len(rows), note,
                  [_col("at", "时间", 150, "left"), _col("who", "账号", 130, "left"),
                   _col("size", "字节", 80), _col("tag", "来源", 110, "left"),
                   _col("usable", "状态", 70), _col("id", "快照 ID", 260, "left")],
                  rows, summary="共 %d 份可回滚快照" % len(rows), raw=snaps)


def do_rollback(snap_id=""):
    """一键回滚：把最近一份（或指定）快照原样写回活跃登录位。"""
    t0 = time.time()
    try:
        res = WM.rollback_auth(snap_id or "", verify=True)
    except Exception as e:
        log("rollback 抛异常\n" + traceback.format_exc())
        return {"ok": False, "msg": "回滚失败：%s: %s" % (type(e).__name__, e)}
    ok = bool(res.get("ok"))
    msg = str(res.get("msg") or ("回滚完成" if ok else "回滚失败"))
    msg += " · 耗时 %.1fs" % (time.time() - t0)
    rows = [
        ["使用快照", res.get("snap") or "-"],
        ["账号", (res.get("uid") or "-")[:12]],
        ["写入字节", "%s" % (res.get("bytes") or 0)],
        ["写入后指纹", res.get("fp") or "-"],
        ["结论", "指纹一致，登录位已是快照内容" if ok else "指纹不一致/未写入，看面板日志"],
    ]
    # 回滚只是把文件写对了；WB 页面里还是旧登录态，要刷新才生效 → reload=True
    return {"ok": ok, "msg": msg, "reload": True,
            "payload": _table("登录位回滚", "回滚后需要刷新 WB 页面才真正生效（面板会自动触发刷新）",
                              [_col("k", "项", 120, "left"), _col("v", "值", 520, "left")],
                              rows, summary=msg, raw=res)}


# ==================================================================
# DSH 模型桥（0.9.7）
# 面板上点几下，把 workmom 反代里的模型加进 / 换进 / 删出 DeepSeek Harness。
# 全部真活在 wm_dsh.py 里，这里只做动作层胶水：参数清洗 + 异常兜底。
# ==================================================================

def _dshm():
    import wm_dsh
    return wm_dsh


def dsh_snapshot(profile=None, provider=None):
    """面板首屏：profile 列表 / provider 列表 / 当前模型 / DSH 进程 / 备份。"""
    try:
        return _dshm().snapshot(profile or None, provider or None)
    except Exception as e:
        log("[dsh] 快照失败\n" + traceback.format_exc())
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e),
                "profiles": [], "providers": [], "models": [], "backups": []}


def do_dsh_apply(add=None, replace=None, remove=None, provider=None, profile=None):
    """写盘：加 / 换 / 删。一次提交，校验不过自动回滚。"""
    def _clean_add(lst):
        out = []
        for a in (lst or []):
            if isinstance(a, str):
                a = {"id": a}
            if not isinstance(a, dict):
                continue
            mid = str(a.get("id") or "").strip()
            if not mid:
                continue
            out.append({"id": mid, "name": str(a.get("name") or mid).strip(),
                        "image": bool(a.get("image", True)),
                        "thinking": str(a.get("thinking") or "").strip() or None,
                        "ctx": a.get("ctx") or None, "maxtok": a.get("maxtok") or None})
        return out

    def _clean_rep(lst):
        out = []
        for r in (lst or []):
            if not isinstance(r, dict):
                continue
            old = str(r.get("old") or "").strip()
            new = str(r.get("new") or "").strip()
            if old and new:
                out.append({"old": old, "new": new,
                            "name": str(r.get("name") or "").strip() or None})
        return out

    def _clean_rm(lst):
        return [str(x).strip() for x in (lst or []) if str(x).strip()]

    t0 = time.time()
    try:
        res = _dshm().apply_models(profile or None, provider or None,
                                   add=_clean_add(add), replace=_clean_rep(replace),
                                   remove=_clean_rm(remove))
    except Exception as e:
        log("[dsh] 写盘失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "写配置失败：%s: %s" % (type(e).__name__, e)}
    res["msg"] = str(res.get("msg") or "") + " · 耗时 %.1fs" % (time.time() - t0)
    res["reload"] = True
    return res


def do_dsh_probe(ids=None, provider=None, profile=None, limit=6):
    """探活：串行打 /v1/chat/completions，比对响应 model 判断是否回落。"""
    want = [str(x).strip() for x in (ids or []) if str(x).strip()]
    base = None
    try:
        snap = _dshm().read_provider(profile or None, provider or None)
        base = snap.get("baseURL") or None
        if not want:
            want = [m["id"] for m in snap.get("models") or []]
    except Exception:
        pass
    if not want:
        return {"ok": False, "msg": "没有可探测的模型"}
    want = want[:max(1, min(int(limit or 6), 12))]
    t0 = time.time()
    try:
        results = _dshm().probe_many(want, base_url=base or "http://127.0.0.1:18793/v1")
    except Exception as e:
        return {"ok": False, "msg": "探测失败：%s: %s" % (type(e).__name__, e)}
    n_ok = sum(1 for r in results if r.get("state") == "ok")
    n_fb = sum(1 for r in results if r.get("state") == "fallback")
    msg = "探测 %d 个：可用 %d、回落 %d、其它 %d · 耗时 %.1fs" % (
        len(results), n_ok, n_fb, len(results) - n_ok - n_fb, time.time() - t0)
    rows = []
    for r in results:
        st = {"ok": "可用", "fallback": "回落", "http": "报错", "bad": "异常",
              "err": "连不上", "skip": "跳过"}.get(r.get("state"), r.get("state") or "-")
        rows.append([r.get("id") or "-", st, r.get("used") or "-",
                     "%sms" % (r.get("ms") or "-"), r.get("note") or "-"])
    return {"ok": n_ok > 0, "msg": msg, "results": results,
            "payload": _table("DSH 模型探测",
                              "回落=反代没这个模型，请求被静默改成了别的模型，加了也白加",
                              [_col("m", "模型", 200, "left"), _col("st", "结论", 80),
                               _col("used", "实际跑的", 180, "left"),
                               _col("ms", "耗时", 70), _col("note", "说明", 420, "left")],
                              rows, summary=msg, raw=results)}


def do_dsh_restart():
    """重启 DSH 客户端（先杀掉全部同名进程，再拉起 exe）。"""
    try:
        return _dshm().restart_dsh()
    except Exception as e:
        log("[dsh] 重启失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "重启 DSH 失败：%s: %s" % (type(e).__name__, e)}


def dsh_restore(backup=None, profile=None):
    """把某份备份还原回去（还原前也会给现状留一份）。"""
    try:
        return _dshm().restore_backup(backup or "", profile or None)
    except Exception as e:
        return {"ok": False, "msg": "回滚失败：%s: %s" % (type(e).__name__, e)}


def dsh_backups():
    try:
        return {"ok": True, "backups": _dshm().list_backups(20)}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e), "backups": []}


def dsh_relay_list():
    """反代 /v1/models 全量清单（小白点选要加进 DSH 的模型时用）。"""
    base = _relay_base()
    ids, src = [], ""
    try:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with op.open(base + "/v1/models", timeout=6) as r:
            obj = json.loads(r.read().decode("utf-8", "replace"))
        for it in ((obj or {}).get("data") or []):
            if isinstance(it, dict) and it.get("id"):
                ids.append(str(it["id"]))
        src = "反代 /v1/models"
    except Exception as e:
        return {"ok": False, "msg": "反代没连上：%s: %s" % (type(e).__name__, e), "models": [], "base": base}
    d = _relay_state_read() if callable(globals().get("_relay_state_read")) else {}
    cur = None
    try:
        cur = ((d.get("tools") or {}).get("dsh") or {}).get("fields", {}).get("models")
    except Exception:
        cur = None
    return {"ok": True, "models": ids, "n": len(ids), "base": base, "src": src,
            "last_dsh_models": cur or []}


def dsh_whitelist():
    """反代白名单现状 + 客户端有但白名单缺的模型（只读，弹窗打开就刷）。"""
    try:
        m = _dshm()
        wl = m.relay_whitelist()
        cat = m.wb_catalog()
        gaps = m.whitelist_gaps()
        cur = []
        try:
            s = m.snapshot()
            cur = [x.get("id") for x in (s.get("models") or [])]
        except Exception:
            cur = []
        return {"ok": True,
                "models": wl.get("models") or [],
                "count": wl.get("count") or 0,
                "file": wl.get("file") or "",
                "catalog": cat.get("models") or [],
                "catalog_source": cat.get("source") or "",
                "gaps": gaps.get("gaps") if gaps.get("ok") else [],
                "dsh_models": cur}
    except Exception as e:
        log("[dsh] 白名单读取失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "%s: %s" % (type(e).__name__, e), "models": [], "gaps": []}


def do_dsh_whitelist_add(ids=None, dry_run=False, to_dsh=False, provider=None, profile=None):
    """把一个/多个模型加进反代白名单：探活通过才留，不通过自动撤回。

    to_dsh=True 时，把真正通过的那几个再顺手写进 DSH 的 provider 模型清单。
    """
    try:
        m = _dshm()
        res = m.ensure_whitelist(ids or [], dry_run=dry_run)
        if not res.get("ok"):
            return {"ok": False, "msg": res.get("msg") or "加入白名单失败"}
        msg = str(res.get("msg") or "")
        payload = {"added": res.get("added") or [], "failed": res.get("failed") or [],
                   "before": res.get("before") or [], "after": res.get("after") or [],
                   "backup": res.get("backup") or "", "dry_run": bool(dry_run)}
        if to_dsh and (res.get("added")):
            add = [{"id": x} for x in res["added"]]
            r2 = do_dsh_apply(add=add, provider=provider, profile=profile)
            payload["dsh"] = r2
            if r2.get("ok") is False:
                return {"ok": False, "msg": msg + "；但写进 DSH 失败：" + str(r2.get("msg") or r2.get("error")),
                        "payload": payload}
            msg += "；已同步写进 DSH"
        return {"ok": True, "msg": msg, "payload": payload, "reload": bool(res.get("added"))}
    except Exception as e:
        log("[dsh] 白名单加入失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}


def dsh_selftest(front="?"):
    """前端 dsh.js 载入后自报家门：证明脚本已加载 + 后端接口全线可用。只读，不写 DSH 配置。"""
    try:
        m = _dshm()
        s = m.snapshot()
        base = _relay_base()
        r = dsh_relay_list()
        msg = ("[dsh] selftest front=%s module=%s provider=%s models=%d relay=%s n=%s"
               % (front, getattr(m, "__name__", "?"), s.get("provider"), len(s.get("models") or []),
                  base, r.get("n")))
        log(msg)
        return {"ok": True, "msg": msg, "provider": s.get("provider"),
                "models": [x.get("id") for x in (s.get("models") or [])],
                "relay_n": r.get("n"), "file": s.get("file"), "running": s.get("running")}
    except Exception as e:
        log("[dsh] selftest 失败：%s: %s" % (type(e).__name__, e))
        return {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}
