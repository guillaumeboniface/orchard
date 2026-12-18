(() => {
  "use strict";

  // --- Utilities ---

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function linkifyEscaped(escapedText) {
    return escapedText.replace(
      /(https?:\/\/[^\s<>"'`)\]]+)/g,
      (url) => `<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`
    );
  }

  function sanitizeSlugPreview(raw) {
    return String(raw || "")
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9._-]+/g, "-")
      .replace(/^[-.]+|[-.]+$/g, "");
  }

  // --- ANSI SGR Renderer ---

  const ANSI_16 = [
    "#1e2430", "#f87171", "#4ade80", "#facc15",
    "#60a5fa", "#c084fc", "#22d3ee", "#dce4f0",
    "#64748b", "#ff7b8a", "#6ee7b7", "#fde047",
    "#93c5fd", "#d8b4fe", "#67e8f9", "#ffffff",
  ];

  function xterm256ToCss(n) {
    if (n < 0 || n > 255) return null;
    if (n < 16) return ANSI_16[n];
    if (n < 232) {
      const idx = n - 16;
      const r = Math.floor(idx / 36);
      const g = Math.floor((idx % 36) / 6);
      const b = idx % 6;
      const toVal = (c) => (c === 0 ? 0 : 55 + c * 40);
      return `rgb(${toVal(r)},${toVal(g)},${toVal(b)})`;
    }
    const gray = 8 + (n - 232) * 10;
    return `rgb(${gray},${gray},${gray})`;
  }

  function renderAnsiToHtml(raw) {
    if (!raw) return "";
    // Strip OSC sequences and non-SGR CSI sequences safely while preserving SGR (\x1b[...m).
    const cleaned = raw
      .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, "")
      .replace(/\x1b\[[0-9;?]*[A-LN-Za-ln-z]/g, "");

    const re = /\x1b\[([0-9;]*)m/g;
    let lastIdx = 0;
    let out = "";

    let fg = null;
    let bg = null;
    let bold = false;
    let dim = false;
    let italic = false;
    let underline = false;
    let inverse = false;
    let strike = false;

    const emitChunk = (chunk) => {
      if (!chunk) return;
      const body = linkifyEscaped(escapeHtml(chunk));
      const classes = [];
      if (bold) classes.push("ansi-bold");
      if (dim) classes.push("ansi-dim");
      if (italic) classes.push("ansi-italic");
      if (underline) classes.push("ansi-underline");
      if (strike) classes.push("ansi-strike");
      let effFg = fg;
      let effBg = bg;
      if (inverse) {
        effFg = bg || "#080b10";
        effBg = fg || "#dce4f0";
      }
      const styles = [];
      if (effFg) styles.push(`color:${effFg}`);
      if (effBg) styles.push(`background:${effBg}`);
      if (!classes.length && !styles.length) {
        out += body;
      } else {
        const clsAttr = classes.length ? ` class="${classes.join(" ")}"` : "";
        const styAttr = styles.length ? ` style="${styles.join(";")}"` : "";
        out += `<span${clsAttr}${styAttr}>${body}</span>`;
      }
    };

    let m;
    while ((m = re.exec(cleaned)) !== null) {
      if (m.index > lastIdx) {
        emitChunk(cleaned.slice(lastIdx, m.index));
      }
      const params = m[1] === "" ? [0] : m[1].split(";").map((x) => parseInt(x || "0", 10));
      for (let i = 0; i < params.length; i++) {
        const p = params[i];
        if (p === 0) {
          fg = bg = null;
          bold = dim = italic = underline = inverse = strike = false;
        } else if (p === 1) bold = true;
        else if (p === 2) dim = true;
        else if (p === 3) italic = true;
        else if (p === 4) underline = true;
        else if (p === 7) inverse = true;
        else if (p === 9) strike = true;
        else if (p === 22) { bold = false; dim = false; }
        else if (p === 23) italic = false;
        else if (p === 24) underline = false;
        else if (p === 27) inverse = false;
        else if (p === 29) strike = false;
        else if (p >= 30 && p <= 37) fg = ANSI_16[p - 30];
        else if (p === 39) fg = null;
        else if (p >= 40 && p <= 47) bg = ANSI_16[p - 40];
        else if (p === 49) bg = null;
        else if (p >= 90 && p <= 97) fg = ANSI_16[p - 90 + 8];
        else if (p >= 100 && p <= 107) bg = ANSI_16[p - 100 + 8];
        else if (p === 38 || p === 48) {
          const isFg = p === 38;
          const mode = params[i + 1];
          if (mode === 5 && i + 2 < params.length) {
            const col = xterm256ToCss(params[i + 2]);
            if (isFg) fg = col; else bg = col;
            i += 2;
          } else if (mode === 2 && i + 4 < params.length) {
            const col = `rgb(${params[i + 2]},${params[i + 3]},${params[i + 4]})`;
            if (isFg) fg = col; else bg = col;
            i += 4;
          }
        }
      }
      lastIdx = re.lastIndex;
    }
    if (lastIdx < cleaned.length) {
      emitChunk(cleaned.slice(lastIdx));
    }
    return out;
  }

  // --- App State ---

  const appState = {
    tab: "inbox",
    inboxFilter: "all", // "all" | "attention"
    archiveQuery: "",
    data: null,
    lastToastSeq: 0,
    sse: null,
    term: {
      open: false,
      session: "",
      slug: "",
      title: "",
      sse: null,
      alive: true,
      stickBottom: true,
      fontSize: parseInt(localStorage.getItem("orchard_term_font") || "12", 10) || 12,
      wrap: localStorage.getItem("orchard_term_wrap") !== "0",
      autoFit: localStorage.getItem("orchard_term_fit") !== "0",
      lastFittedSession: "",
      lastFittedCols: 0,
      lastAttachedClients: null,
    },
    activeJobSheetId: null,
  };

  // --- Toast ---

  let toastTimer = null;
  function showToast(msg, { error = false, duration = 3600 } = {}) {
    if (!msg) return;
    const el = $("#toast");
    el.textContent = msg;
    el.classList.toggle("error", error);
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), duration);
  }

  // --- API Client ---

  async function apiFetch(path, { method = "GET", body = null } = {}) {
    const headers = { "X-Orchard-Request": "1" };
    if (body !== null) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      body: body !== null ? JSON.stringify(body) : undefined,
    });
    if (resp.status === 401) {
      showAuthOverlay();
      throw new Error("Authentication required.");
    }
    const payload = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(payload.error || `Request failed (${resp.status})`);
    }
    return payload;
  }

  // --- Auth Overlay ---

  function showAuthOverlay() {
    $("#auth-overlay").classList.remove("hidden");
    $("#auth-token-input").focus();
  }

  function hideAuthOverlay() {
    $("#auth-overlay").classList.add("hidden");
    $("#auth-error").classList.add("hidden");
  }

  $("#auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const token = $("#auth-token-input").value.trim();
    const errEl = $("#auth-error");
    errEl.classList.add("hidden");
    try {
      await apiFetch("/api/auth", { method: "POST", body: { token } });
      $("#auth-token-input").value = "";
      hideAuthOverlay();
      await bootstrap();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  // --- Navigation & Browser History ---

  const VALID_TABS = new Set(["inbox", "archive", "monitors", "pools"]);

  function isSheetOpen() {
    return !$("#sheet-backdrop").classList.contains("hidden");
  }

  function setTab(tab, { updateHistory = true } = {}) {
    if (!VALID_TABS.has(tab)) return;
    appState.tab = tab;
    $$(".btab, .dtab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tab);
    });
    $$(".view").forEach((v) => {
      v.classList.toggle("active", v.dataset.view === tab);
    });
    if (updateHistory && !appState.term.open && !isSheetOpen()) {
      history.replaceState({ orchardView: "tab", tab }, "", `#${tab}`);
    }
  }

  $$(".btab, .dtab").forEach((btn) => {
    btn.addEventListener("click", () => setTab(btn.dataset.tab));
  });

  $("#mem-chip").addEventListener("click", () => setTab("pools"));

  // --- Sheet / Modal ---

  function openSheet(title, htmlContent) {
    const wasOpen = isSheetOpen();
    $("#sheet-title").textContent = title;
    $("#sheet-body").innerHTML = htmlContent;
    const backdrop = $("#sheet-backdrop");
    backdrop.classList.remove("hidden");
    backdrop.setAttribute("aria-hidden", "false");

    const sheetState = {
      orchardView: "sheet",
      underTerm: appState.term.open,
      session: appState.term.session,
      slug: appState.term.slug,
      title: appState.term.title,
      tab: appState.tab,
    };
    const url = location.hash || `#${appState.tab}`;
    if (wasOpen || history.state?.orchardView === "sheet") {
      history.replaceState(sheetState, "", url);
    } else {
      history.pushState(sheetState, "", url);
    }
  }

  function closeSheet() {
    appState.activeJobSheetId = null;
    const backdrop = $("#sheet-backdrop");
    backdrop.classList.add("hidden");
    backdrop.setAttribute("aria-hidden", "true");
    $("#sheet-body").innerHTML = "";
  }

  function dismissSheet() {
    if (history.state?.orchardView === "sheet") {
      history.back();
    } else {
      closeSheet();
    }
  }

  $("#sheet-close").addEventListener("click", dismissSheet);
  $("#sheet-backdrop").addEventListener("click", (e) => {
    if (e.target === $("#sheet-backdrop")) dismissSheet();
  });

  // --- Image Upload Helper ---

  function readFileAsBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(new Error("Could not read file."));
      reader.readAsDataURL(file);
    });
  }

  async function uploadImageFile(file, { prefix = "mobile", session = "" } = {}) {
    const dataUrl = await readFileAsBase64(file);
    return apiFetch("/api/attachments", {
      method: "POST",
      body: {
        filename: file.name || "image.png",
        data_base64: dataUrl,
        prefix,
        session,
      },
    });
  }

  // --- Rendering ---

  function renderAll() {
    const d = appState.data;
    if (!d) return;

    // Context badge & title
    const ctx = d.context || d.config?.context || "";
    const ctxPill = $("#context-pill");
    if (ctx) {
      ctxPill.textContent = ctx;
      ctxPill.classList.remove("hidden");
      document.title = `orchard (${ctx}) — Mobile`;
    } else {
      ctxPill.classList.add("hidden");
      document.title = "orchard — Mobile";
    }

    // Header host & memory chip
    const hostLabel = d.tailnet?.dns_name
      ? d.tailnet.dns_name.split(".")[0]
      : d.hostname || "orchard";
    $("#host-pill").textContent = hostLabel;

    const firstMem = (d.memory || []).find((m) => !m.error);
    if (firstMem) {
      $("#mem-chip-text").textContent =
        `RAM ${firstMem.available_gib.toFixed(0)}G free`;
    } else {
      $("#mem-chip-text").textContent = "Host";
    }

    // Badge counts
    const tasks = d.tasks || [];
    const archived = d.archived || [];
    const monitors = d.monitors || [];
    const attnCount = tasks.filter((t) => t.needs_attention).length;
    const heldSlots = (d.pools?.slots || []).filter((s) => s.state === "held").length;
    const monAlerts = monitors.filter((m) => m.status === "alert" || m.status === "error").length;

    const dInbox = $("#dcount-inbox");
    dInbox.textContent = attnCount > 0 ? `${attnCount}/${tasks.length}` : String(tasks.length);
    dInbox.classList.toggle("attn", attnCount > 0);
    $("#dcount-archive").textContent = String(archived.length);
    $("#dcount-monitors").textContent = String(monitors.length);
    $("#dcount-pools").textContent = String(heldSlots);

    const bInbox = $("#bcount-inbox");
    if (attnCount > 0) {
      bInbox.textContent = String(attnCount);
      bInbox.className = "btab-badge";
    } else if (tasks.length > 0) {
      bInbox.textContent = String(tasks.length);
      bInbox.className = "btab-badge muted";
    } else {
      bInbox.classList.add("hidden");
    }

    const bArch = $("#bcount-archive");
    bArch.textContent = String(archived.length);
    bArch.classList.toggle("hidden", archived.length === 0);

    const bMon = $("#bcount-monitors");
    bMon.textContent = monAlerts > 0 ? String(monAlerts) : "!";
    bMon.classList.toggle("hidden", monAlerts === 0);

    const bPools = $("#bcount-pools");
    bPools.textContent = String(heldSlots);
    bPools.classList.toggle("hidden", heldSlots === 0);

    const attnBadge = $("#attn-badge");
    attnBadge.textContent = String(attnCount);
    attnBadge.classList.toggle("hidden", attnCount === 0);

    renderMonitorsStrip(monitors);
    renderInbox(tasks);
    renderArchive(archived);
    renderMonitors(monitors);
    renderPoolsAndResources(d);

    // Sync terminal header status if open
    if (appState.term.open && appState.term.slug) {
      const t = tasks.find((x) => x.slug === appState.term.slug);
      if (t) {
        updateTerminalHeader(t.slug, t.status, `${t.repo} · ${t.agent}`);
      }
    }

    // Refresh open job sheet if active
    if (appState.activeJobSheetId) {
      refreshActiveJobSheet();
    }
  }

  function renderMonitorsStrip(monitors) {
    const el = $("#monitors-strip");
    if (!monitors.length) {
      el.classList.add("hidden");
      return;
    }
    el.classList.remove("hidden");
    el.innerHTML = monitors
      .map((m) => {
        const modeTag = m.mode === "active" ? "" : " (obs)";
        return `<button class="mon-pill st-${escapeHtml(m.status)}" data-jump-monitors="1" type="button">
          <span class="dot"></span>
          <span>${escapeHtml(m.name)}:${escapeHtml(m.status)}${modeTag}</span>
        </button>`;
      })
      .join("");
  }

  function cardAttentionClass(status) {
    if (status === "needs_input") return "attention";
    if (status === "ready_for_visual") return "attention-visual";
    if (status === "ready_for_review") return "attention-review";
    if (status === "blocked") return "attention-blocked";
    return "";
  }

  function renderInbox(tasks) {
    const listEl = $("#inbox-list");
    const visible =
      appState.inboxFilter === "attention"
        ? tasks.filter((t) => t.needs_attention)
        : tasks;

    if (!visible.length) {
      const msg =
        appState.inboxFilter === "attention"
          ? "No tasks currently waiting for your attention."
          : "No active tasks yet.";
      listEl.innerHTML = `<div class="empty-state">
        <p>${escapeHtml(msg)}</p>
        ${
          appState.inboxFilter === "attention"
            ? `<button class="btn btn-ghost btn-sm" data-reset-filter="1" type="button">Show all tasks</button>`
            : `<button class="btn btn-primary btn-sm" data-open-spawn="1" type="button">+ Spawn new task</button>`
        }
      </div>`;
      return;
    }

    listEl.innerHTML = visible
      .map((t) => {
        const attnCls = cardAttentionClass(t.status);
        const tmuxBadge = t.tmux_alive
          ? `<span class="meta-tag up">tmux up</span>`
          : `<span class="meta-tag dead">tmux dead</span>`;
        return `<article class="card clickable ${attnCls}" data-task-attach="${escapeHtml(t.slug)}">
          <div class="card-top">
            <div class="card-title-group">
              <span class="status-pill status-${escapeHtml(t.status)}">${escapeHtml(t.status)}</span>
              <span class="card-slug">${escapeHtml(t.slug)}</span>
            </div>
            <div style="display:flex;align-items:center;gap:6px;">
              <span class="card-age">${escapeHtml(t.age)}</span>
              <button class="btn btn-ghost btn-icon" data-task-menu="${escapeHtml(t.slug)}" type="button" aria-label="Task actions">•••</button>
            </div>
          </div>
          <div class="card-meta">
            <span class="meta-tag">${escapeHtml(t.repo)}</span>
            <span class="meta-tag">${escapeHtml(t.agent)}</span>
            ${tmuxBadge}
          </div>
          <div class="card-summary">${escapeHtml(t.summary || "(no prompt)")}</div>
        </article>`;
      })
      .join("");
  }

  function filterArchivedClient(items, query) {
    const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!terms.length) return items;
    return items.filter((t) => {
      const hay = `${t.slug} ${t.repo} ${t.prompt} ${t.message} ${t.branch}`.toLowerCase();
      return terms.every((term) => hay.includes(term));
    });
  }

  function renderArchive(archived) {
    const listEl = $("#archive-list");
    const filtered = filterArchivedClient(archived, appState.archiveQuery);
    $("#archive-search-clear").classList.toggle("hidden", !appState.archiveQuery);

    if (!filtered.length) {
      const msg = appState.archiveQuery
        ? `No archived tasks match "${appState.archiveQuery}".`
        : "No archived tasks yet.";
      listEl.innerHTML = `<div class="empty-state"><p>${escapeHtml(msg)}</p></div>`;
      return;
    }

    listEl.innerHTML = filtered
      .map((t) => `<article class="card">
        <div class="card-top">
          <div class="card-title-group">
            <span class="card-slug">${escapeHtml(t.slug)}</span>
          </div>
          <span class="card-age">${escapeHtml(t.age)}</span>
        </div>
        <div class="card-meta">
          <span class="meta-tag">${escapeHtml(t.repo)}</span>
          <span class="meta-tag">${escapeHtml(t.agent)}</span>
          <span class="meta-tag">${escapeHtml(t.branch)}</span>
        </div>
        <div class="card-summary">${escapeHtml(t.summary || "(no summary)")}</div>
        <div class="card-actions">
          <button class="btn btn-primary btn-sm" data-arch-resume="${escapeHtml(t.slug)}" type="button">Resume</button>
          <button class="btn btn-ghost btn-sm" data-arch-transfer="${escapeHtml(t.slug)}" type="button">Transfer</button>
          <button class="btn btn-danger btn-sm" data-arch-purge="${escapeHtml(t.slug)}" type="button">Purge</button>
        </div>
      </article>`)
      .join("");
  }

  function renderMonitors(monitors) {
    const listEl = $("#monitors-list");
    if (!monitors.length) {
      listEl.innerHTML = `<div class="empty-state"><p>No periodic monitors configured in config.toml.</p></div>`;
      return;
    }

    listEl.innerHTML = monitors
      .map((m) => {
        const modeCls = m.mode === "active" ? "btn-success" : "btn-warn";
        const modeLabel = m.mode === "active" ? "Mode: active" : "Mode: observe";
        const pauseLabel = m.paused ? "Resume" : "Pause";
        const attachBtn = m.linked_session
          ? `<button class="btn btn-primary btn-sm" data-mon-attach="${escapeHtml(m.name)}" type="button">Attach</button>`
          : "";
        return `<article class="card">
          <div class="card-top">
            <div class="card-title-group">
              <span class="status-pill status-${escapeHtml(m.status)}">${escapeHtml(m.status)}</span>
              <span class="card-slug">${escapeHtml(m.name)}</span>
            </div>
            <span class="card-age">every ${escapeHtml(m.schedule)}</span>
          </div>
          <div class="card-meta">
            <span class="meta-tag">last: ${escapeHtml(m.last_age)}</span>
            <span class="meta-tag">next: ${escapeHtml(m.next_delta)}</span>
            <span class="meta-tag">${escapeHtml(m.linked_label)}</span>
          </div>
          <div class="card-summary">${escapeHtml(m.summary)}</div>
          <div class="card-actions">
            ${attachBtn}
            <button class="btn btn-sm" data-mon-run="${escapeHtml(m.name)}" type="button">Run now</button>
            <button class="btn btn-sm ${modeCls}" data-mon-mode="${escapeHtml(m.name)}" type="button">${modeLabel}</button>
            <button class="btn btn-ghost btn-sm" data-mon-pause="${escapeHtml(m.name)}" type="button">${pauseLabel}</button>
            <button class="btn btn-ghost btn-sm" data-mon-reset="${escapeHtml(m.name)}" type="button">Reset</button>
            <button class="btn btn-ghost btn-sm" data-mon-logs="${escapeHtml(m.name)}" type="button">Logs</button>
          </div>
        </article>`;
      })
      .join("");
  }

  function renderPoolsAndResources(d) {
    // Memory & Disk
    const memEl = $("#memory-list");
    memEl.innerHTML = (d.memory || [])
      .map((m) => {
        if (m.error) {
          return `<article class="card">
            <div class="card-top">
              <span class="card-slug">${escapeHtml(m.host)}</span>
              <span class="status-pill status-error">unreachable</span>
            </div>
            <div class="card-summary">${escapeHtml(m.error)}</div>
          </article>`;
        }
        const ramPct = m.total_gib > 0 ? Math.min(100, Math.round((m.used_gib / m.total_gib) * 100)) : 0;
        const ramLevel = ramPct >= 90 ? "crit" : ramPct >= 75 ? "warn" : "ok";
        const diskUsed = Math.max(0, m.disk_total_gib - m.disk_avail_gib);
        const diskPct = m.disk_total_gib > 0 ? Math.min(100, Math.round((diskUsed / m.disk_total_gib) * 100)) : 0;
        const swapPart = m.swap_used_gib > 0.05 ? ` · swap ${m.swap_used_gib.toFixed(1)}G` : "";
        return `<article class="card">
          <div class="card-top">
            <span class="card-slug">${escapeHtml(m.host)}</span>
            <span class="card-age">${m.available_gib.toFixed(1)} GiB avail</span>
          </div>
          <div class="meter-row">
            <div class="meter-label">
              <span>RAM ${m.used_gib.toFixed(1)} / ${m.total_gib.toFixed(1)} GiB${swapPart}</span>
              <span>${ramPct}%</span>
            </div>
            <div class="meter-track"><div class="meter-fill ${ramLevel}" style="width:${ramPct}%"></div></div>
          </div>
          ${
            m.disk_total_gib > 0
              ? `<div class="meter-row">
                <div class="meter-label">
                  <span>Disk ${m.disk_avail_gib.toFixed(0)} GiB free / ${m.disk_total_gib.toFixed(0)} GiB</span>
                  <span>${diskPct}%</span>
                </div>
                <div class="meter-track"><div class="meter-fill ${escapeHtml(m.disk_level)}" style="width:${diskPct}%"></div></div>
              </div>`
              : ""
          }
        </article>`;
      })
      .join("");

    // Pools
    const poolsEl = $("#pools-list");
    const slots = d.pools?.slots || [];
    if (!slots.length) {
      poolsEl.innerHTML = `<div class="empty-state"><p>No resource pools configured.</p></div>`;
    } else {
      poolsEl.innerHTML = slots
        .map((s) => {
          const isHeld = s.state === "held";
          const pill = isHeld
            ? `<span class="status-pill status-held">${escapeHtml(s.pool)}</span>`
            : `<span class="status-pill status-free">free</span>`;
          const meta = isHeld
            ? `<div class="card-meta">
                <span class="meta-tag">${escapeHtml(s.holder)}</span>
                <span class="meta-tag">${escapeHtml(s.priority)}</span>
                <span class="meta-tag">TTL ${escapeHtml(s.ttl_left)}</span>
              </div>`
            : `<div class="card-meta"><span class="meta-tag">pools: ${escapeHtml((s.pools || []).join(", "))}</span></div>`;
          const actions = isHeld
            ? `<div class="card-actions">
                <button class="btn btn-danger btn-sm" data-pool-release="${escapeHtml(s.slot)}" type="button">Force Release</button>
              </div>`
            : "";
          return `<article class="card">
            <div class="card-top">
              <div class="card-title-group">
                ${pill}
                <span class="card-slug">${escapeHtml(s.slot)}</span>
              </div>
            </div>
            ${meta}
            ${actions}
          </article>`;
        })
        .join("");
    }

    // Waiters
    const waiters = d.pools?.waiters || [];
    const wSec = $("#waiters-section");
    wSec.classList.toggle("hidden", waiters.length === 0);
    if (waiters.length) {
      $("#waiters-list").innerHTML = waiters
        .map((w) => `<article class="card">
          <div class="card-top">
            <span class="card-slug">queue #${w.position} · ${escapeHtml(w.holder)}</span>
            <span class="card-age">${escapeHtml(w.age)}</span>
          </div>
          <div class="card-meta">
            <span class="meta-tag">pool: ${escapeHtml(w.pool)}</span>
            <span class="meta-tag">${escapeHtml(w.priority)}</span>
          </div>
        </article>`)
        .join("");
    }

    // Background Jobs (e.g. custom actions)
    const jobs = d.jobs || [];
    const jSec = $("#jobs-section");
    jSec.classList.toggle("hidden", jobs.length === 0);
    if (jobs.length) {
      $("#jobs-list").innerHTML = jobs
        .map((j) => `<article class="card clickable" data-job-open="${escapeHtml(j.id)}">
          <div class="card-top">
            <div class="card-title-group">
              <span class="status-pill status-${escapeHtml(j.status)}">${escapeHtml(j.status)}</span>
              <span class="card-slug">${escapeHtml(j.title)}</span>
            </div>
          </div>
          ${j.output_tail ? `<div class="card-summary" style="font-family:var(--font-mono);font-size:12px;">${escapeHtml(j.output_tail)}</div>` : ""}
        </article>`)
        .join("");
    }
  }

  // --- Sheets ---

  function openSpawnSheet() {
    const cfg = appState.data?.config || {
      repos: [],
      default_repo: "",
      agents: ["claude", "codex", "agy"],
      default_agent: "claude",
    };
    const repos = cfg.repos || [];
    const agents = cfg.agents || ["claude", "codex", "agy"];
    let selectedRepo = cfg.default_repo || repos[0] || "";
    let selectedAgent = cfg.default_agent || agents[0] || "claude";

    openSheet(
      "Spawn New Task",
      `<form id="spawn-form" class="action-stack" style="gap:13px;">
        <div class="field-group">
          <label class="field-label" for="sp-slug">
            <span>Task Slug</span>
            <span id="sp-slug-preview" style="font-family:var(--font-mono);color:var(--accent);"></span>
          </label>
          <input id="sp-slug" class="field-input" placeholder="e.g. fix-login-bug" autocomplete="off" autocapitalize="none" spellcheck="false" required>
        </div>

        <div class="field-group">
          <div class="field-label">Repo</div>
          <div class="chip-row" id="sp-repos">
            ${
              repos.length
                ? repos
                    .map(
                      (r) =>
                        `<button type="button" class="choice-chip ${r === selectedRepo ? "selected" : ""}" data-repo="${escapeHtml(r)}">${escapeHtml(r)}</button>`
                    )
                    .join("")
                : `<span style="color:var(--text-muted);font-size:13px;">No repositories configured. Run <code>orchard repo add</code>.</span>`
            }
          </div>
        </div>

        <div class="field-group">
          <div class="field-label">Agent</div>
          <div class="chip-row" id="sp-agents">
            ${agents
              .map(
                (a) =>
                  `<button type="button" class="choice-chip ${a === selectedAgent ? "selected" : ""}" data-agent="${escapeHtml(a)}">${escapeHtml(a)}</button>`
              )
              .join("")}
          </div>
        </div>

        <div class="field-group">
          <div class="field-label">
            <span>Prompt</span>
            <button type="button" class="btn btn-ghost btn-sm" id="sp-attach-btn">📷 Attach Image</button>
          </div>
          <input type="file" id="sp-file-input" accept="image/png,image/jpeg,image/webp,image/gif" class="hidden">
          <textarea id="sp-prompt" class="field-textarea" placeholder="Describe the task for the agent…"></textarea>
        </div>

        <details>
          <summary style="cursor:pointer;color:var(--text-muted);font-size:13px;">Advanced options</summary>
          <div class="action-stack" style="margin-top:10px;">
            <div class="field-group">
              <label class="field-label" for="sp-base">Base git ref (optional)</label>
              <input id="sp-base" class="field-input" placeholder="origin/main">
            </div>
            <label class="toggle-row">
              <span>Run <code>git fetch origin</code> first</span>
              <input type="checkbox" id="sp-fetch">
            </label>
          </div>
        </details>

        <label class="toggle-row">
          <span>Open live terminal after spawn</span>
          <input type="checkbox" id="sp-open-term" checked>
        </label>

        <button type="submit" class="btn btn-primary btn-full" id="sp-submit">Spawn Agent</button>
      </form>`
    );

    const slugInput = $("#sp-slug");
    const slugPrev = $("#sp-slug-preview");
    slugInput.addEventListener("input", () => {
      const clean = sanitizeSlugPreview(slugInput.value);
      slugPrev.textContent = clean && clean !== slugInput.value ? `-> ${clean}` : "";
    });
    slugInput.focus();

    $("#sp-repos").addEventListener("click", (e) => {
      const chip = e.target.closest("[data-repo]");
      if (!chip) return;
      selectedRepo = chip.dataset.repo;
      $$("#sp-repos .choice-chip").forEach((c) => c.classList.toggle("selected", c === chip));
    });

    $("#sp-agents").addEventListener("click", (e) => {
      const chip = e.target.closest("[data-agent]");
      if (!chip) return;
      selectedAgent = chip.dataset.agent;
      $$("#sp-agents .choice-chip").forEach((c) => c.classList.toggle("selected", c === chip));
    });

    $("#sp-attach-btn").addEventListener("click", () => $("#sp-file-input").click());
    $("#sp-file-input").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      try {
        const res = await uploadImageFile(file, {
          prefix: sanitizeSlugPreview(slugInput.value) || "spawn",
        });
        const ta = $("#sp-prompt");
        const sep = ta.value && !ta.value.endsWith(" ") && !ta.value.endsWith("\n") ? " " : "";
        ta.value = `${ta.value}${sep}${res.path} `;
        showToast("Screenshot uploaded & path added.");
      } catch (err) {
        showToast(err.message, { error: true });
      } finally {
        e.target.value = "";
      }
    });

    $("#spawn-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("#sp-submit");
      btn.disabled = true;
      btn.textContent = "Spawning…";
      try {
        const res = await apiFetch("/api/tasks/spawn", {
          method: "POST",
          body: {
            slug: slugInput.value,
            repo: selectedRepo,
            agent: selectedAgent,
            prompt: $("#sp-prompt").value,
            base_ref: $("#sp-base").value.trim(),
            fetch: $("#sp-fetch").checked,
          },
        });
        const openAfter = $("#sp-open-term").checked;
        if (openAfter && res.session) {
          closeSheet();
          showToast(res.message || `Spawned ${res.slug}`);
          openTerminal(res.session, res.slug, res.slug);
        } else {
          dismissSheet();
          showToast(res.message || `Spawned ${res.slug}`);
        }
      } catch (err) {
        showToast(err.message, { error: true });
        btn.disabled = false;
        btn.textContent = "Spawn Agent";
      }
    });
  }

  function openTaskActionsSheet(slug) {
    const task = (appState.data?.tasks || []).find((t) => t.slug === slug);
    if (!task) return;
    const cfg = appState.data?.config || {};
    const customActions = cfg.actions || appState.data?.actions || [];

    const customActionButtons = customActions
      .map((act) => {
        const label = act.label || act.name;
        const suffix = act.pool ? ` (${act.pool})` : "";
        return `<button class="btn btn-full" data-task-action="${escapeHtml(act.name)}" type="button">${escapeHtml(label + suffix)}</button>`;
      })
      .join("");

    openSheet(
      task.slug,
      `<div class="card-meta" style="margin-top:0;">
        <span class="status-pill status-${escapeHtml(task.status)}">${escapeHtml(task.status)}</span>
        <span class="meta-tag">${escapeHtml(task.repo)}</span>
        <span class="meta-tag">${escapeHtml(task.agent)}</span>
        <span class="meta-tag">${escapeHtml(task.branch)}</span>
      </div>
      ${task.message ? `<div class="field-group"><div class="field-label">Status Message</div><div class="detail-box">${escapeHtml(task.message)}</div></div>` : ""}
      ${task.prompt ? `<div class="field-group"><div class="field-label">Prompt</div><div class="detail-box">${escapeHtml(task.prompt)}</div></div>` : ""}
      <div class="detail-box" style="font-size:11px;">worktree: ${escapeHtml(task.worktree)}\nsession: ${escapeHtml(task.tmux_session)} (${task.tmux_alive ? "up" : "dead"})</div>

      <div class="action-stack" id="ta-action-stack">
        <button class="btn btn-primary btn-full" id="ta-attach" type="button">
          ${task.tmux_alive ? "Open Live Terminal" : "Revive & Open Terminal"}
        </button>
        ${customActionButtons}
        <button class="btn btn-ghost btn-full" id="ta-transfer" type="button">Transfer to Peer…</button>
        <button class="btn btn-ghost btn-full" id="ta-status" type="button">Update Status…</button>
        <button class="btn btn-danger btn-full" id="ta-archive" type="button">Archive / Purge Task…</button>
      </div>`
    );

    $("#ta-attach").addEventListener("click", () => {
      if (appState.term.open && appState.term.slug === task.slug) {
        const needsRevive = !task.tmux_alive || !appState.term.alive;
        dismissSheet();
        if (needsRevive) {
          reviveCurrentTerminal(task.slug);
        }
      } else {
        closeSheet();
        attachTaskBySlug(task.slug);
      }
    });

    $("#ta-action-stack").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-task-action]");
      if (!btn) return;
      const actionName = btn.dataset.taskAction;
      btn.disabled = true;
      try {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(task.slug)}/action`, {
          method: "POST",
          body: { name: actionName },
        });
        if (res.job?.id) {
          openJobSheet(res.job.id);
        } else {
          dismissSheet();
          if (res.message) showToast(res.message);
        }
      } catch (err) {
        showToast(err.message, { error: true });
        btn.disabled = false;
      }
    });

    $("#ta-transfer").addEventListener("click", () => openTransferPushSheet(task.slug, false));
    $("#ta-status").addEventListener("click", () => openStatusSheet(task));
    $("#ta-archive").addEventListener("click", () => openArchiveConfirmSheet(task));
  }

  function openArchiveConfirmSheet(task) {
    openSheet(
      `Archive / Remove ${task.slug}`,
      `<p style="margin:0;color:var(--text-muted);font-size:14px;">
        Archive frees RAM and the worktree slot while preserving the git branch, WIP, and chat for later resume.
      </p>
      <div class="action-stack">
        <button class="btn btn-success btn-full" id="rm-archive" type="button">Archive (resumable)</button>
        <button class="btn btn-warn btn-full" id="rm-force" type="button">Force-archive (save WIP)</button>
        <button class="btn btn-danger btn-full" id="rm-purge" type="button">Purge permanently</button>
        <button class="btn btn-ghost btn-full" id="rm-cancel" type="button">Cancel</button>
      </div>`
    );

    const run = async (opts) => {
      const closingTerm = appState.term.open && appState.term.slug === task.slug;
      if (closingTerm) {
        dismissTerminal();
      } else {
        dismissSheet();
      }
      try {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(task.slug)}/archive`, {
          method: "POST",
          body: opts,
        });
        showToast(res.message);
      } catch (err) {
        showToast(err.message, { error: true });
      }
    };

    $("#rm-archive").addEventListener("click", () => run({ force: false, purge: false }));
    $("#rm-force").addEventListener("click", () => run({ force: true, purge: false }));
    $("#rm-purge").addEventListener("click", () => run({ force: true, purge: true }));
    $("#rm-cancel").addEventListener("click", dismissSheet);
  }

  function openTransferPushSheet(slug, isArchived) {
    const cfg = appState.data?.config || {};
    const peers = cfg.peers || [];
    const agents = cfg.agents || ["claude", "codex", "agy"];
    let selectedPeer = peers[0]?.name || "";
    let selectedAgent = "";

    openSheet(
      `Transfer ${slug} → Peer`,
      `<form id="tx-push-form" class="action-stack" style="gap:12px;">
        ${
          peers.length
            ? `<div class="field-group">
                <div class="field-label">Known Peers</div>
                <div class="chip-row" id="tx-peer-chips">
                  ${peers
                    .map(
                      (p) =>
                        `<button type="button" class="choice-chip ${p.name === selectedPeer ? "selected" : ""}" data-peer="${escapeHtml(p.name)}">${escapeHtml(p.name)}</button>`
                    )
                    .join("")}
                </div>
              </div>`
            : ""
        }
        <div class="field-group">
          <label class="field-label" for="tx-peer-input">Destination peer / SSH host</label>
          <input id="tx-peer-input" class="field-input" value="${escapeHtml(selectedPeer)}" placeholder="e.g. dev-box or workstation" required>
        </div>
        <div class="field-group">
          <div class="field-label">Switch agent on destination (optional)</div>
          <div class="chip-row" id="tx-agent-chips">
            <button type="button" class="choice-chip selected" data-agent="">Keep same</button>
            ${agents
              .map(
                (a) =>
                  `<button type="button" class="choice-chip" data-agent="${escapeHtml(a)}">${escapeHtml(a)}</button>`
              )
              .join("")}
          </div>
        </div>
        <label class="toggle-row">
          <span>Force-stop if agent is mid-turn</span>
          <input type="checkbox" id="tx-force-stop">
        </label>
        <label class="toggle-row">
          <span>Force-replace existing destination archive/branch</span>
          <input type="checkbox" id="tx-force-replace">
        </label>
        <button class="btn btn-primary btn-full" type="submit">Transfer Task</button>
      </form>`
    );

    $("#tx-peer-chips")?.addEventListener("click", (e) => {
      const chip = e.target.closest("[data-peer]");
      if (!chip) return;
      selectedPeer = chip.dataset.peer;
      $("#tx-peer-input").value = selectedPeer;
      $$("#tx-peer-chips .choice-chip").forEach((c) => c.classList.toggle("selected", c === chip));
    });
    $("#tx-agent-chips").addEventListener("click", (e) => {
      const chip = e.target.closest("[data-agent]");
      if (!chip) return;
      selectedAgent = chip.dataset.agent;
      $$("#tx-agent-chips .choice-chip").forEach((c) => c.classList.toggle("selected", c === chip));
    });
    $("#tx-push-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const peer = $("#tx-peer-input").value.trim();
      const forceStop = $("#tx-force-stop").checked;
      const forceReplace = $("#tx-force-replace").checked;
      const base = isArchived ? "/api/archive" : "/api/tasks";
      dismissSheet();
      try {
        const res = await apiFetch(`${base}/${encodeURIComponent(slug)}/transfer`, {
          method: "POST",
          body: {
            peer,
            agent: selectedAgent || null,
            force_stop: forceStop,
            force_replace: forceReplace,
          },
        });
        showToast(res.message);
      } catch (err) {
        showToast(err.message, { error: true });
      }
    });
  }

  function openTransferPullSheet() {
    const cfg = appState.data?.config || {};
    const peers = cfg.peers || [];
    let selectedPeer = peers[0]?.name || "";

    openSheet(
      "Pull Task ← Peer",
      `<div class="action-stack" style="gap:12px;">
        ${
          peers.length
            ? `<div class="field-group">
                <div class="field-label">Known Peers</div>
                <div class="chip-row" id="pull-peer-chips">
                  ${peers
                    .map(
                      (p) =>
                        `<button type="button" class="choice-chip ${p.name === selectedPeer ? "selected" : ""}" data-peer="${escapeHtml(p.name)}">${escapeHtml(p.name)}</button>`
                    )
                    .join("")}
                </div>
              </div>`
            : ""
        }
        <div class="search-bar" style="margin-bottom:0;">
          <input id="pull-peer-input" class="search-input" value="${escapeHtml(selectedPeer)}" placeholder="Source peer / SSH host">
          <button class="btn btn-primary btn-sm" id="pull-load-btn" type="button">List</button>
        </div>
        <div id="pull-list" class="card-list"></div>
      </div>`
    );

    const loadPeer = async () => {
      const peer = $("#pull-peer-input").value.trim();
      if (!peer) return;
      const listEl = $("#pull-list");
      listEl.innerHTML = `<div class="empty-state"><p>Fetching tasks from ${escapeHtml(peer)}…</p></div>`;
      try {
        const res = await apiFetch(`/api/transfer/peers/${encodeURIComponent(peer)}/tasks`);
        const active = res.active || [];
        const archived = res.archived || [];
        if (!active.length && !archived.length) {
          listEl.innerHTML = `<div class="empty-state"><p>No tasks found on ${escapeHtml(peer)}.</p></div>`;
          return;
        }
        const renderRow = (item, kind) => `<article class="card">
          <div class="card-top">
            <span class="card-slug">${escapeHtml(item.slug)}</span>
            <span class="meta-tag">${escapeHtml(kind === "archived" ? "archived" : item.status || "active")}</span>
          </div>
          <div class="card-meta">
            <span class="meta-tag">${escapeHtml(item.repo || "")}</span>
            <span class="meta-tag">${escapeHtml(item.agent || "")}</span>
          </div>
          <div class="card-summary">${escapeHtml(item.message || item.prompt || "")}</div>
          <div class="card-actions">
            <button class="btn btn-primary btn-sm" data-do-pull="${escapeHtml(item.slug)}" data-do-pull-peer="${escapeHtml(peer)}" type="button">Pull Here</button>
          </div>
        </article>`;
        listEl.innerHTML = [
          ...active.map((i) => renderRow(i, "active")),
          ...archived.map((i) => renderRow(i, "archived")),
        ].join("");
      } catch (err) {
        listEl.innerHTML = `<div class="empty-state"><p>${escapeHtml(err.message)}</p></div>`;
      }
    };

    $("#pull-peer-chips")?.addEventListener("click", (e) => {
      const chip = e.target.closest("[data-peer]");
      if (!chip) return;
      selectedPeer = chip.dataset.peer;
      $("#pull-peer-input").value = selectedPeer;
      $$("#pull-peer-chips .choice-chip").forEach((c) => c.classList.toggle("selected", c === chip));
      loadPeer();
    });
    $("#pull-load-btn").addEventListener("click", loadPeer);
    $("#pull-list").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-do-pull]");
      if (!btn) return;
      const slug = btn.dataset.doPull;
      const peer = btn.dataset.doPullPeer;
      dismissSheet();
      try {
        const res = await apiFetch("/api/transfer/pull", {
          method: "POST",
          body: { peer, slug },
        });
        showToast(res.message);
      } catch (err) {
        showToast(err.message, { error: true });
      }
    });
    if (selectedPeer) loadPeer();
  }

  function openStatusSheet(task) {
    const statuses = appState.data?.config?.valid_statuses || [
      "running", "monitoring", "needs_input", "ready_for_visual",
      "ready_for_review", "blocked", "done", "stopped",
    ];
    let selected = task.status;
    openSheet(
      `Update Status — ${task.slug}`,
      `<form id="st-form" class="action-stack">
        <div class="chip-row" id="st-chips">
          ${statuses
            .map(
              (s) =>
                `<button type="button" class="choice-chip ${s === selected ? "selected" : ""}" data-st="${escapeHtml(s)}">${escapeHtml(s)}</button>`
            )
            .join("")}
        </div>
        <div class="field-group">
          <label class="field-label" for="st-msg">Message (optional)</label>
          <input id="st-msg" class="field-input" value="${escapeHtml(task.message || "")}">
        </div>
        <button class="btn btn-primary btn-full" type="submit">Save Status</button>
      </form>`
    );
    $("#st-chips").addEventListener("click", (e) => {
      const chip = e.target.closest("[data-st]");
      if (!chip) return;
      selected = chip.dataset.st;
      $$("#st-chips .choice-chip").forEach((c) => c.classList.toggle("selected", c === chip));
    });
    $("#st-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await apiFetch(`/api/tasks/${encodeURIComponent(task.slug)}/status`, {
          method: "POST",
          body: { status: selected, message: $("#st-msg").value },
        });
        dismissSheet();
      } catch (err) {
        showToast(err.message, { error: true });
      }
    });
  }

  async function openMonitorLogsSheet(name) {
    openSheet(`Logs — ${name}`, `<div class="log-box" id="mon-log-box">Loading logs…</div>`);
    try {
      const res = await apiFetch(`/api/monitors/${encodeURIComponent(name)}/logs?lines=60`);
      const box = $("#mon-log-box");
      if (box) {
        box.textContent = res.logs || "(no logs yet)";
        box.scrollTop = box.scrollHeight;
      }
    } catch (err) {
      showToast(err.message, { error: true });
      dismissSheet();
    }
  }

  async function openJobSheet(jobId) {
    appState.activeJobSheetId = jobId;
    openSheet(
      "Run Output",
      `<div id="job-meta" class="card-meta" style="margin-top:0;"></div>
      <div class="log-box" id="job-log-box">Starting…</div>
      <div class="action-stack" id="job-actions"></div>`
    );
    await refreshActiveJobSheet();
  }

  async function refreshActiveJobSheet() {
    const jobId = appState.activeJobSheetId;
    if (!jobId) return;
    try {
      const res = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
      const j = res.job;
      if (!j || appState.activeJobSheetId !== jobId) return;
      $("#sheet-title").textContent = j.title;
      const meta = $("#job-meta");
      if (meta) {
        meta.innerHTML = `<span class="status-pill status-${escapeHtml(j.status)}">${escapeHtml(j.status)}</span>` +
          (j.exit_code !== null ? `<span class="meta-tag">exit ${j.exit_code}</span>` : "");
      }
      const box = $("#job-log-box");
      if (box) {
        const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
        box.textContent = j.output || "(waiting for output…)";
        if (atBottom) box.scrollTop = box.scrollHeight;
      }
      const act = $("#job-actions");
      if (act) {
        act.innerHTML = j.status === "running"
          ? `<button class="btn btn-danger btn-full" id="job-cancel-btn" type="button">Cancel Run</button>`
          : "";
        $("#job-cancel-btn")?.addEventListener("click", async () => {
          await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, { method: "POST", body: {} });
        });
      }
    } catch {
      // ignore transient errors while polling
    }
  }

  // --- Live Terminal ---

  function applyTerminalPrefs() {
    const vp = $("#term-viewport");
    const screen = $("#term-screen");
    screen.style.setProperty("--term-font-size", `${appState.term.fontSize}px`);
    screen.classList.toggle("wrap", appState.term.wrap);
    vp.classList.toggle("wrap-mode", appState.term.wrap);
    $("#term-wrap").classList.toggle("active", appState.term.wrap);
    $("#term-fit").classList.toggle("active", appState.term.autoFit);
  }

  function measureTerminalGrid() {
    const vp = $("#term-viewport");
    const screen = $("#term-screen");
    const style = window.getComputedStyle(vp);
    const padX = parseFloat(style.paddingLeft || "10") + parseFloat(style.paddingRight || "10");
    const padY = parseFloat(style.paddingTop || "10") + parseFloat(style.paddingBottom || "18");
    const availW = Math.max(200, vp.clientWidth - padX - 2);
    const availH = Math.max(160, vp.clientHeight - padY);

    const probe = document.createElement("span");
    probe.textContent = "MMMMMMMMMM";
    probe.style.position = "absolute";
    probe.style.visibility = "hidden";
    probe.style.whiteSpace = "pre";
    probe.style.fontFamily = window.getComputedStyle(screen).fontFamily;
    probe.style.fontSize = `${appState.term.fontSize}px`;
    probe.style.lineHeight = "1.38";
    vp.appendChild(probe);
    const rect = probe.getBoundingClientRect();
    vp.removeChild(probe);

    const charW = rect.width > 0 ? rect.width / 10 : appState.term.fontSize * 0.6;
    const lineH = rect.height > 0 ? rect.height : appState.term.fontSize * 1.38;
    const cols = Math.max(36, Math.min(240, Math.floor(availW / charW)));
    const rows = Math.max(16, Math.min(120, Math.floor(availH / lineH)));
    return { cols, rows };
  }

  let fitTimer = null;
  function scheduleTerminalFit({ force = false, silent = true, delay = 140 } = {}) {
    clearTimeout(fitTimer);
    fitTimer = setTimeout(() => {
      fitTerminalToViewport({ force, silent });
    }, delay);
  }

  async function fitTerminalToViewport({ force = false, silent = true } = {}) {
    if (!appState.term.open || !appState.term.session) return;
    if (!force && !appState.term.autoFit) return;
    const session = appState.term.session;
    const { cols, rows } = measureTerminalGrid();
    if (
      !force &&
      appState.term.lastFittedSession === session &&
      appState.term.lastFittedCols === cols
    ) {
      return;
    }
    try {
      const res = await apiFetch("/api/terminal/resize", {
        method: "POST",
        body: { session, cols, rows, only_if_detached: !force },
      });
      if (appState.term.session !== session) return;
      if (res.resized) {
        appState.term.lastFittedSession = session;
        appState.term.lastFittedCols = res.cols || cols;
        if (!silent) {
          showToast(`Fitted pane to ${res.cols || cols}×${res.rows || rows}.`);
        }
      } else if (!silent && res.attached_clients > 0) {
        showToast("Desktop tmux client attached; soft-wrapping locally.");
      }
    } catch {
      // ignore transient resize failures while reviving/connecting
    }
  }

  function updateTerminalHeader(title, status, meta) {
    $("#term-title").textContent = title;
    const pill = $("#term-status");
    if (status) {
      pill.textContent = status;
      pill.className = `status-pill status-${status}`;
      pill.classList.remove("hidden");
    } else {
      pill.classList.add("hidden");
    }
    $("#term-meta").textContent = meta || "";
  }

  function openTerminal(session, slug, title, { pushHistory = true } = {}) {
    closeTerminalStream();
    appState.term.open = true;
    appState.term.session = session;
    appState.term.slug = slug || "";
    appState.term.title = title || slug || session;
    appState.term.stickBottom = true;
    appState.term.alive = true;
    appState.term.lastFittedSession = "";
    appState.term.lastFittedCols = 0;
    appState.term.lastAttachedClients = null;

    applyTerminalPrefs();
    const task = (appState.data?.tasks || []).find((t) => t.slug === slug);
    updateTerminalHeader(
      appState.term.title,
      task?.status || "",
      task ? `${task.repo} · ${task.agent}` : session
    );
    $("#term-actions").classList.toggle("hidden", !slug);
    $("#term-dead-banner").classList.add("hidden");
    $("#term-screen").textContent = "Connecting to tmux session…";

    const overlay = $("#terminal-overlay");
    overlay.classList.remove("hidden");
    overlay.setAttribute("aria-hidden", "false");

    if (pushHistory) {
      const termState = {
        orchardView: "terminal",
        session,
        slug: slug || "",
        title: title || slug || session,
        tab: appState.tab,
      };
      const termHash = `#term/${encodeURIComponent(slug || session)}`;
      if (
        history.state?.orchardView === "terminal" ||
        (history.state?.orchardView === "sheet" && !history.state.underTerm)
      ) {
        history.replaceState(termState, "", termHash);
      } else {
        history.pushState(termState, "", termHash);
      }
    }

    connectTerminalStream(session);
    if (appState.term.autoFit) {
      requestAnimationFrame(() => fitTerminalToViewport({ force: false, silent: true }));
    }
  }

  function closeTerminalStream() {
    if (appState.term.sse) {
      appState.term.sse.close();
      appState.term.sse = null;
    }
  }

  function closeTerminal() {
    clearTimeout(fitTimer);
    closeTerminalStream();
    appState.term.open = false;
    appState.term.session = "";
    appState.term.slug = "";
    appState.term.lastFittedSession = "";
    appState.term.lastFittedCols = 0;
    appState.term.lastAttachedClients = null;
    const overlay = $("#terminal-overlay");
    overlay.style.height = "";
    overlay.classList.add("hidden");
    overlay.setAttribute("aria-hidden", "true");
  }

  function dismissTerminal() {
    if (history.state?.orchardView === "terminal") {
      history.back();
    } else if (history.state?.orchardView === "sheet" && history.state.underTerm) {
      history.go(-2);
    } else {
      closeSheet();
      closeTerminal();
    }
  }

  function connectTerminalStream(session) {
    closeTerminalStream();
    const url = `/api/terminal/stream?session=${encodeURIComponent(session)}&lines=350`;
    const es = new EventSource(url);
    appState.term.sse = es;

    es.addEventListener("frame", (ev) => {
      if (!appState.term.open || appState.term.session !== session) return;
      const frame = JSON.parse(ev.data);
      renderTerminalFrame(frame);
    });

    es.onerror = () => {
      if (!appState.term.open) es.close();
    };
  }

  function renderTerminalFrame(frame) {
    appState.term.alive = Boolean(frame.alive);
    $("#term-dead-banner").classList.toggle("hidden", frame.alive);

    // Clear stale cached fit if another client changed the pane width, and auto-fit
    // once the last desktop tmux client disconnects.
    const prevAttached = appState.term.lastAttachedClients;
    const curAttached = Number(frame.attached_clients || 0);
    if (
      frame.cols &&
      appState.term.lastFittedCols &&
      frame.cols !== appState.term.lastFittedCols
    ) {
      appState.term.lastFittedCols = 0;
    }
    if (
      frame.alive &&
      appState.term.autoFit &&
      curAttached === 0 &&
      prevAttached !== null &&
      prevAttached > 0
    ) {
      scheduleTerminalFit({ force: false, silent: true, delay: 120 });
    }
    appState.term.lastAttachedClients = curAttached;

    if (frame.task) {
      updateTerminalHeader(
        frame.task.slug,
        frame.task.status,
        `${frame.task.repo} · ${frame.task.agent}` +
          (frame.cols ? ` · ${frame.cols}×${frame.rows}` : "") +
          (frame.command ? ` · ${frame.command}` : "")
      );
    } else if (frame.cols) {
      $("#term-meta").textContent =
        `${frame.session} · ${frame.cols}×${frame.rows}` +
        (frame.command ? ` · ${frame.command}` : "");
    }

    const vp = $("#term-viewport");
    const screen = $("#term-screen");
    const wasNearBottom = vp.scrollHeight - vp.scrollTop - vp.clientHeight < 64;

    if (!frame.alive) {
      if (!frame.content) {
        screen.textContent = "(tmux session exited)";
      }
      return;
    }
    screen.innerHTML = renderAnsiToHtml(frame.content || "");
    if (appState.term.stickBottom || wasNearBottom) {
      vp.scrollTop = vp.scrollHeight;
      $("#term-jump-bottom").classList.add("hidden");
    }
  }

  $("#term-viewport").addEventListener("scroll", () => {
    const vp = $("#term-viewport");
    const nearBottom = vp.scrollHeight - vp.scrollTop - vp.clientHeight < 64;
    appState.term.stickBottom = nearBottom;
    $("#term-jump-bottom").classList.toggle("hidden", nearBottom);
  });

  $("#term-jump-bottom").addEventListener("click", () => {
    const vp = $("#term-viewport");
    appState.term.stickBottom = true;
    vp.scrollTop = vp.scrollHeight;
    $("#term-jump-bottom").classList.add("hidden");
  });

  $("#term-back").addEventListener("click", dismissTerminal);

  window.addEventListener("popstate", (e) => {
    const st = e.state;
    if (st?.orchardView === "terminal") {
      if (isSheetOpen()) closeSheet();
      if (!appState.term.open || appState.term.session !== st.session) {
        openTerminal(st.session, st.slug, st.title, { pushHistory: false });
      }
      return;
    }
    if (st?.orchardView === "sheet") {
      // Sheets are transient modals; bounce back off stale forward sheet entries so
      // Forward never leaves an invisible sheet state on the history stack.
      closeSheet();
      if (!st.underTerm && appState.term.open) closeTerminal();
      history.back();
      return;
    }
    if (isSheetOpen()) closeSheet();
    if (appState.term.open) closeTerminal();
    if (st?.tab && VALID_TABS.has(st.tab)) {
      setTab(st.tab, { updateHistory: false });
    }
  });

  $("#term-font-down").addEventListener("click", () => {
    appState.term.fontSize = Math.max(8, appState.term.fontSize - 1);
    localStorage.setItem("orchard_term_font", String(appState.term.fontSize));
    applyTerminalPrefs();
    scheduleTerminalFit({ force: false, silent: true });
  });

  $("#term-font-up").addEventListener("click", () => {
    appState.term.fontSize = Math.min(20, appState.term.fontSize + 1);
    localStorage.setItem("orchard_term_font", String(appState.term.fontSize));
    applyTerminalPrefs();
    scheduleTerminalFit({ force: false, silent: true });
  });

  $("#term-fit").addEventListener("click", () => {
    appState.term.autoFit = !appState.term.autoFit;
    localStorage.setItem("orchard_term_fit", appState.term.autoFit ? "1" : "0");
    applyTerminalPrefs();
    if (appState.term.autoFit) {
      fitTerminalToViewport({ force: true, silent: false });
    } else {
      showToast("Auto-fit width paused.");
    }
  });

  $("#term-wrap").addEventListener("click", () => {
    appState.term.wrap = !appState.term.wrap;
    localStorage.setItem("orchard_term_wrap", appState.term.wrap ? "1" : "0");
    applyTerminalPrefs();
  });

  window.addEventListener("resize", () => {
    if (appState.term.open && appState.term.autoFit) {
      scheduleTerminalFit({ force: false, silent: true, delay: 220 });
    }
  });

  $("#term-actions").addEventListener("click", () => {
    if (appState.term.slug) openTaskActionsSheet(appState.term.slug);
  });

  $("#term-revive-btn").addEventListener("click", async () => {
    if (!appState.term.slug) return;
    await reviveCurrentTerminal(appState.term.slug);
  });

  $("#quick-keys").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-key]");
    if (!btn || !appState.term.session) return;
    try {
      await apiFetch("/api/terminal/send", {
        method: "POST",
        body: { session: appState.term.session, keys: [btn.dataset.key] },
      });
    } catch (err) {
      showToast(err.message, { error: true });
    }
  });

  const termInput = $("#term-input");
  function autoGrowComposer() {
    termInput.style.height = "auto";
    termInput.style.height = `${Math.min(130, Math.max(38, termInput.scrollHeight))}px`;
  }
  termInput.addEventListener("input", autoGrowComposer);

  // Desktop convenience: Enter sends, Shift+Enter inserts newline. On touch devices, keep Enter as newline / use Send button.
  const isCoarsePointer = window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
  termInput.addEventListener("keydown", (e) => {
    if (!isCoarsePointer && e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submitComposer({ enter: true });
    }
  });

  async function submitComposer({ enter }) {
    const session = appState.term.session;
    if (!session) return;
    const text = termInput.value;
    if (!text && !enter) return;
    termInput.value = "";
    autoGrowComposer();
    try {
      await apiFetch("/api/terminal/send", {
        method: "POST",
        body: { session, text, enter },
      });
      appState.term.stickBottom = true;
    } catch (err) {
      if (text && !termInput.value && appState.term.session === session) {
        termInput.value = text;
        autoGrowComposer();
      }
      showToast(err.message, { error: true });
    }
  }

  $("#term-composer").addEventListener("submit", (e) => {
    e.preventDefault();
    submitComposer({ enter: true });
  });

  $("#term-paste-only").addEventListener("click", () => submitComposer({ enter: false }));

  $("#term-attach-img").addEventListener("click", () => $("#term-file-input").click());
  $("#term-file-input").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file || !appState.term.session) return;
    try {
      const res = await uploadImageFile(file, {
        prefix: appState.term.slug || "mobile",
        session: appState.term.session,
      });
      showToast(`Pasted screenshot: ${res.path.split("/").pop()}`);
    } catch (err) {
      showToast(err.message, { error: true });
    } finally {
      e.target.value = "";
    }
  });

  // Keep full-screen terminal fitted cleanly above mobile virtual keyboard
  if (window.visualViewport) {
    const syncViewportHeight = () => {
      const overlay = $("#terminal-overlay");
      if (!overlay.classList.contains("hidden")) {
        overlay.style.height = `${window.visualViewport.height}px`;
      }
    };
    window.visualViewport.addEventListener("resize", syncViewportHeight);
  }

  // --- Action Dispatch ---

  async function reviveCurrentTerminal(slug) {
    try {
      const res = await apiFetch(`/api/tasks/${encodeURIComponent(slug)}/attach`, {
        method: "POST",
        body: {},
      });
      if (res.revived) showToast(`Revived ${res.slug}.`);
      openTerminal(res.session, res.slug, res.slug, { pushHistory: false });
    } catch (err) {
      showToast(err.message, { error: true });
    }
  }

  async function attachTaskBySlug(slug) {
    try {
      const res = await apiFetch(`/api/tasks/${encodeURIComponent(slug)}/attach`, {
        method: "POST",
        body: {},
      });
      if (res.revived) showToast(`Revived ${res.slug}.`);
      openTerminal(res.session, res.slug, res.slug);
    } catch (err) {
      if (history.state?.orchardView === "sheet" && !isSheetOpen()) {
        history.back();
      }
      showToast(err.message, { error: true });
    }
  }

  // Global event delegation
  document.addEventListener("click", async (e) => {
    const target = e.target;

    if (target.closest("[data-jump-monitors]")) {
      setTab("monitors");
      return;
    }
    if (target.closest("[data-reset-filter]")) {
      appState.inboxFilter = "all";
      $("#filter-all").classList.add("active");
      $("#filter-attn").classList.remove("active");
      renderAll();
      return;
    }
    if (target.closest("[data-open-spawn]")) {
      openSpawnSheet();
      return;
    }

    const menuBtn = target.closest("[data-task-menu]");
    if (menuBtn) {
      e.stopPropagation();
      openTaskActionsSheet(menuBtn.dataset.taskMenu);
      return;
    }

    const taskCard = target.closest("[data-task-attach]");
    if (taskCard) {
      await attachTaskBySlug(taskCard.dataset.taskAttach);
      return;
    }

    const archResume = target.closest("[data-arch-resume]");
    if (archResume) {
      const slug = archResume.dataset.archResume;
      archResume.disabled = true;
      archResume.textContent = "Resuming…";
      try {
        const res = await apiFetch(`/api/archive/${encodeURIComponent(slug)}/resume`, {
          method: "POST",
          body: {},
        });
        showToast(res.message);
        setTab("inbox");
        if (res.session) openTerminal(res.session, res.slug, res.slug);
      } catch (err) {
        showToast(err.message, { error: true });
        archResume.disabled = false;
        archResume.textContent = "Resume";
      }
      return;
    }

    const archTransfer = target.closest("[data-arch-transfer]");
    if (archTransfer) {
      openTransferPushSheet(archTransfer.dataset.archTransfer, true);
      return;
    }

    const archPurge = target.closest("[data-arch-purge]");
    if (archPurge) {
      const slug = archPurge.dataset.archPurge;
      openSheet(
        `Purge Archived Task`,
        `<p style="margin:0;color:var(--text-muted);font-size:14px;">
          Permanently delete <strong>${escapeHtml(slug)}</strong>, its saved WIP ref, and its git branch? This cannot be undone.
        </p>
        <div class="action-stack">
          <button class="btn btn-danger btn-full" id="confirm-arch-purge" type="button">Purge Permanently</button>
          <button class="btn btn-ghost btn-full" id="cancel-arch-purge" type="button">Cancel</button>
        </div>`
      );
      $("#confirm-arch-purge").addEventListener("click", async () => {
        dismissSheet();
        try {
          const res = await apiFetch(`/api/archive/${encodeURIComponent(slug)}/purge`, {
            method: "POST",
            body: {},
          });
          showToast(res.message);
        } catch (err) {
          showToast(err.message, { error: true });
        }
      });
      $("#cancel-arch-purge").addEventListener("click", dismissSheet);
      return;
    }

    const monRun = target.closest("[data-mon-run]");
    if (monRun) {
      try {
        const res = await apiFetch(
          `/api/monitors/${encodeURIComponent(monRun.dataset.monRun)}/run`,
          { method: "POST", body: {} }
        );
        showToast(res.message);
      } catch (err) {
        showToast(err.message, { error: true });
      }
      return;
    }

    const monMode = target.closest("[data-mon-mode]");
    if (monMode) {
      try {
        const res = await apiFetch(
          `/api/monitors/${encodeURIComponent(monMode.dataset.monMode)}/mode`,
          { method: "POST", body: {} }
        );
        showToast(res.message);
      } catch (err) {
        showToast(err.message, { error: true });
      }
      return;
    }

    const monPause = target.closest("[data-mon-pause]");
    if (monPause) {
      try {
        const res = await apiFetch(
          `/api/monitors/${encodeURIComponent(monPause.dataset.monPause)}/pause`,
          { method: "POST", body: {} }
        );
        showToast(res.message);
      } catch (err) {
        showToast(err.message, { error: true });
      }
      return;
    }

    const monReset = target.closest("[data-mon-reset]");
    if (monReset) {
      try {
        const res = await apiFetch(
          `/api/monitors/${encodeURIComponent(monReset.dataset.monReset)}/reset`,
          { method: "POST", body: {} }
        );
        showToast(res.message);
      } catch (err) {
        showToast(err.message, { error: true });
      }
      return;
    }

    const monLogs = target.closest("[data-mon-logs]");
    if (monLogs) {
      await openMonitorLogsSheet(monLogs.dataset.monLogs);
      return;
    }

    const monAttach = target.closest("[data-mon-attach]");
    if (monAttach) {
      const name = monAttach.dataset.monAttach;
      try {
        const res = await apiFetch(`/api/monitors/${encodeURIComponent(name)}/attach`, {
          method: "POST",
          body: {},
        });
        openTerminal(res.session, "", `monitor: ${res.label || name}`);
      } catch (err) {
        showToast(err.message, { error: true });
      }
      return;
    }

    const poolRel = target.closest("[data-pool-release]");
    if (poolRel) {
      const slot = poolRel.dataset.poolRelease;
      openSheet(
        `Force Release ${slot}`,
        `<p style="margin:0;color:var(--text-muted);font-size:14px;">
          Force-release slot <strong>${escapeHtml(slot)}</strong> immediately?
        </p>
        <div class="action-stack">
          <button class="btn btn-danger btn-full" id="confirm-rel" type="button">Force Release</button>
          <button class="btn btn-ghost btn-full" id="cancel-rel" type="button">Cancel</button>
        </div>`
      );
      $("#confirm-rel").addEventListener("click", async () => {
        dismissSheet();
        try {
          const res = await apiFetch(`/api/pools/${encodeURIComponent(slot)}/release`, {
            method: "POST",
            body: {},
          });
          showToast(res.message);
        } catch (err) {
          showToast(err.message, { error: true });
        }
      });
      $("#cancel-rel").addEventListener("click", dismissSheet);
      return;
    }

    const jobCard = target.closest("[data-job-open]");
    if (jobCard) {
      await openJobSheet(jobCard.dataset.jobOpen);
      return;
    }
  });

  // Topbar & filter buttons
  $("#btn-spawn").addEventListener("click", openSpawnSheet);

  $("#filter-all").addEventListener("click", () => {
    appState.inboxFilter = "all";
    $("#filter-all").classList.add("active");
    $("#filter-attn").classList.remove("active");
    renderAll();
  });

  $("#filter-attn").addEventListener("click", () => {
    appState.inboxFilter = "attention";
    $("#filter-attn").classList.add("active");
    $("#filter-all").classList.remove("active");
    renderAll();
  });

  const runReap = async () => {
    try {
      const res = await apiFetch("/api/reap", { method: "POST", body: {} });
      showToast(res.message);
    } catch (err) {
      showToast(err.message, { error: true });
    }
  };
  $("#btn-reap").addEventListener("click", runReap);
  $("#btn-reap-quick").addEventListener("click", runReap);
  $("#btn-pull-peer").addEventListener("click", openTransferPullSheet);

  $("#archive-search").addEventListener("input", (e) => {
    appState.archiveQuery = e.target.value;
    renderArchive(appState.data?.archived || []);
  });
  $("#archive-search-clear").addEventListener("click", () => {
    appState.archiveQuery = "";
    $("#archive-search").value = "";
    renderArchive(appState.data?.archived || []);
  });

  // Escape key closes sheet / terminal on desktop keyboards
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (isSheetOpen()) {
      dismissSheet();
    }
  });

  // --- Live State SSE Connection ---

  function setConnState(state) {
    const dot = $("#conn-dot");
    dot.classList.remove("live", "offline");
    if (state === "live") dot.classList.add("live");
    else if (state === "offline") dot.classList.add("offline");
  }

  function applyStatePayload(payload) {
    appState.data = payload;
    if (payload.toast_seq && payload.toast_seq > appState.lastToastSeq) {
      if (payload.toast) {
        showToast(payload.toast);
      }
      appState.lastToastSeq = payload.toast_seq;
    }
    renderAll();
  }

  function connectStateStream() {
    if (appState.sse) {
      appState.sse.close();
      appState.sse = null;
    }
    const es = new EventSource("/api/events");
    appState.sse = es;

    es.onopen = () => setConnState("live");
    es.addEventListener("state", (ev) => {
      setConnState("live");
      try {
        applyStatePayload(JSON.parse(ev.data));
      } catch {
        // ignore malformed frame
      }
    });
    es.onerror = () => {
      setConnState("offline");
    };
  }

  async function bootstrap() {
    try {
      const health = await fetch("/api/health", { credentials: "same-origin" }).then((r) => r.json());
      if (health.auth_required && !health.authenticated) {
        showAuthOverlay();
        return;
      }
      const initial = await apiFetch("/api/state");
      appState.lastToastSeq = initial.toast_seq || 0;
      applyStatePayload(initial);
      connectStateStream();

      const rawHash = location.hash.replace(/^#/, "");
      if (rawHash.startsWith("term/")) {
        const targetSlug = decodeURIComponent(rawHash.slice(5));
        history.replaceState({ orchardView: "tab", tab: "inbox" }, "", "#inbox");
        const matched = (initial.tasks || []).find(
          (t) => t.slug === targetSlug || t.tmux_session === targetSlug
        );
        if (matched) {
          attachTaskBySlug(matched.slug);
        }
      } else if (VALID_TABS.has(rawHash)) {
        setTab(rawHash, { updateHistory: false });
        history.replaceState({ orchardView: "tab", tab: rawHash }, "", `#${rawHash}`);
      } else {
        history.replaceState({ orchardView: "tab", tab: appState.tab }, "", `#${appState.tab}`);
      }
    } catch (err) {
      setConnState("offline");
      showToast(err.message || "Failed to connect to orchard", { error: true });
    }
  }

  bootstrap();
})();
