# -*- coding: utf-8 -*-
"""按钮点击链路 + 积分分布内容核对。"""
import json
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

BTN = ("(function(){var b=document.getElementById('btn-top');"
       "return JSON.stringify({t:b.textContent,c:b.className});})()")

DIST = """
(function(){
  var m = document.getElementById('modal-body');
  var d = (window.SNAP && window.SNAP.dist) || null;
  return JSON.stringify({
    open: getComputedStyle(document.getElementById('modal-mask')).display !== 'none',
    cards: m.querySelectorAll('.dist-card, .dcard, .card').length,
    segs: m.querySelectorAll('.dseg, .bar, .dist-seg').length,
    h3: Array.prototype.map.call(m.querySelectorAll('h3,h4,.sub'), function(x){return x.textContent;}),
    text: (m.textContent || '').replace(/\\s+/g, ' ').slice(0, 500),
    dist_keys: d ? Object.keys(d) : null,
    buckets: d ? d.buckets : null,
    top_n: d && d.top ? d.top.length : null,
    asof: d ? d.asof : null
  });
})()
"""


def main():
    c = CDP()
    c.call("Runtime.enable")
    print("btn0  ", c.js(BTN))
    c.js("document.getElementById('btn-top').click();'x'")
    time.sleep(1.8)
    print("btn1  ", c.js(BTN), c.js("(async function(){return JSON.stringify(await API.get_flags());})()",
                                   await_promise=True))
    c.js("document.getElementById('btn-top').click();'x'")
    time.sleep(1.8)
    print("btn2  ", c.js(BTN), c.js("(async function(){return JSON.stringify(await API.get_flags());})()",
                                   await_promise=True))

    c.js("document.getElementById('btn-dist').click();'x'")
    time.sleep(1.5)
    info = c.js(DIST)
    print("dist  ", info[:1500])
    c.shot(r"D:\workmom\logs\probe_dist.png")
    c.js("closeModal();'x'")
    c.close()


if __name__ == "__main__":
    main()
