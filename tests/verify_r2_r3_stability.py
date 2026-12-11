# -*- coding: utf-8 -*-
"""R2（登录位快照/一键回滚）+ R3（熔断分级）离线验证。

全部在系统临时目录里跑，用假登录位，不碰 data/accounts 下的真实 .info。
运行：python tests/verify_r2_r3_stability.py
退出码 0 = 全过。
"""
import json
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import workmom_core as WM  # noqa: E402

FAILS = []


def ck(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra else ""))
    if not cond:
        FAILS.append(name)


def fake_auth(uid, pad=300, extra=""):
    body = {"account": {"uid": uid, "nickname": "n-" + uid, "token": "t" * 130},
            "pad": "x" * pad + extra}
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def setup():
    tmp = tempfile.mkdtemp(prefix="wm_r2r3_")
    WM.SNAPSHOT_DIR = os.path.join(tmp, "snapshots")
    WM.CIRCUIT_FILE = os.path.join(tmp, "circuit.json")
    os.makedirs(WM.SNAPSHOT_DIR, exist_ok=True)
    target = os.path.join(tmp, "workbuddy-desktop.info")
    WM.auth_file = lambda: target
    return tmp, target


# ---------------------------------------------------------------- R2
def test_snapshot_rollback():
    tmp, target = setup()

    raw_a = fake_auth("uid-AAAA-1111")
    raw_b = fake_auth("uid-BBBB-2222")

    # 1) 当前登录位是 A，做快照
    open(target, "wb").write(raw_a)
    sid_a = WM.snapshot_auth(tag="before_switch", why="切到 B 之前")
    ck("R2 快照写入成功", bool(sid_a), sid_a)
    ck("R2 快照文件落盘", os.path.exists(os.path.join(WM.SNAPSHOT_DIR, sid_a, "auth.info")))
    snaps = WM.list_snapshots(10)
    ck("R2 快照元数据正确",
       len(snaps) == 1 and snaps[0]["uid"] == "uid-AAAA-1111" and snaps[0]["usable"],
       snaps[0]["uid"] if snaps else "空")
    meta = json.load(open(os.path.join(WM.SNAPSHOT_DIR, sid_a, "meta.json"), encoding="utf-8"))
    ck("R2 快照记了 sha1", len(meta.get("sha1") or "") == 40, meta.get("sha1"))

    # 2) 切号把登录位写成 B，再一键回滚 → 必须变回 A 的原字节
    open(target, "wb").write(raw_b)
    res = WM.rollback_auth("")
    ck("R2 回滚返回成功", res.get("ok") is True, res.get("msg"))
    ck("R2 回滚字节与快照完全一致", open(target, "rb").read() == raw_a,
       "%d vs %d" % (len(open(target, "rb").read()), len(raw_a)))
    ck("R2 回滚前自动存了当前态",
       any(s["tag"] == "before_rollback" for s in WM.list_snapshots(50)))

    # 3) 残缺内容拒绝入池；垃圾快照拒绝被用来回滚
    ck("R2 残缺登录位不存快照", WM.snapshot_auth(raw=b"x" * 300) == "")
    ck("R2 短文件不存快照", WM.snapshot_auth(raw=fake_auth("uid-X")[:100]) == "")
    ck("R2 指定不存在的快照返回失败", WM.rollback_auth("nope")["ok"] is False)

    # 4) 指定 id 回滚
    sid_b = WM.snapshot_auth(raw=raw_b, tag="manual")
    res = WM.rollback_auth(sid_b)
    ck("R2 指定快照回滚成功", res.get("ok") is True and open(target, "rb").read() == raw_b,
       res.get("msg"))

    # 5) 裁剪：单账号 25 份 → 可见压到 keep_total=20；多账号时每账号另有保底份数
    WM.SNAPSHOT_DIR = os.path.join(tmp, "cut_single")
    os.makedirs(WM.SNAPSHOT_DIR, exist_ok=True)
    for i in range(25):
        WM.snapshot_auth(raw=fake_auth("uid-CCCC-3333", extra=str(i)), tag="bulk%d" % i)
    visible = len(WM.list_snapshots(1000))
    alls = WM.list_snapshots(1000, include_archived=True)
    dirs = len([d for d in os.listdir(WM.SNAPSHOT_DIR)
                if os.path.isdir(os.path.join(WM.SNAPSHOT_DIR, d))])
    ck("R2 单账号快照裁剪到 20 份以内", visible <= WM.SNAPSHOT_KEEP_TOTAL, visible)
    ck("R2 裁剪只打标记不删文件",
       dirs == 25 and len(alls) == 25, "%d 目录 / %d 记录" % (dirs, len(alls)))
    ck("R2 存在 archived 标记", len([s for s in alls if s["archived"]]) == 5,
       len([s for s in alls if s["archived"]]))
    ck("R2 默认列表不含已归档", not any(s["archived"] for s in WM.list_snapshots(1000)))

    # 5b) 多账号：全局 keep_total 之外，每个账号各自保底 keep_per_uid 份
    WM.SNAPSHOT_DIR = os.path.join(tmp, "cut_multi")
    os.makedirs(WM.SNAPSHOT_DIR, exist_ok=True)
    for u in ("uid-AAAA-1111", "uid-BBBB-2222", "uid-DDDD-4444"):
        for i in range(10):
            WM.snapshot_auth(raw=fake_auth(u, extra="-%d" % i), tag="m")
    vis = WM.list_snapshots(1000)
    per = {}
    for s in vis:
        per[s["uid"]] = per.get(s["uid"], 0) + 1
    ck("R2 多账号每账号都有保底可回滚点",
       all(v >= WM.SNAPSHOT_KEEP_PER_UID for v in per.values()), per)
    ck("R2 多账号总量受控（<= 全局 + 保底并集）",
       len(vis) <= WM.SNAPSHOT_KEEP_TOTAL + WM.SNAPSHOT_KEEP_PER_UID * 3, len(vis))

    # 6) 没有任何快照时的兜底
    WM.SNAPSHOT_DIR = os.path.join(tmp, "empty_snapshots")
    os.makedirs(WM.SNAPSHOT_DIR, exist_ok=True)
    r = WM.rollback_auth("")
    ck("R2 无快照时给出明确失败原因", r["ok"] is False and "快照" in r["msg"], r.get("msg"))

    # 7) 回滚结果必须可重复读回（不做半文件）
    WM.SNAPSHOT_DIR = os.path.join(tmp, "snapshots")
    r = WM.rollback_auth(sid_a)
    ck("R2 二次回滚仍字节一致", r.get("ok") is True and open(target, "rb").read() == raw_a)


