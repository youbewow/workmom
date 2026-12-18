/* workmom HTML 面板 0.8.0 批1
   前端只做渲染与交互，所有数据来自 Python 进程内 api.get_snapshot()，
   不调 HTTP、不读文件、不碰客户端。 */
"use strict";

var API = null;              // window.pywebview.api
var SNAP = null;             // 最近一次快照
var BUSY = false;            // 刷新/切号互斥
var SNAP_AT = 0;             // 上次拿到数据的时间戳
var beatTimer = null;
var stateTimer = null;

/* ---------------------------------------------------------------- 工具 */
function $(id) { return document.getElementById(id); }
function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
function setStatus(text, kind) {
  var el = $("status-main");
  el.textContent = text || "";
  el.className = "status" + (kind ? " " + kind : "");
}
function toast(text, kind, ms) {
  var w = $("toast-wrap");
  var d = document.createElement("div");
  d.className = "toast" + (kind ? " " + kind : "");
  d.textContent = text;
  w.appendChild(d);
  setTimeout(function () {
    d.style.opacity = "0";
    d.style.transition = "opacity .25s";
    setTimeout(function () { if (d.parentNode) w.removeChild(d); }, 260);
  }, ms || 5200);
}
function pushLog(msg) {           // 前端异常转发给 Python 日志
  try { if (API && API.log) API.log(String(msg)); } catch (e) {}
}

/* 全局错误兜底：任何 JS 报错都进 logs/panel_html.log，不再"报错不可见" */
window.onerror = function (msg, src, line, col, err) {
  pushLog("[js-error] " + msg + " @" + (src || "?") + ":" + line + ":" + col +
          (err && err.stack ? "\n" + err.stack : ""));
  setStatus("界面脚本报错：" + msg, "err");
  return false;
};
window.addEventListener("unhandledrejection", function (ev) {
  var r = ev.reason;
  pushLog("[js-reject] " + (r && r.stack ? r.stack : String(r)));
});

/* ---------------------------------------------------------------- 启动 */
function boot() {
  API = window.pywebview.api;
  bindUI();
  setStatus("正在读取数据…", "warn");
  reloadAll("首次加载");
  startHeartbeat();
}

function whenReady(fn) {
  if (window.pywebview && window.pywebview.api) { fn(); return; }
  window.addEventListener("pywebviewready", fn, { once: true });
  // 兜底：某些版本事件早于脚本执行
  var n = 0;
  var t = setInterval(function () {
    n++;
    if (window.pywebview && window.pywebview.api) { clearInterval(t); fn(); }
    else if (n > 120) { clearInterval(t); setStatus("pywebview 桥没起来，界面拿不到数据（看 logs/panel_html.log）", "err"); }
  }, 250);
}

/* ---------------------------------------------------------------- 心跳 */
function startHeartbeat() {
  beatTimer = setInterval(function () {
    try { if (API && API.heartbeat) API.heartbeat(); } catch (e) {}
  }, 2000);
  /* 2026-12-19：窗口切到后台时浏览器会把 setInterval 节流，切回来那一刻
     后端 watchdog 可能刚好判定"心跳断了"就把界面 reload 掉。这里在
     visibility/focus 恢复时立刻补一跳。 */
  function beatNow() {
    try { if (API && API.heartbeat) API.heartbeat(); } catch (e) {}
  }
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) beatNow();
  });
  window.addEventListener("focus", beatNow);
}

/* ---------------------------------------------------------------- 取数 */
function setBusyUI(on) {
  var btn = $("btn-refresh");
  if (!btn) return;
  btn.disabled = !!on;
  btn.textContent = on ? "刷新中…" : "立即刷新";
}

/* 后台刷新完成：Python 用 evaluate_js 调这里，把新快照推过来。
   这样窗口不用等 10 秒联网，先显示上次快照，好了自动换新的。 */
window.__push = function (payload) {
  try {
    if (!payload || typeof payload !== "object") return;
    if (payload.type === "snapshot" && payload.snapshot) {
      var s = payload.snapshot;
      render(s);
      if (payload.partial) {
        /* 0.9.11：手动刷新先垫一帧上次快照，界面立刻有数看，真实数据随后覆盖。
           这里不动 BUSY / 按钮，避免看起来像已经刷新完成。 */
        setStatus("正在刷新… 先显示 " + (s.fetched_at || "上次缓存") + " 的数据", "warn");
        return;
      }
      SNAP_AT = Date.now();
      BUSY = false;
      setBusyUI(false);
      setStatus("✔ 已刷新 " + (s.fetched_at || "") + " · 账号 " +
                ((s.rows || []).length) + " 个 · 模型 " +
                ((s.models || []).length) + " 个", "ok");
    } else if (payload.type === "notice") {
      // 长耗时动作的中间进度（如无感登录轮询）。不进 toast 栈，只写状态栏 + 日志，
      // 免得刷屏；保证用户能看见「确实在跑」而不是点了没反应。
      var lv = payload.level === "warn" || payload.level === "err" ? payload.level : "warn";
      setStatus(String(payload.msg || ""), lv);
      pushLog("[进度] " + String(payload.msg || ""));
    } else if (payload.type === "action") {
      // 批2：后台动作的结果回来了
      ACT = false;
      setActionUI(false);
      // 一键反代：后台接入/断开跑完了，解锁卡片并按最新状态重画
      if (String(payload.key || "").indexOf("relay_") === 0) {
        RELAY_BUSY = "";
        var rmask = $("relay-mask");
        if (rmask && !rmask.hidden) loadRelay();
      }
      var ok = !!payload.ok;
      if (payload.msg) {
        setStatus((ok ? "✔ " : "✘ ") + payload.msg, ok ? "ok" : "err");
        toast(payload.msg, ok ? "ok" : "err", ok ? 7000 : 11000);
      }
      if (payload.payload) showTablePayload(payload.payload);
      if (payload.reload) setTimeout(function () { reloadAll("动作后同步"); }, 500);
    } else if (payload.type === "error") {
      BUSY = false;
      ACT = false;
      setBusyUI(false);
      setActionUI(false);
      setStatus("刷新失败：" + payload.error + "（看 logs/panel_html.log）", "err");
      toast("刷新失败：" + payload.error, "err", 9000);
    }
  } catch (e) {
    pushLog("[push] 渲染推送失败 " + (e && e.stack ? e.stack : e));
  }
};

function reloadAll(reason) {
  if (BUSY) { toast("上一次还在拉，等它推过来", "warn"); return; }
  BUSY = true;
  setBusyUI(true);
  SNAP_AT = Date.now();
  var why = reason || "手动";
  setStatus("正在刷新…（" + why + "）· 先显示上次数据，最新的好了自动换", "warn");
  API.refresh(reason === "自动" ? "auto" : "manual").then(function (res) {
    if (res && res.snapshot) {
      render(res.snapshot);
      setStatus("正在刷新…（" + why + "）· 当前显示 " +
                (res.snapshot.fetched_at || "上次缓存") +
                "，最新的好了自动换", "warn");
    } else {
      setStatus("首次启动，没有缓存，正在联网取数…", "warn");
    }
    if (res && res.started === false) {
      toast("后台已经有一轮在拉了，等它推过来就行", "warn");
    }
  }).catch(function (e) {
    pushLog("[refresh] " + (e && e.stack ? e.stack : e));
    BUSY = false;
    setBusyUI(false);
    setStatus("刷新异常：" + e + "（看 logs/panel_html.log）", "err");
  });
  // 兜底：25 秒还没收到推送（后台线程挂了或推送失败），解锁让人能再点
  setTimeout(function () {
    if (BUSY) {
      BUSY = false;
      setBusyUI(false);
      setStatus("等太久了，没收到新数据。点「立即刷新」重试，或看 logs/panel_html.log", "err");
      toast("后台刷新超时（25s 没收到推送）", "err", 9000);
    }
  }, 25000);
}

/* ---------------------------------------------------------------- 渲染 */
function render(s) {
  SNAP = s;
  // 顶部版本号：跟后端 VERSION 走，别再在 index.html 里写死（以前一直写死 0.8.1，看着像没升级）
  var verEl = $("app-ver");
  if (verEl && s.ver) verEl.textContent = s.ver;
  // 顶部
  var nowEl = $("now-acct");
  if (s.cur_name) {
    nowEl.textContent = "在用账号：" + s.cur_name + (s.cur_quota_txt ? "，" + s.cur_quota_txt : "");
    nowEl.className = "now" + (s.cur_dead ? " warn" : "");
  } else {
    nowEl.textContent = "没读到登录态";
    nowEl.className = "now idle";
  }
  $("now-model").textContent = "当前模型：" + (s.cur_model || "—");

  // 统计
  var st = s.stats || {};
  setStat("s-exp1", st.exp1, st.exp1 && st.exp1 !== "0.00" ? "r" : "m");
  setStat("s-exp7", st.exp7, st.exp7 && st.exp7 !== "0.00" ? "y" : "m");
  setStat("s-total", st.total, "");
  setStat("s-ok", st.ok, "g");
  setStat("s-limited", st.limited, st.limited && st.limited !== "0 个" ? "r" : "m");
  setStat("s-exhausted", st.exhausted, st.exhausted && st.exhausted !== "0 个" ? "r" : "m");
  setStat("s-quota", st.quota, st.quota_kind || "");
  setStat("s-claim", st.claim, "");
  setStat("s-usage", st.usage, "");
  setStat("s-req", st.req, "");
  // 用量库截止标注：库停更时别让人把旧数字当成"现在"（0.9.10）
  (function () {
    var tip = st.usage_asof_txt
      ? ("用量库最后一条记录：" + st.usage_asof_txt +
         (st.usage_stale ? "（之后没再写入，守护没跑就不会有新数据）" : ""))
      : "没读到用量库";
    ["s-usage", "s-req"].forEach(function (id) {
      var e = $(id);
      if (!e) return;
      var box = (e.closest ? e.closest(".stat") : null) || e;
      box.title = tip;
      if (st.usage_stale) box.classList.add("stale");
      else box.classList.remove("stale");
    });
  })();
  setStat("s-relay", st.relay, s.port_ok ? "g" : "r");

  // 账号表
  var body = $("acct-body");
  var html = [];
  (s.rows || []).forEach(function (r) { html.push(rowHtml(r)); });
  body.innerHTML = html.join("");
  $("acct-empty").hidden = !!(s.rows && s.rows.length);

  // 模型表
  var mb = $("model-body");
  mb.innerHTML = (s.models || []).map(modelRowHtml).join("");

  $("foot-info").textContent = s.foot || "";
  if (s.stale_note) toast(s.stale_note, "warn", 8000);
  loadStability(false);
}

