# -*- coding: utf-8 -*-
"""本地围栏安全回归：三条不可回退的断言。

0.8.23 起 workmom 反代只服务本机，围栏由 server.py 的 `_guard` / `_acao` 实现：

    Host 校验    挡 DNS rebinding —— 恶意域名解析到 127.0.0.1 也进不来
    Origin 校验  挡跨站页面 —— 任意网页 JS 读不走本机模型额度
    ACAO 收紧    不再回 `Access-Control-Allow-Origin: *`

这三条一旦被改回去，本机模型额度等于对全网开放：任何你访问的网站都能静默刷你
的额度、读你的对话。而这种回退**不会让任何功能报错**，页面照常用，所以只能靠
断言守住。

全部为 offline 静态分析：不联网、不起服务、不读写账号数据，秒级完成。
"""

from __future__ import annotations

import ast
import re

import pytest

pytestmark = pytest.mark.offline


def _method_source(server_source: str, name: str) -> str:
    """取出 server.py 里某个函数/方法的源码文本（按 AST 行号切片）。"""
    tree = ast.parse(server_source)
    lines = server_source.splitlines()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            start = (node.lineno or 1) - 1
            end = node.end_lineno or start + 1
            return "\n".join(lines[start:end])
    raise AssertionError(
        f"server.py 中找不到 {name}() —— 围栏实现被整体删除或改名了？"
        f"如果是重命名，请同步更新本测试。"
    )


# ───────────────────────── 断言 1：Host 只认回环 ─────────────────────────

def test_allow_origins_only_loopback(server_source):
    """Origin 白名单只允许本机回环，不得出现通配或外部域。"""
    body = _method_source(server_source, "_allow_origins")

    assert "127.0.0.1" in body, "_allow_origins 不再包含 127.0.0.1，围栏基础被改动"
    assert "localhost" in body, "_allow_origins 不再包含 localhost"

    for bad in ('"*"', "'*'", "0.0.0.0", "https://"):
        assert bad not in body, (
            f"_allow_origins 出现 {bad!r}：白名单被放宽，跨站页面可重新拿到 ACAO"
        )


def test_guard_rejects_non_loopback_host(server_source):
    """_guard 必须保留 Host 校验，且拒绝理由可区分。"""
    body = _method_source(server_source, "_guard")

    assert "host_not_allowed" in body, (
        "_guard 里的 host_not_allowed 分支消失，DNS rebinding 防护失效"
    )
    for expect in ("127.0.0.1", "localhost"):
        assert expect in body, f"_guard 的 Host 判据不再包含 {expect}"


# ───────────────────── 断言 2：Origin 必须同源 ─────────────────────

def test_guard_rejects_cross_origin(server_source):
    """_guard 必须保留 Origin 同源校验。"""
    body = _method_source(server_source, "_guard")

    assert "origin_not_allowed" in body, (
        "_guard 里的 origin_not_allowed 分支消失，跨站读取防护失效"
    )
    assert "_allow_origins" in body, "_guard 不再调用 _allow_origins 做同源判断"


def test_guard_calls_fence_deny_on_reject(server_source):
    """拒绝路径必须走统一的 _fence_deny，而不是静默放行。"""
    body = _method_source(server_source, "_guard")
    assert "_fence_deny" in body, "_guard 不再调用 _fence_deny，拒绝可能变成静默放行"


def test_fence_deny_does_not_attach_acao(server_source):
    """_fence_deny 自己不得附带 ACAO 头 —— 拒绝响应不该给跨站可读性。"""
    body = _method_source(server_source, "_fence_deny")

    assert "Access-Control-Allow-Origin" not in body, (
        "_fence_deny 里出现了 ACAO 头，拒绝响应反而对跨站可读"
    )
    assert "403" in body, "_fence_deny 不再返回 403"


# ───────────────── 断言 3：响应头绝不出 ACAO: * ─────────────────

def test_acao_never_wildcard(server_source):
    """_acao 只回显同源 Origin，跨站一律返回空串。"""
    body = _method_source(server_source, "_acao")

    for bad in ('"*"', "'*'"):
        assert bad not in body, f"_acao 出现通配 {bad}，ACAO 收紧被回退"
    assert "_allow_origins" in body, "_acao 不再做同源判断，退化成无条件回显"


def test_no_wildcard_acao_anywhere(server_source):
    """全文件扫描：任何位置的 ACAO 都不得被赋成通配符。

    覆盖两种写法：
        self.send_header("Access-Control-Allow-Origin", "*")
        {"Access-Control-Allow-Origin": "*"}
    """
    patterns = [
        r'Access-Control-Allow-Origin"\s*,\s*["\']\*["\']',   # send_header 位置参数
        r'Access-Control-Allow-Origin["\']?\s*:\s*["\']\*["\']',  # dict 字面量
    ]
    for pat in patterns:
        for m in re.finditer(pat, server_source):
            line_no = server_source[: m.start()].count("\n") + 1
            raise AssertionError(
                f"server.py:{line_no} 出现 ACAO 通配赋值：{m.group(0)!r} —— "
                f"本机模型额度将对任意网页开放"
            )


def test_json_and_stream_paths_use_acao(server_source):
    """所有成功响应出口都必须经 _acao()，不能自己硬写 Origin 头。"""
    for fn in ("_json", "_begin_stream"):
        body = _method_source(server_source, fn)
        assert "_acao" in body, f"{fn} 不再调用 _acao()，可能出现自造 ACAO"
        assert '"*"' not in body, f"{fn} 里出现通配符，ACAO 收紧被回退"


# ───────────────────── 附加：口令通道仍可选 ─────────────────────

def test_local_token_channel_still_present(server_source):
    """local_token 通道必须保留（默认空，但机制不能删）。

    删掉它等于连"想加口令的人"都没有开关；而对默认空值的处理若写错，
    所有人都会被挡在外面 —— 两种错法都很贵。
    """
    body = _method_source(server_source, "_guard")
    assert "token_required" in body, "_guard 里的 token_required 分支消失"
    assert "local_token" in body, "_guard 不再校验 local_token"
