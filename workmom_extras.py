# -*- coding: utf-8 -*-
"""workmom_extras —— 0.7.0 T0 能力包（移植自 WorkDaddy，按 workmom 口径重写）

包含五块，全部独立于 workmom_core 的既有逻辑，core 一行没用的东西都不动：
  1. 成长中心：抽奖 / 任务自动接取 / 盲盒 / 首只喵喵领取
  2. 每日积分消耗账本：官方 usage 分页接口 → 按天不可变日账
  3. Token 用量统计：扫本地 WorkBuddy 会话 jsonl，按天 × 模型聚合
  4. 逐号会话保活：按账号直接发固定提示词（不切号，默认关闭）
  5. 模型目录发现与刷新：读客户端 product.json + 反代探活 → 回写 known_models

设计约束（沿用 workmom 既有经验）：
  - 403 不一定凭证坏：成长中心业务态也用 403（not arrived yet），只有 401 或含
    auth/token/expired/login 语义的 403 才算凭证失效 —— 直接复用 core 的判定口径。
  - 一切状态落盘到 data/ 下，进程重启可见。
  - 绝不在 import 期做网络请求或写盘。
"""

import glob
import json
import os
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import workmom_core as WM

EXTRAS_VERSION = "0.7.1"

DATA = WM.DATA
GROWTH_STATE_FILE = os.path.join(DATA, "growth_state.json")
CREDIT_DAILY_FILE = os.path.join(DATA, "credit_daily.json")
TOKEN_STATS_FILE = os.path.join(DATA, "token_stats.json")
KEEPCHAT_FILE = os.path.join(DATA, "keepchat_state.json")
MODEL_CATALOG_FILE = os.path.join(DATA, "model_catalog.json")

_LOCK = threading.RLock()

UA = getattr(WM, "_GROWTH_UA", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _log(msg):
    try:
        WM.log("[extras] " + msg)
    except Exception:
        print(msg, flush=True)


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, (dict, list)) else (default if default is not None else {})
    except Exception:
        return default if default is not None else {}


