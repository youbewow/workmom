# -*- coding: utf-8 -*-
"""置顶按钮专项诊断：确认 API.set_top 是否存在、返回什么。"""
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

JS = """
(function(){
  var out = {api: (typeof window.pywebview.api), names: []};
  try { out.names = Object.keys(window.pywebview.api).filter(function(k){
      return /top|flag|config/i.test(k); }); } catch(e) { out.names = ['ERR '+e]; }
  out.apiVar = (typeof API);
  out.setTopType = (API && typeof API.set_top) || 'none';
  return JSON.stringify(out);
})()
"""

CALL = """
(async function(){
  try {
    var r = await API.set_top(%s);
    return JSON.stringify({ok:true, res:r});
  } catch (e) { return JSON.stringify({ok:false, err:String(e)}); }
})()
"""


def main():
    c = CDP()
    c.call("Runtime.enable")
    print("probe ", c.js(JS))
    print("top_on ", c.js(CALL % "true", await_promise=True))
    time.sleep(1.2)
    print("btn   ", c.js("(function(){var b=document.getElementById('btn-top');"
                        "return JSON.stringify({t:b.textContent,c:b.className});})()"))
    print("flags ", c.js("(async function(){ try { return JSON.stringify(await API.get_flags()); }"
                        " catch(e){ return 'ERR '+e; } })()", await_promise=True))
    print("top_off", c.js(CALL % "false", await_promise=True))
    time.sleep(1.0)
    print("btn2  ", c.js("(function(){var b=document.getElementById('btn-top');"
                        "return JSON.stringify({t:b.textContent,c:b.className});})()"))
    c.close()


if __name__ == "__main__":
    main()
