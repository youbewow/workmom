# -*- coding: utf-8 -*-
"""补验两处：设置控件真实值（要在弹窗还开着时读）、积分汇总后台动作长等待。"""
import json
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP


def main():
    c = CDP()
    c.call("Runtime.enable")

    def clean():
        c.js("if(window.forceCloseAll)forceCloseAll();")
        c.js("(function(){var m=document.getElementById('more-menu');if(m){m.style.display='none';m.hidden=true;}})()")
        time.sleep(0.25)

    def click(act):
        clean()
        c.js("(function(){var m=document.getElementById('more-menu');"
             "if(getComputedStyle(m).display!=='block'||m.hidden){document.getElementById('btn-more').click();}})()")
        time.sleep(0.3)
        c.js("(function(){var el=document.querySelector('#more-menu .mi[data-act=\"%s\"]');if(el)el.click();})()" % act)
        c.js("(function(){var m=document.getElementById('more-menu');if(m){m.style.display='none';m.hidden=true;}})()")

    # A. 设置控件真实值
    click("settings")
    time.sleep(1.2)
    info = json.loads(c.js(
        "JSON.stringify({autorf:!!(document.getElementById('cfg-autorf')||{}).checked,"
        "secs:(document.getElementById('cfg-secs')||{}).value,"
        "autoclaim:!!(document.getElementById('cfg-autoclaim')||{}).checked,"
        "ontop:!!(document.getElementById('cfg-ontop')||{}).checked,"
        "sweepauto:!!(document.getElementById('cfg-sweepauto')||{}).checked,"
        "keepmodel:(document.getElementById('cfg-keepmodel')||{}).value,"
        "probe:(document.getElementById('cfg-probe')||{}).value,"
        "FLAGS:(window.FLAGS||{})})"))
    print("设置控件(弹窗开着时) %s" % json.dumps(info, ensure_ascii=False))
    c.shot(r"D:\workmom\logs\v_settings.png")
    c.js("document.getElementById('modal-close').click()")
    time.sleep(0.3)

    # B. 积分汇总：长等待
    click("credit_summary")
    t0 = time.time()
    last = None
    got = False
    while time.time() - t0 < 90:
        s = json.loads(c.js("(function(){return JSON.stringify({act:(typeof ACT!=='undefined')?ACT:null,"
                            "open:(getComputedStyle(document.getElementById('modal-mask')).display!=='none'),"
                            "title:(document.getElementById('modal-title')||{}).textContent,"
                            "rows:document.querySelectorAll('#modal-body table.grid tbody tr').length,"
                            "status:(document.getElementById('status')||{}).textContent});})()"))
        if s != last:
            print("  %4.1fs %s" % (time.time() - t0, json.dumps(s, ensure_ascii=False)))
            last = s
        if s["open"] and not s["act"] and s["rows"] > 0:
            got = True
            break
        time.sleep(1.0)
    print("积分汇总拿到表格 = %s，耗时 %.1fs" % (got, time.time() - t0))
    c.js("document.getElementById('modal-close').click()")
    time.sleep(0.3)
    print("关闭后 mask=%s" % c.js("getComputedStyle(document.getElementById('modal-mask')).display"))
    c.close()


if __name__ == "__main__":
    main()