/* ------------------------------------------------ 稳定性（0.8.29 R5/R6/R7） */
// 会话粘性 / 故障九分类 / 时钟偏差：这三样是"稳不稳"的现场证据。
// 单独拉一次而不是塞进主快照，主刷新是 3 秒一轮，塞进去只会拖慢它。
var STAB_AT = 0, STAB_BUSY = false;

function loadStability(force) {
  var now = Date.now();
  if (!force && (STAB_BUSY || now - STAB_AT < 30000)) return;
  if (!API || !API.stability) return;
  STAB_BUSY = true;
  STAB_AT = now;
  API.stability().then(function (d) {
    STAB_BUSY = false;
    renderStability(d || {});
  }).catch(function (e) {
    STAB_BUSY = false;
    renderStability({ error: String(e) });
  });
}

function stabRow(name, val, kind) {
  return '<tr><td class="c-muted">' + name + "</td><td class='" + (kind || "") + "'>" +
         cellText(val) + "</td></tr>";
}

function renderStability(d) {
  var body = $("stab-body");
  if (!body) return;
  var h = [];
  if (d.error) {
    body.innerHTML = stabRow("整体", "取不到：" + d.error, "c-red");
    return;
  }
  // R5 会话粘性
  var ss = d.sessions || {};
  if (ss.error) {
    h.push(stabRow("会话粘性", "读失败：" + ss.error, "c-red"));
  } else {
    var on = ss.on !== false;
    h.push(stabRow("会话粘性", on ? ("开 · TTL " + cellText(ss.ttl) + " 秒 · 已钉 "
           + cellText(ss.count) + " 条会话") : "关", on ? "c-green" : "c-muted"));
    var mv = (ss.moves || []).slice(-3).reverse();
    if (mv.length) {
      h.push(stabRow("最近迁移", mv.map(function (m) {
        return (m.frm || "?") + "→" + (m.to || "?") + "(" + (m.reason || "?") + ")";
      }).join("；")));
    }
  }
  // R6 故障分布
  var fs = d.faults || {};
  if (fs.error) {
    h.push(stabRow("故障分布", "读失败：" + fs.error, "c-red"));
  } else {
    var rows = fs.rows || [];
    if (!rows.length) {
      h.push(stabRow("故障(24h)", "无记录（干净）", "c-green"));
    } else {
      var parts = rows.slice(0, 5).map(function (r) { return r.name + " " + r.count; });
      var bad = rows.some(function (r) {
        return r.kind === "auth" || r.kind === "quota" || r.kind === "model_gone";
      });
      h.push(stabRow("故障(" + cellText(fs.hours) + "h)",
                     "共 " + cellText(fs.total) + " 次 · " + parts.join(" · "),
                     bad ? "c-yellow" : "c-green"));
    }
  }
  // R7 时钟偏差（offset 正数 = 本机慢，负数 = 本机快）
  var ck = d.clock || {};
  if (ck.error) {
    h.push(stabRow("时钟偏差", "读失败：" + ck.error, "c-red"));
  } else if (!ck.checked_at) {
    h.push(stabRow("时钟偏差", "还没采到上游时间（等下一条请求）", "c-muted"));
  } else {
    var off = Math.round((ck.offset || 0) * 10) / 10;
    var warn = !!ck.warn;
    var when = new Date((ck.checked_at || 0) * 1000);
    h.push(stabRow("时钟偏差",
                   (warn ? "超阈值" : "正常") + " · 本机" + (off > 0 ? "慢 " : "快 ") +
                   Math.abs(off) + " 秒 · 采样 " + cellText(ck.n) + " 次 · 最近 " +
                   when.toLocaleTimeString(),
                   warn ? "c-red" : "c-green"));
  }
  // R4 幂等缓存（客户端带 Idempotency-Key 时挡掉重复扣额度）
  var idem = d.idem || {};
  if (idem.error) {
    h.push(stabRow("幂等缓存", "读失败：" + idem.error, "c-red"));
  } else {
    var reps = idem.replays || 0;
    h.push(stabRow("幂等缓存",
                   "TTL " + cellText(idem.ttl) + " 秒 · 在存 " + cellText(idem.keys) +
                   " 条 · 已挡下重复请求 " + reps + " 次",
                   reps > 0 ? "c-green" : "c-muted"));
  }
  // R8 备用 provider（账号池全挂时的最后一条路）
  var fb = d.fallback || {};
  if (fb.error) {
    h.push(stabRow("备用通道", "读失败：" + fb.error, "c-red"));
  } else if (!fb.enabled) {
    h.push(stabRow("备用通道", "未启用（" + cellText(fb.why) + "）", "c-muted"));
  } else {
    var okN = fb.ok || 0, failN = fb.fail || 0;
    h.push(stabRow("备用通道",
                   "已启用 · " + cellText(fb.host) + " · " + cellText(fb.model) +
                   " · 成功 " + okN + " / 失败 " + failN,
                   failN > okN ? "c-yellow" : (okN > 0 ? "c-green" : "c-muted")));
  }
  body.innerHTML = h.join("");
}

function setStat(id, val, kind) {
  var el = $(id);
  el.textContent = (val == null || val === "") ? "—" : val;
  el.className = kind || "";
}

function cls(txt, okCls, warnCls, badCls) {
  var t = String(txt || "");
  if (t === "可用") return okCls;
  if (t === "限流中" || t === "额度耗尽") return badCls;
  if (t === "待复测") return warnCls;
  return "c-muted";
}

function cntCls(txt) {
  var m = /^(\d+)\s*\/\s*(\d+)$/.exec(String(txt || "").trim());
  if (!m) return "c-muted";
  var a = +m[1], b = +m[2];
  if (a === 0) return "c-red";
  if (a < b) return "c-yellow";
  return "c-green";
}

/* 积分到期条：flex 分段 + 金额比例宽度 + 天数控制透明度 */
function creditCellHtml(r) {
  var segs = r.segs || [];
  var label = r.cr_exp_txt || "—";
  var lcls = r.cr_exp_tag ? "credit-label " + r.cr_exp_tag : "credit-label";

  if (!segs.length) {
    if (r.unlimited) {
      return '<div class="credit-cell" data-tip="' + esc(r.cr_tip || "") + '">' +
             '<div class="credit-bar"><span class="credit-seg unlim" ' +
             'style="--credit-alpha:1;flex:1 1 0" data-tip="' + esc(r.cr_tip || "") + '"></span></div>' +
             '<span class="' + lcls + ' unlim">' + esc(label) + '</span></div>';
    }
    return '<div class="credit-cell" data-tip="' + esc(r.cr_tip || "") + '">' +
           '<div class="credit-bar"></div>' +
           '<span class="' + lcls + '">' + esc(label) + '</span></div>';
  }

  var bars = segs.map(function (g) {
    var st = "--credit-alpha:" + g.alpha + ";flex:" + g.w + " 1 0;";
    // 0.8.10：整条单色主绿 #22c55e，只有 alpha 深浅，
    // alpha 由后端按剩余天数线性给出（剩余少=淡，剩余多=实），无分档色相
    var tcls = g.tier ? " t-" + g.tier : "";
    return '<span class="credit-seg' + tcls + '" style="' + st + '" data-tip="' +
           esc(g.tip || "") + '"></span>';
  }).join("");

  return '<div class="credit-cell" data-tip="' + esc(r.cr_tip || "") + '">' +
         '<div class="credit-bar">' + bars + '</div>' +
         '<span class="' + lcls + '">' + esc(label) + '</span></div>';
}

