#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wm_watch.py — workmom 幂等自愈体检器（0.8.23 新增）
====================================================

不是什么：它不是常驻守护进程。
  调研结论：本机场景最怕"守护进程自己成为新的故障点"——守护挂了没人管守护。
  所以这里刻意做成"一次性、跑完就退"的幂等体检器，由 Windows 计划任务
  （登录触发 + 每 5 分钟）或手动/开机脚本反复调用，跑一次只看一眼、缺什么补什么。

干什么（每一步都幂等）：
  1) 单实例锁：data/watch.lock，已有存活实例就直接退出，不叠加。
  2) 反代健康：探 http://127.0.0.1:<relay_port>/health，要求 app == "workmom"。
     - 活着 → 什么都不做（这是绝大多数情况）。
     - 端口空着 → 拉起 server.py。
     - 端口被别的程序占着（占位但不是 workmom）→ 不抢占，只记冲突并报警。
  3) 面板健康：用 Win32 枚举可见顶层窗口，标题含 "workmom" 即视为活着；
     没有则拉起 panel_html.py。
  4) 结果写 data/watch.json，并通过 /health 之外的独立状态文件留痕，便于排障。

用法：
  pythonw wm_watch.py                # 幂等体检 + 自愈（计划任务就用这个）
  python wm_watch.py --check         # 只体检，不启动任何东西，打印 JSON
  python wm_watch.py --ensure        # 同默认行为，显式写法
  python wm_watch.py --print-task    # 打印计划任务注册命令，不执行

边界（刻意不做的事）：
  - 不启动 / 重启客户端本体（那是切号链路的事，误拉会让 CDP 端口打架）。
  - 不动 config.json，不动硬闸 auth_write_disabled。
  - 不改任何登录位文件，不碰认证目录。
