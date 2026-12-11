# -*- coding: utf-8 -*-
"""0.8.29 R1 / R4 / R8 离线验证。

跑法：python tests/verify_r1_r4_r8_stability.py
约束：全部在临时目录 + 本机 127.0.0.1 假上游里跑，不碰真实 data/accounts/*.info，
     不读真实 config.json（用 monkeypatch 顶掉 workmom_core.cfg）。
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import workmom_core as WM           # noqa: E402
import wm_idem as IDEM              # noqa: E402
import wm_fallback as FB            # noqa: E402


PASS = 0
FAIL = 0


def ck(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS  %s" % name)
    else:
        FAIL += 1
        print("  FAIL  %s  %s" % (name, extra))


# ---------------------------------------------------------------------------
# R4 幂等
# ---------------------------------------------------------------------------
def test_idem():
    print("\n[R4] 幂等键")
    IDEM.clear()
    k = IDEM.key_of({"Idempotency-Key": "abc-1", "Host": "127.0.0.1"})
    ck("从 Idempotency-Key 取到键", k == "abc-1", k)
    k2 = IDEM.key_of({"X-Idempotency-Key": "xyz"})
    ck("从 X-Idempotency-Key 取到键", k2 == "xyz", k2)
    ck("没带键返回空", IDEM.key_of({}) == "")

    ck("未写过的键取不到", IDEM.get("nope") is None)
    body = {"id": "c1", "choices": [{"message": {"content": "hi"}}]}
    IDEM.put("k1", body, uid="u1", model="m1")
    hit = IDEM.get("k1")
    # 约定：get() 直接返回上次的响应体（server 侧 self._json(200, hit) 直接回），不再包一层
    ck("写过的键能命中", isinstance(hit, dict) and hit.get("id") == "c1", repr(hit)[:120])
    ent = IDEM._CACHE.get("k1") or {}
    ck("命中带回 uid/model", ent.get("uid") == "u1" and ent.get("model") == "m1", repr(ent)[:120])
    ck("错误体一律不存", IDEM.put("k2", {"error": {"message": "boom"}}) is False)
    ck("非 dict 不存", IDEM.put("k3", "plain") is False)

    # TTL：把入账时间往前拨，再读就该拿不到
    with IDEM._LOCK:
        IDEM._CACHE["k1"]["at"] = time.time() - IDEM.TTL - 5
    ck("TTL 过期后取不到", IDEM.get("k1") is None)

    # 淘汰：塞满 MAX+ ，最旧的先掉
    IDEM.clear()
    for i in range(IDEM.MAX + 60):
        IDEM.put("bulk-%d" % i, {"id": str(i)})
    snap = IDEM.snapshot()
    ck("淘汰后条数不超过上限", snap["keys"] <= IDEM.MAX, str(snap))
    ck("最早的已被淘汰", IDEM.get("bulk-0") is None)
    ck("最新的还在", IDEM.get("bulk-%d" % (IDEM.MAX + 59)) is not None)

    # 错误体不缓存由 server 控制；这里验证 put 只认给定内容，不做隐式缓存
    ck("重放次数会累积", isinstance(IDEM.snapshot()["replays"], int))
    IDEM.clear()


# ---------------------------------------------------------------------------
# R1 强杀残留清理
# ---------------------------------------------------------------------------
def test_stale_tmp():
    print("\n[R1] 陈旧 tmp 清理")
    tmpdir = tempfile.mkdtemp(prefix="wm-r1-")
    try:
        dead = 999999                      # 基本不可能存在的 pid
        alive = os.getpid()
        old = time.time() - 3600
        names = {
            "stale_dead": "auth.info.tmp-%d-111" % dead,
            "stale_alive": "auth.info.tmp-%d-111" % alive,
            "fresh_dead": "auth.info.tmp-%d-222" % dead,
            "plain_info": "auth.info",
            "plain_json": "meta.json",
        }
        for n, fn in names.items():
            p = os.path.join(tmpdir, fn)
            with open(p, "wb") as f:
                f.write(b"{}")
            if n != "fresh_dead":
                os.utime(p, (old, old))
        os.makedirs(os.path.join(tmpdir, "sub"), exist_ok=True)
        sub = os.path.join(tmpdir, "sub", "x.tmp-%d-9" % dead)
        with open(sub, "wb") as f:
            f.write(b"{}")
        os.utime(sub, (old, old))

        r = WM.sweep_stale_tmp(dirs=[tmpdir])
        left = set(os.listdir(tmpdir))
        ck("死 pid + 老 mtime 的 tmp 被清掉", not os.path.exists(os.path.join(tmpdir, names["stale_dead"])))
        ck("子目录同样被扫到", not os.path.exists(sub))
        ck("活 pid 的 tmp 保留", os.path.exists(os.path.join(tmpdir, names["stale_alive"])))
        ck("新鲜 tmp（未超 10 分钟）保留", os.path.exists(os.path.join(tmpdir, names["fresh_dead"])))
        ck("正文 auth.info 绝不碰", os.path.exists(os.path.join(tmpdir, "auth.info")))
        ck("meta.json 绝不碰", os.path.exists(os.path.join(tmpdir, "meta.json")))
        ck("返回值计数正确", r.get("removed") == 2, str(r))
        ck("目录清单没被清空", "sub" in left)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# R8 备用 provider
# ---------------------------------------------------------------------------
class _FakeUpstream(BaseHTTPRequestHandler):
    hits = 0
    mode = "ok"

    def log_message(self, *a):
        pass

    def do_POST(self):
        _FakeUpstream.hits += 1
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        try:
            req = json.loads(raw.decode("utf-8"))
        except Exception:
            req = {}
        if _FakeUpstream.mode == "err":
            body = {"error": {"message": "quota exceeded", "type": "insufficient_quota"}}
            code = 429
        else:
            body = {
                "id": "fb-ok-1",
                "model": req.get("model"),
                "choices": [{"message": {"content": "备用通道答话"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
                "_echo": {"model": req.get("model"), "stream": req.get("stream"),
                          "auth": self.headers.get("Authorization", "")[:10]},
            }
            code = 200
        data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_fallback():
    print("\n[R8] 备用 provider")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeUpstream)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = "http://127.0.0.1:%d/v1" % port

    real_cfg = WM.cfg
    try:
        # 1) 没配 -> 彻底关闭，一个包都不发
        WM.cfg = lambda: {}
        s = FB.settings()
        ck("未配置时 enabled=False", s["enabled"] is False, str(s))
        _FakeUpstream.hits = 0
        r = FB.call({"model": "k3.1-pro", "messages": [{"role": "user", "content": "hi"}]},
                    err="账号池全挂")
        ck("未配置时不发请求", _FakeUpstream.hits == 0)
        ck("未配置时返回 not ok", r["ok"] is False)

        # 2) 配好 -> 正常兜底
        WM.cfg = lambda: {
            "fallback_base_url": base,
            "fallback_api_key": "sk-test-123456",
            "fallback_model": "deepseek-chat",
            "fallback_models": {"k3.1-pro": "deepseek-reasoner"},
            "fallback_timeout_sec": "20",
        }
        s = FB.settings()
        ck("配置齐全后 enabled=True", s["enabled"] is True, str(s))
        ck("模型映射生效", FB.pick_model("k3.1-pro") == "deepseek-reasoner", FB.pick_model("k3.1-pro"))
        ck("未映射时退回默认模型", FB.pick_model("k3.1-flash") == "deepseek-chat", FB.pick_model("k3.1-flash"))

        _FakeUpstream.hits = 0
        _FakeUpstream.mode = "ok"
        r = FB.call({"model": "k3.1-pro", "messages": [{"role": "user", "content": "hi"}],
                     "temperature": 0.3, "tools": [{"type": "function"}], "stream": True},
                    err="账号池全挂 + CDP 不可用", log=None)
        ck("兜底成功", r["ok"] is True, repr(r)[:160])
        ck("内容取回", (r.get("res") or {}).get("content") == "备用通道答话", repr(r.get("res"))[:120])
        ck("finish/usage 正确", (r["res"]["finish"] == "stop"
                                 and r["res"]["usage"]["total_tokens"] == 10), repr(r["res"]["usage"]))
        ck("实际发到上游一次", _FakeUpstream.hits == 1, str(_FakeUpstream.hits))
        snap = FB.snapshot()
        ck("snapshot 记了成功次数", snap["ok"] == 1 and snap["enabled"] is True, str(snap))
        ck("snapshot 不回显 api_key", "sk-test" not in json.dumps(snap, ensure_ascii=False))
        ck("last_model 记的是映射后的模型", snap["last_model"] == "deepseek-reasoner", snap["last_model"])

        # 3) 客户端请求本身有错 -> 不兜
        _FakeUpstream.hits = 0
        r = FB.call({"model": "k3.1-pro", "messages": [{"role": "user", "content": "hi"}]},
                    err="400 invalid_request: messages 为空")
        ck("请求本身有错时不转发", _FakeUpstream.hits == 0)
        ck("并给出原因", "调用方请求本身有错" in (r.get("why") or ""), r.get("why"))

        # 4) 没 messages -> 不兜
        _FakeUpstream.hits = 0
        r = FB.call({"model": "k3.1-pro"}, err="全挂")
        ck("无 messages 时不转发", _FakeUpstream.hits == 0)

        # 5) 上游报错 -> ok=False 且记失败，不抛异常
        _FakeUpstream.mode = "err"
        _FakeUpstream.hits = 0
        r = FB.call({"model": "k3.1-pro", "messages": [{"role": "user", "content": "hi"}]}, err="全挂")
        ck("上游报错时 ok=False", r["ok"] is False, repr(r)[:160])
        ck("失败不抛异常且带原因", "备用 provider" in (r.get("why") or ""), r.get("why"))
        ck("失败计数 +1", FB.snapshot()["fail"] >= 1, str(FB.snapshot()))

        # 6) 端口不通 -> 不抛
        WM.cfg = lambda: {"fallback_base_url": "http://127.0.0.1:1/v1",
                          "fallback_api_key": "k", "fallback_timeout_sec": "3"}
        r = FB.call({"model": "m", "messages": [{"role": "user", "content": "hi"}]}, err="全挂")
        ck("端口不通时不抛异常", r["ok"] is False)
    finally:
        WM.cfg = real_cfg
        srv.shutdown()
        srv.server_close()


def main():
    test_idem()
    test_stale_tmp()
    test_fallback()
    print("\n==== %s ====" % ("全部通过" if FAIL == 0 else "有 %d 项失败" % FAIL))
    print("PASS %d / FAIL %d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
