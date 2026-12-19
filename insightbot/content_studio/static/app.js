(() => {
  "use strict";

  const BOOT = window.__STUDIO_BOOTSTRAP__ || {};
  const BASE = BOOT.base_path || "/studio/sunlife";
  const CSRF_HEADER = BOOT.csrf_header || "x-content-studio-csrf";

  function historyStorageKey() {
    const tid = (BOOT.tenant_id || "default").toLowerCase();
    const uname = (BOOT.user && BOOT.user.username ? BOOT.user.username : "anon").toLowerCase();
    return `cs_recent_runs_v1_${tid}_${uname}`;
  }

  function loadRecentHistory() {
    try {
      const raw = window.localStorage.getItem(historyStorageKey());
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed.slice(0, 5) : [];
    } catch {
      return [];
    }
  }

  function saveRecentHistory(items) {
    try {
      window.localStorage.setItem(historyStorageKey(), JSON.stringify(items.slice(0, 5)));
    } catch {
      // Ignore storage errors
    }
  }

  const state = {
    mode: BOOT.mode === "app" ? "write" : "login", // login | write | review | interview
    step: 1, // 1 start | 2 angles | 3 note mirror canvas
    tenant: BOOT.tenant || {},
    user: BOOT.user || null,
    kbStatus: null,

    // Slide-over Inspiration Drawer
    drawerOpen: false,
    drawerTab: "seeds", // seeds | deep
    seeds: [],
    seedsMeta: { available: false, total: 0, strategy_hidden_count: 0 },
    seedFilters: { xhs_column: "", claim_status: "", q: "" },
    expandedSeeds: new Set(),

    deepSources: [],
    deepMeta: { available: false, counts: { podcasts: 0, books: 0, total_slices: 0 } },
    deepFilters: { kind: "", q: "" },
    expandedDeep: new Set(),
    mineQueries: {},
    mineLoading: {},
    mineResults: {},

    // Topbar menu & recent history
    userMenuOpen: false,
    history: loadRecentHistory(),

    // Write flow state
    material: "",
    contentType: "刊物图文",
    selectedColumn: (BOOT.tenant && BOOT.tenant.columns && BOOT.tenant.columns[0]) || "",
    directDraftOpen: false,
    seedQuickOffset: 0,
    deepQuickOffset: 0,
    running: false,
    runningMessage: "",
    streamingText: "",

    // Step 2 angles
    angleResult: null,

    // Step 3 note mirror canvas (live editable copy + invisible seatbelt)
    draftResult: null,
    note: null, // { titles, selectedTitleIdx, cards: [{p, headline, body}], caption, tags, footnote, icebreaker }
    activeCardIdx: 0,
    seatbeltRedFindings: [],
    refineInput: "",

    // Review (QC) state
    qcForm: {
      draft_text: "",
      content_type: "刊物图文",
      review_gate: "成品送审",
      source_context: "",
    },
    qcResult: null,

    // Interview state
    interviewForm: {
      interviewee_role: (BOOT.tenant && BOOT.tenant.interviewee_roles && BOOT.tenant.interviewee_roles[0]) || "精算师",
      target_column: "",
      topic: "",
    },
    interviewResult: null,
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function sendTelemetry(event, payload = {}) {
    try {
      const headers = { "Content-Type": "application/json" };
      headers[CSRF_HEADER] = "1";
      fetch(`${BASE}/api/telemetry/event`, {
        method: "POST",
        credentials: "same-origin",
        keepalive: true,
        headers,
        body: JSON.stringify(Object.assign({ event }, payload)),
      }).catch(() => {});
    } catch {
      // Silent best-effort telemetry; never disrupt editing UX
    }
  }

  function currentNoteKey() {
    if (state.note && Array.isArray(state.note.titles) && state.note.titles.length) {
      return String(state.note.titles[state.note.selectedTitleIdx || 0] || "").slice(0, 64);
    }
    return "";
  }

  function showToast(msg) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.remove("show"), 2800);
  }

  async function copyText(text, okMsg) {
    try {
      await navigator.clipboard.writeText(text || "");
      showToast(okMsg || "已复制到剪贴板");
    } catch {
      showToast("复制失败，请手动选中文本复制");
    }
  }

  async function apiFetch(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (opts.method && opts.method.toUpperCase() !== "GET") {
      headers[CSRF_HEADER] = "1";
    }
    if (opts.body && typeof opts.body === "object" && !(opts.body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      opts = Object.assign({}, opts, { body: JSON.stringify(opts.body) });
    }
    const resp = await fetch(`${BASE}${path}`, Object.assign({ credentials: "same-origin" }, opts, { headers }));
    if (resp.status === 401 && state.mode !== "login") {
      window.location.href = `${BASE}/login`;
      throw new Error("登录状态已失效，请重新登录");
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `请求失败 (${resp.status})`);
    }
    return data;
  }

  async function consumeWorkflowStream(workflow, payload, { onStatus, onDelta } = {}) {
    const resp = await fetch(`${BASE}/api/stream/${workflow}`, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        [CSRF_HEADER]: "1",
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: JSON.stringify(payload),
    });
    if (resp.status === 401 && state.mode !== "login") {
      window.location.href = `${BASE}/login`;
      throw new Error("登录状态已失效，请重新登录");
    }
    if (!resp.ok) {
      const errData = await resp.json().catch(() => ({}));
      throw new Error(errData.detail || `请求失败 (${resp.status})`);
    }
    // Graceful fallback if ReadableStream is not supported
    if (!resp.body || typeof resp.body.getReader !== "function") {
      return apiFetch(`/api/run/${workflow}`, { method: "POST", body: payload });
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let doneResult = null;
    let streamError = null;

    const handleBlock = (rawBlock) => {
      const lines = rawBlock.split("\n");
      let evName = "message";
      const dataLines = [];
      for (const ln of lines) {
        if (ln.startsWith("event:")) evName = ln.slice(6).trim();
        else if (ln.startsWith("data:")) dataLines.push(ln.slice(5).trim());
      }
      if (!dataLines.length) return;
      let parsed = null;
      try {
        parsed = JSON.parse(dataLines.join("\n"));
      } catch {
        return;
      }
      if (evName === "status" && parsed && parsed.message && onStatus) {
        onStatus(parsed.message);
      } else if (evName === "delta" && parsed && parsed.text && onDelta) {
        onDelta(parsed.text);
      } else if (evName === "done") {
        doneResult = parsed;
      } else if (evName === "error") {
        streamError = new Error((parsed && parsed.detail) || "生成失败");
      }
    };

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
      let sepIdx;
      while ((sepIdx = buffer.indexOf("\n\n")) !== -1) {
        const block = buffer.slice(0, sepIdx).trim();
        buffer = buffer.slice(sepIdx + 2);
        if (block) handleBlock(block);
      }
    }
    const tail = buffer.trim();
    if (tail) handleBlock(tail);
    if (streamError) throw streamError;
    if (!doneResult) throw new Error("流式响应意外中断，请重试");
    return doneResult;
  }

  function extractRedFindings(lint) {
    if (!lint || !Array.isArray(lint.findings)) return [];
    return lint.findings.filter((f) => f && f.severity === "RED");
  }

  function updateLiveStreamBox() {
    const statusEl = document.getElementById("live-stream-status");
    if (statusEl) statusEl.textContent = state.runningMessage || "正在为你写…";
    const bodyEl = document.getElementById("live-stream-body");
    if (bodyEl) {
      bodyEl.textContent = state.streamingText;
      bodyEl.scrollTop = bodyEl.scrollHeight;
    }
  }

  function renderLiveStreamBlock() {
    if (!state.running) return "";
    if (!state.streamingText) {
      return `<div class="progress-card"><span class="progress-dot"></span><span id="live-stream-status">${esc(state.runningMessage || "正在为你写…")}</span></div>`;
    }
    return `
      <div class="stream-preview-card anim-in">
        <div class="stream-preview-head">
          <span class="progress-dot"></span>
          <span id="live-stream-status">${esc(state.runningMessage || "正在为你写…")}</span>
        </div>
        <div id="live-stream-body" class="stream-preview-body">${esc(state.streamingText)}</div>
      </div>
    `;
  }

  let _silentLintTimer = null;
  function scheduleSilentSeatbeltCheck() {
    clearTimeout(_silentLintTimer);
    _silentLintTimer = setTimeout(async () => {
      if (state.mode !== "write" || state.step !== 3 || !state.note) return;
      const text = serializeLiveNoteToMarkdown();
      if (!text.trim()) return;
      try {
        const data = await apiFetch("/api/lint", {
          method: "POST",
          body: { text, source_text: state.material || "" },
        });
        state.seatbeltRedFindings = extractRedFindings(data && data.lint);
        renderSeatbeltSlot();
      } catch {
        // Silent background check never interrupts editing
      }
    }, 700);
  }

  function renderSeatbeltSlot() {
    const slot = document.getElementById("seatbelt-slot");
    if (!slot) return;
    const reds = state.seatbeltRedFindings || [];
    if (!reds.length) {
      slot.innerHTML = "";
      return;
    }
    const first = reds[0];
    const more = reds.length > 1 ? `（另有 ${reds.length - 1} 处）` : "";
    slot.innerHTML = `
      <div class="seatbelt-tip anim-in" role="status">
        <div class="seatbelt-tip-text">
          小提醒：此处命中「<strong>${esc(first.matched)}</strong>」— ${esc(first.message)}${more}
        </div>
        <button type="button" id="btn-seatbelt-autofix" class="seatbelt-fix-btn" ${state.running ? "disabled" : ""}>点一下自动改合规</button>
      </div>
    `;
    const fixBtn = slot.querySelector("#btn-seatbelt-autofix");
    if (fixBtn) {
      fixBtn.addEventListener("click", () => {
        sendTelemetry("seatbelt_fixed", {
          column: state.selectedColumn,
          content_type: state.contentType,
          note_key: currentNoteKey(),
          rule_ids: reds.map((r) => r.rule_id).filter(Boolean).slice(0, 12),
        });
        const summary = reds.map((r) => `「${r.matched}」（${r.fix_hint}）`).join("；");
        runRefineNote(`请仅修正以下合规表达，保留其余内容与零小字结构不变：${summary}`);
      });
    }
  }

  // Safe client-side Markdown renderer (HTML escaped first)
  function renderMarkdown(md) {
    const lines = String(md || "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let inCode = false;
    let codeBuf = [];
    let inList = false;
    let tableRows = [];

    function flushList() {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
    }

    function flushTable() {
      if (!tableRows.length) return;
      const rows = tableRows.map((r) =>
        r.replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => inlineMd(c.trim()))
      );
      let html = "<table><thead><tr>" + rows[0].map((c) => `<th>${c}</th>`).join("") + "</tr></thead><tbody>";
      for (let i = 1; i < rows.length; i++) {
        if (rows[i].every((c) => /^:?-+:?$/.test(c.replace(/<[^>]+>/g, "")))) continue;
        html += "<tr>" + rows[i].map((c) => `<td>${c}</td>`).join("") + "</tr>";
      }
      html += "</tbody></table>";
      out.push(html);
      tableRows = [];
    }

    function inlineMd(text) {
      let s = esc(text);
      s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
      s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
      s = s.replace(/\*([^*]+)\*/g, "<em>$1</em>");
      s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
      return s;
    }

    for (const line of lines) {
      if (line.trim().startsWith("```")) {
        flushList();
        flushTable();
        if (!inCode) {
          inCode = true;
          codeBuf = [];
        } else {
          out.push(`<pre><code>${esc(codeBuf.join("\n"))}</code></pre>`);
          inCode = false;
        }
        continue;
      }
      if (inCode) {
        codeBuf.push(line);
        continue;
      }
      if (/^\|.*\|$/.test(line.trim())) {
        flushList();
        tableRows.push(line.trim());
        continue;
      } else {
        flushTable();
      }
      const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        flushList();
        out.push(`<h${hMatch[1].length}>${inlineMd(hMatch[2])}</h${hMatch[1].length}>`);
        continue;
      }
      if (/^>\s?/.test(line)) {
        flushList();
        out.push(`<blockquote>${inlineMd(line.replace(/^>\s?/, ""))}</blockquote>`);
        continue;
      }
      if (/^---+$/.test(line.trim())) {
        flushList();
        out.push("<hr />");
        continue;
      }
      const liMatch = line.match(/^\s*[-*•]\s+(.+)$/) || line.match(/^\s*\d+\.\s+(.+)$/);
      if (liMatch) {
        if (!inList) {
          out.push("<ul>");
          inList = true;
        }
        out.push(`<li>${inlineMd(liMatch[1])}</li>`);
        continue;
      } else {
        flushList();
      }
      if (line.trim() === "") continue;
      out.push(`<p>${inlineMd(line)}</p>`);
    }
    flushList();
    flushTable();
    if (inCode) out.push(`<pre><code>${esc(codeBuf.join("\n"))}</code></pre>`);
    return out.join("\n");
  }

  // ---------------- Note Serialization & Helpers ----------------
  function initEditableNote(resNote) {
    if (!resNote || !Array.isArray(resNote.cards) || !resNote.cards.length) {
      return null;
    }
    return {
      titles: Array.isArray(resNote.titles) ? resNote.titles.slice() : [],
      selectedTitleIdx: 0,
      cards: resNote.cards.map((c, idx) => ({
        p: c.p || `P${idx + 1}`,
        headline: String(c.headline || ""),
        body: String(c.body || ""),
      })),
      caption: String(resNote.caption || ""),
      tags: String(resNote.tags || ""),
      footnote: String(resNote.footnote || ""),
      icebreaker: String(resNote.icebreaker || ""),
    };
  }

  function serializeLiveNoteToMarkdown() {
    if (!state.note || !state.note.cards || !state.note.cards.length) {
      return (state.draftResult && state.draftResult.markdown) || "";
    }
    const n = state.note;
    const lines = ["## 备选标题"];
    n.titles.forEach((t, i) => lines.push(`- ${i === n.selectedTitleIdx ? "【推荐】" : ""}${t}`));
    lines.push("", "## 逐页上屏文字");
    n.cards.forEach((c) => {
      lines.push(`### ${c.p}`);
      lines.push(`**主标**：${c.headline}`);
      lines.push(`**正文**：${c.body}`, "");
    });
    lines.push("## 小红书正文", n.caption, "");
    if (n.tags) lines.push("## 话题标签", n.tags, "");
    if (n.footnote) lines.push("## 合规与口径脚注", n.footnote, "");
    if (n.icebreaker) lines.push("## 顾问私域转发参考", n.icebreaker, "");
    return lines.join("\n").trim();
  }

  function formatCardsForDesigner() {
    if (!state.note || !state.note.cards) return "";
    return state.note.cards
      .map((c) => [c.p, c.headline.trim(), c.body.trim()].filter(Boolean).join("\n"))
      .join("\n\n");
  }

  function formatCaptionForXhs() {
    if (!state.note) return (state.draftResult && state.draftResult.markdown) || "";
    const n = state.note;
    const title = n.titles[n.selectedTitleIdx] || n.titles[0] || "";
    return [title, n.caption.trim(), n.tags.trim(), n.footnote.trim()].filter(Boolean).join("\n\n");
  }

  function formatSeedAsMaterial(seed) {
    const lines = [
      `【选题标题】${seed.headline || ""}`,
      `【建议栏目 / 日期】${seed.xhs_column || "待定"} | ${seed.date || ""}`,
    ];
    if (seed.source_subject) lines.push(`【来源主题】${seed.source_subject}`);
    if (Array.isArray(seed.what_happened) && seed.what_happened.length) {
      lines.push("【核心事实】");
      seed.what_happened.forEach((w) => lines.push(`- ${w}`));
    }
    if (seed.highlight_mechanism) lines.push(`【底层机制】${seed.highlight_mechanism}`);
    if (seed.horizon) lines.push(`【长线视角】${seed.horizon}`);
    if (seed.content_seed && seed.content_seed.xhs_angle_title) {
      lines.push(`【参考切口】${seed.content_seed.xhs_angle_title}`);
      (seed.content_seed.expansion_lines || []).forEach((x) => lines.push(`  · ${x}`));
      if (seed.content_seed.compliance_pitfall) {
        lines.push(`【合规注意】${seed.content_seed.compliance_pitfall}`);
      }
    }
    if (Array.isArray(seed.sources) && seed.sources.length) {
      lines.push("【出处与要点摘录】");
      seed.sources.forEach((s) => {
        const titlePart = s.title || s.source_name || "来源";
        const srcName = s.source_name ? `${s.source_name}：` : "";
        const oneLiner = s.one_liner ? ` — ${s.one_liner}` : "";
        const urlPart = s.url && /^https?:\/\//i.test(s.url) ? ` (${s.url})` : "";
        lines.push(`- ${srcName}${titlePart}${oneLiner}${urlPart}`);
      });
    }
    return lines.join("\n");
  }

  function formatSliceAsMaterial(src, slice) {
    const kindLabel = src.kind === "podcast" ? "播客全文切片" : "经典书单切片";
    const metaBy = src.show_name || src.author || "";
    const lines = [
      `【素材来源】${kindLabel} · ${src.title || ""}${metaBy ? `（${metaBy}）` : ""}`,
      `【切片主题】${slice.topic_title || ""}`,
    ];
    if (slice.xhs_column) lines.push(`【建议栏目】${slice.xhs_column}`);
    if (slice.core_insight) lines.push(`【核心观点】${slice.core_insight}`);
    if (Array.isArray(slice.quotes) && slice.quotes.length) {
      lines.push("【代表性原话 / 表达】");
      slice.quotes.forEach((q) => lines.push(`- 「${q}」`));
    }
    if (Array.isArray(slice.data_points) && slice.data_points.length) {
      lines.push("【可引用事实与数据】");
      slice.data_points.forEach((d) => lines.push(`- ${d}`));
    }
    if (slice.xhs_angle_hint) lines.push(`【延展方向参考】${slice.xhs_angle_hint}`);
    if (slice.compliance_watchout) lines.push(`【合规注意】${slice.compliance_watchout}`);
    return lines.join("\n");
  }

  function pushHistory(kind, labelTitle, result, extra = {}) {
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, "0");
    const mm = String(now.getMinutes()).padStart(2, "0");
    const entry = {
      id: `${Date.now()}`,
      kind,
      label: `${labelTitle} · ${hh}:${mm}`,
      result,
      extra,
    };
    state.history = [entry, ...state.history].slice(0, 5);
    saveRecentHistory(state.history);
  }

  function restoreHistoryEntry(entry) {
    state.userMenuOpen = false;
    if (entry.kind === "angle") {
      state.angleResult = entry.result;
      state.mode = "write";
      state.step = 2;
    } else if (entry.kind === "draft" || entry.kind === "refine") {
      state.draftResult = entry.result;
      state.note = initEditableNote(entry.result.note);
      state.activeCardIdx = 0;
      state.selectedColumn = (entry.extra && entry.extra.column) || state.selectedColumn;
      state.contentType = (entry.extra && entry.extra.contentType) || state.contentType;
      state.seatbeltRedFindings = extractRedFindings(entry.result.lint);
      state.mode = "write";
      state.step = 3;
    } else if (entry.kind === "qc") {
      state.qcResult = entry.result;
      state.mode = "review";
    } else if (entry.kind === "interview") {
      state.interviewResult = entry.result;
      state.mode = "interview";
    }
    renderApp();
    showToast(`已恢复记录：${entry.label}`);
  }

  // ---------------- Data Loaders ----------------
  async function loadKbStatus() {
    try {
      state.kbStatus = await apiFetch("/api/kb/status");
      renderKbWarning();
    } catch {
      // Non-blocking
    }
  }

  async function loadSeeds() {
    const qs = new URLSearchParams();
    if (state.seedFilters.xhs_column) qs.set("xhs_column", state.seedFilters.xhs_column);
    if (state.seedFilters.claim_status) qs.set("claim_status", state.seedFilters.claim_status);
    if (state.seedFilters.q) qs.set("q", state.seedFilters.q);
    try {
      const data = await apiFetch(`/api/seeds?${qs.toString()}`);
      state.seeds = data.seeds || [];
      state.seedsMeta = {
        available: !!data.available,
        total: data.total || 0,
        strategy_hidden_count: data.strategy_hidden_count || 0,
      };
      renderDrawer();
      if (state.mode === "write" && state.step === 1) renderMainCanvas();
    } catch (err) {
      showToast(err.message);
    }
  }

  async function loadDeepSources() {
    const qs = new URLSearchParams();
    if (state.deepFilters.kind) qs.set("kind", state.deepFilters.kind);
    if (state.deepFilters.q) qs.set("q", state.deepFilters.q);
    try {
      const data = await apiFetch(`/api/deep-sources?${qs.toString()}`);
      state.deepSources = data.sources || [];
      state.deepMeta = {
        available: !!data.available,
        counts: data.counts || { podcasts: 0, books: 0, total_slices: 0 },
      };
      renderDrawer();
      if (state.mode === "write" && state.step === 1) renderMainCanvas();
    } catch (err) {
      showToast(err.message);
    }
  }

  async function toggleClaim(seed) {
    const isClaimed = seed.claim && seed.claim.status === "claimed";
    let note = "";
    if (!isClaimed) {
      const entered = window.prompt("可选：填写认领备注（如计划发文时间），留空直接认领：", "");
      if (entered === null) return;
      note = entered.trim();
    }
    try {
      await apiFetch(`/api/seeds/${encodeURIComponent(seed.seed_id)}/claim`, {
        method: "POST",
        body: { action: isClaimed ? "unclaim" : "claim", note },
      });
      showToast(isClaimed ? "已释放选题" : "已认领该选题");
      await loadSeeds();
    } catch (err) {
      showToast(err.message);
    }
  }

  async function mineDeepSource(src) {
    const sid = src.source_id;
    const query = (state.mineQueries[sid] || "").trim();
    if (!query) {
      showToast("请先输入想在这期播客里深挖的话题");
      return;
    }
    state.mineLoading[sid] = true;
    renderDrawer();
    try {
      const data = await apiFetch(`/api/deep-sources/${encodeURIComponent(sid)}/mine`, {
        method: "POST",
        body: { query },
      });
      state.mineResults[sid] = data;
      showToast("已从播客全文提取相关干货");
    } catch (err) {
      showToast(err.message);
    } finally {
      state.mineLoading[sid] = false;
      renderDrawer();
    }
  }

  // ---------------- Workflow API Runners (SSE Streaming) ----------------
  async function runStep1Angles() {
    if (state.running) return;
    if (!state.material.trim()) {
      showToast("请先放入素材，或打开灵感库挑一题");
      return;
    }
    state.running = true;
    state.runningMessage = "正在为你拆解切口…";
    state.streamingText = "";
    renderMainCanvas();
    try {
      const res = await consumeWorkflowStream(
        "angle",
        { source_text: state.material },
        {
          onStatus: (msg) => {
            state.runningMessage = msg;
            updateLiveStreamBox();
          },
          onDelta: (chunk) => {
            const firstChunk = !state.streamingText;
            state.streamingText += chunk;
            if (firstChunk) renderMainCanvas();
            else updateLiveStreamBox();
          },
        }
      );
      state.angleResult = res;
      state.step = 2;
      pushHistory("angle", "找切口", res);
      showToast("已生成切口，点选最顺眼的一张直接写笔记");
    } catch (err) {
      showToast(err.message);
    } finally {
      state.running = false;
      state.runningMessage = "";
      state.streamingText = "";
      renderApp();
    }
  }

  async function runDraftFromBrief(briefText, column) {
    if (state.running) return;
    if (!briefText.trim()) {
      showToast("请先输入创作要点或选择一个切口");
      return;
    }
    const chosenCol = column || state.selectedColumn || (state.tenant.columns || [""])[0] || "";
    state.selectedColumn = chosenCol;
    state.running = true;
    state.runningMessage = "正在为你撰写纯文字笔记…";
    state.streamingText = "";
    renderMainCanvas();
    try {
      const res = await consumeWorkflowStream(
        "draft",
        {
          brief_text: briefText,
          column: chosenCol,
          content_type: state.contentType || "刊物图文",
          pages: 6,
        },
        {
          onStatus: (msg) => {
            state.runningMessage = msg;
            updateLiveStreamBox();
          },
          onDelta: (chunk) => {
            const firstChunk = !state.streamingText;
            state.streamingText += chunk;
            if (firstChunk) renderMainCanvas();
            else updateLiveStreamBox();
          },
        }
      );
      state.draftResult = res;
      state.note = initEditableNote(res.note);
      state.activeCardIdx = 0;
      state.seatbeltRedFindings = extractRedFindings(res.lint);
      state.step = 3;
      pushHistory("draft", `笔记初稿 · ${chosenCol || "成稿"}`, res, {
        column: chosenCol,
        contentType: state.contentType,
      });
      showToast("笔记已生成，左侧卡片与右侧正文均可直接点字修改");
    } catch (err) {
      showToast(err.message);
    } finally {
      state.running = false;
      state.runningMessage = "";
      state.streamingText = "";
      renderApp();
    }
  }

  async function runRefineNote(overrideInstruction = "") {
    if (state.running) return;
    const instruction = (typeof overrideInstruction === "string" && overrideInstruction.trim())
      ? overrideInstruction.trim()
      : state.refineInput.trim();
    if (!instruction) {
      showToast("请写下你想微调的地方，例如：P3 更口语一点");
      return;
    }
    const liveMarkdown = serializeLiveNoteToMarkdown();
    if (!liveMarkdown) return;
    state.running = true;
    state.runningMessage = "正在按你的指令局部微调…";
    state.streamingText = "";
    renderMainCanvas();
    try {
      const res = await consumeWorkflowStream(
        "refine",
        {
          current_draft: liveMarkdown,
          instruction,
          column: state.selectedColumn,
          content_type: state.contentType || "刊物图文",
          source_context: state.material || "",
        },
        {
          onStatus: (msg) => {
            state.runningMessage = msg;
            updateLiveStreamBox();
          },
          onDelta: (chunk) => {
            const firstChunk = !state.streamingText;
            state.streamingText += chunk;
            if (firstChunk) renderMainCanvas();
            else updateLiveStreamBox();
          },
        }
      );
      state.draftResult = res;
      state.note = initEditableNote(res.note);
      if (state.note && state.activeCardIdx >= state.note.cards.length) {
        state.activeCardIdx = 0;
      }
      state.seatbeltRedFindings = extractRedFindings(res.lint);
      state.refineInput = "";
      pushHistory("refine", `微调成稿 · ${state.selectedColumn || "成稿"}`, res, {
        column: state.selectedColumn,
        contentType: state.contentType,
      });
      showToast("微调完成，已同步更新卡片与正文");
    } catch (err) {
      showToast(err.message);
    } finally {
      state.running = false;
      state.runningMessage = "";
      state.streamingText = "";
      renderApp();
    }
  }

  async function runQcCheck() {
    if (state.running) return;
    if (!state.qcForm.draft_text.trim()) {
      showToast("请先粘贴要送审体检的稿件");
      return;
    }
    state.running = true;
    state.runningMessage = "正在逐句体检并准备干净终稿…";
    state.streamingText = "";
    renderMainCanvas();
    try {
      const res = await consumeWorkflowStream("qc", state.qcForm, {
        onStatus: (msg) => {
          state.runningMessage = msg;
          updateLiveStreamBox();
        },
        onDelta: (chunk) => {
          const firstChunk = !state.streamingText;
          state.streamingText += chunk;
          if (firstChunk) renderMainCanvas();
          else updateLiveStreamBox();
        },
      });
      state.qcResult = res;
      pushHistory("qc", "送审体检", res);
      showToast("体检完成");
    } catch (err) {
      showToast(err.message);
    } finally {
      state.running = false;
      state.runningMessage = "";
      state.streamingText = "";
      renderApp();
    }
  }

  async function runInterviewPrep() {
    if (state.running) return;
    if (!state.interviewForm.topic.trim()) {
      showToast("请填写本次想聊透的访谈议题");
      return;
    }
    state.running = true;
    state.runningMessage = "正在为你准备约采问题与微信模板…";
    state.streamingText = "";
    renderMainCanvas();
    try {
      const res = await consumeWorkflowStream("interview", state.interviewForm, {
        onStatus: (msg) => {
          state.runningMessage = msg;
          updateLiveStreamBox();
        },
        onDelta: (chunk) => {
          const firstChunk = !state.streamingText;
          state.streamingText += chunk;
          if (firstChunk) renderMainCanvas();
          else updateLiveStreamBox();
        },
      });
      state.interviewResult = res;
      pushHistory("interview", `约采 · ${state.interviewForm.interviewee_role}`, res);
      showToast("约采提纲已生成");
    } catch (err) {
      showToast(err.message);
    } finally {
      state.running = false;
      state.runningMessage = "";
      state.streamingText = "";
      renderApp();
    }
  }

  // ---------------- Login Screen ----------------
  function renderLogin(errorMsg = "") {
    const app = document.getElementById("app");
    app.innerHTML = `
      <div class="login-shell">
        <div class="login-card">
          <div class="login-brand">
            <div class="emblem">明</div>
            <span class="brand-name">永明小红书创作台</span>
          </div>
          <h1 class="login-title">${esc(state.tenant.display_name || "永明小红书创作台")}</h1>
          <p class="login-subtitle">纯文字内容创作 · 18 条品牌与合规红线把关</p>
          ${errorMsg ? `<div class="login-error">${esc(errorMsg)}</div>` : ""}
          <form id="login-form">
            <div class="field">
              <label for="username">公司邮箱</label>
              <input id="username" class="input" type="text" autocomplete="username" placeholder="例如 annie.shen@yggbi.com" required autofocus />
            </div>
            <div class="field">
              <label for="password">密码</label>
              <input id="password" class="input" type="password" autocomplete="current-password" required />
            </div>
            <button type="submit" class="btn btn-primary" style="width:100%;padding:10px;">登录创作台</button>
          </form>
        </div>
      </div>
    `;

    document.getElementById("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const username = document.getElementById("username").value.trim().toLowerCase();
      const password = document.getElementById("password").value;
      try {
        await apiFetch("/api/auth/login", { method: "POST", body: { username, password } });
        window.location.href = `${BASE}/`;
      } catch (err) {
        renderLogin(err.message);
      }
    });
  }

  // ---------------- Topbar & KB Warning ----------------
  function renderKbWarning() {
    const slot = document.getElementById("kb-alert-slot");
    if (!slot) return;
    const kb = state.kbStatus;
    if (!kb || (kb.staged && (!kb.missing_files || !kb.missing_files.length))) {
      slot.innerHTML = "";
      return;
    }
    slot.innerHTML = `<div class="kb-alert-strip">提醒：${esc(kb.warning || "品牌知识库部分文件暂未同步，请人工复核关键数字。")}</div>`;
  }

  // ---------------- Slide-Over 灵感库 Drawer ----------------
  function renderDrawer() {
    const bd = document.getElementById("drawer-backdrop");
    if (!bd) return;
    bd.classList.toggle("open", state.drawerOpen);
    if (!state.drawerOpen) return;

    const cols = state.tenant.columns || [];
    const totalSeeds = state.seedsMeta.total || state.seeds.length;
    const totalSlices = (state.deepMeta.counts && state.deepMeta.counts.total_slices) || 0;

    bd.innerHTML = `
      <div class="drawer-panel" role="dialog" aria-label="灵感库">
        <div class="drawer-header">
          <div>
            <div class="drawer-title">灵感库 · 选一条直接开写</div>
            <div class="drawer-sub">已自动过滤竞品动态，只留适合永明小红书的真题</div>
          </div>
          <button type="button" id="drawer-close" class="drawer-close" aria-label="关闭">✕</button>
        </div>
        <div class="drawer-tabs">
          <button type="button" class="dtab-btn ${state.drawerTab === "seeds" ? "active" : ""}" data-dtab="seeds">本周可发选题 (${totalSeeds})</button>
          <button type="button" class="dtab-btn ${state.drawerTab === "deep" ? "active" : ""}" data-dtab="deep">播客与书单切片 (${totalSlices})</button>
        </div>
        <div class="drawer-filters">
          ${state.drawerTab === "seeds" ? `
            <input id="d-seed-q" class="input" type="search" value="${esc(state.seedFilters.q)}" placeholder="搜索选题标题或关键词…" />
            <div class="filter-row-2">
              <select id="d-seed-col" class="select">
                <option value="">全部栏目</option>
                ${cols.map((c) => `<option value="${esc(c)}" ${state.seedFilters.xhs_column === c ? "selected" : ""}>${esc(c)}</option>`).join("")}
              </select>
              <select id="d-seed-claim" class="select">
                <option value="" ${state.seedFilters.claim_status === "" ? "selected" : ""}>全部认领状态</option>
                <option value="unclaimed" ${state.seedFilters.claim_status === "unclaimed" ? "selected" : ""}>未认领</option>
                <option value="mine" ${state.seedFilters.claim_status === "mine" ? "selected" : ""}>我认领的</option>
              </select>
            </div>
          ` : `
            <input id="d-deep-q" class="input" type="search" value="${esc(state.deepFilters.q)}" placeholder="搜索播客、书名或切片主题…" />
            <select id="d-deep-kind" class="select">
              <option value="" ${state.deepFilters.kind === "" ? "selected" : ""}>全部类型（播客全文 + 经典书单）</option>
              <option value="podcast" ${state.deepFilters.kind === "podcast" ? "selected" : ""}>播客全文</option>
              <option value="book" ${state.deepFilters.kind === "book" ? "selected" : ""}>经典书单</option>
            </select>
          `}
        </div>
        <div id="drawer-list" class="drawer-list"></div>
      </div>
    `;

    bd.querySelector("#drawer-close").addEventListener("click", () => {
      state.drawerOpen = false;
      renderDrawer();
    });
    bd.addEventListener("click", (e) => {
      if (e.target === bd) {
        state.drawerOpen = false;
        renderDrawer();
      }
    });
    bd.querySelectorAll("[data-dtab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.drawerTab = btn.getAttribute("data-dtab") || "seeds";
        renderDrawer();
        if (state.drawerTab === "deep" && !state.deepMeta.available) loadDeepSources();
      });
    });

    const listEl = bd.querySelector("#drawer-list");
    if (state.drawerTab === "seeds") {
      let timer = null;
      bd.querySelector("#d-seed-q").addEventListener("input", (e) => {
        state.seedFilters.q = e.target.value;
        clearTimeout(timer);
        timer = setTimeout(loadSeeds, 220);
      });
      bd.querySelector("#d-seed-col").addEventListener("change", (e) => {
        state.seedFilters.xhs_column = e.target.value;
        loadSeeds();
      });
      bd.querySelector("#d-seed-claim").addEventListener("change", (e) => {
        state.seedFilters.claim_status = e.target.value;
        loadSeeds();
      });

      if (!state.seeds.length) {
        listEl.innerHTML = `<div style="text-align:center;padding:32px 12px;color:var(--ink-muted);font-size:13px;">暂无符合条件的本周选题</div>`;
        return;
      }

      listEl.innerHTML = state.seeds.map((s) => {
        const claimed = s.claim && s.claim.status === "claimed";
        const expanded = state.expandedSeeds.has(s.seed_id);
        const angleHint = (s.content_seed && s.content_seed.xhs_angle_title) || "";
        const bullets = Array.isArray(s.what_happened) ? s.what_happened : [];
        return `
          <div class="drawer-card" data-sid="${esc(s.seed_id)}">
            <div class="drawer-card-top">
              <div style="display:flex;align-items:center;gap:6px;">
                ${s.xhs_column ? `<span class="pill pill-teal">${esc(s.xhs_column)}</span>` : ""}
                <span style="font-size:11.5px;color:var(--ink-muted);">${esc(s.date || "")}</span>
              </div>
              <span style="font-size:11.5px;color:${claimed ? "#15803D" : "#8A979B"};">
                ${claimed ? `✓ ${esc(s.claim.claimed_by || "")} 已认领` : "未认领"}
              </span>
            </div>
            <button type="button" class="drawer-card-title" data-act="toggle">
              <span>${esc(s.headline)}</span>
              <span style="font-size:11.5px;color:var(--ink-muted);flex-shrink:0;">${expanded ? "收起 ▴" : "详情 ▾"}</span>
            </button>
            ${angleHint ? `<div class="drawer-card-hint">切口参考：${esc(angleHint)}</div>` : ""}
            ${expanded ? `
              <div class="drawer-expanded">
                ${bullets.length ? `<ul style="margin:0 0 6px;padding-left:16px;">${bullets.map((b) => `<li>${esc(b)}</li>`).join("")}</ul>` : ""}
                ${s.highlight_mechanism ? `<div><strong>底层机制：</strong>${esc(s.highlight_mechanism)}</div>` : ""}
              </div>
            ` : ""}
            <div class="drawer-card-actions">
              <button type="button" class="btn btn-sm" data-act="claim">${claimed ? "释放" : "认领"}</button>
              <button type="button" class="btn btn-sm btn-primary" data-act="use">用这题开写 →</button>
            </div>
          </div>
        `;
      }).join("");

      listEl.querySelectorAll("[data-sid]").forEach((card) => {
        const sid = card.getAttribute("data-sid");
        const seed = state.seeds.find((x) => x.seed_id === sid);
        if (!seed) return;
        card.querySelector('[data-act="toggle"]').addEventListener("click", () => {
          if (state.expandedSeeds.has(sid)) state.expandedSeeds.delete(sid);
          else state.expandedSeeds.add(sid);
          renderDrawer();
        });
        card.querySelector('[data-act="claim"]').addEventListener("click", () => toggleClaim(seed));
        card.querySelector('[data-act="use"]').addEventListener("click", () => {
          state.material = formatSeedAsMaterial(seed);
          if (seed.xhs_column && (state.tenant.columns || []).includes(seed.xhs_column)) {
            state.selectedColumn = seed.xhs_column;
          }
          sendTelemetry("seed_picked", {
            column: seed.xhs_column || state.selectedColumn,
            source_id: seed.seed_id || "",
            source_kind: "weekly_seed",
            source_name: seed.source_subject || (seed.sources && seed.sources[0] && seed.sources[0].source_name) || "",
          });
          state.mode = "write";
          state.step = 1;
          state.drawerOpen = false;
          renderApp();
          showToast(`已带入选题「${seed.headline}」`);
        });
      });
      return;
    }

    // Drawer: Deep Sources tab
    let dTimer = null;
    bd.querySelector("#d-deep-q").addEventListener("input", (e) => {
      state.deepFilters.q = e.target.value;
      clearTimeout(dTimer);
      dTimer = setTimeout(loadDeepSources, 220);
    });
    bd.querySelector("#d-deep-kind").addEventListener("change", (e) => {
      state.deepFilters.kind = e.target.value;
      loadDeepSources();
    });

    if (!state.deepSources.length) {
      listEl.innerHTML = `<div style="text-align:center;padding:32px 12px;color:var(--ink-muted);font-size:13px;">暂无符合条件的播客或书单切片</div>`;
      return;
    }

    listEl.innerHTML = state.deepSources.map((src) => {
      const sid = src.source_id;
      const isPodcast = src.kind === "podcast";
      const expanded = state.expandedDeep.has(sid);
      const slices = Array.isArray(src.slices) ? src.slices : [];
      const subline = isPodcast ? (src.show_name || "") : (src.author || "");
      const mined = state.mineResults[sid];
      const mining = !!state.mineLoading[sid];

      return `
        <div class="drawer-card" data-deep-id="${esc(sid)}">
          <div class="drawer-card-top">
            <div style="display:flex;align-items:center;gap:6px;">
              <span class="pill ${isPodcast ? "pill-gold" : "pill-teal"}">${isPodcast ? "播客全文" : "经典书单"}</span>
              <span class="pill pill-muted">${slices.length} 个切片</span>
            </div>
            ${src.xhs_column ? `<span class="pill pill-teal">${esc(src.xhs_column)}</span>` : ""}
          </div>
          <button type="button" class="drawer-card-title" data-act="toggle-deep">
            <span>${esc(src.title)}</span>
            <span style="font-size:11.5px;color:var(--ink-muted);flex-shrink:0;">${expanded ? "收起 ▴" : "展开切片 ▾"}</span>
          </button>
          ${subline ? `<div style="font-size:12px;color:var(--ink-muted);margin-top:3px;">${esc(subline)}</div>` : ""}
          ${expanded ? `
            <div class="drawer-expanded">
              ${isPodcast && src.has_full_transcript ? `
                <div class="mine-box">
                  <div style="font-size:12px;font-weight:600;color:var(--teal);">按话题深挖这期全文</div>
                  <div class="mine-row">
                    <input type="text" class="input" style="padding:6px 9px;font-size:12.5px;" data-act="mine-input" value="${esc(state.mineQueries[sid] || "")}" placeholder="例：关于子女教育金或长寿现金流怎么说？" />
                    <button type="button" class="btn btn-sm btn-primary" data-act="mine-run" ${mining ? "disabled" : ""}>${mining ? "深挖中…" : "深挖"}</button>
                  </div>
                  ${mined ? `
                    <div style="margin-top:8px;padding-top:8px;border-top:1px dashed var(--border);">
                      <div class="markdown-body" style="font-size:12.5px;">${renderMarkdown(mined.extracted_markdown)}</div>
                      <div style="margin-top:8px;display:flex;justify-content:flex-end;">
                        <button type="button" class="btn btn-sm btn-primary" data-act="mine-send">把挖出的料送入起题 →</button>
                      </div>
                    </div>
                  ` : ""}
                </div>
              ` : ""}
              ${slices.map((sl, idx) => `
                <div class="slice-item">
                  <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;">
                    <strong style="font-size:12.5px;color:var(--teal);">${esc(sl.topic_title || `切片 ${idx + 1}`)}</strong>
                    ${sl.xhs_column ? `<span class="pill pill-teal">${esc(sl.xhs_column)}</span>` : ""}
                  </div>
                  ${sl.core_insight ? `<div style="font-size:12px;color:var(--ink-secondary);margin-top:4px;">${esc(sl.core_insight)}</div>` : ""}
                  ${Array.isArray(sl.quotes) && sl.quotes.length ? `<div class="slice-quote">「${esc(sl.quotes[0])}」</div>` : ""}
                  <div style="margin-top:8px;display:flex;justify-content:flex-end;">
                    <button type="button" class="btn btn-sm btn-primary" data-act="use-slice" data-sidx="${idx}">用这个切片开写 →</button>
                  </div>
                </div>
              `).join("")}
            </div>
          ` : ""}
        </div>
      `;
    }).join("");

    listEl.querySelectorAll("[data-deep-id]").forEach((card) => {
      const sid = card.getAttribute("data-deep-id");
      const src = state.deepSources.find((x) => x.source_id === sid);
      if (!src) return;
      card.querySelector('[data-act="toggle-deep"]').addEventListener("click", () => {
        if (state.expandedDeep.has(sid)) state.expandedDeep.delete(sid);
        else state.expandedDeep.add(sid);
        renderDrawer();
      });
      const mineInput = card.querySelector('[data-act="mine-input"]');
      if (mineInput) {
        mineInput.addEventListener("input", (e) => {
          state.mineQueries[sid] = e.target.value;
        });
        mineInput.addEventListener("keydown", (e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            mineDeepSource(src);
          }
        });
      }
      const mineBtn = card.querySelector('[data-act="mine-run"]');
      if (mineBtn) mineBtn.addEventListener("click", () => mineDeepSource(src));
      const mineSendBtn = card.querySelector('[data-act="mine-send"]');
      if (mineSendBtn && state.mineResults[sid]) {
        mineSendBtn.addEventListener("click", () => {
          const mined = state.mineResults[sid];
          state.material = [
            `【播客全文定向深挖】${mined.title || src.title || ""}${mined.show_name ? `（${mined.show_name}）` : ""}`,
            `【深挖话题】${mined.query || ""}`,
            "",
            mined.extracted_markdown || "",
          ].join("\n");
          state.mode = "write";
          state.step = 1;
          state.drawerOpen = false;
          renderApp();
          showToast("已带入深挖出的播客干货");
        });
      }
      card.querySelectorAll('[data-act="use-slice"]').forEach((btn) => {
        btn.addEventListener("click", () => {
          const idx = Number(btn.getAttribute("data-sidx"));
          const sl = (src.slices || [])[idx];
          if (!sl) return;
          state.material = formatSliceAsMaterial(src, sl);
          if (sl.xhs_column && (state.tenant.columns || []).includes(sl.xhs_column)) {
            state.selectedColumn = sl.xhs_column;
          }
          sendTelemetry("seed_picked", {
            column: sl.xhs_column || state.selectedColumn,
            source_id: src.source_id || "",
            source_kind: src.kind || "podcast",
            source_name: src.show_name || src.title || "",
          });
          state.mode = "write";
          state.step = 1;
          state.drawerOpen = false;
          renderApp();
          showToast(`已带入深水切片「${sl.topic_title || ""}」`);
        });
      });
    });
  }

  // ---------------- Step 1 Helpers: Balanced 6+6 Recommendation Pools ----------------
  function getOrderedQuickSeeds() {
    const unclaimed = [];
    const claimed = [];
    state.seeds.forEach((s) => {
      if (s.claim && s.claim.status === "claimed") claimed.push(s);
      else unclaimed.push(s);
    });
    return unclaimed.concat(claimed);
  }

  function getInterleavedDeepSlices() {
    const podcasts = [];
    const books = [];
    state.deepSources.forEach((src) => {
      const slices = Array.isArray(src.slices) ? src.slices : [];
      if (!slices.length) return;
      const item = { src, slices };
      if (src.kind === "podcast") podcasts.push(item);
      else books.push(item);
    });

    const flattenRoundRobin = (group) => {
      const out = [];
      let round = 0;
      while (true) {
        let added = false;
        for (const entry of group) {
          if (round < entry.slices.length) {
            out.push({ src: entry.src, slice: entry.slices[round], sliceIdx: round });
            added = true;
          }
        }
        if (!added) break;
        round += 1;
      }
      return out;
    };

    const podList = flattenRoundRobin(podcasts);
    const bookList = flattenRoundRobin(books);
    const interleaved = [];
    const maxLen = Math.max(podList.length, bookList.length);
    for (let i = 0; i < maxLen; i++) {
      if (i < podList.length) interleaved.push(podList[i]);
      if (i < bookList.length) interleaved.push(bookList[i]);
    }
    return interleaved;
  }

  function sliceWindow(list, offset, count) {
    if (!list.length) return [];
    if (list.length <= count) return list.slice();
    const out = [];
    const start = ((offset % list.length) + list.length) % list.length;
    for (let i = 0; i < count; i++) {
      out.push(list[(start + i) % list.length]);
    }
    return out;
  }

  // ---------------- Step 1: 起题 ----------------
  function renderStep1(mainEl) {
    const ctypes = state.tenant.content_types || ["刊物图文", "活动首发直击", "快剪脚本+配文", "报告解读"];
    const cols = state.tenant.columns || [];

    const orderedSeeds = getOrderedQuickSeeds();
    const quickSeeds = sliceWindow(orderedSeeds, state.seedQuickOffset, 6);

    const allDeepSlices = getInterleavedDeepSlices();
    const quickDeepSlices = sliceWindow(allDeepSlices, state.deepQuickOffset, 6);

    mainEl.innerHTML = `
      <div class="canvas-narrow anim-in">
        <div style="margin-bottom:18px;">
          <h2 class="step-heading">第 1 步 · 放一段料，或从灵感库挑一题</h2>
          <p class="step-sub">支持简报选题、播客全文切片、书摘，或直接写一句客户常问的真问题（纯聚焦文字内容，不做设计建议）</p>
        </div>

        <div class="surface-card">
          <textarea id="start-material" class="textarea-clean" placeholder="把你想写的素材粘贴在这里，也可以在带入的选题下继续补充你手头的研报或案例…">${esc(state.material)}</textarea>
          <div class="start-box-footer">
            <button type="button" id="btn-open-drawer-inline" class="btn btn-soft btn-sm">📚 打开选题 &amp; 播客书单抽屉</button>
            <div class="start-controls">
              <select id="sel-content-type" class="compact-select" aria-label="载体">
                ${ctypes.map((t) => `<option value="${esc(t)}" ${state.contentType === t ? "selected" : ""}>载体：${esc(t)}</option>`).join("")}
              </select>
              <button type="button" id="btn-gen-angles" class="btn btn-primary" ${state.running ? "disabled" : ""}>
                ${state.running ? "生成中…" : "生成切口 →"}
              </button>
            </div>
          </div>
        </div>

        ${renderLiveStreamBlock()}

        ${quickSeeds.length ? `
          <div class="quick-chips-wrap">
            <div class="quick-section-head">
              <span class="quick-chips-label">本周热门可写（点一下直接带入）：</span>
              ${orderedSeeds.length > 6 ? `<button type="button" id="btn-rotate-seeds" class="btn-link">换一批</button>` : ""}
            </div>
            <div class="quick-chips">
              ${quickSeeds.map((s) => `
                <button type="button" class="quick-chip" data-qseed="${esc(s.seed_id)}" title="${esc(s.xhs_column ? `${s.xhs_column} · ${s.headline}` : s.headline)}">
                  ${esc((s.content_seed && s.content_seed.xhs_angle_title) || s.headline)}
                </button>
              `).join("")}
            </div>
          </div>
        ` : ""}

        ${quickDeepSlices.length ? `
          <div class="quick-chips-wrap">
            <div class="quick-section-head">
              <span class="quick-chips-label">播客与书单切片（点一下直接带入）：</span>
              ${allDeepSlices.length > 6 ? `<button type="button" id="btn-rotate-deep" class="btn-link">换一批</button>` : ""}
            </div>
            <div class="quick-chips">
              ${quickDeepSlices.map((item, idx) => {
                const tooltip = item.src.kind === "podcast"
                  ? `${item.src.show_name || item.src.title || "播客"} · ${item.slice.topic_title || ""}`
                  : `《${item.src.title || "书单"}》 · ${item.slice.topic_title || ""}`;
                const label = item.slice.xhs_angle_hint || item.slice.topic_title || "";
                return `
                  <button type="button" class="quick-chip" data-qdeep-idx="${idx}" title="${esc(tooltip)}">
                    ${esc(label)}
                  </button>
                `;
              }).join("")}
            </div>
          </div>
        ` : ""}

        <div style="margin-top:16px;text-align:right;">
          <button type="button" id="btn-toggle-direct-draft" class="btn-link">已有明确思路？直接写初稿</button>
        </div>

        ${state.directDraftOpen ? `
          <div class="direct-draft-panel anim-in">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span style="font-size:12.5px;color:var(--ink-secondary);font-weight:600;">跳过找切口，直接按当前素材写初稿：</span>
              <select id="sel-direct-col" class="compact-select">
                ${cols.map((c) => `<option value="${esc(c)}" ${state.selectedColumn === c ? "selected" : ""}>${esc(c)}</option>`).join("")}
              </select>
            </div>
            <button type="button" id="btn-run-direct-draft" class="btn btn-primary btn-sm" ${state.running ? "disabled" : ""}>直接写笔记 →</button>
          </div>
        ` : ""}
      </div>
    `;

    const ta = mainEl.querySelector("#start-material");
    ta.addEventListener("input", (e) => {
      state.material = e.target.value;
    });
    mainEl.querySelector("#btn-open-drawer-inline").addEventListener("click", () => {
      state.drawerOpen = true;
      renderDrawer();
    });
    mainEl.querySelector("#sel-content-type").addEventListener("change", (e) => {
      state.contentType = e.target.value;
    });
    mainEl.querySelector("#btn-gen-angles").addEventListener("click", runStep1Angles);

    const rotSeedsBtn = mainEl.querySelector("#btn-rotate-seeds");
    if (rotSeedsBtn) {
      rotSeedsBtn.addEventListener("click", () => {
        state.seedQuickOffset = (state.seedQuickOffset + 6) % orderedSeeds.length;
        renderMainCanvas();
      });
    }
    const rotDeepBtn = mainEl.querySelector("#btn-rotate-deep");
    if (rotDeepBtn) {
      rotDeepBtn.addEventListener("click", () => {
        state.deepQuickOffset = (state.deepQuickOffset + 6) % allDeepSlices.length;
        renderMainCanvas();
      });
    }

    mainEl.querySelectorAll("[data-qseed]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sid = btn.getAttribute("data-qseed");
        const seed = state.seeds.find((x) => x.seed_id === sid);
        if (!seed) return;
        state.material = formatSeedAsMaterial(seed);
        if (seed.xhs_column && (state.tenant.columns || []).includes(seed.xhs_column)) {
          state.selectedColumn = seed.xhs_column;
        }
        sendTelemetry("seed_picked", {
          column: seed.xhs_column || state.selectedColumn,
          source_id: seed.seed_id || "",
          source_kind: "weekly_seed",
          source_name: seed.source_subject || (seed.sources && seed.sources[0] && seed.sources[0].source_name) || "",
        });
        renderMainCanvas();
        showToast(`已带入本周选题「${seed.headline}」`);
      });
    });

    mainEl.querySelectorAll("[data-qdeep-idx]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.getAttribute("data-qdeep-idx"));
        const picked = quickDeepSlices[idx];
        if (!picked) return;
        state.material = formatSliceAsMaterial(picked.src, picked.slice);
        if (picked.slice.xhs_column && (state.tenant.columns || []).includes(picked.slice.xhs_column)) {
          state.selectedColumn = picked.slice.xhs_column;
        }
        sendTelemetry("seed_picked", {
          column: picked.slice.xhs_column || state.selectedColumn,
          source_id: picked.src.source_id || "",
          source_kind: picked.src.kind || "podcast",
          source_name: picked.src.show_name || picked.src.title || "",
        });
        renderMainCanvas();
        showToast(`已带入深水角度「${picked.slice.topic_title || picked.src.title}」`);
      });
    });

    mainEl.querySelector("#btn-toggle-direct-draft").addEventListener("click", () => {
      state.directDraftOpen = !state.directDraftOpen;
      renderMainCanvas();
    });
    const directCol = mainEl.querySelector("#sel-direct-col");
    if (directCol) {
      directCol.addEventListener("change", (e) => {
        state.selectedColumn = e.target.value;
      });
    }
    const directBtn = mainEl.querySelector("#btn-run-direct-draft");
    if (directBtn) {
      directBtn.addEventListener("click", () => runDraftFromBrief(state.material, state.selectedColumn));
    }
  }

  // ---------------- Step 2: 选切口 (NO scary RED compliance banner!) ----------------
  function renderStep2(mainEl) {
    const res = state.angleResult;
    const angles = (res && Array.isArray(res.angles) && res.angles) || [];

    mainEl.innerHTML = `
      <div class="canvas-medium anim-in">
        <div class="step-header-row">
          <div>
            <div style="font-size:12px;color:var(--ink-muted);">第 2 步 · 挑 1 个最有感觉的切口</div>
            <h2 class="step-heading" style="margin-top:2px;">
              ${angles.length ? `为你拆出 ${angles.length} 个差异化角度，点哪张直接写哪篇` : "切口方案已生成"}
            </h2>
          </div>
          <button type="button" id="btn-back-step1" class="btn-link">← 修改素材</button>
        </div>

        ${renderLiveStreamBlock()}

        ${angles.length ? `
          <div class="angles-grid">
            ${angles.map((a, idx) => {
              const explainText = a.explanation || a.hook || "";
              const reasonText = a.reason || "";
              const isFirst = idx === 0;
              return `
                <div class="angle-card">
                  <div>
                    <div class="angle-card-top">
                      ${a.column ? `<span class="pill pill-teal">${esc(a.column)}</span>` : "<span></span>"}
                      <span class="pill ${isFirst ? "pill-gold" : "pill-muted"}">${isFirst ? "★ 推荐首选" : `角度 ${esc(a.index || idx + 1)}`}</span>
                    </div>
                    <h3 class="angle-card-title">${esc(a.title)}</h3>
                    ${explainText ? `
                      <div class="angle-card-explain">
                        <div class="angle-field-label">切角说明</div>
                        <div>${esc(explainText)}</div>
                      </div>
                    ` : ""}
                    ${reasonText ? `
                      <div class="angle-card-reason">
                        <div class="angle-field-label" style="color:var(--gold-ink);">推荐理由</div>
                        <div>${esc(reasonText)}</div>
                      </div>
                    ` : ""}
                  </div>
                  <button type="button" class="btn btn-primary" style="width:100%;" data-choose-angle="${idx}" ${state.running ? "disabled" : ""}>
                    用这个切口写笔记 →
                  </button>
                </div>
              `;
            }).join("")}
          </div>
        ` : `
          <div class="surface-card">
            <div class="markdown-body">${renderMarkdown(res ? res.markdown : "")}</div>
            <div style="margin-top:16px;display:flex;justify-content:flex-end;">
              <button type="button" id="btn-fallback-draft" class="btn btn-primary" ${state.running ? "disabled" : ""}>带着切口去写笔记 →</button>
            </div>
          </div>
        `}

        <div class="angle-quiet-note">💡 头脑风暴阶段只看角度好不好，进入成稿后会自动做 18 条合规体检</div>
      </div>
    `;

    mainEl.querySelector("#btn-back-step1").addEventListener("click", () => {
      state.step = 1;
      renderMainCanvas();
    });

    mainEl.querySelectorAll("[data-choose-angle]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.getAttribute("data-choose-angle"));
        const picked = angles[idx];
        if (!picked) return;
        const combinedBrief = [
          `【选定切口 ${picked.index}】${picked.title}`,
          picked.body || "",
          state.material ? `\n---\n【原始事实参考（请严格依据此处事实，不编造新数字）】\n${state.material}` : "",
        ].filter(Boolean).join("\n\n");
        sendTelemetry("angle_chosen", {
          column: picked.column || state.selectedColumn,
          content_type: state.contentType,
          note_key: String(picked.title || "").slice(0, 64),
        });
        runDraftFromBrief(combinedBrief, picked.column || state.selectedColumn);
      });
    });

    const fb = mainEl.querySelector("#btn-fallback-draft");
    if (fb && res) {
      fb.addEventListener("click", () => runDraftFromBrief(res.markdown, state.selectedColumn));
    }
  }

  // ---------------- Step 3: 小红书双面镜画布（隐形安全带：无红线即零合规噪音） ----------------
  function renderStep3(mainEl) {
    const res = state.draftResult;
    if (!res) {
      state.step = 1;
      renderStep1(mainEl);
      return;
    }

    const n = state.note;
    const hasCards = Boolean(n && Array.isArray(n.cards) && n.cards.length > 0);
    const activeCard = hasCards ? (n.cards[state.activeCardIdx] || n.cards[0]) : null;
    const cardChars = activeCard ? (activeCard.headline.trim().length + activeCard.body.trim().length) : 0;
    const densityOk = cardChars <= 85;

    mainEl.innerHTML = `
      <div class="canvas-wrap anim-in">
        <div class="stepper-bar">
          <div class="breadcrumbs">
            <button type="button" class="crumb-btn" data-go-step="1">1 起题</button>
            <span>/</span>
            <button type="button" class="crumb-btn" data-go-step="2">2 选切口</button>
            <span>/</span>
            <span class="crumb-active">3 笔记成稿（可手改）</span>
            ${state.selectedColumn ? `<span class="pill pill-teal" style="margin-left:4px;">${esc(state.selectedColumn)}</span>` : ""}
          </div>
        </div>

        <div id="seatbelt-slot"></div>
        ${renderLiveStreamBlock()}

        ${hasCards ? `
          <div class="mirror-grid">
            <!-- LEFT HALF: 3:4 Pure-Text Card Previewer (STRICTLY ZERO KICKER / 栏目 / 封面!) -->
            <div class="card-deck-panel">
              <div class="deck-head">
                <div>
                  <div class="deck-title">图卡文字预览（3:4 比例）</div>
                  <div class="deck-sub">模拟小红书滑图，直接点字可改</div>
                </div>
                <span id="card-density-pill" class="pill ${densityOk ? "pill-green" : "pill-yellow"}">
                  本页 ${cardChars} 字 · ${densityOk ? "刚好清爽" : "偏多可精简"}
                </span>
              </div>

              <div class="card-34-frame">
                <div class="card-34-top">
                  <span>${state.activeCardIdx + 1} / ${n.cards.length}</span>
                </div>
                <div class="card-34-content">
                  <div id="edit-card-headline" contenteditable="true" class="card-34-headline">${esc(activeCard.headline)}</div>
                  <div id="edit-card-body" contenteditable="true" class="card-34-body">${esc(activeCard.body)}</div>
                </div>
                <div class="card-34-foot">
                  <span>纯文字字数校验视图</span>
                  <span>点击字面直接编辑</span>
                </div>
              </div>

              <div class="page-switcher">
                ${n.cards.map((c, idx) => `
                  <button type="button" class="page-pill ${idx === state.activeCardIdx ? "active" : ""}" data-card-idx="${idx}">${esc(c.p)}</button>
                `).join("")}
              </div>

              <button type="button" id="btn-copy-cards" class="btn btn-outline-teal" style="width:100%;margin-top:14px;">
                📋 复制全部 ${n.cards.length} 页上屏文字（发给设计师）
              </button>
            </div>

            <!-- RIGHT HALF: Title Picker + Caption + Tags + Footnote + Refine -->
            <div class="mirror-right-col">
              ${n.titles.length ? `
                <div class="surface-card">
                  <div style="font-size:12.5px;font-weight:700;color:var(--ink);margin-bottom:10px;">选 1 个小红书标题（均 ≤20 字）</div>
                  <div class="title-radio-list">
                    ${n.titles.map((t, idx) => `
                      <div class="title-radio-item ${idx === n.selectedTitleIdx ? "selected" : ""}" data-pick-title="${idx}" role="radio" aria-checked="${idx === n.selectedTitleIdx ? "true" : "false"}">
                        <span class="radio-dot">${idx === n.selectedTitleIdx ? "✓" : ""}</span>
                        <span class="title-radio-text">${esc(t)}</span>
                        <span style="font-size:11.5px;color:#9CA3AF;">${t.length} 字</span>
                      </div>
                    `).join("")}
                  </div>
                </div>
              ` : ""}

              <div class="surface-card">
                <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">
                  <span style="font-size:12.5px;font-weight:700;color:var(--ink);">小红书正文（直接点字可改）</span>
                  <span id="caption-char-count" style="font-size:12px;color:var(--ink-muted);">${n.caption.length} 字</span>
                </div>
                <div id="edit-caption" contenteditable="true" class="caption-editable">${esc(n.caption)}</div>
                ${n.tags ? `<div class="caption-tags">${esc(n.tags)}</div>` : ""}
                ${n.footnote ? `<div class="caption-footnote">${esc(n.footnote)}</div>` : ""}
                ${n.icebreaker ? `<div class="caption-icebreaker"><strong>私域转发参考：</strong>${esc(n.icebreaker)}</div>` : ""}
                <button type="button" id="btn-copy-caption" class="btn btn-primary" style="width:100%;margin-top:14px;">
                  📋 复制标题 + 正文 + 标签（贴小红书）
                </button>
              </div>

              <div class="refine-bar-card">
                <input id="input-refine" type="text" value="${esc(state.refineInput)}" placeholder="哪里不满意？直接说（如：P3 再短一点 / 结尾互动问句更自然些）…" ${state.running ? "disabled" : ""} />
                <button type="button" id="btn-run-refine" class="btn btn-dark btn-sm" ${state.running ? "disabled" : ""}>微调这版</button>
              </div>
            </div>
          </div>
        ` : `
          <!-- Clean Fallback for 快剪脚本+配文 or unstructured Markdown -->
          <div class="surface-card">
            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;padding-bottom:10px;border-bottom:1px solid var(--border-soft);">
              <span style="font-size:13px;font-weight:700;color:var(--teal);">${esc(state.contentType)} · 纯文字成稿</span>
              <button type="button" id="btn-copy-fallback" class="btn btn-primary btn-sm">一键复制</button>
            </div>
            <div class="markdown-body">${renderMarkdown(res.markdown)}</div>
          </div>
          <div class="refine-bar-card" style="margin-top:14px;">
            <input id="input-refine" type="text" value="${esc(state.refineInput)}" placeholder="哪里不满意？直接说（如：节奏再紧凑一点 / 换 3 个更有悬念的标题）…" ${state.running ? "disabled" : ""} />
            <button type="button" id="btn-run-refine" class="btn btn-dark btn-sm" ${state.running ? "disabled" : ""}>微调这版</button>
          </div>
        `}
      </div>
    `;

    // Breadcrumbs & invisible seatbelt slot
    mainEl.querySelectorAll("[data-go-step]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = Number(btn.getAttribute("data-go-step"));
        if (target === 2 && !state.angleResult) {
          state.step = 1;
        } else {
          state.step = target;
        }
        renderMainCanvas();
      });
    });

    renderSeatbeltSlot();

    if (hasCards) {
      const updateDensity = () => {
        const cur = state.note.cards[state.activeCardIdx];
        const total = cur.headline.trim().length + cur.body.trim().length;
        const ok = total <= 85;
        const pill = document.getElementById("card-density-pill");
        if (pill) {
          pill.className = `pill ${ok ? "pill-green" : "pill-yellow"}`;
          pill.textContent = `本页 ${total} 字 · ${ok ? "刚好清爽" : "偏多可精简"}`;
        }
      };

      const hEl = mainEl.querySelector("#edit-card-headline");
      const bEl = mainEl.querySelector("#edit-card-body");
      hEl.addEventListener("input", () => {
        state.note.cards[state.activeCardIdx].headline = hEl.innerText;
        updateDensity();
        scheduleSilentSeatbeltCheck();
      });
      bEl.addEventListener("input", () => {
        state.note.cards[state.activeCardIdx].body = bEl.innerText;
        updateDensity();
        scheduleSilentSeatbeltCheck();
      });

      mainEl.querySelectorAll("[data-card-idx]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.activeCardIdx = Number(btn.getAttribute("data-card-idx"));
          renderMainCanvas();
        });
      });

      mainEl.querySelectorAll("[data-pick-title]").forEach((el) => {
        el.addEventListener("click", () => {
          state.note.selectedTitleIdx = Number(el.getAttribute("data-pick-title"));
          renderMainCanvas();
        });
      });

      const capEl = mainEl.querySelector("#edit-caption");
      capEl.addEventListener("input", () => {
        state.note.caption = capEl.innerText;
        const cc = document.getElementById("caption-char-count");
        if (cc) cc.textContent = `${state.note.caption.length} 字`;
        scheduleSilentSeatbeltCheck();
      });

      mainEl.querySelector("#btn-copy-cards").addEventListener("click", () => {
        sendTelemetry("copy_adopted", {
          column: state.selectedColumn,
          content_type: state.contentType,
          note_key: currentNoteKey(),
          copy_target: "cards",
        });
        copyText(formatCardsForDesigner(), `已复制全部 ${state.note.cards.length} 页上屏文字（无冗余小字，可直接发设计）`);
      });
      mainEl.querySelector("#btn-copy-caption").addEventListener("click", () => {
        sendTelemetry("copy_adopted", {
          column: state.selectedColumn,
          content_type: state.contentType,
          note_key: currentNoteKey(),
          copy_target: "caption",
        });
        copyText(formatCaptionForXhs(), "已复制标题 + 正文 + 标签 + 脚注，可直接贴小红书");
      });
    } else {
      const fbCopy = mainEl.querySelector("#btn-copy-fallback");
      if (fbCopy) fbCopy.addEventListener("click", () => copyText(res.markdown, "已复制纯文字成稿"));
    }

    const refInput = mainEl.querySelector("#input-refine");
    if (refInput) {
      refInput.addEventListener("input", (e) => {
        state.refineInput = e.target.value;
      });
      refInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          runRefineNote();
        }
      });
    }
    const refBtn = mainEl.querySelector("#btn-run-refine");
    if (refBtn) refBtn.addEventListener("click", () => runRefineNote());
  }

  // ---------------- Review (QC) Mode (Optional On-Demand Tool) ----------------
  function renderReviewMode(mainEl) {
    const ctypes = [...(state.tenant.content_types || ["刊物图文", "活动首发直击", "快剪脚本+配文", "报告解读"]), "KOL 脚本"];
    const gates = state.tenant.review_gates || ["方向送审", "达人分发", "成品送审", "改稿复核"];
    const f = state.qcForm;
    const res = state.qcResult;
    const hasAdv = Boolean(f.source_context || (f.review_gate && f.review_gate !== "成品送审"));

    mainEl.innerHTML = `
      <div class="canvas-narrow anim-in">
        <div style="margin-bottom:18px;">
          <div style="font-size:12px;font-weight:600;color:var(--ink-muted);letter-spacing:0.04em;">按需把关 · 现成稿件体检</div>
          <h2 class="step-heading" style="margin-top:3px;">粘贴成稿，快速核对红线与品牌语感</h2>
          <p class="step-sub">需要把关外包稿、KOL 稿或终稿时按需使用；纯审文字、事实与合规，不对设计指手画脚。</p>
        </div>

        <div class="surface-card">
          <textarea id="qc-input" class="textarea-clean" placeholder="粘贴你要送审的稿件…">${esc(f.draft_text)}</textarea>
          <details class="qc-advanced" ${hasAdv ? "open" : ""}>
            <summary>改稿复核 / 补充背景（可选）</summary>
            <div style="margin-top:10px;display:grid;grid-template-columns:1fr 1fr;gap:10px;">
              <div>
                <label style="display:block;font-size:12px;font-weight:600;margin-bottom:4px;">体裁</label>
                <select id="qc-ctype" class="select">
                  ${ctypes.map((t) => `<option value="${esc(t)}" ${f.content_type === t ? "selected" : ""}>${esc(t)}</option>`).join("")}
                </select>
              </div>
              <div>
                <label style="display:block;font-size:12px;font-weight:600;margin-bottom:4px;">审稿关口</label>
                <select id="qc-gate" class="select">
                  ${gates.map((g) => `<option value="${esc(g)}" ${f.review_gate === g ? "selected" : ""}>${esc(g)}</option>`).join("")}
                </select>
              </div>
            </div>
            <div style="margin-top:10px;">
              <label style="display:block;font-size:12px;font-weight:600;margin-bottom:4px;">对照上一版 / 参考背景</label>
              <textarea id="qc-ctx" class="textarea" style="min-height:70px;" placeholder="改稿复核时可粘贴上一版稿件，或补充原始 Brief 供事实核对…">${esc(f.source_context)}</textarea>
            </div>
          </details>
          <div class="start-box-footer">
            <span style="font-size:12px;color:var(--ink-muted);">自动核查 1865 蒙特利尔、香港永明 AA 主体、分红非保证、竞品点名等</span>
            <button type="button" id="btn-run-qc" class="btn btn-primary" ${state.running ? "disabled" : ""}>
              ${state.running ? "体检中…" : "开始体检"}
            </button>
          </div>
        </div>

        ${renderLiveStreamBlock()}

        ${res ? renderQcResult(res) : ""}
      </div>
    `;

    mainEl.querySelector("#qc-input").addEventListener("input", (e) => {
      state.qcForm.draft_text = e.target.value;
    });
    mainEl.querySelector("#qc-ctype").addEventListener("change", (e) => {
      state.qcForm.content_type = e.target.value;
    });
    mainEl.querySelector("#qc-gate").addEventListener("change", (e) => {
      state.qcForm.review_gate = e.target.value;
    });
    mainEl.querySelector("#qc-ctx").addEventListener("input", (e) => {
      state.qcForm.source_context = e.target.value;
    });
    mainEl.querySelector("#btn-run-qc").addEventListener("click", runQcCheck);

    if (res) {
      const btnClean = mainEl.querySelector("#btn-copy-qc-clean");
      if (btnClean) btnClean.addEventListener("click", () => copyText(res.revised_draft, "已复制干净终稿，可直接送审"));
      const btnClean2 = mainEl.querySelector("#btn-copy-qc-clean-2");
      if (btnClean2) btnClean2.addEventListener("click", () => copyText(res.revised_draft, "已复制干净终稿"));
      const btnFull = mainEl.querySelector("#btn-copy-qc-full");
      if (btnFull) btnFull.addEventListener("click", () => copyText(res.markdown, "已复制完整质检报告"));
    }
  }

  function renderQcResult(res) {
    const v = res.final_verdict || "YELLOW";
    const findings = (res.lint && res.lint.findings) || [];
    const redCnt = (res.lint && res.lint.summary && res.lint.summary.red_count) || 0;
    const yelCnt = (res.lint && res.lint.summary && res.lint.summary.yellow_count) || 0;
    const hasClean = Boolean(res.revised_draft && res.revised_draft.trim());

    const bannerTitle = {
      RED: `🔴 暂不建议直接送审 · 发现 ${redCnt} 处必改项${yelCnt ? ` + ${yelCnt} 处提醒` : ""}`,
      YELLOW: `🟡 建议微调后送审 · 发现 ${yelCnt || "若干"} 处优化提醒`,
      GREEN: "🟢 可以直接送审 · 全部 18 条红线与品牌语感通过",
    }[v];

    return `
      <div style="margin-top:20px;" class="anim-in">
        <div class="qc-banner v-${esc(v)}">
          <div>
            <div style="font-size:14.5px;font-weight:700;">${bannerTitle}</div>
            <div style="font-size:12px;opacity:0.85;margin-top:2px;">
              ${hasClean ? "已为你生成最小改动的干净终稿，可直接一键复制" : "下方为逐句定位与改进建议"}
            </div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            ${hasClean ? `<button type="button" id="btn-copy-qc-clean" class="btn btn-primary btn-sm">只复制干净终稿</button>` : ""}
            <button type="button" id="btn-copy-qc-full" class="btn btn-sm">${hasClean ? "复制完整质检报告" : "复制质检报告"}</button>
          </div>
        </div>

        ${findings.length ? `
          <div class="surface-card" style="margin-bottom:16px;padding:16px 18px;">
            <div style="font-size:12.5px;font-weight:700;color:var(--ink);margin-bottom:10px;">确定性红线命清单</div>
            <div class="qc-findings-list">
              ${findings.map((f) => `
                <div class="qc-finding-item sev-${esc(f.severity)}">
                  <div><strong>${f.severity === "RED" ? "【必改】" : "【提醒】"}</strong> 命中 <code>${esc(f.matched)}</code> — ${esc(f.message)}</div>
                  <div style="margin-top:3px;color:var(--teal-muted);">→ ${esc(f.fix_hint)}</div>
                </div>
              `).join("")}
            </div>
          </div>
        ` : ""}

        ${hasClean ? `
          <div class="qc-revised-box">
            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">
              <span style="font-size:12.5px;font-weight:700;color:var(--green-text);">🟢 改好后的干净终稿</span>
              <button type="button" id="btn-copy-qc-clean-2" class="btn-link" style="color:var(--teal);text-decoration:underline;">复制这段</button>
            </div>
            <div class="markdown-body" style="color:#14302A;">${renderMarkdown(res.revised_draft)}</div>
          </div>
        ` : ""}

        <div class="surface-card">
          <div class="markdown-body">${renderMarkdown(res.markdown)}</div>
        </div>
      </div>
    `;
  }

  // ---------------- Interview View (From User Menu) ----------------
  function renderInterviewMode(mainEl) {
    const roles = state.tenant.interviewee_roles || ["精算师", "产品开发", "Hero Agent", "FSP 讲师/学员", "高管", "理赔服务团队"];
    const cols = state.tenant.columns || [];
    const f = state.interviewForm;
    const res = state.interviewResult;

    mainEl.innerHTML = `
      <div class="canvas-narrow anim-in">
        <div class="step-header-row">
          <div>
            <div style="font-size:12px;color:var(--ink-muted);">辅助工具 · 15–30 分钟轻访谈借脑</div>
            <h2 class="step-heading" style="margin-top:2px;">专家 / 精算 / 顾问约采提纲</h2>
          </div>
          <button type="button" id="btn-back-write" class="btn-link">← 返回写笔记</button>
        </div>

        <div class="surface-card">
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:12px;">
            <div>
              <label style="display:block;font-size:12.5px;font-weight:600;margin-bottom:5px;">受访者角色</label>
              <select id="int-role" class="select">
                ${roles.map((r) => `<option value="${esc(r)}" ${f.interviewee_role === r ? "selected" : ""}>${esc(r)}</option>`).join("")}
              </select>
            </div>
            <div>
              <label style="display:block;font-size:12.5px;font-weight:600;margin-bottom:5px;">目标栏目（可选）</label>
              <select id="int-col" class="select">
                <option value="">自动推荐栏目</option>
                ${cols.map((c) => `<option value="${esc(c)}" ${f.target_column === c ? "selected" : ""}>${esc(c)}</option>`).join("")}
              </select>
            </div>
          </div>
          <textarea id="int-topic" class="textarea-clean" style="min-height:105px;" placeholder="想和对方聊透什么问题？例：35–55 岁高净值家庭评估分红保单时，最容易忽略哪些底层机制？">${esc(f.topic)}</textarea>
          <div class="start-box-footer">
            <span style="font-size:12px;color:var(--ink-muted);">输出 5 个反说明书问题 + 匿名署名建议 + ≤120 字微信约采模板</span>
            <button type="button" id="btn-run-int" class="btn btn-primary" ${state.running ? "disabled" : ""}>
              ${state.running ? "生成中…" : "生成约采提纲"}
            </button>
          </div>
        </div>

        ${renderLiveStreamBlock()}

        ${res ? `
          <div class="surface-card anim-in" style="margin-top:18px;">
            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;padding-bottom:10px;border-bottom:1px solid var(--border-soft);">
              <span style="font-size:13px;font-weight:700;color:var(--teal);">约采提纲与微信模板</span>
              <button type="button" id="btn-copy-int" class="btn btn-primary btn-sm">一键复制</button>
            </div>
            <div class="markdown-body">${renderMarkdown(res.markdown)}</div>
          </div>
        ` : ""}
      </div>
    `;

    mainEl.querySelector("#btn-back-write").addEventListener("click", () => {
      state.mode = "write";
      renderApp();
    });
    mainEl.querySelector("#int-role").addEventListener("change", (e) => {
      state.interviewForm.interviewee_role = e.target.value;
    });
    mainEl.querySelector("#int-col").addEventListener("change", (e) => {
      state.interviewForm.target_column = e.target.value;
    });
    mainEl.querySelector("#int-topic").addEventListener("input", (e) => {
      state.interviewForm.topic = e.target.value;
    });
    mainEl.querySelector("#btn-run-int").addEventListener("click", runInterviewPrep);
    if (res) {
      mainEl.querySelector("#btn-copy-int").addEventListener("click", () => copyText(res.markdown, "已复制约采提纲"));
    }
  }

  // ---------------- Root Renderer ----------------
  function renderMainCanvas() {
    const mainEl = document.getElementById("main-canvas");
    if (!mainEl) return;
    if (state.mode === "review") {
      renderReviewMode(mainEl);
    } else if (state.mode === "interview") {
      renderInterviewMode(mainEl);
    } else if (state.step === 2) {
      renderStep2(mainEl);
    } else if (state.step === 3) {
      renderStep3(mainEl);
    } else {
      renderStep1(mainEl);
    }
  }

  function renderApp() {
    const app = document.getElementById("app");
    const userLabel = (state.user && (state.user.display_name || state.user.username)) || "成员";

    app.innerHTML = `
      <header class="topbar">
        <div class="brand-lockup" id="brand-home">
          <div class="emblem">明</div>
          <span class="brand-name">永明小红书创作台</span>
        </div>

        <nav class="mode-switch" aria-label="主模式切换">
          <button type="button" class="mode-pill ${state.mode === "write" ? "active" : ""}" data-mode="write">✍️ 写一篇新笔记</button>
          <button type="button" class="mode-pill ${state.mode === "review" ? "active" : ""}" data-mode="review">🛡️ 帮我审现成稿</button>
        </nav>

        <div class="topbar-right">
          <button type="button" id="btn-open-inspo" class="btn-inspo">✦ 灵感库</button>
          <div id="user-menu" class="user-menu ${state.userMenuOpen ? "open" : ""}">
            <button type="button" id="btn-user-menu" class="user-trigger" aria-haspopup="menu" aria-expanded="${state.userMenuOpen ? "true" : "false"}">
              ${esc(userLabel)} ▾
            </button>
            <div class="user-dropdown" role="menu">
              <button type="button" id="menu-interview" class="menu-item">🎤 专家约采提纲</button>
              <a class="menu-item" href="${BASE}/api/export-external-pack" download>📦 下载外发脱敏包 (.zip)</a>
              <div class="menu-divider"></div>
              <div class="menu-section-label">🕒 最近生成记录 (${state.history.length})</div>
              ${state.history.length
                ? state.history.map((h) => `<button type="button" class="menu-hist-item" data-restore-id="${esc(h.id)}">${esc(h.label)}</button>`).join("")
                : `<div style="padding:4px 11px 6px;font-size:12px;color:var(--ink-muted);">暂无历史记录</div>`
              }
              <div class="menu-divider"></div>
              <button type="button" id="btn-logout" class="menu-item menu-item-danger">退出登录</button>
            </div>
          </div>
        </div>
      </header>
      <div id="kb-alert-slot"></div>
      <main id="main-canvas"></main>
      <div id="drawer-backdrop" class="drawer-backdrop"></div>
    `;

    document.getElementById("brand-home").addEventListener("click", () => {
      state.mode = "write";
      renderApp();
    });

    app.querySelectorAll("[data-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.mode = btn.getAttribute("data-mode") || "write";
        renderApp();
      });
    });

    document.getElementById("btn-open-inspo").addEventListener("click", () => {
      state.drawerOpen = true;
      renderDrawer();
    });

    const userMenu = document.getElementById("user-menu");
    const userBtn = document.getElementById("btn-user-menu");
    userBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      state.userMenuOpen = !state.userMenuOpen;
      userMenu.classList.toggle("open", state.userMenuOpen);
      userBtn.setAttribute("aria-expanded", state.userMenuOpen ? "true" : "false");
    });

    document.getElementById("menu-interview").addEventListener("click", () => {
      state.userMenuOpen = false;
      state.mode = "interview";
      renderApp();
    });

    app.querySelectorAll("[data-restore-id]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.getAttribute("data-restore-id");
        const entry = state.history.find((h) => h.id === id);
        if (entry) restoreHistoryEntry(entry);
      });
    });

    document.getElementById("btn-logout").addEventListener("click", async () => {
      try {
        await apiFetch("/api/auth/logout", { method: "POST" });
      } finally {
        window.location.href = `${BASE}/login`;
      }
    });

    renderKbWarning();
    renderMainCanvas();
    renderDrawer();
  }

  document.addEventListener("click", () => {
    if (state.userMenuOpen) {
      state.userMenuOpen = false;
      const m = document.getElementById("user-menu");
      if (m) m.classList.remove("open");
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && state.drawerOpen) {
      state.drawerOpen = false;
      renderDrawer();
    }
  });

  if (state.mode === "login") {
    renderLogin();
  } else {
    renderApp();
    loadKbStatus();
    loadSeeds();
    loadDeepSources();
  }
})();
