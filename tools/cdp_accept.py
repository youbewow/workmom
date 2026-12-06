# -*- coding: utf-8 -*-
"""批2 验收：菜单项 → 各报表弹窗真实渲染（不触发有副作用的动作）。"""
import json
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

MODAL = ("(function(){var m=document.getElementById('modal-mask');var s=getComputedStyle(m);"
         "var t=document.getElementById('modal-title');var b=document.getElementById('modal-body');"
         "return JSON.stringify({open:s.display!=='none',title:(t.textContent||''),"
         "len:(b.innerHTML||'').length,rows:document.querySelectorAll('#modal-body table.grid tbody tr').length,"
         "cards:document.querySelectorAll('#modal-body .dist-row').length,"
         "setrows:document.querySelectorAll('#modal-body .set-row').length});})()")


def main():
    c = CDP()
    c.call("Runtime.enable")

    def click_item(act):
        c.js("document.getElementById('btn-more').click()")
        time.sleep(0.2)
        ok = c.js("(function(){var el=document.querySelector('#more-menu .mi[data-act=\"%s\"]');"
                  "if(!el)return 'no-item';el.click();return 'clicked';})()" % act)
        return ok

    for act in ["dist", "models", "credit_daily", "token_stats", "settings", "log"]:
        r = click_item(act)
        time.sleep(1.2 if act in ("models",) else 0.7)
        print("%-14s %-9s %s" % (act, r, c.js(MODAL)))
        if act == "settings":
            c.shot(r"D:\workmom\logs\probe_settings.png")
        c.js("document.getElementById('modal-close').click()")
        time.sleep(0.2)
        print("%-14s closed   %s" % ("", c.js(MODAL)))

    # 菜单关掉后遮罩必须彻底不拦操作
    print("final_mask  ", c.js(MODAL))
    # 置顶按钮可点、状态一致
    print("top_btn     ", c.js("(function(){var b=document.getElementById('btn-top');"
                              "return JSON.stringify({txt:b.textContent,cls:b.className});})()"))
    # 自动刷新是否在跑
    print("auto_info   ", c.js("document.getElementById('auto-info').textContent"))
    c.shot(r"D:\workmom\logs\probe_final.png")
    c.close()


if __name__ == "__main__":
    main()
