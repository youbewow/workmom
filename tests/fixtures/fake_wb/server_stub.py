# -*- coding: utf-8 -*-
"""WorkBuddy HTTP/CDP 桩 —— **骨架，尚未接线**。

## 现状

本文件目前只定义接口形状与使用约定，不实现真实行为。第一批改造（地基）只要求
把沙盒的骨架立起来，让后续测试有明确的落点；真正接线放到第二批。

## 接线后要提供什么

workmom 与 WorkBuddy 之间只有两条链路，桩需要同时拦下这两条：

1. **HTTP 上游**：`/v1/chat/completions` 等协议打到 WorkBuddy 的本地端口。
   桩需返回固定响应，覆盖三种协议（openai-chat / anthropic-messages /
   openai-responses）各一份正常样本 + 各一份错误样本（429 配额、500 上游崩）。

2. **CDP 探活**：workmom 通过 `http://127.0.0.1:<cdp_port>/json/version`
   判断 WorkBuddy 是否带调试端口启动。桩需能分别返回：正常 JSON、连接拒绝、
   超时（三者对应 /health 里 cdp 字段的 ok / error 分支）。

## 使用约定

桩必须监听 127.0.0.1 上的临时端口（port=0 让内核分配），绝不占用真实 CDP 端口
9333 或反代端口 18793 —— 否则会把正在运行的 workmom 搅乱。

## 尚未实现的钩子

    start() -> (host, port)   拉起桩服务，返回监听地址
    stop()                    关停并释放端口
    set_mode(mode)            切换响应模式，用于模拟上游故障
"""