function rowHtml(r) {
  var trCls = [];
  if (r.cur) trCls.push("cur");
  if (r.limited) trCls.push("limited");
  var nameMark = "";
  if (r.cur) nameMark = '<span class="mark">▶</span>';
  if (r.stale) nameMark += '<span class="warn">⚠</span>';

  var stCls = cls(r.st_txt, "c-green", "c-yellow", "c-red");
  var ckCls = /已签|已领|^✔/.test(r.ck_txt || "") ? "c-green" : (/未|^—$|^-$/.test(r.ck_txt || "") ? "c-muted" : "c-cyan");

  return '<tr class="' + trCls.join(" ") + '" data-uid="' + esc(r.uid) + '" data-name="' + esc(r.name) + '">' +
    '<td class="name" title="' + esc(r.name) + '">' + nameMark + esc(r.name) + '</td>' +
    '<td class="num" title="' + esc(r.credits_tip || r.credits_txt) + '">' + esc(r.credits_txt) + '</td>' +
    '<td data-credit="1">' + creditCellHtml(r) + '</td>' +
    '<td class="num">' + esc(r.total_txt) + '</td>' +
    '<td class="num">' + esc(r.cnt_txt) + '</td>' +
    '<td>' + esc(r.model_cnt_txt) + '</td>' +
    '<td class="num">' + esc(r.share) + '</td>' +
    '<td class="' + stCls + '">' + esc(r.st_txt) + '</td>' +
    '<td class="' + (r.q_warn ? "c-red" : "") + '">' + esc(r.q_txt) + '</td>' +
    '<td>' + esc(r.clear_txt) + '</td>' +
    '<td class="' + ckCls + '">' + esc(r.ck_txt) + '</td>' +
    '<td>' + esc(r.buddy_txt) + '</td>' +
    '<td>' + esc(r.exp_txt) + '</td>' +
    '<td>' + esc(r.checked_txt) + '</td>' +
  '</tr>';
}

function modelRowHtml(m) {
  var trCls = m.cur ? "cur" : "";
  var mark = m.cur ? "▶" : "";
  var nameCls = m.dead ? "c-red" : "c-blue";
  return '<tr class="' + trCls + '" data-model="' + esc(m.model) + '">' +
    '<td class="c-green">' + esc(mark) + '</td>' +
    '<td class="' + nameCls + '">' + esc(m.label) + '</td>' +
    '<td class="num ' + cntCls(m.cnt_ratio) + '">' + esc(m.cnt_ratio) + '</td>' +
    '<td title="' + esc(m.who) + '">' + esc(m.who) + '</td>' +
    '<td class="num">' + esc(m.credit) + '</td>' +
    '<td class="num">' + esc(m.count) + '</td>' +
  '</tr>';
}

/* ---------------------------------------------------------------- 交互 */
function bindUI() {
  $("btn-refresh").addEventListener("click", function () { reloadAll("手动"); });
  // 常用动作：领积分摆在顶栏，点一下直接跑，不再弹确认（误点也有幂等保护，已领过会自动跳过）
  var bc = $("btn-claim");
  if (bc) bc.addEventListener("click", function () { runAction("claim"); });
  $("btn-dist").addEventListener("click", showDist);
  bindMenu();
  // 一键反代：顶部按钮弹工具卡片层，卡片上的按钮走事件委托（卡片是动态渲染的）
  var br = $("btn-relay");
  if (br) br.addEventListener("click", openRelay);
  var rcl = $("relay-close");
  if (rcl) rcl.addEventListener("click", closeRelay);
  var rmask = $("relay-mask");
  if (rmask) rmask.addEventListener("click", function (ev) {
    if (ev.target === rmask) closeRelay();
  });
  var rcards = $("relay-cards");
  if (rcards) rcards.addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-relay]");
    if (b) {
      ev.stopPropagation();
      if (!b.disabled) relayDo(b.dataset.relay, b.dataset.op);
      return;
    }
    var card = ev.target.closest(".rcard");
    if (!card) return;
    var key = card.getAttribute("data-card");
    var t = null;
    ((RELAY && RELAY.targets) || []).forEach(function (x) { if (x.key === key) t = x; });
    if (!t) return;
    if (t.connected) {
      toast(t.name + " 已接入 " + (t.base_url || "") + "，要还原就点「断开还原」", "warn", 7000);
      return;
    }
    relayDo(key, "on");   // 未接入：点卡片直接接入
  });
  // 0.8.6：btn-old 入口已下线（新旧面板不并存）。旧面板 dashboard.py 仍保留，
  // 需要回退时直接跑 D:\workmom\run_panel.vbs，它自带单实例锁。
  $("modal-close").addEventListener("click", closeModal);
  $("modal-mask").addEventListener("click", function (ev) {
    if (ev.target === $("modal-mask")) closeModal();
  });

  // 双击账号 → 切号（与旧面板同一个语义：直接切，不再弹窗二次确认）
  $("acct-body").addEventListener("dblclick", function (ev) {
    var tr = ev.target.closest("tr[data-uid]");
    if (!tr) return;
    doSwitch(tr.dataset.uid, tr.dataset.name);
  });

  // 悬浮提示
  var tip = $("tip");
  var showTip = function (text, ev) {
    if (!text) return;
    tip.textContent = text;
    tip.hidden = false;
    moveTip(ev);
  };
  $("acct-body").addEventListener("mouseover", function (ev) {
    var t = ev.target.closest("[data-tip]");
    if (!t) return;
    var txt = t.getAttribute("data-tip");
    if (txt) showTip(txt, ev);
  });
  $("acct-body").addEventListener("mouseout", function (ev) {
    var t = ev.target.closest("[data-tip]");
    if (!t) return;
    tip.hidden = true;
  });
  $("acct-body").addEventListener("mousemove", function (ev) {
    if (!tip.hidden) moveTip(ev);
  });
}

function moveTip(ev) {
  var tip = $("tip");
  var pad = 14;
  var w = tip.offsetWidth, h = tip.offsetHeight;
  var x = ev.clientX + pad, y = ev.clientY + pad;
  if (x + w > window.innerWidth - 8) x = ev.clientX - w - pad;
  if (y + h > window.innerHeight - 8) y = Math.max(8, ev.clientY - h - pad);
  if (x < 8) x = 8;
  if (y < 8) y = 8;
  tip.style.left = x + "px";
  tip.style.top = y + "px";
}

/* 切号：后端线程跑 WM.seamless_switch，前端轮询进度 */
function doSwitch(uid, name) {
  if (BUSY) { toast("正在跑别的动作，等它出结果再切", "warn"); return; }
  if (SNAP && SNAP.cur_uid === uid) {
    setStatus("现在用的就是 " + name + "，已经在这个号上了。", "ok");
    return;
  }
  BUSY = true;
  setStatus("正在切到 " + name + "…", "warn");
  API.switch_account(uid).then(function (res) {
    if (!res || !res.started) {
      BUSY = false;
      setStatus("切号没启动：" + ((res && res.error) || "未知原因"), "err");
      return;
    }
    pollState(name);
  }).catch(function (e) {
    BUSY = false;
    pushLog("[switch] " + (e && e.stack ? e.stack : e));
    setStatus("切号异常：" + e, "err");
  });
}

function pollState(name) {
  if (stateTimer) clearInterval(stateTimer);
  stateTimer = setInterval(function () {
    API.get_state().then(function (s) {
      if (!s) return;
      if (s.msg) setStatus(s.msg, s.kind || "");
      if (!s.busy) {
        clearInterval(stateTimer);
        stateTimer = null;
        BUSY = false;
        if (s.msg) toast(s.msg, s.kind === "err" ? "err" : "ok", 7000);
        if (s.need_reload) reloadAll("切号后");
      }
    }).catch(function (e) { pushLog("[poll] " + e); });
  }, 600);
}

/* ---------------------------------------------------------------- 弹窗 */
function openModal(title, html) {
  $("modal-title").textContent = title;
  $("modal-body").innerHTML = html;
  var m = $("modal-mask");
  m.hidden = false;
  m.removeAttribute("hidden");
  m.style.display = "flex";        // 双保险：不依赖 hidden 属性优先级
  m.style.pointerEvents = "auto";
  try { $("modal-close").focus(); } catch (e) {}
}
function closeModal() {
  var m = $("modal-mask");
  m.hidden = true;
  m.setAttribute("hidden", "hidden");
  m.style.display = "none";        // 关键：强制隐藏，彻底不拦操作
  m.style.pointerEvents = "none";
  try { $("modal-body").innerHTML = ""; } catch (e) {}
}
// 兜底：任何残留遮罩都能用 Esc 关掉
function forceCloseAll() {
  closeModal();
  closeRelay();
  var t = $("toast");
  if (t) { t.classList.remove("on"); t.style.display = "none"; }
}

/* ------------------------------------------------------------ 一键反代
   点顶部「一键反代」→ 弹工具卡片（ZCode / DSH / Claude Code / Codex CLI）。
   未接入的点卡片直接接入；已接入的给「断开还原」，按状态记录精确回滚。 */
var RELAY = null;       // 最近一次 relay_targets 的返回
var RELAY_BUSY = "";    // 正在接入/断开的工具 key（防连点）

function openRelay() {
  var m = $("relay-mask");
  if (!m) return;
  m.hidden = false;
  m.removeAttribute("hidden");
  m.style.display = "flex";
  m.style.pointerEvents = "auto";
  $("relay-sub").textContent = "正在读取各工具接入状态…";
  $("relay-cards").innerHTML = "";
  loadRelay();
}

function closeRelay() {
  var m = $("relay-mask");
  if (!m) return;
  m.hidden = true;
  m.setAttribute("hidden", "hidden");
  m.style.display = "none";
  m.style.pointerEvents = "none";
}

function loadRelay() {
  if (!API || !API.relay_targets) {
    $("relay-sub").textContent = "面板桥没就绪（pywebview.api 不在），刷新一下或看日志";
    return;
  }
  API.relay_targets().then(function (res) {
    if (!res || res.ok === false) {
      $("relay-sub").textContent = "读状态失败：" + ((res && (res.error || res.msg)) || "未知原因");
      return;
    }
    RELAY = res;
    renderRelay();
  }).catch(function (e) {
    pushLog("[relay] 读状态异常 " + (e && e.stack ? e.stack : e));
    $("relay-sub").textContent = "读状态异常：" + e;
  });
}

