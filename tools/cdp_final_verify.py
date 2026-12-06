# -*- coding: utf-8 -*-
"""批2 + 批3 全量验收（0.8.4）

只做事：
- 只读报表项：真点开、读行数、关掉
- 危险动作项：点开确认弹窗、点"算了"，绝不让动作真跑
- 有副作用且无确认的项（刷新模型/体检/巡检/授权）：只检查菜单里在不在，不点
- 设置弹窗：读一遍控件，改刷新间隔再改回来，验证保存链路 + 置顶开关不影响
- 最后一屏截图 + 遮罩/置顶/自动刷新状态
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
         "setrows:document.querySelectorAll('#modal-body .set-row').length,"
         "confirm:!!document.querySelector('#modal-body .confirm-row')});})()")

READONLY = ["models", "credit_daily", "token_stats", "credit_summary", "dist", "settings", "log"]
NEEDCONFIRM = ["claim", "growth", "cat_depart", "cat_claim", "keepchat", "restart_wb", "sweep_hard"]
SIDEONLY = ["refresh_models", "model_check", "sweep", "oauth"]

def main():
    c = CDP()
    c.call("Runtime.enable")
    res = {"readonly": [], "confirm": [], "present": [], "settings": {}, "final": {}}

    # 1. 菜单项清单
    c.js("document.getElementById('btn-more').click()")
    time.sleep(0.3)
    acts = json.loads(c.js("JSON.stringify(Array.from(document.querySelectorAll('#more-menu .mi')).map(function(e){return e.dataset.act;}))"))
    res["menu_acts"] = acts
    print("菜单项 %d 个：%s" % (len(acts), ",".join(acts)))
    c.js("document.getElementById('btn-more').click()")   # 关菜单
    time.sleep(0.2)
    missing = [k for k in (READONLY + NEEDCONFIRM + SIDEONLY) if k not in acts]
    if missing:
        print("!! 菜单缺项：%s" % missing)

    def open_item(act):
        c.js("document.getElementById('btn-more').click()")
        time.sleep(0.25)
        r = c.js("(function(){var el=document.querySelector('#more-menu .mi[data-act=\"%s\"]');"
                 "if(!el)return 'no-item';el.click();return 'ok';})()" % act)
        return r

    def close():
        c.js("document.getElementById('modal-close').click()")
        time.sleep(0.25)
        m = json.loads(c.js(MODAL))
        return not m["open"]

    # 2. 只读项真点
    for act in READONLY:
        r = open_item(act)
        time.sleep(1.6 if act in ("models", "credit_summary", "log") else 0.9)
        m = json.loads(c.js(MODAL))
        ok_close = close()
        line = "%-15s %-4s open=%-5s title=%-18s rows=%-3d cards=%-2d setrows=%-2d close=%s" % (
            act, r, m["open"], m["title"][:18], m["rows"], m["cards"], m["setrows"], ok_close)
        print(line)
        res["readonly"].append({"act": act, "modal": m, "closed": ok_close})

        if act == "settings":
            c.js("document.getElementById('btn-more').click()")
            time.sleep(0.25)
            c.js("document.querySelector('#more-menu .mi[data-act=\"settings\"]').click()")
            time.sleep(0.8)
            c.shot(OUT + r"\workmom_设置弹窗_0.8.4.png")
            info = json.loads(c.js("JSON.stringify({autorf:!!(document.getElementById('cfg-autorf')||{}).checked,"
                                   "secs:(document.getElementById('cfg-secs')||{}).value,"
                                   "autoclaim:!!(document.getElementById('cfg-autoclaim')||{}).checked,"
                                   "ontop:!!(document.getElementById('cfg-ontop')||{}).checked,"
                                   "sweepauto:!!(document.getElementById('cfg-sweepauto')||{}).checked})"))
            print("设置控件     %s" % info)
            res["settings"] = info
            close()

    # 3. 危险动作：只看确认弹窗，点"算了"
    for act in NEEDCONFIRM:
        r = open_item(act)
        time.sleep(0.8)
        m = json.loads(c.js(MODAL))
        btns = json.loads(c.js("JSON.stringify(Array.from(document.querySelectorAll('#modal-body .confirm-row .btn')).map(function(b){return b.textContent;}))"))
        c.js("(function(){var bs=document.querySelectorAll('#modal-body .confirm-row .btn');"
             "if(bs.length>1)bs[1].click();})()")
        time.sleep(0.3)
        m2 = json.loads(c.js(MODAL))
        line = "%-15s %-4s confirm=%-5s title=%-16s btns=%s 取消后open=%s" % (
            act, r, m["confirm"], m["title"][:16], btns, m2["open"])
        print(line)
        res["confirm"].append({"act": act, "confirm_shown": m["confirm"], "title": m["title"],
                               "btns": btns, "closed_after_cancel": not m2["open"]})
        if m2["open"]:
            close()

    # 4. 有副作用无确认项：只查在不在
    for act in SIDEONLY:
        present = c.js("(function(){return !!document.querySelector('#more-menu .mi[data-act=\"%s\"]');})()" % act)
        res["present"].append({"act": act, "present": present})
        print("%-15s 菜单存在=%s（有副作用，未点击）" % (act, present))

    # 5. 设置保存链路：改刷新间隔 → 保存 → 复位
    open_item("settings")
    time.sleep(0.9)
    before = json.loads(c.js(MODAL))
    c.js("(function(){document.getElementById('cfg-secs').value='150';document.getElementById('cfg-save').click();})()")
    time.sleep(2.0)
    after = json.loads(c.js("JSON.stringify({open:(getComputedStyle(document.getElementById('modal-mask')).display!=='none'),"
                            "auto:(document.getElementById('auto-info')||{}).textContent,"
                            "status:(document.getElementById('status')||{}).textContent})"))
    print("保存链路     secs=150 保存后 %s" % after)
    if after["open"]:
        close()
    # 复位成 120
    open_item("settings")
    time.sleep(0.9)
    c.js("(function(){document.getElementById('cfg-secs').value='120';document.getElementById('cfg-save').click();})()")
    time.sleep(2.2)
    print("复位         %s" % c.js("document.getElementById('auto-info').textContent"))

    # 6. 终态
    fin = json.loads(c.js("JSON.stringify({mask:(getComputedStyle(document.getElementById('modal-mask')).display),"
                          "maskHidden:document.getElementById('modal-mask').hidden,"
                          "top:(document.getElementById('btn-top')||{}).textContent,"
                          "topCls:(document.getElementById('btn-top')||{}).className,"
                          "auto:(document.getElementById('auto-info')||{}).textContent,"
                          "ver:(document.getElementById('foot-ver')||{}).textContent,"
                          "rows:document.querySelectorAll('#acc-body tr').length,"
                          "models:document.querySelectorAll('#model-body tr').length})"))
    print("终态         %s" % fin)
    res["final"] = fin
    c.shot(OUT + r"\workmom_面板终态_0.8.4.png")
    res["settings_save"] = {"before": before, "after": after}
    c.close()

    with open(OUT + r"\batch23_verify.json", "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)
    print("JSON 写入 output\\batch23_verify.json")

if __name__ == "__main__":
    main()
