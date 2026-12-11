# -*- coding: utf-8 -*-
"""pytest 全局配置：收集隔离 + 真实资产护栏。

## 收集隔离

tests/ 目录历史上混着三份"手动集成脚本"，它们顶层就会发真实请求、消耗上游
额度，且部分依赖本机 WorkBuddy 登录态。因此这里显式排除出 pytest 收集范围，
改由 `python tests\test_relay.py` 之类手动触发。

## 真实资产护栏

`data/accounts/*.info` 是本仓库最贵的资产 —— 当前 WorkBuddy 的活登录态，被测试
写坏一次就得人工重新扫码。本文件用 autouse fixture 给这批文件做前后哈希比对，
任何用例只要改动了它们就直接失败。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

# ── 收集隔离：这些是手动集成脚本，不是 pytest 用例 ──────────────────
collect_ignore = [
    "test_relay.py",      # 手动：真流式并发 + 用量统计，烧额度
    "test_e2e_slim.py",   # 手动：真打上游
    "test_slim_real.py",  # 手动：真打上游
]

REPO_ROOT = Path(__file__).resolve().parent.parent
ACCOUNTS_DIR = REPO_ROOT / "data" / "accounts"

# 护栏模式：fail（默认，改动即失败）/ warn（只告警）
GUARD_MODE = os.environ.get("WM_ACCOUNT_GUARD", "fail").strip().lower()


def _fingerprint_accounts() -> dict[str, str]:
    """给 data/accounts/*.info 拍一次指纹（文件名 -> sha256），不读取内容做他用。"""
    if not ACCOUNTS_DIR.is_dir():
        return {}
    out: dict[str, str] = {}
    for p in sorted(ACCOUNTS_DIR.glob("*.info")):
        try:
            out[p.name] = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            out[p.name] = "<unreadable>"
    return out


def pytest_sessionstart(session):
    """basetemp 自愈：清掉上一次跑崩留下的 basetemp 残留。

    背景（0.8.29 实测）：pytest 为了给 tmp_path 做 numbered 目录，会在 basetemp
    里建 `xxx_current` 目录符号链接；Windows 上这种链接时常删不掉（WinError 5），
    于是下一次 session 开头 pytest 自己 `rmtree` 旧 basetemp 时直接报
    「ERROR at setup」，用例一条都没跑就 2 errors —— 会让人误判成代码坏了。

    这里抢在 pytest 清理之前先处理：能删就删；删不动（符号链接被拒）就把本次
    basetemp 换成带时间戳的新目录，保证测试照样能跑起来。
    """
    import shutil
    import time

    try:
        opt = getattr(session.config, "option", None)
        raw = getattr(opt, "basetemp", None) if opt is not None else None
        if not raw:
            return
        base = Path(str(raw))
        if not base.is_absolute():
            base = REPO_ROOT / base
        if not base.exists():
            return
        shutil.rmtree(str(base), ignore_errors=True)
        if base.exists():
            # 残留多半是目录符号链接：先删链接本体，别顺着链接删到目标
            for p in sorted(base.iterdir()):
                try:
                    if p.is_symlink():
                        os.unlink(str(p))
                    elif p.is_dir():
                        os.rmdir(str(p))
                    else:
                        os.unlink(str(p))
                except OSError:
                    pass
        if base.exists():
            alt = base.with_name(base.name + "-" + time.strftime("%H%M%S"))
            opt.basetemp = str(alt)
    except Exception:
        # 自愈失败也不能影响测试收集与执行
        pass


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope="session")
def server_source() -> str:
    """server.py 全文，供静态断言复用（避免每个用例重复读盘）。"""
    # server.py 带 UTF-8 BOM，必须用 utf-8-sig 读取，否则 ast.parse 直接报
    # "invalid non-printable character U+FEFF"
    return (REPO_ROOT / "server.py").read_text(encoding="utf-8-sig", errors="replace")


@pytest.fixture(autouse=True)
def guard_real_accounts():
    """全局护栏：用例跑完后真实登录位必须逐字节不变。

    若失败且确认是 WorkBuddy 自身在测试期间刷新 token 所致，可用
    `set WM_ACCOUNT_GUARD=warn` 重跑确认（该模式只告警不失败）。
    """
    before = _fingerprint_accounts()
    yield
    after = _fingerprint_accounts()
    if before == after:
        return

    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    msg = (
        "测试污染了真实登录位 data/accounts/*.info，被改动文件: "
        + ", ".join(changed)
        + " —— 测试若要验证切号逻辑，必须走 tests/fixtures/fake_wb 沙盒副本。"
        + "（若确认是 WorkBuddy 自身刷新 token 导致，设 WM_ACCOUNT_GUARD=warn 重跑）"
    )
    if GUARD_MODE == "warn":
        import warnings
        warnings.warn(msg, RuntimeWarning, stacklevel=1)
    else:
        raise AssertionError(msg)


@pytest.fixture
def fake_wb_dir(tmp_path: Path) -> Path:
    """在临时目录里造一个最小 WorkBuddy 沙盒目录骨架。"""
    d = tmp_path / "fake_wb"
    (d / "accounts").mkdir(parents=True, exist_ok=True)
    return d
