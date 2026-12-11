# -*- coding: utf-8 -*-
"""面板链路回归：无感登录「点了有反应」+ 稳定性接口。

不打真网络、不开真浏览器，只验证链路本身：
  1) `_oauth_parts()` 对 tuple / list / dict / str / 单元素 / None 全兼容
  2) `do_oauth()` 会解出 url、调 `open_url`、下发进度、按正确 state 轮询、命中 done 返回 reload
  3) `Api.stability()` 一次返回 sessions / faults / clock / idem / fallback

为什么单独放这里而不是塞进 pytest：它要 import `panel_html`（pywebview），
在无显示环境里可能有副作用，因此按「手动集成脚本」处理，与 test_relay.py 同级别，
由 `python tests\\verify_panel_oauth.py` 手动触发。

历史背景（0.8.29）：`do_oauth()` 曾把 `WM.oauth_start()` 返回的 `(state, url)`
整个当成 state，导致 URL 为空、浏览器不弹、轮询用错 state，用户看到的就是
「点了没反应」。本脚本就是那条 bug 的回归断言。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
os.chdir(str(BASE))

FAIL: list[str] = []


def ck(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra else ""))
    if not cond:
        FAIL.append(name)


def test_oauth_parts():
    import panel_actions as PA

    cases = [
        (("ST-1", "https://x/login?state=ST-1"), ("ST-1", "https://x/login?state=ST-1")),
        (["ST-2", "https://y"], ("ST-2", "https://y")),
        ({"state": "ST-3", "url": "https://z"}, ("ST-3", "https://z")),
        ("ST-4", ("ST-4", "")),
        (("ST-5",), ("ST-5", "")),
        (None, ("", "")),
    ]
    for inp, want in cases:
        got = PA._oauth_parts(inp)
        ck("_oauth_parts(%r) -> %r" % (inp, got), got == want, "want=%r" % (want,))


def test_do_oauth_flow():
    import panel_actions as PA

    prog = []
    PA.set_progress_hook(lambda msg, level="info": prog.append((level, msg)))

    opened = {}
    polled = []

    class FakeWM(object):
        def oauth_start(self):
            return ("ST-LIVE", "https://www.workbuddy.cn/login?platform=workbuddy&state=ST-LIVE")

        def open_url(self, url):
            opened["url"] = url
            return True

        def oauth_poll_once(self, state):
            polled.append(state)
            return {"done": True}

    real_wm = PA.WM
    real_sleep = PA.time.sleep
    PA.WM = FakeWM()
    # 关掉 3 秒轮询间隔，验证链路而不是等真实超时
    PA.time.sleep = lambda s: None
    try:
        r = PA.do_oauth()
    finally:
        PA.time.sleep = real_sleep
        PA.WM = real_wm
        PA.set_progress_hook(None)

    ck("do_oauth 返回 ok", r.get("ok") is True, r)
    ck("do_oauth 要求 reload", r.get("reload") is True, r)
    ck("浏览器收到正确授权 URL", str(opened.get("url", "")).endswith("state=ST-LIVE"), opened)
    ck("轮询用的是干净 state（不是整个 tuple）", polled and all(p == "ST-LIVE" for p in polled), polled)
    ck("进度有下发（用户能看到反应）", len(prog) >= 1, prog)


def test_stability_api():
    import panel_html

    api = panel_html.Api()
    d = api.stability()
    for k in ("sessions", "faults", "clock", "idem", "fallback"):
        ck("stability 含 %s" % k, k in d, sorted(d.keys()))
        ck(
            "stability.%s 无 error" % k,
            not (isinstance(d.get(k), dict) and d[k].get("error")),
            d.get(k),
        )
    ck("sessions 有开关字段", "on" in (d.get("sessions") or {}), d.get("sessions"))
    ck("idem 有 ttl", "ttl" in (d.get("idem") or {}), d.get("idem"))


if __name__ == "__main__":
    test_oauth_parts()
    test_do_oauth_flow()
    test_stability_api()
    print("\n==== %s ====" % ("全部通过" if not FAIL else ("失败 %d 项: %s" % (len(FAIL), FAIL))))
    sys.exit(0 if not FAIL else 1)