function renderRelay() {
  var d = RELAY || {};
  var ts = d.targets || [];
  var on = 0;
  ts.forEach(function (t) { if (t.connected) on++; });
  var alive = d.port_alive
    ? '<span class="on">已监听</span>'
    : '<span class="off">未监听（接入时自动拉起）</span>';
  $("relay-sub").innerHTML = "反代 <b>" + esc(d.base || "—") + "</b> · 端口 <b>" +
    esc(String(d.port || "")) + "</b> " + alive +
    " · 已接入 <b>" + on + "</b>/" + ts.length +
    " · 备份目录 <b>" + esc(d.backup_dir || "") + "</b>";

  if (!ts.length) {
    $("relay-cards").innerHTML = '<div class="rc-note">没有可接入的目标</div>';
    return;
  }
  var html = [];
  ts.forEach(function (t) {
    var k = esc(t.key);
    var busy = RELAY_BUSY && RELAY_BUSY === t.key;
    var cls = t.connected ? "on" : (t.exists === false ? "bad" : "off");
    var badge = t.connected
      ? '<span class="rc-badge on">已接入</span>'
      : (t.exists === false
          ? '<span class="rc-badge bad">未安装</span>'
          : '<span class="rc-badge off">未接入</span>');
    var url = t.connected && t.base_url
      ? '<div class="rc-url">' + esc(t.base_url) + "</div>"
      : '<div class="rc-url none">未接入（没有写 base_url）</div>';
    var note = [];
    if (t.path) note.push("配置：" + t.path);
    if (t.note) note.push(t.note);
    if (t.backup_at) note.push("上次备份：" + t.backup_at);

    var acts = [];
    if (t.connected) {
      acts.push('<button class="undo" data-relay="' + k + '" data-op="off"' +
                (busy ? " disabled" : "") + ">断开还原</button>");
      acts.push('<button class="go" data-relay="' + k + '" data-op="on"' +
                (busy ? " disabled" : "") + ">重新写入</button>");
    } else {
      acts.push('<button class="go" data-relay="' + k + '" data-op="on"' +
                (busy ? " disabled" : "") + ">" + (busy ? "接入中…" : "接入反代") + "</button>");
    }
    html.push('<div class="rcard ' + cls + '" data-card="' + k + '">' +
      '<div class="rc-top"><span class="rc-name">' + esc(t.name || t.key) + "</span>" + badge + "</div>" +
      url +
      '<div class="rc-note">' + esc(note.join(" · ")) + "</div>" +
      '<div class="rc-acts">' + acts.join("") + "</div>" +
      "</div>");
  });
  $("relay-cards").innerHTML = html.join("");
}

function relayDo(key, op) {
  if (RELAY_BUSY) { toast("上一个还在跑，等它回来", "warn"); return; }
  var t = null;
  ((RELAY && RELAY.targets) || []).forEach(function (x) { if (x.key === key) t = x; });
  if (!t) return;
  var fn = op === "off" ? API.relay_disconnect : API.relay_connect;
  if (!fn) { toast("面板桥没有这个方法", "err"); return; }
  RELAY_BUSY = key;
  renderRelay();
  setStatus((op === "off" ? "正在断开还原 " : "正在接入反代 ") + (t.name || key) + "…", "warn");
  fn(key).then(function (res) {
    if (!res || res.ok === false) {
      RELAY_BUSY = "";
      renderRelay();
      var m = (res && (res.error || res.msg)) || "未知原因";
      setStatus("没启动：" + m, "err");
      toast("没启动：" + m, "err", 8000);
      return;
    }
    // 真正的结果由后台 __push(action) 推回来，那边统一收尾并刷新卡片
    setStatus(res.msg || "已开始…", "warn");
  }).catch(function (e) {
    RELAY_BUSY = "";
    renderRelay();
    pushLog("[relay] " + op + " 异常 " + (e && e.stack ? e.stack : e));
    setStatus("反代动作异常：" + e, "err");
  });
}

function showDist() {
  if (!SNAP) return;
  var d = SNAP.dist || {};
  var html = [];
  html.push("<h4>按到期远近（金额与占比）</h4>");
  (d.buckets || []).forEach(function (b) {
    html.push('<div class="dist-row"><span class="dv ' + esc(b.cls || "") + '">' + esc(b.label) + '</span>' +
              '<span class="dd">' + esc(b.hint || "") + '</span>' +
              '<span class="dm">' + esc(b.amount) + ' 　' + esc(b.pct) + '</span></div>');
  });
  if (d.top && d.top.length) {
    html.push("<h4>最快到期的号（前 8 个）</h4>");
    d.top.forEach(function (t) {
      html.push('<div class="dist-row"><span class="dv">' + esc(t.name) + '</span>' +
                '<span class="dd">' + esc(t.when) + '</span>' +
                '<span class="dm">' + esc(t.amount) + '</span></div>');
    });
  }
  html.push("<h4>口径</h4>");
  html.push('<div class="kv"><b>颜色</b><span>0.8.10：积分条统一用单一主绿 #22c55e，不做红/橙/黄/蓝分档色相；深浅按剩余天数线性递减 —— alpha = 0.05 + 0.95×(剩余天数-1)/29（1 天内 5%、10 天≈35%、13 天≈44%、20 天≈67%、30 天以上 100%），剩余越少越淡、越多越实</span></div>');
  html.push('<div class="kv"><b>段宽</b><span>按每段金额占该号总积分比例，最小 0.8%</span></div>');
  html.push('<div class="kv"><b>排序</b><span>段按到期时间升序，无到期时间的排最后</span></div>');
  html.push('<div class="kv"><b>数据时间</b><span>' + esc(d.asof || SNAP.asof || "—") + '</span></div>');
  openModal("积分到期分布", html.join(""));
}

function modelCheck() {
  if (BUSY) { toast("正在跑别的动作，等一下", "warn"); return; }
  BUSY = true;
  setStatus("正在逐个探活模型（每个一次 1 token 请求，十几秒）…", "warn");
  toast("模型体检开始了，跑完会报结果", "warn", 4000);
  API.model_check().then(function (res) {
    BUSY = false;
    if (res && res.ok) {
      setStatus(res.msg || "模型体检完成", "ok");
      toast(res.msg || "模型体检完成", "ok", 8000);
      reloadAll("模型体检后");
    } else {
      setStatus("模型体检失败：" + ((res && res.error) || ""), "err");
      toast("模型体检失败：" + ((res && res.error) || ""), "err", 9000);
    }
  }).catch(function (e) {
    BUSY = false;
    pushLog("[model_check] " + (e && e.stack ? e.stack : e));
    setStatus("模型体检异常：" + e, "err");
  });
}

/* ---------------------------------------------------------------- 键盘 */
document.addEventListener("keydown", function (ev) {
  if (ev.key === "F5" || (ev.ctrlKey && ev.key === "r")) { ev.preventDefault(); reloadAll("快捷键"); }
  if (ev.key === "Escape") forceCloseAll();
});

// 启动即清场：保证任何情况下都不会有遮罩挡住操作
try { forceCloseAll(); } catch (e) {}
setTimeout(function () { try { forceCloseAll(); } catch (e) {} }, 30);
setTimeout(function () { try { forceCloseAll(); } catch (e) {} }, 400);

/* ======================================================================
   批2：更多菜单 / 逐号动作 / 表格弹窗 / 省钱设置 / 自动刷新 / 置顶
   设计要点：
   - 耗时动作全部走 Python 后台线程（Api._act），前端只接推送，不做 await 长挂
   - 只读报表走同步 API（_sync），点了立刻出表格
   - 保存配置直接写 config.json，guard 下一轮自己读，不需要重启
   ====================================================================== */
var ACT = false;              // 后台动作正在跑
var ACT_LABEL = "";
var FLAGS = { auto_refresh: true, auto_refresh_secs: 120, auto_claim: false, on_top: false };
var autoTimer = null;
var autoLeft = 0;

/* 耗时动作：调起来就返回，结果靠 __push 的 action 推回来 */
var ACTIONS = {
  claim:          { label: "领今日积分",     fn: function () { return API.claim_all(); } },
  growth:         { label: "成长中心",       fn: function () { return API.growth(); } },
  cat_depart:     { label: "派喵喵",         fn: function () { return API.cat("depart"); } },
  cat_claim:      { label: "领喵喵奖励",     fn: function () { return API.cat("claim"); } },
  keepchat:       { label: "逐号保活",       fn: function () { return API.keepchat(); } },
  refresh_models: { label: "刷新模型目录",   fn: function () { return API.refresh_models(); } },
  model_check:    { label: "模型体检",       fn: function () { return API.model_check(); } },
  sweep:          { label: "额度巡检",       fn: function () { return API.sweep(false); } },
  sweep_hard:     { label: "额度巡检（硬探）", fn: function () { return API.sweep(true); } },
  restart_wb:     { label: "重启客户端", fn: function () { return API.restart_wb(); } },
  clear_logout_marker: { label: "清登出标记", fn: function () { return API.clear_logout_marker(); } },
  oauth:          { label: "无感登录新号",   fn: function () { return API.oauth(); } },
  rollback:       { label: "回到上一个可用登录位", fn: function () { return API.rollback(""); } },
  // 现拉官方账单要扫全部账号（十几秒到一分钟），走后台线程；拉完后端把报表一起返回，直接弹卡
  credit_sync:    { label: "同步官方积分账单", fn: function () { return API.credit_sync(7); } },
  // 积分汇总要现扫账号库+拉积分（十几秒），必须走后台线程，否则同步调用会卡住整个界面
  credit_summary: { label: "积分汇总",       fn: function () { return API.credit_summary(); } }
};