def _write_json(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return True
    except Exception as e:
        _log("写盘失败 %s: %s" % (path, e))
        return False


def save_config(patch):
    """把 patch 合并进 config.json（保留其余键，utf-8 无 BOM 原子写）。"""
    path = WM.CONFIG_FILE
    c = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8-sig") as f:
                c = json.load(f) or {}
        except Exception:
            c = {}
    c.update(patch or {})
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True, ""
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def _now():
    return int(time.time())


def _today():
    return time.strftime("%Y-%m-%d")


# ====================================================================
# 一、成长中心 HTTP（成长中心自己一套 data 解包，比 core 的 _growth_json 宽松：
#     data 可能是 str / list / dict，core 那个强制 dict 会把 "无任务" 吞成 {}）
# ====================================================================
def _greq(uid, paths, method="GET", payload=None, timeout=15):
    """返回 (data, base, err)；paths 可以是单个字符串或按优先级排列的列表。"""
    if isinstance(paths, str):
        paths = [paths]
    ok, tok, err = WM.ensure_fresh_token(uid)
    if not ok or not tok:
        return None, "", (err or "无可用凭证")
    import urllib.error
    import urllib.request
    last = ""
    for base in WM._growth_hosts(tok):
        for path in paths:
            headers = {
                "accept": "application/json, text/plain, */*",
                "x-client-platform": "web",
                "origin": base,
                "referer": base + "/profile/growth-center",
                "authorization": "Bearer " + tok,
                "x-user-id": str(uid or ""),
                "user-agent": UA,
            }
            data = None
            if str(method).upper() == "POST":
                headers["content-type"] = "application/json"
                data = json.dumps({} if payload is None else payload).encode("utf-8")
            req = urllib.request.Request(base + path, data=data,
                                         method=str(method).upper(), headers=headers)
            try:
                with WM._OPENER.open(req, timeout=timeout) as r:
                    raw = r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                try:
                    raw = e.read().decode("utf-8", "replace")
                except Exception:
                    raw = ""
                msg = ""
                try:
                    o = json.loads(raw or "{}")
                    msg = str(o.get("msg") or o.get("message") or "")
                except Exception:
                    msg = ""
                low = msg.lower()
                auth_like = any(k in low for k in (
                    "token", "auth", "expired", "login", "unauthor", "forbidden",
                    "credential", "permission", "鉴权", "登录", "过期"))
                if e.code == 401 or (e.code == 403 and auth_like):
                    return None, base, "凭证失效（HTTP %s），先在 WorkBuddy 里重新登录这个号" % e.code
                last = (msg[:120] if msg else "HTTP %s" % e.code)
                continue
            except Exception as e:
                last = "%s: %s" % (type(e).__name__, str(e)[:80])
                continue
            try:
                o = json.loads(raw or "{}")
            except Exception:
                last = "非 JSON 响应"
                continue
            if o.get("code") not in (0, 200, None):
                last = str(o.get("msg") or o.get("message") or ("code=%s" % o.get("code")))[:120]
                continue
            return o.get("data"), base, ""
    return None, "", (last or "成长中心接口请求失败")


# 成长中心有几个接口在两套前缀下都在线（/v2/... 与 /...），这里都试，谁存在用谁
P_TASKS = ["/v2/activity/growth/tasks", "/activity/growth/tasks"]
P_TASKS_ACCEPT = ["/activity/growth/tasks/accept", "/v2/activity/growth/tasks/accept"]
P_LOTTERY_CHANCES = ["/activity/growth/lottery/chances", "/v2/activity/growth/lottery/chances"]
P_LOTTERY_DRAW = ["/v2/activity/growth/lottery/draw", "/activity/growth/lottery/draw"]
P_BUDDY_FIRST = ["/activity/growth/buddy/first", "/v2/activity/growth/buddy/first"]
P_BUDDY_OPEN = ["/v2/activity/growth/buddy/open", "/activity/growth/buddy/open"]
P_BUDDY_QUOTA = ["/activity/growth/buddy/quota", "/v2/activity/growth/buddy/quota"]
P_BUDDY_INFO = ["/activity/growth/buddy/info", "/v2/activity/growth/buddy/info"]
P_BUDDY_LIST = ["/activity/growth/buddy/list", "/v2/activity/growth/buddy/list"]
P_TRAVEL_STATUS = ["/activity/growth/buddy/travel/status", "/v2/activity/growth/buddy/travel/status"]

# WorkDaddy 里锁死不许自动接的任务（要真人操作/限定的那类）
LOCKED_TASK_CODES = {"first_buddy", "RichMeow_Chat"}
# 允许自动接取的任务码（与 WorkDaddy AUTOMATABLE_TASK_CODES 对齐，超集另外按接口实际返回兜底）
KNOWN_TASK_CODES = {
    "create_canvas", "template_5", "expert_5", "Expert_team_use_3", "automation_1",
    "playbook_prompt", "Expert_lighthouse", "Buddy_App", "Buddy_App_QQ", "Hp_Appearance",
    "chat_5", "Model_chat_GLM5.2", "black_cat", "Library_read", "wb_finder_follow",
}
_TASK_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")

_TASK_DONE = ("claimed", "finished", "done", "rewarded")


def task_norm(t):
    """把接口返回的一条任务归一成面板/逻辑都认的结构。"""
    if not isinstance(t, dict):
        return None
    code = str(t.get("task_code") or t.get("code") or "").strip()
    if not code:
        return None
    prog = t.get("progress") if isinstance(t.get("progress"), dict) else {}
    cur = prog.get("current")
    tgt = prog.get("target")
    status = str(t.get("accept_status") or t.get("status") or "").strip().lower()
    done = status in _TASK_DONE or (isinstance(cur, int) and isinstance(tgt, int) and tgt > 0 and cur >= tgt)
    return {
        "code": code,
        "title": str(t.get("title") or t.get("task_name") or code),
        "desc": str(t.get("task_desc") or t.get("description") or ""),
        "type": str(t.get("task_type") or ""),
        "status": status,
        "locked": bool(t.get("locked")),
        "progress": {"current": cur, "target": tgt},
        "reward_credit": t.get("reward_credit") or 0,
        "reward_energy": t.get("reward_energy") or 0,
        "reward_buddy": bool(t.get("reward_buddy")),
        "tag": str(t.get("tag") or ""),
        "jump_url": str(t.get("jump_url") or ""),
        "done": bool(done),
        "acceptable": bool(
            (not t.get("locked")) and code not in LOCKED_TASK_CODES
            and _TASK_CODE_RE.match(code)
            and status in ("", "not_accepted", "none", "unaccepted") and not done),
    }


def growth_tasks(uid, timeout=15):
    """返回 (tasks, err)；tasks 是归一后的列表。"""
    d, base, err = _greq(uid, P_TASKS, timeout=timeout)
    if d is None:
        return None, err
    raw = []
    if isinstance(d, dict):
        raw = d.get("tasks") or d.get("task_list") or d.get("list") or []
    elif isinstance(d, list):
        raw = d
    out = []
    for t in raw:
        n = task_norm(t)
        if n:
            out.append(n)
    return out, ""


def growth_chances(uid):
    d, base, err = _greq(uid, P_LOTTERY_CHANCES)
    if d is None:
        return None, err
    try:
        return int((d or {}).get("balance") or 0), ""
    except Exception:
        return 0, ""


def growth_quota(uid):
    d, base, err = _greq(uid, P_BUDDY_QUOTA)
    if d is None:
        return None, err
    q = d if isinstance(d, dict) else {}
    return {
        "balance": int(q.get("balance") or 0),
        "cost": int(q.get("cost_per_open") or 0),
        "affordable": int(q.get("affordable") or 0),
        "max_open": int(q.get("max_open_count") or 0),
    }, ""


def growth_buddies(uid):
    d, base, err = _greq(uid, P_BUDDY_LIST)
    if d is None:
        return None, err
    rows = []
    for b in ((d or {}).get("buddies") or []):
        if not isinstance(b, dict):
            continue
        rows.append({
            "name": b.get("name"), "rarity": b.get("rarity"),
            "instance_id": b.get("instance_id"), "current": bool(b.get("current_buddy")),
            "source": b.get("source"), "acquired_at": b.get("acquired_at"),
            "personality": b.get("personality"),
        })
    return rows, ""


def growth_travel(uid):
    d, base, err = _greq(uid, P_TRAVEL_STATUS)
    if d is None:
        return None, err
    d = d if isinstance(d, dict) else {}
    return {
        "state": d.get("state"), "location": d.get("location"),
        "daily_limit_reached": bool(d.get("daily_limit_reached")),
        "reward_credit": d.get("reward_credit") or 0,
    }, ""


def growth_snapshot(uid):
    """单号成长中心全貌（面板一行/弹窗用）。"""
    out = {"uid": uid, "at": _now()}
    t, e1 = growth_tasks(uid)
    out["tasks"] = t or []
    out["tasks_err"] = e1
    c, e2 = growth_chances(uid)
    out["chances"] = c
    out["chances_err"] = e2
    q, e3 = growth_quota(uid)
    out["quota"] = q or {}
    out["quota_err"] = e3
    b, e4 = growth_buddies(uid)
    out["buddies"] = b or []
    out["buddies_err"] = e4
    tr, e5 = growth_travel(uid)
    out["travel"] = tr or {}
    out["travel_err"] = e5
    return out


def growth_draw(uid, times=1, max_times=5):
    """成长中心抽奖：先查次数，按次数抽，逐条返回奖品。"""
    n, err = growth_chances(uid)
    if n is None:
        return {"ok": False, "err": err, "prizes": [], "credit": 0, "left": 0}
    n = min(int(n or 0), int(times or 1), int(max_times or 5))
    prizes, total, last = [], 0.0, ""
    for _ in range(max(0, n)):
        d, base, err = _greq(uid, P_LOTTERY_DRAW, "POST",
                             {"client_token": "draw-" + str(uuid.uuid4())})
        if d is None:
            last = err
            break
        d = d if isinstance(d, dict) else {}
        cw = d.get("credit_amount") or 0
        try:
            total += float(cw)
        except Exception:
            pass
        prizes.append({
            "code": d.get("prize_code") or "", "name": d.get("prize_name") or "未知奖品",
            "type": d.get("prize_type") or "", "credit": cw,
            "idempotent": bool(d.get("idempotent_hit")),
        })
    left, _ = growth_chances(uid)
    return {"ok": bool(prizes) or n == 0, "err": last, "drawn": len(prizes),
            "prizes": prizes, "credit": round(total, 2), "left": left or 0,
            "chances_before": n}


def growth_accept(uid, codes=None, limit=20):
    """自动接取成长任务（不领奖：完成由客户端行为决定，奖由服务端自动发）。"""
    if codes is None:
        tasks, err = growth_tasks(uid)
        if tasks is None:
            return {"ok": False, "err": err, "accepted": []}
        codes = [t["code"] for t in tasks if t["acceptable"]]
    codes = [c for c in codes if _TASK_CODE_RE.match(str(c)) and c not in LOCKED_TASK_CODES][:limit]
    if not codes:
        return {"ok": True, "err": "", "accepted": [], "skipped": "没有可自动接取的任务"}
    d, base, err = _greq(uid, P_TASKS_ACCEPT, "POST", {"task_codes": codes})
    if d is None:
        return {"ok": False, "err": err, "accepted": []}
    rows = (d or {}).get("results") if isinstance(d, dict) else None
    accepted = []
    for r in (rows or []):
        if isinstance(r, dict):
            accepted.append({"code": r.get("task_code"), "status": r.get("status")})
    return {"ok": True, "err": "", "accepted": accepted, "asked": codes}


def growth_first_buddy(uid):
    """首只 Buddy 领取（免费的，只有还没领过的号能成）。"""
    d, base, err = _greq(uid, P_BUDDY_FIRST, "POST", {})
    if d is None:
        return {"ok": False, "err": err}
    d = d if isinstance(d, dict) else {}
    b = d.get("buddy") if isinstance(d.get("buddy"), dict) else d
    return {"ok": True, "err": "", "name": b.get("name"), "rarity": b.get("rarity"),
            "instance_id": b.get("instance_id"), "raw_keys": list(d.keys())[:8]}


def growth_open_box(uid, count=1):
    """开喵喵盲盒：能量不足直接跳过（省一次必然失败的请求）。"""
    q, err = growth_quota(uid)
    if q is None:
        return {"ok": False, "err": err, "opened": []}
    afford = int(q.get("affordable") or 0)
    if afford <= 0:
        return {"ok": False, "err": "能量不够：当前 %s，开一次要 %s"
                % (q.get("balance"), q.get("cost")), "opened": [], "quota": q}
    n = max(1, min(int(count or 1), afford, int(q.get("max_open") or 5)))
    opened = []
    for _ in range(n):
        d, base, err = _greq(uid, P_BUDDY_OPEN, "POST", {"count": 1})
        if d is None:
            return {"ok": bool(opened), "err": err, "opened": opened}
        d = d if isinstance(d, dict) else {}
        b = d.get("buddy") if isinstance(d.get("buddy"), dict) else {}
        opened.append({"name": b.get("name") or d.get("name"), "rarity": b.get("rarity") or d.get("rarity")})
    q2, _ = growth_quota(uid)
    return {"ok": True, "err": "", "opened": opened, "quota": q2 or {}}


def growth_run(uid, do_lottery=True, do_tasks=True, do_first=True, do_box=True):
    """单号跑一遍成长中心能自动做的全部动作。"""
    r = {"uid": uid, "ok": True, "err": "", "nickname": ""}
    try:
        r["nickname"] = (WM.account_summary(uid) or {}).get("nickname") or ""
    except Exception:
        pass
    if do_first:
        buddies, _ = growth_buddies(uid)
        if buddies is not None and len(buddies) == 0:
            r["first_buddy"] = growth_first_buddy(uid)
    if do_tasks:
        r["tasks"] = growth_accept(uid)
    if do_box:
        r["box"] = growth_open_box(uid, 1)
    if do_lottery:
        r["lottery"] = growth_draw(uid, 5)
    # 汇总成一句人话
    bits = []
    lb = r.get("lottery") or {}
    if lb.get("drawn"):
        bits.append("抽奖%d次→%s" % (lb["drawn"], "、".join(
            "%s(%s积分)" % (p["name"], p["credit"]) if p.get("credit") else p["name"]
            for p in lb["prizes"])))
    elif lb.get("chances_before") == 0:
        bits.append("今日无抽奖次数")
    ta = r.get("tasks") or {}
    if ta.get("accepted"):
        bits.append("接任务%d个" % len(ta["accepted"]))
    elif ta.get("skipped"):
        bits.append(ta["skipped"])
    fb = r.get("first_buddy") or {}
    if fb.get("ok"):
        bits.append("领到首喵 %s(%s)" % (fb.get("name"), fb.get("rarity")))
    elif fb.get("err"):
        bits.append("首喵：" + str(fb["err"])[:40])
    bx = r.get("box") or {}
    if bx.get("opened"):
        bits.append("开盲盒%d个" % len(bx["opened"]))
    r["summary"] = "；".join(bits) or "无事可做"
    return r


def growth_run_many(uids=None, workers=3, **kw):
    """多号并发跑成长中心，返回 {rows:[...], summary:"..."}。"""
    if not uids:
        uids = [a["uid"] for a in WM.list_accounts()]
    rows = []

    def _one(u):
        try:
            return growth_run(u, **kw)
        except Exception as e:
            return {"uid": u, "ok": False, "err": "%s: %s" % (type(e).__name__, e), "summary": "异常"}

    with ThreadPoolExecutor(max_workers=max(1, min(6, int(workers or 3)))) as ex:
        for r in ex.map(_one, uids):
            rows.append(r)
    st = _read_json(GROWTH_STATE_FILE, {})
    st["last_run_at"] = _now()
    st["last_rows"] = rows
    _write_json(GROWTH_STATE_FILE, st)
    credit = sum((r.get("lottery") or {}).get("credit") or 0 for r in rows)
    drawn = sum((r.get("lottery") or {}).get("drawn") or 0 for r in rows)
    accepted = sum(len((r.get("tasks") or {}).get("accepted") or []) for r in rows)
    boxes = sum(len((r.get("box") or {}).get("opened") or []) for r in rows)
    firsts = sum(1 for r in rows if (r.get("first_buddy") or {}).get("ok"))
    return {"rows": rows, "accounts": len(rows), "credit": round(credit, 2),
            "drawn": drawn, "accepted": accepted, "boxes": boxes, "first_buddies": firsts,
            "summary": "扫了%d个号：抽奖%d次(得%.2f积分)、接任务%d个、开盲盒%d个、首喵%d只"
                       % (len(rows), drawn, credit, accepted, boxes, firsts)}


# ====================================================================
# 二、每日积分消耗账本（官方 usage 分页接口）
# ====================================================================
USAGE_PATH = "/billing/meter/get-user-request-usage"


def _billing_post(uid, path, payload, timeout=20):
    ok, tok, err = WM.ensure_fresh_token(uid)
    if not ok or not tok:
        return None, (err or "无可用凭证")
    import urllib.error
    import urllib.request
    base = str(WM.cfg().get("api_host") or "https://www.workbuddy.cn").rstrip("/")
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(base + path, data=body, method="POST", headers={
        "accept": "application/json, text/plain, */*",
        "content-type": "application/json",
        "x-client-platform": "web",
        "origin": base,
        "referer": base + "/profile/plans-usage",
        "authorization": "Bearer " + tok,
        "x-user-id": str(uid or ""),
        "user-agent": UA,
    })
    last = ""
    for attempt in range(2):
        try:
            with WM._OPENER.open(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
            o = json.loads(raw or "{}")
            if o.get("code") not in (0, 200, None):
                return None, str(o.get("msg") or ("code=%s" % o.get("code")))[:120]
            return o.get("data") or {}, ""
        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
            if e.code in (401, 403):
                return None, "凭证失效（HTTP %s）" % e.code
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:80])
        time.sleep(0.4)
    return None, last or "用量接口请求失败"


