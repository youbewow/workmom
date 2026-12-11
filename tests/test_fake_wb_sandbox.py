# -*- coding: utf-8 -*-
"""fake_wb 沙盒自检：工厂产出的假登录位必须与真实结构等价。

两层验证：

1. offline —— 工厂自洽：必需键齐、可选键按需挂、加密包裹形态对、可写盘
2. local   —— 与本机**全部**真实 .info 比对键集，用于发现 WorkBuddy 升级导致
              的结构漂移。只读，绝不写真实文件。

## 为什么 local 档要遍历全部账号

实测 9 个真实账号里，account 段只有 21 个键全体共有，另有 4 个键（loginMethod
/ avatarUrl / wechatOpenId / mpOpenId）随登录方式增减。只看第一个文件会漏掉微
信号的结构，这正是切号逻辑最容易误判的地方。
"""

from __future__ import annotations

import base64
import json

import pytest

from .fixtures.fake_wb import (
    ACCOUNT_KEYS,
    AUTH_KEYS,
    OPTIONAL_ACCOUNT_KEYS,
    REQUIRED_ACCOUNT_KEYS,
    TOP_LEVEL_KEYS,
    make_account,
    make_envelope,
    make_info,
    write_info,
)

pytestmark = pytest.mark.offline


# ───────────────────────── offline：工厂自洽 ─────────────────────────

def test_info_top_level_shape():
    info = make_info("uid-aaa")
    assert set(info) == TOP_LEVEL_KEYS
    assert isinstance(info["account"], dict)
    assert isinstance(info["auth"], dict)
    assert isinstance(info["accounts"], list) and info["accounts"]
    assert isinstance(info["allAccounts"], list) and info["allAccounts"]


def test_default_account_has_only_required_keys():
    """默认产出的号应当只有 21 个必需键（对应非微信登录的普通号）。"""
    info = make_info("uid-aaa")
    assert set(info["account"]) == REQUIRED_ACCOUNT_KEYS
    assert set(info["accounts"][0]) == REQUIRED_ACCOUNT_KEYS
    assert set(info["auth"]) == AUTH_KEYS


def test_optional_keys_are_opt_in():
    """微信/公众号登录的可选键必须显式传参才出现 —— 不能默认塞进去糊住差异。"""
    wechat = make_account(
        "uid-wx",
        login_method="wechat",
        wechat_openid="wx-openid-fake",
        avatar_url="https://example.invalid/avatar.png",
    )
    assert set(wechat) == REQUIRED_ACCOUNT_KEYS | {"loginMethod", "wechatOpenId", "avatarUrl"}
    assert "mpOpenId" not in wechat

    mp = make_account("uid-mp", mp_openid="mp-openid-fake")
    assert set(mp) == REQUIRED_ACCOUNT_KEYS | {"mpOpenId"}


def test_encrypted_fields_have_envelope_shape():
    """敏感字段必须是 {"$wbEncrypted": 1, "envelope": <base64>} 包裹。"""
    info = make_info("uid-aaa")
    for key in ("accessToken", "refreshToken"):
        field = info["auth"][key]
        assert set(field) == {"$wbEncrypted", "envelope"}
        assert field["$wbEncrypted"] == 1
        base64.b64decode(field["envelope"], validate=True)  # 不抛异常即合法 base64

    for key in ("phoneNumber", "nickname"):
        field = info["account"][key]
        assert set(field) == {"$wbEncrypted", "envelope"}


def test_envelope_is_deterministic():
    """同 seed 两次生成必须相同 —— 否则没法断言"搬来搬去没被改"。"""
    a = make_envelope("uid-aaa:at", 256)
    b = make_envelope("uid-aaa:at", 256)
    assert a == b
    assert make_envelope("uid-bbb:at", 256) != a


def test_distinct_uids_produce_distinct_payload():
    a = make_info("uid-aaa")
    b = make_info("uid-bbb")
    assert a["account"]["uid"] != b["account"]["uid"]
    assert a["auth"]["accessToken"] != b["auth"]["accessToken"]


def test_write_info_lands_in_sandbox(tmp_path):
    """写盘落在给定目录，且能被原样读回。"""
    d = tmp_path / "sandbox"
    path = write_info(d, "uid-aaa")
    assert path.exists()
    assert path.parent == d
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["account"]["uid"] == "uid-aaa"


def test_extra_accounts_populate_both_lists():
    info = make_info("uid-aaa", extra_accounts=("uid-bbb", "uid-ccc"))
    assert len(info["accounts"]) == 3
    assert len(info["allAccounts"]) == 3
    uids = [a["uid"] for a in info["accounts"]]
    assert uids == ["uid-aaa", "uid-bbb", "uid-ccc"]


def test_write_info_into_sandbox_fixture(fake_wb_dir):
    """与 conftest 的 fake_wb_dir fixture 联调，确认沙盒目录可直接用。"""
    path = write_info(fake_wb_dir / "accounts", "uid-sbx", login_method="wechat")
    assert path.exists()
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["account"]["loginMethod"] == "wechat"


def test_key_set_constants_are_consistent():
    """常量之间不得自相矛盾。"""
    assert REQUIRED_ACCOUNT_KEYS <= ACCOUNT_KEYS
    assert OPTIONAL_ACCOUNT_KEYS <= ACCOUNT_KEYS
    assert not (REQUIRED_ACCOUNT_KEYS & OPTIONAL_ACCOUNT_KEYS), (
        "同一个键不能既是必需又是可选"
    )
    assert len(REQUIRED_ACCOUNT_KEYS) == 21
    assert len(OPTIONAL_ACCOUNT_KEYS) == 4
    assert len(AUTH_KEYS) == 10


# ───────────────────── local：与全部真实账号比对 ─────────────────────

@pytest.mark.local
def test_schema_matches_all_real_accounts(repo_root):
    """遍历本机全部真实 .info 校验键集（只读）。

    判据是区间而非等号：必需键必须全部存在；出现的键必须是已知键。这样既能
    抓到"WB 加了新键"，又不会因为微信登录号少几个键就误报。
    """
    accounts_dir = repo_root / "data" / "accounts"
    if not accounts_dir.is_dir():
        pytest.skip("本机无 data/accounts 目录，跳过真实结构比对")

    infos = sorted(accounts_dir.glob("*.info"))
    if not infos:
        pytest.skip("data/accounts 下没有 .info 文件")

    problems = []
    for f in infos:
        try:
            real = json.loads(f.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{f.name}: 无法解析 ({type(exc).__name__})")
            continue

        top = set(real)
        if top != TOP_LEVEL_KEYS:
            problems.append(
                f"{f.name}: 顶层键变化 多出={sorted(top - TOP_LEVEL_KEYS)} "
                f"缺少={sorted(TOP_LEVEL_KEYS - top)}"
            )

        acct = set(real.get("account") or {})
        missing = REQUIRED_ACCOUNT_KEYS - acct
        unknown = acct - ACCOUNT_KEYS
        if missing:
            problems.append(f"{f.name}: account 缺少必需键 {sorted(missing)}")
        if unknown:
            problems.append(f"{f.name}: account 出现未知键 {sorted(unknown)}")

        auth = set(real.get("auth") or {})
        if auth != AUTH_KEYS:
            problems.append(
                f"{f.name}: auth 键集变化 多出={sorted(auth - AUTH_KEYS)} "
                f"缺少={sorted(AUTH_KEYS - auth)}"
            )

    assert not problems, "真实 .info 结构与沙盒建模不一致:\n  " + "\n  ".join(problems)
