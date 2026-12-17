(() => {
  "use strict";

  const BOOT = window.__STUDIO_BOOTSTRAP__ || {};
  const BASE = BOOT.base_path || "/studio/sunlife";
  const CSRF_HEADER = BOOT.csrf_header || "x-content-studio-csrf";
  const GUIDE_STORAGE_KEY = "cs_guide_collapsed_v1";

  function historyStorageKey() {
    const tid = (BOOT.tenant_id || "default").toLowerCase();
    const uname = (BOOT.user && BOOT.user.username ? BOOT.user.username : "anon").toLowerCase();
    return `cs_recent_runs_v1_${tid}_${uname}`;
  }

  function loadGuideCollapsed() {
    try {
      return window.localStorage.getItem(GUIDE_STORAGE_KEY) === "1";
    } catch {
      return false;
    }
  }

  function saveGuideCollapsed(collapsed) {
    try {
      window.localStorage.setItem(GUIDE_STORAGE_KEY, collapsed ? "1" : "0");
    } catch {
      // Ignore storage quota / private mode errors
    }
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
      // Ignore storage quota / private mode errors
    }
  }

  const STEP_META = {
    angle: {
      title: "① 找小红书切口",
      button: "生成 3 个切口",
      progress: "正在对照高净值受众痛点与历史发帖防撞题，生成 3 个小红书切口，约需 30–45 秒…",
      expectation: "输入选题卡片、研报摘录或播客笔记（可在下方补充更多背景料）→ 输出 3 个可直接拍板的小红书切口与 6 页内容骨架。",
      sample:
        "【主题】2026 年高净值家庭跨代资产沟通窗口前移\n" +
        "【观察】越来越多 45–55 岁的企业主与专业人士不再等到退休后才谈传承，而是希望在孩子完成学业、步入职场前，先建立清晰的家庭资产架构与风险隔离规则。\n" +
        "【核心困惑】既担心太早谈钱影响孩子内驱力，又担心准备太晚导致跨境税务与流动性衔接仓促。",
    },
    draft: {
      title: "② 写 6 页初稿",
      button: "生成 6 页纯文字初稿",
      progress: "正在对照品牌语感与合规红线撰写纯文字内容（不含配色排版建议），约需 30–45 秒…",
      expectation: "输入选定的 1 个切口或核心要点 → 输出标题、6 页纯文字上屏内容、正文、标签、合规脚注与顾问转发语。",
      sample:
        "【选定切口】家族传承第一步不是算收益，而是先厘清「保证与非保证」两张账\n" +
        "【核心读者】35–55 岁高净值家庭决策者\n" +
        "【要点】1) 为什么很多家庭把短期波动和长期安全垫混在一起；2) 看懂保证利益与非保证分红的功能边界；3) 香港永明扎根香港逾 130 年的长期稳健视角（注意明确分红属非保证利益）。",
    },
    qc: {
      title: "③ 送审前质检",
      button: "开始送审前质检",
      progress: "正在逐句核对 18 条品牌与合规红线并生成可直接替换的改法，约需 30–45 秒…",
      expectation: "粘贴内稿、外包稿或 KOL 稿 → 输出红/黄/绿灯结论、四维打分、逐句替换改法与合规修订版。",
      sample:
        "标题：香港家庭资产规划一定要看的三个真相\n" +
        "正文：永明 1865 年创立于加拿大蒙特利尔，现全球总部位于多伦多；香港永明自 1892 年扎根香港逾 130 年。" +
        "很多家庭看分红保单时，第一步应该先区分保证利益与非保证分红，而不是只盯着演示数字。" +
        "注：分红属非保证利益，过往表现不代表未来回报，不构成任何产品推荐。",
    },
    interview: {
      title: "辅助：约采提纲",
      button: "生成约采提纲",
      progress: "正在围绕受访者角色设计 5 个反说明书高质量问题与微信约采模板，约需 25–40 秒…",
      expectation: "选定受访者角色与想拆解的问题 → 输出 5 个高质量访谈问题、追问话术与 ≤120 字微信约采模板。",
      sample: "35–55 岁高净值家庭在评估香港保单长期稳健性时，最容易忽略的底层机制是什么？",
    },
  };

  const state = {
    mode: BOOT.mode || "login",
    tenant: BOOT.tenant || {},
    user: BOOT.user || null,
    kbStatus: null,
    seeds: [],
    seedsMeta: { available: false, total: 0, strategy_hidden_count: 0 },
    expandedSeeds: new Set(),
    filters: { xhs_column: "", claim_status: "", q: "" },
    guideCollapsed: loadGuideCollapsed(),
    userMenuOpen: false,
    activeTab: "angle",
    running: false,
    lastResult: null,
    activeHistoryId: "",
    history: loadRecentHistory(),
    forms: {
      angle: { source_text: "" },
      draft: {
        brief_text: "",
        column: (BOOT.tenant && BOOT.tenant.columns && BOOT.tenant.columns[0]) || "",
        content_type: "刊物图文",
      },
      qc: {
        draft_text: "",
        review_gate: "成品送审",
        content_type: "刊物图文",
        source_context: "",
      },
      interview: {
        interviewee_role: (BOOT.tenant && BOOT.tenant.interviewee_roles && BOOT.tenant.interviewee_roles[0]) || "精算师",
        topic: "",
        target_column: "",
      },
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
    showToast._timer = setTimeout(() => el.classList.remove("show"), 3000);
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
          <div class="login-kicker">INTERNAL EDITORIAL WORKBENCH</div>
          <h1 class="login-title">${esc(state.tenant.display_name || "Content Studio")}</h1>
          <p class="login-subtitle">${esc(state.tenant.subtitle || "纯文字内容生产与送审前质检工作台")}</p>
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

  async function loadKbStatus() {
    try {
      state.kbStatus = await apiFetch("/api/kb/status");
      renderKbWarningBanner();
    } catch {
      // Non-blocking background check
    }
  }

  async function loadSeeds() {
    const qs = new URLSearchParams();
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
        strategy_hidden_count: data.strategy_hidden_count || 0,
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
      const entered = window.prompt("可选：填写认领备注（如计划发文时间），留空直接认领：", "");
      if (entered === null) return;
      note = entered.trim();
    }
    try {
      await apiFetch(`/api/seeds/${encodeURIComponent(seed.seed_id)}/claim`, {
        method: "POST",
        body: { action: isClaimed ? "unclaim" : "claim", note },
      });
      showToast(isClaimed ? "已释放该选题" : "已认领该选题");
      await loadSeeds();
    } catch (err) {
      showToast(err.message);
    }
  }

  function sendSeedToAngle(seed) {
    state.forms.angle.source_text = formatSeedAsMaterial(seed);
    state.activeTab = "angle";
    renderRightPane();
    showToast("已带入 ① 找小红书切口，可在输入区补充更多资料");
  }

  function sendSeedToDraft(seed) {
    state.forms.draft.brief_text = formatSeedAsMaterial(seed);
    if (seed.xhs_column && (state.tenant.columns || []).includes(seed.xhs_column)) {
      state.forms.draft.column = seed.xhs_column;
    }
    state.activeTab = "draft";
    renderRightPane();
    showToast("已带入 ② 写 6 页初稿");
  }

  function chainAngleToDraft() {
    if (!state.lastResult || !state.lastResult.markdown) return;
    state.forms.draft.brief_text = state.lastResult.markdown;
    state.activeTab = "draft";
    renderRightPane();
    showToast("已带入切口，建议只保留选中的 1 个切口再生成");
  }

  function chainDraftToQc() {
    if (!state.lastResult || !state.lastResult.markdown) return;
    state.forms.qc.draft_text = state.lastResult.markdown;
    state.forms.qc.content_type = state.forms.draft.content_type || "刊物图文";
    state.activeTab = "qc";
    renderRightPane();
    showToast("已送入 ③ 做送审前质检");
  }

  function pushHistory(result) {
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, "0");
    const mm = String(now.getMinutes()).padStart(2, "0");
    const entry = {
      id: `${Date.now()}`,
      workflow: result.workflow,
      label: `${STEP_META[result.workflow]?.title || result.workflow} · ${hh}:${mm}`,
      result,
    };
    state.history = [entry, ...state.history].slice(0, 5);
    state.activeHistoryId = entry.id;
    saveRecentHistory(state.history);
  }

  async function runActiveWorkflow() {
    if (state.running) return;
    const wf = state.activeTab;
    const payload = wf === "draft"
      ? Object.assign({ pages: 6 }, state.forms.draft)
      : Object.assign({}, state.forms[wf]);
    state.running = true;
    renderRightPane();
    try {
      const res = await apiFetch(`/api/run/${wf}`, { method: "POST", body: payload });
      state.lastResult = res;
      pushHistory(res);
      showToast(`${STEP_META[wf]?.title || wf} 已完成`);
    } catch (err) {
      showToast(err.message);
    } finally {
      state.running = false;
      renderRightPane();
    }
  }

  // ---------------- Renderers ----------------
  function renderKbWarningBanner() {
    const slot = document.getElementById("kb-alert-slot");
    if (!slot) return;
    const kb = state.kbStatus;
    if (!kb || (kb.staged && (!kb.missing_files || !kb.missing_files.length))) {
      slot.innerHTML = "";
      return;
    }
    slot.innerHTML = `<div class="kb-alert-strip">提醒：${esc(kb.warning || "品牌知识库部分文件尚未同步，事实数字请以人工复核为准。")}</div>`;
  }

  function renderSeedsList() {
    const listEl = document.getElementById("seeds-list");
    const countEl = document.getElementById("seeds-count");
    if (!listEl) return;
    if (countEl) {
      countEl.textContent = state.seedsMeta.available
        ? `显示 ${state.seeds.length} / 共 ${state.seedsMeta.total} 条`
        : "暂无简报选题";
    }
    if (!state.seeds.length) {
      listEl.innerHTML = `
        <div class="empty-state">
          <div style="font-weight:600;color:var(--teal);margin-bottom:6px;">
            ${state.seedsMeta.available ? "没有符合当前筛选的选题" : "暂时没有可展示的简报选题"}
          </div>
          <div>您也可以直接在右侧粘贴研报、播客或初稿开始工作。</div>
        </div>
      `;
      return;
    }

    listEl.innerHTML = state.seeds.map((s) => {
      const claim = s.claim || {};
      const claimed = claim.status === "claimed";
      const seedSub = s.content_seed || {};
      const expanded = state.expandedSeeds.has(s.seed_id);
      const bullets = Array.isArray(s.what_happened) ? s.what_happened : [];
      const sources = Array.isArray(s.sources) ? s.sources : [];

      return `
        <article class="seed-card ${claimed ? "claimed" : ""}" data-seed-id="${esc(s.seed_id)}">
          <div class="seed-pills">
            ${s.xhs_column ? `<span class="pill pill-column">${esc(s.xhs_column)}</span>` : ""}
            ${s.date ? `<span class="pill pill-date">${esc(s.date)}</span>` : ""}
            <span class="pill ${claimed ? "pill-claimed" : "pill-unclaimed"}">
              ${claimed ? `已认领 · ${esc(claim.claimed_by || "")}` : "未认领"}
            </span>
          </div>
          <button type="button" class="seed-headline-btn" data-act="toggle" aria-expanded="${expanded ? "true" : "false"}">
            <span>${esc(s.headline)}</span>
            <span class="seed-chevron">${expanded ? "收起 ▴" : "详情 ▾"}</span>
          </button>
          ${seedSub.xhs_angle_title ? `<div class="seed-angle-line" title="${esc(seedSub.xhs_angle_title)}">${esc(seedSub.xhs_angle_title)}</div>` : ""}
          ${expanded ? `
            <div class="seed-expanded">
              ${bullets.length ? `<ul class="seed-bullets">${bullets.map((b) => `<li>${esc(b)}</li>`).join("")}</ul>` : ""}
              ${s.highlight_mechanism ? `<div class="seed-mech"><strong>底层机制：</strong>${esc(s.highlight_mechanism)}</div>` : ""}
              ${seedSub.compliance_pitfall ? `<div style="color:var(--yellow-text);margin-bottom:6px;"><strong>合规注意：</strong>${esc(seedSub.compliance_pitfall)}</div>` : ""}
              ${claimed && claim.note ? `<div style="color:var(--teal-muted);margin-bottom:6px;"><strong>认领备注：</strong>${esc(claim.note)}</div>` : ""}
              ${sources.length ? `
                <div class="seed-sources">
                  ${sources.map((src) => {
                    const label = `${src.source_name ? src.source_name + "：" : ""}${src.title || "查看出处"}`;
                    const linkHtml = src.url && /^https?:\/\//i.test(src.url)
                      ? `<a href="${esc(src.url)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`
                      : `<span>${esc(label)}</span>`;
                    return `<div>${linkHtml}${src.one_liner ? ` — <span>${esc(src.one_liner)}</span>` : ""}</div>`;
                  }).join("")}
                </div>
              ` : ""}
              <div class="seed-expanded-footer">
                <button type="button" class="btn-link" data-act="draft">直接写初稿 →</button>
              </div>
            </div>
          ` : ""}
          <div class="seed-actions">
            <button type="button" class="btn btn-sm" data-act="claim">${claimed ? "释放" : "认领"}</button>
            <button type="button" class="btn btn-sm btn-primary" data-act="angle">开始写这题 →</button>
          </div>
        </article>
      `;
    }).join("");

    listEl.querySelectorAll(".seed-card").forEach((card) => {
      const sid = card.getAttribute("data-seed-id");
      const seed = state.seeds.find((x) => x.seed_id === sid);
      if (!seed) return;
      card.querySelector('[data-act="toggle"]').addEventListener("click", () => {
        if (state.expandedSeeds.has(sid)) state.expandedSeeds.delete(sid);
        else state.expandedSeeds.add(sid);
        renderSeedsList();
      });
      card.querySelector('[data-act="claim"]').addEventListener("click", () => toggleClaim(seed));
      card.querySelector('[data-act="angle"]').addEventListener("click", () => sendSeedToAngle(seed));
      const directDraftBtn = card.querySelector('[data-act="draft"]');
      if (directDraftBtn) {
        directDraftBtn.addEventListener("click", () => sendSeedToDraft(seed));
      }
    });
  }

  function renderLintBox(lint, rewriteAttempted = false) {
    if (!lint) return "";
    const labels = {
      RED: "🔴 红灯拦截 · 命中必改合规项，请先修订再送审",
      YELLOW: "🟡 黄灯提醒 · 存在建议优化或待核项",
      GREEN: "🟢 绿灯通过 · 品牌与合规红线检查通过",
    };
    const findings = lint.findings || [];
    const rewriteBadge = rewriteAttempted ? "已自动完成一轮合规重写" : "";
    return `
      <div class="lint-panel verdict-${esc(lint.verdict)}">
        <div class="lint-header">
          <span>${labels[lint.verdict] || esc(lint.verdict)}</span>
          ${rewriteBadge ? `<span style="font-weight:500;font-size:12px;">${esc(rewriteBadge)}</span>` : ""}
        </div>
        ${findings.length ? `
          <div class="lint-findings">
            ${findings.map((f) => `
              <div class="lint-item sev-${esc(f.severity)}">
                <div>
                  <strong>${f.severity === "RED" ? "【必改】" : "【提醒】"}</strong>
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

  function renderRecentHistoryStrip() {
    if (!state.history.length) return "";
    return `
      <div class="history-strip">
        <span class="history-label">最近产出：</span>
        ${state.history.map((item) => `
          <button type="button" class="history-chip ${state.activeHistoryId === item.id ? "active" : ""}" data-hist-id="${esc(item.id)}">
            ${esc(item.label)}
          </button>
        `).join("")}
      </div>
    `;
  }

  function renderOutputArea() {
    const outEl = document.getElementById("output-area");
    if (!outEl) return;

    const historyHtml = renderRecentHistoryStrip();
    const progressHtml = state.running
      ? `
        <div class="progress-card" role="status" aria-live="polite">
          <span class="progress-dot"></span>
          <span>${esc(STEP_META[state.activeTab]?.progress || "正在生成纯文字内容，约需 30–45 秒…")}</span>
        </div>
      `
      : "";

    const res = state.lastResult;
    if (!res) {
      outEl.innerHTML = `${progressHtml}${historyHtml}
        <div class="empty-state">
          <div style="font-weight:600;color:var(--teal);margin-bottom:6px;">准备好开始写作了</div>
          <div>从左侧点「开始写这题 →」，或直接点击上方「填入示例试一下」体验完整流程。</div>
        </div>
      `;
      bindHistoryChips(outEl);
      return;
    }

    const stepTitle = STEP_META[res.workflow]?.title || res.workflow;
    const verdictLabel = { RED: "红灯拦截", YELLOW: "黄灯提醒", GREEN: "绿灯通过" }[res.final_verdict] || "";

    let chainFooterHtml = "";
    if (res.workflow === "angle") {
      chainFooterHtml = `
        <div class="output-chain-footer">
          <span class="chain-hint">挑好最满意的 1 个切口后，可直接带去下一步成稿</span>
          <button type="button" id="btn-chain-next" class="btn btn-primary">带着切口去 ② 写 6 页初稿 →</button>
        </div>
      `;
    } else if (res.workflow === "draft") {
      chainFooterHtml = `
        <div class="output-chain-footer">
          <span class="chain-hint">初稿完成后，建议送审前先过一遍红线与语感质检</span>
          <button type="button" id="btn-chain-next" class="btn btn-primary">送去 ③ 做送审前质检 →</button>
        </div>
      `;
    }

    outEl.innerHTML = `
      ${progressHtml}
      ${historyHtml}
      ${renderLintBox(res.lint, !!res.rewrite_attempted)}
      <div class="output-card">
        <div class="output-toolbar">
          <span class="output-meta">${esc(stepTitle)}${verdictLabel ? ` · ${esc(verdictLabel)}` : ""}</span>
          <button type="button" id="btn-copy-md" class="btn btn-sm btn-primary">一键复制</button>
        </div>
        <div class="output-body">${renderMarkdown(res.markdown)}</div>
        ${chainFooterHtml}
      </div>
    `;

    bindHistoryChips(outEl);

    const copyBtn = document.getElementById("btn-copy-md");
    if (copyBtn) {
      copyBtn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(res.markdown || "");
          showToast("已复制到剪贴板");
        } catch {
          showToast("复制失败，请手动选中文本复制");
        }
      });
    }

    const chainBtn = document.getElementById("btn-chain-next");
    if (chainBtn) {
      chainBtn.addEventListener("click", () => {
        if (res.workflow === "angle") chainAngleToDraft();
        else if (res.workflow === "draft") chainDraftToQc();
      });
    }
  }

  function bindHistoryChips(container) {
    container.querySelectorAll(".history-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        const id = chip.getAttribute("data-hist-id");
        const found = state.history.find((h) => h.id === id);
        if (!found) return;
        state.activeHistoryId = found.id;
        state.lastResult = found.result;
        renderOutputArea();
      });
    });
  }

  function renderQuickGuide() {
    if (state.guideCollapsed) return "";
    return `
      <section class="quick-guide" aria-label="4 场景速查">
        <div class="quick-guide-head">
          <span class="quick-guide-title">我现在要做什么？</span>
          <button type="button" id="btn-collapse-guide" class="btn-link">收起</button>
        </div>
        <div class="guide-grid">
          <button type="button" class="guide-card" data-jump="angle">
            <div class="guide-card-step">① 找小红书切口</div>
            <div class="guide-card-desc">有选题或研报，想拆出 3 个角度和 6 页骨架</div>
          </button>
          <button type="button" class="guide-card" data-jump="draft">
            <div class="guide-card-step">② 写 6 页初稿</div>
            <div class="guide-card-desc">定好切口了，要出 6 页纯文字和正文底稿</div>
          </button>
          <button type="button" class="guide-card" data-jump="qc">
            <div class="guide-card-step">③ 送审前质检</div>
            <div class="guide-card-desc">内稿、外包稿或达人稿，发客户前查红线</div>
          </button>
          <button type="button" class="guide-card" data-jump="interview">
            <div class="guide-card-step">辅助：约采提纲</div>
            <div class="guide-card-desc">要约精算师或顾问聊 20 分钟拿一手干货</div>
          </button>
        </div>
      </section>
    `;
  }

  function renderWorkflowForm() {
    const cols = state.tenant.columns || [];
    const ctypes = state.tenant.content_types || ["刊物图文", "活动首发直击", "快剪脚本+配文", "报告解读"];
    const gates = state.tenant.review_gates || ["方向送审", "达人分发", "成品送审", "改稿复核"];
    const roles = state.tenant.interviewee_roles || ["精算师", "产品开发", "Hero Agent", "FSP 讲师/学员", "高管", "理赔服务团队"];

    if (state.activeTab === "angle") {
      return `
        <div class="field">
          <label for="f-angle-text">选题素材或行业资料（可直接补写你手头的研报摘录或案例，料越厚切口越扎实）</label>
          <textarea id="f-angle-text" class="textarea" placeholder="从左侧点「开始写这题 →」带入，或直接粘贴任意研报、播客笔记、客户需求...">${esc(state.forms.angle.source_text)}</textarea>
        </div>
      `;
    }

    if (state.activeTab === "draft") {
      const f = state.forms.draft;
      return `
        <div class="form-grid-2">
          <div class="field">
            <label for="f-draft-col">所属栏目</label>
            <select id="f-draft-col" class="select">
              ${cols.map((c) => `<option value="${esc(c)}" ${f.column === c ? "selected" : ""}>${esc(c)}</option>`).join("")}
            </select>
          </div>
          <div class="field">
            <label for="f-draft-ctype">体裁</label>
            <select id="f-draft-ctype" class="select">
              ${ctypes.map((t) => `<option value="${esc(t)}" ${f.content_type === t ? "selected" : ""}>${esc(t)}</option>`).join("")}
            </select>
          </div>
        </div>
        <div class="field">
          <label for="f-draft-text">选定的切口或核心要点（仅产出纯文字底稿，自动过合规检查）</label>
          <textarea id="f-draft-text" class="textarea" placeholder="粘贴 ① 中选定的 1 个切口方案，或直接写下本次要表达的核心要点...">${esc(f.brief_text)}</textarea>
        </div>
      `;
    }

    if (state.activeTab === "qc") {
      const f = state.forms.qc;
      const hasAdvanced = Boolean(f.source_context || (f.review_gate && f.review_gate !== "成品送审"));
      return `
        <div class="field" style="max-width:260px;">
          <label for="f-qc-ctype">体裁</label>
          <select id="f-qc-ctype" class="select">
            ${[...ctypes, "KOL 脚本"].map((t) => `<option value="${esc(t)}" ${f.content_type === t ? "selected" : ""}>${esc(t)}</option>`).join("")}
          </select>
        </div>
        <div class="field">
          <label for="f-qc-text">待质检稿件</label>
          <textarea id="f-qc-text" class="textarea" placeholder="粘贴小红书图文、活动首发稿、快剪脚本、报告解读或外包/达人稿件...">${esc(f.draft_text)}</textarea>
        </div>
        <details class="qc-advanced" ${hasAdvanced ? "open" : ""}>
          <summary>改稿复核 / 补充背景（可选）</summary>
          <div class="field" style="max-width:260px;">
            <label for="f-qc-gate">审稿关口</label>
            <select id="f-qc-gate" class="select">
              ${gates.map((g) => `<option value="${esc(g)}" ${f.review_gate === g ? "selected" : ""}>${esc(g)}</option>`).join("")}
            </select>
          </div>
          <div class="field" style="margin-bottom:4px;">
            <label for="f-qc-ctx">对照上一版 / 参考背景</label>
            <textarea id="f-qc-ctx" class="textarea" style="min-height:76px;" placeholder="改稿复核时可粘贴上一版稿件，或补充客户原始 Brief 供核对...">${esc(f.source_context)}</textarea>
          </div>
        </details>
      `;
    }

    const f = state.forms.interview;
    return `
      <div class="form-grid-2">
        <div class="field">
          <label for="f-int-role">受访者角色</label>
          <select id="f-int-role" class="select">
            ${roles.map((r) => `<option value="${esc(r)}" ${f.interviewee_role === r ? "selected" : ""}>${esc(r)}</option>`).join("")}
          </select>
        </div>
        <div class="field">
          <label for="f-int-col">目标栏目（可选）</label>
          <select id="f-int-col" class="select">
            <option value="">自动推荐栏目</option>
            ${cols.map((c) => `<option value="${esc(c)}" ${f.target_column === c ? "selected" : ""}>${esc(c)}</option>`).join("")}
          </select>
        </div>
      </div>
      <div class="field">
        <label for="f-int-topic">本次想聊透的核心问题</label>
        <textarea id="f-int-topic" class="textarea" style="min-height:115px;" placeholder="例如：高净值家庭在做跨境传承规划时，容易忽略哪些保单结构与分红认知误区？">${esc(f.topic)}</textarea>
      </div>
    `;
  }

  function fillSampleForActiveTab() {
    const sample = STEP_META[state.activeTab]?.sample || "";
    if (!sample) return;
    if (state.activeTab === "angle") state.forms.angle.source_text = sample;
    else if (state.activeTab === "draft") state.forms.draft.brief_text = sample;
    else if (state.activeTab === "qc") state.forms.qc.draft_text = sample;
    else state.forms.interview.topic = sample;
    renderRightPane();
    showToast("已填入示例，可直接点击生成体验");
  }

  function renderRightPane() {
    const rightEl = document.getElementById("right-pane");
    if (!rightEl) return;
    const meta = STEP_META[state.activeTab] || STEP_META.angle;

    rightEl.innerHTML = `
      ${renderQuickGuide()}
      <div class="tabs-bar" role="tablist">
        <div class="tabs-primary">
          <button type="button" class="tab-btn ${state.activeTab === "angle" ? "active" : ""}" data-tab="angle">① 找小红书切口</button>
          <span class="tab-arrow">→</span>
          <button type="button" class="tab-btn ${state.activeTab === "draft" ? "active" : ""}" data-tab="draft">② 写 6 页初稿</button>
          <span class="tab-arrow">→</span>
          <button type="button" class="tab-btn ${state.activeTab === "qc" ? "active" : ""}" data-tab="qc">③ 送审前质检</button>
        </div>
        <div class="tabs-aux">
          <button type="button" class="tab-btn tab-btn-aux ${state.activeTab === "interview" ? "active" : ""}" data-tab="interview">辅助：约采提纲</button>
        </div>
      </div>
      <div class="studio-scroll">
        <div class="step-expectation">
          <span>${esc(meta.expectation)}</span>
          <button type="button" id="btn-fill-sample" class="btn btn-sm btn-gold" ${state.running ? "disabled" : ""}>填入示例试一下</button>
        </div>
        <div id="workflow-form">${renderWorkflowForm()}</div>
        <div class="action-bar">
          <button type="button" id="btn-run-wf" class="btn btn-primary" ${state.running ? "disabled" : ""}>
            ${state.running ? "正在生成…" : esc(meta.button)}
          </button>
          <button type="button" id="btn-clear-wf" class="btn" ${state.running ? "disabled" : ""}>清空输入</button>
        </div>
        <div id="output-area"></div>
      </div>
    `;

    const collapseBtn = document.getElementById("btn-collapse-guide");
    if (collapseBtn) {
      collapseBtn.addEventListener("click", () => {
        state.guideCollapsed = true;
        saveGuideCollapsed(true);
        renderRightPane();
      });
    }

    rightEl.querySelectorAll(".guide-card").forEach((card) => {
      card.addEventListener("click", () => {
        state.activeTab = card.getAttribute("data-jump") || "angle";
        renderRightPane();
      });
    });

    rightEl.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.activeTab = btn.getAttribute("data-tab") || "angle";
        renderRightPane();
      });
    });

    const bind = (id, obj, key) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.addEventListener("input", () => {
        obj[key] = el.value;
      });
    };
    bind("f-angle-text", state.forms.angle, "source_text");
    bind("f-draft-col", state.forms.draft, "column");
    bind("f-draft-ctype", state.forms.draft, "content_type");
    bind("f-draft-text", state.forms.draft, "brief_text");
    bind("f-qc-ctype", state.forms.qc, "content_type");
    bind("f-qc-gate", state.forms.qc, "review_gate");
    bind("f-qc-text", state.forms.qc, "draft_text");
    bind("f-qc-ctx", state.forms.qc, "source_context");
    bind("f-int-role", state.forms.interview, "interviewee_role");
    bind("f-int-col", state.forms.interview, "target_column");
    bind("f-int-topic", state.forms.interview, "topic");

    document.getElementById("btn-fill-sample").addEventListener("click", fillSampleForActiveTab);
    document.getElementById("btn-run-wf").addEventListener("click", runActiveWorkflow);
    document.getElementById("btn-clear-wf").addEventListener("click", () => {
      if (state.activeTab === "angle") state.forms.angle.source_text = "";
      if (state.activeTab === "draft") state.forms.draft.brief_text = "";
      if (state.activeTab === "qc") {
        state.forms.qc.draft_text = "";
        state.forms.qc.source_context = "";
      }
      if (state.activeTab === "interview") state.forms.interview.topic = "";
      renderRightPane();
    });

    renderOutputArea();
  }

  function renderWorkbench() {
    const app = document.getElementById("app");
    const cols = state.tenant.columns || [];
    const userLabel = (state.user && (state.user.display_name || state.user.username)) || "成员";

    app.innerHTML = `
      <header class="topbar">
        <div class="brand-block">
          <h1 class="brand-title">${esc(state.tenant.display_name || "Content Studio")}</h1>
          <div class="brand-sub">${esc(state.tenant.subtitle || "")}</div>
        </div>
        <div class="topbar-actions">
          <button type="button" id="btn-toggle-guide" class="btn btn-topbar">? 使用指南</button>
          <div id="user-menu" class="user-menu">
            <button type="button" id="btn-user-menu" class="btn btn-topbar" aria-haspopup="menu" aria-expanded="false">
              ${esc(userLabel)} ▾
            </button>
            <div class="user-menu-dropdown" role="menu">
              <a class="menu-item" href="${BASE}/api/export-external-pack" download>下载外发脱敏包 (.zip)</a>
              <button type="button" id="menu-open-guide" class="menu-item">打开使用指南</button>
              <div class="menu-divider"></div>
              <button type="button" id="btn-logout" class="menu-item menu-item-danger">退出登录</button>
            </div>
          </div>
        </div>
      </header>
      <div id="kb-alert-slot"></div>

      <main class="workbench">
        <section class="pane pane-left">
          <div class="pane-header">
            <div>
              <h2 class="pane-title">本周可发选题</h2>
              <div id="seeds-count" class="pane-meta">正在加载…</div>
            </div>
            <button type="button" id="btn-refresh-seeds" class="btn btn-sm">刷新</button>
          </div>
          <div class="filter-bar">
            <input id="filter-q" class="input" type="search" placeholder="搜索选题标题或关键词…" />
            <div class="filter-row-2">
              <select id="filter-col" class="select" aria-label="按栏目筛选">
                <option value="">全部栏目</option>
                ${cols.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("")}
              </select>
              <select id="filter-claim" class="select" aria-label="按认领状态筛选">
                <option value="">全部认领状态</option>
                <option value="unclaimed">未认领</option>
                <option value="mine">我认领的</option>
              </select>
            </div>
          </div>
          <div id="seeds-list" class="seeds-list"></div>
        </section>

        <section id="right-pane" class="pane pane-right"></section>
      </main>
    `;

    const userMenu = document.getElementById("user-menu");
    const userMenuBtn = document.getElementById("btn-user-menu");
    const setMenuOpen = (open) => {
      state.userMenuOpen = open;
      userMenu.classList.toggle("open", open);
      userMenuBtn.setAttribute("aria-expanded", open ? "true" : "false");
    };

    userMenuBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      setMenuOpen(!state.userMenuOpen);
    });
    document.addEventListener("click", () => {
      if (state.userMenuOpen) setMenuOpen(false);
    });

    const openGuide = () => {
      state.guideCollapsed = false;
      saveGuideCollapsed(false);
      renderRightPane();
    };

    document.getElementById("btn-toggle-guide").addEventListener("click", () => {
      state.guideCollapsed = !state.guideCollapsed;
      saveGuideCollapsed(state.guideCollapsed);
      renderRightPane();
    });
    document.getElementById("menu-open-guide").addEventListener("click", () => {
      setMenuOpen(false);
      openGuide();
    });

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