def usage_page(uid, start, end, page=1, size=100, timeout=20):
    d, err = _billing_post(uid, USAGE_PATH, {
        "startTime": start, "endTime": end, "pageNum": int(page), "pageSize": int(size)},
        timeout=timeout)
    if d is None:
        return None, err
    return {"total": int(d.get("total") or 0), "rows": d.get("data") or []}, ""


def usage_sync(uid, days=2, max_pages=25, size=100):
    """把某个号最近 days 天的用量拉进日账。

    按天切片拉：每天单独 startTime/endTime，避免"总量太大分页被截断导致最老的天
    整个漏掉"（实测单号单日几百条，跨天一起拉必截）。今天=活账可更新，过去日=冻结。
    """
    import datetime
    today = _today()
    ledger = _read_json(CREDIT_DAILY_FILE, {})
    acc = ((ledger.get("accounts") or {}).get(uid) or {})
    dmap = acc.get("days") or {}
    nowd = datetime.date.today()
    stat = {"ok": True, "err": "", "rows": 0, "pages": 0, "touched": 0, "days": 0,
            "capped": [], "total": 0}
    for back in range(int(days)):
        day = (nowd - datetime.timedelta(days=back)).strftime("%Y-%m-%d")
        cur = dmap.get(day) or {}
        if cur.get("final") and day != today:
            continue                      # 已冻结的历史日不再重拉
        start = day + " 00:00:00"
        end = (day + " 23:59:59") if day != today else datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ids = set(cur.get("ids") or [])
        total = None
        day_rows = 0
        capped = False
        for p in range(1, int(max_pages) + 1):
            r, err = usage_page(uid, start, end, p, size)
            if r is None:
                stat["ok"] = False
                stat["err"] = err
                break
            total = r["total"] if total is None else total
            rows = r["rows"]
            stat["pages"] += 1
            for row in rows:
                if not isinstance(row, dict):
                    continue
                rid = row.get("requestId") or ""
                if not rid or rid in ids:
                    continue
                ids.add(rid)
                day_rows += 1
                stat["rows"] += 1
                cr = float(row.get("credit") or 0)
                cur["credit"] = round(float(cur.get("credit") or 0) + cr, 4)
                cur["requests"] = int(cur.get("requests") or 0) + 1
                models = cur.get("models") or {}
                m = str(row.get("model") or "-")
                mm = models.get(m) or {"credit": 0, "requests": 0}
                mm["credit"] = round(float(mm.get("credit") or 0) + cr, 4)
                mm["requests"] = int(mm.get("requests") or 0) + 1
                models[m] = mm
                cur["models"] = models
            if len(rows) < size or (total is not None and p * size >= total):
                break
            if p == int(max_pages) and total is not None and p * size < total:
                capped = True
            time.sleep(0.1)
        if total is not None:
            stat["total"] += int(total)
        if capped:
            stat["capped"].append({"day": day, "total": total})
        if day_rows or cur:
            cur["ids"] = sorted(ids)[-6000:]
            cur["requests"] = cur.get("requests") or 0
            cur["credit"] = round(float(cur.get("credit") or 0), 4)
            cur["synced_at"] = _now()
            cur["total_official"] = int(total or 0)
            cur["final"] = (day != today)
            dmap[day] = cur
            stat["days"] += 1
        if day_rows:
            stat["touched"] += day_rows
    acc["days"] = dmap
    acc["updated_at"] = _now()
    try:
        acc["nickname"] = (WM.account_summary(uid) or {}).get("nickname") or acc.get("nickname") or ""
    except Exception:
        pass
    ledger.setdefault("accounts", {})[uid] = acc
    ledger["updated_at"] = _now()
    # 日账保留天数：按 credit_daily_keep_days 裁掉过老的天，防止文件无限长
    try:
        keep_days = int((WM.cfg().get("credit_daily_keep_days") if WM.cfg().get("credit_daily_keep_days") is not None else 400))
    except Exception:
        keep_days = 400
    if keep_days > 0:
        import datetime
        cutoff = (datetime.date.today() - datetime.timedelta(days=keep_days)).isoformat()
        for _acc in (ledger.get("accounts") or {}).values():
            _dm = _acc.get("days") or {}
            for _d in [d for d in list(_dm.keys()) if str(d) < cutoff]:
                _dm.pop(_d, None)
    _write_json(CREDIT_DAILY_FILE, ledger)
    return stat


def usage_sync_many(uids=None, days=2, workers=3):
    if not uids:
        uids = [a["uid"] for a in WM.list_accounts()]
    out = []

    def _one(u):
        try:
            r = usage_sync(u, days=days)
        except Exception as e:
            r = {"ok": False, "err": "%s: %s" % (type(e).__name__, e)}
        r["uid"] = u
        return r

    with ThreadPoolExecutor(max_workers=max(1, min(4, int(workers or 3)))) as ex:
        out = list(ex.map(_one, uids))
    okn = sum(1 for r in out if r.get("ok"))
    return {"rows": out, "accounts": len(out), "ok": okn,
            "rows_total": sum(r.get("rows") or 0 for r in out)}


def daily_summary(days=7, uids=None):
    """按天汇总所有号的积分消耗，返回面板可直接渲染的表。"""
    ledger = _read_json(CREDIT_DAILY_FILE, {})
    accounts = ledger.get("accounts") or {}
    if uids:
        accounts = {k: v for k, v in accounts.items() if k in set(uids)}
    import datetime
    today = datetime.date.today()
    axis = [(today - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
            for i in range(int(days) - 1, -1, -1)]
    per_day = {d: {"credit": 0.0, "requests": 0, "accounts": set()} for d in axis}
    per_acc = {}
    per_model = {}
    for uid, acc in accounts.items():
        for day, v in ((acc or {}).get("days") or {}).items():
            if day not in per_day:
                continue
            per_day[day]["credit"] += float(v.get("credit") or 0)
            per_day[day]["requests"] += int(v.get("requests") or 0)
            if int(v.get("requests") or 0):
                per_day[day]["accounts"].add(uid)
            pa = per_acc.setdefault(uid, {"credit": 0.0, "requests": 0})
            pa["credit"] += float(v.get("credit") or 0)
            pa["requests"] += int(v.get("requests") or 0)
            for m, mv in (v.get("models") or {}).items():
                pm = per_model.setdefault(m, {"credit": 0.0, "requests": 0})
                pm["credit"] += float(mv.get("credit") or 0)
                pm["requests"] += int(mv.get("requests") or 0)
    table = []
    for d in axis:
        v = per_day[d]
        table.append({"day": d, "credit": round(v["credit"], 2),
                      "requests": v["requests"], "accounts": len(v["accounts"])})
    total = round(sum(r["credit"] for r in table), 2)
    return {"days": int(days), "table": table, "total": total,
            "today": table[-1] if table else {},
            "avg": round(total / max(1, len(table)), 2),
            "by_model": sorted(([{"model": k, "credit": round(v["credit"], 2),
                                  "requests": v["requests"]} for k, v in per_model.items()]),
                               key=lambda x: -x["credit"])[:12],
            "by_account": sorted(([{"uid": k, "credit": round(v["credit"], 2),
                                    "requests": v["requests"]} for k, v in per_acc.items()]),
                                 key=lambda x: -x["credit"]),
            "updated_at": ledger.get("updated_at")}


# ====================================================================
# 三、Token 用量统计（扫本地会话 jsonl）
# ====================================================================
_TOKEN_KEYS = {
    "in": ("input_tokens", "prompt_tokens", "inputTokens", "promptTokens"),
    "out": ("output_tokens", "completion_tokens", "outputTokens", "completionTokens"),
    "cread": ("cache_read_input_tokens", "cache_read_tokens", "cacheReadTokens", "cached_tokens",
              "cacheTokens"),
    "cwrite": ("cache_write_input_tokens", "cacheWriteInputTokens", "cache_creation_input_tokens",
               "cache_write_tokens", "prompt_cache_write_tokens", "cacheWriteTokens",
               "cachedWriteTokens"),
}


def _pick(d, keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)):
            return int(v)
    return 0


