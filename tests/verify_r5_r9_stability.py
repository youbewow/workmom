# -*- coding: utf-8 -*-
"""R5（会话粘性）+ R6（故障九分类）+ R7（时钟漂移）+ R9（同档穷举）离线验证。

全部在临时目录里跑，凭证全部打桩，不发任何真实请求，不碰 data/accounts 下的真实 .info。
运行：python tests/verify_r5_r9_stability.py
退出码 0 = 全过。
"""
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

FAILS = []
SKIPS = []
TMP = tempfile.mkdtemp(prefix="wm_r5r9_")

import workmom_core as WM  # noqa: E402

# ---------- 全局隔离：所有状态文件都指向临时目录 ----------
WM.SESS_FILE = os.path.join(TMP, "sessions.json")
WM.FAULTS_FILE = os.path.join(TMP, "faults.json")
WM.CIRCUIT_FILE = os.path.join(TMP, "circuit.json")
WM.SNAPSHOT_DIR = os.path.join(TMP, "snapshots")
os.makedirs(WM.SNAPSHOT_DIR, exist_ok=True)
WM.auth_file = lambda: os.path.join(TMP, "workbuddy-desktop.info")

CFG = {}
_real_cfg = WM.cfg


def fake_cfg():
    d = dict(_real_cfg() or {})
    d.update(CFG)
    return d


WM.cfg = fake_cfg


def ck(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra else ""))
    if not cond:
        FAILS.append(name)


def sk(name, why):
    print("SKIP " + name + " | " + str(why))
    SKIPS.append(name)


def reset_cfg(**kw):
    CFG.clear()
    CFG.update({"session_sticky": "1", "session_ttl_sec": "3600",
                "session_repin_on_failover": "1"})
    CFG.update(kw)


def wipe():
    for p in (WM.SESS_FILE, WM.FAULTS_FILE, WM.CIRCUIT_FILE):
        try:
            os.remove(p)
        except Exception:
            pass


# ------------------------------------------------------------------ R5
def test_session_sticky():
    wipe()
    reset_cfg()
    sid = "sess-AAA"

    ck("R5 未绑定返回 None", WM.session_pick(sid) is None, WM.session_pick(sid))

    rec = WM.session_bind(sid, "uid-A", model="hy4", reason="first")
    ck("R5 首绑成功", rec and rec["uid"] == "uid-A", rec)
    hit = WM.session_pick(sid)
    ck("R5 命中绑定且未熔断",
       hit and hit["uid"] == "uid-A" and hit["blocked"] is False, hit)

    WM.session_touch(sid)
    h2 = WM.session_pick(sid)
    ck("R5 touch 累加命中数", h2["rec"]["hits"] > hit["rec"]["hits"],
       "%s -> %s" % (hit["rec"]["hits"], h2["rec"]["hits"]))

    # 迁移：换号后绑到 uid-B，要留迁移记录
    WM.session_bind(sid, "uid-B", model="hy4", reason="failover")
    snap = WM.session_snapshot(20)
    ck("R5 迁移后绑定变成 B", WM.session_pick(sid)["uid"] == "uid-B", WM.session_pick(sid)["uid"])
    ck("R5 迁移留下「从哪到哪」记录",
       any(m["frm"].startswith("uid-A") and m["to"].startswith("uid-B") for m in snap["moves"]),
       snap["moves"][:2])

    # 熔断中的号：不能继续粘着，要让上层改走自由选号
    WM._CB.clear()
    for _ in range(5):
        WM.cb_report("uid-B", "relay", False, err="boom", code=500)
    hb = WM.session_pick(sid)
    ck("R5 粘住的号熔断后标记 blocked", hb and hb.get("blocked") is True, hb)

    # holders：守护换号前要能看出这个号上还挂着几条会话
    WM._CB.clear()
    WM.session_bind("sess-BBB", "uid-B", model="hy4")
    hold = WM.session_holders("uid-B")
    ck("R5 活跃会话计数正确", hold["count"] == 2, hold)
    ck("R5 别的号没有会话", WM.session_holders("uid-Z")["count"] == 0,
       WM.session_holders("uid-Z"))

    # 解绑
    ck("R5 解绑返回 True", WM.session_release(sid) is True)
    ck("R5 解绑后查不到", WM.session_pick(sid) is None)

    # 开关：关掉粘性 → 一律不粘
    reset_cfg(session_sticky="0")
    ck("R5 关闭开关后不粘", WM.session_pick("sess-BBB") is None)
    ck("R5 关闭开关后不写绑定", WM.session_bind("sess-CCC", "uid-A") is None)
    reset_cfg()

    # 开关：关掉改绑 → 拒绝迁移，保持原绑定
    WM.session_bind("sess-DDD", "uid-A")
    reset_cfg(session_repin_on_failover="0")
    WM.session_bind("sess-DDD", "uid-B")
    ck("R5 关掉改绑后拒绝迁移", WM.session_pick("sess-DDD")["uid"] == "uid-A",
       WM.session_pick("sess-DDD")["uid"])
    reset_cfg()

    # TTL 过期即作废（ttl 有 60 秒下限，这里直接把落盘时间往前拨，等效于等了很久）
    reset_cfg(session_ttl_sec="60")
    WM.session_bind("sess-EEE", "uid-A")
    _d = WM._sess_load()
    _d["map"]["sess-EEE"]["at"] = time.time() - 3600
    WM._sess_save(_d)
    ck("R5 TTL 过期后自动失效", WM.session_pick("sess-EEE") is None,
       WM.session_pick("sess-EEE"))
    reset_cfg()