# ---------------------------------------------------------------- R3
CFG = {
    "cb_fail_threshold": 3, "cb_open_sec": 45, "cb_open_max_sec": 900, "cb_jitter": 0.2,
    "cb_rate_sec": 5, "cb_rate_window": 20, "cb_rate_window_min": 10, "cb_rate_trigger": 0.5,
    "cb_auth_sec": 1800, "cb_probe_hold_sec": 60, "per_account_sec": 6,
    "refresh_budget_sec": 25, "req_timeout": 8,
}


def test_cb_grading():
    setup()
    WM.cfg = lambda: dict(CFG)
    U = "uid-R3"
    left = lambda: round((WM.cb_state(U, "credit").get("open_until") or 0) - time.time(), 1)

    # 429：固定短冷却、不累加 streak、不参与指数退避
    WM._CB.clear()
    WM.cb_report(U, "credit", False, err="429 too many requests", code=429)
    st = WM.cb_state(U, "credit")
    ck("R3 429 走短冷却", st.get("open_kind") == "rate429", st.get("open_kind"))
    ck("R3 429 不累加 streak", int(st.get("fail_streak") or 0) == 0, st.get("fail_streak"))
    ck("R3 429 冷却≈5 秒", 0 < left() <= 12, left())

    # 401/403：凭证类硬失败，长静默
    WM._CB.clear()
    WM.cb_report(U, "credit", False, err="401 unauthorized", fatal=True, code=401)
    st = WM.cb_state(U, "credit")
    ck("R3 401 走 auth 长静默", st.get("open_kind") == "auth", st.get("open_kind"))
    ck("R3 401 静默远超普通退避", left() > 300, left())
    WM._CB.clear()
    WM.cb_report(U, "credit", False, err="403 forbidden", code=403)
    ck("R3 403 也归 auth", WM.cb_state(U, "credit").get("open_kind") == "auth",
       WM.cb_state(U, "credit").get("open_kind"))

    # 连续失败：指数退避 + 抖动仍在
    WM._CB.clear()
    for _ in range(3):
        WM.cb_report(U, "credit", False, err="500 boom", code=500)
    st = WM.cb_state(U, "credit")
    ck("R3 连续失败按阈值开闸", st.get("open_kind") == "streak", st.get("open_kind"))
    ck("R3 指数退避未倒退（首开 >= 45s）", left() >= 40, left())
    WM.cb_report(U, "credit", False, err="500 boom", code=500)
    ck("R3 再次开闸时间变长（指数）", left() > 45, left())

    # 失败率维度：streak 永远到不了阈值，但窗口失败率高也要开
    WM._CB.clear()
    for i in range(20):
        if i % 2 == 0:
            WM.cb_report(U, "credit", True)
        else:
            WM.cb_report(U, "credit", False, err="502 bad gateway", code=502)
    st = WM.cb_state(U, "credit")
    ck("R3 失败率 50% 也能开闸", st.get("open_kind") == "failrate",
       "%s rate=%s" % (st.get("open_kind"), st.get("fail_rate")))

    # 成功即清账
    WM.cb_report(U, "credit", True)
    st = WM.cb_state(U, "credit")
    ck("R3 成功立即清熔断", (not st.get("open_until")) and int(st.get("fail_streak") or 0) == 0,
       st.get("open_until"))
    ck("R3 可观测字段齐全",
       all(k in st for k in ("open_kind", "last_code", "rate_hits", "fail_rate")),
       sorted(st.keys()))

    # 健康号不能被 429 拖成死号
    WM._CB.clear()
    WM.cb_report("uid-H", "credit", True)
    WM.cb_report("uid-H", "credit", False, err="429", code=429)
    WM.cb_report("uid-H", "credit", True)
    ck("R3 429 后一次成功即恢复",
       not WM.cb_state("uid-H", "credit").get("open_until"))


if __name__ == "__main__":
    test_snapshot_rollback()
    print("-" * 60)
    test_cb_grading()
    print("\n==== %s ====" % ("全部通过" if not FAILS else "失败 %d 项：%s" % (len(FAILS), FAILS)))
    sys.exit(1 if FAILS else 0)
