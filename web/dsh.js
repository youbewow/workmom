/* workmom · DSH 模型桥（0.9.7）
 * 面板上点几下：把 workmom 反代里的模型 加进 / 换成 / 删出 DeepSeek Harness。
 * 只碰 cordis.patch.yml 里 WB provider 的 models 清单，provider 定义、credential、别的 provider 一概不动。
 * 底层：panel_actions.do_dsh_* -> wm_dsh.py
 */
(function () {
  "use strict";

  var S = null;              // 最近一次 snapshot
  var PEND = null;           // 待提交改动 {add:[], replace:[], remove:[]}
  var BUSY = false;
  var ACK_MISS = false;      // 已对"反代里没有该模型"做过一次确认

  function api() { return (window.pywebview && window.pywebview.api) || null; }
  function $(id) { return document.getElementById(id); }
  function esc(t) {
    return String(t == null ? "" : t).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function status(t, kind) {
    try { if (typeof setStatus === "function") setStatus(t, kind || "ok"); } catch (e) {}
  }
  function toast(t) {
    try { if (typeof window.__toast === "function") window.__toast(t); } catch (e) {}
  }
  function logline(t) {
    var el = $("dsh-log");
    if (!el) return;
    var d = document.createElement("div");
    d.className = "dsh-logline";
    d.textContent = "[" + new Date().toTimeString().slice(0, 8) + "] " + t;
    el.appendChild(d);
    el.scrollTop = el.scrollHeight;
  }

  /* ---------------- 样式 ---------------- */
  function injectStyle() {
    if ($("dsh-style")) return;
    var css = ''
      + '#dsh-mask{position:fixed;inset:0;background:rgba(8,10,14,.62);backdrop-filter:blur(3px);z-index:9000;display:flex;align-items:center;justify-content:center}'
      + '#dsh-mask[hidden]{display:none}'
      + '#dsh-box{width:min(980px,94vw);max-height:92vh;display:flex;flex-direction:column;background:#12161d;color:#e6ebf2;'
      + 'border:1px solid #2a3340;border-radius:14px;box-shadow:0 24px 70px rgba(0,0,0,.6);overflow:hidden;font-size:13px}'
      + '.dsh-head{display:flex;align-items:center;gap:10px;padding:14px 16px;border-bottom:1px solid #232b36;background:linear-gradient(180deg,#18202b,#141a23)}'
      + '.dsh-head h3{margin:0;font-size:15px;font-weight:600;letter-spacing:.3px}'
      + '.dsh-head .grow{flex:1}'
      + '.dsh-x{background:transparent;border:0;color:#8b98a8;font-size:20px;line-height:1;cursor:pointer;padding:2px 6px;border-radius:6px}'
      + '.dsh-x:hover{background:#232c39;color:#fff}'
      + '.dsh-body{padding:12px 16px;overflow:auto}'
      + '.dsh-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px}'
      + '.dsh-lab{color:#8b98a8;font-size:12px;min-width:52px}'
      + '.dsh-sel,.dsh-in{background:#0d1218;border:1px solid #2b3542;color:#dfe6ef;border-radius:8px;padding:5px 8px;font-size:12px;outline:none}'
      + '.dsh-sel:focus,.dsh-in:focus{border-color:#3f7cff}'
      + '.dsh-in.sm{width:150px}'
      + '.dsh-in.sm2{width:210px}'
      + '.dsh-pill{display:inline-flex;align-items:center;gap:6px;background:#0f151d;border:1px solid #26303c;border-radius:999px;padding:3px 10px;font-size:11px;color:#9fb0c4}'
      + '.dsh-pill b{color:#dfe8f3;font-weight:600}'
      + '.dsh-tbl{width:100%;border-collapse:collapse;margin-top:4px}'
      + '.dsh-tbl th{text-align:left;font-weight:500;color:#7f8d9e;font-size:11px;padding:6px 8px;border-bottom:1px solid #232b36;white-space:nowrap}'
      + '.dsh-tbl td{padding:5px 8px;border-bottom:1px solid #1b222c;vertical-align:middle}'
      + '.dsh-tbl tr.del td{opacity:.42;text-decoration:line-through}'
      + '.dsh-tbl tr.add td{background:rgba(46,160,67,.07)}'
      + '.dsh-code{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#c8d6e6}'
      + '.dsh-mini{background:#1b2431;border:1px solid #2c3846;color:#b9c7d8;border-radius:7px;padding:3px 9px;font-size:11px;cursor:pointer;white-space:nowrap}'
      + '.dsh-mini:hover{background:#243043;color:#fff}'
      + '.dsh-mini.red:hover{background:#4a2027;border-color:#7a2b36;color:#ffd7dc}'
      + '.dsh-mini.on{background:#1f3a2a;border-color:#2f6b45;color:#9ae6b4}'
      + '.dsh-st{font-size:11px;color:#8b98a8;white-space:nowrap}'
      + '.dsh-st.ok{color:#63e6a0}.dsh-st.bad{color:#ff8d8d}.dsh-st.warn{color:#ffd479}'
      + '.dsh-foot{display:flex;align-items:center;gap:8px;padding:10px 16px;border-top:1px solid #232b36;background:#141a23}'
      + '.dsh-foot .grow{flex:1}'
      + '.dsh-btn{background:#1d4ed8;border:1px solid #2f6df0;color:#fff;border-radius:8px;padding:7px 14px;font-size:12px;cursor:pointer;font-weight:500}'
      + '.dsh-btn:hover{background:#2563eb}'
      + '.dsh-btn:disabled{opacity:.45;cursor:not-allowed}'
      + '.dsh-btn.gray{background:#232c39;border-color:#33404f;color:#cfd9e6}'
      + '.dsh-btn.gray:hover{background:#2b3543}'
      + '.dsh-log{max-height:110px;overflow:auto;border-top:1px solid #232b36;background:#0d1218;padding:8px 16px;font-family:ui-monospace,Consolas,monospace;font-size:11px;color:#8fa2b8}'
      + '.dsh-logline{white-space:pre-wrap;line-height:1.55}'
      + '.dsh-tip{color:#6f7d8e;font-size:11px;margin:2px 0 8px}'
      + '.dsh-sec{display:flex;align-items:center;gap:8px;margin:12px 0 4px;color:#9fb0c4;font-size:12px}'
      + '.dsh-sec:before{content:"";width:3px;height:12px;background:#3f7cff;border-radius:2px;display:inline-block}'
      + '.dsh-sec .grow{flex:1}'
      + '#dsh-relaybox{border:1px solid #24303d;border-radius:10px;padding:10px 12px;margin:6px 0 10px;background:#0f151d}'
      + '.dsh-relaygrid{display:flex;flex-wrap:wrap;gap:6px;max-height:150px;overflow:auto}'
      + '.dsh-chip{background:#182231;border:1px solid #2b3a4b;color:#bccbdc;border-radius:8px;padding:4px 9px;'
      + 'font-size:11px;cursor:pointer;display:inline-flex;align-items:center;gap:6px}'
      + '.dsh-chip:hover{background:#213046;color:#fff;border-color:#3f7cff}'
      + '.dsh-chip.have{opacity:.45;cursor:not-allowed;border-style:dashed}'
      + '.dsh-chip i{font-style:normal;font-size:10px;color:#7f8d9e}';
    var st = document.createElement("style");
    st.id = "dsh-style";
    st.textContent = css;
    document.head.appendChild(st);
  }

  /* ---------------- 骨架 ---------------- */
  function injectBox() {
    if ($("dsh-mask")) return;
    var div = document.createElement("div");
    div.id = "dsh-mask";
    div.hidden = true;
    div.innerHTML = ''
      + '<div id="dsh-box">'
      + '  <div class="dsh-head"><h3>DSH 模型桥</h3>'
      + '    <span class="dsh-pill" id="dsh-dshpid">DSH -</span>'
      + '    <span class="grow"></span>'
      + '    <button class="dsh-x" id="dsh-close" title="关闭">×</button>'
      + '  </div>'
      + '  <div class="dsh-body">'
      + '    <div class="dsh-row">'
      + '      <span class="dsh-lab">配置</span>'
      + '      <select class="dsh-sel" id="dsh-profile"></select>'
      + '      <span class="dsh-lab">provider</span>'
      + '      <select class="dsh-sel" id="dsh-provider"></select>'
      + '      <span class="dsh-pill" id="dsh-base">-</span>'
      + '      <span class="grow"></span>'
      + '      <button class="dsh-mini" id="dsh-reload">重读配置</button>'
      + '    </div>'
      + '    <div class="dsh-tip" id="dsh-file">-</div>'
      + '    <div class="dsh-sec">反代白名单（新模型能不能被认出来）<span class="grow"></span>'
      + '      <button class="dsh-mini" id="dsh-wl-refresh">刷新</button></div>'
      + '    <div class="dsh-tip" id="dsh-wl-tip">反代认不出模型名就会静默回落成默认模型，还照样返回 200。加进白名单前必须探活。</div>'
      + '    <div class="dsh-row">'
      + '      <span class="dsh-lab">加白名单</span>'
      + '      <input class="dsh-in sm2" id="dsh-wl-in" placeholder="新模型名，如 glm-5.4（空格/逗号可填多个）">'
      + '      <button class="dsh-mini" id="dsh-wl-add">探活并加入</button>'
      + '      <label class="dsh-tip" style="margin:0;white-space:nowrap"><input type="checkbox" id="dsh-wl-todsh"> 顺手写进 DSH</label>'
      + '    </div>'
      + '    <div id="dsh-wl-gaps" class="dsh-tip"></div>'
      + '    <div id="dsh-wl-box" style="max-height:150px;overflow:auto"></div>'
      + '    <div class="dsh-sec">反代里能用的模型<span class="grow"></span>'
      + '      <button class="dsh-mini" id="dsh-relay">看反代清单</button></div>'
      + '    <div id="dsh-relaybox" hidden></div>'
      + '    <div class="dsh-tip">把 DSH 里想换掉/想加的模型填在右边。留空=不改名；点「删」=从 DSH 拿掉；填了新名字=改成新名字（原模型的思考参数会跟着走）。</div>'
      + '    <table class="dsh-tbl"><thead><tr>'
      + '      <th style="width:30px">#</th><th>DSH 里的模型</th><th style="width:190px">改成</th>'
      + '      <th style="width:210px">反代探活</th><th style="width:120px">操作</th>'
      + '    </tr></thead><tbody id="dsh-models"></tbody></table>'
      + '    <div class="dsh-row" style="margin-top:10px">'
      + '      <span class="dsh-lab">新增</span>'
      + '      <input class="dsh-in sm2" id="dsh-add-in" placeholder="反代模型名，如 minimax-m4">'
      + '      <button class="dsh-mini" id="dsh-add">＋ 加进清单</button>'
      + '      <span class="dsh-tip" style="margin:0">按回车也能加</span>'
      + '    </div>'
      + '    <div class="dsh-sec">改动预览<span class="grow"></span>'
      + '      <button class="dsh-mini" id="dsh-reset">丢弃改动</button></div>'
      + '    <div class="dsh-tip" id="dsh-preview">还没改。</div>'
      + '  </div>'
      + '  <div class="dsh-foot">'
      + '    <button class="dsh-btn" id="dsh-save">保存并写入 DSH</button>'
      + '    <button class="dsh-btn gray" id="dsh-restart">重启 DSH 生效</button>'
      + '    <button class="dsh-btn gray" id="dsh-restore">备份回滚</button>'
      + '    <span class="grow"></span>'
      + '    <button class="dsh-btn gray" id="dsh-probe">全部探活</button>'
      + '  </div>'
      + '  <div class="dsh-log" id="dsh-log"></div>'
      + '</div>';
    document.body.appendChild(div);

    $("dsh-close").addEventListener("click", close);
    $("dsh-mask").addEventListener("click", function (e) { if (e.target.id === "dsh-mask") close(); });
    $("dsh-reload").addEventListener("click", function () { load(true); });
    $("dsh-profile").addEventListener("change", function () { load(true); });
    $("dsh-provider").addEventListener("change", function () { load(true); });
    $("dsh-add").addEventListener("click", addFromInput);
    $("dsh-add-in").addEventListener("keydown", function (e) { if (e.key === "Enter") addFromInput(); });
    $("dsh-save").addEventListener("click", save);
    $("dsh-probe").addEventListener("click", probeAll);
    $("dsh-restart").addEventListener("click", restartDsh);
    $("dsh-restore").addEventListener("click", restoreBackup);
    $("dsh-reset").addEventListener("click", function () { load(true); logline("已丢弃未保存改动"); });
    $("dsh-relay").addEventListener("click", showRelayModels);
    $("dsh-wl-refresh").addEventListener("click", loadWhitelist);
    $("dsh-wl-add").addEventListener("click", addWhitelist);
    $("dsh-wl-in").addEventListener("keydown", function (e) { if (e.key === "Enter") addWhitelist(); });
  }

  function sel() {
    return {
      profile: $("dsh-profile") && $("dsh-profile").value || null,
      provider: $("dsh-provider") && $("dsh-provider").value || null
    };
  }

  /* ---------------- 数据 ---------------- */
  function load(keepMsg) {
    var A = api();
    if (!A) { logline("pywebview.api 没就绪，等一下再试"); return; }
    var s = sel();
    setBusy(true, "读取 DSH 配置…");
    A.dsh_snapshot(s.profile, s.provider).then(function (r) {
      setBusy(false);
      if (!r || r.ok === false && !r.models) {
        logline("读取失败：" + ((r && (r.error || r.msg)) || "未知错误"));
        return;
      }
      S = r;
      PEND = { add: [], replace: [], remove: [] };
      ACK_MISS = false;
      var _sb = $("dsh-save"); if (_sb) _sb.textContent = "保存并写入 DSH";
      render();
      if (!keepMsg) logline("已读取：" + (r.file || "-") + "，provider=" + (r.provider || "-"));
    }).catch(function (e) { setBusy(false); logline("读取异常：" + e); });
  }

  function render() {
    if (!S) return;
    $("dsh-dshpid").innerHTML = S.running
      ? "DSH <b>运行中</b> · PID " + (S.pids || []).slice(0, 2).join(",") + ((S.pids || []).length > 2 ? "…" : "")
      : "DSH <b>未运行</b>";
    $("dsh-file").textContent = S.file ? ("配置文件：" + S.file) : "-";
    $("dsh-base").textContent = S.baseURL ? (S.displayName || S.provider) + " → " + S.baseURL : "-";

    var pf = $("dsh-profile");
    pf.innerHTML = (S.profiles || []).map(function (p) {
      return '<option value="' + esc(p.name) + '"' + (p.name === S.profile ? " selected" : "") + ">" + esc(p.name) + (p.exists ? "" : "（缺文件）") + "</option>";
    }).join("") || '<option value="">-</option>';

    var pv = $("dsh-provider");
    pv.innerHTML = (S.providers || []).map(function (p) {
      return '<option value="' + esc(p.key) + '"' + (p.key === S.provider ? " selected" : "") + ">"
        + esc(p.key) + (p.displayName ? " · " + esc(p.displayName) : "") + " （" + (p.n_models || 0) + "）</option>";
    }).join("") || '<option value="">-</option>';

    var tb = $("dsh-models");
    tb.innerHTML = "";
    (S.models || []).forEach(function (m, i) {
      var tr = document.createElement("tr");
      tr.dataset.id = m.id;
      tr.innerHTML = ''
        + '<td class="dsh-st">' + (i + 1) + "</td>"
        + '<td><span class="dsh-code">' + esc(m.id) + "</span></td>"
        + '<td><input class="dsh-in sm" data-rep="' + esc(m.id) + '" placeholder="不改"></td>'
        + '<td class="dsh-st" data-probe="' + esc(m.id) + '">未测</td>'
        + '<td><button class="dsh-mini red" data-del="' + esc(m.id) + '">删</button></td>';
      tb.appendChild(tr);
    });
    // 待提交的新增行
    PEND.add.forEach(function (a) {
      var tr = document.createElement("tr");
      tr.className = "add";
      tr.innerHTML = '<td class="dsh-st">＋</td><td><span class="dsh-code">' + esc(a.id)
        + '</span> <span class="dsh-st warn">待添加</span></td><td colspan="2" class="dsh-st">保存后写入 DSH</td>'
        + '<td><button class="dsh-mini" data-undo="' + esc(a.id) + '">撤</button></td>';
      tb.appendChild(tr);
    });

    tb.querySelectorAll("[data-del]").forEach(function (b) {
      b.addEventListener("click", function () {
        var id = b.dataset.del;
        var tr = b.closest("tr");
        if (S.models.length - PEND.remove.length <= 1) { logline("至少留一个模型，不能全删"); return; }
        PEND.remove.push(id);
      resetAck();
        tr.classList.add("del");
        b.classList.add("on");
        b.textContent = "已标记删";
        b.onclick = function () {
          PEND.remove = PEND.remove.filter(function (x) { return x !== id; });
          tr.classList.remove("del");
          b.classList.remove("on");
          b.textContent = "删";
          renderPreview();
        };
        renderPreview();
      });
    });
    tb.querySelectorAll("[data-undo]").forEach(function (b) {
      b.addEventListener("click", function () {
        PEND.add = PEND.add.filter(function (x) { return x.id !== b.dataset.undo; });
        render(); renderPreview();
      });
    });
    tb.querySelectorAll("[data-rep]").forEach(function (inp) {
      inp.addEventListener("input", function () {
        var old = inp.dataset.rep;
        var nv = inp.value.trim();
        PEND.replace = PEND.replace.filter(function (r) { return r.old !== old; });
        if (nv && nv !== old) PEND.replace.push({ old: old, new: nv });
        resetAck();
        renderPreview();
      });
    });
    renderPreview();
  }

  function renderPreview() {
    var parts = [];
    if (PEND.replace.length) parts.push("换：" + PEND.replace.map(function (r) { return r.old + " → " + r.new; }).join("、"));
    if (PEND.add.length) parts.push("加：" + PEND.add.map(function (a) { return a.id; }).join("、"));
    if (PEND.remove.length) parts.push("删：" + PEND.remove.join("、"));
    $("dsh-preview").textContent = parts.length ? parts.join(" ｜ ") : "还没改。";
  }

  function addModel(id) {
    id = (id || "").trim();
    if (!id) return false;
    if (PEND.add.some(function (a) { return a.id === id; })) { logline(id + " 已在待添加列表"); return false; }
    var exists = (S && S.models || []).some(function (m) { return m.id === id; });
    if (exists) { logline(id + " 已经在这个 provider 里了"); return false; }
    PEND.add.push({ id: id });
    resetAck();
    render();
    logline("已加入待提交：" + id);
    return true;
  }

  function addFromInput() {
    var inp = $("dsh-add-in");
    if (addModel(inp.value)) inp.value = "";
  }

  /* ---------------- 动作 ---------------- */
  function setBusy(b, msg) {
    BUSY = b;
    ["dsh-save", "dsh-probe", "dsh-restart", "dsh-restore", "dsh-reload", "dsh-add", "dsh-wl-add", "dsh-wl-refresh"].forEach(function (id) {
      var el = $(id); if (el) el.disabled = b;
    });
    if (b && msg) status(msg);
    else if (!b) status("DSH 模型桥就绪");
  }

  /* 改动一变，之前那次"仍然写入"的确认就作废，防止误点 */
  function resetAck() {
    ACK_MISS = false;
    var b = $("dsh-save"); if (b) b.textContent = "保存并写入 DSH";
  }
  /* 算一下本次写入之后 DSH 里的模型清单 */
  function targetsAfter() {
    var cur = ((S && S.models) || []).map(function (m) { return m.id; });
    PEND.remove.forEach(function (x) { cur = cur.filter(function (y) { return y !== x; }); });
    PEND.replace.forEach(function (p) {
      cur = cur.map(function (y) { return y === p.old ? p.new : y; });
    });
    PEND.add.forEach(function (x) { if (cur.indexOf(x) < 0) cur.push(x); });
    return cur;
  }

  function save() {
    if (BUSY) return;
    if (!PEND.replace.length && !PEND.add.length && !PEND.remove.length) {
      logline("没有改动，先改点东西再保存");
      return;
    }
    var s = sel();
    var want = targetsAfter();

    /* 前置把关：反代里没有的模型写进 DSH 只会被静默回落到默认模型，
       这里先查一遍反代清单，缺的必须让用户再点一次确认，绝不让它悄悄写进去。 */
    setBusy(true, "正在核对反代清单…");
    api().dsh_relay().then(function (r) {
      var have = {};
      ((r && r.ids) || (r && r.models) || []).forEach(function (m) {
        have[typeof m === "string" ? m : m.id] = 1;
      });
      var miss = want.filter(function (x) { return !have[x]; });
      if (miss.length && !ACK_MISS) {
        setBusy(false);
        ACK_MISS = true;
        var btn = $("dsh-save");
        if (btn) btn.textContent = "仍然写入（" + miss.length + " 个反代里没有）";
        status("⚠ 反代里没有：" + miss.join("、"));
        logline("⚠ 这些模型 workmom 反代里没有：" + miss.join("、"));
        logline("   写进 DSH 也调不通，会被静默回落到默认模型（多半是 kimi-k3.1-pro）。");
        logline("   请先确认模型名对不对；确认无误要硬写，再点一次按钮。");
        return;
      }
      doWrite(s, miss);
    }).catch(function (e) {
      /* 清单取不到不阻塞主流程，但要说清楚没做校验 */
      logline("反代清单取不到（" + e + "），跳过校验直接写");
      doWrite(s, []);
    });
  }

  function doWrite(s, miss) {
    ACK_MISS = false;
    var btn = $("dsh-save");
    if (btn) btn.textContent = "保存并写入 DSH";
    setBusy(true, "正在写入 DSH 配置…");
    api().dsh_apply(PEND.add, PEND.replace, PEND.remove, s.provider, s.profile).then(function (r) {
      setBusy(false);
      if (!r) { logline("写盘无返回"); return; }
      logline((r.ok ? "✔ " : "✘ ") + (r.msg || r.error || ""));
      if (r.backup) logline("备份：" + r.backup);
      if (r.ok) {
        toast("✔ 已写入 DSH");
        load(true);
        logline("提示：DSH 里模型清单是启动时读的，点「重启 DSH 生效」才会看到新模型。");
        if (miss.length) logline("注意：其中 " + miss.join("、") + " 反代里没有，重启后大概率不可用。");
      }
    }).catch(function (e) { setBusy(false); logline("写盘异常：" + e); });
  }

  function probeAll() {
    if (BUSY || !S) return;
    var ids = (S.models || []).map(function (m) { return m.id; });
    if (!ids.length) { logline("没有模型可测"); return; }
    setBusy(true, "正在探活（每个约 3~8 秒）…");
    var i = 0, sess = sel();
    function next() {
      if (i >= ids.length) { setBusy(false); logline("探活结束"); return; }
      var batch = ids.slice(i, i + 4);
      i += 4;
      api().dsh_probe(batch, sess.provider, sess.profile, 4).then(function (r) {
        var ok = 0, fb = 0;
        ((r && r.results) || []).forEach(function (x) {
          var td = document.querySelector('[data-probe="' + x.id + '"]');
          if (td) {
            var st = x.state === "ok" ? "ok" : (x.state === "fallback" ? "warn" : "bad");
            td.className = "dsh-st " + st;
            td.textContent = (x.state === "ok" ? "可用 " : x.state === "fallback" ? "回落→" + (x.used || "?") : "不可用 ") + (x.ms ? x.ms + "ms" : "");
            td.title = x.note || "";
          }
          if (x.state === "ok") ok++; else if (x.state === "fallback") fb++;
        });
        logline("本批 " + batch.length + " 个：可用 " + ok + "、回落 " + fb);
        next();
      }).catch(function (e) { logline("探活异常：" + e); next(); });
    }
    next();
  }

  function restartDsh() {
    if (BUSY) return;
    setBusy(true, "正在重启 DSH（10~25 秒）…");
    api().dsh_restart().then(function (r) {
      logline((r && r.started) ? "已开始重启 DSH，稍后自动重读状态…" : ((r && (r.msg || r.error)) || "重启返回空"));
      setTimeout(function () { setBusy(false); load(true); logline("重启后状态已刷新"); }, 20000);
    }).catch(function (e) { setBusy(false); logline("重启异常：" + e); });
  }

  function restoreBackup() {
    if (BUSY || !S) return;
    var bs = S.backups || [];
    if (!bs.length) { logline("没有备份可回滚"); return; }
    var names = bs.map(function (b, i) { return (i + 1) + ". " + b.file; }).join("\n");
    var pick = window.prompt("选一个备份序号回滚（回车=最新）:\n" + names, "1");
    if (pick === null) return;
    var idx = Math.max(0, Math.min(bs.length - 1, (parseInt(pick, 10) || 1) - 1));
    var f = bs[idx].file;
    if (!window.confirm("确认把 " + f + " 覆盖回当前配置？（现状会先另存一份备份）")) return;
    var s = sel();
    setBusy(true, "正在回滚…");
    api().dsh_restore(f, s.profile).then(function (r) {
      setBusy(false);
      logline((r && r.ok ? "✔ " : "✘ ") + ((r && (r.msg || r.error)) || ""));
      if (r && r.ok) load(true);
    }).catch(function (e) { setBusy(false); logline("回滚异常：" + e); });
  }

  /* 反代清单：点一下就把该模型加进待提交清单（小白最爱，不用手打名字） */
  function showRelayModels() {
    var A = api();
    if (!A || !A.dsh_relay) { logline("面板后端没有 dsh_relay 接口（面板是不是没重启？）"); return; }
    setBusy(true, "正在读反代模型清单…");
    A.dsh_relay().then(function (r) {
      setBusy(false);
      if (!r || r.ok === false) { logline("读反代清单失败：" + ((r && r.msg) || "未知")); return; }
      var box = $("dsh-relaybox");
      if (!box) return;
      var have = {};
      (S.models || []).forEach(function (m) { have[m.id] = "已在 DSH"; });
      PEND.add.forEach(function (a) { have[a.id] = "待添加"; });
      var html = '<div class="dsh-tip">反代共 <b>' + (r.n || 0) + "</b> 个模型，点一下加进待提交清单（灰掉的表示已经在里面了）。</div>";
      html += '<div class="dsh-relaygrid">';
      (r.models || []).forEach(function (id) {
        var tag = have[id];
        html += '<button class="dsh-chip' + (tag ? " have" : "") + '" data-add="' + esc(id) + '"'
          + (tag ? " disabled" : "") + ">" + esc(id) + (tag ? '<i>' + tag + "</i>" : "") + "</button>";
      });
      html += "</div>";
      box.innerHTML = html;
      box.hidden = false;
      box.querySelectorAll("[data-add]").forEach(function (b) {
        b.addEventListener("click", function () {
          addModel(b.dataset.add);
          b.disabled = true; b.classList.add("have");
          b.innerHTML = esc(b.dataset.add) + "<i>待添加</i>";
        });
      });
      logline("反代清单：" + (r.n || 0) + " 个");
    }).catch(function (e) { setBusy(false); logline("取反代清单异常：" + e); });
  }

  /* ---------------- 反代白名单 ----------------
     为什么要这块：反代（server.py）只认白名单里的模型名，客户端一上新模型，
     反代认不出就把请求静默回落成默认模型，还回 200 —— 客户端看着"能用"，其实答的
     是另一个模型。所以加白名单必须探活，探活不过自动撤回。
  --------------------------------------------- */
  function loadWhitelist() {
    var A = api();
    if (!A || !A.dsh_whitelist) { logline("面板后端没有 dsh_whitelist 接口（面板是不是没重启？）"); return; }
    A.dsh_whitelist().then(function (r) {
      if (!r || r.ok === false) { logline("读白名单失败：" + ((r && r.msg) || "未知")); return; }
      var tip = $("dsh-wl-tip");
      if (tip) {
        tip.innerHTML = "白名单 <b>" + (r.count || 0) + "</b> 个"
          + (r.file ? "（" + esc(r.file).replace(/^.*[\\\/]/, "") + "）" : "")
          + "，客户端模型目录 <b>" + ((r.catalog || []).length) + "</b> 个"
          + (r.catalog_source ? "（" + esc(r.catalog_source).replace(/^.*versions[\\\/]/, "") + "）" : "");
      }
      var box = $("dsh-wl-box");
      if (box) {
        var html = "";
        (r.models || []).forEach(function (id) {
          var inDsh = (r.dsh_models || []).indexOf(id) >= 0;
          html += '<span class="dsh-chip have" title="' + esc(inDsh ? "已在 DSH 清单里" : "白名单已有") + '">'
            + esc(id) + (inDsh ? "<i>DSH</i>" : "") + "</span>";
        });
        box.innerHTML = html || '<div class="dsh-tip">白名单是空的？先看 config.json 里 known_models。</div>';
      }
      var gp = $("dsh-wl-gaps");
      var gaps = r.gaps || [];
      if (gp) {
        if (!gaps.length) {
          gp.innerHTML = "客户端里的模型反代都认得，没有缺口。";
        } else {
          gp.innerHTML = "客户端有、白名单还没有（<b>" + gaps.length + "</b> 个，点一下填进输入框）：";
          gaps.forEach(function (id) {
            gp.innerHTML += '<button class="dsh-chip" data-wl="' + esc(id) + '">' + esc(id) + "</button>";
          });
          gp.querySelectorAll("[data-wl]").forEach(function (b) {
            b.addEventListener("click", function () {
              var inp = $("dsh-wl-in");
              if (!inp) return;
              inp.value = inp.value.trim() ? (inp.value.trim() + " " + b.dataset.wl) : b.dataset.wl;
              inp.focus();
            });
          });
        }
      }
    }).catch(function (e) { logline("读白名单异常：" + e); });
  }

  function addWhitelist() {
    var A = api();
    if (!A || !A.dsh_whitelist_add) { logline("面板后端没有 dsh_whitelist_add 接口（面板是不是没重启？）"); return; }
    var raw = ($("dsh-wl-in") && $("dsh-wl-in").value || "").trim();
    if (!raw) { logline("先在输入框里填模型名"); if ($("dsh-wl-in")) $("dsh-wl-in").focus(); return; }
    var ids = raw.split(/[\s,，、;；]+/).filter(function (x) { return !!x; });
    var toDsh = !!($("dsh-wl-todsh") && $("dsh-wl-todsh").checked);
    logline("白名单：开始探活 " + ids.join("、") + (toDsh ? "（通过后写进 DSH）" : ""));
    setBusy(true, "探活中，每个模型 5~40 秒…");
    A.dsh_whitelist_add(ids, false, toDsh, null, null).then(function (r) {
      setBusy(false);
      if (!r || r.ok === false) { logline("白名单没加成：" + ((r && r.msg) || "未知")); loadWhitelist(); return; }
      logline("白名单：" + (r.msg || "完成"));
      var p = r.payload || {};
      (p.failed || []).forEach(function (f) {
        logline("  没通过 " + f.id + " → " + (f.state || "?") + "：" + (f.note || ""));
      });
      var inp = $("dsh-wl-in");
      if (inp) inp.value = "";
      loadWhitelist();
      if (toDsh) load(true);
    }).catch(function (e) { setBusy(false); logline("白名单异常：" + e); });
  }

  /* ---------------- 开关 ---------------- */
  function open() {
    injectStyle(); injectBox();
    $("dsh-mask").hidden = false;
    load(true);
    loadWhitelist();
  }
  function close() { if ($("dsh-mask")) $("dsh-mask").hidden = true; }

  // 菜单/按钮触发：任何带 data-fn="dsh_bridge" 的元素
  document.addEventListener("click", function (e) {
    var t = e.target.closest && e.target.closest('[data-fn="dsh_bridge"], #btn-dsh');
    if (!t) return;
    e.preventDefault(); e.stopPropagation();
    var mm = $("more-menu"); if (mm) mm.hidden = true;
    open();
  }, true);

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && $("dsh-mask") && !$("dsh-mask").hidden) close();
  });

  window.__dshBridgeOpen = open;
  window.__dshBridgeVersion = "0.9.7";

  /* 载入自检：脚本一被加载就打一行日志到 panel_html.log，用来确认前端没吃旧缓存 */
  function boot() {
    var A = api();
    if (!A || !A.dsh_selftest) return;
    var tag = "dsh.js@0.9.7";
    try {
      var b = document.getElementById("btn-dsh");
      var r = document.getElementById("btn-refresh");
      tag += " btn-dsh=" + (b ? Math.round(b.getBoundingClientRect().left) + "x" + Math.round(b.getBoundingClientRect().width) : "缺失");
      tag += " btn-refresh=" + (r ? Math.round(r.getBoundingClientRect().left) : "缺失");
      var tb = document.querySelector(".topbtns");
      if (tb) {
        var rr = tb.getBoundingClientRect();
        tag += " topbtns=" + Math.round(rr.left) + ".." + Math.round(rr.right) + "/win" + window.innerWidth
          + (rr.right > window.innerWidth ? " 溢出!" : " 正常");
      }
    } catch (e) {}
    A.dsh_selftest(tag).then(function (res) {
      if (res && res.ok) window.__dshReady = res;
    }).catch(function () {});
  }
  if (document.readyState === "complete") setTimeout(boot, 1500);
  else window.addEventListener("load", function () { setTimeout(boot, 1500); });
})();
