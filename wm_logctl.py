# -*- coding: utf-8 -*-
"""workmom 日志管家 wm_logctl v1.0

目标：给 logs/ 与 data/ 下所有「无轮转、无上限」的日志与转储文件补上闭环治理。

策略（单文件）：超限即切割 -> 老档按代数保留 -> 老档 gzip -> 目录总量封顶 -> 超总量按最旧淘汰。
安全性：
  1) 纯旁路管理，不改任何业务代码、不持有写入端句柄；
  2) 只用 copytruncate（先复制成 .1 再截断原文件），对「每次 open-close 追加」的写入端零影响；
  3) relay.err.log 由 server.py 自带的 _maybe_rotate_stderr 处理（它持有长期句柄，禁止外部动），本工具跳过；
  4) 任何异常都吞掉，绝不影响主服务与计划任务。

用法：
  python wm_logctl.py              # 巡检并执行
  python wm_logctl.py --dry-run    # 只报告，不动手
  python wm_logctl.py --json       # 输出 JSON 报告（给面板/脚本用）
  python wm_logctl.py --quiet      # 静默执行，仅出错时输出
"""

import os
import sys
import re
import gzip
import json
import time
import shutil
import fnmatch

BASE = os.path.dirname(os.path.abspath(__file__))
LOGDIR = os.path.join(BASE, "logs")
DATADIR = os.path.join(BASE, "data")
STATE_FILE = os.path.join(DATADIR, "logctl_state.json")

MB = 1024 * 1024
NOW = time.time()

# ---------------------------------------------------------------- 策略表
# path(相对 BASE) -> (单文件上限字节, 保留代数)
POLICY = {
    "logs/relay.log":          (8 * MB, 3),
    "logs/panel_html.log":     (4 * MB, 3),
    "logs/slim.jsonl":         (16 * MB, 3),
    "logs/req_audit.jsonl":    (16 * MB, 4),
    "logs/usage.jsonl":        (32 * MB, 3),
    "logs/watch.log":          (2 * MB, 2),
    "logs/workmom_guard.log":  (4 * MB, 3),
    "data/watch_run.log":      (2 * MB, 2),
    "data/watchdog.log":       (2 * MB, 2),
}

# 未在策略表里的兜底规则
FALLBACK = {
    ".log":   (4 * MB, 2),
    ".jsonl": (16 * MB, 2),
}

# 目录总量封顶（只统计受管文件及其老档，不含 webview2 / snapshots / db）
DIR_CAP = {
    "logs": 200 * MB,
    "data": 400 * MB,
}

# 明确不碰的文件（被进程长期持有句柄，或属于运行时状态）
SKIP_NAMES = {
    "relay.err.log",        # server.py 自管轮转
    "windows_last.json",    # 覆盖写，不增长
    "windows_snapshot.json",
    "logctl_state.json",
}

# snapshots 目录保留策略
SNAP_KEEP = 40      # 最多保留个数
SNAP_DAYS = 30      # 最长保留天数

VERBOSE = True
DRY = False


def _log(msg):
    if VERBOSE:
        try:
            print(msg)
        except Exception:
            pass


def _size(p):
    try:
        return os.path.getsize(p)
    except Exception:
        return 0


def _mb(n):
    return round(n / 1024.0 / 1024.0, 2)


# ---------------------------------------------------------------- 代数文件
def _gen_files(rel):
    """找出 base.1 / base.2 / base.1.gz ... 返回 [(n, abspath, is_gz)]"""
    d = os.path.dirname(os.path.join(BASE, rel)) or BASE
    name = os.path.basename(rel)
    out = []
    try:
        for fn in os.listdir(d):
            if not fn.startswith(name + "."):
                continue
            tail = fn[len(name) + 1:]
            m = re.match(r"^(\d+)(\.gz)?$", tail)
            if not m:
                continue
            out.append((int(m.group(1)), os.path.join(d, fn), bool(m.group(2))))
    except Exception:
        pass
    out.sort()
    return out


def _drop(rel, n, path):
    if DRY:
        _log("      [dry] 删除老档 %s (代数 %d)" % (os.path.basename(path), n))
        return
    try:
        os.remove(path)
        _log("      已删除老档 %s" % os.path.basename(path))
    except Exception as e:
        _log("      删除失败 %s: %s" % (os.path.basename(path), e))