def test_token_pin():
    """R5 底层：按 uid 取凭证，不跟着「当前登录位」漂。"""
    try:
        import wm_transport as WT
    except Exception as e:
        sk("R5 指定账号取凭证", "wm_transport 导入失败：%s" % e)
        return

    calls = []

    def fake_ensure(uid, force=False):
        calls.append((uid, bool(force)))
        if uid == "uid-DEAD":
            return False, "", "备份不存在"
        return True, "tok-" + uid, ""

    _orig = WT.WM.ensure_fresh_token
    WT.WM = WM
    WT.WM.ensure_fresh_token = fake_ensure
    try:
        WT._PINNED.clear()
        TM = WT._TokenManager()
        t1 = TM.get_for("uid-X")
        ck("R5 get_for 拿到指定号的凭证", t1 == "tok-uid-X", t1)
        t2 = TM.get_for("uid-X")
        ck("R5 get_for 命中缓存不打第二次", t2 == "tok-uid-X" and len(calls) == 1, calls)
        TM.get_for("uid-X", force=True)
        ck("R5 force 会重新取", len(calls) == 2, calls)

        # 取不到凭证要抛 401 token_unavailable，不能静默返回空串
        err = None
        try:
            TM.get_for("uid-DEAD")
        except Exception as e:
            err = e
        ck("R5 取不到凭证抛 token_unavailable",
           err is not None and str(getattr(err, "code", "")) == "token_unavailable",
           "%s/%s" % (type(err).__name__, getattr(err, "code", "")))

        # invalidate 要顺手清掉「同 token」的 pinned 缓存，否则粘着的号拿着废票撞墙
        WT._PINNED.clear()
        TM2 = WT._TokenManager()
        TM2.get_for("uid-Y")
        ck("R5 pinned 缓存已写入", WT._PINNED.get("uid-Y", ("",))[0] == "tok-uid-Y", WT._PINNED)
        TM2.invalidate("tok-uid-Y")
        ck("R5 invalidate 清掉同 token 的 pinned 缓存", "uid-Y" not in WT._PINNED, WT._PINNED)
    finally:
        WT.WM.ensure_fresh_token = _orig
        WT._PINNED.clear()

    # DirectStream 是否真的把 pin_uid 传下去（源码级断言，防以后被误删）
    src = open(os.path.join(BASE, "wm_transport.py"), encoding="utf-8").read()
    ck("R5 DirectStream 支持 pin_uid", "pin_uid" in src and "get_for(self.pin_uid)" in src)
    srv = open(os.path.join(BASE, "server.py"), encoding="utf-8").read()
    ck("R5 open_direct 把 pin 传给建流", "pin_uid=pin" in srv)
    ck("R5 请求入口把会话身份带进选号", "sid=_session_id_of" in srv)