/* 只读报表：同步返回，直接开弹窗 */
var SYNCS = {
  snapshots:      { label: "登录位快照",   fn: function () { return API.snapshots(); } },
  models:         { label: "模型清单",     fn: function () { return API.models_list(); } },
  credit_daily:   { label: "每日积分消耗", fn: function () { return API.credit_daily(7); } },
  token_stats:    { label: "Token 用量",   fn: function () { return API.token_stats(30); } },
  log:            { label: "面板日志",     fn: function () { return API.tail_log(400); } }
};

/* ------------------------------------------------ 菜单 */
// 注意：这个菜单初始只靠 CSS .menu{display:none} 藏着，没有 hidden 属性，
// 所以判断开合必须看真实可见性，不能看 menu.hidden —— 否则第一次点会走到“关闭”分支，点了没反应。
function isMenuOpen() {
  var m = $("more-menu");
  if (!m) return false;
  return m.style.display === "block" && !m.hasAttribute("hidden");
}
function openMenu() {
  var m = $("more-menu");
  if (!m) return;
  m.hidden = false;
  m.removeAttribute("hidden");
  m.style.display = "block";
}
function bindMenu() {
  var more = $("btn-more"), menu = $("more-menu");
  if (window.__menuBound) return;   // 幂等：重复 bindMenu 会绑两份监听，一点就开又立刻被关
  window.__menuBound = true;
  closeMenu();                      // 先把 hidden 属性补齐，状态从一开始就是确定的
  more.addEventListener("click", function (ev) {
    ev.stopPropagation();
    if (isMenuOpen()) closeMenu(); else openMenu();
  });
  menu.addEventListener("click", function (ev) {
    var b = ev.target.closest(".mi");
    if (!b || b.disabled) return;
    closeMenu();
    var k = b.dataset.act;
    if (k === "dist") { showDist(); return; }
    if (k === "settings") { showSettings(); return; }
    if (SYNCS[k]) { runSync(k); return; }
    if (ACTIONS[k]) { askConfirm(k); return; }
  });
  document.addEventListener("click", function (ev) {
    if (isMenuOpen() && !ev.target.closest(".menu-wrap")) closeMenu();
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") closeMenu();
  });

  $("btn-top").addEventListener("click", function () {
    var want = !FLAGS.on_top;
    API.set_top(want).then(function (res) {
      if (res && res.ok) {
        FLAGS.on_top = !!res.on_top;
        syncTopBtn();
        toast(res.msg || (FLAGS.on_top ? "已置顶" : "已取消置顶"), "ok", 2600);
        persistFlag("on_top", FLAGS.on_top);
      } else {
        toast("置顶失败：" + ((res && res.error) || "不支持"), "err", 7000);
      }
    }).catch(function (e) { toast("置顶异常：" + e, "err", 7000); });
  });

  // 菜单里点任意项 → 顺手关掉悬浮提示，避免它压在菜单上
  var tip = $("tip");
  if (tip) tip.hidden = true;
}

function closeMenu() {
  var m = $("more-menu");
  if (!m) return;
  m.hidden = true;
  m.setAttribute("hidden", "hidden");
  m.style.display = "none";
}

function syncTopBtn() {
  var b = $("btn-top");
  if (!b) return;
  b.textContent = FLAGS.on_top ? "已置顶" : "置顶";
  b.classList.toggle("on", !!FLAGS.on_top);
}

/* ---------------------------------------------- 一键收起（0.9.2）
   点一下把窗口卷成一条工具栏（后端 Win32 改窗口矩形），再点一下原地还原；
   只动窗口尺寸和 body 的 class，不碰数据、不碰后台守护。 */
var COLLAPSED = false;

function syncCollapseBtn() {
  var b = $("btn-collapse");
  if (!b) return;
  b.textContent = COLLAPSED ? "展开" : "收起";
  b.classList.toggle("on", COLLAPSED);
  b.title = COLLAPSED ? "展开面板：恢复原来的大小和位置" : "一键收起：只留这条工具栏，再点一次原地展开";
}

function setCollapsed(want) {
  if (!API || !API.set_collapsed) { toast("收起失败：后端还没就绪", "err", 6000); return; }
  var wantOn = !!want;
  API.set_collapsed(wantOn, 46).then(function (res) {
    if (res && res.ok) {
      COLLAPSED = !!res.collapsed;
      document.body.classList.toggle("collapsed", COLLAPSED);
      syncCollapseBtn();
      if (COLLAPSED) {
        setStatus("面板已收起（点「展开」还原）", "");
        if (res.limited) toast("窗口最小尺寸限制住了，收起只有 " + res.win_h + "px", "warn", 6000);
      } else { setStatus("面板已展开", "ok"); if (typeof relayoutSoon === "function") relayoutSoon(); }
    } else {
      toast("收起失败：" + ((res && res.error) || "不支持"), "err", 7000);
    }
  }).catch(function (e) {
    toast("收起失败：" + e, "err", 7000);
  });
}

(function () {
  var b = $("btn-collapse");
  if (b) b.addEventListener("click", function () { setCollapsed(!COLLAPSED); });
  syncCollapseBtn();
})();

function setActionUI(on) {
  var items = document.querySelectorAll("#more-menu .mi");
  for (var i = 0; i < items.length; i++) items[i].disabled = !!on;
  var m = $("btn-more");
  if (m) { m.textContent = on ? "跑着…" : "更多 ▾"; m.classList.toggle("busy", !!on); }
  var d = $("btn-dist");
  if (d) d.disabled = !!on;
  // 顶部常驻「领积分」：跑起来时同样锁住并换文案，避免连点重复请求
  var c = $("btn-claim");
  if (c) { c.disabled = !!on; c.textContent = on ? "领取中…" : "领积分"; c.classList.toggle("busy", !!on); }
}

/* ------------------------------------------------ 动作 */
// 会真的发请求/动客户端的动作，先问一句再跑；只读动作（积分汇总）直接跑
// claim 例外：老马天天点、已经提到顶部独立按钮，再问一遍纯属挡路，直接跑
var NEED_CONFIRM = {
  growth:         "会对每个号跑一遍成长中心（抽奖/接任务/开盲盒），耗额度，几十秒起步。",
  cat_depart:     "会给每个号派喵喵出门旅行，之后要等它到站才能领奖。",
  cat_claim:      "会给每个号领喵喵到站的奖励，没到站的号会跳过。",
  keepchat:       "会给每个号真发一条保活消息，耗额度，慢的话几分钟。",
  restart_wb:     "会重启客户端本体，重启期间面板取不到数，20~90 秒。",
  sweep_hard:     "硬探额度会忽略失败节流，把每个模型都真打一遍，慢且费额度。",
  rollback:       "会把最近一份登录位快照原样写回活跃登录位（覆盖当前登录文件），写完自动刷新客户端。"
};

function askConfirm(key) {
  var a = ACTIONS[key];
  if (!a) return;
  var why = NEED_CONFIRM[key];
  if (!why) { runAction(key); return; }      // 不需要确认的直接跑
  var h = [];
  h.push('<div class="modal-sum">' + a.label + "</div>");
  h.push('<div class="modal-note">' + why + "</div>");
  h.push('<div class="confirm-row">');
  h.push('<button class="btn primary" id="cf-yes">确认执行</button>');
  h.push('<button class="btn" id="cf-no">算了</button>');
  h.push("</div>");
  openModal("确认：" + a.label, h.join(""));
  var y = $("cf-yes"), n = $("cf-no");
  if (y) y.addEventListener("click", function () { closeModal(); runAction(key); });
  if (n) n.addEventListener("click", closeModal);
}

function runAction(key) {
  var a = ACTIONS[key];
  if (!a) return;
  if (ACT || BUSY) { toast("正在跑" + (ACT_LABEL || "刷新") + "，等它出结果", "warn"); return; }
  ACT = true; ACT_LABEL = a.label;
  setActionUI(true);
  setStatus(a.label + " 开跑…（后台线程，界面不卡）", "warn");
  a.fn().then(function (res) {
    if (!res || (!res.ok && !res.started)) {
      ACT = false; ACT_LABEL = ""; setActionUI(false);
      var m = (res && (res.error || res.msg)) || "没启动";
      setStatus(a.label + " 没跑起来：" + m, "err");
      toast(a.label + " 没跑起来：" + m, "err", 10000);
      return;
    }
    if (res.msg) setStatus(a.label + "：" + res.msg, "warn");
  }).catch(function (e) {
    ACT = false; ACT_LABEL = ""; setActionUI(false);
    pushLog("[act:" + key + "] " + (e && e.stack ? e.stack : e));
    setStatus(a.label + " 异常：" + e, "err");
  });
}

function runSync(key) {
  var a = SYNCS[key];
  if (!a) return;
  setStatus("正在取「" + a.label + "」…", "warn");
  a.fn().then(function (res) {
    if (!res || res.ok === false) {
      var m = (res && (res.error || res.msg)) || "取不到数据";
      setStatus(a.label + " 失败：" + m, "err");
      toast(a.label + " 失败：" + m, "err", 9000);
      return;
    }
    if (!res.payload) { toast(a.label + " 没数据（可能官方账单还没出）", "warn", 7000); return; }
    showTablePayload(res.payload);
    setStatus("✔ " + a.label + " 已打开", "ok");
  }).catch(function (e) {
    pushLog("[sync:" + key + "] " + (e && e.stack ? e.stack : e));
    toast(a.label + " 异常：" + e, "err", 9000);
  });
}

/* ------------------------------------------------ 通用表格弹窗 */
function cellText(v) { return (v === null || v === undefined) ? "" : String(v); }