def _gz(p):
    """把 p 压成 p.gz，成功后删原文件"""
    if DRY:
        _log("      [dry] 压缩 %s" % os.path.basename(p))
        return
    try:
        with open(p, "rb") as src, gzip.open(p + ".gz", "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst, 1024 * 512)
        os.remove(p)
        _log("      已压缩 %s -> .gz" % os.path.basename(p))
    except Exception as e:
        _log("      压缩失败 %s: %s" % (os.path.basename(p), e))
        try:
            if os.path.exists(p + ".gz"):
                os.remove(p + ".gz")
        except Exception:
            pass


def _rotate(rel, maxb, keep):
    """超限切割 + 代数滚动 + 老档压缩，返回是否动作"""
    path = os.path.join(BASE, rel)
    if not os.path.isfile(path):
        return False
    size = _size(path)
    if size <= maxb:
        return False
    _log("  [切割] %-24s %8.2f MB > %6.2f MB  保留 %d 代" % (rel, size / MB, maxb / MB, keep))

    gens = _gen_files(rel)

    # 1) 淘汰超出代数的最旧档
    for n, p, gz in gens:
        if n >= keep:
            _drop(rel, n, p)
    gens = [(n, p, gz) for (n, p, gz) in gens if n < keep]

    # 2) 从大到小滚动：n -> n+1
    for n, p, gz in sorted(gens, reverse=True):
        newp = p if gz else p
        target_tail = "%d%s" % (n + 1, ".gz" if gz else "")
        target = os.path.join(os.path.dirname(p), "%s.%s" % (os.path.basename(rel), target_tail))
        if DRY:
            _log("      [dry] 滚动 %s -> %s" % (os.path.basename(p), os.path.basename(target)))
            continue
        try:
            if os.path.exists(target):
                os.remove(target)
            os.rename(newp, target)
        except Exception as e:
            _log("      滚动失败 %s: %s" % (os.path.basename(p), e))

    # 3) copytruncate 生成 .1
    if DRY:
        _log("      [dry] copytruncate -> .1 (%.2f MB)" % (size / MB))
        return True
    g1 = path + ".1"
    try:
        if os.path.exists(g1):
            os.remove(g1)
        with open(path, "rb") as src, open(g1, "wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 512)
        with open(path, "r+b") as f:
            f.truncate(0)
        _log("      copytruncate 完成，原文件已清零")
    except Exception as e:
        _log("      copytruncate 失败（原文件保持不动）: %s" % e)
        return False

    # 4) 除最近一代外的老档压缩
    for n, p, gz in _gen_files(rel):
        if n >= 2 and not gz:
            _gz(p)
    return True


# ---------------------------------------------------------------- 目录总量
def _managed_file(rel):
    name = os.path.basename(rel)
    if name in SKIP_NAMES:
        return False
    ext = os.path.splitext(name)[1].lower()
    if ext in FALLBACK:
        return True
    # 老档：xxx.log.2 / xxx.jsonl.3.gz
    m = re.match(r"^.+\.(log|jsonl)\.\d+(\.gz)?$", name)
    return bool(m)


def _all_managed(dirname):
    d = os.path.join(BASE, dirname)
    out = []
    if not os.path.isdir(d):
        return out
    try:
        for fn in os.listdir(d):
            p = os.path.join(d, fn)
            if not os.path.isfile(p):
                continue
            rel = "%s/%s" % (dirname, fn)
            if _managed_file(rel):
                out.append((rel, p, _size(p)))
    except Exception:
        pass
    return out


def _enforce_cap(dirname, cap):
    files = _all_managed(dirname)
    total = sum(f[2] for f in files)
    if total <= cap:
        return 0
    _log("  [总量] %s 当前 %.2f MB > 上限 %.2f MB，按最旧淘汰" % (dirname, total / MB, cap / MB))
    freed = 0
    # 只淘汰「老档」，绝不碰活文件
    cand = []
    for rel, p, sz in files:
        if re.search(r"\.\d+(\.gz)?$", os.path.basename(p)):
            try:
                cand.append((os.path.getmtime(p), rel, p, sz))
            except Exception:
                pass
    cand.sort()
    for mt, rel, p, sz in cand:
        if total - freed <= cap:
            break
        _drop(rel, 0, p)
        freed += sz
    return freed


# ---------------------------------------------------------------- snapshots
def _prune_snapshots():
    d = os.path.join(DATADIR, "snapshots")
    if not os.path.isdir(d):
        return 0
    items = []
    try:
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if os.path.isdir(p):
                items.append((os.path.getmtime(p), name, p))
    except Exception:
        return 0
    items.sort(reverse=True)
    removed = 0
    for idx, (mt, name, p) in enumerate(items):
        too_many = idx >= SNAP_KEEP
        too_old = (NOW - mt) > SNAP_DAYS * 86400
        if not (too_many or too_old):
            continue
        if DRY:
            _log("  [dry] 清理快照 %s" % name)
            removed += 1
            continue
        try:
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
        except Exception:
            pass
    if removed:
        _log("  [快照] 清理 %d 个旧快照（保留 %d 个 / %d 天）" % (removed, SNAP_KEEP, SNAP_DAYS))
    return removed


# ---------------------------------------------------------------- 主流程
def run():
    report = {
        "at": int(NOW),
        "dry_run": DRY,
        "rotated": [],
        "freed_bytes": 0,
        "snapshots_removed": 0,
        "dir_before": {},
        "dir_after": {},
        "errors": [],
    }

    # 1) 按策略表逐个检查
    for rel, (maxb, keep) in sorted(POLICY.items()):
        try:
            before = sum(s for _, _, s in _all_managed(os.path.dirname(rel)) if os.path.dirname(rel))
            if _rotate(rel, maxb, keep):
                report["rotated"].append(rel)
        except Exception as e:
            report["errors"].append("%s: %s" % (rel, e))

    # 2) 兜底：未在策略表里的 .log / .jsonl
    for dirname in ("logs", "data"):
        for rel, p, sz in _all_managed(dirname):
            if rel in POLICY or not os.path.isfile(p):
                continue
            ext = os.path.splitext(os.path.basename(p))[1].lower()
            if ext not in FALLBACK:
                continue
            if re.search(r"\.\d+(\.gz)?$", os.path.basename(p)):
                continue
            maxb, keep = FALLBACK[ext]
            try:
                if _rotate(rel, maxb, keep):
                    report["rotated"].append(rel)
            except Exception as e:
                report["errors"].append("%s: %s" % (rel, e))

    # 3) 目录总量封顶
    for dirname, cap in DIR_CAP.items():
        try:
            report["dir_before"][dirname] = sum(s for _, _, s in _all_managed(dirname))
            freed = _enforce_cap(dirname, cap)
            report["freed_bytes"] += freed
            report["dir_after"][dirname] = sum(s for _, _, s in _all_managed(dirname))
        except Exception as e:
            report["errors"].append("cap %s: %s" % (dirname, e))

    # 4) 快照清理
    try:
        report["snapshots_removed"] = _prune_snapshots()
    except Exception as e:
        report["errors"].append("snapshots: %s" % e)

    # 5) 落状态，便于面板/下次运行参考
    if not DRY:
        try:
            os.makedirs(DATADIR, exist_ok=True)
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=1)
            os.replace(tmp, STATE_FILE)
        except Exception:
            pass
    return report


def main(argv):
    global VERBOSE, DRY
    dry = "--dry-run" in argv
    as_json = "--json" in argv
    quiet = "--quiet" in argv
    if quiet or as_json:
        VERBOSE = False
    DRY = dry

    if not as_json and not quiet:
        _log("=" * 62)
        _log("workmom 日志管家 wm_logctl%s" % ("  [DRY-RUN 只读演练]" if dry else ""))
        _log("=" * 62)

    rep = run()

    if as_json:
        print(json.dumps(rep, ensure_ascii=False))
        return 0

    if not quiet:
        _log("-" * 62)
        for d, v in rep["dir_before"].items():
            after = rep["dir_after"].get(d, v)
            _log("目录 %-5s  %.2f MB -> %.2f MB" % (d, v / MB, after / MB))
        if rep["rotated"]:
            _log("已切割: %s" % ", ".join(rep["rotated"]))
        else:
            _log("无需切割：所有受管日志均在阈值内")
        _log("淘汰释放: %.2f MB   清理快照: %d 个" % (rep["freed_bytes"] / MB, rep["snapshots_removed"]))
        if rep["errors"]:
            _log("异常: %s" % "; ".join(rep["errors"][:5]))
        _log("完成")
    return 0


def auto():
    """供 watchdog / 其他脚本内联调用：静默执行，绝不抛异常"""
    global VERBOSE
    old = VERBOSE
    VERBOSE = False
    try:
        return run()
    except Exception:
        return None
    finally:
        VERBOSE = old


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as e:
        try:
            print("wm_logctl fatal: %s" % e)
        except Exception:
            pass
        sys.exit(1)
