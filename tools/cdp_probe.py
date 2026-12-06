# -*- coding: utf-8 -*-
"""面板自检探针：通过 CDP 远程调试端口，在真实 WebView2 里跑 DOM 交互验证。

用法（需先以 WORKMOM_CDP_PORT=9222 启动面板）：
    python tools\\cdp_probe.py            # 只跑基础自检
    python tools\\cdp_probe.py --shot a.png

设计原则：
- 只做读/点，不写登录态，不碰 WorkBuddy，不改数据。
- 所有结论都打一行 "SELFTEST ..."，方便日志留痕。
"""
import argparse
import json
import sys
import time

import requests
import websocket


class CDP(object):
    def __init__(self, port=9222, timeout=20):
        self.port = port
        self.timeout = timeout
        self.ws = None
        self.mid = 0
        self.target = self._pick_target()
        ws_url = self.target["webSocketDebuggerUrl"]
        self.ws = websocket.create_connection(
            ws_url, timeout=timeout,
            suppress_origin=True,
            header=["Origin: http://127.0.0.1:%d" % port],
            # 机器上开着 Clash 之类的系统代理时，websocket 会照着 http_proxy 走代理去连 127.0.0.1，
            # 结果必然超时；这里显式声明本机地址不走代理，自检才稳。
            http_proxy_host=None,
            http_no_proxy=["127.0.0.1", "localhost", "::1"],
        )

    def _pick_target(self):
        for _ in range(40):
            try:
                lst = requests.get("http://127.0.0.1:%d/json" % self.port, timeout=3).json()
                pages = [t for t in lst if t.get("type") == "page"
                         and "index.html" in (t.get("url") or "")]
                if pages:
                    return pages[0]
                pages = [t for t in lst if t.get("type") == "page"]
                if pages:
                    return pages[0]
            except Exception:
                pass
            time.sleep(0.5)
        raise RuntimeError("没找到可附加的页面 target（端口 %s）" % self.port)

    def call(self, method, **params):
        self.mid += 1
        mid = self.mid
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError("%s -> %s" % (method, msg["error"]))
                return msg.get("result") or {}
        raise RuntimeError("%s 超时" % method)

    def js(self, expr, await_promise=False):
        r = self.call("Runtime.evaluate", expression=expr, returnByValue=True,
                      awaitPromise=await_promise, userGesture=True)
        res = r.get("result") or {}
        if r.get("exceptionDetails"):
            raise RuntimeError("JS 异常: %s" % json.dumps(r["exceptionDetails"], ensure_ascii=False)[:400])
        return res.get("value")

    def shot(self, path):
        r = self.call("Page.captureScreenshot", format="png")
        import base64
        with open(path, "wb") as f:
            f.write(base64.b64decode(r["data"]))
        return path

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def probe(port=9222, shot=None):
    out = []
    c = CDP(port)

    def rec(name, value):
        out.append((name, value))
        print("SELFTEST %-24s %s" % (name, value))

    c.call("Runtime.enable")
    c.call("Page.enable")

    # 1. 页面基本状态
    rec("ready", c.js("document.readyState"))
    rec("api", c.js("typeof (window.pywebview && window.pywebview.api)"))
    rec("snap_rows", c.js("(window.SNAP && SNAP.rows) ? SNAP.rows.length : -1"))
    rec("version_foot", c.js("(document.getElementById('foot-info')||{}).textContent || ''"))

    # 2. 遮罩必须是关的（hidden + display:none + pointer-events:none）
    mask = c.js("""(function(){var m=document.getElementById('modal-mask');
      if(!m) return 'missing';
      var s=getComputedStyle(m), r=m.getBoundingClientRect();
      return JSON.stringify({hidden:m.hasAttribute('hidden'),display:s.display,
        pe:s.pointerEvents,z:s.zIndex,w:Math.round(r.width),h:Math.round(r.height)});})()""")
    rec("mask_closed", mask)

    # 3. 顶部按钮都在
    rec("buttons", c.js("""JSON.stringify(['btn-refresh','btn-dist','btn-more','btn-top','btn-old']
      .map(function(i){return i+'='+(document.getElementById(i)?1:0);}))"""))

    # 4. 点“更多”，菜单要展开
    c.js("document.getElementById('btn-more').click()")
    time.sleep(0.35)
    rec("menu_open", c.js("""(function(){var m=document.getElementById('more-menu');
      if(!m) return 'missing';
      var s=getComputedStyle(m), r=m.getBoundingClientRect();
      return JSON.stringify({cls:m.className,display:s.display,w:Math.round(r.width),
        h:Math.round(r.height),items:m.querySelectorAll('.mi').length});})()"""))
    if shot:
        rec("shot_menu", c.shot(shot))
    c.js("(function(){var b=document.getElementById('btn-more'); if(b) b.click();})()")
    time.sleep(0.25)

    # 5. 积分分布弹窗：能开，也能关（这就是老马说的“中间那个关不掉的框”）
    c.js("if (window.showDist) showDist();")
    time.sleep(0.5)
    rec("dist_open", c.js("""(function(){var m=document.getElementById('modal-mask');
      var s=getComputedStyle(m);
      return JSON.stringify({hidden:m.hasAttribute('hidden'),display:s.display,
        pe:s.pointerEvents,title:(document.getElementById('modal-title')||{}).textContent||'',
        rows:document.querySelectorAll('#modal-body table tbody tr').length});})()"""))
    c.js("if (window.closeModal) closeModal();")
    time.sleep(0.3)
    rec("dist_closed", c.js("""(function(){var m=document.getElementById('modal-mask');
      var s=getComputedStyle(m);
      return JSON.stringify({hidden:m.hasAttribute('hidden'),display:s.display,pe:s.pointerEvents});})()"""))

    # 6. 同步报表：模型清单 / 每日积分 / Token / 积分汇总 / 日志
    for key in ("models", "credit_daily", "token_stats", "credit_summary", "log"):
        ok = c.js("""(function(){try{ if(window.runSync){runSync('%s'); return 1;} }catch(e){return String(e);} return 0;})()""" % key)
        time.sleep(2.2)
        info = c.js("""(function(){var m=document.getElementById('modal-mask');
          var s=getComputedStyle(m);
          return JSON.stringify({shown:(s.display!=='none'&&!m.hasAttribute('hidden')),
            title:(document.getElementById('modal-title')||{}).textContent||'',
            rows:document.querySelectorAll('#modal-body table tbody tr').length,
            err:(document.querySelector('#modal-body .modal-empty')||{}).textContent||''});})()""")
        rec("sync_" + key, "start=%s %s" % (ok, info))
        c.js("if (window.closeModal) closeModal();")
        time.sleep(0.2)

    # 7. 置顶开关：只验证 API 返回，不改窗口形态
    rec("set_top_off", json.dumps(c.js("window.pywebview.api.set_top(false)", await_promise=True),
                                  ensure_ascii=False))

    # 8. flags 读取
    rec("flags", json.dumps(c.js("window.pywebview.api.get_flags()", await_promise=True),
                            ensure_ascii=False)[:400])

    c.close()
    print("SELFTEST done, %d checks" % len(out))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--shot", default="")
    a = ap.parse_args()
    probe(a.port, a.shot or None)


if __name__ == "__main__":
    sys.exit(main())