// 后端 _col() 给的是 {k,label,w,align}，也兼容纯字符串列名
function normCols(cols) {
  return (cols || []).map(function (c, i) {
    if (typeof c === "string") return { k: c, label: c, w: 120, align: "center" };
    return {
      k: c.k || c.key || ("c" + i),
      label: c.label || c.title || c.k || ("列" + (i + 1)),
      w: c.w || 120,
      align: c.align || "center"
    };
  });
}

// 行可能是 dict（键=col.k）也可能是数组，统一摊成数组
function normRow(r, defs) {
  if (Array.isArray(r)) return r;
  if (r && typeof r === "object") {
    return defs.map(function (d) {
      var v = r[d.k];
      if (v === undefined) v = r[d.label];
      return v;
    });
  }
  return [r];
}

function cellClass(text, idx) {
  if (idx === 0) return "c-name";
  if (/^(可用|已领|成功|是|ok|完成)$/.test(text)) return "c-green";
  if (/^(不可用|失败|已下线|否|error|不可)$/.test(text)) return "c-red";
  if (/^(未验|待复测|跳过|限流|未知)/.test(text)) return "c-yellow";
  return "";
}

// 顶部大数字卡片（后端 payload.kpis）
function renderKpis(kpis) {
  if (!kpis || !kpis.length) return "";
  var h = ['<div class="kpis">'];
  kpis.forEach(function (k) {
    var v = (k && k.value !== undefined && k.value !== null && k.value !== "") ? k.value : "—";
    h.push('<div class="kpi"><i>' + esc(String((k && k.label) || "")) + '</i>' +
      '<b>' + esc(String(v)) + '</b>' +
      ((k && k.sub) ? '<span>' + esc(String(k.sub)) + '</span>' : '') + '</div>');
  });
  h.push('</div>');
  return h.join("");
}

// 迷你柱状趋势（后端 payload.bars）
function renderBars(bars) {
  if (!bars || !bars.length) return "";
  var max = 0, peak = null;
  bars.forEach(function (b) { var v = Number(b && b.value) || 0; if (v > max) { max = v; peak = b; } });
  var h = ['<div class="bars-wrap">'];
  if (peak && max > 0) {
    h.push('<div class="bar-cap"><b>每日趋势</b><span>峰值 ' +
      esc(String(peak.text || "")) + '（' + esc(String(peak.label || "")) + '）</span></div>');
  }
  h.push('<div class="bars">');
  bars.forEach(function (b) {
    var v = Number(b && b.value) || 0;
    var pct = max > 0 ? Math.max(v > 0 ? 8 : 2, Math.round(v / max * 100)) : 2;
    h.push('<div class="bcol" title="' + esc(String((b && b.label) || "") + ' ' +
        String((b && b.text) || v) + ' ' + String((b && b.sub) || "")) + '">' +
      '<div class="btrack"><i style="height:' + pct + '%"></i></div>' +
      '<em>' + esc(String((b && b.label) || "")) + '</em>' +
      '<u>' + esc(String((b && b.text) || "")) + '</u>' +
      ((b && b.sub) ? '<span class="bsub">' + esc(String(b.sub)) + '</span>' : '') +
      '</div>');
  });
  h.push('</div></div>');
  return h.join("");
}

// 横向条形排行榜（后端 payload.hbars）：谁在烧钱一眼看出
function renderHBars(hbars) {
  if (!hbars || !hbars.length) return "";
  var h = ['<div class="hbars"><div class="hcap"><b>按模型烧钱排行</b><span>长度＝相对最大值的占比</span></div>'];
  hbars.forEach(function (b) {
    var pct = Number(b && b.pct);
    if (!(pct >= 0)) pct = 0;
    if (pct > 0 && pct < 2) pct = 2;
    h.push('<div class="hrow" title="' + esc(String((b && b.label) || "") + ' ' +
        String((b && b.text) || "") + ' ' + String((b && b.sub) || "")) + '">' +
      '<span class="hlabel">' + esc(String((b && b.label) || "")) + '</span>' +
      '<span class="htrack"><i style="width:' + pct + '%"></i></span>' +
      '<span class="hval">' + esc(String((b && b.text) || "")) +
      ((b && b.sub) ? '<u>' + esc(String(b.sub)) + '</u>' : '') + '</span></div>');
  });
  h.push('</div>');
  return h.join("");
}

function showTablePayload(p) {
  var html = [];
  var wide = p.layout === "wide";
  if (p.kpis) html.push(renderKpis(p.kpis));
  if (p.summary) html.push('<div class="modal-sum">' + esc(String(p.summary)) + '</div>');
  if (p.bars) html.push(renderBars(p.bars));
  if (p.hbars) html.push(renderHBars(p.hbars));
  if (p.note) {
    // 宽表模式：口径说明折起来，不占主视野；老卡片仍是原来的平铺 note
    if (wide) {
      html.push('<details class="note-fold"><summary>' +
        esc(String(p.note_title || "口径说明")) + '</summary>' +
        '<pre class="modal-note">' + esc(String(p.note)) + '</pre></details>');
    } else {
      html.push('<pre class="modal-note">' + esc(String(p.note)) + '</pre>');
    }
  }
  var defs = normCols(p.cols);
  var rows = p.rows || [];
  if (!rows.length) {
    html.push('<div class="modal-empty">没有数据（可能官方账单还没出，或者都领过了）</div>');
  } else {
    var sumw = 0;
    defs.forEach(function (d) { sumw += (Number(d.w) || 120); });
    // 宽表：按后端给的列宽定宽渲染（列内容不再被省略号截断），外层横向滚动
    html.push('<div class="modal-scroll"><table class="grid mini' + (wide ? ' wide' : '') + '"' +
      (wide ? ' style="table-layout:fixed;width:' + sumw + 'px;min-width:100%"' : '') + '>');
    if (wide) {
      html.push('<colgroup>');
      defs.forEach(function (d) { html.push('<col style="width:' + (Number(d.w) || 120) + 'px">'); });
      html.push('</colgroup>');
    }
    html.push('<thead><tr>');
    defs.forEach(function (d) {
      var al = d.align === "left" ? "left" : (d.align === "right" ? "right" : "center");
      html.push('<th style="text-align:' + al + '">' + esc(String(d.label)) + '</th>');
    });
    html.push('</tr></thead><tbody>');
    rows.forEach(function (r) {
      var arr = normRow(r, defs);
      html.push('<tr>');
      arr.forEach(function (v, i) {
        var t = cellText(v);
        var d = defs[i] || {};
        var al = d.align === "left" ? "left" : (d.align === "right" ? "right" : "center");
        html.push('<td class="' + cellClass(t, i) + '" style="text-align:' + al + '">' + esc(t) + '</td>');
      });
      html.push('</tr>');
    });
    html.push('</tbody></table></div>');
  }
  if (p.raw) {
    html.push('<details class="raw"><summary>原始返回</summary><pre>' + esc(String(p.raw)) + '</pre></details>');
  }
  openModal(p.title || "结果", html.join(""));
}

/* ------------------------------------------------ 省钱与自动设置 */
function showSettings() {
  API.get_config().then(function (c) {
    if (!c || c.ok === false) { toast("读配置失败：" + ((c && c.error) || ""), "err", 9000); return; }
    var kc = c.keepchat || {};
    var h = [];
    h.push('<h4>省钱模型（留空 = 走默认便宜链）</h4>');
    h.push('<div class="set-row"><label>额度巡检用模型</label><input id="cfg-probe" class="inp" value="' + esc(kc ? (c.quota_probe_model || "") : "") + '" placeholder="如 deepseek-v4.1-flash"></div>');
    h.push('<div class="set-row"><label>逐号保活用模型</label><input id="cfg-keepmodel" class="inp" value="' + esc(kc.model || "") + '" placeholder="留空 = 默认链"></div>');
    h.push('<div class="set-row"><label>保活消息内容</label><input id="cfg-keeprompt" class="inp" value="' + esc(kc.prompt || "1+1=") + '"></div>');
    h.push('<h4>自动动作</h4>');
    h.push('<div class="set-row"><label>额度自动巡检（guard 后台跑）</label><input id="cfg-sweepauto" type="checkbox"' + (c.quota_sweep_auto ? " checked" : "") + '></div>');
    h.push('<div class="set-row"><label>面板自动刷新</label><input id="cfg-autorf" type="checkbox"' + (FLAGS.auto_refresh ? " checked" : "") + '></div>');
    h.push('<div class="set-row"><label>刷新间隔（秒，≥30）</label><input id="cfg-secs" class="inp narrow" type="number" min="30" max="3600" value="' + esc(String(FLAGS.auto_refresh_secs || 120)) + '"></div>');
    h.push('<div class="set-row"><label>每天第一次开面板自动领积分</label><input id="cfg-autoclaim" type="checkbox"' + (FLAGS.auto_claim ? " checked" : "") + '></div>');
    h.push('<div class="set-row"><label>窗口置顶</label><input id="cfg-ontop" type="checkbox"' + (FLAGS.on_top ? " checked" : "") + '></div>');
    h.push('<div class="set-actions"><button id="cfg-save" class="btn primary">保存</button><span class="set-hint">写入 config.json / panel_flags.json，即时生效，不用重启</span></div>');
    openModal("省钱与自动设置", h.join(""));
    $("cfg-save").addEventListener("click", saveSettings);
  }).catch(function (e) {
    pushLog("[settings] " + (e && e.stack ? e.stack : e));
    toast("读配置异常：" + e, "err", 9000);
  });
}

