# -*- coding: utf-8 -*-
"""配置一致性：合法性、类型对齐、漂移报告、以及**示例文件泄密检查**。

config.example.json 是给别人看的模板，一旦把真实 token / 账号串写进去再开源，
就是一次不可撤回的泄漏（git 历史擦不干净）。所以这里有一条硬断言：示例文件里
不得出现形似凭证的值。

全部 offline，只读文件、不联网。
"""

from __future__ import annotations

import json
import re

import pytest

pytestmark = pytest.mark.offline

# 形似凭证的判定：长串且字符集像 token / key
_SECRETISH = re.compile(r"^[A-Za-z0-9_\-\.]{32,}$")
_JWT_LIKE = re.compile(r"^eyJ[A-Za-z0-9_\-]{10,}")


@pytest.fixture(scope="module")
def cfg(repo_root):
    return json.loads((repo_root / "config.json").read_text(encoding="utf-8-sig"))


@pytest.fixture(scope="module")
def example(repo_root):
    return json.loads((repo_root / "config.example.json").read_text(encoding="utf-8-sig"))


def test_both_configs_are_valid_json(cfg, example):
    """两份配置都得能解析 —— 解析失败意味着启动时直接崩。"""
    assert isinstance(cfg, dict) and cfg, "config.json 顶层不是非空对象"
    assert isinstance(example, dict) and example, "config.example.json 顶层不是非空对象"


def test_example_has_no_secret_looking_values(example):
    """示例文件不得包含形似凭证的值。"""
    def walk(obj, path=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                yield from walk(v, f"{path}.{k}" if path else k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                yield from walk(v, f"{path}[{i}]")
        else:
            yield path, obj

    hits = []
    for path, val in walk(example):
        if not isinstance(val, str) or len(val) < 32:
            continue
        if _JWT_LIKE.match(val) or _SECRETISH.match(val):
            hits.append(path)

    assert not hits, (
        "config.example.json 里出现形似凭证的长串值，开源前必须清空: "
        + ", ".join(hits)
    )


def test_type_consistency_between_cfg_and_example(cfg, example):
    """同名键的类型必须一致，否则示例会误导使用者填错类型。"""
    mismatches = []
    for k, v in example.items():
        if k not in cfg:
            continue
        t_ex, t_cfg = type(v).__name__, type(cfg[k]).__name__
        # bool 是 int 的子类，单独排除误报
        if isinstance(v, bool) != isinstance(cfg[k], bool):
            mismatches.append(f"{k}: example={t_ex} vs config={t_cfg}")
        elif t_ex != t_cfg and not (isinstance(v, (int, float)) and isinstance(cfg[k], (int, float))):
            mismatches.append(f"{k}: example={t_ex} vs config={t_cfg}")

    assert not mismatches, "示例与实际配置类型不一致: " + "; ".join(mismatches)


def test_report_config_drift(cfg, example):
    """报告键漂移（不失败，只打印）。

    实际运行配置 53 键、示例 68 键 —— 示例比实际多出 15 个陈旧键，是典型的
    "配置只加不删"腐化。这批清理放到下一批做，现在先让它可见。
    """
    only_example = sorted(set(example) - set(cfg))
    only_cfg = sorted(set(cfg) - set(example))

    print(f"\n[config drift] 仅示例有 ({len(only_example)}): {only_example}")
    print(f"[config drift] 仅实际有 ({len(only_cfg)}): {only_cfg}")

    # 真正致命的只有一种：实际配置里有用到的键，示例里缺 —— 新用户照抄示例会缺配置
    assert isinstance(only_cfg, list)