"""

import json
import os
import subprocess
import sys
import time
import traceback
import ctypes
from ctypes import wintypes

# 2026-12-19：本脚本由计划任务以 pythonw.exe 每 5 分钟调一次。pythonw 本身没有控制台，
# 它拉起的每个子进程（powershell / tasklist / taskkill）默认都会新建一个控制台窗口——
# 这就是「每次都有」一闪而过那个窗口。所有子进程统一带 CREATE_NO_WINDOW。
_CNF = 0x08000000 if os.name == "nt" else 0
WD_LOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", ".watchdog.lock")
# 2026-12-19：锁文件被 msvcrt 独占后整文件不可读（连 open 都 Permission denied），
# 判活改读 watchdog 自己每轮写的明文 pid 文件；WD_LOCK 只用于兜底日志。
WD_PID = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "watchdog.pid")

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
LOGS = os.path.join(BASE, "logs")
WATCH_LOCK = os.path.join(DATA, "watch.lock")
WATCH_STATE = os.path.join(DATA, "watch.json")
WATCH_LOG = os.path.join(LOGS, "watch.log")

DETACHED = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
# 2026-12-19：再叠加 CREATE_NO_WINDOW。DETACHED_PROCESS 只是「不继承父控制台」，
# 子进程若是控制台程序（python.exe / cmd / taskkill）在某些链路上仍会新建控制台窗口，
# 表现为一闪而过的蓝/黑窗口（用户反复反馈的「蓝色窗口」）。叠加后彻底静默。
DETACHED_NO_WIN = DETACHED | 0x08000000  # | CREATE_NO_WINDOW


# ---------------------------------------------------------------- 基础设施
def _ensure_dirs():
    for d in (DATA, LOGS):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass


def _emit(text):
    """安全输出。

    计划任务用 pythonw.exe 跑，sys.stdout 是 None，直接 print 会抛
    AttributeError 让进程以 exit 1 结束（副作用已完成，但 Last Result
    显示 1，看着就像守护失败）。没有控制台时改写到 data/watch_run.log。
    """
    try:
        if sys.stdout is not None:
            print(text)
            return
    except Exception:
        pass
    try:
        _ensure_dirs()
        with open(os.path.join(DATA, "watch_run.log"), "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
    except Exception:
        pass


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        _ensure_dirs()
        with open(WATCH_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line)
    except Exception:
        pass


def cfg():
    """直接读 config.json，不依赖 workmom_core（体检器要在 core 坏掉时也能跑）。"""
    p = os.path.join(BASE, "config.json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _num(v, d):
    try:
        return float(v)
    except Exception:
        return d


def _pid_alive(pid):
    if not pid or pid <= 0:
        return False
    PROCESS_QUERY_LIMITED = 0x1000
    k = ctypes.windll.kernel32
    h = k.OpenProcess(PROCESS_QUERY_LIMITED, False, int(pid))
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        if not k.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        k.CloseHandle(h)


# ---------------------------------------------------------------- 单实例锁
def acquire_lock():
    """返回 (ok, why)。ok=False 表示已有实例在跑，本次直接退出。"""
    _ensure_dirs()
    try:
        with open(WATCH_LOCK, "r", encoding="utf-8") as f:
            old = int((f.read() or "0").strip() or 0)
    except Exception:
        old = 0
    if old and old != os.getpid() and _pid_alive(old):
        return False, "已有体检实例在跑（pid=%d）" % old
    try:
        with open(WATCH_LOCK, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception as ex:
        return False, "写锁失败：%s" % ex

    # 超过 6 小时的僵尸锁顺手清掉（防止崩溃留下永久锁）
    try:
        if os.path.exists(WATCH_LOCK) and (time.time() - os.path.getmtime(WATCH_LOCK)) > 6 * 3600:
            with open(WATCH_LOCK, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
    except Exception:
        pass
    return True, "ok"


def release_lock():
    try:
        with open(WATCH_LOCK, "r", encoding="utf-8") as f:
            if int((f.read() or "0").strip() or 0) != os.getpid():
                return
    except Exception:
        return
    try:
        os.remove(WATCH_LOCK)
    except Exception:
        pass


# ---------------------------------------------------------------- 反代探活
def relay_port():
    try:
        return int(cfg().get("relay_port") or 18793)
    except Exception:
        return 18793


def probe_relay(timeout=3.0):
    """返回 dict(alive, app, why, raw)。

    注意：必须带合法的 Host（127.0.0.1:port），否则 0.8.23 的本地围栏会 403。
    """
    import urllib.request
    import urllib.error
    port = relay_port()
    url = "http://127.0.0.1:%d/health" % port
    req = urllib.request.Request(url, headers={"Host": "127.0.0.1:%d" % port})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
        try:
            j = json.loads(body)
        except Exception:
            return {"alive": False, "app": "", "why": "返回不是 JSON", "raw": body[:200]}
        app = str(j.get("app") or "")
        if app == "workmom":
            return {"alive": True, "app": app, "why": "", "uptime": int(j.get("uptime_sec") or 0),
                    "uid": j.get("uid"), "raw": ""}
        # 端口有人应答，但不是 workmom
        return {"alive": False, "app": app or "unknown", "why": "端口被非 workmom 程序占用",
                "raw": body[:200], "occupied": True}
    except urllib.error.HTTPError as e:
        if e.code == 403:
            return {"alive": False, "app": "", "why": "被本地围栏 403（Host/Origin 不符）",
                    "raw": ""}
        return {"alive": False, "app": "", "why": "HTTP %d" % e.code, "raw": ""}
    except Exception as ex:
        return {"alive": False, "app": "", "why": "%s" % ex, "raw": ""}


def port_open(port, timeout=0.6):
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 面板探活
def panels_alive():
    """枚举可见顶层窗口，标题含 workmom 即视为面板在跑（与 panel_html.py 的找窗逻辑同源）。"""
    titles = []
    user32 = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            t = buf.value or ""
            if "workmom" in t.lower():
                titles.append(t)
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(_cb, 0)
    except Exception:
        pass
    return titles


# ---------------------------------------------------------------- 窗口取证
# 2026-12-19：用户反馈「每次都有弹窗」，但没给截图、也没说是哪个程序弹的。
# 与其猜，不如每 5 分钟把当时所有可见窗口标题 + 进程名存一份，
# 再把「这轮新冒出来的、标题像告警的窗口」写进日志。下次再弹就有据可查。
_WIN_SNAP = os.path.join(DATA, "windows_snapshot.json")
_WIN_LAST = os.path.join(DATA, "windows_last.json")
_ALERT_WORDS = ("错误", "失败", "异常", "警告", "提示", "授权", "登录", "掉线", "重连",
                "过期", "冲突", "占用", "error", "fail", "warning", "alert",
                "login", "sign in", "expired", "denied")


def _exe_of(pid):
    """按 pid 拿进程名（不引第三方库，直接用 kernel32）。"""
    try:
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            n = wintypes.DWORD(1024)
            if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return ""
            return os.path.basename(buf.value or "")
        finally:
            k32.CloseHandle(h)
    except Exception:
        return ""


def _snapshot_windows():
    """落盘当前可见窗口，并报出这轮新出现的告警类窗口。"""
    rows = []
    user32 = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            t = (buf.value or "").strip()
            if not t:
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            rows.append({"title": t[:160], "pid": int(pid.value), "exe": _exe_of(pid.value)})
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(_cb, 0)
    except Exception:
        pass

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    titles = {r["title"] for r in rows}
    try:
        prev = json.load(open(_WIN_LAST, encoding="utf-8"))
        prev_titles = set(prev.get("titles") or [])
    except Exception:
        prev_titles = set()

    fresh = [r for r in rows if r["title"] not in prev_titles]
    alerts = [r for r in fresh
              if any(w in r["title"].lower() for w in (x.lower() for x in _ALERT_WORDS))]
    for r in alerts:
        log("可疑弹窗窗口：%s | %s | pid=%s" % (r["exe"] or "?", r["title"], r["pid"]))

    try:
        os.makedirs(DATA, exist_ok=True)
        hist = []
        try:
            hist = json.load(open(_WIN_SNAP, encoding="utf-8"))
            if not isinstance(hist, list):
                hist = []
        except Exception:
            hist = []
        hist.append({"ts": now, "total": len(rows),
                     "new": [r["title"] for r in fresh][:60],
                     "alerts": alerts[:20],
                     "windows": rows[:200]})
        hist = hist[-30:]
        tmp = _WIN_SNAP + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _WIN_SNAP)
        tmp2 = _WIN_LAST + ".tmp"
        with open(tmp2, "w", encoding="utf-8") as f:
            json.dump({"ts": now, "titles": sorted(titles)[:300]}, f, ensure_ascii=False)
        os.replace(tmp2, _WIN_LAST)
    except Exception:
        pass

    return {"total": len(rows), "new": len(fresh),
            "alerts": [{"exe": r["exe"], "title": r["title"]} for r in alerts][:10]}


# ---------------------------------------------------------------- 拉起进程
# 0.8.25：挑解释器不能只看「同目录有没有 pythonw.exe」。
# 自愈重启出来的 server 如果跑在缺 cryptography/requests 的解释器上，反代照样转发，
# 但切号体检会把活号稳定假判成 401 死号 —— 等于「自愈」自愈回了残废态。
# 所以优先挑真正装了依赖的解释器，一个都没有才退回老逻辑。
_PICK_CACHE = {}
_PICK_DEPS = ("cryptography", "requests")


def _has_deps(exe):
    cache = _PICK_CACHE.setdefault("deps", {})
    key = os.path.normcase(os.path.abspath(exe)) if exe else ""
    if key and key in cache:
        return cache[key]
    try:
        p = subprocess.run([exe, "-c", "import " + ",".join(_PICK_DEPS)],
                           timeout=15, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)
        ok = p.returncode == 0
    except Exception:
        ok = False
    if key:
        cache[key] = ok
    return ok


def _discover_python_dirs():
    """0.8.26：动态发现本机 Python 安装目录，去掉硬编码用户路径。

    老代码写死了 C:\\Users\\Admin\\AppData\\Local\\Programs\\Python\\Python311，
    换台机器（别人下载、或用户名不是 Admin）这条就永远命中不了，
    自愈只能靠「同目录凑合」，等于自愈能力降级。改成按以下顺序扫描：
      1) 当前解释器所在目录（必有）
      2) WORKMOM_PYTHON 指向的解释器所在目录
      3) PATH 里的 python.exe / pythonw.exe
      4) %LOCALAPPDATA%\\Programs\\Python\\Python3*、%ProgramFiles%\\Python3*
      5) py launcher 自报的解释器（py -0p）
    """
    import glob
    import shutil as _shutil

    dirs = []

    def _add(d):
        if d and os.path.isdir(d):
            dirs.append(d)

    try:
        if sys.executable:
            _add(os.path.dirname(os.path.abspath(sys.executable)))
    except Exception:
        pass

    env_py = os.environ.get("WORKMOM_PYTHON")
    if env_py:
        try:
            _add(os.path.dirname(os.path.abspath(env_py)))
        except Exception:
            pass

    for name in ("python.exe", "pythonw.exe"):
        try:
            p = _shutil.which(name)
            if p:
                _add(os.path.dirname(os.path.abspath(p)))
        except Exception:
            pass

    roots = []
    la = os.environ.get("LOCALAPPDATA")
    if la:
        roots.append(os.path.join(la, "Programs", "Python"))
        roots.append(os.path.join(la, "Python"))
    for ev in ("ProgramFiles", "ProgramFiles(x86)"):
        v = os.environ.get(ev)
        if v:
            roots.append(v)
    sd = os.environ.get("SystemDrive") or "C:"
    roots.append(sd + os.sep)
    for root in roots:
        try:
            for d in glob.glob(os.path.join(root, "Python3*")):
                _add(d)
        except Exception:
            pass

    try:
        p = subprocess.run(["py", "-0p"], timeout=8, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=0x08000000)
        txt = (p.stdout or b"").decode("utf-8", "replace")
        for line in txt.splitlines():
            line = line.strip().strip("*").strip()
            if line.lower().endswith(".exe") and os.path.exists(line):
                _add(os.path.dirname(os.path.abspath(line)))
    except Exception:
        pass

    seen, uniq = set(), []
    for d in dirs:
        k = os.path.normcase(os.path.abspath(d))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(d)
    return uniq


def _pick_candidates():
    cur = sys.executable or ""
    cur_dir = os.path.dirname(cur)
    # 2026-12-19 修正：老逻辑按「当前进程是不是 pythonw」决定优先序，若当前是 python.exe
    # 就把 python.exe 排在前面。结果自愈拉起 server.py / panel_html.py 时优先拿到
    # python.exe（控制台程序），一旦调用链没带 CREATE_NO_WINDOW 就会闪出一个
    # 蓝/黑控制台窗口。无窗口化是与父进程形态无关的硬需求，故永远优先 pythonw.exe。
    pair = ["pythonw.exe", "python.exe"]
    out = []
    env_py = os.environ.get("WORKMOM_PYTHON")
    if env_py:
        out.append(env_py)
    for base in [cur_dir] + _discover_python_dirs():
        if base:
            out += [os.path.join(base, n) for n in pair]
    out.append(cur)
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


def _pythonw():
    if "exe" in _PICK_CACHE:
        return _PICK_CACHE["exe"]
    fallback = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(fallback):
        fallback = sys.executable
    chosen = None
    for exe in _pick_candidates():
        if os.path.exists(exe) and _has_deps(exe):
            chosen = exe
            break
    _PICK_CACHE["exe"] = chosen or fallback
    return _PICK_CACHE["exe"]


def spawn(script):
    """以无控制台方式拉起脚本，立即返回 pid。"""
    path = os.path.join(BASE, script)
    if not os.path.exists(path):
        return None, "脚本不存在：%s" % path
    try:
        p = subprocess.Popen([_pythonw(), path], cwd=BASE,
                             creationflags=DETACHED_NO_WIN,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             close_fds=True)
        return p.pid, ""
    except Exception as ex:
        return None, "%s" % ex


def _lock_pid():
    """watchdog 自己每轮写下的 pid（读不到返回 0）。

    先读 data/watchdog.pid（明文、可读），读不到再退回老的单实例锁文件；
    锁文件被独占锁锁住时读它必然失败，所以它只算兜底。
    """
    for p in (WD_PID, WD_LOCK):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                t = (f.read() or "").strip()
            if t.isdigit():
                return int(t)
        except Exception:
            continue
    return 0


def _pid_alive_light(pid):
    """轻量判活：tasklist 单 pid 查询，比全表扫 Win32_Process 快一个量级。"""
    if not pid:
        return False
    try:
        p = subprocess.run(["tasklist", "/FI", "PID eq %d" % int(pid), "/NH"],
                           capture_output=True, text=True, timeout=8,
                           stdin=subprocess.DEVNULL, creationflags=_CNF)
        return str(int(pid)) in (p.stdout or "")
    except Exception:
        return False


def _watchdog_pid():
    """返回正在跑的 workmom_watchdog.py 的 pid，没有则 0。

    2026-12-19 改：先走锁文件快路。watchdog 一起来就把自己的 pid 写进
    data/.watchdog.lock，读一行就知道它在不在，不用起 PowerShell 全表扫。
    原实现每 5 分钟扫一次 Win32_Process：一是慢、二是 pythonw 下拉子进程会闪窗口、
    三是扫不到就 spawn 新的，新的抢不到锁退出，日志里攒一串 Permission denied。
    锁文件 pid 活着 → 直接认定在跑；只有锁文件缺/pid 已死，才用 PowerShell 兜底。
    """
    pid = _lock_pid()
    if pid and _pid_alive_light(pid):
        return pid
    try:
        # 2026-12-19 修：原来只匹配 Name='pythonw.exe'，可实测常驻的那个 watchdog
        # 是被 guard/dashboard 用 python.exe 拉起来的（sys.executable 就是 python.exe），
        # 结果每轮都判「未运行」→ 每 5 分钟 spawn 一个 pythonw 新实例 → 抢锁失败退出 →
        # 日志里一串 Permission denied。两个进程名都要认。
        cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
               "(Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' or Name='python.exe'\" | "
               "Where-Object { $_.CommandLine -match 'workmom_watchdog' } | "
               "Select-Object -First 1).ProcessId"]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=25,
                           stdin=subprocess.DEVNULL, creationflags=_CNF)
        t = (p.stdout or "").strip()
        return int(t) if t.isdigit() else 0
    except Exception:
        return 0


# ---------------------------------------------------------------- 主流程
def ensure(dry=False):
    out = {"at": int(time.time()), "at_text": time.strftime("%Y-%m-%d %H:%M:%S"),
           "actions": [], "ok": True, "relay": {}, "panel": {}, "errors": []}
    port = relay_port()

    # --- 反代 ---
    r = probe_relay()
    out["relay"] = r
    if r.get("alive"):
        out["actions"].append("relay: 健康（uptime %ds）" % int(r.get("uptime") or 0))
    elif r.get("occupied"):
        out["ok"] = False
        msg = "relay: 端口 %d 被非 workmom 程序占用，不抢占" % port
        out["actions"].append(msg)
        out["errors"].append(msg)
        log(msg)
    elif port_open(port):
        # 端口开但探活不通：可能是正在启动中，先等一轮再判
        time.sleep(2.0)
        r2 = probe_relay()
        out["relay"] = r2
        if r2.get("alive"):
            out["actions"].append("relay: 启动中，已就绪")
        else:
            # 有监听但不应答 /health，视为半死，重启
            if dry:
                out["actions"].append("relay: 端口 %d 无应答，dry-run 不重启" % port)
            else:
                out["actions"].append("relay: 端口 %d 无应答，重启 server.py" % port)
                pid, err = spawn("server.py")
                if pid:
                    out["actions"].append("relay: 已拉起 pid=%d" % pid)
                    log("拉起 server.py pid=%d" % pid)
                else:
                    out["ok"] = False
                    out["errors"].append("relay 拉起失败：%s" % err)
                time.sleep(3.0)
                r3 = probe_relay()
                out["relay"] = r3
                if not r3.get("alive"):
                    out["ok"] = False
                    out["errors"].append("relay 拉起后仍不通：%s" % (r3.get("why") or ""))
    else:
        if dry:
            out["actions"].append("relay: 端口 %d 空着，dry-run 不启动" % port)
        else:
            out["actions"].append("relay: 端口 %d 空着，拉起 server.py" % port)
            pid, err = spawn("server.py")
            if pid:
                out["actions"].append("relay: 已拉起 pid=%d" % pid)
                log("拉起 server.py pid=%d" % pid)
            else:
                out["ok"] = False
                out["errors"].append("relay 拉起失败：%s" % err)
            time.sleep(3.0)
            r4 = probe_relay()
            out["relay"] = r4
            if not r4.get("alive"):
                out["ok"] = False
                out["errors"].append("relay 拉起后仍不通：%s" % (r4.get("why") or ""))

    # --- 面板 ---
    titles = panels_alive()
    out["panel"] = {"alive": bool(titles), "titles": titles[:5]}
    if titles:
        out["actions"].append("panel: 健康（%s）" % titles[0][:40])
    else:
        if dry:
            out["actions"].append("panel: 没有 workmom 窗口，dry-run 不启动")
        else:
            out["actions"].append("panel: 没有 workmom 窗口，拉起 panel_html.py")
            pid, err = spawn("panel_html.py")
            if pid:
                out["actions"].append("panel: 已拉起 pid=%d" % pid)
                log("拉起 panel_html.py pid=%d" % pid)
            else:
                out["ok"] = False
                out["errors"].append("panel 拉起失败：%s" % err)
            time.sleep(4.0)
            t2 = panels_alive()
            out["panel"] = {"alive": bool(t2), "titles": t2[:5]}
            if not t2:
                out["ok"] = False
                out["errors"].append("panel 拉起后仍无窗口")

    out["relay_port"] = port
    # --- 自愈看门狗（2026-12-19 加）：它自己带单实例锁，重复拉起会立刻退出，
    # 所以这里"见到没有就拉、见到有就跳过"，作为被手动杀掉后的兜底复建通道。
    try:
        wd = _watchdog_pid()
        if wd:
            out["actions"].append("watchdog: 运行中 pid=%d" % wd)
        elif dry:
            out["actions"].append("watchdog: 未运行，dry-run 不拉起")
        else:
            pid, err = spawn("workmom_watchdog.py")
            if pid:
                out["actions"].append("watchdog: 已拉起 pid=%d" % pid)
            else:
                msg = "watchdog 拉起失败：%s" % err
                out["ok"] = False; out["errors"].append(msg); log(msg)
    except Exception as ex:
        msg = "watchdog 检查异常：%s" % ex
        out["errors"].append(msg); log(msg)
    # 2026-12-19：把当前所有可见顶层窗口落盘，并标出「这轮新冒出来的告警类窗口」。
    # 用户反馈「弹窗每次都有」但没说是什么框，靠这个留证：下回再弹，直接看
    # data/windows_snapshot.json 里哪一轮多出了哪个标题，就能定位是谁弹的。
    try:
        out["windows"] = _snapshot_windows()
    except Exception as ex:
        out["windows"] = {"error": str(ex)[:200]}
    try:
        _ensure_dirs()
        tmp = WATCH_STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        os.replace(tmp, WATCH_STATE)
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- 计划任务注册
# 0.8.26：把「注册」做成脚本自己的能力，别人下载后一条命令就得到同等自愈水平。
# 老版本 --print-task 打的两条命令用的是同一个任务名 workmom-watch，
# 照着建第二条会把第一条覆盖掉 —— 实际只剩登录触发，每 5 分钟那条没了。
# 所以拆成两个任务名，并且全部走 --install 统一创建。
TASK_5M = "workmom-watch-5m"
TASK_LOGON = "workmom-watch-onlogon"


def _task_names():
    """任务名。同一台机器装多份 workmom 时用 WORKMOM_TASK_SUFFIX 区分。"""
    suf = (os.environ.get("WORKMOM_TASK_SUFFIX") or "").strip()
    if not suf:
        return TASK_5M, TASK_LOGON
    return "%s-%s" % (TASK_5M, suf), "%s-%s" % (TASK_LOGON, suf)


def _task_exe():
    """计划任务用的解释器：必须是 pythonw.exe，否则每 5 分钟闪一次黑框。

    _pythonw() 只保证「挑到装了依赖的解释器」，它可能返回 python.exe
    （当前解释器就是 python.exe 时），注册进计划任务就成了定时弹窗。
    这里在同一安装目录内换成语义等价的无控制台版本。
    """
    picked = _pythonw()
    try:
        d = os.path.dirname(picked)
        pw = os.path.join(d, "pythonw.exe")
        if os.path.exists(pw):
            return pw
    except Exception:
        pass
    return picked


def _task_command():
    """计划任务要执行的命令行：解释器 + 绝对脚本路径，两边都带引号。"""
    exe = _task_exe()
    script = os.path.abspath(os.path.join(BASE, "wm_watch.py"))
    return '"%s" "%s"' % (exe, script)


PYW_TXT = os.path.join(BASE, "pythonw.txt")


def _write_pythonw_txt(preferred=None):
    """把选中的解释器写进 pythonw.txt，让所有 .vbs 启动器第一顺位命中。

    为什么必须写盘：run_relay / run_panel / start_all 等 vbs 的 ResolvePy()
    第一顺位读的就是 pythonw.txt。别人把项目打包下到别的盘或别的用户名下，
    这个文件若还留着原作者的绝对路径（例如 C:\\Users\\Admin\\...），
    在对方机器上就是个死路径，只能退回扫 PATH —— 而 python.org 安装器
    默认不勾 Add to PATH，于是「装完 Python 却起不来」。

    返回 (是否写入, 生效路径)。already-valid 时返回 (False, 旧值)，保持幂等，
    也不覆盖用户手动指定的有效解释器。
    """
    exe = preferred or _task_exe()
    target = exe
    try:
        d = os.path.dirname(exe)
        for cand in ("pythonw.exe", "Pythonw.exe"):
            p = os.path.join(d, cand)
            if os.path.exists(p):
                target = p
                break
    except Exception:
        pass

    old = ""
    try:
        if os.path.exists(PYW_TXT):
            with open(PYW_TXT, "r", encoding="utf-8", errors="replace") as f:
                old = (f.readline() or "").strip()
    except Exception:
        old = ""
    if old and os.path.exists(old):
        return False, old
    try:
        with open(PYW_TXT, "w", encoding="utf-8", newline="\r\n") as f:
            f.write(target)
    except Exception as ex:
        log("pythonw.txt 写入失败：%s" % ex)
        return False, old
    return True, target


def _decode(b):
    if isinstance(b, str):
        return b
    for enc in ("mbcs", "gbk", "utf-8"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return (b or b"").decode("utf-8", "replace")


def _sch(args, timeout=40):
    """跑 schtasks，返回 (rc, 输出文本)。参数走列表，不拼 shell 字符串。"""
    try:
        p = subprocess.run(["schtasks"] + args, timeout=timeout,
                           stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=0x08000000)
        return p.returncode, _decode(p.stdout)
    except Exception as ex:
        return -1, "%s" % ex


def task_status():
    t5, tl = _task_names()
    out = {"ok": True, "base": BASE, "python": _pythonw(), "tasks": []}
    for name in (t5, tl):
        rc, txt = _sch(["/Query", "/TN", name, "/FO", "LIST"])
        out["tasks"].append({
            "name": name,
            "registered": rc == 0,
            "detail": (txt or "").strip()[:800] if rc == 0 else "",
        })
    registered = [t for t in out["tasks"] if t["registered"]]
    out["registered_count"] = len(registered)
    out["full"] = len(registered) == 2
    return out


def install(run_verify=True):
    """幂等注册两个计划任务：每 5 分钟 + 登录/开机。装完顺手体检一次。"""
    out = {"ok": True, "base": BASE, "python": "", "actions": [], "errors": [],
           "tasks": [], "deps_ok": None, "verify": None}

    # --- 前置自检：这些条件不满足，别人机器上装了也是白装 ---
    if os.name != "nt":
        out["ok"] = False
        out["errors"].append("计划任务注册只支持 Windows（当前 os.name=%s）" % os.name)
        return out
    if sys.version_info < (3, 8):
        out["ok"] = False
        out["errors"].append("Python 版本过低（%s），需要 3.8+；wm_watch.py 只用标准库，"
                             "但语法按 3.8 写" % (sys.version.split()[0]))
        return out
    script = os.path.join(BASE, "wm_watch.py")
    if not os.path.exists(script):
        out["ok"] = False
        out["errors"].append("找不到自身脚本：%s" % script)
        return out

    exe = _task_exe()
    out["python"] = exe
    if not exe or not os.path.exists(exe):
        out["ok"] = False
        out["errors"].append("挑不出可用解释器：%r" % exe)
        return out
    out["deps_ok"] = _has_deps(exe)
    out["actions"].append("解释器：%s" % exe)
    out["actions"].append(
        "依赖（cryptography/requests）：%s" % ("齐" if out["deps_ok"] else
                                    "缺，将由 server.py 解释器自举交棒到健康 Python"))

    # 顺手校正 pythonw.txt（0.8.26）：各 vbs 启动器第一顺位读它，别人下载后
    # 这一行不校正，就会出现「守护注册好了，双击图标却起不来」的半残状态。
    try:
        wrote, pwpath = _write_pythonw_txt(exe)
        out["pythonw_txt"] = {"path": pwpath, "written": wrote}
        out["actions"].append(
            ("pythonw.txt 已校正为：%s" if wrote else "pythonw.txt 已可用：%s") % pwpath)
    except Exception as ex:
        out["actions"].append("pythonw.txt 校正跳过：%s" % ex)

    # 守护能跑 ≠ workmom 能用。这些只提示不阻断，避免「别人装的路径深一点就装不上」。
    if not os.path.exists(os.path.join(BASE, "config.json")):
        out["actions"].append("提示：没有 config.json，守护会拉起 server 但账号/端口用默认值")
    if not os.path.exists(os.path.join(BASE, "server.py")):
        out["actions"].append("提示：同目录没 server.py，本脚本只能跑体检不能自愈")
    try:
        probe = os.path.join(DATA, ".w.tmp")
        _ensure_dirs()
        with open(probe, "w", encoding="utf-8") as f:
            f.write("1")
        os.remove(probe)
    except Exception as ex:
        out["ok"] = False
        out["errors"].append("data/ 目录不可写，自愈无法落地（锁和状态都写这）：%s" % ex)
        return out

    tr = _task_command()
    out["task_command"] = tr
    t5, tl = _task_names()
    plan = [
        (t5, ["/Create", "/TN", t5, "/SC", "MINUTE", "/MO", "5", "/TR", tr, "/F"]),
        (tl, ["/Create", "/TN", tl, "/SC", "ONLOGON", "/TR", tr, "/F"]),
    ]
    for name, args in plan:
        # 0.8.26：优先以最高权限注册。
        # 原因不是「提权更爽」，而是过滤令牌（非提升）下遇到过实测故障：
        # 本机 Python\Lib 下 12 个子目录（含 encodings）的 ACL 继承被破坏，
        # 只剩 BUILTIN\Administrators 显式 ACE。非提升令牌里 Administrators
        # 是 deny-only，于是 python 连 stdlib 都 import 不了，进程静默
        # exit 1，schtasks 的 Last Result 只显示 1，看不出任何原因。
        # 拿不到 HIGHEST（非管理员账户）就自动回退普通权限，不影响别人用。
        rc, txt = _sch(args + ["/RL", "HIGHEST"])
        level = "HIGHEST"
        if rc != 0:
            rc2, txt2 = _sch(args)
            if rc2 == 0:
                rc, level = rc2, "LIMITED"
                txt = (txt2 or "") + "（HIGHEST 不可用，已回退普通权限）"
        ok = (rc == 0)
        out["tasks"].append({"name": name, "ok": ok, "rc": rc,
                             "level": level, "msg": (txt or "").strip()[:300]})
        if ok:
            out["actions"].append("已注册 %s（%s）" % (name, level))
        else:
            out["ok"] = False
            out["errors"].append("%s 注册失败（rc=%s）：%s" % (name, rc, (txt or "").strip()[:200]))

    if not out["ok"]:
        blob = " ".join(out["errors"]).lower()
        if ("拒绝访问" in blob) or ("access is denied" in blob) or ("permission" in blob):
            out["errors"].append("提示：schtasks 被拒绝，用管理员身份的终端重跑 --install")

    # --- 回读校验：写进去了不算，查得到才算 ---
    st = task_status()
    out["status"] = st
    if not st.get("full"):
        out["ok"] = False
        missing = [t["name"] for t in st.get("tasks", []) if not t["registered"]]
        if missing:
            out["errors"].append("注册后查询不到：%s" % ", ".join(missing))

    # --- 立刻真跑一次，证明注册用的解释器真能干活 ---
    if run_verify and out["ok"]:
        ok, why = acquire_lock()
        if not ok:
            out["verify"] = {"skipped": why}
            out["actions"].append("体检：跳过（%s）" % why)
        else:
            try:
                out["verify"] = ensure(dry=False)
            finally:
                release_lock()
            if not out["verify"].get("ok"):
                out["ok"] = False
                out["errors"] += ["体检未通过：%s" % e for e in out["verify"].get("errors") or []]
            else:
                out["actions"].append("体检：通过")
    return out


def uninstall():
    out = {"ok": True, "actions": [], "errors": [], "tasks": []}
    for name in _task_names():
        rc, txt = _sch(["/Delete", "/TN", name, "/F"])
        blob = (txt or "").lower()
        gone = ("找不到" in blob) or ("cannot find" in blob) or ("does not exist" in blob)
        out["tasks"].append({"name": name, "removed": rc == 0, "already_absent": gone,
                             "msg": (txt or "").strip()[:200]})
        if rc == 0:
            out["actions"].append("已删除 %s" % name)
        elif gone:
            out["actions"].append("%s 本来就没注册" % name)
        else:
            out["ok"] = False
            out["errors"].append("%s 删除失败（rc=%s）：%s" % (name, rc, (txt or "").strip()[:200]))
    return out


def main(argv):
    args = [a.lower() for a in argv[1:]]
    dry = "--check" in args

    if "--print-task" in args:
        tr = _task_command()
        t5, tl = _task_names()
        _emit("```")
        _emit("# 每 5 分钟幂等体检")
        _emit('schtasks /Create /TN "%s" /SC MINUTE /MO 5 /TR "%s" /F' % (t5, tr.replace('"', '\\"')))
        _emit("")
        _emit("# 登录/开机即跑一次（两条都要，任务名不能相同，否则后建覆盖前者）")
        _emit('schtasks /Create /TN "%s" /SC ONLOGON /TR "%s" /F' % (tl, tr.replace('"', '\\"')))
        _emit("")
        _emit("# 或者一条命令搞定（推荐，自带自检+回读校验+立即体检）")
        _emit('"%s" "%s" --install' % (_task_exe(), os.path.abspath(__file__)))
        _emit("```")
        return 0

    if "--install" in args:
        out = install(run_verify=("--no-verify" not in args))
        _emit(json.dumps(out, ensure_ascii=False, indent=1))
        return 0 if out.get("ok") else 1

    if "--uninstall" in args:
        out = uninstall()
        _emit(json.dumps(out, ensure_ascii=False, indent=1))
        return 0 if out.get("ok") else 1

    if "--status" in args or "--task-status" in args:
        out = task_status()
        _emit(json.dumps(out, ensure_ascii=False, indent=1))
        return 0

    ok, why = acquire_lock()
    if not ok:
        if dry:
            _emit(json.dumps({"ok": True, "skipped": why}, ensure_ascii=False))
            return 0
        log("跳过：%s" % why)
        return 0
    try:
        out = ensure(dry=dry)
        # 日志治理：随每 5 分钟体检一起跑，超限即切割+压缩+按代数淘汰
        try:
            import wm_logctl
            if dry:
                wm_logctl.DRY = True
                wm_logctl.VERBOSE = False
                _rep = wm_logctl.run()
            else:
                _rep = wm_logctl.auto()
            if _rep:
                out["logctl"] = {
                    "rotated": _rep.get("rotated", []),
                    "freed_bytes": _rep.get("freed_bytes", 0),
                    "snapshots_removed": _rep.get("snapshots_removed", 0),
                }
        except Exception as _e:
            out["logctl_error"] = str(_e)[:200]
    finally:
        release_lock()
    _emit(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    try:
        rc = main(sys.argv)
    except SystemExit:
        raise
    except BaseException:
        log("崩溃：\n" + traceback.format_exc())
        _emit(traceback.format_exc())
        rc = 1
    sys.exit(rc)
