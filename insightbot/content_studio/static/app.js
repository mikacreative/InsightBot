(() => {
  "use strict";

  const BOOT = window.__STUDIO_BOOTSTRAP__ || {};
  const BASE = BOOT.base_path || "/studio/sunlife";
  const CSRF_HEADER = BOOT.csrf_header || "x-content-studio-csrf";

  const state = {
    mode: BOOT.mode || "login",
    tenant: BOOT.tenant || {},
    user: BOOT.user || null,
    kbStatus: null,
    seeds: [],
    seedsMeta: { available: false, total: 0, generated_at: "" },
    filters: { pillar: "", xhs_column: "", claim_status: "", q: "" },
    activeTab: "angle",
    running: false,
    rawView: false,
    lastResult: null,
    lastLintOnly: null,
    forms: {
      angle: { source_text: "", target_pillar: "", target_column: "" },
      draft: { brief_text: "", column: (BOOT.tenant?.columns || [""])[0] || "", content_type: "刊物图文", pages: 6, pillar: "" },
      qc: { draft_text: "", review_gate: "成品送审", content_type: "刊物图文", source_context: "" },
      interview: { interviewee_role: (BOOT.tenant?.interviewee_roles || ["精算师"])[0], topic: "", target_column: "" },
    },
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(msg) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.remove("show"), 2600);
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
    if (resp.status === 401 && state.mode === "app") {
      window.location.href = `${BASE}/login`;
      throw new Error("登录状态已失效，请重新登录");
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `请求失败 (${resp.status})`);
    }
    return data;
  }

  // Safe client-side Markdown renderer (escapes HTML first to prevent XSS)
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
        const lvl = hMatch[1].length;
        out.push(`<h${lvl}>${inlineMd(hMatch[2])}</h${lvl}>`);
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

      if (line.trim() === "") {
        continue;
      }
      out.push(`<p>${inlineMd(line)}</p>`);
    }

    flushList();
    flushTable();
    if (inCode) {
      out.push(`<pre><code>${esc(codeBuf.join("\n"))}</code></pre>`);
    }
    return out.join("\n");
  }

  // ---------------- Login Screen ----------------
  function renderLogin(errorMsg = "") {
    const app = document.getElementById("app");
    app.innerHTML = `
      <div class="login-shell">
        <div class="login-card">
          <div class="login-kicker">CONTENT STUDIO · INTERNAL WORKBENCH</div>
          <h1 class="login-title">${esc(state.tenant.display_name || "Content Studio")}</h1>
          <p class="login-subtitle">${esc(state.tenant.subtitle || "团队内容生产与合规预检工作台")}</p>
          ${errorMsg ? `<div class="login-error">${esc(errorMsg)}</div>` : ""}
          <form id="login-form">
            <div class="field">
              <label for="username">用户名</label>
              <input id="username" class="input" type="text" autocomplete="username" required autofocus />
            </div>
            <div class="field">
              <label for="password">密码</label>
              <input id="password" class="input" type="password" autocomplete="current-password" required />
            </div>
            <button type="submit" class="btn btn-primary" style="width:100%;padding:10px;">登录工作台</button>
          </form>
        </div>
      </div>
    `;

    document.getElementById("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const username = document.getElementById("username").value.trim();
      const password = document.getElementById("password").value;
      try {
        await apiFetch("/api/auth/login", { method: "POST", body: { username, password } });
        window.location.href = `${BASE}/`;
      } catch (err) {
        renderLogin(err.message);
      }
    });
  }

  // ---------------- Seed Helpers ----------------
  function formatSeedAsMaterial(seed) {
    const lines = [
      `【选题标题】${seed.headline || ""}`,
      `【日期 / 支柱 / 建议栏目】${seed.date || ""} | ${seed.pillar || ""} | ${seed.xhs_column || ""}`,
    ];
    if (seed.source_subject) lines.push(`【来源主题】${seed.source_subject}`);
    if (Array.isArray(seed.what_happened) && seed.what_happened.length) {
      lines.push("【核心事实】");
      seed.what_happened.forEach((w) => lines.push(`- ${w}`));
    }
    if (seed.highlight_mechanism) lines.push(`【底层机制】${seed.highlight_mechanism}`);
    if (seed.horizon) lines.push(`【长线视角】${seed.horizon}`);
    if (seed.content_seed && seed.content_seed.xhs_angle_title) {
      lines.push(`【预置小红书切口】${seed.content_seed.xhs_angle_title}`);
      (seed.content_seed.expansion_lines || []).forEach((x) => lines.push(`  · ${x}`));
      if (seed.content_seed.compliance_pitfall) {
        lines.push(`【合规提醒】${seed.content_seed.compliance_pitfall}`);
      }
    }
    if (Array.isArray(seed.sources) && seed.sources.length) {
      lines.push("【出处来源】");
      seed.sources.forEach((s) => lines.push(`- ${s.source_name || ""}：${s.title || ""} (${s.url || ""})`));
    }
    return lines.join("\n");
  }

  async function loadKbStatus() {
    try {
      state.kbStatus = await apiFetch("/api/kb/status");
      renderTopbarKbPill();
    } catch (err) {
      console.error(err);
    }
  }

  async function loadSeeds() {
    const qs = new URLSearchParams();
    if (state.filters.pillar) qs.set("pillar", state.filters.pillar);
    if (state.filters.xhs_column) qs.set("xhs_column", state.filters.xhs_column);
    if (state.filters.claim_status) qs.set("claim_status", state.filters.claim_status);
    if (state.filters.q) qs.set("q", state.filters.q);
    try {
      const data = await apiFetch(`/api/seeds?${qs.toString()}`);
      state.seeds = data.seeds || [];
      state.seedsMeta = {
        available: !!data.available,
        total: data.total || 0,
        filtered_total: data.filtered_total ?? state.seeds.length,
        generated_at: data.generated_at || "",
      };
      renderSeedsList();
    } catch (err) {
      showToast(err.message);
    }
  }

  async function toggleClaim(seed) {
    const isClaimed = seed.claim && seed.claim.status === "claimed";
    let note = "";
    if (!isClaimed) {
      const entered = window.prompt("可选：填写认领备注（如计划排期或切口方向），留空直接认领：", "");
      if (entered === null) return;
      note = entered.trim();
    }
    try {
      await apiFetch(`/api/seeds/${encodeURIComponent(seed.seed_id)}/claim`, {
        method: "POST",
        body: { action: isClaimed ? "unclaim" : "claim", note },
      });
      showToast(isClaimed ? "已释放选题认领" : "已认领该选题");
      await loadSeeds();
    } catch (err) {
      showToast(err.message);
    }
  }

  function sendSeedTo(seed, targetTab) {
    const material = formatSeedAsMaterial(seed);
    if (targetTab === "angle") {
      state.forms.angle.source_text = material;
      state.forms.angle.target_pillar = seed.pillar || "";
      state.forms.angle.target_column = seed.xhs_column || "";
      state.activeTab = "angle";
    } else if (targetTab === "draft") {
      state.forms.draft.brief_text = material;
      state.forms.draft.column = seed.xhs_column || (state.tenant.columns || [""])[0] || "";
      state.forms.draft.pillar = seed.pillar || "";
      state.activeTab = "draft";
    }
    renderRightPane();
    showToast(`已将选题送入 /${targetTab}`);
  }

  // ---------------- Workflow Execution & Instant Lint ----------------
  function getCurrentPrimaryText() {
    if (state.activeTab === "angle") return state.forms.angle.source_text;
    if (state.activeTab === "draft") return state.forms.draft.brief_text;
    if (state.activeTab === "qc") return state.forms.qc.draft_text;
    return state.forms.interview.topic;
  }

  async function runInstantLint() {
    const text = getCurrentPrimaryText().trim();
    if (!text) {
      showToast("请先在输入框填入文案或素材");
      return;
    }
    try {
      const data = await apiFetch("/api/lint", {
        method: "POST",
        body: {
          text,
          source_text: state.activeTab === "qc" ? state.forms.qc.source_context : "",
        },
      });
      state.lastLintOnly = data.lint;
      renderOutputArea();
      showToast(`17 条红线预检完成：${data.lint.verdict} (${data.lint.elapsed_ms}ms)`);
    } catch (err) {
      showToast(err.message);
    }
  }

  async function runActiveWorkflow() {
    if (state.running) return;
    const wf = state.activeTab;
    const payload = Object.assign({}, state.forms[wf]);
    state.running = true;
    state.lastLintOnly = null;
    renderRightPane();
    try {
      const res = await apiFetch(`/api/run/${wf}`, { method: "POST", body: payload });
      state.lastResult = res;
      showToast(`/${wf} 执行完成（${res.elapsed_s}s）`);
    } catch (err) {
      showToast(err.message);
    } finally {
      state.running = false;
      renderRightPane();
    }
  }

  // ---------------- Renderers ----------------
  function renderTopbarKbPill() {
    const el = document.getElementById("kb-status-pill");
    if (!el || !state.kbStatus) return;
    const kb = state.kbStatus;
    if (kb.staged && !kb.missing_files.length) {
      el.className = "kb-pill";
      el.textContent = `KB 已就绪 · ${kb.ready_count} 文件 (~${Math.round(kb.total_est_tokens / 1000)}k tok)`;
    } else if (kb.staged) {
      el.className = "kb-pill warn";
      el.textContent = `KB 部分就绪 · ${kb.ready_count}/${kb.expected_count}`;
    } else {
      el.className = "kb-pill warn";
      el.textContent = "KB 待同步（通用基线运行）";
    }
  }

  function renderSeedsList() {
    const listEl = document.getElementById("seeds-list");
    const countEl = document.getElementById("seeds-count");
    if (!listEl) return;
    if (countEl) {
      countEl.textContent = state.seedsMeta.available
        ? `显示 ${state.seeds.length} / 共 ${state.seedsMeta.total} 条`
        : "暂无简报选题数据";
    }
    if (!state.seeds.length) {
      listEl.innerHTML = `
        <div class="empty-state">
          <div style="font-weight:600;color:var(--teal);margin-bottom:6px;">
            ${state.seedsMeta.available ? "没有符合当前筛选条件的选题" : "尚未同步 seeds_latest.json"}
          </div>
          <div>您仍可直接在右侧粘贴任意报告、播客笔记或初稿运行四大工作流。</div>
        </div>
      `;
      return;
    }

    listEl.innerHTML = state.seeds.map((s) => {
      const claim = s.claim || {};
      const claimed = claim.status === "claimed";
      const seedSub = s.content_seed || {};
      const bullets = (s.what_happened || []).slice(0, 2);
      return `
        <article class="seed-card ${claimed ? "claimed" : ""}" data-seed-id="${esc(s.seed_id)}">
          <div class="seed-pills">
            ${s.pillar ? `<span class="pill pill-pillar">${esc(s.pillar)}</span>` : ""}
            ${s.xhs_column ? `<span class="pill pill-column">${esc(s.xhs_column)}</span>` : ""}
            ${s.date ? `<span class="pill pill-date">${esc(s.date)}</span>` : ""}
            <span class="pill ${claimed ? "pill-claimed" : "pill-unclaimed"}">
              ${claimed ? `已认领 · ${esc(claim.claimed_by || "")}` : "未认领"}
            </span>
          </div>
          <h3 class="seed-headline">${esc(s.headline)}</h3>
          ${seedSub.xhs_angle_title ? `<div class="seed-angle"><strong>小红书切口：</strong>${esc(seedSub.xhs_angle_title)}</div>` : ""}
          ${bullets.length ? `<ul class="seed-bullets">${bullets.map((b) => `<li>${esc(b)}</li>`).join("")}</ul>` : ""}
          ${seedSub.compliance_pitfall ? `<div class="seed-pitfall">合规注意：${esc(seedSub.compliance_pitfall)}</div>` : ""}
          ${claimed && claim.note ? `<div style="font-size:12px;color:var(--teal-muted);margin-bottom:8px;">认领备注：${esc(claim.note)}</div>` : ""}
          <div class="seed-actions">
            <button class="btn btn-sm" data-act="claim">${claimed ? "释放认领" : "认领选题"}</button>
            <button class="btn btn-sm btn-gold" data-act="angle">送入 /angle</button>
            <button class="btn btn-sm btn-primary" data-act="draft">送入 /draft</button>
          </div>
        </article>
      `;
    }).join("");

    listEl.querySelectorAll(".seed-card").forEach((card) => {
      const sid = card.getAttribute("data-seed-id");
      const seed = state.seeds.find((x) => x.seed_id === sid);
      if (!seed) return;
      card.querySelector('[data-act="claim"]').addEventListener("click", () => toggleClaim(seed));
      card.querySelector('[data-act="angle"]').addEventListener("click", () => sendSeedTo(seed, "angle"));
      card.querySelector('[data-act="draft"]').addEventListener("click", () => sendSeedTo(seed, "draft"));
    });
  }

  function renderLintBox(lint, extraNote = "") {
    if (!lint) return "";
    const labels = {
      RED: "🔴 RED · 命中合规阻断项，不可直接送审",
      YELLOW: "🟡 YELLOW · 存在提醒或待核项，建议修订",
      GREEN: "🟢 GREEN · 17 条确定性规则预检通过",
    };
    const findings = lint.findings || [];
    return `
      <div class="lint-panel verdict-${esc(lint.verdict)}">
        <div class="lint-header">
          <span>${labels[lint.verdict] || esc(lint.verdict)}</span>
          <span style="font-weight:400;font-size:12px;">
            RED ${lint.summary?.red_count ?? 0} · YELLOW ${lint.summary?.yellow_count ?? 0} · ${lint.elapsed_ms ?? 0}ms
            ${extraNote ? ` · ${esc(extraNote)}` : ""}
          </span>
        </div>
        ${findings.length ? `
          <div class="lint-findings">
            ${findings.map((f) => `
              <div class="lint-item sev-${esc(f.severity)}">
                <div>
                  <span class="lint-rule">[${esc(f.severity)} · ${esc(f.rule_id)}]</span>
                  命中 <span class="lint-match">${esc(f.matched)}</span> — ${esc(f.message)}
                </div>
                <div class="lint-hint">建议改法：${esc(f.fix_hint)}</div>
              </div>
            `).join("")}
          </div>
        ` : ""}
      </div>
    `;
  }

  function renderOutputArea() {
    const outEl = document.getElementById("output-area");
    if (!outEl) return;
    if (state.lastLintOnly) {
      outEl.innerHTML = renderLintBox(state.lastLintOnly, "即时离线规则预检");
      return;
    }
    const res = state.lastResult;
    if (!res) {
      outEl.innerHTML = `
        <div class="empty-state">
          <div style="font-weight:600;color:var(--teal);margin-bottom:6px;">等待执行工作流</div>
          <div>从左侧一键送入简报选题，或在上方粘贴素材后点击运行；也可随时点击「即时红线预检」零成本跑完 17 条规则。</div>
        </div>
      `;
      return;
    }

    const rewriteNote = res.rewrite_attempted
      ? `已自动触发 RED 合规重写（初稿 ${res.initial_lint_verdict} → 终稿 ${res.final_verdict}）`
      : "";

    outEl.innerHTML = `
      ${res.kb_warning ? `<div class="kb-warning">${esc(res.kb_warning)}</div>` : ""}
      ${renderLintBox(res.lint, rewriteNote)}
      <div class="output-card">
        <div class="output-toolbar">
          <span class="output-meta">
            /${esc(res.workflow)} · 最终判定 <strong>${esc(res.final_verdict)}</strong> · 模型 ${esc(res.model)} · ${esc(res.elapsed_s)}s
          </span>
          <div style="display:flex;gap:8px;">
            <button id="btn-toggle-raw" class="btn btn-sm">${state.rawView ? "渲染视图" : "原始 Markdown"}</button>
            <button id="btn-copy-md" class="btn btn-sm btn-primary">一键复制成稿</button>
          </div>
        </div>
        ${state.rawView
          ? `<textarea class="raw-markdown" readonly>${esc(res.markdown)}</textarea>`
          : `<div class="output-body">${renderMarkdown(res.markdown)}</div>`
        }
      </div>
    `;

    document.getElementById("btn-toggle-raw").addEventListener("click", () => {
      state.rawView = !state.rawView;
      renderOutputArea();
    });
    document.getElementById("btn-copy-md").addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(res.markdown || "");
        showToast("已复制 Markdown 成稿到剪贴板");
      } catch {
        showToast("复制失败，请切换原始 Markdown 手动复制");
      }
    });
  }

  function renderWorkflowForm() {
    const cols = state.tenant.columns || [];
    const pillars = state.tenant.pillars || [];
    const ctypes = state.tenant.content_types || ["刊物图文", "活动首发直击", "快剪脚本+配文", "报告解读"];
    const gates = state.tenant.review_gates || ["方向送审", "达人分发", "成品送审", "改稿复核"];
    const roles = state.tenant.interviewee_roles || ["精算师", "产品开发", "Hero Agent", "FSP 讲师/学员", "高管", "理赔服务团队"];

    if (state.activeTab === "angle") {
      const f = state.forms.angle;
      return `
        <div class="form-grid-2">
          <div class="field">
            <label>目标支柱（可选）</label>
            <select id="f-angle-pillar" class="select">
              <option value="">自动判断</option>
              ${pillars.map((p) => `<option value="${esc(p)}" ${f.target_pillar === p ? "selected" : ""}>${esc(p)}</option>`).join("")}
            </select>
          </div>
          <div class="field">
            <label>目标栏目（可选）</label>
            <select id="f-angle-col" class="select">
              <option value="">严格 5 选 1 自动推荐</option>
              ${cols.map((c) => `<option value="${esc(c)}" ${f.target_column === c ? "selected" : ""}>${esc(c)}</option>`).join("")}
            </select>
          </div>
        </div>
        <div class="field">
          <label>硬料素材（可从左侧一键送入，或粘贴报告摘录 / 播客笔记 / 书摘）</label>
          <textarea id="f-angle-text" class="textarea" placeholder="粘贴需要转译为小红书切口的行业硬料、研究数据或选题卡片...">${esc(f.source_text)}</textarea>
        </div>
      `;
    }

    if (state.activeTab === "draft") {
      const f = state.forms.draft;
      return `
        <div class="form-grid-3">
          <div class="field">
            <label>所属栏目（5 选 1）</label>
            <select id="f-draft-col" class="select">
              ${cols.map((c) => `<option value="${esc(c)}" ${f.column === c ? "selected" : ""}>${esc(c)}</option>`).join("")}
            </select>
          </div>
          <div class="field">
            <label>载体形态</label>
            <select id="f-draft-ctype" class="select">
              ${ctypes.map((t) => `<option value="${esc(t)}" ${f.content_type === t ? "selected" : ""}>${esc(t)}</option>`).join("")}
            </select>
          </div>
          <div class="field">
            <label>图卡页数</label>
            <input id="f-draft-pages" class="input" type="number" min="4" max="10" value="${esc(f.pages)}" />
          </div>
        </div>
        <div class="field">
          <label>已选切口 / 创作 Brief（触发 RED 红线将自动重写 1 轮）</label>
          <textarea id="f-draft-text" class="textarea" placeholder="粘贴 /angle 选定的切口方案，或直接输入本次刊物初稿的需求要点...">${esc(f.brief_text)}</textarea>
        </div>
      `;
    }

    if (state.activeTab === "qc") {
      const f = state.forms.qc;
      return `
        <div class="form-grid-2">
          <div class="field">
            <label>审稿关口</label>
            <select id="f-qc-gate" class="select">
              ${gates.map((g) => `<option value="${esc(g)}" ${f.review_gate === g ? "selected" : ""}>${esc(g)}</option>`).join("")}
            </select>
          </div>
          <div class="field">
            <label>载体形态</label>
            <select id="f-qc-ctype" class="select">
              ${[...ctypes, "KOL 脚本"].map((t) => `<option value="${esc(t)}" ${f.content_type === t ? "selected" : ""}>${esc(t)}</option>`).join("")}
            </select>
          </div>
        </div>
        <div class="field">
          <label>待审稿件（Stage 1 确定性 17 条规则锁红 → Stage 2 深度语义与四维评分）</label>
          <textarea id="f-qc-text" class="textarea" placeholder="粘贴小红书图文、活动首发稿、快剪脚本、报告解读或达人稿件...">${esc(f.draft_text)}</textarea>
        </div>
        <div class="field">
          <label>参考背景 / 上一版稿件（可选，用于事实核对与改稿回归检查）</label>
          <textarea id="f-qc-ctx" class="textarea" style="min-height:70px;" placeholder="可选：粘贴客户 Brief 或改稿前版本...">${esc(f.source_context)}</textarea>
        </div>
      `;
    }

    const f = state.forms.interview;
    return `
      <div class="form-grid-2">
        <div class="field">
          <label>受访者角色</label>
          <select id="f-int-role" class="select">
            ${roles.map((r) => `<option value="${esc(r)}" ${f.interviewee_role === r ? "selected" : ""}>${esc(r)}</option>`).join("")}
          </select>
        </div>
        <div class="field">
          <label>目标栏目（可选）</label>
          <select id="f-int-col" class="select">
            <option value="">自动匹配推荐</option>
            ${cols.map((c) => `<option value="${esc(c)}" ${f.target_column === c ? "selected" : ""}>${esc(c)}</option>`).join("")}
          </select>
        </div>
      </div>
      <div class="field">
        <label>访谈议题 / 想拆解的真实问题</label>
        <textarea id="f-int-topic" class="textarea" style="min-height:105px;" placeholder="例如：高净值家庭在做跨境传承规划时，最容易忽略的保单架构与分红认知误区...">${esc(f.topic)}</textarea>
      </div>
    `;
  }

  function renderRightPane() {
    const rightEl = document.getElementById("right-pane");
    if (!rightEl) return;
    const tabs = [
      { id: "angle", label: "/angle 硬料转译" },
      { id: "draft", label: "/draft 刊物初稿" },
      { id: "qc", label: "/qc 合规预检" },
      { id: "interview", label: "/interview 专家借脑" },
    ];

    rightEl.innerHTML = `
      <div class="tabs-bar">
        ${tabs.map((t) => `<button class="tab-btn ${state.activeTab === t.id ? "active" : ""}" data-tab="${t.id}">${t.label}</button>`).join("")}
      </div>
      <div class="studio-scroll">
        <div id="workflow-form">${renderWorkflowForm()}</div>
        <div class="action-bar">
          <button id="btn-run-wf" class="btn btn-primary" ${state.running ? "disabled" : ""}>
            ${state.running ? "正在生成，请稍候..." : `运行 /${state.activeTab}`}
          </button>
          <button id="btn-instant-lint" class="btn btn-gold" ${state.running ? "disabled" : ""}>即时红线预检 (/api/lint)</button>
          <button id="btn-clear-wf" class="btn" ${state.running ? "disabled" : ""}>清空输入</button>
          <span class="status-note">17 条确定性规则 · 零编造 [待核]</span>
        </div>
        <div id="output-area"></div>
      </div>
    `;

    rightEl.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.activeTab = btn.getAttribute("data-tab");
        renderRightPane();
      });
    });

    // Bind live form inputs
    const bind = (id, obj, key, isNum = false) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.addEventListener("input", () => {
        obj[key] = isNum ? Number(el.value || 6) : el.value;
      });
    };
    bind("f-angle-pillar", state.forms.angle, "target_pillar");
    bind("f-angle-col", state.forms.angle, "target_column");
    bind("f-angle-text", state.forms.angle, "source_text");
    bind("f-draft-col", state.forms.draft, "column");
    bind("f-draft-ctype", state.forms.draft, "content_type");
    bind("f-draft-pages", state.forms.draft, "pages", true);
    bind("f-draft-text", state.forms.draft, "brief_text");
    bind("f-qc-gate", state.forms.qc, "review_gate");
    bind("f-qc-ctype", state.forms.qc, "content_type");
    bind("f-qc-text", state.forms.qc, "draft_text");
    bind("f-qc-ctx", state.forms.qc, "source_context");
    bind("f-int-role", state.forms.interview, "interviewee_role");
    bind("f-int-col", state.forms.interview, "target_column");
    bind("f-int-topic", state.forms.interview, "topic");

    document.getElementById("btn-run-wf").addEventListener("click", runActiveWorkflow);
    document.getElementById("btn-instant-lint").addEventListener("click", runInstantLint);
    document.getElementById("btn-clear-wf").addEventListener("click", () => {
      if (state.activeTab === "angle") state.forms.angle.source_text = "";
      if (state.activeTab === "draft") state.forms.draft.brief_text = "";
      if (state.activeTab === "qc") { state.forms.qc.draft_text = ""; state.forms.qc.source_context = ""; }
      if (state.activeTab === "interview") state.forms.interview.topic = "";
      state.lastLintOnly = null;
      renderRightPane();
    });

    renderOutputArea();
  }

  function renderWorkbench() {
    const app = document.getElementById("app");
    const pillars = state.tenant.pillars || [];
    const cols = state.tenant.columns || [];

    app.innerHTML = `
      <header class="topbar">
        <div class="brand-block">
          <h1 class="brand-title">${esc(state.tenant.display_name || "Content Studio")}</h1>
          <div class="brand-sub">${esc(state.tenant.subtitle || "")}</div>
        </div>
        <div class="topbar-actions">
          <span id="kb-status-pill" class="kb-pill">正在检查知识库...</span>
          <a class="btn btn-topbar" href="${BASE}/api/export-external-pack" download>导出外发脱敏包 (.zip)</a>
          <span class="user-badge">${esc(state.user?.display_name || state.user?.username || "")} · ${esc(state.user?.role || "")}</span>
          <button id="btn-logout" class="btn btn-topbar">退出</button>
        </div>
      </header>

      <main class="workbench">
        <section class="pane pane-left">
          <div class="pane-header">
            <div>
              <h2 class="pane-title">简报选题库 · Seeds</h2>
              <div id="seeds-count" class="pane-meta">正在加载...</div>
            </div>
            <button id="btn-refresh-seeds" class="btn btn-sm">刷新</button>
          </div>
          <div class="filter-bar">
            <input id="filter-q" class="input" type="search" placeholder="搜索标题、关键词或小红书切口..." />
            <div class="filter-row">
              <select id="filter-pillar" class="select">
                <option value="">全部支柱</option>
                ${pillars.map((p) => `<option value="${esc(p)}">${esc(p)}</option>`).join("")}
              </select>
              <select id="filter-col" class="select">
                <option value="">全部栏目</option>
                ${cols.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("")}
              </select>
              <select id="filter-claim" class="select">
                <option value="">全部状态</option>
                <option value="unclaimed">未认领</option>
                <option value="claimed">已认领</option>
              </select>
            </div>
          </div>
          <div id="seeds-list" class="seeds-list"></div>
        </section>

        <section id="right-pane" class="pane pane-right"></section>
      </main>
    `;

    document.getElementById("btn-logout").addEventListener("click", async () => {
      try {
        await apiFetch("/api/auth/logout", { method: "POST" });
      } finally {
        window.location.href = `${BASE}/login`;
      }
    });

    document.getElementById("btn-refresh-seeds").addEventListener("click", loadSeeds);

    let searchTimer = null;
    document.getElementById("filter-q").addEventListener("input", (e) => {
      state.filters.q = e.target.value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(loadSeeds, 220);
    });
    document.getElementById("filter-pillar").addEventListener("change", (e) => {
      state.filters.pillar = e.target.value;
      loadSeeds();
    });
    document.getElementById("filter-col").addEventListener("change", (e) => {
      state.filters.xhs_column = e.target.value;
      loadSeeds();
    });
    document.getElementById("filter-claim").addEventListener("change", (e) => {
      state.filters.claim_status = e.target.value;
      loadSeeds();
    });

    renderRightPane();
    loadKbStatus();
    loadSeeds();
  }

  if (state.mode === "app") {
    renderWorkbench();
  } else {
    renderLogin();
  }
})();
