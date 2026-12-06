#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""workmom 只读体检：一条命令看清版本 / 进程 / 接口 / 缓存新鲜度 / 磁盘。

全程只读，不发写请求、不切号、不探测模型、不烧 token。任何时候都能安全跑。

用法：
    python tools/health_check.py            # 完整报告
    python tools/health_check.py --quiet    # 只看结论行

退出码：0 = 没有 FAIL；1 = 有 FAIL（WARN 不算失败）
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
LOGS = os.path.join(ROOT, "logs")

OK, WARN, FAIL = "OK", "WARN", "FAIL"
RESULTS = []


def add(name, level, detail):
    RESULTS.append((name, level, detail))


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def _cfg():
    return _read_json(os.path.join(ROOT, "config.json"), {}) or {}


def _human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f%s" % (n, unit)
        n /= 1024.0
    return "%.1fTB" % n


def _dir_size(path):
    total = 0
    for base, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(base, fn))
            except OSError:
                pass
    return total


def _age(path):
    """返回 (存在, 距今秒数, 大小)"""
    if not os.path.exists(path):
        return False, -1, 0
    st = os.stat(path)
    return True, time.time() - st.st_mtime, st.st_size


# ---------- 各项检查 ----------

def check_version():
    """panel_html.VERSION 与 web/index.html 三处版本号是否对齐"""
    py_ver = None
    try:
        with open(os.path.join(ROOT, "panel_html.py"), "r", encoding="utf-8-sig") as f:
            m = re.search(r'^VERSION\s*=\s*"([^"]+)"', f.read(), re.M)
            py_ver = m.group(1) if m else None
    except OSError:
        pass
    html = os.path.join(ROOT, "web", "index.html")
    stamps = []
    try:
        with open(html, "r", encoding="utf-8-sig") as f:
            stamps = re.findall(r"\?v=([\d.]+)", f.read()) + re.findall(
                r'id="app-ver">([\d.]+)<', f.read()
            )
    except OSError:
        pass
    if not py_ver:
        add("版本", FAIL, "panel_html.py 里找不到 VERSION")
        return
    bad = [s for s in stamps if s != py_ver]
    if bad:
        add("版本", WARN, "后端 %s，前端戳不一致 %s（WebView2 会跑旧 JS）" % (py_ver, bad))
    else:
        add("版本", OK, "后端与前端戳一致 %s" % py_ver)


def check_processes():
    """查三个核心进程是否在跑（按命令行匹配，wmic 比 CIM 稳，不吃 PowerShell 进度流污染）"""
    want = {"server.py": "server", "workmom_guard.py": "guard", "panel_html.py": "panel"}
    found = {}
    out = ""
    # wmic 首次调用常因 WMI provider 冷启动返回空，重试到拿到表头为止
    for attempt in range(3):
        try:
            raw = subprocess.run(
                ["wmic", "process", "where", "name like '%python%'",
                 "get", "commandline,processid", "/format:csv"],
                capture_output=True, timeout=40,
            ).stdout
            out = raw.decode("gbk", "replace")
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                add("进程", WARN, "查询失败：%s" % exc)
                return
        if "ProcessId" in out:
            break
        time.sleep(0.4)
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("Node,"):
            continue
        m = re.match(r"^[^,]*,(\".*\"|[^,]*),(\d+)$", line)
        if not m:
            continue
        cmd, pid = m.group(1), m.group(2)
        # 只认 workmom 目录下那份，避免把别的项目同名 server.py 算进来
        if "workmom" not in cmd.lower():
            continue
        for script, label in want.items():
            if script in cmd and label not in found:
                found[label] = pid
    missing = [v for k, v in want.items() if v not in found]
    detail = "、".join("%s PID %s" % (v, found[v]) for v in want.values() if v in found)
    if missing:
        add("进程", FAIL, "缺 %s；在跑：%s" % ("/".join(missing), detail or "无"))
    else:
        add("进程", OK, detail)