def _usage_of(rec):
    """从一条会话记录里挖 usage（兼容 providerData.usage / message.usage / 顶层 usage）。"""
    cands = []
    pd = rec.get("providerData") or rec.get("provider_data")
    if isinstance(pd, dict):
        cands.append(pd.get("usage"))
        cands.append(pd.get("rawUsage"))
    msg = rec.get("message")
    if isinstance(msg, dict):
        cands.append(msg.get("usage"))
    cands.append(rec.get("usage"))
    for u in cands:
        if isinstance(u, dict) and u:
            return u
    return None


def _session_roots():
    """会话 jsonl 根目录；config.token_stats_dir 指了就先扫它。"""
    home = os.path.expanduser("~")
    roots = []
    try:
        custom = str((WM.cfg().get("token_stats_dir") or "")).strip()
    except Exception:
        custom = ""
    if custom:
        custom = os.path.expandvars(os.path.expanduser(custom))
        if os.path.isdir(custom):
            roots.append(custom)
    roots += [os.path.join(home, ".workbuddy", "projects"),
              os.path.join(home, ".codebuddy", "projects")]
    out = []
    for r in roots:
        if os.path.isdir(r) and r not in out:
            out.append(r)
    return out


def _session_files(window_days=45, max_files=2500):
    """按 mtime 倒序取会话 jsonl；只留最近 window_days 天动过的，防全盘 4.7GB 空扫。"""
    now = time.time()
    rows = []
    for root in _session_roots():
        for p in glob.iglob(os.path.join(root, "**", "*.jsonl"), recursive=True):
            try:
                st = os.stat(p)
            except Exception:
                continue
            if (now - st.st_mtime) > window_days * 86400:
                continue
            rows.append((st.st_mtime, os.path.abspath(p), st.st_size))
    rows.sort(reverse=True)
    return rows[:int(max_files)]


def _rec_day(rec, fallback_mtime):
    """时间戳兼容：毫秒整数 / 秒整数 / ISO 字符串；都认不出来用文件 mtime。"""
    ts = rec.get("timestamp")
    if ts is None:
        ts = rec.get("time") or rec.get("createdAt") or rec.get("created_at")
    try:
        if isinstance(ts, (int, float)) or (isinstance(ts, str) and ts.isdigit()):
            v = float(ts)
            if v > 1e11:          # 毫秒
                v /= 1000.0
            return time.strftime("%Y-%m-%d", time.localtime(v))
    except Exception:
        pass
    s = str(ts or "")
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    return time.strftime("%Y-%m-%d", time.localtime(fallback_mtime))


def _scan_one_file(path, mtime):
    """解析单个会话文件 → {"day|model": {in,out,cread,cwrite,requests}}。"""
    agg = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "usage" not in line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                u = _usage_of(rec)
                if not u:
                    continue
                n_in = _pick(u, _TOKEN_KEYS["in"])
                n_out = _pick(u, _TOKEN_KEYS["out"])
                n_cr = _pick(u, _TOKEN_KEYS["cread"])
                n_cw = _pick(u, _TOKEN_KEYS["cwrite"])
                if not n_cr:
                    for det in (u.get("inputTokensDetails") or []):
                        if isinstance(det, dict):
                            n_cr += _pick(det, ("cached_tokens", "cache_read_tokens"))
                if not n_cw:
                    for det in (u.get("cacheCreationInputTokensDetails") or []):
                        if isinstance(det, dict):
                            n_cw += _pick(det, ("cache_creation_tokens", "cache_write_tokens"))
                if not (n_in or n_out or n_cr or n_cw):
                    continue
                day = _rec_day(rec, mtime)
                pd = rec.get("providerData") if isinstance(rec.get("providerData"), dict) else {}
                mdl = rec.get("model") or pd.get("model") or \
                    (rec.get("message") or {}).get("model") or "-"
                k = day + "|" + str(mdl)
                b = agg.setdefault(k, {"in": 0, "out": 0, "cread": 0, "cwrite": 0, "requests": 0})
                b["in"] += n_in
                b["out"] += n_out
                b["cread"] += n_cr
                b["cwrite"] += n_cw
                b["requests"] += int(u.get("requests") or 1)
    except Exception:
        return agg
    return agg


def token_scan(days=30, force=False, window_days=45, max_files=2500):
    """扫本地会话 jsonl 聚合 token。

    幂等设计：每个文件单独存自己的聚合贡献（files[key]={"sig":..,"agg":..}），
    全局桶 = 所有文件贡献求和。文件变了就整份替换它的贡献，不会重复累加。
    """
    cache = _read_json(TOKEN_STATS_FILE, {})
    files = cache.get("files") or {}
    targets = _session_files(window_days=window_days, max_files=max_files)
    parsed = 0
    t0 = time.time()
    keep = set()
    for mtime, path, size in targets:
        key = path.lower()
        keep.add(key)
        sig = [int(mtime), int(size)]
        prev = files.get(key)
        if not force and isinstance(prev, dict) and prev.get("sig") == sig:
            continue
        agg = _scan_one_file(path, mtime)
        files[key] = {"sig": sig, "agg": agg, "at": _now()}
        parsed += 1
    # 已删除/超窗文件清掉
    for k in list(files.keys()):
        if k not in keep:
            files.pop(k, None)
    _write_json(TOKEN_STATS_FILE, {"files": files, "scanned_at": _now(),
                                   "roots": _session_roots(), "window_days": window_days,
                                   "targets": len(targets), "parsed": parsed,
                                   "cost_sec": round(time.time() - t0, 1)})
    return token_report(days=days)


def token_report(days=30):
    import datetime
    cache = _read_json(TOKEN_STATS_FILE, {})
    files = cache.get("files") or {}
    cutoff = (datetime.date.today() - datetime.timedelta(days=int(days))).strftime("%Y-%m-%d")
    per_day, per_model = {}, {}
    for k, v in files.items():
        for bk, bv in ((v or {}).get("agg") or {}).items():
            day, model = (bk.split("|") + ["-"])[:2]
            if day < cutoff:
                continue
            d = per_day.setdefault(day, {"in": 0, "out": 0, "cread": 0, "cwrite": 0, "requests": 0})
            m = per_model.setdefault(model, {"in": 0, "out": 0, "cread": 0, "cwrite": 0, "requests": 0})
            for kk in ("in", "out", "cread", "cwrite", "requests"):
                d[kk] += int(bv.get(kk) or 0)
                m[kk] += int(bv.get(kk) or 0)
    table = []
    for day in sorted(per_day.keys())[-int(days):]:
        v = per_day[day]
        tin = v["in"] + v["cread"] + v["cwrite"]
        table.append({"day": day, "in": v["in"], "out": v["out"], "cache_read": v["cread"],
                      "cache_write": v["cwrite"], "requests": v["requests"],
                      "cache_hit": round(100.0 * v["cread"] / max(1, tin), 1)})
    tot = {"in": 0, "out": 0, "cread": 0, "cwrite": 0, "requests": 0}
    for v in per_day.values():
        for kk in tot:
            tot[kk] += v[kk]
    return {"days": int(days), "table": table,
            "total": dict(tot, total_in=tot["in"] + tot["cread"] + tot["cwrite"]),
            "by_model": sorted(([dict(model=k, **v) for k, v in per_model.items()]),
                               key=lambda x: -(x["in"] + x["out"] + x["cread"])),
            "files": len(files), "targets": cache.get("targets"),
            "scanned_at": cache.get("scanned_at"), "cost_sec": cache.get("cost_sec")}


# ====================================================================
# 四、逐号会话保活（固定提示词，默认关闭）
# ====================================================================
KEEPCHAT_DEF = {"enabled": False, "prompt": "1+1=", "model": "",
                "interval_days": 3, "max_accounts": 0}
