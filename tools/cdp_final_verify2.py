# -*- coding: utf-8 -*-
"""批2 + 批3 全量验收（0.8.4）— 修正时序版

要点：
- 每个动作前 forceCloseAll 清干净，菜单只在确实关着时才点 btn-more
- credit_summary 是后台动作：轮询等 ACT 结束 + 弹窗打开再读
- 危险动作只点"算了"，让动作绝不真跑
- 有副作用无确认的项只验存在性
"""
import json
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

OUT = r"D:\mws\mws\User\oAN1i2caFMcTruG3K2doF7FZh9c0\workspace\conv_0708509f4ee14109a5b7ea4733fb07eb\output"
MODAL = ("(function(){var m=document.getElementById('modal-mask');var s=getComputedStyle(m);"
         "var t=document.getElementById('modal-title');var b=document.getElementById('modal-body');"
         "return JSON.stringify({open:s.display!=='none',title:(t.textContent||''),"
         "rows:document.querySelectorAll('#modal-body table.grid tbody tr').length,"
         "cards:document.querySelectorAll('#modal-body .dist-row').length,"
         "sum:document.querySelectorAll('#modal-body .modal-sum').length,"
         "setrows:document.querySelectorAll('#modal-body .set-row').length,"
         "confirm:!!document.querySelector('#modal-body .confirm-row')});})()")
STATE = ("(function(){return JSON.stringify({act:(typeof ACT!=='undefined')?ACT:null,"
         "open:(getComputedStyle(document.getElementById('modal-mask')).display!=='none'),"
         "menuOpen:(document.getElementById('more-menu').style.display==='block')});})()")

READONLY = ["models", "credit_daily", "token_stats", "dist", "settings", "log"]
NEEDCONFIRM = ["claim", "growth", "cat_depart", "cat_claim", "keepchat", "restart_wb", "sweep_hard"]
SIDEONLY = ["refresh_models", "model_check", "sweep", "oauth"]

