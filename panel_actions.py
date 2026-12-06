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


def _table(title, note, cols, rows, summary="", raw=None, reload=False):
    p = {"title": title, "note": note, "summary": summary, "cols": cols, "rows": rows}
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

def credit_daily_payload(days=7):
    if XM is None:
        return {"ok": False, "error": "workmom_extras 导入失败：%s" % XM_ERR}
    try:
        rep = XM.daily_summary(days) or {}
    except Exception as e:
        log("daily_summary 失败\n" + traceback.format_exc())
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    rows = []
    for it in (rep.get("table") or []):
        rows.append({
            "day": str(it.get("day") or ""),
            "credit": fmtc(it.get("credit") or 0),
            "req": str(it.get("requests") or 0),
            "acct": str(it.get("accounts") or 0),
        })
    top = rep.get("by_model") or []
    top_txt = "　".join("%s %s" % (t.get("model"), fmtc(t.get("credit") or 0)) for t in top[:6])
    today = rep.get("today") or {}
    note = ("数据源：官方 usage 账单（credit-usage.db）\n"
            "近 %s 天合计 %s credits｜日均 %s｜今日 %s credits / %s 次请求\n按模型 TOP：%s"
            % (rep.get("days") or days, fmtc(rep.get("total") or 0), fmtc(rep.get("avg") or 0),
               fmtc(today.get("credit") or 0), today.get("requests") or 0, top_txt or "—"))
    return {"ok": True, "payload": _table(
        "每日积分消耗", note,
        [_col("day", "日期", 140, "left"), _col("credit", "消耗 credits", 160),
         _col("req", "请求数", 120), _col("acct", "账号数", 120)],
        rows, summary="近 %s 天：%s credits" % (rep.get("days") or days, fmtc(rep.get("total") or 0)))}


def token_stats_payload(days=30):
    if XM is None:
        return {"ok": False, "error": "workmom_extras 导入失败：%s" % XM_ERR}
    try:
        rep = XM.token_report(days) or {}
    except Exception as e:
        log("token_report 失败\n" + traceback.format_exc())
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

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

    rows = []
    tot_in = tot_out = tot_req = 0
    for it in (rep.get("table") or []):
        tot_in += it.get("in") or 0
        tot_out += it.get("out") or 0
        tot_req += it.get("requests") or 0
        rows.append({
            "day": str(it.get("day") or ""),
            "in": big(it.get("in")), "out": big(it.get("out")),
            "cr": big(it.get("cache_read")), "cw": big(it.get("cache_write")),
            "hit": ("%.1f%%" % it["cache_hit"]) if it.get("cache_hit") is not None else "—",
            "req": str(it.get("requests") or 0),
        })
    rows.reverse()
    note = ("数据源：官方 usage 账单（token 明细）\n近 %s 天：输入 %s　输出 %s　请求 %s 次"
            % (days, big(tot_in), big(tot_out), tot_req))
    return {"ok": True, "payload": _table(
        "Token 用量", note,
        [_col("day", "日期", 110, "left"), _col("in", "输入", 90), _col("out", "输出", 90),
         _col("cr", "缓存读", 90), _col("cw", "缓存写", 80), _col("hit", "命中率", 80),
         _col("req", "请求", 70)],
        rows, summary="共 %d 天有记录" % len(rows))}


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
            msg += "｜%d 个号凭证失效(HTTP 401)，得先在 WorkBuddy 里重新登录这些号" % dead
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


# ---------------------------------------------------------------- 9. 重启 WorkBuddy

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


# ---------------------------------------------------------------- 10. 无感登录新号

def do_oauth():
    t0 = time.time()
    try:
        st = WM.oauth_start()
    except Exception as e:
        log("oauth_start 失败\n" + traceback.format_exc())
        return {"ok": False, "msg": "申请授权链接失败：%s: %s" % (type(e).__name__, e)}
    state = _pick(st, "state", "id") if isinstance(st, dict) else st
    url = _pick(st, "url", "link") if isinstance(st, dict) else ""
    if not state:
        return {"ok": False, "msg": "oauth_start 没拿到 state：%s" % str(st)[:160]}
    log("[oauth] state=%s url=%s" % (state, url))
    if url:
        try:
            WM.open_url(url)
            log("[oauth] 已在浏览器打开授权页")
        except Exception:
            log("[oauth] 打开授权页失败\n" + traceback.format_exc())
    deadline = time.time() + 300
    last = ""
    while time.time() < deadline:
        time.sleep(3)
        try:
            r = WM.oauth_poll_once(state) or {}
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, e)
            continue
        done = bool(_pick(r, "done", "ok", "logged_in", "success"))
        err = str(_pick(r, "error", "err") or "")
        if err:
            return {"ok": False, "msg": "登录失败：%s" % err[:200]}
        if done:
            return {"ok": True, "reload": True,
                    "msg": "无感登录完成 · 耗时 %.1fs（已拿到新号登录态）" % (time.time() - t0)}
        last = str(_pick(r, "state", "status", "msg") or "")
    return {"ok": False, "msg": "授权超时（5 分钟没检测到登录完成）。可以再点一次「无感登录新号」。"}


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
