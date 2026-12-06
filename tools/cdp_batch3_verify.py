# -*- coding: utf-8 -*-
"""批3 验收：二次确认弹窗、置顶持久化、自动刷新、菜单项齐全、遮罩常闭。"""
import json
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

MODAL = ("(function(){var m=document.getElementById('modal-mask');"
         "return JSON.stringify({open:getComputedStyle(m).display!=='none',"
         "title:document.getElementById('modal-title').textContent,"
         "btns:Array.prototype.map.call(document.querySelectorAll('#modal-body .confirm-row .btn'),"
         "function(b){return b.textContent;}),"
         "note:(document.querySelector('#modal-body .modal-note')||{}).textContent||''});})()")


def open_menu(c, act):
    return c.js("(function(){var b=document.getElementById('btn-more');b.click();"
                "var el=document.querySelector('#more-menu .mi[data-act=\"%s\"]');"
                "if(!el){b.click();return 'no-item';}el.click();return 'clicked';})()" % act)


def main():
    c = CDP()
    c.call("Runtime.enable")

    # 菜单项清单
    c.js("document.getElementById('btn-more').click();'x'")
    time.sleep(0.6)
    acts = c.js("JSON.stringify(Array.prototype.map.call(document.querySelectorAll('#more-menu .mi'),"
                "function(e){return e.dataset.act;}))")
    print("menu_items    ", acts)
    c.js("document.getElementById('btn-more').click();'x'")
    time.sleep(0.3)

    # 危险动作 → 出确认框，但不执行
    for act in ["keepchat", "restart_wb", "sweep_hard", "claim"]:
        print("click         ", act, open_menu(c, act))
        time.sleep(0.7)
        print("confirm       ", c.js(MODAL)[:300])
        c.js("(function(){var n=document.getElementById('cf-no');if(n)n.click();return 'x';})()")
        time.sleep(0.4)
        print("after_cancel  ", c.js(MODAL)[:160])

    # 只读动作不该出确认框
    print("click_readonly", open_menu(c, "credit_summary"))
    time.sleep(0.6)
    print("readonly_modal", c.js(MODAL)[:200])
    time.sleep(8)
    c.js("closeModal();'x'")

    # 置顶持久化：开 → 重启后面板应仍置顶
    print("set_top_on    ", c.js("(async function(){return JSON.stringify(await API.set_top(true));})()",
                                 await_promise=True))
    time.sleep(1.0)
    print("flags         ", c.js("(async function(){return JSON.stringify(await API.get_flags());})()",
                                 await_promise=True))

    # 自动刷新倒计时
    print("auto_info     ", c.js("JSON.stringify((document.getElementById('auto-info')||{}).textContent)"))
    time.sleep(3.5)
    print("auto_info_3s  ", c.js("JSON.stringify((document.getElementById('auto-info')||{}).textContent)"))

    print("mask_final    ", c.js(MODAL)[:140])
    c.shot(r"D:\workmom\logs\probe_batch3.png")
    c.close()


if __name__ == "__main__":
    main()