# 0.7.4：model 留空 = 自动走 WM.cheap_model("keepchat")（deepseek-v4.1-flash 等便宜链路），
# 不再跟着当前对话模型（kimi-k3.1-pro）烧钱。要固定某个模型就在 config.json 的
# keepchat.model 里填，填了就以它为准。


def keepchat_config():
    c = dict(KEEPCHAT_DEF)
    got = WM.cfg().get("keepchat") or {}
    if isinstance(got, dict):
        c.update(got)
    return c


def keepchat_set(**kw):
    cur = keepchat_config()
    cur.update({k: v for k, v in kw.items() if v is not None})
    ok, err = save_config({"keepchat": cur})
    return ok, err, cur


def _keepchat_candidates(model=None):
    """保活模型的降级链（0.7.5）：显式/配置的模型排第一，后面接便宜链里的活模型。

    用户要求「保活别用 k3.1pro，自动切免费或 deepseek4.1f 这种便宜的」，所以除了首选，
    还要给上游抽风/限流准备后备，别一条链头挂了就整批保活失败。
    """
    c = keepchat_config()
    first = model or c.get("model") or WM.cheap_model("keepchat") or WM.active_model()
    out = []
    for m in [first] + list(getattr(WM, "CHEAP_CHAIN_DEF", []) or []):
        m = str(m or "").strip()
        if m and m not in out:
            out.append(m)
    alive = []
    for m in out:
        try:
            if WM.model_alive(m) is False:
                continue
        except Exception:
            pass
        alive.append(m)
    return alive or ([str(first)] if first else [])


def _keepchat_once(uid, prompt, model, timeout=60, max_chars=60):
    """按账号发一条固定提示词（上游只接受流式，这里读 SSE，收到够长片段即断开）。"""
    import requests
    ok, tok, err = WM.ensure_fresh_token(uid)
    if not ok or not tok:
        return {"ok": False, "err": err or "无可用凭证", "model": model}
    base = str(WM.cfg().get("api_host") or "https://www.workbuddy.cn").rstrip("/")
    hdr = {
        "accept": "text/event-stream",
        "content-type": "application/json",
        "x-client-platform": "web",
        "origin": base,
        "referer": base + "/",
        "authorization": "Bearer " + tok,
        "x-user-id": str(uid or ""),
        "user-agent": UA,
    }
    body = {"model": model, "stream": True, "max_tokens": 16,
            "messages": [{"role": "user", "content": prompt}]}
    t0 = time.time()
    txt, bad = "", ""
    try:
        with requests.post(base + "/v2/chat/completions", headers=hdr, json=body,
                           timeout=timeout, stream=True) as r:
            if r.status_code != 200:
                return {"ok": False, "model": model,
                        "err": "HTTP %s %s" % (r.status_code, (r.text or "")[:140]),
                        "ms": int((time.time() - t0) * 1000)}
            for line in r.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data:"):
                    continue
                d = line[5:].strip()
                if d == "[DONE]":
                    break
                try:
                    j = json.loads(d)
                except Exception:
                    continue
                if not isinstance(j, dict):
                    continue
                if j.get("code") not in (0, 200, None):
                    bad = str(j.get("msg") or j.get("code"))[:120]
                    break
                ch = (j.get("choices") or [{}])[0]
                piece = ((ch.get("delta") or {}).get("content")
                         or (ch.get("message") or {}).get("content"))
                if piece:
                    txt += piece
                    if len(txt) >= max_chars:
                        break
    except Exception as e:
        return {"ok": False, "model": model,
                "err": "%s: %s" % (type(e).__name__, str(e)[:80]),
                "ms": int((time.time() - t0) * 1000)}
    ms = int((time.time() - t0) * 1000)
    if bad:
        return {"ok": False, "err": bad, "ms": ms, "model": model}
    if not txt:
        return {"ok": False, "err": "空回复（流式未拿到任何片段）", "ms": ms, "model": model}
    return {"ok": True, "err": "", "ms": ms, "answer": txt[:60], "model": model}


def keepchat_send(uid, prompt=None, model=None, timeout=60, max_chars=60, tries=3):
    """发一条保活消息；首选模型失败自动降级到便宜链下一个（0.7.5）。

    返回值多带两个字段：tries（试了几个模型）、fallback_from（从哪个模型降级过来的）。
    """
    c = keepchat_config()
    prompt = prompt or c.get("prompt") or "1+1="
    cands = _keepchat_candidates(model)[:max(1, int(tries or 1))]
    last = {}
    for i, m in enumerate(cands):
        r = _keepchat_once(uid, prompt, m, timeout=timeout, max_chars=max_chars)
        r["tries"] = i + 1
        if r.get("ok"):
            if i:
                r["fallback_from"] = cands[0]
            return r
        last = r
        # 凭证问题换模型也救不回来，直接返回，别白烧请求
        if "凭证" in str(r.get("err") or ""):
            return r
    return last or {"ok": False, "err": "无可用模型"}


def keepchat_run(uids=None, limit=0, prompt=None, model=None, workers=2):
    """逐号发固定提示词，结果落 keepchat_state.json。"""
    rows_acc = WM.list_accounts()
    if uids:
        want = set(uids)
        rows_acc = [a for a in rows_acc if a["uid"] in want]
    if limit and int(limit) > 0:
        rows_acc = rows_acc[:int(limit)]
    st = _read_json(KEEPCHAT_FILE, {})
    last = st.get("last") or {}
    now = _now()
    todo = []
    for a in rows_acc:
        prev = last.get(a["uid"]) or {}
        iv = int(keepchat_config().get("interval_days") or 0) * 86400
        if iv > 0 and (now - int(prev.get("at") or 0)) < iv:
            continue
        todo.append(a)

    def _one(a):
        r = keepchat_send(a["uid"], prompt=prompt, model=model)
        r.update({"uid": a["uid"], "nickname": a.get("nickname") or "", "at": _now()})
        return r

    out = []
    with ThreadPoolExecutor(max_workers=max(1, min(4, int(workers or 2)))) as ex:
        for r in ex.map(_one, todo):
            out.append(r)
            last[r["uid"]] = {"at": r["at"], "ok": r.get("ok"), "err": r.get("err"),
                              "answer": r.get("answer", ""), "ms": r.get("ms")}
    st["last"] = last
    st["last_run_at"] = now
    st["last_rows"] = out
    _write_json(KEEPCHAT_FILE, st)
    okn = sum(1 for r in out if r.get("ok"))
    return {"rows": out, "sent": len(out), "ok": okn, "skipped": len(rows_acc) - len(todo),
            "summary": "发消息保活：%d 个号发送，成功 %d，跳过 %d（未到间隔）"
                       % (len(out), okn, len(rows_acc) - len(todo))}


# ====================================================================
# 五、模型目录发现 + 一键刷新
# ====================================================================
_BAD_MODEL_RE = re.compile(
    r"codewise|completion|image|video|kling|sora|tts|embed|rerank|^default$|^auto$|^default-\d",
    re.I)


def _product_json_paths():
    """客户端内置模型清单的候选位置（product.json 是模型目录的唯一本地权威源）。"""
    paths = []
    exe = str(WM.cfg().get("wb_exe") or "")
    dirs = []
    if exe:
        d = os.path.dirname(exe)
        dirs += [d, os.path.dirname(d)]
    dirs += [r"D:\Nworkbuddy", r"C:\Program Files\WorkBuddy", r"C:\Program Files (x86)\WorkBuddy"]
    rel = [
        r"resources\app.asar.unpacked\cli\product.json",
        r"resources\app.asar.unpacked\@genie\agent-harness\cli\product.json",
        r"resources\app.asar.unpacked\renderer\product.json",
        r"resources\product.json",
        r"product.json",
    ]
    seen = set()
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


def discover_models():
    """读客户端 product.json，返回 {'chat':[{id,name,...}], 'all':[...], 'sources':[...]}"""
    allm, sources = [], []
    for p in _product_json_paths():
        try:
            with open(p, encoding="utf-8-sig") as f:
                d = json.load(f)
        except Exception:
            continue
        ms = d.get("models") if isinstance(d, dict) else None
        if not isinstance(ms, list) or not ms:
            continue
        sources.append({"path": p, "count": len(ms),
                        "mtime": int(os.path.getmtime(p)) if os.path.isfile(p) else 0,
                        "product": d.get("productName") or ""})
        for m in ms:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "").strip()
            if not mid:
                continue
            if any(x["id"] == mid for x in allm):
                continue
            allm.append({
                "id": mid, "name": str(m.get("name") or mid),
                "credits": str(m.get("credits") or ""),
                "vendor": str(m.get("vendor") or ""),
                "ctx_in": m.get("maxInputTokens"), "ctx_out": m.get("maxOutputTokens"),
                "tools": m.get("supportsToolCall"), "images": m.get("supportsImages"),
                "reasoning": m.get("supportsReasoning"),
                "desc": str(m.get("descriptionZh") or m.get("descriptionEn") or "")[:160],
                "chat": not bool(_BAD_MODEL_RE.search(mid)),
            })
    chat = [m for m in allm if m["chat"]]
    return {"chat": chat, "all": allm, "sources": sources}