def _get(path, timeout=5):
    url = "http://127.0.0.1:%s%s" % (_cfg().get("relay_port", 18793), path)
    req = urllib.request.Request(url, headers={"User-Agent": "workmom-health"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def check_health():
    try:
        d = _get("/health")
    except Exception as exc:  # noqa: BLE001
        add("/health", FAIL, "请求失败：%s" % exc)
        return
    status = d.get("status")
    cdp = d.get("cdp")
    if status == "ok" and cdp == "ok":
        add("/health", OK, "status=ok cdp=ok")
    else:
        add("/health", WARN, "status=%s cdp=%s" % (status, cdp))


def check_relay_state():
    try:
        d = _get("/relay_state")
    except Exception as exc:  # noqa: BLE001
        add("/relay_state", FAIL, "请求失败：%s" % exc)
        return
    uid = d.get("uid") or ""
    model = d.get("model") or ""
    quotas = d.get("quotas") or {}
    mh = d.get("model_health") or {}
    alive = sum(1 for v in mh.values() if isinstance(v, dict) and v.get("ok"))
    add("当前号", OK, "%s… / %s" % (uid[:8], model) if uid else "无 uid")
    if quotas:
        add("额度字段", OK, "quotas 有 %d 条" % len(quotas))
    else:
        # 不判 FAIL：0.8.11 起已由余额缓存兜底，这里只记录上游确实不回传了
        add("额度字段", WARN, "quotas 为空（上游不回传，已走余额缓存兜底）")
    if mh:
        cur_alive = mh.get("current_alive")
        dead = mh.get("known_dead") or []
        age_txt = ""
        checked = mh.get("checked_at")
        try:
            if checked:
                age_txt = "，%.0f 分钟前体检" % ((time.time() - float(checked)) / 60.0)
        except (TypeError, ValueError):
            pass
        add(
            "模型健康",
            OK if cur_alive else FAIL,
            "当前 %s %s，已知死 %d 个%s" % (
                mh.get("current") or "?",
                "活着" if cur_alive else "不可用",
                len(dead),
                age_txt,
            ),
        )


def check_credit_cache():
    path = os.path.join(DATA, "credit-live-cache.json")
    exists, age, size = _age(path)
    if not exists:
        add("余额缓存", FAIL, "data/credit-live-cache.json 不存在")
        return
    d = _read_json(path, {}) or {}
    try:
        cur_uid = _get("/relay_state").get("uid")
    except Exception:  # noqa: BLE001
        cur_uid = None
    has_cur = bool(cur_uid and cur_uid in d)
    age_txt = "%.0f 秒前" % age if age < 120 else "%.1f 分钟前" % (age / 60)
    if age > 3600:
        add("余额缓存", WARN, "%d 个号，最后更新 %.1f 小时前（面板没在刷？）" % (len(d), age / 3600))
    elif not has_cur:
        add("余额缓存", WARN, "%d 个号，但当前号不在里面（额度兜底会失效）" % len(d))
    else:
        add("余额缓存", OK, "%d 个号，%s，含当前号" % (len(d), age_txt))


def check_ledger():
    root_ledger = os.path.join(ROOT, "rate_limit_ledger.json")
    orphan = os.path.join(DATA, "rate_limit_ledger.json")
    exists, age, size = _age(root_ledger)
    if not exists:
        add("限流账本", WARN, "根目录 rate_limit_ledger.json 不存在")
    else:
        add("限流账本", OK, "%s，%s前更新" % (_human(size), "%.0f 分钟" % (age / 60)))
    if os.path.exists(orphan):
        add("孤儿账本", WARN, "data/rate_limit_ledger.json 又出现了（应只有根目录那份）")


def check_git():
    try:
        log = subprocess.run(
            ["git", "log", "-1", "--format=%h %s"], cwd=ROOT,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        head = (log.stdout or "").strip()
        diff = subprocess.run(
            ["git", "diff", "--stat"], cwd=ROOT,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        dirty = bool((diff.stdout or "").strip())
        add("git", WARN if dirty else OK, ("有未提交改动；" if dirty else "") + head[:70])
    except Exception as exc:  # noqa: BLE001
        add("git", WARN, "查询失败：%s" % exc)


def check_disk():
    total = _dir_size(ROOT)
    wv = os.path.join(DATA, "webview2")
    parts = ["项目 %s" % _human(total)]
    if os.path.isdir(wv):
        parts.append("webview2 %s" % _human(_dir_size(wv)))
    if os.path.isdir(LOGS):
        pngs = [f for f in os.listdir(LOGS) if f.lower().endswith(".png")]
        parts.append("logs %s / %d 张截图" % (_human(_dir_size(LOGS)), len(pngs)))
        if len(pngs) > 10:
            add("磁盘", WARN, "；".join(parts) + "（截图偏多，可跑 tools/clean_logs.py）")
            return
    if total > 200 * 1024 * 1024:
        add("磁盘", WARN, "；".join(parts))
    else:
        add("磁盘", OK, "；".join(parts))


def _listen_map():
    """netstat -ano 里 LISTENING 的端口 -> PID 集合。"""
    out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                         capture_output=True).stdout.decode("gbk", "replace")
    m = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING":
            continue
        port = parts[1].rsplit(":", 1)[-1]
        if port.isdigit():
            m.setdefault(port, set()).add(parts[4])
    return m


def _pid_names(pids):
    """PID -> 进程名（逐个问 tasklist，多问几次也就几十毫秒）。"""
    pids = [p for p in pids if p.isdigit()]
    names = {}
    for p in pids:
        o = subprocess.run(["tasklist", "/FI", "PID eq %s" % p, "/FO", "CSV", "/NH"],
                           capture_output=True).stdout.decode("gbk", "replace")
        row = o.strip().strip('"').split('","')
        names[p] = row[0] if row else "?"
    return names


def check_ports():
    """端口互杀体检：9226 必须归 WorkBuddy，被别的进程抢走就会互杀。"""
    want = {str(_cfg().get("relay_port", 18793)): "继电器", "9226": "WorkBuddy CDP",
            "9222": "WorkDaddy CDP"}
    try:
        lm = _listen_map()
    except Exception as exc:  # noqa: BLE001
        add("端口", WARN, "netstat 取不到：%s" % exc)
        return
    names = _pid_names(set().union(*lm.values()) if lm else set())
    msgs, bad = [], []
    relay_port = str(_cfg().get("relay_port", 18793))
    if relay_port not in lm:
        bad.append("继电器端口 %s 没在监听" % relay_port)
    for port, label in want.items():
        pids = lm.get(port)
        if not pids:
            msgs.append("%s 空闲" % port if port != relay_port else "%s 未监听" % port)
            continue
        who = ",".join("%s(%s)" % (names.get(p, "?"), p) for p in sorted(pids))
        msgs.append("%s=%s" % (port, who))
        if port == "9226":
            low = ",".join(names.get(p, "").lower() for p in pids)
            if "workbuddy" not in low:
                bad.append("9226 被非 WorkBuddy 进程占用：%s" % who)
    detail = "；".join(msgs)
    if bad:
        add("端口", FAIL, detail + " —— " + "；".join(bad))
    else:
        add("端口", OK, detail)


CHECKS = [
    check_version, check_processes, check_ports, check_health, check_relay_state,
    check_credit_cache, check_ledger, check_git, check_disk,
]


def main():
    ap = argparse.ArgumentParser(description="workmom 只读体检")
    ap.add_argument("--quiet", action="store_true", help="只输出结论")
    args = ap.parse_args()

    for fn in CHECKS:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            add(fn.__name__, FAIL, "检查本身炸了：%s" % exc)

    if not args.quiet:
        print("=" * 62)
        print("workmom 只读体检  %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
        print("=" * 62)
        for name, level, detail in RESULTS:
            mark = {OK: "[OK]  ", WARN: "[WARN]", FAIL: "[FAIL]"}[level]
            print("%s %-8s %s" % (mark, name, detail))
        print("-" * 62)

    fails = [r for r in RESULTS if r[1] == FAIL]
    warns = [r for r in RESULTS if r[1] == WARN]
    if fails:
        print("结论：%d 项失败、%d 项注意 —— %s" % (
            len(fails), len(warns), "；".join(n for n, _l, _d in fails)))
        return 1
    if warns:
        print("结论：无失败，%d 项注意 —— %s" % (len(warns), "、".join(n for n, _l, _d in warns)))
    else:
        print("结论：全部正常")
    return 0


if __name__ == "__main__":
    sys.exit(main())