# ------------------------------------------------------------------ R6
def test_fault_classify():
    wipe()
    K = WM.classify_fault
    cases = [
        ("quota", dict(code=6004, http=429, message="额度已用完")),
        ("rate", dict(code=429, http=429, message="too many requests")),
        ("auth", dict(http=401, message="unauthorized", clock_ok=True)),
        ("clock", dict(http=401, message="unauthorized", clock_ok=False)),
        ("model_gone", dict(code=11102, http=400, message="service info not found")),
        ("model_gone", dict(http=404, message="not found")),
        ("network", dict(http=502, message="connect failed")),
        ("upstream5xx", dict(http=500, message="internal error")),
        ("timeout", dict(message="read timed out")),
        ("client", dict(http=400, message="bad request body")),
    ]
    bad = []
    for want, kw in cases:
        got = K(**kw)
        if got["kind"] != want:
            bad.append("%s -> %s %s" % (want, got["kind"], kw))
    ck("R6 九分类映射正确", not bad, bad)
    ck("R6 每类都带自愈动作",
       all(K(**kw)["action"] for _w, kw in cases))
    ck("R6 分类数量为 9", len(WM.FAULT_KINDS) == 9, len(WM.FAULT_KINDS))

    WM.note_fault("rate", uid="uid-R", model="hy4", code=429, http=429, msg="429")
    WM.note_fault("quota", uid="uid-R", model="hy4", code=6004, http=429, msg="额度")
    st = WM.fault_stats(24)
    kinds = {r["kind"]: r["count"] for r in st["rows"]}
    ck("R6 故障落账可查", kinds.get("rate") == 1 and kinds.get("quota") == 1, kinds)
    ck("R6 故障总数正确", st["total"] == 2, st["total"])


def test_fake_401():
    """R7 + R6 联动：时钟不准导致的 401 不能把好号长静默掉。"""
    wipe()
    WM._CB.clear()
    U = "uid-CLOCK"
    WM.cb_report(U, "relay", False, err="unauthorized", code=401, clock_ok=False)
    st = WM.cb_state(U, "relay")
    ck("R7 伪 401 不封号（未开闸）", not st.get("open_until"), st.get("open_kind"))
    ck("R7 伪 401 落 clock_fault_at", bool(st.get("clock_fault_at")), st.get("clock_fault_at"))

    WM._CB.clear()
    WM.cb_report(U, "relay", False, err="unauthorized", code=401, clock_ok=True)
    st2 = WM.cb_state(U, "relay")
    ck("R7 真 401 仍按 auth 长静默", st2.get("open_kind") == "auth", st2.get("open_kind"))


# ------------------------------------------------------------------ R7
def test_clock():
    try:
        import wm_transport as WT
    except Exception as e:
        sk("R7 时钟漂移", "wm_transport 导入失败：%s" % e)
        return

    import email.utils
    now = time.time()
    ds = email.utils.formatdate(now, usegmt=True)
    p = WT._parse_http_date(ds)
    ck("R7 能解析 Date 头", abs(p - now) < 2, "%s vs %s" % (p, now))
    ck("R7 解析失败返回空", WT._parse_http_date("not a date") is None,
       WT._parse_http_date("not a date"))

    # 首次采样直接采纳；后续平滑
    with WT.CLOCK_LOCK:
        WT.CLOCK.update({"offset": 0.0, "skew": 0.0, "checked_at": 0.0, "samples": 0})
    skew = 600.0
    WT.note_server_date(email.utils.formatdate(now + skew, usegmt=True), src="test")
    o1 = WT.clock_offset()
    ck("R7 首次采样直接采纳", abs(o1 - skew) < 5, o1)

    # 第二次给一个同号的新值，偏移应被平滑（不会一步跳到原值）
    with WT.CLOCK_LOCK:
        WT.CLOCK["checked_at"] = time.time() - 100
    WT.note_server_date(email.utils.formatdate(time.time() + skew + 60, usegmt=True), src="test")
    o2 = WT.clock_offset()
    ck("R7 后续采样做平滑（不是一模一样）", abs(o2 - o1) > 0.5, "%s -> %s" % (o1, o2))

    # 偏差超阈值 → clock_ok False
    with WT.CLOCK_LOCK:
        WT.CLOCK.update({"offset": 0.0, "skew": 0.0, "checked_at": time.time(), "samples": 1})
    WT.note_server_date(email.utils.formatdate(time.time() + 3600, usegmt=True), src="test")
    ck("R7 偏 1 小时判为时钟不可信", WT.clock_ok() is False, WT.clock_snapshot())

    with WT.CLOCK_LOCK:
        WT.CLOCK.update({"offset": 0.0, "skew": 0.0, "checked_at": time.time(), "samples": 1})
    WT.note_server_date(email.utils.formatdate(time.time() + 5, usegmt=True), src="test")
    ck("R7 偏 5 秒判为可信", WT.clock_ok() is True, WT.clock_snapshot())
    ck("R7 server_now 用校准时间", abs(WT.server_now() - time.time()) < 60,
       WT.server_now() - time.time())


