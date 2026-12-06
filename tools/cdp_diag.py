# -*- coding: utf-8 -*-
"""快速诊断：菜单为什么点不开、dist/summary 为什么空。"""
import json
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP


def main():
    c = CDP()
    c.call("Runtime.enable")

    def q(label, expr):
        try:
            v = c.js(expr)
        except Exception as e:
            v = "ERR " + str(e)[:200]
        print("%-22s %s" % (label, v if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False)))

    q("typeof bindMenu", "typeof bindMenu")
    q("typeof bindUI", "typeof bindUI")
    q("typeof showDist", "typeof showDist")
    q("typeof runSync", "typeof runSync")
    q("dist_data", "JSON.stringify(SNAP && SNAP.dist ? SNAP.dist : null).slice(0,300)")
    q("snap_keys", "Object.keys(SNAP||{}).join(',')")
    # 直接调 bindMenu 后点一下，看是不是绑定没生效
    q("bind_again", "(function(){try{bindMenu();return 'ok';}catch(e){return 'ERR '+e.message;}})()")
    c.js("document.getElementById('btn-more').click()")
    time.sleep(0.3)
    q("menu_after", "(function(){var m=document.getElementById('more-menu');var s=getComputedStyle(m);"
                    "return JSON.stringify({hidden:m.hasAttribute('hidden'),inline:m.style.display,display:s.display});})()")
    # 直接开菜单（绕过 click）确认 CSS 层可显示
    c.js("(function(){var m=document.getElementById('more-menu');m.hidden=false;m.removeAttribute('hidden');m.style.display='block';})()")
    time.sleep(0.3)
    q("menu_force_open", "(function(){var m=document.getElementById('more-menu');var s=getComputedStyle(m);"
                         "var r=m.getBoundingClientRect();return JSON.stringify({display:s.display,w:Math.round(r.width),h:Math.round(r.height)});})()")
    q("menu_shot", "1")
    c.shot(r"D:\workmom\logs\probe_menu_force.png")
    # credit_summary 直查后端
    q("api_credit_summary", "window.pywebview.api.credit_summary().then(function(r){return JSON.stringify(r).slice(0,400);})")
    time.sleep(0.2)
    try:
        v = c.js("window.pywebview.api.credit_summary()", await_promise=True)
        print("%-22s %s" % ("credit_summary_ret", json.dumps(v, ensure_ascii=False)[:600]))
    except Exception as e:
        print("credit_summary_ret ERR", str(e)[:400])
    c.close()


if __name__ == "__main__":
    main()