# ------------------------------------------------ 探活节流 / 去重（0.7.1 防再犯）
# 2026-12-04 掉登录复盘：模型体检是 8 路并发连珠炮，一两秒内几十发全砸在同一个登录账号上，
# 网关/风控直接把会话判掉。这里加两道闸：同一模型短时间内只发一次（重复第二发消失），
# 以及全局限速匀速放行。
_PROBE_LOCK = threading.Lock()
_PROBE_NEXT_AT = [0.0]
_PROBE_RECENT = {}


def _probe_gap_sec():
    """两发探活之间的最小间隔（秒），配置项 probe_gap_ms，默认 400ms。"""
    try:
        v = WM.cfg().get("probe_gap_ms")
        return max(0.0, (400.0 if v is None else float(v)) / 1000.0)
    except Exception:
        return 0.4


def _probe_dedup_sec():
    """同一模型结论复用窗口（秒），配置项 probe_dedup_sec，默认 120s。"""
    try:
        v = WM.cfg().get("probe_dedup_sec")
        return max(0.0, 120.0 if v is None else float(v))
    except Exception:
        return 120.0


def _probe_throttle():
    """全局限速：两发探活之间至少隔 probe_gap_ms，多线程也共用同一条时间轴。"""
    gap = _probe_gap_sec()
    if gap <= 0:
        return
    while True:
        with _PROBE_LOCK:
            now = time.time()
            if now >= _PROBE_NEXT_AT[0]:
                _PROBE_NEXT_AT[0] = now + gap
                return
            wait = _PROBE_NEXT_AT[0] - now
        time.sleep(min(max(wait, 0.01), 0.5))


def _probe_recent_get(key):
    win = _probe_dedup_sec()
    if win <= 0:
        return None
    with _PROBE_LOCK:
        hit = _PROBE_RECENT.get(key)
    if not hit:
        return None
    if time.time() - float(hit.get("at") or 0) > win:
        return None
    return dict(hit.get("res") or {})


def _probe_recent_put(key, res):
    with _PROBE_LOCK:
        _PROBE_RECENT[key] = {"at": time.time(), "res": dict(res or {})}
        if len(_PROBE_RECENT) > 400:
            for k in list(_PROBE_RECENT)[:200]:
                _PROBE_RECENT.pop(k, None)


def probe_models(models, workers=2, timeout=12):
    """并发探活：走 core 的 probe_model（本地反代 → 上游）。

    0.7.1 两道闸：① 同一模型 probe_dedup_sec（默认 120s）内只发一次，说不清（None）
    的结论不缓存；② 全局限速 probe_gap_ms（默认 400ms），并发上限压到 2。
    """
    out = {}

    def _one(m):
        key = "relay|" + str(m)
        hit = _probe_recent_get(key)
        if hit:
            hit["cached"] = True
            return m, hit
        _probe_throttle()
        try:
            r = WM.probe_model(m, timeout=timeout)
        except Exception as e:
            r = {"model": m, "alive": None, "code": "", "http": 0,
                 "msg": "%s: %s" % (type(e).__name__, str(e)[:60]), "ms": 0,
                 "at": _now()}
        res = {"alive": r.get("alive"), "code": r.get("code"), "http": r.get("http"),
               "msg": (r.get("msg") or "")[:160], "ms": r.get("ms"), "at": r.get("at")}
        if res.get("alive") is not None:
            _probe_recent_put(key, res)
        return m, res

    with ThreadPoolExecutor(max_workers=max(1, min(2, int(workers or 2)))) as ex:
        for m, r in ex.map(_one, models):
            out[m] = {"alive": r.get("alive"), "code": r.get("code"), "http": r.get("http"),
                      "msg": (r.get("msg") or "")[:160], "ms": r.get("ms"), "at": r.get("at")}
            if r.get("cached"):
                out[m]["cached"] = True
    return out


def _pick_direct_uid(max_try=None, skip_current=None, skip=None, want=None):
    """挑一个能用备份凭证换到 token 的账号（不依赖 WorkBuddy 当前是否登录）。

    0.7.1：默认跳过当前登录账号 —— 探活不该拿正在跑业务的号去打，只有备份号全废了
    才退一步用当前号，避免把主登录会话打成风控。

    0.8.29 R9（借 new-api #2367 的教训）：
      - 以前 `max_try=5` 是硬编码，池里第 6 个及以后的号永远没机会被试 ——
        一旦前 5 个都是死号，功能就直接判定「没有可用账号」，明明后面还有活号。
        现在由 config `direct_pick_max_try` 控制，0（默认）= 覆盖全池；
      - skip 集合：本轮已经试失败过的 uid 直接跳过，不做同档重复劳动；
      - want：会话粘性（R5）指定的首选 uid，若在池里且可用就先试它；
      - 最后把逐号尝试结果写日志，面板能看出「穷举了几个才找到」。
    """
    try:
        accs = WM.list_accounts() or []
    except Exception as e:
        return "", "", "%s: %s" % (type(e).__name__, str(e)[:60])
    if skip_current is None:
        try:
            skip_current = WM.cfg().get("probe_avoid_current", True) is not False
        except Exception:
            skip_current = True
    if max_try is None:
        try:
            max_try = int(WM.cfg().get("direct_pick_max_try") or 0)
        except Exception:
            max_try = 0
    skip = set(str(x) for x in (skip or []) if x)
    pool = [a for a in accs if str((a or {}).get("uid") or "")]
    if skip_current:
        backups = [a for a in pool if not (a or {}).get("is_current")]
        pool = backups or pool
    # 粘性优先：会话原绑定的号排到最前面，但不改变「跳不跳当前号」的既有语义
    want = str(want or "")
    if want:
        pool.sort(key=lambda a: 0 if str((a or {}).get("uid") or "") == want else 1)
    limit = len(pool) if int(max_try) <= 0 else max(1, int(max_try))
    tried, last_err = [], ""
    for a in pool[:limit]:
        uid = str((a or {}).get("uid") or "")
        if not uid or uid in skip:
            continue
        tried.append(uid)
        try:
            ok, tok, e = WM.ensure_fresh_token(uid)
        except Exception as ex:
            ok, tok, e = False, "", "%s: %s" % (type(ex).__name__, str(ex)[:60])
        if ok and tok:
            if len(tried) > 1:
                _log("直连选号：穷举 %d 个账号才拿到可用凭证（最后一个 %s）"
                     % (len(tried), uid[:8]))
            return uid, tok, ""
        last_err = e or "无 token"
    if tried:
        _log("直连选号：%d 个账号都换不到凭证（上限 %d/%d），最后一个错误：%s"
             % (len(tried), limit, len(pool), (last_err or "")[:80]))
    return "", "", last_err or "备份账号里没有能用的凭证"



def _probe_one_direct(tok, uid, model, timeout=20):
    """直连官方 chat/completions 探活单个模型（SSE，1 token 级消耗，不建会话）。

    判据保守：只有明确 200 且拿到片段才算 alive；401/403 或明确的模型不可用算 dead；
    超时/5xx 记 None（说不清，不能当证据）。
    """
    import requests
    base = str(WM.cfg().get("api_host") or "https://www.workbuddy.cn").rstrip("/")
    hdr = {
        "accept": "text/event-stream",
        "content-type": "application/json",
        "x-client-platform": "web",
        "origin": base,
        "referer": base + "/",
        "authorization": "Bearer " + tok,
        "x-user-id": str(uid or ""),
        "user-agent": UA,
    }
    body = {"model": model, "stream": True, "max_tokens": 4,
            "messages": [{"role": "user", "content": "1"}]}
    t0 = time.time()
    got, errmsg, code = "", "", 0
    try:
        with requests.post(base + "/v2/chat/completions", headers=hdr, json=body,
                           timeout=timeout, stream=True) as r:
            code = r.status_code
            if code != 200:
                try:
                    errmsg = (r.text or "")[:160]
                except Exception:
                    errmsg = ""
                ms = int((time.time() - t0) * 1000)
                if code in (401, 403):
                    return {"alive": False, "http": code, "code": "auth",
                            "msg": "上游拒绝凭证 HTTP %s" % code, "ms": ms}
                low = errmsg.lower()
                if any(k in low for k in ("model", "not support", "unsupported", "no permission",
                                          "not found", "invalid")):
                    return {"alive": False, "http": code, "code": "model",
                            "msg": errmsg[:120] or ("HTTP %s" % code), "ms": ms}
                return {"alive": None, "http": code, "code": "",
                        "msg": "HTTP %s %s" % (code, errmsg[:100]), "ms": ms}
            for line in r.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data:"):
                    continue
                d = line[5:].strip()
                if d == "[DONE]":
                    break
                try:
                    j = json.loads(d)
                except Exception:
                    continue
                if not isinstance(j, dict):
                    continue
                c = j.get("code")
                if c not in (0, 200, None):
                    msg = str(j.get("msg") or c)[:140]
                    ms = int((time.time() - t0) * 1000)
                    low = msg.lower()
                    if any(k in low for k in ("model", "not support", "no permission", "not found")):
                        return {"alive": False, "http": code, "code": "model", "msg": msg, "ms": ms}
                    return {"alive": False, "http": code, "code": str(c), "msg": msg, "ms": ms}
                ch = (j.get("choices") or [{}])[0]
                piece = ((ch.get("delta") or {}).get("content")
                         or (ch.get("message") or {}).get("content"))
                rm = str(j.get("model") or ch.get("model") or "")
                if rm and rm != model:
                    errmsg = "被降级成 %s" % rm
                if piece:
                    got += piece
                    break
                if ch.get("finish_reason"):
                    got = got or "-"
                    break
    except Exception as e:
        return {"alive": None, "http": 0, "code": "",
                "msg": "%s: %s" % (type(e).__name__, str(e)[:80]),
                "ms": int((time.time() - t0) * 1000)}
    ms = int((time.time() - t0) * 1000)
    if errmsg.startswith("被降级"):
        return {"alive": False, "http": code, "code": "downgrade", "msg": errmsg, "ms": ms}
    if got:
        return {"alive": True, "http": code, "code": "ok", "msg": "直连可用", "ms": ms}
    return {"alive": None, "http": code, "code": "", "msg": "200 但没拿到片段", "ms": ms}


