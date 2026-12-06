# -*- coding: utf-8 -*-
import json
import sys
import time

sys.path.insert(0, r"D:\workmom\tools")
from cdp_probe import CDP

out = {}
c = CDP()
c.call("Runtime.enable")
expr = ("(async function(){ try { var x = await API.set_top(true);"
        " return JSON.stringify({ok:true,res:x}); } catch(e){"
        " return JSON.stringify({ok:false,err:String((e&&e.stack)||e)}); } })()")
try:
    out["raw"] = c.call("Runtime.evaluate", expression=expr, returnByValue=True,
                        awaitPromise=True, userGesture=True)
except Exception as e:
    out["raw_err"] = "%s: %s" % (type(e).__name__, e)
time.sleep(1.5)
try:
    out["btn"] = c.js("(function(){var b=document.getElementById('btn-top');"
                      "return JSON.stringify({t:b.textContent,c:b.className});})()")
    out["flags"] = c.js("(function(){try{window.pywebview.api.get_flags().then(function(r){window.__f=r;});}catch(e){window.__f='ERR '+e;}return 'sent';})()")
except Exception as e:
    out["btn_err"] = str(e)
time.sleep(1.5)
try:
    out["flag_val"] = c.js("JSON.stringify(window.__f||null)")
except Exception as e:
    out["flag_err"] = str(e)
c.close()
open(r"D:\workmom\logs\top_diag.json", "w", encoding="utf-8").write(
    json.dumps(out, ensure_ascii=False, indent=2))
print("WROTE")
