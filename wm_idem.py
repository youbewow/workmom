# -*- coding: utf-8 -*-
"""wm_idem —— 幂等键缓存（0.8.29 R4：防重复扣额度）

场景：客户端（股哥App / Cherry Studio / Claude Code）请求超时后重发同一条消息。
反代这边其实已经跑完、已经扣了上游额度，只是响应没送达。一重发就再扣一次。
客户端只要带 `Idempotency-Key`（或 `X-Idempotency-Key` / `X-Idem-Key`），
同一个 key 在 TTL 内重复到达时直接返回上一次的响应体，不再打上游。

设计约束（故意保守）：
- 只做非流式。SSE 已经吐出去的内容无法重放，流式请求直接跳过本模块。
- 只缓存成功体。错误体绝不缓存，否则客户端重试也会拿到同一个失败，误判为"服务挂了"。
- 进程内内存缓存。反代重启后缓存清空，语义退化为"没有幂等"——与老版本行为一致，
  不会因为重启把旧响应错误地还回去（宁可多扣一次，不能返回过期数据）。
- 取不到 key 时全链路零开销，行为和 0.8.28 完全一致。
"""

import threading
import time

TTL = 600       # 10 分钟内同一个 key 视为同一次请求
MAX = 200       # 缓存 key 上限，超出按最旧淘汰一半，不把内存吃光

_LOCK = threading.Lock()
_CACHE = {}     # key -> {"body": dict, "at": ts, "uid": str, "model": str, "hits": int}
_LOGGER = [None]


def set_logger(fn):
    """注入日志函数（server._boot_log）。不注入也不影响功能，只是少一行日志。"""
    _LOGGER[0] = fn if callable(fn) else None


def _log(msg):
    fn = _LOGGER[0]
    if not fn:
        return
    try:
        fn(msg)
    except Exception:
        pass


def key_of(headers):
    """从请求头取幂等键。取不到返回空串（= 不做幂等）。"""
    try:
        for k in ("Idempotency-Key", "X-Idempotency-Key", "X-Idem-Key"):
            v = str(headers.get(k) or "").strip()
            if v:
                return v[:128]
    except Exception:
        pass
    return ""


def prune(now=None):
    now = time.time() if now is None else now
    dead = [k for k, v in _CACHE.items() if now - float(v.get("at") or 0) > TTL]
    for k in dead:
        _CACHE.pop(k, None)
    if len(_CACHE) > MAX:
        for k, _v in sorted(_CACHE.items(), key=lambda kv: float(kv[1].get("at") or 0))[:MAX // 2]:
            _CACHE.pop(k, None)


def get(key):
    """命中返回上次响应体（dict），未命中返回 None。命中会打日志并累计 replays。"""
    if not key:
        return None
    with _LOCK:
        prune()
        ent = _CACHE.get(key)
        if not ent:
            return None
        if time.time() - float(ent.get("at") or 0) > TTL:
            _CACHE.pop(key, None)
            return None
        ent["hits"] = int(ent.get("hits") or 0) + 1
        _log("幂等命中：key=%s 重放上次响应（第 %d 次重放，未打上游、未再扣额度）"
             % (key[:12], ent["hits"]))
        return ent.get("body")


def put(key, body, uid="", model=""):
    """存一份成功响应。错误体、非 dict 一律不存（返回 False 表示没存）。"""
    if not key or not isinstance(body, dict):
        return False
    if body.get("error"):
        return False
    with _LOCK:
        prune()
        _CACHE[key] = {"body": body, "at": time.time(), "uid": str(uid or ""),
                       "model": str(model or ""), "hits": 0}
    return True


def snapshot():
    """给 /health 用：缓存了多少 key、累计重放多少次。"""
    with _LOCK:
        prune()
        return {"ttl": TTL, "keys": len(_CACHE),
                "replays": sum(int(v.get("hits") or 0) for v in _CACHE.values())}


def clear():
    with _LOCK:
        _CACHE.clear()
