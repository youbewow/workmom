# -*- coding: utf-8 -*-
"""workmom_watchdog.py —— WorkBuddy 反代自愈看门狗（selfheal v1，2026-12-19）

为什么单独一个进程：
  之前「登录位哨兵」只在反代进程里跑（server.py::_auth_watch_loop），而反代自己就是
  惹祸的一方（它代刷 rt 把客户端顶下线）。自己监自己，出事的那个瞬间自己也读不出 uid。
  所以把巡检拆到独立进程：只读、只按开关动作、只写 accounts/ 与登录位（仅在授权范围内）。

它干什么（每 15 秒一轮）：
  1. 采五方身份：登录位 uid/exp、accounts/<uid>.info uid/exp、客户端进程、relay 缓存、冻结标记、迁移目录
  2. 登录位不可用（缺失/uid 空）→ 从备份恢复（C 开关）
  3. 登录位有号但备份缺失 → 立刻补备份
  4. 被 <name>.logged-out 冻结但备份票还新鲜 → 清标记解冻
  5. 备份票比登录位新（说明被代刷过）→ 回写登录位对齐（B 开关）
  6. 版本迁移后新目录缺首选名登录位 → 镜像补齐
  7. relay 缓存 uid 与登录位不一致 → 只告警
所有动作写 data/selfheal_journal.jsonl，状态写 data/selfheal_state.json，日志 data/watchdog.log。

用法：
  pythonw D:\workmom\workmom_watchdog.py            # 常驻
  python  D:\workmom\workmom_watchdog.py --once     # 单次巡检（排障用）
  python  D:\workmom\workmom_watchdog.py --status   # 打印当前状态
"""
import os
import sys
import json
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

LOG_PATH = os.path.join(HERE, "data", "watchdog.log")
LOCK_PATH = os.path.join(HERE, "data", ".watchdog.lock")
# 2026-12-19：单实例锁文件被独占后连读都读不出来，外部判活改用这个明文 pid 文件。
PID_PATH = os.path.join(HERE, "data", "watchdog.pid")
STATE_PATH = os.path.join(HERE, "data", "selfheal_state.json")
TICK_SEC = 15.0
LOG_MAX = 5 * 1024 * 1024


def _log(msg):
    line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_MAX:
            bak = LOG_PATH + ".1"
            try:
                if os.path.exists(bak):
                    os.remove(bak)
                os.rename(LOG_PATH, bak)
            except Exception:
                pass
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    try:
        sys.stdout.write(line)
        sys.stdout.flush()
    except Exception:
        pass


def _acquire_lock():
    """单实例：Windows 上用 msvcrt 独占锁，进程死掉锁自动释放。"""
    try:
        import msvcrt
        f = open(LOCK_PATH, "a+")
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()))
        f.flush()
        return f
    except Exception as e:
        # 2026-12-19：锁被占是「已经有实例在跑」的正常情况，不是故障。
        # 原来一律记「Permission denied」，日志里每 5 分钟一条，看着像反复报错；
        # 改为一律读持锁进程 pid，如实记成「已有实例，本次退出」。
        other = 0
        try:
            with open(LOCK_PATH, encoding="utf-8", errors="replace") as g:
                t = (g.read() or "").strip()
            other = int(t) if t.isdigit() else 0
        except Exception:
            other = 0
        if other and other != os.getpid():
            _log("已有 watchdog 在跑（pid=%d），本进程正常退出" % other)
        else:
            _log("拿不到单实例锁：%s" % e)
        return None


def _keep_lock_pid(lock):
    """把持有者 pid 写进独立的 data/watchdog.pid（每轮自愈）。

    2026-12-19：原来外部（wm_watch / 面板）靠读 data/.watchdog.lock 里的内容来判断
    「watchdog 在不在」，可这个文件被 msvcrt 独占锁锁住之后，整个文件连读都读不出来
    （Windows 返回「正由另一进程使用」），于是永远读成 0 → 判「未运行」→
    每 5 分钟再拉一个实例起来抢锁、立刻退出，日志里一串 Permission denied。
    所以单实例锁只用来抢锁，不再兼职传状态；pid 单独落到 watchdog.pid。
    """
    try:
        if lock is None or getattr(lock, "closed", False):
            return
        want = str(os.getpid())
        try:
            with open(PID_PATH, encoding="utf-8", errors="replace") as f:
                if (f.read() or "").strip() == want:
                    return
        except Exception:
            pass
        tmp = PID_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(want)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, PID_PATH)
    except Exception:
        pass