function saveSettings() {
  var p = ($("cfg-probe").value || "").trim();
  var km = ($("cfg-keepmodel").value || "").trim();
  var kp = ($("cfg-keeprompt").value || "").trim();
  var secs = parseInt($("cfg-secs").value, 10);
  if (!(secs >= 30)) secs = 120;
  var sweepAuto = $("cfg-sweepauto").checked;
  FLAGS.auto_refresh = $("cfg-autorf").checked;
  FLAGS.auto_refresh_secs = secs;
  FLAGS.auto_claim = $("cfg-autoclaim").checked;
  var wantTop = $("cfg-ontop").checked;

  var jobs = [];
  jobs.push(API.set_config("quota_probe_model", p));
  // keepchat 是子对象，走合并写入，别写顶层 keepchat_model 那种假键
  jobs.push(API.set_config("keepchat", { model: km, prompt: kp }));
  jobs.push(API.set_config("quota_sweep_auto", !!sweepAuto));
  jobs.push(persistFlag("auto_refresh", FLAGS.auto_refresh));
  jobs.push(persistFlag("auto_refresh_secs", secs));
  jobs.push(persistFlag("auto_claim", FLAGS.auto_claim));

  Promise.all(jobs).then(function (rs) {
    var bad = rs.filter(function (r) { return r && r.ok === false; });
    if (wantTop !== FLAGS.on_top) {
      API.set_top(wantTop).then(function (r2) {
        if (r2 && r2.ok) { FLAGS.on_top = !!r2.on_top; syncTopBtn(); persistFlag("on_top", FLAGS.on_top); }
      });
    }
    startAuto();
    closeModal();
    if (bad.length) toast("有 " + bad.length + " 项没存进去：" + (bad[0].error || ""), "err", 10000);
    else toast("设置已保存", "ok", 4000);
    setStatus("✔ 设置已保存（省的钱从下一轮巡检/保活开始算）", "ok");
  }).catch(function (e) {
    toast("保存异常：" + e, "err", 9000);
    pushLog("[settings-save] " + (e && e.stack ? e.stack : e));
  });
}

function persistFlag(k, v) {
  if (!API || !API.set_flag) return Promise.resolve({ ok: false, error: "no api" });
  return API.set_flag(k, v);
}

/* ------------------------------------------------ 自动刷新 / 自动领积分 */
function startAuto() {
  stopAuto();
  var info = $("auto-info");
  if (!FLAGS.auto_refresh) { if (info) info.textContent = "自动刷新 关"; return; }
  var span = Math.max(30, parseInt(FLAGS.auto_refresh_secs, 10) || 120);
  autoLeft = span;
  if (info) info.textContent = "自动刷新 " + autoLeft + "s";
  autoTimer = setInterval(function () {
    autoLeft -= 1;
    if (autoLeft <= 0) {
      autoLeft = span;
      if (!BUSY && !ACT) reloadAll("自动");
      else if (info) info.textContent = "自动刷新 等你手上跑完";
    }
    var t = $("auto-info");
    if (t) t.textContent = "自动刷新 " + autoLeft + "s";
  }, 1000);
}

function stopAuto() {
  if (autoTimer) { clearInterval(autoTimer); autoTimer = null; }
}

function todayKey() {
  var d = new Date();
  var m = ("0" + (d.getMonth() + 1)).slice(-2);
  var day = ("0" + d.getDate()).slice(-2);
  return "wm_autoclaim_" + d.getFullYear() + m + day;
}

function maybeAutoClaim() {
  if (!FLAGS.auto_claim) return;
  if (ACT || BUSY) return;
  try { if (localStorage.getItem(todayKey())) return; } catch (e) {}
  pushLog("[auto] 今天还没自动领过积分，开跑");
  try { localStorage.setItem(todayKey(), "1"); } catch (e) {}
  runAction("claim");
}

// 启动读设置：桥刚起来时第一次 get_flags 可能一直挂着不 resolve（实测过），所以必须带超时+重试，
// 否则 FLAGS 停在默认值上：按钮显示“置顶”但后端其实是 true，点了就变成取消置顶，人会被绕晕。
function loadFlags(tries) {
  tries = tries || 0;
  var again = function (why) {
    if (tries >= 5) { pushLog("[flags] 读设置失败，放弃重试：" + why); return; }
    setTimeout(function () { loadFlags(tries + 1); }, 900);
  };
  if (!API || !API.get_flags) { again("api 未就绪"); return; }
  var done = false;
  var to = setTimeout(function () {
    if (done) return;
    done = true;
    pushLog("[flags] 第 " + (tries + 1) + " 次读取超时（8s），重试");
    again("超时");
  }, 8000);
  API.get_flags().then(function (f) {
    if (done) return;
    done = true;
    clearTimeout(to);
    if (!f || f.ok === false) { again("返回空"); return; }
    FLAGS.auto_refresh = f.auto_refresh !== false;
    FLAGS.auto_refresh_secs = parseInt(f.auto_refresh_secs, 10) || 120;
    FLAGS.auto_claim = !!f.auto_claim;
    FLAGS.on_top = !!f.on_top;
    syncTopBtn();
    pushLog("[flags] 读到了：" + JSON.stringify(f));
    // 上次勾了置顶 → 这次启动要真的顶上去（按钮状态和后端 flag 必须一致，不能只改文案）
    if (FLAGS.on_top) { try { API.set_top(true); } catch (e) {} }
    startAuto();
    setTimeout(maybeAutoClaim, 6000);   // 等首屏数据落地再领，别和刷新抢登录态
  }).catch(function (e) {
    if (done) return;
    done = true;
    clearTimeout(to);
    pushLog("[flags] 读取异常：" + e);
    again("异常");
  });
}

// 心跳顺带报活：面板在前台时不应该被系统降频（配合 WebView2 抗遮挡参数）
setInterval(function () {
  if (!API || !API.get_state) return;
  API.get_state().then(function (s) {
    if (!s) return;
    if (s.busy && !ACT && !BUSY) setStatus(s.msg || "后台在忙…", s.kind || "warn");
  }).catch(function () {});
}, 8000);

/* 布局自检：把关键控件的屏幕坐标打一条日志，方便远程排查“点了没反应/按钮跑位” */
function logLayout() {
  try {
    var ids = ["btn-refresh", "btn-claim", "btn-dist", "btn-more", "btn-top", "more-menu", "auto-info"];
    var out = ids.map(function (id) {
      var el = $(id);
      if (!el) return id + "=缺";
      var r = el.getBoundingClientRect();
      return id + "=" + Math.round(r.left) + "," + Math.round(r.top) + "," +
             Math.round(r.width) + "x" + Math.round(r.height);
    }).join(" | ");
    out += " | dpr=" + (window.devicePixelRatio || 1) +
           " | inner=" + window.innerWidth + "x" + window.innerHeight;
    pushLog("[layout] " + out);
  } catch (e) {}
}

whenReady(function () {
  boot();
  setTimeout(loadFlags, 1200);
  setTimeout(logLayout, 2600);
});

/* ==================== 0.9.0 布局可调：分区高度拖动 + 列宽拖动 ====================
   状态全部留在前端 localStorage，不碰 Python 侧：
     wm.layout.v2 -> {model: px, stab: px}                     两个下分区的高度
     wm.cols.v1   -> {"acct-table": {w: [...], f: true}, ...}   三张表的列宽
   交互约定：拖分隔条改高度 / 拖表头右边界改列宽 / 双击任一拖拽点恢复默认。 */
