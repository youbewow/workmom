# -*- coding: utf-8 -*-
import json
import sys

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

c = CDP()
c.call("Runtime.enable")
print("flags", c.js("(async function(){return JSON.stringify(await API.get_flags());})()",
                    await_promise=True))
print("btn", c.js("(function(){var b=document.getElementById('btn-top');"
                  "return JSON.stringify({t:b.textContent,c:b.className});})()"))
print("mask", c.js("(function(){var m=document.getElementById('modal-mask');"
                   "return getComputedStyle(m).display;})()"))
print("ver", c.js("JSON.stringify((document.getElementById('foot-info')||{}).textContent)"))
c.close()
