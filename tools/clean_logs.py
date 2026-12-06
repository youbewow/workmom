#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清理 logs/ 里的调试截图和过期日志。**默认只列不删**。

调试截图（probe_*.png / panel_*.png / *_v*.png 等）是排查面板时留下的，没有留存价值；
日志留最近几天就够定位问题。默认 dry-run，确认后加 --yes 才真删。

用法：
    python tools/clean_logs.py                  # 列出会删什么
    python tools/clean_logs.py --yes            # 真删（截图全删 + 日志按天数）
    python tools/clean_logs.py --yes --keep-days 7
    python tools/clean_logs.py --keep-days 30 --no-png   # 只清旧日志，截图不动

安全约束：
- 只碰 logs/ 目录，不碰 data/webview2（面板运行中删会崩）
- 正在被进程占用的文件跳过（尝试以追加方式打开，失败即视为占用）
- 删的是文件，不递归删目录
"""

import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGS = os.path.join(ROOT, "logs")
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f%s" % (n, unit)
        n /= 1024.0
    return "%.1fTB" % n


def in_use(path):
    """能追加打开就说明没被独占占用（日志被 server 打开时通常仍可追加，
    所以这里主要挡的是被独占锁住的截图/临时文件）。"""
    try:
        with open(path, "a", encoding="utf-8", errors="ignore"):
            pass
        return False
    except OSError:
        return True


def main():
    ap = argparse.ArgumentParser(description="清理 logs/ 调试截图与过期日志")
    ap.add_argument("--yes", action="store_true", help="真删，不加只列出")
    ap.add_argument("--keep-days", type=float, default=3.0, help="日志保留天数，默认 3")
    ap.add_argument("--no-png", action="store_true", help="不动截图，只清旧日志")
    args = ap.parse_args()

    if not os.path.isdir(LOGS):
        print("logs/ 不存在，无需清理")
        return 0

    now = time.time()
    pngs, olds, skip = [], [], []
    for name in sorted(os.listdir(LOGS)):
        path = os.path.join(LOGS, name)
        if not os.path.isfile(path):
            continue
        ext = os.path.splitext(name)[1].lower()
        try:
            age_days = (now - os.path.getmtime(path)) / 86400.0
            size = os.path.getsize(path)
        except OSError:
            continue
        if ext in IMG_EXT and not args.no_png:
            target = pngs
        elif age_days > args.keep_days:
            target = olds
        else:
            continue
        if in_use(path):
            skip.append((name, size, "被占用"))
            continue
        target.append((name, size, "%.1f天前" % age_days))

    groups = [("调试截图", pngs), ("过期日志（>%g 天）" % args.keep_days, olds)]
    total_n = total_b = 0
    for title, items in groups:
        if not items:
            print("%s：无" % title)
            continue
        sub = sum(s for _n, s, _a in items)
        total_n += len(items)
        total_b += sub
        print("%s：%d 个，%s" % (title, len(items), human(sub)))
        for name, size, age in items:
            print("   %-42s %8s  %s" % (name, human(size), age))
    if skip:
        print("跳过 %d 个被占用的文件" % len(skip))
        for name, _s, why in skip:
            print("   %-42s %s" % (name, why))

    if not total_n:
        print("没有可清理的东西")
        return 0

    print("-" * 58)
    if not args.yes:
        print("共可清理 %d 个文件、%s。确认无误后加 --yes 执行。" % (total_n, human(total_b)))
        return 0

    freed = 0
    failed = 0
    for _title, items in groups:
        for name, _size, _age in items:
            path = os.path.join(LOGS, name)
            try:
                sz = os.path.getsize(path)
                os.remove(path)
                freed += sz
            except OSError as exc:
                failed += 1
                print("   删除失败 %s：%s" % (name, exc))
    print("已清理 %d 个文件，释放 %s%s" % (
        total_n - failed, human(freed), ("，%d 个失败" % failed) if failed else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
