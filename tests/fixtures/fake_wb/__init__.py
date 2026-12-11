# -*- coding: utf-8 -*-
"""fake_wb：最小 WorkBuddy 沙盒。

目标是让贡献者无需拥有 WorkBuddy 账号、无需触碰任何真实登录态，就能跑通
workmom 的核心链路测试。当前状态：

    info_factory.py   .info 结构工厂 —— 已可用
    server_stub.py    HTTP/CDP 桩骨架 —— 占位，尚未接线

接线方式：把 config.json 的 `wb_dir` 指向沙盒目录，workmom 的账号读写就会落在
沙盒里而不碰 data/accounts。server_stub 完成后可进一步接管 CDP 探活。
"""

from .info_factory import (  # noqa: F401
    ACCOUNT_KEYS,
    AUTH_KEYS,
    OPTIONAL_ACCOUNT_KEYS,
    REQUIRED_ACCOUNT_KEYS,
    TOP_LEVEL_KEYS,
    make_account,
    make_auth,
    make_envelope,
    make_info,
    write_info,
)