def probe_models_direct(models, uid, tok, workers=2, timeout=20):
    """并发直连探活（备份账号凭证），返回与 probe_models 同结构。

    0.7.1 同样上闸：同模型 probe_dedup_sec 内只发一次 + 全局限速，并发上限 2。
    """
    out = {}

    def _one(m):
        key = "direct|%s|%s" % (uid, m)
        hit = _probe_recent_get(key)
        if hit:
            hit["cached"] = True
            return m, hit
        _probe_throttle()
        try:
            r = _probe_one_direct(tok, uid, m, timeout=timeout)
        except Exception as e:
            r = {"alive": None, "http": 0, "code": "",
                 "msg": "%s: %s" % (type(e).__name__, str(e)[:60]), "ms": 0}
        res = {"alive": r.get("alive"), "code": r.get("code"), "http": r.get("http"),
               "msg": (r.get("msg") or "")[:160], "ms": r.get("ms"), "at": _now()}
        if res.get("alive") is not None:
            _probe_recent_put(key, res)
        return m, res

    with ThreadPoolExecutor(max_workers=max(1, min(2, int(workers or 2)))) as ex:
        for m, r in ex.map(_one, models):
            out[m] = {"alive": r.get("alive"), "code": r.get("code"), "http": r.get("http"),
                      "msg": (r.get("msg") or "")[:160], "ms": r.get("ms"), "at": r.get("at") or _now()}
            if r.get("cached"):
                out[m]["cached"] = True
    return out


def model_catalog():
    return _read_json(MODEL_CATALOG_FILE, {})


def refresh_models(apply=True, probe=True, keep_unknown=True, timeout=12, workers=2):
    """刷新可用模型：目录发现 → 探活 → 回写 config.json 的 known_models。

    返回报告：{"known":[...],"alive":[...],"dead":[...],"unknown":[...],
               "added":[...],"dropped":[...],"sources":[...],"probe_used":bool,"at":ts}
    """
    c = WM.cfg()
    cur = WM.active_model()
    disc = discover_models()
    cat_ids = [m["id"] for m in disc["chat"]]
    exist = [m for m in (c.get("known_models") or []) if m]
    fallback = [m for m in (c.get("fallback_models") or []) if m]
    dflt = str(c.get("default_model") or "").strip()

    cands = []
    for m in [cur, dflt] + exist + fallback + cat_ids:
        m = str(m or "").strip()
        if m and m not in cands:
            cands.append(m)

    health = {}
    probe_used = False
    probe_via = ""
    soft_dead = set()
    if probe and cands:
        # 0.7.1 防再犯：默认不再拿当前登录账号先发一发嗅探。探活一律优先用备份号直连官方，
        # 当前登录账号只服务真实业务请求（2026-12-04 掉登录就是被探活打掉的）。
        # 想退回旧行为：config.json 里 probe_avoid_current=false。
        seed = {}
        first = {}
        if c.get("probe_avoid_current", True) is not False:
            seed = {"alive": None, "msg": "probe_avoid_current：本次不拿当前登录账号探活"}
        else:
            # 先探一个已知活模型，判断反代链路通不通；不通就别傻等 40 个超时
            first = probe_models([cur or cands[0]], workers=1, timeout=timeout)
            seed = first.get(cur or cands[0], {})
        def _relay_try(tag=""):
            """最后手段：用本机反代（= 当前登录账号）探活。只有备份号全废时才走这里。"""
            f1 = probe_models([cur or cands[0]], workers=1, timeout=timeout)
            s1 = f1.get(cur or cands[0], {})
            if s1.get("alive") is None:
                _log("刷新模型：备份号不可用，退回反代也探不通（%s），本轮只做客户端目录发现"
                     % ((s1.get("msg") or "")[:40]))
                return False, "", f1
            rest = [m for m in cands if m not in f1]
            if rest:
                f1.update(probe_models(rest, workers=workers, timeout=timeout))
            _log("刷新模型：%s，退回用当前反代探活（最后手段）" % (tag or "备份号不可用"))
            return True, "relay", f1

        if seed.get("alive") is None:
            # 反代探活不通（多半是 WorkBuddy 当前没登录）：改用备份账号凭证直连官方
            # R9：不再死盯前 5 个号。第一轮按池子全量挑；凭证换不到就把它记进 skip，第二轮再排一遍，
            # 这样第 6 个及以后的号也有机会，不会像 new-api #2367 那样 5 次用完就全败。
            duid, dtok, derr = _pick_direct_uid()
            _skip = set()
            if duid:
                _skip.add(duid)
            _round = 1
            while not (duid and dtok) and _round < 2:
                _round += 1
                _log("刷新模型：第 %d 轮挑备份账号（上一轮已跳过 %d 个）" % (_round, len(_skip)))
                duid, dtok, derr = _pick_direct_uid(skip=_skip)
                if duid:
                    _skip.add(duid)
            _log("刷新模型：备份账号选号结束，试了 %d 个号，结果=%s"
                 % (len(_skip), (duid[:8] if duid else ("全失败：" + (derr or "")[:60]))))
            if duid and dtok:
                h2 = probe_models_direct(cands, duid, dtok, workers=workers, timeout=max(12, timeout))
                got = [m for m, r in h2.items() if r.get("alive") is not None]
                if got:
                    probe_used = True
                    probe_via = "direct:%s" % duid[:8]
                    health = h2
                    # 直连和反代不是同一条链路：直连说不行，未必反代也不行，别直接踢出白名单
                    soft_dead = set(m for m, r in h2.items() if r.get("alive") is False)
                    _log("刷新模型：反代探活不可用（%s），已改用备份账号 %s 直连官方探活，%d 个有结论"
                         % ((seed.get("msg") or "")[:40], duid[:8], len(got)))
                else:
                    ok, via, h1 = _relay_try("直连没拿到结论（%s）" % (derr or "直连无结论"))
                    probe_used, probe_via, health = ok, via, h1
            else:
                ok, via, h1 = _relay_try("备份账号拿不到凭证（%s）" % (derr or ""))
                probe_used, probe_via, health = ok, via, h1
        else:
            probe_used = True
            probe_via = "relay"
            rest = [m for m in cands if m not in first]
            health.update(first)
            if rest:
                health.update(probe_models(rest, workers=workers, timeout=timeout))

    if probe and not probe_used:
        # 探活链路本身不通（反代未登录 / 未启动 / 超时）：此时所有模型都会落进 unknown，
        # 若照常 apply 回写会把白名单撑爆、把已验证的可用模型挤掉。原样保留旧白名单。
        known = list(exist)
        added, dropped = [], []
        prev = model_catalog() or {}
        perr = ((health.get(cur or (cands[0] if cands else "")) or {}).get("msg") or "")[:80]
        catalog = {
            "at": _now(), "current": cur, "known": known,
            "alive": list(prev.get("alive") or []), "dead": list(prev.get("dead") or []),
            "unknown": list(prev.get("unknown") or []),
            "health": dict(prev.get("health") or {}),
            "sources": disc["sources"], "probe_used": bool(prev.get("probe_used")),
            "probe_via": prev.get("probe_via") or "",
            "catalog": [{k: v for k, v in m.items()} for m in disc["chat"]],
            "n_catalog": len(disc["chat"]),
            "last_probe_at": prev.get("at") or "",
            "probe_error": perr,
        }
        _write_json(MODEL_CATALOG_FILE, catalog)
        return {"known": known, "alive": list(catalog["alive"]), "dead": list(catalog["dead"]),
                "unknown": list(catalog["unknown"]),
                "added": [], "dropped": [], "sources": disc["sources"],
                "catalog": disc["chat"], "n_catalog": len(disc["chat"]),
                "probe_used": False, "written": False, "current": cur, "probe_via": "",
                "direct_dead": [],
                "at": _now(), "health": catalog["health"],
                "error": "探活链路不通，已保留上次可用模型列表：%s" % perr}

    alive = [m for m in cands if (health.get(m) or {}).get("alive") is True]
    dead = [m for m in cands if (health.get(m) or {}).get("alive") is False and m not in soft_dead]
    unknown = [m for m in cands if m not in alive and m not in dead]

    known = []
    for m in [cur] + alive:
        if m and m not in known:
            known.append(m)
    if probe_via.startswith("direct"):
        # 直连只是旁证：白名单只收「直连确认可用」+「历史上反代确认可用、但直连这条链路不支持」的模型
        prev_alive = list((model_catalog() or {}).get("alive") or [])
        for m in prev_alive:
            if m in soft_dead and m not in known:
                known.append(m)
    elif keep_unknown:
        for m in exist:
            if m in unknown and m not in known:
                known.append(m)
        for m in cat_ids:
            if m in unknown and m not in known:
                known.append(m)
    added = [m for m in known if m not in exist]
    dropped = [m for m in exist if m not in known]

    catalog = {
        "at": _now(), "current": cur, "known": known,
        "alive": alive, "dead": dead, "unknown": unknown,
        "health": health, "sources": disc["sources"], "probe_used": probe_used,
        "probe_via": probe_via, "direct_dead": sorted(soft_dead),
        "catalog": [{k: v for k, v in m.items()} for m in disc["chat"]],
        "n_catalog": len(disc["chat"]),
    }
    _write_json(MODEL_CATALOG_FILE, catalog)

    written = False
    if apply and known:
        ok, err = save_config({"known_models": known})
        written = ok
        if ok:
            _log("刷新模型：known_models 更新为 %d 个（新增 %d，移除 %d）"
                 % (len(known), len(added), len(dropped)))
        else:
            _log("刷新模型：写 config.json 失败 %s" % err)
    return {"known": known, "alive": alive, "dead": dead, "unknown": unknown,
            "added": added, "dropped": dropped, "sources": disc["sources"],
            "catalog": disc["chat"], "n_catalog": len(disc["chat"]),
            "probe_used": probe_used, "written": written, "current": cur,
            "probe_via": probe_via, "direct_dead": sorted(soft_dead),
            "at": _now(), "health": health}


