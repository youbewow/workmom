# -*- coding: utf-8 -*-
"""批2 全量验收：菜单入口 → 各弹窗数据 + 后台动作链路 + 置顶开关。"""
import json
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

MODAL = ("(function(){var m=document.getElementById('modal-mask');var t=document.getElementById('modal-title');"
         "return JSON.stringify({open:getComputedStyle(m).display!=='none',title:t.textContent,"
         "rows:document.querySelectorAll('#modal-body table.grid tbody tr').length,"
         "cards:document.querySelectorAll('#modal-body .dist-card').length,"
         "len:(document.getElementById('modal-body').textContent||'').length});})()")

STATE = ("(function(){var s=document.getElementById('status-main');"
         "return JSON.stringify({st:(s?s.textContent:''),act:!!window.ACT,busy:!!window.BUSY});})()")


def click_menu(c, act):
    return c.js("(function(){var b=document.getElementById('btn-more');b.click();"
                "var el=document.querySelector('#more-menu .mi[data-act=\"%s\"]');"
                "if(!el){document.getElementById('btn-more').click();return 'no-item';}"
                "el.click();return 'clicked';})()" % act)


def wait_modal(c, tag, limit=40):
    for i in range(limit):
        time.sleep(1)
        m = json.loads(c.js(MODAL))
        if m["open"] and (m["rows"] or m["cards"] or m["len"] > 60):
            print("%-14s %s" % (tag, json.dumps(m, ensure_ascii=False)))
            return m
    print("%-14s TIMEOUT %s" % (tag, c.js(MODAL)))
    return None


def main():
    res = {}
    c = CDP()
    c.call("Runtime.enable")

    # 1) 同步报表类
    for act in ["models", "credit_daily", "token_stats", "log"]:
        click_menu(c, act)
        wait_modal(c, act)
        c.js("closeModal();'x'")
        time.sleep(0.3)

    # 2) 积分分布
    c.js("document.getElementById('btn-dist').click();'x'")
    wait_modal(c, "dist")
    c.js("closeModal();'x'")
    time.sleep(0.3)

    # 3) 设置弹窗
    click_menu(c, "settings")
    time.sleep(1.0)
    print("settings      ", c.js("(function(){var b=document.getElementById('modal-body');"
                                 "return JSON.stringify({open:getComputedStyle(document.getElementById('modal-mask')).display!=='none',"
                                 "rows:document.querySelectorAll('#modal-body .set-row').length});})()"))
    c.js("closeModal();'x'")
    time.sleep(0.3)

    # 4) 后台动作：积分汇总（只读，但十几秒）
    before = c.js(STATE)
    click_menu(c, "credit_summary")
    time.sleep(0.8)
    print("summary_start ", before, "->", c.js(STATE))
    wait_modal(c, "credit_summary", limit=40)
    c.js("closeModal();'x'")
    time.sleep(0.5)

    # 5) 置顶开关
    r1 = c.js("(async function(){try{return JSON.stringify({r:await API.set_top(true)});}catch(e){return 'ERR '+e;}})()",
              await_promise=True)
    time.sleep(1.5)
    b1 = c.js("(function(){var b=document.getElementById('btn-top');return JSON.stringify({t:b.textContent,c:b.className});})()")
    f1 = c.js("(async function(){try{return JSON.stringify(await API.get_flags());}catch(e){return 'ERR '+e;}})()",
              await_promise=True)
    print("top_on        ", r1, b1)
    print("flags_on      ", f1)
    r2 = c.js("(async function(){try{return JSON.stringify({r:await API.set_top(false)});}catch(e){return 'ERR '+e;}})()",
              await_promise=True)
    time.sleep(1.5)
    b2 = c.js("(function(){var b=document.getElementById('btn-top');return JSON.stringify({t:b.textContent,c:b.className});})()")
    print("top_off       ", r2, b2)

    # 6) 收尾状态
    print("final         ", c.js(MODAL), c.js(STATE))
    c.shot(r"D:\workmom\logs\probe_batch2.png")
    c.close()

    open(r"D:\workmom\logs\batch2_verify.json", "w", encoding="utf-8").write(
        json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