# ------------------------------------------------------------------ R9
def test_pick_all_pool():
    try:
        import workmom_extras as EX
    except Exception as e:
        sk("R9 同档穷举", "workmom_extras 导入失败：%s" % e)
        return

    accs = [{"uid": "uid-%02d" % i, "is_current": (i == 0)} for i in range(8)]
    _la, _ef = WM.list_accounts, WM.ensure_fresh_token
    tried = []

    def fake_list():
        return list(accs)

    def make_ensure(dead):
        def f(uid, force=False):
            tried.append(uid)
            if uid in dead:
                return False, "", "备份不存在"
            return True, "tok-" + uid, ""
        return f

    try:
        WM.list_accounts = fake_list

        # 前 6 个全死、第 7 个活 → 默认配置（max_try=0 覆盖全池）必须找到
        dead = set("uid-%02d" % i for i in range(1, 7))
        WM.ensure_fresh_token = make_ensure(dead)
        reset_cfg(direct_pick_max_try="0")
        tried.clear()
        uid, tok, err = EX._pick_direct_uid()
        ck("R9 默认覆盖全池（第 7 个号也试到）", uid == "uid-07", "%s tries=%s" % (uid, tried))
        ck("R9 找到活号返回 token", tok == "tok-uid-07", tok)

        # 老行为对照：max_try=5 时只能试 5 个 → 找不到（这正是不抄 #2367 的原因）
        reset_cfg(direct_pick_max_try="5")
        tried.clear()
        uid5, _t5, err5 = EX._pick_direct_uid()
        ck("R9 max_try=5 会漏掉后面的活号（对照组）",
           uid5 == "" and len(tried) == 5, "%s tries=%s" % (uid5, tried))

        # skip 集合：本轮已失败的号不再重复试
        reset_cfg(direct_pick_max_try="0")
        tried.clear()
        uid_s, _ts, _es = EX._pick_direct_uid(skip=set(["uid-01", "uid-02", "uid-03",
                                                       "uid-04", "uid-05", "uid-06"]))
        ck("R9 skip 集合被跳过", "uid-01" not in tried and uid_s == "uid-07", tried)

        # want：会话粘性指定的号排最前（哪怕它在池子后面）
        tried.clear()
        uid_w, tok_w, _ew = EX._pick_direct_uid(want="uid-05")
        ck("R9 want 优先试指定号", tried and tried[0] == "uid-05", tried[:3])

        # 当前号默认不先打（probe_avoid_current）
        reset_cfg(direct_pick_max_try="0", probe_avoid_current="1")
        tried.clear()
        EX._pick_direct_uid()
        ck("R9 默认不拿当前登录号去试", "uid-00" not in tried, tried[:3])

        # 全死：要如实返回空 + 错误，不能编一个号出来
        WM.ensure_fresh_token = make_ensure(set(a["uid"] for a in accs))
        tried.clear()
        uid_n, tok_n, err_n = EX._pick_direct_uid()
        ck("R9 全死返回空且带原因", uid_n == "" and tok_n == "" and bool(err_n), err_n)
    finally:
        WM.list_accounts = _la
        WM.ensure_fresh_token = _ef
        reset_cfg()


if __name__ == "__main__":
    reset_cfg()
    test_session_sticky()
    print("-" * 60)
    test_token_pin()
    print("-" * 60)
    test_fault_classify()
    test_fake_401()
    print("-" * 60)
    test_clock()
    print("-" * 60)
    test_pick_all_pool()
    print("\n==== %s ====" % ("全部通过" if not FAILS
                              else "失败 %d 项：%s" % (len(FAILS), FAILS)))
    if SKIPS:
        print("跳过 %d 项：%s" % (len(SKIPS), SKIPS))
    sys.exit(1 if FAILS else 0)