def main():
    c = CDP()
    c.call("Runtime.enable")
    res = {"readonly": [], "confirm": [], "present": [], "final": {}}

    def clean():
        c.js("if(window.forceCloseAll)forceCloseAll();")
        c.js("(function(){var m=document.getElementById('more-menu');if(m){m.style.display='none';m.hidden=true;}})()")
        time.sleep(0.25)

    def open_menu():
        c.js("(function(){var m=document.getElementById('more-menu');"
             "if(getComputedStyle(m).display!=='block'||m.hidden){document.getElementById('btn-more').click();}})()")
        time.sleep(0.3)

    def click_item(act):
        clean(); open_menu()
        r = c.js("(function(){var el=document.querySelector('#more-menu .mi[data-act=\"%s\"]');"
                 "if(!el)return 'no-item';el.click();return 'ok';})()" % act)
        # 点完先把菜单收掉，别让它跟弹窗叠在一起干扰判定
        c.js("(function(){var m=document.getElementById('more-menu');if(m){m.style.display='none';m.hidden=true;}})()")
        return r

    def wait_modal(timeout=25, step=0.4):
        t0 = time.time()
        while time.time() - t0 < timeout:
            s = json.loads(c.js(STATE))
            if s["open"] and not s["act"]:
                return s
            time.sleep(step)
        return json.loads(c.js(STATE))

    def close_modal():
        c.js("document.getElementById('modal-close').click()")
        time.sleep(0.3)
        m = json.loads(c.js(MODAL))
        return not m["open"]

    # 1. 菜单清单
    clean(); open_menu()
    acts = json.loads(c.js("JSON.stringify(Array.from(document.querySelectorAll('#more-menu .mi')).map(function(e){return e.dataset.act;}))"))
    res["menu_acts"] = acts
    print("菜单项 %d 个：%s" % (len(acts), ",".join(acts)))
    clean()
    missing = [k for k in (READONLY + NEEDCONFIRM + SIDEONLY) if k not in acts]
    print("缺项：%s" % (missing or "无"))

    # 2. 只读项
    for act in READONLY:
        r = click_item(act)
        time.sleep(1.0)
        m = json.loads(c.js(MODAL))
        if act in ("dist", "log") and not m["open"]:
            m = json.loads(c.js(MODAL))
        ok_close = close_modal()
        print("%-13s %-4s open=%-5s title=%-18s rows=%-3d cards=%-3d setrows=%-2d close=%s"
              % (act, r, m["open"], m["title"][:18], m["rows"], m["cards"], m["setrows"], ok_close))
        res["readonly"].append({"act": act, "modal": m, "closed": ok_close})
        if act == "settings" and m["open"]:
            info = json.loads(c.js("JSON.stringify({autorf:!!(document.getElementById('cfg-autorf')||{}).checked,"
                                   "secs:(document.getElementById('cfg-secs')||{}).value,"
                                   "autoclaim:!!(document.getElementById('cfg-autoclaim')||{}).checked,"
                                   "ontop:!!(document.getElementById('cfg-ontop')||{}).checked,"
                                   "sweepauto:!!(document.getElementById('cfg-sweepauto')||{}).checked,"
                                   "keepmodel:(document.getElementById('cfg-keepmodel')||{}).value})"))
            print("    设置控件 %s" % info)
            res["settings"] = info

    # 3. 后台动作：积分汇总
    r = click_item("credit_summary")
    st = wait_modal()
    m = json.loads(c.js(MODAL))
    print("credit_summary %-4s open=%-5s title=%-18s rows=%-3d (后台动作，等 ACT 结束)" % (r, m["open"], m["title"][:18], m["rows"]))
    res["readonly"].append({"act": "credit_summary", "modal": m, "closed": close_modal()})

    # 4. 积分分布内容细看（这是用户问的那个框）
    r = click_item("dist")
    time.sleep(1.2)
    detail = json.loads(c.js("(function(){var b=document.getElementById('modal-body');"
                             "return JSON.stringify({title:document.getElementById('modal-title').textContent,"
                             "heads:Array.from(b.querySelectorAll('h4')).map(function(h){return h.textContent;}),"
                             "cards:Array.from(b.querySelectorAll('.dist-row')).map(function(e){return e.textContent.replace(/\\s+/g,' ').trim();}).slice(0,8),"
                             "txt:b.textContent.replace(/\\s+/g,' ').trim().slice(0,600)});})()"))
    print("dist 标题=%s" % detail["title"])
    print("dist 小标题=%s" % detail["heads"])
    print("dist 卡片=%s" % detail["cards"][:6])
    c.shot(OUT + r"\workmom_积分到账分布弹窗_0.8.4.png")
    res["dist_detail"] = detail
    close_modal()

    # 5. 危险动作确认
    for act in NEEDCONFIRM:
        r = click_item(act)
        time.sleep(0.9)
        m = json.loads(c.js(MODAL))
        btns = json.loads(c.js("JSON.stringify(Array.from(document.querySelectorAll('#modal-body .confirm-row .btn')).map(function(b){return b.textContent;}))"))
        c.js("(function(){var bs=document.querySelectorAll('#modal-body .confirm-row .btn');if(bs.length>1)bs[1].click();})()")
        time.sleep(0.35)
        m2 = json.loads(c.js(MODAL))
        print("%-12s %-4s confirm=%-5s %-18s btns=%s 取消后open=%s"
              % (act, r, m["confirm"], m["title"][:18], btns, m2["open"]))
        res["confirm"].append({"act": act, "confirm_shown": m["confirm"], "title": m["title"],
                               "btns": btns, "closed_after_cancel": not m2["open"]})
        if m2["open"]:
            close_modal()

    # 6. 有副作用无确认项：只验存在
    for act in SIDEONLY:
        p = c.js("(function(){return !!document.querySelector('#more-menu .mi[data-act=\"%s\"]');})()" % act)
        res["present"].append({"act": act, "present": p})
        print("%-14s 菜单存在=%s（会真跑，未点击）" % (act, p))

    # 7. 设置保存链路 + 复位
    click_item("settings"); time.sleep(1.1)
    c.js("(function(){document.getElementById('cfg-secs').value='150';document.getElementById('cfg-save').click();})()")
    time.sleep(2.5)
    after = json.loads(c.js("JSON.stringify({open:(getComputedStyle(document.getElementById('modal-mask')).display!=='none'),"
                            "auto:(document.getElementById('auto-info')||{}).textContent,"
                            "flagSecs:(window.FLAGS||{}).auto_refresh_secs})"))
    print("保存 secs=150 → %s" % after)
    if after["open"]:
        close_modal()
    click_item("settings"); time.sleep(1.1)
    c.js("(function(){document.getElementById('cfg-secs').value='120';document.getElementById('cfg-save').click();})()")
    time.sleep(2.5)
    back = json.loads(c.js("JSON.stringify({auto:(document.getElementById('auto-info')||{}).textContent,"
                           "flagSecs:(window.FLAGS||{}).auto_refresh_secs})"))
    print("复位 secs=120 → %s" % back)
    res["settings_save"] = {"after": after, "back": back}

    # 8. 终态 + 截图
    clean()
    fin = json.loads(c.js("JSON.stringify({mask:(getComputedStyle(document.getElementById('modal-mask')).display),"
                          "maskHidden:document.getElementById('modal-mask').hidden,"
                          "top:(document.getElementById('btn-top')||{}).textContent,"
                          "topCls:(document.getElementById('btn-top')||{}).className,"
                          "auto:(document.getElementById('auto-info')||{}).textContent,"
                          "ver:(document.querySelector('.foot .ver')||document.getElementById('foot-ver')||{}).textContent,"
                          "acct:document.querySelectorAll('#acct-body tr').length,"
                          "models:document.querySelectorAll('#model-body tr').length,"
                          "flags:(window.FLAGS||{})})"))
    print("终态 %s" % json.dumps(fin, ensure_ascii=False))
    res["final"] = fin
    time.sleep(0.5)
    c.shot(OUT + r"\workmom_面板终态_0.8.4.png")
    c.close()

    with open(OUT + r"\batch23_verify.json", "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)
    print("JSON → output\\batch23_verify.json")

if __name__ == "__main__":
    main()
