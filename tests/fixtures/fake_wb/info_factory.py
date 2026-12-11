# -*- coding: utf-8 -*-
"""按真实 .info 结构生成假登录位，供切号链路测试使用。

## 为什么需要它

`data/accounts/*.info` 是当前 WorkBuddy 的**活登录态**。切号逻辑（复制 -> 校验
-> 回滚）是 workmom 最关键也最容易写坏的一段路径，但它天然需要 .info 文件才能
测。直接拿真实文件测，一旦回滚失败就要人工重新扫码登录两个号，代价太高。

这里用工厂函数生成**结构等价、值全假**的 .info，让测试在 tmp_path 沙盒里跑完
整链路，真实文件一个字节都不碰（conftest.py 里有哈希护栏兜底）。

## 真实结构（基于本机 9 个账号实测，2026-12-11）

顶层四段：

    {
      "account":     {<21 必需键，可选再挂 0~4 个>},
      "auth":        {<10 键，全体一致>},
      "accounts":    [{<同 account 段>}],
      "allAccounts": [{<同 account 段>}]
    }

### account 段不是固定结构 —— 这是最容易踩的坑

9 个真实账号里，只有 21 个键全体共有；另有 4 个键**因登录方式而异**：

    loginMethod     3/9   微信扫码登录的号才有
    avatarUrl       3/9
    wechatOpenId    2/9   微信登录
    mpOpenId        1/9   公众号登录

所以任何"按固定键集校验 .info 是否合法"的代码，遇到微信登录的号都会误判。
本工厂默认只产必需键，需要模拟微信号时显式传参。

### 敏感值形态

accessToken / refreshToken / phoneNumber / nickname 在真实文件里不是明文，而是
`{"$wbEncrypted": 1, "envelope": "<base64>"}` 的加密包裹。切号逻辑本就只搬运整
块加密包裹、不做解密，所以这里同构造假 base64，保持"不可读但可整体搬运"这一
关键特征。

## 维护提醒

`REQUIRED_ACCOUNT_KEYS` / `OPTIONAL_ACCOUNT_KEYS` / `AUTH_KEYS` 是固化常量。
`pytest -m local` 下的结构比对会遍历本机全部真实 .info 校验它们，WorkBuddy 若
升级改了结构会当场报红 —— 那时同步更新常量即可。
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

__all__ = [
    "REQUIRED_ACCOUNT_KEYS",
    "OPTIONAL_ACCOUNT_KEYS",
    "ACCOUNT_KEYS",
    "AUTH_KEYS",
    "TOP_LEVEL_KEYS",
    "make_envelope",
    "make_account",
    "make_auth",
    "make_info",
    "write_info",
]

# account 段：全体账号都有的 21 个键
REQUIRED_ACCOUNT_KEYS = frozenset({
    "uid", "uin", "type", "lastLogin", "isCreator", "isAdmin",
    "pluginEnabled", "deployStatus", "accountType", "sso", "idp",
    "areaInfoComplete", "oneidAccountId", "isCurrentOneIdEnterprise",
    "isCurrentOneIdPersonal", "isFirstLogin", "logOutEnable",
    "phoneNumber", "nickname", "uniqueUserId", "wecomStatus",
})

# account 段：因登录方式而异的 4 个键（真账号里可能一个都没有）
OPTIONAL_ACCOUNT_KEYS = frozenset({
    "loginMethod",   # 微信扫码登录的号才有
    "avatarUrl",
    "wechatOpenId",  # 微信登录
    "mpOpenId",      # 公众号登录
})

# account 段全部可能出现的键
ACCOUNT_KEYS = REQUIRED_ACCOUNT_KEYS | OPTIONAL_ACCOUNT_KEYS

# auth 段：全体账号一致的 10 个键
AUTH_KEYS = frozenset({
    "accessToken", "expiresIn", "refreshExpiresIn", "refreshToken",
    "tokenType", "sessionState", "domain", "lastRefreshTime",
    "expiresAt", "refreshExpiresAt",
})

# 顶层四段
TOP_LEVEL_KEYS = frozenset({"account", "auth", "accounts", "allAccounts"})

# 加密包裹的固定形态
ENCRYPTED_MARKER = 1


def make_envelope(seed: str, size: int = 256) -> dict:
    """造一个形态与 WB 加密字段一致的假包裹。

    真实 envelope 是 base64 串，长度随明文变化（实测 176~2948）。这里用 seed
    派生确定性的假 base64，保证同一 seed 两次生成结果相同，方便断言"搬运后
    内容未被篡改"。
    """
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    raw = (digest * ((size // len(digest)) + 1))[:size]
    return {
        "$wbEncrypted": ENCRYPTED_MARKER,
        "envelope": base64.b64encode(raw).decode("ascii"),
    }


def make_account(
    uid: str,
    uin: str = "",
    *,
    nickname: str = "fake-nick",
    last_login: bool = False,
    is_creator: bool = True,
    login_method: str | None = None,
    avatar_url: str | None = None,
    wechat_openid: str | None = None,
    mp_openid: str | None = None,
) -> dict:
    """造一份 account 段。

    默认只产 21 个必需键（对应非微信登录的普通号）。要模拟微信登录号，传
    login_method/wechat_openid/avatar_url；要模拟公众号号，传 mp_openid。
    """
    uin = uin or (hashlib.sha256(uid.encode()).hexdigest()[:12]).upper()
    acct = {
        "uid": uid,
        "uin": uin,
        "type": "personal",
        "lastLogin": last_login,
        "isCreator": is_creator,
        "isAdmin": True,
        "pluginEnabled": True,
        "deployStatus": {
            "statusCode": 0,
            "statusMsg": "",
            "detailMsg": "",
        },
        "accountType": "",
        "sso": {
            "domain": "",
            "domainModifiedTimes": 0,
        },
        "idp": "",
        "areaInfoComplete": True,
        "oneidAccountId": "",
        "isCurrentOneIdEnterprise": False,
        "isCurrentOneIdPersonal": True,
        "isFirstLogin": False,
        "logOutEnable": True,
        "phoneNumber": make_envelope(uid + ":phone", 144),
        "nickname": make_envelope(uid + ":nick:" + nickname, 140),
        "uniqueUserId": "fake-unique-" + hashlib.sha256(uid.encode()).hexdigest()[:32],
        "wecomStatus": "activated",
    }
    # 可选键：只在显式要求时才挂上，保持与真实文件的"按登录方式增减"一致
    if login_method is not None:
        acct["loginMethod"] = login_method
    if avatar_url is not None:
        acct["avatarUrl"] = avatar_url
    if wechat_openid is not None:
        acct["wechatOpenId"] = wechat_openid
    if mp_openid is not None:
        acct["mpOpenId"] = mp_openid
    return acct


def make_auth(uid: str, *, now: int = 1765000000) -> dict:
    """造一份 auth 段，键集与真实文件完全一致（10 键）。"""
    return {
        "accessToken": make_envelope(uid + ":at", 2200),
        "expiresIn": 7200,
        "refreshExpiresIn": 2592000,
        "refreshToken": make_envelope(uid + ":rt", 2200),
        "tokenType": "Bearer",
        "sessionState": hashlib.sha256((uid + ":sess").encode()).hexdigest()[:36],
        "domain": "workbuddy.local",
        "lastRefreshTime": now,
        "expiresAt": now + 7200,
        "refreshExpiresAt": now + 2592000,
    }


def make_info(
    uid: str,
    uin: str = "",
    *,
    nickname: str = "fake-nick",
    last_login: bool = False,
    extra_accounts: tuple = (),
    **account_kwargs,
) -> dict:
    """造一份完整 .info 结构。

    extra_accounts: 追加到 accounts/allAccounts 的其它 uid，模拟多号视图。
    **account_kwargs: 透传给 make_account 的可选键参数（login_method 等）。
    """
    main = make_account(uid, uin, nickname=nickname, last_login=True, **account_kwargs)
    others = [make_account(u) for u in extra_accounts]
    return {
        "account": main,
        "auth": make_auth(uid),
        "accounts": [main] + others,
        "allAccounts": [main] + others,
    }


def write_info(
    directory,
    uid: str,
    uin: str = "",
    *,
    filename: str | None = None,
    **kwargs,
) -> Path:
    """把假 .info 写到指定目录（通常是 tmp_path 沙盒），返回文件路径。"""
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    path = d / (filename or f"{uid}.info")
    payload = make_info(uid, uin, **kwargs)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path