def _load_peak_note():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _fmt(snap):
    lg = snap.get("login") or {}
    bk = snap.get("backup") or {}
    mk = snap.get("markers") or {}
    bits = [
        "登录位 uid=%s exp=%s" % ((lg.get("uid") or "-")[:8], lg.get("exp") or "-"),
        "备份存在=%s exp=%s" % (bk.get("exists"), bk.get("exp") or "-"),
        "客户端=%s%s" % ("在线" if snap.get("client_running") else "离线",
                        ("/" + str(snap.get("client_version"))) if snap.get("client_version") else ""),
        "冻结标记=%s" % ("有" if mk.get("logged_out") else "无"),
    ]
    return " | ".join(bits)


def once(verbose=True):
    import workmom_core as WM
    r = WM.selfheal_tick(deep=True, log_fn=_log)
    snap = r.get("snapshot") or {}
    if verbose:
        _log("巡检 %s：%s" % (r.get("verdict"), _fmt(snap)))
        for a in r.get("actions") or []:
            _log("   动作 %s" % json.dumps(a, ensure_ascii=False))
    return r


def status():
    import workmom_core as WM
    snap = WM.identity_snapshot(deep=True)
    print(json.dumps({"cfg": WM.selfheal_cfg(), "snapshot": snap,
                      "last_state": _load_peak_note()}, ensure_ascii=False, indent=2))


def main():
    args = [a.lower() for a in sys.argv[1:]]
    if "--status" in args:
        status()
        return 0
    if "--once" in args:
        once()
        return 0
    lock = _acquire_lock()
    if lock is None:
        return 2
    _log("=" * 70)
    _log("workmom_watchdog 启动 pid=%s tick=%ss" % (os.getpid(), TICK_SEC))
    _keep_lock_pid(lock)   # 立刻落 watchdog.pid，别让外部有 15 秒判活空窗
    try:
        import workmom_core as WM
        cfg = WM.selfheal_cfg()
        _log("开关：A(停自动切号)=%s B(代刷后回写)=%s C(掉线自愈)=%s 客户端在线阈值=%sh 离线代刷阈值=%sh"
             % (cfg.get("A"), cfg.get("B"), cfg.get("C"),
                cfg.get("client_min_ttl_h"), cfg.get("idle_refresh_min_ttl_h")))
    except Exception as e:
        _log("初始化失败：%s" % e)
        _log(traceback.format_exc())
        return 3
    last_state = {}
    quiet_ok = 0
    while True:
        _keep_lock_pid(lock)
        try:
            r = once(verbose=False)
            snap = r.get("snapshot") or {}
            verdict = r.get("verdict")
            acts = r.get("actions") or []
            # 只在有动作/状态翻转时刷日志，安静时 10 分钟报一次心跳，避免日志被刷爆
            if acts and acts != last_state.get("acts"):
                _log("巡检 %s：%s" % (verdict, _fmt(snap)))
                for a in acts:
                    _log("   动作 %s" % json.dumps(a, ensure_ascii=False))
            elif verdict != last_state.get("verdict"):
                _log("状态变化 → %s：%s" % (verdict, _fmt(snap)))
            else:
                quiet_ok += 1
                if quiet_ok >= 40:      # 40 * 15s = 10min
                    quiet_ok = 0
                    _log("心跳 %s：%s" % (verdict, _fmt(snap)))
            last_state = {"acts": acts, "verdict": verdict}
        except Exception as e:
            _log("巡检异常：%s: %s" % (type(e).__name__, str(e)[:200]))
            _log(traceback.format_exc()[:1500])
        time.sleep(TICK_SEC)


if __name__ == "__main__":
    sys.exit(main() or 0)