(function () {
  "use strict";

  var LAYOUT_KEY = "wm.layout.v2", COLS_KEY = "wm.cols.v1";
  var DEF_MODEL = 172, DEF_STAB = 112;      /* 与 CSS 的 --h-model / --h-stab 保持一致 */
  var MIN_ACCT = 132, MIN_HALF = 92, MIN_COL = 42, MAX_COL = 900;
  var doc = document;

  function clamp(v, lo, hi) { return v < lo ? lo : (v > hi ? hi : v); }
  function rd(v) { return Math.round(v); }
  function rect(el) { return el ? el.getBoundingClientRect() : { width: 0, height: 0 }; }
  function lsGet(k) {
    try {
      var v = JSON.parse(localStorage.getItem(k) || "{}");
      return (v && typeof v === "object") ? v : {};
    } catch (e) { return {}; }
  }
  function lsSet(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} }

  var panel = {
    acct: doc.querySelector('[data-panel="acct"]'),
    model: doc.querySelector('[data-panel="model"]'),
    stab: doc.querySelector('[data-panel="stab"]')
  };
  if (!panel.acct || !panel.model || !panel.stab) return;

  /* ---------------------------------------------------------- 数值气泡 */
  var tipEl = null;
  function tipShow(x, y, text) {
    if (!tipEl) {
      tipEl = doc.createElement("div");
      tipEl.className = "resize-tip";
      doc.body.appendChild(tipEl);
    }
    tipEl.textContent = text;
    tipEl.classList.add("on");
    tipShow.move(x, y);
  }
  tipShow.move = function (x, y) {
    if (!tipEl) return;
    tipEl.style.left = rd(x + 14) + "px";
    tipEl.style.top = rd(y + 12) + "px";
  };
  function tipHide() { if (tipEl) tipEl.classList.remove("on"); }

  /* ---------------------------------------------------------- 分区高度 */
  var layout = lsGet(LAYOUT_KEY);

  function setH(name, h) { panel[name].style.height = rd(h) + "px"; }
  function clearH(name) { panel[name].style.height = ""; }

  /* 三个分区加起来能用的高度（不含顶栏/状态栏/分隔条） */
  function availH() {
    var top = rect(doc.querySelector(".topbar")).height + rect(doc.getElementById("stats")).height;
    var foot = rect(doc.querySelector("footer.foot")).height;
    var sp = 0;
    [].forEach.call(doc.querySelectorAll(".splitter"), function (e) { sp += rect(e).height; });
    return window.innerHeight - rd(top) - rd(foot) - rd(sp);
  }

  /* 恢复存档高度；窗口放不下时按比例收敛，保证账号表至少 MIN_ACCT */
  function applyLayout() {
    var mT = (layout.model >= MIN_HALF) ? layout.model : DEF_MODEL;
    var sT = (layout.stab >= MIN_HALF) ? layout.stab : DEF_STAB;
    var avail = availH();
    if (avail > 0) {
      var room = Math.max(MIN_HALF * 2, avail - MIN_ACCT);
      if (mT + sT > room) {
        var k = room / (mT + sT);
        mT = Math.max(MIN_HALF, rd(mT * k));
        sT = Math.max(MIN_HALF, rd(sT * k));
        setH("model", mT);
        setH("stab", sT);
        return;
      }
    }
    if (layout.model >= MIN_HALF) setH("model", mT); else clearH("model");
    if (layout.stab >= MIN_HALF) setH("stab", sT); else clearH("stab");
  }

  function markSizing(names, on) {
    for (var i = 0; i < names.length; i++) {
      if (panel[names[i]]) panel[names[i]].classList[on ? "add" : "remove"]("sizing");
    }
  }

  function pinHalf() {          /* 拖动前把两个下分区钉成实际像素高，避免 flex 抖动 */
    if (!panel.model.style.height) setH("model", rect(panel.model).height);
    if (!panel.stab.style.height) setH("stab", rect(panel.stab).height);
  }

  function dragVert(sp, key, apply) {
    if (!sp) return;
    sp.addEventListener("pointerdown", function (e) {
      if (e.button !== 0) return;
      e.preventDefault();
      pinHalf();
      var startY = e.clientY;
      var ctx = {
        acctH: rect(panel.acct).height,
        modelH: rect(panel.model).height,
        stabH: rect(panel.stab).height
      };
      ctx.total = ctx.acctH + ctx.modelH + ctx.stabH;
      var names = key === "model-stab" ? ["model", "stab"] : ["model"];
      var moved = false;
      sp.classList.add("active");
      doc.body.classList.add("resizing-y");
      markSizing(names, true);
      tipShow(e.clientX, e.clientY, "拖动调整");
      try { sp.setPointerCapture(e.pointerId); } catch (_) {}

      function move(ev) {
        var dy = ev.clientY - startY;
        if (Math.abs(dy) > 1) moved = true;
        var label = apply(dy, ctx);
        tipShow(ev.clientX, ev.clientY, label);
      }
      function up() {
        sp.removeEventListener("pointermove", move);
        sp.removeEventListener("pointerup", up);
        sp.removeEventListener("pointercancel", up);
        try { sp.releasePointerCapture(e.pointerId); } catch (_) {}
        sp.classList.remove("active");
        doc.body.classList.remove("resizing-y");
        markSizing(names, false);
        tipHide();
        if (moved) lsSet(LAYOUT_KEY, layout);
      }
      sp.addEventListener("pointermove", move);
      sp.addEventListener("pointerup", up);
      sp.addEventListener("pointercancel", up);
    });
    sp.addEventListener("dblclick", function (e) {
      e.preventDefault();
      resetLayout(true);
    });
  }

  /* 上边界：账号表吃掉剩余，模型表高度直接跟随鼠标 */
  function applyAcctModel(dy, ctx) {
    var maxModel = Math.max(MIN_HALF, ctx.total - ctx.stabH - MIN_ACCT);
    var h = clamp(ctx.modelH - dy, MIN_HALF, maxModel);
    setH("model", h);
    layout.model = rd(h);
    return "模型表 " + rd(h) + " px";
  }

  /* 下边界：模型表与稳定性此消彼长，账号表不受影响 */
  function applyModelStab(dy, ctx) {
    var pair = ctx.modelH + ctx.stabH;
    var mh = clamp(ctx.modelH + dy, MIN_HALF, Math.max(MIN_HALF, pair - MIN_HALF));
    var sh = Math.max(MIN_HALF, pair - mh);
    setH("model", mh);
    setH("stab", sh);
    layout.model = rd(mh);
    layout.stab = rd(sh);
    return "模型 " + rd(mh) + " / 稳定性 " + rd(sh) + " px";
  }

  function resetLayout(notify) {
    delete layout.model;
    delete layout.stab;
    clearH("model");
    clearH("stab");
    lsSet(LAYOUT_KEY, layout);
    if (notify && typeof toast === "function") toast("分区高度已恢复默认", "ok", 1600);
    pushLog("[layout2] 分区高度复位 model=" + rd(rect(panel.model).height) +
            " stab=" + rd(rect(panel.stab).height));
  }

  /* ---------------------------------------------------------- 列宽 */
  var colState = lsGet(COLS_KEY);
  var TABLE_IDS = ["acct-table", "model-table", "stab-table"];

  function initCols(table) {
    if (!table) return;
    var ths = [].slice.call(table.querySelectorAll("thead th"));
    if (ths.length < 2) return;
    var key = table.id;
    var initW = ths.map(function (th) { return Math.max(MIN_COL, rd(rect(th).width)); });
    var st = colState[key];
    var widths = (st && st.w && st.w.length === ths.length) ? st.w.slice() : initW.slice();
    var filled = !(st && st.f === false);
    table.classList.add("colres");

    function render() {
      var cw = (table.parentNode ? table.parentNode.clientWidth : 0) - 2;
      var sum = 0, i;
      for (i = 0; i < widths.length; i++) sum += widths[i];
      var last = widths.length - 1;
      var eff = widths.slice();
      if (filled && sum < cw) eff[last] = widths[last] + (cw - sum);
      var total = 0;
      for (i = 0; i < eff.length; i++) {
        eff[i] = Math.max(MIN_COL, rd(eff[i]));
        total += eff[i];
        ths[i].style.width = eff[i] + "px";
      }
      table.style.width = Math.max(total, cw) + "px";
    }

    function persist() {
      colState[key] = { w: widths.slice(), f: filled };
      lsSet(COLS_KEY, colState);
    }

    render();
    table.__colRender = render;

    ths.forEach(function (th, i) {
      var g = doc.createElement("span");
      g.className = "col-grip";
      th.appendChild(g);

      g.addEventListener("pointerdown", function (e) {
        if (e.button !== 0) return;
        e.preventDefault();
        e.stopPropagation();
        var startX = e.clientX;
        var startW = rect(th).width;
        var moved = false;
        if (i === widths.length - 1) filled = false;   /* 手定最后一列后不再自动填充 */
        th.classList.add("gripping");
        doc.body.classList.add("resizing-x");
        try { g.setPointerCapture(e.pointerId); } catch (_) {}
        tipShow(e.clientX, e.clientY, rd(startW) + " px");

        function move(ev) {
          var w = rd(clamp(startW + (ev.clientX - startX), MIN_COL, MAX_COL));
          if (w !== rd(startW)) moved = true;
          widths[i] = w;
          render();
          tipShow.move(ev.clientX, ev.clientY);
          if (tipEl) tipEl.textContent = w + " px";
        }
        function up() {
          g.removeEventListener("pointermove", move);
          g.removeEventListener("pointerup", up);
          g.removeEventListener("pointercancel", up);
          try { g.releasePointerCapture(e.pointerId); } catch (_) {}
          th.classList.remove("gripping");
          doc.body.classList.remove("resizing-x");
          tipHide();
          if (moved) persist();
        }
        g.addEventListener("pointermove", move);
        g.addEventListener("pointerup", up);
        g.addEventListener("pointercancel", up);
      });

      g.addEventListener("dblclick", function (e) {
        e.preventDefault();
        e.stopPropagation();
        widths[i] = initW[i];
        filled = true;
        render();
        persist();
        if (typeof toast === "function") toast("「" + (th.textContent || "该列").trim() + "」列宽已复位", "ok", 1400);
      });
    });
  }

  /* ---------------------------------------------------------- 装配 */
  function boot2() {
    applyLayout();
    dragVert(doc.querySelector('[data-split="acct-model"]'), "acct-model", applyAcctModel);
    dragVert(doc.querySelector('[data-split="model-stab"]'), "model-stab", applyModelStab);
    TABLE_IDS.forEach(function (id) { initCols(doc.getElementById(id)); });
    /* 日志等 pywebview 桥就绪再打，否则会被丢弃 */
    setTimeout(function () {
      pushLog("[layout2] 拖拽就绪 acct=" + rd(rect(panel.acct).height) +
              " model=" + rd(rect(panel.model).height) +
              " stab=" + rd(rect(panel.stab).height) +
              " default=" + DEF_MODEL + "/" + DEF_STAB +
              " splitters=" + doc.querySelectorAll(".splitter").length +
              " grips=" + doc.querySelectorAll(".col-grip").length);
    }, 1800);
  }

  var rt = null;
  window.addEventListener("resize", function () {
    if (rt) clearTimeout(rt);
    rt = setTimeout(function () {
      applyLayout();
      TABLE_IDS.forEach(function (id) {
        var t = doc.getElementById(id);
        if (t && t.__colRender) t.__colRender();
      });
    }, 150);
  });

  if (doc.readyState === "loading") {
    doc.addEventListener("DOMContentLoaded", boot2, { once: true });
  } else {
    boot2();
  }
})();