def catalog_only_scan():
    """只刷新客户端模型目录（毫秒级），保留上次探活的 alive/dead 结论，不写 known_models。

    面板开机用它：既能立刻看到 WorkBuddy 客户端当前有哪些模型，又不会把
    未验证的模型塞进 known_models、也不会冲掉上次体检结果。
    """
    disc = discover_models()
    cat_ids = []
    for m in disc.get("chat") or []:
        mid = (m or {}).get("id")
        if mid and mid not in cat_ids:
            cat_ids.append(mid)
    old = model_catalog() or {}
    health = dict(old.get("health") or {})
    # 0.7.3：guard 每轮模型自检的结论只写 data/model_health.json，而面板首屏只读 catalog.health，
    # 于是只要用户没在面板点过「刷新可用模型（探活）」，开机就显示「可用 0」——看着像模型全挂了。
    # 这里把 guard 的体检结论合并进来（不覆盖 catalog 里已有的结论，也不动 known_models）。
    if not health:
        try:
            _mh = (WM.model_health() or {}).get("models") or {}
            for _k, _v in _mh.items():
                if isinstance(_v, dict) and _v:
                    health[_k] = _v
        except Exception:
            pass
    alive = []
    for m in (old.get("alive") or []):
        if (health.get(m) or {}).get("alive") is not False and m not in alive:
            alive.append(m)
    for mid in cat_ids:
        if (health.get(mid) or {}).get("alive") is True and mid not in alive:
            alive.append(mid)
    dead = []
    for m in (old.get("dead") or []):
        if (health.get(m) or {}).get("alive") is not True and m not in dead:
            dead.append(m)
    for mid in cat_ids:
        if (health.get(mid) or {}).get("alive") is False and mid not in dead:
            dead.append(mid)
    unknown = []
    for m in (old.get("unknown") or []):
        if m not in alive and m not in dead and m not in unknown:
            unknown.append(m)
    for m in cat_ids:
        if m not in alive and m not in dead and m not in unknown:
            unknown.append(m)
    cur = WM.active_model()
    known = []
    try:
        for m in (WM.cfg().get("known_models") or []):
            if m and m not in known:
                known.append(m)
    except Exception:
        pass
    if not known:
        for m in (old.get("known") or []):
            if m and m not in known:
                known.append(m)
    if cur and cur not in known:
        known.insert(0, cur)
    catalog = {
        "at": _now(), "current": cur, "known": known,
        "alive": alive, "dead": dead, "unknown": unknown,
        "health": health, "sources": disc.get("sources") or [],
        "probe_used": bool(old.get("probe_used")),
        "catalog": [{k: v for k, v in m.items()} for m in (disc.get("chat") or [])],
        "n_catalog": len(cat_ids),
        "catalog_only": True,
        "last_probe_at": old.get("at") or "",
        "probe_via": old.get("probe_via") or "",
        "direct_dead": list(old.get("direct_dead") or []),
        "probe_error": old.get("probe_error") or "",
    }
    _write_json(MODEL_CATALOG_FILE, catalog)
    return catalog


def models_brief():
    """面板用一句话：当前模型 + 台账里的可用数/总数。"""
    cat = model_catalog()
    if not cat:
        return "尚未刷新过模型目录"
    alive = cat.get("alive") or []
    unknown = cat.get("unknown") or []
    via = str(cat.get("probe_via") or "")
    tail = "未验"
    n_tail = len(unknown)
    if via.startswith("direct"):
        tail = "不可用"
        _d = set(cat.get("dead") or []) | set(cat.get("direct_dead") or [])
        n_tail = len(_d)
    txt = "当前 %s｜可用 %d｜%s %d｜目录 %d 个（%s）" % (
        cat.get("current") or "-", len(alive), tail, n_tail, cat.get("n_catalog") or 0,
        time.strftime("%m-%d %H:%M", time.localtime(int(cat.get("at") or 0))))
    if cat.get("probe_error"):
        txt += "｜上次体检结果"
    return txt


# ====================================================================
# CLI 自测
# ====================================================================
def _selftest(which="all"):
    out = []
    out.append("extras %s, core %s" % (EXTRAS_VERSION, os.path.basename(WM.BASE)))
    uid = WM.current_uid()
    if which in ("all", "growth"):
        s = growth_snapshot(uid)
        out.append("[growth] %s 任务%d 抽奖次数%s 能量%s 盲盒可开%s 喵%d 旅行%s"
                   % (uid[:10], len(s["tasks"]), s.get("chances"),
                      (s.get("quota") or {}).get("balance"), (s.get("quota") or {}).get("affordable"),
                      len(s.get("buddies") or []), (s.get("travel") or {}).get("state")))
        for t in s["tasks"]:
            out.append("    %-20s %-12s 可接=%s 奖励=积分%s" % (t["code"], t["status"], t["acceptable"], t["reward_credit"]))
    if which in ("all", "usage"):
        r = usage_sync(uid, days=2)
        out.append("[usage] %s" % json.dumps(r, ensure_ascii=False))
        ds = daily_summary(7)
        out.append("[daily] total=%s 今日=%s" % (ds["total"], ds["today"]))
        for row in ds["table"]:
            out.append("    %s  积分 %-8s 请求 %-5s 账号 %s" % (row["day"], row["credit"], row["requests"], row["accounts"]))
    if which in ("all", "token"):
        tr = token_scan(force=False)
        out.append("[token] 文件%d 累计 in=%d out=%d cache_read=%d cache_write=%d requests=%d"
                   % (tr["files"], tr["total"]["in"], tr["total"]["out"], tr["total"]["cread"],
                      tr["total"]["cwrite"], tr["total"]["requests"]))
        for row in tr["table"][-5:]:
            out.append("    %s in=%-9d out=%-8d cache_read=%-9d 命中%.1f%%"
                       % (row["day"], row["in"], row["out"], row["cache_read"], row["cache_hit"]))
    if which in ("all", "models"):
        rep = refresh_models(apply=False, probe=False)
        out.append("[models] 目录 %d 个（源 %d）" % (rep["n_catalog"], len(rep["sources"])))
        out.append("    当前 known: %s" % ",".join(WM.known_models()))
        out.append("    目录新增: %s" % ",".join([m["id"] for m in rep["catalog"]
                                                if m["id"] not in WM.known_models()])[:400])
    if which in ("all", "keepchat"):
        out.append("[keepchat] config=%s" % json.dumps(keepchat_config(), ensure_ascii=False))
    print("\n".join(out))


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    arg = sys.argv[1] if len(sys.argv) > 1 else "all"
    if arg in ("growth", "usage", "token", "models", "keepchat"):
        _selftest(arg)
    elif arg == "refresh":
        print(json.dumps(refresh_models(apply="--apply" in sys.argv), ensure_ascii=False,
                         default=str)[:4000])
    else:
        _selftest("all")
