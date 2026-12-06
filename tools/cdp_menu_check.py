# -*- coding: utf-8 -*-
"""菜单开合专项诊断：确认 bindMenu 是否真的绑上、第一次点击是否生效。"""
import json
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

JS_STATE = ("(function(){var m=document.getElementById('more-menu');var s=getComputedStyle(m);"
            "return JSON.stringify({hasHidden:m.hasAttribute('hidden'),inline:m.style.display,"
            "display:s.display,w:Math.round(m.getBoundingClientRect().width),bound:!!window.__menuBound});})()")


def main():
    c = CDP()
    c.call("Runtime.enable")
    print("before       ", c.js(JS_STATE))
    print("menuBound    ", c.js("!!window.__menuBound"))

    # 直接在页面内挂探针，看 handler 到哪一步
    c.js("window.__clicks=[];document.getElementById('btn-more').addEventListener('click',"
         "function(){window.__clicks.push('probe');},true);")
    c.js("document.getElementById('btn-more').click()")
    time.sleep(0.35)
    print("after_click1 ", c.js(JS_STATE))
    print("clicks       ", c.js("JSON.stringify(window.__clicks)"))
    print("items_vis    ", c.js("(function(){var a=document.querySelectorAll('#more-menu .mi');var n=0;"
                               "for(var i=0;i<a.length;i++){if(a[i].getBoundingClientRect().height>0)n++;}return n;})()"))
    c.shot(r"D:\workmom\logs\probe_menu1.png")

    c.js("document.getElementById('btn-more').click()")
    time.sleep(0.35)
    print("after_click2 ", c.js(JS_STATE))

    # 点菜单里的“领今日积分”之前先看菜单项结构
    print("first_item   ", c.js("JSON.stringify((document.querySelector('#more-menu .mi')||{}).dataset||null)"))
    c.close()


if __name__ == "__main__":
    main()
