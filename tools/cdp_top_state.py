# -*- coding: utf-8 -*-
import sys

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

c = CDP()
c.call("Runtime.enable")
print("FLAGS", c.js("JSON.stringify(window.FLAGS||null)"))
print("btn  ", c.js("(function(){var b=document.getElementById('btn-top');"
                    "return JSON.stringify({t:b.textContent,c:b.className});})()"))
print("api  ", c.js("(async function(){return JSON.stringify(await API.get_flags());})()",
                    await_promise=True))
print("reapply", c.js("(function(){syncTopBtn();return document.getElementById('btn-top').textContent;})()"))
c.close()
