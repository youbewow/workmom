# -*- coding: utf-8 -*-
"""批2 后台动作链路验收：积分汇总（只读、耗时）走 _act，看 busy → 推送 → 弹窗全链路。"""
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

STATE = ("(function(){var s=document.getElementById('status-main');"
         "return JSON.stringify({status:(s?s.textContent:''),busy:!!window.BUSY,act:!!window.ACT});})()")
MODAL = ("(function(){var m=document.getElementById('modal-mask');var t=document.getElementById('modal-title');"
         "return JSON.stringify({open:getComputedStyle(m).display!=='none',title:t.textContent,"
         "rows:document.querySelectorAll('#modal-body table.grid tbody tr').length});})()")


def main():
    c = CDP()
    c.call("Runtime.enable")
    print("before  ", c.js(STATE))

    print("click   ", c.js("(function(){document.getElementById('btn-more').click();"
                          "var el=document.querySelector('#more-menu .mi[data-act=\"credit_summary\"]');"
                          "if(!el)return 'no-item';el.click();return 'clicked';})()"))
    time.sleep(1.0)
    print("busy    ", c.js(STATE))

    for i in range(30):
        time.sleep(2)
        st = c.js(STATE)
        md = c.js(MODAL)
        print("t=%2ds %s %s" % ((i + 1) * 2, st, md))
        if '"act":false' in st and '"busy":false' in st:
            break
    c.shot(r"D:\workmom\logs\probe_summary.png")

    # 置顶按钮
    print("top_click", c.js("(function(){var b=document.getElementById('btn-top');b.click();return 'ok';})()"))
    time.sleep(1.5)
    print("top_state", c.js("(function(){var b=document.getElementById('btn-top');"
                           "return JSON.stringify({txt:b.textContent,cls:b.className});})()"))
    print("top_back ", c.js("window.pywebview.api.get_flags().then(function(r){window.__f=r;});'async'"))
    time.sleep(1.5)
    print("flags    ", c.js("JSON.stringify(window.__f||null)"))
    # 复原：不置顶
    c.js("document.getElementById('btn-top').click();'done'")
    time.sleep(1.0)
    print("top_back2", c.js("(function(){var b=document.getElementById('btn-top');"
                           "return JSON.stringify({txt:b.textContent,cls:b.className});})()"))
    c.close()


if __name__ == "__main__":
    main()
