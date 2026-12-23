"use strict";

(() => {
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const pageNames = { overview: "总览", codex: "Codex / Codex App", "codex-cli": "Codex / Codex CLI", antigravity: "Antigravity / App", "antigravity-cli": "Antigravity / CLI", claude: "Claude CLI", dsh: "DeepSeek Harness", subagents: "Subagent 调度", checkin: "公益签到 / 站点管理", "checkin-auto": "公益签到 / 自动签到", usage: "调用明细", "model-checks": "模型检测", settings: "设置与恢复" };
  const clientLabels = { codex: "Codex", antigravity: "Antigravity", claude: "Claude CLI", dsh: "DeepSeek Harness" };
  const providerProtocols = {
    codex: [["openai", "OpenAI Responses API"]],
    antigravity: [["openai", "OpenAI Chat Completions"], ["gemini", "Gemini 原生 API"]],
    claude: [["anthropic", "Anthropic Messages"], ["openai", "OpenAI Chat Completions"]],
    dsh: [["openai", "OpenAI Chat Completions"], ["responses", "OpenAI Responses API"], ["anthropic", "Anthropic Messages"]],
  };
  const state = { providers: [], codex_accounts: [], antigravity_accounts: [], sites: [], events: [], checkins: [], active: {}, settings: {}, codex: {}, codex_cli: {}, antigravity: {}, summary: {} };
  const subagentsState = {
    pool: [], hiddenPool: [], domainPolicies: [], availableSkills: [], runs: [], counts: {}, settings: null, mcp: null,
    researchPipelines: { modules: [], templates: [], pipelines: [], pool_summary: {} },
    selectedPipelineId: "",
    selectedRunId: "", selectedDetail: null, detailLoading: false,
    finishedGroupOpen: false, hiddenPoolOpen: false, listGen: 0, detailReqId: 0, rosterGen: 0,
    deletedIds: new Set(),
    streamAbort: null, streamConnected: false, reconnectTimer: null, tickerTimer: null,
  };
  const pendingLogins = new Map();
  const pendingSiteLogins = new Map();
  const siteBalances = new Map();
  let balanceBatch = null;
  const anyRouterOrigin = "https://anyrouter.top";
  const sitePresets = {
    chatflows: { name: "ChatFlowsAI", origin: "https://ai.chatflowsai.com", auth: "password",
      path: "/api/checkin", status: "/api/checkin/status", page: "/custom/daily-checkin", reset: "12:00" },
    check_in: { name: "轻享 AI", origin: "https://gogo.aiqingxiang.xyz", auth: "password",
      path: "/api/v1/check-in", status: "/api/v1/check-in/status", page: "/check-in", reset: "00:00" },
    wududu: { name: "wududu", origin: "https://wududu.edu.kg", auth: "bearer" },
    anyrouter: { name: "AnyRouter", origin: anyRouterOrigin, auth: "bearer" },
    agentrouter: { name: "AgentRouter", origin: "https://agentrouter.org", auth: "oauth" },
  };
  const anyRouterRequestTimeout = 375000;
  const expandedProviders = new Set();
  const expandedGroups = new Set();
  const providerModelSaves = new Map();
  // These POST endpoints do not change the state returned by /api/state.
  const readOnlyPosts = new Set([
    "/api/network-monitor/probe",
    "/api/providers/models", "/api/model-checks/models", "/api/antigravity/last-request",
    "/api/codex/plan", "/api/codex-cli/plan",
  ]);
  let currentPage = "overview";
  let overviewUsageRequest = 0;
  let refreshing = false;
  let refreshQueued = false;
  let refreshQueuedSilent = true;
  let reconnectTimer = null;
  let reconnectDelay = 0;
  let sessionExpired = false;
  let stateMutationGen = 0;
  let activeModalSeq = 0;
  let renderOpenModelList = null;
  let scheduleDirty = false;
  let networkMonitorDirty = false;
  let networkMonitorRequest = 0;
  let networkMonitorTimer = null;
  let token = "";
  let lastError = "";
  let localCheckinRunning = false;
  let codexRouteSave = null;
  let codexCliRouteSave = null;
  let codexSwitching = false;
  let desktopReady = false;
  let desktopInfo = null;
  let agyLaunchInitialized = false;
  let agyRouteSave = null;
  let nativePathSequence = 0;
  let usagePage = 1;
  let usageThrough = null;
  let usageSnapshotBounds = null;
  let usageResult = null;
  let usageRequest = null;
  let usageDebounce = null;
  const usageFilterNames = { model: "模型", provider: "供应商", source: "来源", status: "状态" };
  const usageSelections = { model: new Map(), provider: new Map(), source: new Map(), status: new Map() };
  const nativePathKinds = new Set(["codex_log", "antigravity_log", "subagent_workspace", "anyrouter_script", "antigravity_executable"]);

  // The bridge is usable only after the host announces that its API is ready.
  window.addEventListener("pywebviewready", async () => {
    if (!window.pywebview?.api || desktopReady) return;
    try {
      const info = await window.pywebview.api.desktop_info();
      if (!info || info.desktop !== true) return;
      desktopInfo = info;
      desktopReady = true;
      document.body.classList.add("is-desktop");
      $$(".native-control").forEach((node) => { node.hidden = false; });
      $("#runtime-footer").textContent = info.close_to_tray ? "关闭窗口后保留托盘运行" : "本地桌面服务";
      if (!info.close_to_tray) {
        $("#desktop-panel .help-button").dataset.help = "当前未启用系统托盘。关闭窗口会退出程序，代理转发、自动签到和宽带重拨也会停止。";
        $("#desktop-close-mode").textContent = "关闭时退出";
      }
      renderSettings();
    } catch (_) {
      toast("桌面功能暂未就绪，仍可手动填写本地路径。", "warning");
    }
  });

  try {
    const fragment = new URLSearchParams(location.hash.slice(1));
    token = fragment.get("token") || sessionStorage.getItem("agent-switch-token") || "";
    if (fragment.has("token")) {
      sessionStorage.setItem("agent-switch-token", token);
      history.replaceState(null, "", location.pathname + location.search);
    }
  } catch (_) {
    token = new URLSearchParams(location.hash.slice(1)).get("token") || "";
    if (token) history.replaceState(null, "", location.pathname + location.search);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function append(parent, ...nodes) {
    nodes.flat().filter(Boolean).forEach((node) => parent.append(node));
    return parent;
  }

  function replace(selector, ...nodes) { $(selector).replaceChildren(...nodes.flat().filter(Boolean)); }
  function arr(value) { return Array.isArray(value) ? value : value && typeof value === "object" ? Object.values(value) : []; }
  function known(value) { return value !== null && value !== undefined && value !== ""; }
  function display(value, fallback = "未知") { return known(value) ? String(value) : fallback; }
  function number(value) { return known(value) && Number.isFinite(Number(value)) ? Number(value).toLocaleString("zh-CN") : "—"; }
  function shortNumber(value) {
    if (!known(value) || !Number.isFinite(Number(value))) return "—";
    const n = Number(value);
    if (n >= 1e9) return (n / 1e9).toLocaleString("en-US", { maximumFractionDigits: 2 }) + "B";
    if (n >= 1e6) return (n / 1e6).toLocaleString("en-US", { maximumFractionDigits: 2 }) + "M";
    if (n >= 1e4) return (n / 1e3).toLocaleString("en-US", { maximumFractionDigits: 1 }) + "K";
    return number(n);
  }
  function money(value, fallback = "未计价") {
    return known(value) && Number.isFinite(Number(value)) ? "$" + Number(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 6 }) : fallback;
  }
  function summaryCost(value) {
    if (!known(value) || !Number.isFinite(Number(value))) return "—";
    if (value >= 10000) return "$" + shortNumber(value);
    if (value > 0 && value < .01) return "<$0.01";
    return "$" + Number(value).toFixed(2);
  }
  function date(value, options) {
    if (!known(value)) return "—";
    let input = value;
    if (typeof value === "number" && value < 1e12) input *= 1000;
    const d = new Date(input);
    return Number.isNaN(d.getTime()) ? String(value) : d.toLocaleString("zh-CN", options || { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  }
  function dayInTimezone(timezone, time = new Date()) {
    try {
      const parts = new Intl.DateTimeFormat("en-CA", { timeZone: timezone === "local" ? undefined : timezone || "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(time);
      const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
      return `${values.year}-${values.month}-${values.day}`;
    } catch (_) { return null; }
  }
  function tag(text, kind = "neutral") { return el("span", "tag " + kind, text); }
  function sourceName(source) { return ({ proxy: "本地转发", subagent: "Subagent 调度", codex_session: "Codex 日志", antigravity_session: "Antigravity 日志" })[source] || display(source); }
  function button(text, action, className = "button") {
    const b = el("button", className, text);
    b.type = "button";
    if (action) b.addEventListener("click", (event) => Promise.resolve(action(event, b)).catch(showError));
    return b;
  }
  function notice(message, kind = "") { return el("div", "notice " + kind, message); }
  function helpButton(text, label = "说明") {
    const control = button("?", null, "help-button");
    control.setAttribute("aria-label", label);
    control.dataset.help = text;
    return control;
  }

  // One tooltip for static headings and dynamically created form fields.
  const helpPopover = $("#help-popover");
  let helpAnchor = null;
  let helpTimer;
  function hideHelp() {
    clearTimeout(helpTimer);
    if (!helpAnchor) return;
    helpAnchor.removeAttribute("aria-describedby");
    helpAnchor = null;
    helpPopover.hidden = true;
    helpPopover.textContent = "";
  }
  function showHelp(control) {
    if (!control.dataset.help) return;
    hideHelp();
    helpAnchor = control;
    // A native dialog makes everything outside of it inert.
    (control.closest("dialog") || document.body).append(helpPopover);
    helpPopover.textContent = control.dataset.help;
    helpPopover.hidden = false;
    control.setAttribute("aria-describedby", helpPopover.id);
    positionHelp();
  }
  function positionHelp() {
    if (!helpAnchor) return;
    const rect = helpAnchor.getBoundingClientRect();
    if (!rect.width || rect.bottom < 0 || rect.top > innerHeight) return hideHelp();
    const { width, height } = helpPopover.getBoundingClientRect();
    const left = Math.max(10, Math.min(rect.left - 12, innerWidth - width - 10));
    const top = rect.bottom + height + 18 <= innerHeight ? rect.bottom + 8 : Math.max(10, rect.top - height - 8);
    helpPopover.style.left = left + "px";
    helpPopover.style.top = top + "px";
  }
  for (const type of ["pointerover", "focusin", "click"]) {
    document.addEventListener(type, event => {
      const control = event.target.closest(".help-button");
      if (control) showHelp(control);
      else if (event.target === helpPopover) clearTimeout(helpTimer);
      else if (type !== "pointerover") hideHelp();
    });
  }
  document.addEventListener("pointerout", event => {
    if (helpAnchor && (event.target === helpAnchor || event.target === helpPopover)) {
      clearTimeout(helpTimer);
      helpTimer = setTimeout(hideHelp, 120);
    }
  });
  document.addEventListener("focusout", event => { if (event.target === helpAnchor) hideHelp(); });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || !helpAnchor) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    hideHelp();
  }, true);
  // A scroll event can arrive after a field has already scrolled into view and gained focus.
  document.addEventListener("scroll", event => {
    if (helpAnchor && event.target !== helpPopover) positionHelp();
  }, true);
  window.addEventListener("resize", hideHelp);
  window.addEventListener("blur", hideHelp);

  function empty(title, subtitle, action, actionText) {
    const box = append(el("div", "empty"), el("strong", "", title));
    if (subtitle) box.append(el("p", "", subtitle));
    if (action) box.append(button(actionText || "开始设置", action));
    return box;
  }
  function detail(label, value) { return append(el("div", "detail-line"), el("span", "", label), el("span", "", display(value))); }
  function kv(entries, className = "key-values") {
    const list = el("dl", className);
    for (const [key, value] of entries) append(list, el("dt", "", key), el("dd", "", display(value)));
    return list;
  }

  function toast(message, kind = "") {
    const node = el("div", "toast " + kind, message);
    $("#toast-region").append(node);
    setTimeout(() => node.remove(), kind === "error" ? 11000 : 6500);
  }
  function showError(error) { toast(error instanceof Error ? error.message : String(error), "error"); }

  async function api(path, body, timeout = 180000) {
    if (!token) throw new Error("缺少本地连接令牌。请使用启动程序打开的工作台地址重新连接。");
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    const mutating = body !== undefined && !readOnlyPosts.has(path);
    if (mutating) ++stateMutationGen;
    try {
      const response = await fetch(path, {
        method: body === undefined ? "GET" : "POST",
        headers: { "X-Agent-Switch-Token": token, ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller.signal,
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
      });
      const type = response.headers.get("content-type") || "";
      const result = type.includes("application/json") ? await response.json() : null;
      if (!response.ok) {
        const expired = response.status === 401 || response.status === 403;
        const message = result?.error || (expired ? "连接令牌无效或已过期，请重新打开启动程序提供的地址。" : `请求失败（HTTP ${response.status}）。`);
        throw Object.assign(new Error(message), { expired, transient: response.status >= 500 || response.status === 408 });
      }
      if (result?.error) throw new Error(result.error);
      return result || {};
    } catch (error) {
      if (error.name === "AbortError") throw Object.assign(new Error("等待操作结果超时。服务器可能仍在处理，请先刷新记录，避免重复提交。"), { transient: true });
      if (error instanceof TypeError) throw Object.assign(new Error("无法连接本地服务。请确认 Agent Switch 仍在运行。"), { transient: true });
      throw error;
    } finally {
      clearTimeout(timer);
      if (mutating) ++stateMutationGen;
    }
  }

  async function busy(target, action, message = "处理中") {
    if (!target || target.disabled) return;
    const original = [...target.childNodes];
    target.disabled = true;
    target.setAttribute("aria-busy", "true");
    target.replaceChildren(el("span", "busy-spinner"), document.createTextNode(message));
    try { return await action(); }
    finally {
      target.replaceChildren(...original);
      target.disabled = false;
      target.removeAttribute("aria-busy");
    }
  }

  function connection(ok, error) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    sessionExpired = !ok && (!token || !!error.expired);
    const indicator = $("#connection");
    indicator.className = "connection " + (ok ? "" : "error");
    $("span", indicator).textContent = ok ? "本地已连接" : sessionExpired ? "会话失效" : "本地连接中断";
    const errorBox = $("#connection-error");
    errorBox.hidden = ok;
    if (ok) {
      reconnectDelay = 0;
      return;
    }
    renderNetworkShortcut();
    errorBox.textContent = error.message;
    if (sessionExpired || !error.transient) return;
    reconnectDelay = Math.min(15, reconnectDelay ? reconnectDelay * 2 : 2);
    errorBox.append(` ${reconnectDelay} 秒后自动重连。`, button("立即重连", () => refresh({ silent: true }), "button compact"));
    // Only retry reading local state. In-flight actions may have already reached the server.
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      if (!document.hidden) refresh({ silent: true });
    }, reconnectDelay * 1000);
  }

  function queueRefresh(silent) {
    refreshQueued = true;
    refreshQueuedSilent &&= silent;
  }

  async function refresh({ silent = false } = {}) {
    if (refreshing) {
      queueRefresh(silent);
      return;
    }
    refreshing = true;
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    const generation = stateMutationGen;
    if (currentPage === "settings") loadNetworkMonitor();
    try {
      const data = await api("/api/state", undefined, 20000);
      if (generation !== stateMutationGen) {
        queueRefresh(silent);
        return;
      }
      Object.assign(state, data);
      appearanceReady = true;
      if (currentPage !== "settings") renderNetworkShortcut(data.network_monitor);
      if (Array.isArray(data.pending_logins)) {
        const activeLoginIds = new Set(data.pending_logins.map((login) => login.id));
        for (const id of pendingLogins.keys()) if (!activeLoginIds.has(id)) pendingLogins.delete(id);
        data.pending_logins.forEach((login) => { if (login.id) pendingLogins.set(login.id, login); });
      }
      if (Array.isArray(data.pending_site_logins)) {
        const activeLoginIds = new Set(data.pending_site_logins.map((login) => login.id));
        for (const id of pendingSiteLogins.keys()) if (!activeLoginIds.has(id)) pendingSiteLogins.delete(id);
        data.pending_site_logins.forEach((login) => { if (login.id) pendingSiteLogins.set(login.id, login); });
      }
      for (const login of [...pendingSiteLogins.values()].filter((item) => !reconnectDelay && item.ready && item.source !== "chrome")) {
        try { await finishSiteLogin(login); }
        catch (error) {
          pendingSiteLogins.delete(login.id);
          toast(error.message || login.message || "此次账号登录未完成。", "warning");
        }
      }
      ["providers", "codex_accounts", "antigravity_accounts", "sites", "events", "checkins"].forEach((key) => { state[key] = arr(state[key]); });
      state.summary ||= {};
      state.settings ||= {};
      state.codex ||= {};
      state.antigravity ||= {};
      state.active ||= {};
      connection(true);
      lastError = "";
      render();
      if (currentPage === "model-checks") modelChecks.refreshRoutes();
      $("#last-update").textContent = "最近同步 " + date(Date.now(), { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
      $("#sidebar-version").textContent = state.version ? "v" + state.version : "本地服务";
      $("#settings-version").textContent = state.version ? "Agent Switch v" + state.version : "";
    } catch (error) {
      connection(false, error);
      if (!silent && error.message !== lastError) showError(error);
      lastError = error.message;
    } finally {
      refreshing = false;
      if (refreshQueued) {
        const queuedSilent = refreshQueuedSilent;
        refreshQueued = false;
        refreshQueuedSilent = true;
        refresh({ silent: queuedSilent });
      }
    }
  }

  // The same registry drives navigation, visibility, overview and MCP settings.
  const clients = [
    { key: "codex", page: "codex", title: "Codex App", logo: "/codex.png", subtitle: "写入 ~/.codex/config.toml", vendor: "openai", glyph: "◎" },
    { key: "codex_cli", page: "codex-cli", title: "Codex CLI", logo: "/codex.png", subtitle: "写入 ~/.codex-cli/config.toml", source: "codex" },
    { key: "antigravity", page: "antigravity", title: "Antigravity App", logo: "/antigravity.svg", subtitle: "写入 ~/.gemini/config/mcp_config.json", vendor: "gemini", glyph: "✦" },
    { key: "antigravity_cli", page: "antigravity-cli", title: "Antigravity CLI", logo: "/antigravity.svg", source: "antigravity", subtitle: "写入独立 CLI 目录下的 config/mcp_config.json",
      command: "agy", official: "Google 登录", help: "在新终端输入 agy 即可使用这里的连接。检测到 agy.exe 后，Agent Switch 自动将独立启动目录加入用户 PATH。CLI 与 App 共用服务商列表和 Google 登录，网关、模型和会话单独保存。" },
    { key: "claude", page: "claude", title: "Claude CLI", command: "claude", official: "官方连接",
      help: "更新 Claude Code 用户配置中的连接和模型，保留权限、Hooks 和其他设置。OpenAI 服务商始终通过 Agent Switch 本地转发。切回官方后可在 Claude Code 内用 /login 登录。项目或系统环境变量可能覆盖用户配置。" },
    { key: "dsh", page: "dsh", title: "DeepSeek Harness", command: "dsh", official: "官方默认",
      help: "安装前即可为 Web 和 Desktop 设置服务商与默认模型。已初始化的 Headless 和 ACP 同步更新。新会话使用新默认值，已有会话可在模型菜单里重新选择。" },
  ];
  const nativeClients = clients.filter(item => item.command);
  const mcpClients = clients.filter(item => item.subtitle);
  const iconPaths = {
    "model-checks": "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM3 12h5l2-5 4 10 2-5h5",
    overview: "M3 3h7v9H3zM14 3h7v5h-7zM3 16h7v5H3zM14 12h7v9h-7z",
    subagents: "M9 2h6v6H9zM2 16h6v6H2zM16 16h6v6h-6zM5 16v-4h14v4M12 8v4",
    usage: "M3 3v18h18M7 15l5-6 4 3 5-7",
    codex_cli: "M4 4h16q2 0 2 2v12q0 2-2 2H4q-2 0-2-2V6q0-2 2-2ZM6 9l3 3-3 3m6 0h5",
    antigravity_cli: "M2 17c5-1 5-12 10-12s5 11 10 12M8 14l2.5 2.5L8 19m5 0h4",
    claude: "M12 2v20M2 12h20M5 5l14 14m0-14L5 19M8 3l8 18M3 8l18 8M16 3L8 21M3 16l18-8",
    dsh: "M2 11c4-5 7-5 11 0 1 1 2 2 3 2-1-4 2-6 5-7l-1 4 3 1c-1 2-3 3-5 3-2 5-7 6-11 3-2-2-3-4-5-6Zm4 0h.2m3 2 3 3",
    checkin: "M3 5h18v16H3zM7 3v4m10-4v4M3 10h18M8 15l3 3 5-5",
    "checkin-auto": "M12 3a9 9 0 1 1-7 3.3M2 3v5h5m5-1v6l3 2",
    settings: "M3 7h5m4 0h9M3 17h9m4 0h5M12 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0M16 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0"
  };
  let appearanceReady = false;
  let appearanceSaving = false;
  const visibleClient = item => state.settings.appearance?.clients?.[item.key] ?? true;
  function menuIcon(key, logo) {
    if (!iconPaths[key]) {
      const img = el("img", "nav-icon product-icon");
      img.src = logo;
      img.alt = "";
      return img;
    }
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("class", "nav-icon menu-icon");
    svg.dataset.icon = key;
    svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS(svg.namespaceURI, "path");
    path.setAttribute("d", iconPaths[key]);
    return append(svg, path);
  }
  function updateNavigation() {
    const pipeline = currentPage === "subagents" && !$("#sa-pipeline-pane").hidden;
    const mcp = currentPage === "subagents" && !$("#sa-mcp-pane").hidden;
    for (const nav of $$("nav [data-page]")) {
      const active = nav.dataset.page === currentPage;
      nav.classList.toggle("active", active);
      if (active) nav.setAttribute("aria-current", "page"); else nav.removeAttribute("aria-current");
    }
    const breadcrumb = $("#breadcrumb-current");
    breadcrumb.textContent = pipeline ? "科研流水线" : mcp ? "客户端接入" : pageNames[currentPage];
    breadcrumb.hidden = $("#title-" + currentPage)?.firstChild?.textContent === breadcrumb.textContent;
    for (const group of $$("nav .nav-group")) {
      $(".nav-trigger", group).classList.toggle("active", !!$(".nav-item.active", group));
    }
  }
  function closeNavMenus() {
    for (const trigger of $$("nav .nav-trigger")) trigger.setAttribute("aria-expanded", "false");
  }
  function initAppearance() {
    function group(key, name) {
      const trigger = button(name + " ﹀", () => {
        const open = trigger.getAttribute("aria-expanded") === "false";
        closeNavMenus();
        trigger.setAttribute("aria-expanded", String(open));
      }, "nav-trigger");
      trigger.setAttribute("aria-expanded", "false");
      const list = el("div", "nav-entries");
      const block = append(el("div", "nav-group"), trigger, el("div", "nav-label", name), list);
      block.id = "nav-" + key;
      $("nav").append(block);
      return list;
    }
    function link(parent, page, title, short, item) {
      const node = button(null, () => navigate(page), "nav-item");
      node.title = title;
      node.dataset.page = page;
      node.setAttribute("aria-label", title);
      if (["codex", "checkin"].includes(page)) node.id = page + "-menu";
      append(node, menuIcon(item?.key || page, item?.logo), el("span", "full-name", title), el("span", "short-name", short || title));
      parent.append(node);
    }
    const nav = $("nav");
    link(nav, "overview", "总览");
    link(nav, "subagents", "Subagent 调度", "调度");
    link(nav, "usage", "调用明细", "调用");
    link(nav, "model-checks", "模型检测", "检测");
    const clientMenu = group("clients", "客户端");
    for (const item of clients) {
      link(clientMenu, item.page, item.title, ({codex: "App", codex_cli: "CLI", antigravity: "AGY", antigravity_cli: "AGY CLI", claude: "Claude", dsh: "DSH"})[item.key], item);
      if (item.command) initNativePage(item);
      const input = el("input");
      input.type = "checkbox";
      input.name = item.key;
      input.addEventListener("change", () => saveAppearance({clients: {
        ...state.settings.appearance?.clients, [item.key]: input.checked,
      }}));
      const info = el("b", "", item.title);
      $("#client-options").append(append(el("label"), menuIcon(item.key, item.logo), info, input));
    }
    const sites = group("sites", "公益签到");
    link(sites, "checkin", "站点管理", "站点");
    link(sites, "checkin-auto", "自动签到", "自动");
    link(nav, "settings", "设置与恢复", "设置");
    for (const choice of $$("[data-choice]")) {
      choice.addEventListener("click", () => saveAppearance({theme: choice.dataset.choice}));
    }
    document.addEventListener("click", event => { if (!event.target.closest("nav .nav-group")) closeNavMenus(); });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape") {
        $("nav .nav-trigger[aria-expanded=true]")?.focus();
        closeNavMenus();
      }
    });
    nav.addEventListener("focusout", event => { if (!event.target.closest(".nav-group")?.contains(event.relatedTarget)) closeNavMenus(); });
    $("#overview-pipeline-link").addEventListener("click", () => navigate("pipeline"));
    $("#manage-appearance").addEventListener("click", () => navigate("settings"));
  }
  function renderAppearance() {
    const theme = state.settings.appearance?.theme;
    document.documentElement.dataset.theme = ["night", "orange"].includes(theme) ? theme : "sky";
    for (const choice of $$("[data-choice]")) {
      choice.setAttribute("aria-pressed", String(choice.dataset.choice === document.documentElement.dataset.theme));
      choice.disabled = !appearanceReady || appearanceSaving;
    }
    for (const item of clients) {
      const shown = visibleClient(item);
      const checkbox = $("#client-options input[name=" + item.key + "]");
      checkbox.checked = shown;
      checkbox.disabled = !appearanceReady || appearanceSaving;
      $("nav [data-page=" + item.page + "]").hidden = !shown;
      if (!shown && currentPage === item.page) navigate("overview");
    }
    $("#nav-clients").hidden = !clients.some(visibleClient);
    updateNavigation();
  }
  async function saveAppearance(change) {
    if (!appearanceReady || appearanceSaving) return;
    const previous = state.settings.appearance;
    const prefs = {theme: "sky", clients: {}, ...previous, ...change};
    appearanceSaving = true;
    const status = $("#appearance-status");
    status.textContent = "保存中…";
    state.settings.appearance = prefs;
    renderAppearance();
    try {
      const saved = await api("/api/settings/save", {appearance: prefs}, 15000);
      state.settings.appearance = saved.appearance;
      status.textContent = "已保存";
    } catch (error) {
      state.settings.appearance = previous;
      status.textContent = "保存失败，已恢复";
      showError(error);
    } finally {
      appearanceSaving = false;
      renderAppearance();
      renderOverview();
      renderCodex();
      renderAgy();
    }
  }
  const modelChecks = window.createModelChecks({ $, el, append, replace, tag, button, date, number, notice,
    api, openModal, modalForm, navigate });

  function navigate(page, checkTarget) {
    const client = clients.find(item => item.page === page);
    if (client && !visibleClient(client)) return false;
    const target = page === "pipeline" ? "pipeline" : "";
    if (target) page = "subagents";
    if (typeof page !== "string" || !Object.hasOwn(pageNames, page)) return false;
    hideHelp();
    closeNavMenus();
    currentPage = page;
    $$(".page").forEach((section) => { section.hidden = section.id !== "page-" + page; });
    if (page === "subagents") selectContentTab($("#sa-" + (target || "monitor") + "-tab"));
    updateNavigation();
    document.title = pageNames[page] + " · Agent Switch";
    if (page === "overview" || page === "usage") {
      $("#" + page + "-stats").before($("#usage-time-controls"));
    }
    if (page === "overview") renderOverviewUsage(true);
    if (page === "settings") {
      loadBackups().catch(showError);
      loadNetworkMonitor();
    }
    if (page === "usage") renderUsage();
    if (page === "model-checks") modelChecks.open(checkTarget);
    else modelChecks.leave();
    if (page === "subagents") {
      loadSubagents().catch(showError);
      connectSubagentStream();
      startSubagentTicker();
    } else {
      disconnectSubagentStream();
      stopSubagentTicker();
    }
    $(".main-shell").scrollTo({ top: 0 });
    $("#main").scrollTo({ top: 0 });
    window.scrollTo({ top: 0 });
    return true;
  }

  Object.defineProperty(window, "AgentSwitchDesktop", {
    value: Object.freeze({ navigate: (page) => navigate(page) }),
    writable: false,
    configurable: false,
  });

  async function chooseNativePath(input, kind) {
    if (!desktopReady || !window.pywebview?.api || !nativePathKinds.has(kind)) return false;
    const selected = await window.pywebview.api.choose_path(kind);
    if (selected === null || selected === "") return false;
    if (typeof selected !== "string") throw new Error("文件选择器没有返回有效路径。");
    input.value = selected;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
    return true;
  }

  function renderStats(selector, summary = state.summary) {
    const rows = [
      ["已记录调用", summary.requests, "次", "成功 " + number(summary.successes) + " · 失败 " + number(summary.errors), "↗"],
      ["已知输入 Token", summary.input_tokens, "", "其中缓存读取 " + number(summary.cached_input_tokens), "⇥"],
      ["已知输出 Token", summary.output_tokens, "", "已知推理 Token " + number(summary.reasoning_tokens), "⇤"],
      ["估算费用", summary.estimated_cost_usd, "USD", number(summary.unpriced_requests) + " 次调用未计价", "$"],
    ];
    replace(selector, rows.map(([label, value, unit, note, icon], i) => {
      const card = el("div", "stat");
      const unpriced = i === 3 && summary.requests > 0 && summary.unpriced_requests === summary.requests;
      const main = el("div", "stat-value", unpriced ? "未计价" : i === 3 ? summaryCost(value) : shortNumber(value));
      const exact = !unpriced && known(value) ? (i === 3 ? money(value) : number(value)) : "";
      card.title = [exact, note].filter(Boolean).join(" · ");
      if (i === 3 && !unpriced && summary.unpriced_requests > 0) label = "估算费用（部分）";
      if (unit && !unpriced) main.append(el("span", "stat-unit", unit));
      const breakdown = i === 0 && selector === "#overview-stats" && known(summary.successes) ? el("span", "stat-note", note) : null;
      return append(card, append(el("div", "stat-label"), document.createTextNode(label), el("span", "stat-icon", icon)), main, breakdown);
    }));
  }

  function activeId(client) {
    if (client === "antigravity") return state.antigravity.desktop?.gateway?.provider_id || "";
    if (nativeClients.some(item => item.key === client)) return state[client]?.provider_id || "";
    const active = client === "codex" && Object.hasOwn(state.codex, "active")
      ? state.codex.active
      : client === "codex_cli" && Object.hasOwn(state.codex_cli || {}, "active")
        ? state.codex_cli.active
        : state.active?.[client];
    return typeof active === "string" ? active : active?.id || active?.account_id || active?.provider_id || "";
  }

  function codexConnection(status) {
    if (status.connection === "official") {
      return status.auth_mode === "official" ? "官方账号" : status.auth_mode === "api" ? "OpenAI API 密钥" : "未配置登录";
    }
    return ({ direct: "直连服务商", proxy: "本地代理", aggregation: "模型聚合" })[status.connection] ||
      ({ official: "官方账号", api: "API 服务商" })[status.auth_mode] || "未识别";
  }

  function providersFor(client) {
    return state.providers.filter((provider) => provider.client === client &&
      providerProtocols[client]?.some(([protocol]) => protocol === provider.protocol));
  }

  const listCollator = new Intl.Collator("zh-CN-u-co-pinyin", { numeric: true, sensitivity: "base" });
  function modelFamily(model) {
    const id = String(model || "").toLowerCase().split("/").pop();
    if (/^(?:gpt|codex|o\d)/.test(id)) return "GPT";
    const known = /^(gemini|claude|deepseek|qwen|glm|kimi|grok|mistral|llama|doubao|minimax)/.exec(id);
    return known ? known[1][0].toUpperCase() + known[1].slice(1) : id.split(/[-_:]/)[0] || "";
  }

  function siteFamilies(site) {
    const host = raw => { try { return new URL(raw).hostname; } catch { return ""; } };
    const domain = host(site.base_url);
    const families = state.providers.filter(p => domain && host(p.base_url) === domain)
      .flatMap(p => [p.model, ...arr(p.extra_models)]).map(modelFamily).filter(Boolean);
    return [...new Set(families)].sort(listCollator.compare).join(" / ");
  }

  // Sort a copy for display. Pool priority and the order of candidates are independent.
  function sortedList(rows, scope) {
    const mode = state.settings.list_sort?.[scope] || "default";
    const select = $("#sort-" + scope);
    if (!select.disabled) select.value = mode;
    if (mode === "default") return rows;
    const key = row => mode === "adapter" ? siteMethodLabel(row)
      : mode === "model" ? (scope === "sites" ? siteFamilies(row) : modelFamily(row.model)) : "";
    const keys = new Map(rows.map(row => [row, key(row)]));
    return [...rows].sort((a, b) => {
      const x = keys.get(a), y = keys.get(b);
      return Number(!x) - Number(!y) || listCollator.compare(x, y)
        || (mode === "name_desc" ? -1 : 1) * listCollator.compare(a.name, b.name);
    });
  }

  function addSortMenu(scope, label, anchor, redraw) {
    const select = el("select");
    select.id = "sort-" + scope;
    select.setAttribute("aria-label", label + "排序");
    select.append(new Option("默认顺序", "default"), new Option("名称 A → Z", "name"),
      new Option("名称 Z → A", "name_desc"), new Option("模型种类", "model"));
    if (scope === "sites") {
      select.append(new Option("签到方式", "adapter"));
      select.title = "按同域名服务商的模型分类，未关联的站点排在最后";
    }
    const wrapper = append(el("label", "switch-route list-sort"), "排序", select);
    anchor.before(wrapper);
    select.addEventListener("change", async () => {
      const mode = select.value;
      select.disabled = true;
      try {
        await api("/api/settings/save", { list_sort: { scope, mode } });
        (state.settings.list_sort ||= {})[scope] = mode;
      } catch (error) {
        showError(error);
      } finally {
        select.disabled = false;
        redraw();
      }
    });
  }

  function providerGroups() {
    return Object.entries(state.settings.provider_groups || {}).map(([id, data]) => ({ id, ...data }));
  }

  function groupedProviders(rows, scope) {
    const members = new Map();
    for (const group of providerGroups()) {
      const routes = rows.filter(row => group.node_ids.includes(row.node_id || "provider:" + row.id));
      if (routes.length < (scope === "pool" ? 1 : 2)) continue;
      const entry = { group, name: group.name, model: routes.map(r => r.model).sort(listCollator.compare)[0], routes };
      routes.forEach(row => members.set(row, entry));
    }
    return sortedList([...new Set(rows.map(row => members.get(row) || row))], scope);
  }

  function providerGroupCard(entry, scope, renderRow) {
    const { group, routes } = entry;
    const key = scope + ":" + group.id;
    const card = el("details", "provider-group");
    card.open = expandedGroups.has(key);
    card.addEventListener("toggle", () => {
      if (card.isConnected) card.open ? expandedGroups.add(key) : expandedGroups.delete(key);
    });
    const families = [...new Set(routes.map(r => modelFamily(r.model)))].filter(Boolean);
    const count = scope === "pool" ? routes.filter(r => r.enabled).length + " / " + routes.length + " 已允许调用"
      : routes.length + " 条线路";
    const edit = button("管理合并", event => {
      event.preventDefault();
      return providerGroupDialog(group.id);
    }, "button compact");
    const body = append(el("div", "switch-list"), routes.map(renderRow));
    const active = scope !== "pool" && $(".is-active", body);
    return append(card, append(el("summary"), el("strong", "", group.name),
      el("span", "", families.join(" / ")), tag(count, "purple"), active && tag("使用中", "good"), edit), body);
  }

  async function providerGroupDialog(groupId = "", initialId = "") {
    if (currentPage !== "subagents") await loadSubagents();
    const groups = providerGroups();
    const group = groups.find(g => g.id === groupId);
    if (groupId && !group) throw new Error("合并设置已更新，请刷新后重试。");
    const used = new Set(groups.filter(g => g !== group).flatMap(g => g.node_ids));
    const candidates = [...subagentsState.pool, ...subagentsState.hiddenPool]
      .filter(n => n.source_kind !== "app" && !used.has(n.node_id));
    const checked = new Set(group?.node_ids || (initialId ? [initialId] : []));
    const first = candidates.find(n => checked.has(n.node_id));
    const commit = async (body, modal) => {
      const res = await api("/api/subagents/pool/group", body);
      state.settings.provider_groups = res.provider_groups;
      modal.close();
      renderCodex();
      renderAgy();
      if (currentPage === "subagents") renderSubagents();
      toast(res.message);
    };
    const { form, footer } = modalForm(group ? "保存合并" : "合并服务商", (node, modal) => {
      if (checked.size < 2) throw new Error("请至少选择两条线路。");
      return commit({ id: groupId, name: node.elements.name.value.trim(), node_ids: [...checked] }, modal);
    });
    const name = field("合并名称", "name", { value: group?.name || first?.name, required: true, placeholder: "例如 AnyRouter" });
    $("input", name).maxLength = 80;
    const list = el("div", "provider-group-options");
    candidates.sort((a, b) => Number(checked.has(b.node_id)) - Number(checked.has(a.node_id))
      || Number(b.domain === first?.domain) - Number(a.domain === first?.domain)
      || listCollator.compare(a.domain, b.domain) || listCollator.compare(a.name, b.name));
    for (const node of candidates) {
      const check = Object.assign(el("input"), { type: "checkbox", checked: checked.has(node.node_id) });
      check.addEventListener("change", () => {
        if (check.checked) {
          checked.add(node.node_id);
          if (!form.elements.name.value) form.elements.name.value = node.name;
        } else checked.delete(node.node_id);
      });
      const source = clientLabels[node.source_client] || "独立公益站";
      list.append(append(el("label"), check, append(el("span"), el("strong", "", node.name),
        el("small", "", [source, node.protocol === "gemini" ? "Gemini" : "OpenAI", node.model, node.domain,
          node.hidden && "已移出调度池"].filter(Boolean).join(" · ")))));
    }
    if (candidates.length < 2) list.append(notice("可合并的线路不足两条。已合并的线路可在原分组中管理。"));
    if (group) footer.prepend(button("拆分服务商", (_, b) => busy(b, () =>
      commit({ id: group.id, split: true }, captureModal(form))), "button danger"));
    form.append(name, list, footer);
    openModal(group ? "管理合并线路" : "合并服务商",
      "在节点池中用一张卡片展示多条线路。各线路独立保留模型、密钥、权限和启用状态，随时可以拆分。", form);
  }

  function trendPointLabel(p, unit) {
    const full = unit === "hour" ? p.period.replace("T", " ") : p.period;
    if (!p.requests) return full + "　无调用";
    return full + "　输入 " + (p.input_reports ? number(p.input_tokens) : "未记录")
      + "　输出 " + (p.output_reports ? number(p.output_tokens) : "未记录")
      + (p.partial ? "　已知合计 " : "　合计 ") + (p.input_reports || p.output_reports ? number(p.input_tokens + p.output_tokens) : "—");
  }

  function renderNightTrend(trend) {
    const target = $("#night-trend");
    if (!target || document.documentElement.dataset.theme !== "night") return;
    const points = arr(trend?.buckets);
    if (!points.length || !trend.known_fields) {
      target.replaceChildren(el("p", "trend-message", "当前范围暂无可展示的 Token 记录"));
      return;
    }
    const svg = (name, attrs) => {
      const node = document.createElementNS("http://www.w3.org/2000/svg", name);
      for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
      return node;
    };
    const graph = svg("svg", { viewBox: "0 0 600 150", preserveAspectRatio: "none", role: "group", "aria-label": "已知输入和输出 Token 趋势" });
    const max = Math.max(1, ...points.map(p => Math.max(p.input_tokens, p.output_tokens)));
    const step = 600 / points.length;
    const x = i => step * (i + 0.5);
    const y = n => 148 - (144 * n / max);
    const axis = el("div", "night-axis");
    for (const f of [1, .5, 0]) {
      graph.append(svg("line", { x1: 0, x2: 600, y1: y(max * f), y2: y(max * f), class: "trend-gridline" }));
      axis.append(el("span", "", shortNumber(Math.round(max * f))));
    }
    for (const type of ["input", "output"]) {
      const coords = points.map((p, i) => x(i) + "," + y(p[type + "_tokens"]));
      const fill = svg("linearGradient", {id: "area-" + type, x2: "0%", y2: "100%"});
      for (const [offset, opacity] of [[0, .28], [1, .01]]) {
        fill.append(svg("stop", {offset, "stop-opacity": opacity, "stop-color": "currentColor"}));
      }
      const series = svg("g", {class: "series-" + type});
      append(series, fill, svg("polygon", {points: [x(0) + ",148", ...coords, x(coords.length - 1) + ",148"].join(" "), fill: "url(#area-" + type + ")"}),
        svg("polyline", {points: coords.join(" "), stroke: "currentColor", fill: "none", "stroke-width": 2, "stroke-linejoin": "round"}));
      points.forEach((p, i) => series.append(svg("circle", { cx: x(i), cy: y(p[type + "_tokens"]), r: i === points.length - 1 ? 3.6 : 1.8, fill: "currentColor" })));
      graph.append(series);
    }
    const readout = el("div", "night-readout");
    const reset = () => {
      const fmt = p => trend.unit === "hour" ? p.period.slice(11, 16) : p.period;
      readout.replaceChildren(...[...new Set([0, Math.floor(points.length / 2), points.length - 1])].map(i => el("span", "", fmt(points[i]))));
    };
    reset();
    points.forEach((p, i) => {
      const label = trendPointLabel(p, trend.unit);
      const hit = svg("rect", { x: i * step, width: step, height: 150, fill: "transparent", tabindex: 0, "aria-label": label });
      hit.onmouseenter = hit.onfocus = () => { readout.textContent = label; };
      hit.onmouseleave = hit.onblur = reset;
      graph.append(hit);
    });
    target.replaceChildren(axis, graph, readout);
  }

  async function renderOverviewUsage(clear = false) {
    if (currentPage !== "overview") return;
    const request = ++overviewUsageRequest;
    const bounds = usageTimeBounds();
    const night = document.documentElement.dataset.theme === "night";
    const filtered = bounds || Object.values(usageSelections).some((selection) => selection.size);
    if (!filtered && !night) {
      renderStats("#overview-stats");
      renderNightTrend(null);
      replace("#overview-events", eventTable(state.events.slice(0, 5), true));
      return;
    }
    if (bounds?.error || !token) {
      renderStats("#overview-stats", {});
      renderNightTrend(null);
      replace("#overview-events", notice(bounds?.error || "等待连接本地服务。"));
      return;
    }
    if (clear) {
      renderStats("#overview-stats", {});
      renderNightTrend(null);
      replace("#overview-events", notice("正在查询调用记录…"));
    }
    try {
      const params = new URLSearchParams({ ...bounds, size: "5" });
      appendUsageSelections(params);
      if (night) params.set("trend_zone", Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC");
      const result = await api("/api/usage/events?" + params, undefined, 20000);
      if (request !== overviewUsageRequest || currentPage !== "overview") return;
      renderStats("#overview-stats", result.summary || (filtered ? {} : state.summary));
      renderNightTrend(result.trend || null);
      replace("#overview-events", result.events.length ? eventTable(result.events, true) : empty("没有匹配的调用"));
    } catch (error) {
      if (request !== overviewUsageRequest || currentPage !== "overview") return;
      renderStats("#overview-stats", {});
      renderNightTrend(null);
      replace("#overview-events", empty("无法读取调用记录", error.message, () => renderOverviewUsage(true), "重试"));
    }
  }

  function renderOverview() {
    renderOverviewUsage();
    const cards = clients.filter(visibleClient).map(item => {
      const key = item.key;
      const client = item.source || key;
      const agy = client === "antigravity";
      const status = state[key] || {};
      const gateway = status.desktop?.gateway || {};
      const providers = providersFor(client);
      const selected = providers.find(p => p.id === activeId(key));
      const accounts = agy ? state.antigravity_accounts : state.codex_accounts;
      const count = (item.command ? "" : accounts.length + " 个账号 · ") + providers.length + " 个服务商";
      let mode, summary;
      if (item.command) {
        mode = nativeConnection(item, status, selected, true);
        summary = (selected && [selected.name, selected.model].filter(Boolean).join(" · ")) || (agy && state.antigravity.credential?.email) ||
          (status.installed ? "已检测到 " + item.command : "可在安装前配置");
      } else if (agy) {
        mode = gateway.mode === "official" ? "官方连接" : gateway.mode === "provider" ? "API 服务商" : agyDesktopConnection(gateway);
        summary = gateway.mode === "provider" ? [selected?.name, selected?.model].filter(Boolean).join(" · ") || "待检查配置" : status.credential?.email || "尚未识别账号";
      } else {
        mode = key === "codex_cli" && !status.shim?.enabled ? "跟随默认目录" : codexConnection(status);
        summary = [selected?.name, status.model].filter(Boolean).join(" · ") || "尚未识别模型";
      }
      const card = el("article", "client-card");
      card.dataset.client = key;
      const name = append(button(null, () => navigate(item.page), "client-link"),
        menuIcon(key, item.logo), el("h2", "", item.title), el("span", "goto", "↗"));
      name.title = "管理 " + item.title + " · " + count;
      const text = el("div", "client-summary", summary);
      text.title = summary;
      const route = el("span", "client-route", mode);
      route.title = mode;
      const add = button("＋", () => providerDialog(client), "client-add");
      add.title = "添加 " + item.title + " 服务商";
      add.setAttribute("aria-label", add.title);
      const foot = append(el("div", "client-card-foot"), route, add);
      return append(card, name, text, foot);
    });
    replace("#overview-clients", cards.length ? cards : button("选择要显示的客户端", () => navigate("settings"), "button"));
    const pipe = state.pipeline_highlight;
    if (pipe) {
      const [label, tone] = saPipelineStatusMeta[pipe.status] || [pipe.status, "neutral"];
      const meter = el("div", "pipeline-meter");
      for (const status of arr(pipe.stages)) meter.append(el("i", status));
      replace("#project-summary", append(el("div", "project-name"), el("strong", "", pipe.title), tag(label, tone)),
        meter, pipe.current_action && el("div", "project-action", pipe.current_action));
    } else {
      replace("#project-summary", el("div", "project-action", "暂无运行记录"));
    }
    const checkins = state.checkins.slice(0, 2);
    replace("#overview-checkins", checkins.length ? checkins.map((record) => {
      const status = checkinStatus(record);
      const row = append(el("div", "checkin-row"), el("div", "checkin-avatar", (record.site_name || "S").slice(0, 1).toUpperCase()),
        el("h3", "", record.site_name || "站点账号"), tag(status[0], status[1]));
      row.title = [record.day || date(record.timestamp), record.message].filter(Boolean).join(" · ");
      return row;
    }) : empty("尚无签到记录"));
  }

  function renderCodexSurface(slot) {
    const isCli = slot === "codex_cli";
    const prefix = isCli ? "codex-cli" : "codex";
    const status = (isCli ? state.codex_cli : state.codex) || {};
    const proxyEnabled = isCli ? state.settings.codex_cli_proxy_enabled : state.settings.codex_proxy_enabled;
    const providers = providersFor("codex");
    const selected = [...providers, ...state.codex_accounts].find((row) => row.id === activeId(slot));
    const mode = codexConnection(status);
    const detailFacts = [
      ["当前模式", mode], ["模型", status.model], ["思考强度", status.effort], ["配置目录", status.home],
    ];
    if (isCli && status.shim) {
      detailFacts.push(["终端 codex 接管", status.shim.enabled ? "已启用（指向独立 CLI 目录）" : "未启用（跟随默认 ~/.codex）"]);
    }
    replace("#" + prefix + "-status", switchConnection(selected ? mode + " · " + selected.name : mode, detailFacts, !!status.active, arr(status.warnings)));
    replace("#" + prefix + "-warnings", status.error && notice(status.error, "danger"));
    $("#" + prefix + "-accounts-count").textContent = state.codex_accounts.length;
    $("#" + prefix + "-providers-count").textContent = providers.length;
    replace("#" + prefix + "-accounts", state.codex_accounts.length ? state.codex_accounts.map((account) => accountCard(account, slot)) : empty("尚未保存官方账号", "", () => nameDialog(isCli ? "codex-cli-save" : "codex-save"), isCli ? "保存当前 CLI 账号" : "保存当前账号"));
    const route = $("#" + prefix + "-route");
    if (!route.disabled) route.value = proxyEnabled ? "proxy" : "direct";
    renderProviderList("#" + prefix + "-providers", providers, slot, activeId(slot));
    const group = status.connection === "aggregation" ? state.active?.[slot] : null;
    if (group) {
      const list = el("div", "switch-list");
      const members = new Set(providers.map((provider) => provider.id));
      const entries = Object.values(group.routes || {});
      for (const id of (group.members || []).filter((member) => members.has(member))) {
        const routes = entries.filter((entry) => entry.provider_id === id);
        if (!routes.length) continue;
        const row = el("div", "switch-row group-member");
        append(row, switchIdentity(routes[0].name, routes.map((r) => r.model).join("、"), id === group.default_id ? "默认服务商" : "", "openai"),
          el("span", "switch-secondary", routes.length + " 个模型"));
        list.append(row);
      }
      replace("#" + prefix + "-aggregation-status", list.childElementCount ? list : empty("聚合中没有可用的 Codex 服务商"));
    } else {
      replace("#" + prefix + "-aggregation-status", empty("尚未启用聚合"));
    }
    $("#" + prefix + "-aggregation-config").disabled = !providers.some((provider) => provider.has_key);
    if (isCli) {
      const shim = status.shim || {};
      const enabled = !!shim.enabled;
      const copy = append(
        el("div", "codex-cli-shim-copy"),
        tag(enabled ? "终端 codex · 独立目录" : "终端 codex · 默认目录", enabled ? "good" : "neutral"),
      );
      copy.title = enabled ? display(shim.cli_home || status.home, "~/.codex-cli") : "~/.codex";
      const toggle = button(enabled ? "恢复默认目录" : "启用终端接管", (_, b) => busy(b, async () => {
        const res = await api("/api/codex-cli/shim", { enable: !enabled });
        toast(res.message);
        await refresh({ silent: true });
      }, "切换中"), enabled ? "button subtle compact" : "button primary compact");
      replace("#codex-cli-shim-bar", copy, toggle);
    }
  }

  function renderCodex() {
    renderCodexSurface("codex");
    renderCodexSurface("codex_cli");
    renderLogins();
  }

  function aggregationDialog(slot = "codex") {
    const isCli = slot === "codex_cli";
    const status = (isCli ? state.codex_cli : state.codex) || {};
    const aggKey = isCli ? "codex_cli_aggregation" : "codex_aggregation";
    const routePrefix = isCli ? "/api/codex-cli" : "/api/codex";
    const targetName = isCli ? "Codex CLI" : "Codex App";
    const providers = providersFor("codex").filter((p) => p.has_key);
    const saved = status.connection === "aggregation" ? state.active?.[slot] || {} : state.settings[aggKey] || {};
    const { form, footer } = modalForm("预览聚合", async (_, modal) => {
      const members = choices.filter((x) => x.input.checked).map((x) => x.provider.id);
      const plan = await api(routePrefix + "/plan", { kind: "aggregation", selection: { members, default_id: select.value } });
      if (!modal.isCurrent()) return;
      const confirm = modalForm("启用聚合", async (_, confirmation) => {
        const result = await api(routePrefix + "/activate", { plan_id: plan.plan_id });
        confirmation.close();
        toast(result.message);
        await refresh({ silent: true });
      });
      const list = el("ul", "aggregation-preview");
      plan.models.forEach((m) => list.append(el("li", "", m.model + " · " + m.name)));
      append(confirm.form, list, ...plan.warnings.map((w) => notice(w)), confirm.footer);
      openModal("确认启用 " + targetName + " 模型聚合", "", confirm.form);
    });
    const defaultField = field("默认服务商", "default_id", { options: [], required: true });
    const select = $("select", defaultField);
    const choices = providers.map((provider) => {
      const input = el("input");
      input.type = "checkbox";
      input.checked = saved.members ? saved.members.includes(provider.id) : provider.id === providers[0].id;
      const caption = append(el("span"), el("strong", "", provider.name), el("small", "", [provider.model, ...arr(provider.extra_models)].join("、")));
      const row = append(el("label", "aggregation-choice"), input, caption);
      input.addEventListener("change", updateDefault);
      return { provider, input, row };
    });
    function updateDefault() {
      const selected = select.value || saved.default_id;
      const members = choices.filter((x) => x.input.checked);
      select.replaceChildren(...members.map(({ provider }) => new Option(provider.name, provider.id)));
      if (members.some(({ provider }) => provider.id === selected)) select.value = selected;
      $("button[type=submit]", footer).disabled = !members.length;
    }
    updateDefault();
    append(form, ...choices.map((x) => x.row), defaultField, footer);
    openModal("配置 " + targetName + " 模型聚合", "默认服务商处理未带聚合前缀的请求。聚合期间请保持 Agent Switch 运行。切换到单个服务商或官方账号即可退出。", form);
  }

  function switchConnection(label, entries, active, notes = []) {
    const control = button(label, () => openModal("连接详情", "", append(el("div"), kv(entries, "key-values event-detail"), ...notes.map((note) => notice(note, "warning")))), "switch-status-button");
    control.classList.toggle("connected", active);
    control.title = "查看连接详情";
    control.setAttribute("aria-label", label + "，查看连接详情");
    return control;
  }

  function switchIdentity(name, subtitle, badge, kind) {
    const mark = el("span", "switch-mark " + kind, [...name.trim()][0]?.toUpperCase() || "·");
    mark.setAttribute("aria-hidden", "true");
    const title = append(el("div", "switch-row-title"), el("h3", "", name), badge && el("span", "switch-row-badge", badge));
    return append(el("div", "switch-identity"), mark, append(el("div", "switch-row-copy"), title, subtitle && subtitle !== name && el("p", "", subtitle)));
  }

  function accountCard(account, client) {
    const isCodex = client === "codex" || client === "codex_cli";
    const active = isCodex ? activeId(client) === account.id : state.antigravity.desktop?.gateway?.mode === "official" && !!account.email && account.email === state.antigravity.credential?.email;
    const otherSlot = client === "codex" ? "codex_cli" : client === "codex_cli" ? "codex" : "";
    const otherActive = otherSlot && activeId(otherSlot) === account.id;
    const badge = active ? "使用中" : otherActive ? (otherSlot === "codex_cli" ? "CLI 使用中" : "App 使用中") : "";
    const card = el("article", "account-card switch-row" + (active ? " is-active" : ""));
    card.dataset.rowId = account.id;
    const identity = switchIdentity(account.name || "未命名账号", account.email || account.account_id, badge, isCodex ? "codex" : client);
    const saved = account.saved_at || account.created_at || account.updated_at;
    const meta = el("span", "switch-secondary", saved ? date(saved) : "");
    if (saved) meta.title = "账号保存时间";
    const activate = button("切换账号", (_, b) => isCodex ? busy(b, () => switchCodex("official", account.id, client), "切换中") : confirmAgySwitch(account), "button switch-enable");
    return append(card, append(el("div", "switch-row-line"), identity, meta, append(el("div", "card-actions"), activate)));
  }

  function agyDesktopConnection(gateway = {}) {
    if (gateway.mode === "provider") {
      const provider = providersFor("antigravity").find((row) => row.id === gateway.provider_id);
      return provider ? "API · " + provider.name : "Agent Switch API";
    }
    return ({ official: "官方 Google 登录", external: "外部网关配置", unknown: "配置待检查" })[gateway.mode] || "等待读取";
  }

  const inspectedProvider = new Map();
  const siblingSlots = { codex: "codex_cli", codex_cli: "codex", antigravity: "antigravity_cli", antigravity_cli: "antigravity" };
  function siblingBadge(slot, id) {
    const other = siblingSlots[slot];
    return other && activeId(other) === id && !state[other]?.stale ? (other.endsWith("_cli") ? "CLI 使用中" : "App 使用中") : "";
  }
  function renderProviderList(selector, providers, slot, active) {
    const root = $(selector);
    const client = clients.find(item => item.key === slot)?.source || slot;
    const theme = document.documentElement.dataset.theme;
    root.classList.add("provider-list");
    root.classList.remove("with-inspector");
    if (!providers.length) {
      root.replaceChildren(empty("尚未添加 API 服务商", "",
        () => providerDialog(client), "添加服务商"));
      return;
    }
    const entries = groupedProviders(providers, slot);
    const current = providers.find(p => p.id === active);
    const row = p => providerCard(p, slot);
    if (theme === "orange") {
      const selected = providers.find(p => p.id === inspectedProvider.get(slot)) || current || providers[0];
      const list = el("div", "provider-picker");
      const inspector = el("section", "provider-inspector");
      function inspect(provider) {
        inspectedProvider.set(slot, provider.id);
        for (const option of $$(".provider-choice", list)) {
          option.setAttribute("aria-pressed", String(option.dataset.provider === provider.id));
        }
        const card = row(provider);
        const details = $(".switch-row-details", card);
        details.hidden = false;
        $(".switch-more", card).remove();
        inspector.replaceChildren(el("h2", "", "服务商详情"), card);
      }
      const option = p => {
        const pick = button(null, () => inspect(p), "provider-choice");
        pick.dataset.provider = p.id;
        if (p.id === active) pick.classList.add("is-active");
        const badge = p.id === active ? (state[slot]?.stale ? "配置待更新" : "使用中") : siblingBadge(slot, p.id);
        pick.title = p.base_url;
        return append(pick, switchIdentity(p.name, "", badge, p.protocol), el("span", "", "›"));
      };
      list.append(...entries.map(p => p.group ? providerGroupCard(p, slot, option) : option(p)));
      root.classList.add("with-inspector");
      root.replaceChildren(list, inspector);
      inspect(selected);
      return;
    }
    const rows = entries.map(p => p.group ? providerGroupCard(p, slot, row) : row(p));
    if (theme === "night" && current) {
      const banner = el("div", "active-provider");
      for (const [label, value] of [["当前服务商", current.name], ["默认模型", current.model], ["思考强度", current.effort || "跟随客户端"]]) {
        banner.append(append(el("div"), el("small", "", label), el("strong", "", value)));
      }
      rows.unshift(banner);
    }
    root.replaceChildren(...rows);
  }

  function providerCard(provider, slot = provider.client) {
    const client = provider.client;
    const native = nativeClients.find(item => item.key === slot);
    const codexStatus = (slot === "codex_cli" ? state.codex_cli : state.codex) || {};
    const gateway = state.antigravity.desktop?.gateway || {};
    const active = activeId(slot) === provider.id;
    const stale = slot === "antigravity" ? gateway.stale : state[slot]?.stale;
    const protocolLabel = providerProtocols[client]?.find(([id]) => id === provider.protocol)?.[1] || provider.protocol;
    const group = client === "codex" && codexStatus.connection === "aggregation" ? state.active?.[slot] : null;
    const member = group?.members?.includes(provider.id);
    const badge = active ? (stale ? "配置待更新" : "使用中") : member ? (group.default_id === provider.id ? "聚合默认" : "聚合成员") : siblingBadge(slot, provider.id);
    const card = el("article", "provider-card switch-row" + (active ? " is-active" : ""));
    card.dataset.rowId = provider.id;
    const identity = switchIdentity(provider.name, "", badge, provider.protocol);
    identity.title = provider.base_url;
    const models = [...new Set([provider.model, ...arr(provider.extra_models)].filter(known))];
    const meta = append(el("div", "switch-row-meta"), el("strong", "", provider.model));
    const facts = [["API 地址", provider.base_url], ["协议", protocolLabel], ["模型", models.join("、")], ["API 密钥", provider.has_key ? "已加密保存" : "未配置"]];
    if (client !== "claude") facts.push([client === "antigravity" ? "调度思考强度" : "思考强度", provider.effort || "使用客户端参数"]);
    if (provider.protocol === "gemini" && provider.antigravity_model) facts.push(["CLI 模型显示名", provider.antigravity_model]);
    if (client === "claude") {
      facts.push(["认证方式", provider.auth_type === "api_key" ? "x-api-key" : "Bearer Token"]);
      if (provider.protocol === "openai") facts.push(["启用方式", "仅本地转发"]);
      for (const [name, model] of Object.entries(provider.model_aliases || {})) facts.push([name, model]);
    }
    const prices = provider.prices || {};
    if ([prices.input, prices.cached_input, prices.output].some(known)) facts.push(["单价 / 百万 Token", `输入 ${money(prices.input, "未设置")} · 缓存 ${money(prices.cached_input, "未设置")} · 输出 ${money(prices.output, "未设置")}`]);
    const key = slot + "-" + provider.id;
    const details = append(el("div", "switch-row-details"), kv(facts, "site-facts"));
    details.id = "provider-details-" + key;
    details.hidden = !expandedProviders.has(key);
    const more = button("更多", () => {
      details.hidden = !details.hidden;
      if (details.hidden) expandedProviders.delete(key); else expandedProviders.add(key);
      more.setAttribute("aria-expanded", String(!details.hidden));
    }, "button switch-more");
    more.setAttribute("aria-expanded", String(!details.hidden));
    more.setAttribute("aria-controls", details.id);
    more.setAttribute("aria-label", provider.name + " 的更多操作");
    const actions = el("div", "card-actions");
    const extra = el("div", "switch-actions");
    if (client === "codex") actions.append(button(member ? "单独启用" : active ? "重新启用" : "启用", (_, b) => busy(b, () => switchCodex("provider", provider.id, slot), "切换中"), "button switch-enable"));
    else if (native) {
      actions.append(button(active ? "重新启用" : "启用", () => nativeSwitchDialog(native, provider), "button switch-enable"));
      if (slot === "antigravity_cli") extra.append(button("最近转发诊断", () => inspectAgyRequest(provider)));
    }
    else {
      const configure = button(active ? "重新启用" : "启用", () => configureAgyDialog(provider), "button switch-enable");
      configure.dataset.agyConfigure = "provider";
      actions.append(configure);
      extra.append(button("选为启动服务商", () => {
        selectContentTab($("#agy-launch-tab"));
        const form = $("#agy-launch-form");
        form.elements.mode.value = "provider";
        updateAgyLaunch();
        form.elements.provider_id.value = provider.id;
        updateAgyLaunch();
        form.elements.provider_id.focus();
      }, "button"), button("最近转发诊断", () => inspectAgyRequest(provider), "button"));
    }
    if (provider.has_key) {
      actions.append(button("获取模型", (_, b) => busy(b, async () => {
        const res = await api("/api/providers/models", { client, id: provider.id }, 30000);
        providerModelsDialog(provider, arr(res.models));
      }, "获取中"), "button switch-models"));
    }
    append(actions, button("编辑", () => providerDialog(client, provider), "button switch-edit"), more);
    const merged = providerGroups().find(g => g.node_ids.includes("provider:" + provider.id));
    if (provider.has_key) extra.append(button("模型检测", () => navigate("model-checks", "provider:" + provider.id)));
    if (siblingSlots[slot]) extra.append(button(merged ? "管理合并 · " + merged.name : "合并服务商",
      () => providerGroupDialog(merged?.id, "provider:" + provider.id)));
    extra.append(button("删除服务商", () => deleteProviderDialog(provider), "button danger"));
    details.append(extra);
    return append(card, append(el("div", "switch-row-line"), identity, meta, actions), details);
  }

  function providerModelsDialog(provider, models) {
    const currentProvider = () => state.providers.find((item) => item.id === provider.id);
    const wrap = el("div", "sa-models-modal");
    const search = el("input", "sa-models-search");
    search.type = "search";
    search.placeholder = `搜索模型 ID（共 ${models.length} 个）…`;
    search.autocomplete = "off";
    const list = el("div", "sa-models-list");

    const saveModels = async (mid, makeDefault) => {
      const previous = providerModelSaves.get(provider.id) || Promise.resolve();
      const save = previous.catch(() => {}).then(async () => {
        const latest = currentProvider();
        if (!latest) throw new Error("此服务商已移除，请刷新后重试。");
        const extraModels = arr(latest.extra_models);
        const isAdded = extraModels.includes(mid);
        if (mid === latest.model || (!makeDefault && isAdded)) return;
        const model = makeDefault ? mid : latest.model;
        let nextExtra = extraModels;
        if (makeDefault && isAdded) {
          nextExtra = [latest.model, ...extraModels.filter((id) => id !== mid)].filter(Boolean);
        } else if (!makeDefault) {
          if (extraModels.length >= 64) throw new Error("每家服务商最多可设置 65 个模型。");
          nextExtra = [...extraModels, mid];
        }
        const res = await api("/api/providers/save", {
          id: latest.id, client: latest.client, name: latest.name, model, extra_models: nextExtra,
        });
        state.providers = state.providers.map((item) => item.id === latest.id
          ? res.provider || { ...item, model, extra_models: nextExtra } : item);
        toast(makeDefault
          ? `已将「${latest.name}」的默认模型切换为 ${mid}。若当前正在使用该服务商，请重新启用以生效。`
          : `已将 ${mid} 加入「${latest.name}」的模型列表。`);
        refresh({ silent: true });
      });
      providerModelSaves.set(provider.id, save);
      renderOpenModelList?.();
      try { await save; }
      finally {
        if (providerModelSaves.get(provider.id) === save) {
          providerModelSaves.delete(provider.id);
          renderOpenModelList?.();
        }
      }
    };

    const renderList = () => {
      const saving = providerModelSaves.has(provider.id);
      list.setAttribute("aria-busy", String(saving));
      const latest = currentProvider();
      if (!latest) {
        list.replaceChildren(el("p", "muted", "此服务商已移除。"));
        return;
      }
      const extraModels = arr(latest.extra_models);
      const q = search.value.trim().toLowerCase();
      const filtered = q ? models.filter((m) => m.toLowerCase().includes(q)) : models;
      if (!filtered.length) {
        list.replaceChildren(el("p", "muted", models.length ? "没有匹配的模型 ID。" : "该服务商返回了空列表，可在「编辑」中手动填写模型 ID。"));
        return;
      }
      list.replaceChildren(...filtered.map((mid) => {
        const isCurrent = mid === latest.model;
        const row = el("div", "sa-model-item" + (isCurrent ? " is-current" : ""));
        const rowActions = el("div", "sa-model-actions");
        if (isCurrent) {
          rowActions.append(tag("当前默认", "good"));
        } else {
          if (extraModels.includes(mid)) {
            rowActions.append(tag("已添加", "neutral"));
          } else {
            rowActions.append(button("加入列表", () => saveModels(mid, false), "button subtle compact"));
          }
          rowActions.append(button("设为默认", () => saveModels(mid, true), "button compact"));
        }
        row.append(el("code", "", mid), rowActions);
        return row;
      }));
      $$("button", list).forEach((control) => { control.disabled = saving; });
    };

    search.addEventListener("input", renderList);
    renderList();
    const footer = append(el("div", "form-footer"), button("关闭", closeModal, "button primary"));
    append(wrap, search, list, footer);
    openModal("可用模型列表 · " + provider.name, "", wrap);
    renderOpenModelList = renderList;
  }

  function geminiRecoveryReason(reason) {
    return ({ upstream_empty_gemini_output: "首轮未返回正文或工具调用", transport_interrupted: "首轮读取上游响应时连接中断" })[reason] || reason;
  }

  async function inspectAgyRequest(provider) {
    const { event } = await api("/api/antigravity/last-request", { id: provider.id });
    const content = el("div", "modal-body-text");
    const protocol = provider.protocol === "gemini" ? "Gemini 原生 API" : "OpenAI Chat Completions";
    const details = [["服务商", provider.name], ["地址", provider.base_url], ["协议", protocol], ["默认模型", provider.model]];
    let message = "尚无此服务商已登记模型的本地转发记录。请保持 Agent Switch 运行，从 Antigravity 发送消息后再查看。";
    if (event) {
      details.push(["最近请求", date(event.timestamp)], ["转发模型", display(event.forwarded_model)], ["上游 HTTP", display(event.http_status, "未收到响应")],
        ["返回模型", display(event.response_model, "上游未报告")]);
      if (event.recovery_reason) details.push(["已尝试恢复", geminiRecoveryReason(event.recovery_reason)]);
      const errors = {
        upstream_empty_gemini_output: "上游响应中未识别到可显示的 Gemini 内容或工具调用。请核对该模型支持的 API 协议和令牌分组。",
        upstream_non_gemini_response: "上游返回的内容无法作为 Gemini 模型回复读取。请核对服务商提供的 API 地址与协议。",
        upstream_incomplete: "上游响应缺少完成标记。请核对该模型支持的流式接口，并检查服务商运行状态。",
        upstream_connection_failed: "连接上游失败。请检查网络与服务商地址。",
        transport_interrupted: "响应传输中断。请检查网络与服务商运行状态。"
      };
      if ([401, 403].includes(event.http_status)) message = "上游拒绝此请求。请核对 API 密钥、令牌分组及其模型权限。";
      else if (event.http_status === 404) message = "上游未找到请求接口或模型。请核对 API 地址、协议和精确模型 ID。";
      else if (event.http_status === 429) message = "上游限制了请求。请检查令牌配额及服务商的频率限制。";
      else message = errors[event.error_code] || (event.status === "success" ? "代理已收到完整响应。" : "此次请求未成功完成。请在「调用明细」查看错误代码。");
    }
    append(content, kv(details, "key-values event-detail"), notice(message, event?.status === "success" ? "success" : "warning"));
    openModal("最近转发诊断", "", content);
  }

  function nativeConnection(item, status, provider, compact = false) {
    if (status.error) return "配置待检查";
    if (status.stale) return "配置待更新";
    if (status.mode === "provider") return (status.proxy_enabled ? "本地转发" : "直连") + (compact ? "" : " · " + (provider?.name || "API"));
    if (status.mode === "external") return "外部配置";
    return status.configured || status.installed ? item.official : "尚未配置";
  }

  function initNativePage(item) {
    const { page, title, key } = item;
    const section = el("section", "page switch-page native-page");
    section.id = "page-" + page;
    section.hidden = true;
    section.setAttribute("aria-labelledby", "title-" + page);
    const heading = el("h1", "", title);
    heading.id = "title-" + page;
    const product = append(el("div", "switch-product"), menuIcon(key), heading, helpButton(item.help, title + " 配置说明"));
    const actions = el("div", "heading-actions");
    if (key === "antigravity_cli") actions.append(button("启动 agy ↗", launchAgyCliDialog));
    const add = button("＋ 添加服务商", null, "button switch-add");
    add.dataset.action = "provider-add";
    add.dataset.client = item.source || key;
    actions.append(add);
    const status = el("div", "switch-connection");
    status.id = page + "-status";
    const controls = el("div", "switch-actions");
    controls.id = page + "-controls";
    const warnings = el("div");
    warnings.id = page + "-warnings";
    const count = el("span");
    count.id = page + "-providers-count";
    const select = el("select");
    select.id = page + "-route";
    select.append(new Option("本地转发", "proxy"), new Option("客户端直连", "direct"));
    const route = append(el("label", "switch-route"), key === "claude" ? "Anthropic 启用方式" : "启用方式", select);
    const toolbar = append(el("div", "switch-pane-toolbar"), append(el("h2", "", "API 服务商 "), count), route);
    const list = el("div", "switch-list");
    list.id = page + "-providers";
    append(section, append(el("header", "switch-heading"), product, actions),
      append(el("div", "switch-bar"), status, controls), warnings, toolbar, list);
    $("#page-subagents").before(section);
    addSortMenu(key, title + " 服务商", route, () => renderNativePage(item));
    select.addEventListener("change", async () => {
      select.disabled = true;
      const setting = key + "_proxy_enabled";
      try {
        const saved = await api("/api/settings/save", { [setting]: select.value === "proxy" });
        state.settings[setting] = saved.settings[setting];
        toast(saved.message);
        await refresh({ silent: true });
      } catch (error) {
        select.value = state.settings[setting] === false ? "direct" : "proxy";
        showError(error);
      } finally {
        select.disabled = false;
      }
    });
  }

  function renderNativePage(item) {
    const { key, page } = item;
    const status = state[key] || {};
    const providers = providersFor(item.source || key);
    const selected = providers.find(p => p.id === status.provider_id);
    const label = nativeConnection(item, status, selected);
    const details = [["连接", label], ["默认模型", selected?.model || "跟随客户端"],
      ["程序", status.executable || "未在常用路径检测到 " + item.command], ["配置文件", status.config_path]];
    if (key === "antigravity_cli") {
      const terminal = status.shim?.enabled ? "使用独立配置" : status.installed ? "暂不可用" : "安装后自动配置";
      details.push(["终端 agy", terminal], ["Google 账号", state.antigravity.credential?.email || "由 agy 登录"]);
    }
    if (key === "dsh") details.push(["同步配置", arr(status.profiles).join("、")], ["凭据文件", ".credentials.yaml"]);
    const tagText = status.installed ? "已检测到 " + item.command : "可在安装前配置";
    replace("#" + page + "-status", switchConnection(label, details, !status.error && !status.stale && status.configured),
      tag(tagText, status.installed ? "good" : "neutral"));
    const restore = button("恢复官方连接", () => nativeSwitchDialog(item), "button compact");
    restore.disabled = status.mode === "official" && !status.stale;
    replace("#" + page + "-controls", restore);
    const notes = [];
    if (status.error) notes.push(notice(status.error, "danger"));
    else if (status.stale) notes.push(notice("客户端配置与已保存的连接不一致。请检查当前配置后重新启用或恢复官方连接。", "warning"));
    if (status.environment_override) notes.push(notice("检测到外部 Claude 环境变量，可能覆盖这里的连接。请检查启动终端的设置。", "warning"));
    if (key === "antigravity_cli" && status.installed && !status.shim?.enabled && !status.error && !status.stale) {
      notes.push(notice(status.shim?.error || "终端入口尚未就绪。点击「启动 agy」会使用独立配置并重试设置终端入口。", "warning"));
    }
    replace("#" + page + "-warnings", notes);
    const route = $("#" + page + "-route");
    if (!route.disabled) route.value = state.settings[key + "_proxy_enabled"] === false ? "direct" : "proxy";
    $("#" + page + "-providers-count").textContent = providers.length;
    renderProviderList("#" + page + "-providers", providers, key, status.provider_id);
  }

  async function nativeSwitchDialog(item, provider = null) {
    const { key, page, title } = item;
    const status = state[key] || {};
    const route = $("#" + page + "-route");
    if (route.disabled) throw new Error("正在保存启用方式，请稍后再试。");
    const convertOpenAI = key === "claude" && provider?.protocol === "openai";
    const proxy = convertOpenAI || route.value === "proxy";
    const details = [["目标连接", provider?.name || item.official], ["配置文件", status.config_path]];
    if (provider) details.push(["默认模型", provider.model], ["启用方式", convertOpenAI ? "本地转发（转换为 OpenAI Chat Completions）" : proxy ? "本地转发" : "客户端直连"]);
    if (key === "dsh") details.push(["配置范围", arr(status.profiles).join("、") || "web、desktop"]);
    const { form, footer } = modalForm(provider ? "确认启用" : "恢复官方连接", async (_, modal) => {
      const payload = provider ? { mode: "provider", provider_id: provider.id } : { mode: "official" };
      const result = await api("/api/" + page + "/switch", payload);
      modal.close();
      toast(result.message);
      await refresh({ silent: true });
    });
    const guide = {
      antigravity_cli: "检测到 agy.exe 后会自动配置终端入口。在新终端输入 agy 即可使用这里的连接，App 连接保持不变。",
      claude: "将替换用户配置中的认证和模型设置。切换后请重新打开 Claude Code。",
      dsh: "将更新模型列表、默认模型和本机凭据引用。首次启动和新会话使用新设置。",
    };
    append(form, kv(details), el("p", "", guide[key]),
      provider && !proxy && notice("直连会把上游 API 密钥写入客户端本机配置。", "warning"),
      provider && proxy && notice("本地转发期间请保持 Agent Switch 运行。"),
      status.mode === "external" && notice("检测到其他工具写入的连接。切换前将加密备份当前配置。", "warning"), footer);
    openModal((provider ? "启用 " : "恢复 ") + title + (provider ? " 服务商" : " 官方连接"), "", form);
  }

  function launchAgyCliDialog() {
    const status = state.antigravity_cli || {};
    const selected = providersFor("antigravity").find(p => p.id === status.provider_id);
    const { form, footer } = modalForm("启动 agy", async (node, modal) => {
      const result = await api("/api/antigravity-cli/launch", formObject(node));
      modal.close();
      toast(result.message);
    });
    const options = [["", "跟随模型"], ...["none", "low", "medium", "high", "xhigh", "max"].map(level => [level, level])];
    append(form, kv([["独立连接", selected?.name || "Google 登录"], ["独立目录", status.home]]),
      append(el("div", "form-grid"),
        field("本次启动的思考强度", "effort", { options, full: true, help: "仅选择模型明确支持的档位。指定不支持的档位会导致 agy 退出。" }),
        pathField("agy.exe 路径（可选）", "executable", "antigravity_executable", { placeholder: status.executable || "留空自动检测" })), footer);
    openModal("启动 Antigravity CLI", "", form);
  }

  function renderAgy() {
    nativeClients.forEach(renderNativePage);
    const status = state.antigravity;
    const desktop = status.desktop || {};
    const gateway = desktop.gateway || {};
    const route = $("#agy-route");
    if (!route.disabled) route.value = state.settings.antigravity_proxy_enabled !== false ? "proxy" : "direct";
    const form = $("#agy-launch-form");
    if (!agyLaunchInitialized && gateway.mode) {
      if (gateway.mode === "provider") form.elements.mode.value = "provider";
      agyLaunchInitialized = true;
    }
    const mode = agyDesktopConnection(gateway);
    const connection = switchConnection(mode, [
      ["当前配置", mode], ["API 连接", gateway.mode === "provider" ? (gateway.proxy_enabled === false ? "客户端直连" : "本地转发") : "—"],
      ["桌面版本", desktop.version || (desktop.installed ? "待识别" : "未检测到")], ["CLI", status.cli?.installed ? "已安装" : "未检测到"],
      ["配置路径", desktop.config_path],
    ], !!gateway.configured && !gateway.stale);
    const notices = [];
    if (desktop.config_supported === false && desktop.installed) notices.push(notice(desktop.config_reason || desktop.reason || "此桌面版本不支持保存网关配置；可填写其他支持网关的桌面程序路径。", "warning"));
    if (gateway.error) notices.push(notice(gateway.error, "danger"));
    if (gateway.stale) notices.push(notice("桌面配置需要更新。请重新启用此服务商，或在「启动设置」中保存并启动。", "warning"));
    if (gateway.environment_override) notices.push(notice("检测到外部网关环境设置，可能覆盖桌面配置。请通过 Agent Switch 启动，并检查客户端实际连接。", "warning"));
    if (status.credential?.error) notices.push(notice(status.credential.error, "warning"));
    const providers = providersFor("antigravity");
    const activeProvider = gateway.mode === "provider" && providers.find((provider) => provider.id === gateway.provider_id);
    const diagnostic = activeProvider && gateway.proxy_enabled ? button("最近转发诊断", () => inspectAgyRequest(activeProvider), "button switch-diagnose") : null;
    replace("#agy-status", connection, diagnostic);
    replace("#agy-warnings", notices);
    replace("#agy-accounts", state.antigravity_accounts.length ? state.antigravity_accounts.map((account) => accountCard(account, "antigravity")) : empty("尚未保存 Google 账号", "", () => nameDialog("agy-save"), "保存当前账号"));
    $("#agy-accounts-count").textContent = state.antigravity_accounts.length;
    $("#agy-providers-count").textContent = providers.length;
    renderProviderList("#agy-providers", providers, "antigravity", activeProvider?.id);
    const accountSelect = $("#agy-launch-account");
    const accountValue = accountSelect.value;
    accountSelect.replaceChildren(new Option("当前登录账号", ""), ...state.antigravity_accounts.map((account) => new Option(account.name, account.id)));
    if ([...accountSelect.options].some((option) => option.value === accountValue)) accountSelect.value = accountValue;
    updateAgyLaunch();
  }

  function updateAgyLaunch() {
    const form = $("#agy-launch-form");
    const providerMode = form.elements.mode.value === "provider";
    const desktop = state.antigravity.desktop || {};
    const providers = providersFor("antigravity");
    const providerSelect = form.elements.provider_id;
    const previousProvider = providerSelect.value;
    providerSelect.replaceChildren(...(providers.length ? providers.map((provider) => new Option(provider.name + " · " + provider.model, provider.id)) : [new Option("请先添加 API 服务商", "")]));
    const configuredProvider = desktop.gateway?.mode === "provider" ? desktop.gateway.provider_id : "";
    const selectedProvider = providers.some((provider) => provider.id === previousProvider) ? previousProvider : providers.some((provider) => provider.id === configuredProvider) ? configuredProvider : providers[0]?.id || "";
    providerSelect.value = selectedProvider;
    $("#agy-account-field").hidden = providerMode;
    $("#agy-provider-field").hidden = !providerMode;
    form.elements.provider_id.required = providerMode;
    const proxyEnabled = $("#agy-route").value === "proxy";
    const customExecutable = !!form.elements.executable.value.trim();
    const unsupported = !customExecutable && (providerMode ? desktop.provider_supported === false : desktop.official_supported === false);
    const missingProvider = providerMode && !form.elements.provider_id.value;
    $("button[type=submit]", form).disabled = unsupported || missingProvider;
    let help = "";
    if (unsupported) help = desktop.reason || "未找到支持此方式的客户端，请填写程序路径。";
    else if (missingProvider) help = "请先添加并选择 API 服务商。";
    else if (providerMode) help = proxyEnabled ? "请先退出 Antigravity，并保持 Agent Switch 运行。" : "请先退出 Antigravity。直连会将 API 密钥写入本机配置。";
    $("#agy-launch-help").textContent = help;
    $("#agy-launch-help").classList.toggle("warning-inline", !!help);
    const configureUnsupported = desktop.installed && desktop.config_supported === false && !customExecutable;
    $$("[data-agy-configure]").forEach((node) => {
      node.disabled = configureUnsupported;
      node.title = configureUnsupported ? desktop.config_reason || desktop.reason || "当前桌面版本不支持保存网关配置；可填写其他桌面程序路径。" : "";
    });
    const restore = $("#agy-restore-button");
    restore.disabled = configureUnsupported || desktop.gateway?.mode === "official" && !desktop.gateway?.environment_override;
  }

  function acceptedUnverified(record) {
    return record.status === "unverified" && (record.claim === "accepted" || (!record.claim && record.message?.startsWith("官网已接受签到")));
  }

  function checkinStatus(record) {
    if (acceptedUnverified(record)) return ["已签到 · 到账待核实", "warn"];
    return ({ success: ["签到成功", "good"], already: ["当日已签", "good"], manual_required: ["需要手动处理", "warn"], error: ["签到失败", "bad"], unverified: ["到账未确认", "warn"], running: ["进行中", "purple"] })[record.status] || ["尚未签到", "neutral"];
  }

  function isOfficialAnyRouter(site) {
    return site.adapter === "anyrouter" && (site.base_url || "").replace(/\/+$/, "") === anyRouterOrigin;
  }

  function siteLoginProvider(site) {
    return ({ github: "GitHub", linuxdo: "Linux DO" })[site.login_provider] || "第三方账号";
  }

  function siteMethodLabel(site) {
    return ({ newapi: "NewAPI 签到接口", sign_in: "直接提交签到", anyrouter: isOfficialAnyRouter(site) ? "AnyRouter 每日签到" : "直接提交签到",
      agentrouter: "AgentRouter 官网登录签到", chatflows: "查询后领取 · ChatFlows 格式",
      check_in: "查询后领取 · 轻享 AI 格式", wududu: "NewAPI 签到接口", "anyrouter-script": "现有签到脚本" })[site.adapter] || site.adapter;
  }

  function siteAuthLabel(site) {
    return site.adapter === "agentrouter" && site.auth_mode === "oauth"
      ? `${siteLoginProvider(site)} 登录`
      : ({ bearer: "访问令牌", password: "账号密码", script: "沿用原脚本凭据" })[site.auth_mode] || "需重新配置";
  }

  function balanceAccount(site) {
    return JSON.stringify([site.adapter, site.base_url, site.auth_mode, site.user_id, site.login_provider, site.oauth_session_verified_at, site.updated_at, site.account_revision]);
  }

  function savedBalance(site) {
    const saved = site.last_balance;
    return Number.isFinite(saved?.amount) && saved.checked_at && saved.unit ? { ...saved, status: "historical" } : null;
  }

  function balanceReadings(balance) {
    return (Array.isArray(balance.accounts) ? balance.accounts : [balance]).filter((item) => Number.isFinite(item?.amount));
  }

  async function querySiteBalance(site) {
    const account = balanceAccount(site);
    const previous = siteBalances.get(site.id);
    if (previous?.account === account && previous.status === "loading") return;
    const prior = previous?.account === account && balanceReadings(previous).length ? previous : savedBalance(site);
    const request = { account, status: "loading" };
    siteBalances.set(site.id, request);
    renderCheckins();
    try {
      const result = await api("/api/sites/balance", { id: site.id }, isOfficialAnyRouter(site) ? anyRouterRequestTimeout : 180000);
      Object.assign(request, { status: "unavailable" }, result);
      if (!balanceReadings(request).length) request.status = "unavailable";
    } catch (error) {
      Object.assign(request, { status: "unavailable", message: error.message });
    }
    const current = state.sites.find((item) => item.id === site.id);
    if (siteBalances.get(site.id) !== request || !current || balanceAccount(current) !== account) return;
    if (prior && request.status !== "ok" && (request.status !== "historical" ||
        Date.parse(prior.checked_at) > Date.parse(request.checked_at))) {
      const message = request.message || "本次未能取得实时余额。";
      Object.assign(request, prior, { status: "historical", message });
    }
    renderCheckins();
    return request.status;
  }

  async function queryEnabledBalances() {
    if (balanceBatch) {
      balanceBatch.stop = true;
      renderCheckins();
      return;
    }
    const sites = sortedList(state.sites, "sites").filter((site) => site.enabled !== false);
    if (!sites.length) return;
    selectContentTab($("#checkin-accounts-tab"));
    const progress = $("#balance-progress");
    const batch = balanceBatch = { stop: false };
    let live = 0, historical = 0, failed = 0;
    progress.hidden = false;
    try {
      // Keep requests serial and stop between accounts.
      for (const [index, site] of sites.entries()) {
        if (batch.stop || localCheckinRunning || state.checkin_running) break;
        const current = state.sites.find((item) => item.id === site.id);
        if (!current || current.enabled === false || balanceAccount(current) !== balanceAccount(site) ||
            [...pendingSiteLogins.values()].some((item) => item.site_id === site.id)) continue;
        progress.textContent = `正在查询余额 ${index + 1} / ${sites.length} · ${site.name}`;
        const status = await querySiteBalance(current);
        if (status === "ok") live++;
        else if (status === "historical") historical++;
        else if (status) failed++;
      }
      const skipped = sites.length - live - historical - failed;
      const summary = [`实时 ${live}`, `仅历史 ${historical}`, `失败 ${failed}`];
      if (skipped) summary.push(`跳过 ${skipped}`);
      toast("余额查询 · " + summary.join(" · "), failed || skipped ? "warning" : "");
    } finally {
      progress.hidden = true;
      progress.textContent = "";
      balanceBatch = null;
      renderCheckins();
    }
  }

  function siteBalanceResult(balance) {
    if (!balance || balance.status === "loading") return null;
    const box = el("div", "site-balance");
    box.setAttribute("role", "status");
    const historical = balance.status === "historical";
    const accounts = balanceReadings(balance);
    if ((historical || balance.status === "ok") && accounts.length) {
      box.append(tag(historical ? "上次记录的余额" : "账户余额", historical ? "neutral" : "good"));
      for (const item of accounts) {
        const row = el("div", "site-balance-reading");
        const amount = item.amount.toLocaleString("zh-CN", { maximumSignificantDigits: 16 });
        if (item.name) row.append(el("span", "", item.name));
        row.append(el("strong", "", [amount, item.unit].filter(Boolean).join(" ")));
        if (item.checked_at) {
          const checked = date(item.checked_at, { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
          row.append(el("small", "", historical ? checked : "站点接口 · " + checked));
        }
        box.append(row);
      }
      if (historical && balance.message) box.append(el("small", "", balance.message));
    } else {
      box.classList.add("site-balance-warning");
      box.textContent = balance.message || "站点未返回余额。";
    }
    return box;
  }

  async function startSiteBrowserLogin(site) {
    const login = await api("/api/sites/browser-login", { id: site.id });
    if (login.id) pendingSiteLogins.set(login.id, login);
    renderCheckins();
    toast(login.message || "请在 Chrome 中连接账号，并在官网授权窗口完成登录。成功后会自动保存会话。");
    await refresh({ silent: true });
  }

  async function startSiteLogin(site) {
    const login = await api("/api/sites/login", { id: site.id });
    if (login.id) pendingSiteLogins.set(login.id, login);
    renderCheckins();
    toast(login.message || `在独立窗口完成首次 ${siteLoginProvider(site)} 授权。成功后自动保存，后续由软件后台签到。`, "warning");
    await refresh({ silent: true });
  }

  async function finishSiteLogin(login) {
    const result = await api("/api/sites/login-finish", { id: login.id });
    if (result.pending) return;
    pendingSiteLogins.delete(login.id);
    siteBalances.delete(login.site_id);
    if (result.site?.id) state.sites = arr(state.sites).map((site) => site.id === result.site.id ? result.site : site);
    if (result.result?.id && result.result.site_id) state.checkins = [result.result, ...arr(state.checkins).filter((record) => record.id !== result.result.id)];
    toast(result.message || result.result?.message || login.message || "官网登录会话已自动保存。", ["unverified", "manual_required", "error", "failed"].includes(result.result?.status || result.status) ? "warning" : "");
  }

  async function cancelSiteLogin(login) {
    const result = await api(login.source === "chrome" ? "/api/sites/browser-login-cancel" : "/api/sites/login-cancel", { id: login.id });
    pendingSiteLogins.delete(login.id);
    renderCheckins();
    toast(result.message || "已取消此次登录。");
    await refresh({ silent: true });
  }

  function renderCheckins() {
    const settings = state.settings;
    const form = $("#checkin-schedule-form");
    if (!scheduleDirty && !form.contains(document.activeElement)) {
      form.elements.checkin_enabled.checked = !!settings.checkin_enabled;
      form.elements.checkin_time.value = settings.checkin_time || "08:00";
    }
    const schedule = $("#checkin-schedule");
    schedule.textContent = settings.checkin_enabled ? `自动签到 · 每日 ${settings.checkin_time || "08:00"}` : "自动签到 · 未启用";
    schedule.setAttribute("aria-label", schedule.textContent + "，打开设置");
    $("#checkin-account-count").textContent = state.sites.length;
    $("#checkin-history-count").textContent = state.checkins.length;
    const openCards = new Set($$("#checkin-sites .site-manage[aria-expanded=true]").map((item) => item.closest(".site-card").dataset.siteId));
    const focused = document.activeElement;
    const focusedSite = focused?.closest(".site-card")?.dataset.siteId;
    const sites = sortedList(state.sites, "sites");
    const signingIn = !!state.checkin_running || localCheckinRunning;
    const querying = !!balanceBatch || sites.some((site) => {
      const request = siteBalances.get(site.id);
      return request?.status === "loading" && request.account === balanceAccount(site);
    });
    replace("#checkin-sites", sites.length ? sites.map((site) => {
      const agentRouter = site.adapter === "agentrouter";
      const oauth = agentRouter && site.auth_mode === "oauth";
      const legacyAuth = ["chrome", "cookie"].includes(site.auth_mode);
      const needsAnyRouterToken = isOfficialAnyRouter(site) && site.auth_mode === "password";
      const loginError = oauth && site.last_login_error;
      const record = state.checkins.find((item) => {
        if (item.site_id !== site.id || item.account_revision !== site.account_revision) return false;
        if (agentRouter) {
          if (item.agentrouter_user_id) return item.agentrouter_user_id === site.user_id;
          // A first password login may fail before the site returns an account ID.
          return site.auth_mode === "password" && ["manual_required", "error", "unverified"].includes(item.status);
        }
        if (isOfficialAnyRouter(site)) {
          if (item.anyrouter_user_id) return item.anyrouter_user_id === site.user_id;
          return !item.anyrouter_account && !["success", "already"].includes(item.status);
        }
        return true;
      });
      const login = [...pendingSiteLogins.values()].find((item) => item.site_id === site.id);
      const localDay = site.adapter === "anyrouter-script";
      const reset = site.reset_time || sitePresets[site.adapter]?.reset;
      const [hour, minute] = (reset || "00:00").split(":").map(Number);
      const today = dayInTimezone(localDay ? "local" : site.timezone, Date.now() - (hour * 60 + minute) * 60000);
      const browserOnly = oauth && site.chrome_profile_verified_at && !site.has_credential;
      const siteStatus = record && record.day === today ? checkinStatus(record) : ["今日未签到", "neutral"];
      if (reset) {
        if (!record || record.day !== today) siteStatus[0] = "本轮待签到";
        else if (["success", "already"].includes(record.status)) siteStatus[0] = "本轮已签到";
      }
      let status = siteStatus;
      if (login) status = [login.source === "chrome" ? "正在连接 Chrome" : login.ready ? "登录处理完成" : "正在完成登录", "purple"];
      else if (loginError?.message) status = ["登录未完成", "warn"];
      else if (browserOnly) status = ["Chrome 账号已绑定", "good"];
      else if (oauth && !site.has_credential) status = ["待接入会话", "warn"];
      else if (needsAnyRouterToken) status = ["待配置访问令牌", "warn"];
      else if (legacyAuth) status = ["需重新配置", "warn"];
      const card = el("article", "site-card");
      card.dataset.siteId = site.id;
      const title = el("h3", "", site.name);
      const method = siteMethodLabel(site);
      const auth = siteAuthLabel(site);
      const identity = append(el("div", "site-identity"), title);
      identity.title = site.base_url;
      const sort = settings.list_sort?.sites;
      if (sort === "model" || sort === "adapter") {
        const group = sort === "adapter" ? method : siteFamilies(site) || "未关联服务商";
        identity.append(append(el("div", "site-meta"), el("span", "", group)));
      }
      const result = append(el("div", "site-result"), tag(status[0], status[1]));
      if (known(record?.reward)) result.append(el("span", "site-reward", "上次奖励 " + rewardText(record.reward, record.reward_unit)));
      const cachedBalance = siteBalances.get(site.id);
      const balance = cachedBalance?.account === balanceAccount(site) ? cachedBalance : savedBalance(site);
      const balanceButton = button(balance?.status === "loading" ? "查询中…" : balance ? "刷新余额" : "查看余额", () => querySiteBalance(site), "button site-balance-button");
      balanceButton.disabled = !!balanceBatch || !!login || signingIn || balance?.status === "loading";
      if (balance?.status === "loading") balanceButton.setAttribute("aria-busy", "true");
      const info = [["站点地址", site.base_url], ["认证方式", auth], ["适配方式", method], ["签到日时区", localDay ? "本机时区" : site.timezone || "未设置"]];
      if (reset) info.push(["签到日重置", (site.timezone === "Asia/Shanghai" ? "北京时间 " : "") + reset]);
      if ((agentRouter || isOfficialAnyRouter(site)) && site.user_id) info.push(["登录账号", site.login_username || `用户 ${site.user_id}`]);
      if (oauth && site.chrome_profile_verified_at) info.push(["Chrome 身份核对", date(site.chrome_profile_verified_at)]);
      if (browserOnly) info.push(["会话位置", "当前 Chrome；后台签到需另外连接会话"]);
      if (record) info.push(["最近签到", date(record.timestamp)]);
      const details = append(el("div", "site-details"), kv(info, "site-facts"));
      details.id = "site-details-" + site.id;
      details.hidden = !openCards.has(site.id);
      const run = needsAnyRouterToken || legacyAuth
        ? button(needsAnyRouterToken ? "配置访问令牌" : "配置认证方式", () => siteDialog(site), "button site-checkin-button")
        : button("签到", (_, b) => busy(b, () => checkin(site.id), "签到中"), "button site-checkin-button");
      run.disabled = signingIn || !!balanceBatch || balance?.status === "loading" || (oauth && (!site.has_credential || !!login));
      const manage = button("管理", () => {
        details.hidden = !details.hidden;
        manage.setAttribute("aria-expanded", String(!details.hidden));
      }, "button site-manage");
      manage.setAttribute("aria-label", "管理 " + site.name);
      manage.setAttribute("aria-controls", details.id);
      manage.setAttribute("aria-expanded", String(!details.hidden));
      const quick = el("div", "site-quick-actions");
      const edit = button("编辑", () => siteDialog(site), "button subtle site-edit");
      edit.disabled = !!login;
      const del = button("删除", () => deleteSiteDialog(site), "button danger site-delete");
      del.disabled = !!login || !!state.checkin_running || localCheckinRunning;
      const actions = append(el("div", "card-actions"), edit, button("打开站点 ↗", () => openSite(site), "button subtle site-open"));
      if (oauth && login) {
        quick.append(button(login.source === "chrome" ? "取消连接" : "取消登录", (_, b) => busy(b, () => cancelSiteLogin(login), "取消中"), "button site-login-cancel"));
      } else if (oauth) {
        const start = button(site.has_credential ? "刷新 Chrome 会话" : "连接已有 Chrome", (_, b) => busy(b, () => startSiteBrowserLogin(site), "连接 Chrome"), "button site-login-button site-browser-login-button");
        const separate = button(site.has_credential ? "单独重新登录" : "单独登录", (_, b) => busy(b, () => startSiteLogin(site), "打开登录"), "button subtle site-independent-login-button");
        start.disabled = separate.disabled = !!state.checkin_running || localCheckinRunning;
        (site.login_provider === "linuxdo" || site.has_credential ? actions : quick).append(start);
        actions.append(separate);
      }
      actions.append(del);
      append(quick, run, balanceButton, manage);
      append(card, append(el("div", "site-summary"), identity, result, quick));
      append(card, siteBalanceResult(balance));
      const message = login?.message || loginError?.message || record?.message;
      if (message) {
        const note = el("p", loginError?.message ? "site-note site-login-error" : "site-note", message);
        if (login || loginError?.message || (record?.day === today && ["manual_required", "error", "unverified"].includes(record.status))) card.append(note);
        else details.append(note);
      }
      details.append(actions);
      return append(card, details);
    }) : empty("尚未添加站点账号", "", () => siteDialog(), "添加站点账号"));
    if (focusedSite) {
      const card = $("#checkin-sites [data-site-id=" + CSS.escape(focusedSite) + "]");
      const control = card && $$("button", card).find((item) => item.className === focused.className && !item.disabled && !item.closest("[hidden]"));
      control?.focus({ preventScroll: true });
    }
    const canRun = sites.some((site) => site.enabled !== false) && !signingIn && !querying;
    $("#checkin-all-button").disabled = !canRun;
    const balanceAll = $("#balance-all-button");
    balanceAll.disabled = balanceBatch ? balanceBatch.stop : !canRun;
    balanceAll.title = balanceBatch ? "当前查询将继续完成" : "只查已启用账号的余额，不会签到";
    balanceAll.textContent = balanceBatch ? (balanceBatch.stop ? "等待当前查询完成" : "停止后续查询") : "一键查余额";
    replace("#checkin-history", checkinTable(state.checkins));
  }

  function rewardText(value, unit) {
    if (typeof value === "number") return value.toLocaleString("zh-CN") + (unit ? " " + unit : "（站点返回单位）");
    if (typeof value === "object") return JSON.stringify(value);
    return String(value);
  }

  function checkinTable(records) {
    if (!records.length) return empty("还没有签到记录");
    const table = el("table", "data-table checkin-records");
    table.setAttribute("aria-label", "签到记录");
    const header = el("tr");
    const columns = ["时间", "站点账号", "签到日", "状态", "奖励 / 说明"];
    columns.forEach((name) => {
      const heading = el("th", "", name);
      heading.scope = "col";
      header.append(heading);
    });
    table.append(append(el("thead"), header));
    const body = el("tbody");
    records.forEach((record) => {
      const status = checkinStatus(record);
      const message = el("td");
      if (known(record.reward)) message.append(el("div", "reward", rewardText(record.reward, record.reward_unit)));
      message.append(el("div", known(record.reward) ? "secondary-text" : "", record.message || "—"));
      const row = append(el("tr"), el("td", "", date(record.timestamp)), el("td", "primary-text", record.site_name || record.site_id), el("td", "", record.day || "—"), append(el("td"), tag(status[0], status[1])), message);
      [...row.cells].forEach((cell, index) => { cell.dataset.label = columns[index]; });
      body.append(row);
    });
    table.append(body);
    return append(el("div", "table-scroll"), table);
  }

  function statusTag(event) {
    const mapping = { success: ["成功", "good"], error: ["失败", "bad"], incomplete: ["未完成", "warn"] };
    const [name, kind] = mapping[event.status] || [display(event.status), "neutral"];
    return tag(name, kind);
  }

  function responseNote(event) {
    if (event.source !== "proxy") return "日志未记录";
    if (event.http_status >= 400) return `请求失败（HTTP ${event.http_status}）`;
    if (event.status === "error" || event.status === "incomplete") return "响应未完成";
    return "服务端未回传";
  }

  function responseSourceLabel(source, event) {
    return ({ upstream_response: "服务端响应", upstream_header: "响应头", codex_response_metadata: "会话响应元数据",
      matched_proxy_response: "同一响应的代理记录" })[source] || (event.source === "proxy" ? "服务端响应" : "导出日志");
  }

  function callField(event, response, request, source, isModel) {
    const cell = el("td");
    const fallback = isModel ? event.forwarded_model || request : request;
    const label = event.source === "codex_session" ? (isModel ? "会话模型" : "会话设置")
      : isModel && event.forwarded_model && event.forwarded_model !== request ? "转发模型" : "请求参数";
    cell.append(el("div", "primary-text model-pair", response || fallback || "—"));
    const origin = response ? responseSourceLabel(source, event) : fallback ? label : "";
    const forwarded = isModel && event.forwarded_model && event.forwarded_model !== request ? "转发：" + event.forwarded_model : "";
    cell.title = [origin, "请求：" + (request || "未记录"), forwarded, "返回：" + (response || responseNote(event))].filter(Boolean).join("\n");
    return cell;
  }

  function eventTable(events, compact = false) {
    if (!events.length) {
      const scanning = ["scanning", "waiting"].includes(state.usage_sync?.phase);
      return empty(scanning ? "正在同步本机会话" : "尚无调用记录", "",
        compact ? () => navigate("usage") : () => importDialog(), compact ? "查看同步状态" : "导入其他日志");
    }
    const table = el("table", "data-table");
    const headers = compact ? ["时间 / 来源", "模型", "思考强度", "输入 / 输出", "估算费用", "状态"] : ["时间 / 来源", "模型", "思考强度", "输入 Token", "输出 Token", "推理 Token", "估算费用", "状态", ""];
    const header = el("tr");
    headers.forEach((name) => header.append(el("th", "", name)));
    table.append(append(el("thead"), header));
    const body = el("tbody");
    for (const event of events) {
      const row = el("tr");
      const timeCell = append(el("td"), el("div", "primary-text", date(event.timestamp)), el("div", "secondary-text", event.provider_name || event.provider_id || sourceName(event.source)));
      const model = callField(event, event.response_model, event.request_model, event.response_model_source, true);
      const effort = callField(event, event.response_effort, event.requested_effort, event.response_effort_source, false);
      append(row, timeCell, model, effort);
      if (compact) row.append(append(el("td", "numeric"), el("div", "primary-text", `${number(event.input_tokens)} / ${number(event.output_tokens)}`)));
      else {
        const input = append(el("td", "numeric"), el("div", "primary-text", number(event.input_tokens)));
        append(row, input, el("td", "numeric", number(event.output_tokens)), el("td", "numeric", number(event.reasoning_tokens)));
      }
      const cost = append(el("td", "numeric"), el("div", known(event.estimate_usd) ? "primary-text" : "unknown", money(event.estimate_usd)));
      if (event.excluded_from_totals) cost.append(el("div", "secondary-text", "重复来源，未计入汇总"));
      append(row, cost, append(el("td"), statusTag(event)));
      if (!compact) row.append(append(el("td"), button("详情", () => eventDialog(event), "text-link")));
      else {
        row.tabIndex = 0;
        row.title = "查看调用详情";
        row.addEventListener("click", () => eventDialog(event));
        row.addEventListener("keydown", e => { if (e.key === "Enter") eventDialog(event); });
      }
      body.append(row);
    }
    table.append(body);
    return append(el("div", "table-scroll"), table);
  }

  function localDayString(value) {
    const month = String(value.getMonth() + 1).padStart(2, "0");
    const day = String(value.getDate()).padStart(2, "0");
    return String(value.getFullYear()).padStart(4, "0") + "-" + month + "-" + day;
  }

  function nextLocalMidnight(value) {
    const result = new Date(value);
    result.setDate(result.getDate() + 1);
    result.setHours(0, 0, 0, 0);
    return result;
  }

  function usageTimeBounds(now = new Date()) {
    const period = $("#usage-period").value;
    if (period === "all") return null;
    let from, to;
    if (period === "custom") {
      const allDay = $("#usage-whole-days").checked;
      const values = [$("#usage-from").value, $("#usage-to").value];
      if (values.some((value) => !value)) return { error: "请填写完整的开始和结束日期。" };
      const dates = values.map((value) => new Date(allDay ? value + "T00:00" : value));
      const valid = dates.every((date, index) => {
        if (!Number.isFinite(date.getTime()) || localDayString(date) !== values[index].slice(0, 10)) return false;
        return allDay || (date.getHours() === Number(values[index].slice(11, 13)) && date.getMinutes() === Number(values[index].slice(14, 16)));
      });
      if (!valid) return { error: "所选日期或时刻在本地时区无效，请重新选择。" };
      from = dates[0];
      to = allDay ? nextLocalMidnight(dates[1]) : dates[1];
      if (from >= to) return { error: allDay ? "结束日期不能早于开始日期。" : "结束时间须晚于开始时间。" };
    } else {
      to = now;
      if (period === "today") {
        from = new Date(now);
        from.setHours(0, 0, 0, 0);
      } else {
        const hours = { "24h": 24, "7d": 168, "14d": 336, "30d": 720 }[period];
        from = new Date(now.getTime() - hours * 3600000);
      }
      // At exactly midnight the "today" interval still needs a distinct upper bound.
      if (+from === +to) to = new Date(+to + 1);
    }
    return { from: from.toISOString(), to: to.toISOString() };
  }

  function notifyUsageRange() {
    const custom = $("#usage-period").value === "custom";
    $("#usage-custom-range").hidden = !custom;
    const allDay = $("#usage-whole-days").checked;
    $("#usage-from-label").textContent = allDay ? "开始日期" : "开始时间";
    $("#usage-to-label").textContent = allDay ? "结束日期" : "结束时间";
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    $("#usage-time-hint").textContent = "本地时间" + (zone ? " · " + zone : "") + (allDay ? " · 包含结束日期当天。" : " · 截至结束时刻之前。");
    const error = usageTimeBounds()?.error || "";
    $("#usage-time-error").textContent = error;
    $("#usage-time-error").hidden = !error;
    for (const input of [$("#usage-from"), $("#usage-to")]) input.setAttribute("aria-invalid", String(Boolean(error)));
    document.dispatchEvent(new Event("usage-range-change"));
  }

  function switchUsageDayMode() {
    const allDay = $("#usage-whole-days").checked;
    const from = $("#usage-from"), to = $("#usage-to");
    const first = from.value.slice(0, 10);
    let last = to.value.slice(0, 10);
    if (allDay && to.value.endsWith("T00:00") && first < last) {
      // Midnight is exclusive for a precise interval; show its last included local day.
      last = localDayString(new Date(new Date(to.value).getTime() - 1));
    }
    from.type = to.type = allDay ? "date" : "datetime-local";
    from.value = !first || allDay ? first : first + "T00:00";
    to.value = !last || allDay ? last : localDayString(nextLocalMidnight(new Date(last + "T00:00"))) + "T00:00";
    notifyUsageRange();
  }

  function clearUsageFilters() {
    $("#usage-search").value = "";
    for (const selected of Object.values(usageSelections)) selected.clear();
    renderUsageFilters();
    $("#usage-period").value = "all";
    notifyUsageRange();
  }

  function appendUsageSelections(params) {
    for (const [key, selected] of Object.entries(usageSelections)) {
      // The provider menu lists display names, which may also be IDs of other accounts.
      for (const value of selected.keys()) params.append(key, key === "provider" ? "name:" + value : value);
    }
  }

  function renderUsageFilters() {
    const active = Object.entries(usageSelections).filter(([, selected]) => selected.size);
    const count = active.reduce((sum, [, selected]) => sum + selected.size, 0);
    const badge = $("#usage-filter-count");
    badge.textContent = String(count);
    badge.hidden = !count;
    const trigger = $("#usage-filter-button");
    trigger.classList.toggle("has-selection", count > 0);
    trigger.title = active.map(([key, selected]) => usageFilterNames[key] + "：" + [...selected.values()].join("、")).join("\n")
      || "按模型、供应商、来源或状态筛选";
  }

  function usageFilterChoices() {
    const filters = state.summary.filter_options;
    const providers = Object.values(filters?.providers || {}).sort(listCollator.compare);
    return {
      model: (filters?.models || []).map((model) => [model, model]),
      provider: providers.map((name) => [name, name]),
      source: ["proxy", "subagent", "codex_session", "antigravity_session"].map((s) => [s, sourceName(s)]),
      status: [["success", "成功"], ["error", "失败"], ["incomplete", "未完成"]],
    };
  }

  function usageFilterDialog() {
    // Keep edits local until Apply, including during periodic state refreshes.
    const draft = structuredClone(usageSelections);
    const { form, footer } = modalForm("应用筛选", (_, modal) => {
      Object.assign(usageSelections, draft);
      modal.close();
      renderUsageFilters();
      changeUsagePage(1);
      renderOverviewUsage(true);
    });
    form.classList.add("usage-filters");
    const grid = el("div", "usage-facets");
    const resets = [];
    for (const [key, choices] of Object.entries(usageFilterChoices())) {
      const name = usageFilterNames[key], selected = draft[key];
      const group = el("section", "usage-facet");
      group.id = "usage-" + key;
      const caption = el("span", "usage-facet-count");
      const list = el("div", "usage-choices");
      list.setAttribute("role", "group");
      list.setAttribute("aria-label", name + "（可多选）");
      const options = new Map(choices);
      for (const [value, label] of selected) if (!options.has(value)) options.set(value, label);
      const rows = Array.from(options, ([value, label]) => {
        const input = Object.assign(el("input"), { type: "checkbox", value, checked: selected.has(value) });
        return append(el("label"), input, el("span", "", label));
      });
      const emptyText = el("p", "usage-choice-empty", "暂无可选" + name);
      emptyText.hidden = rows.length > 0;
      list.append(...rows, emptyText);
      function updateCount() {
        caption.textContent = selected.size ? "已选 " + selected.size : "不限";
        reset.disabled = !selected.size;
      }
      function clearSelection() {
        selected.clear();
        for (const input of $$("input:checked", list)) input.checked = false;
        updateCount();
      }
      resets.push(clearSelection);
      const reset = button("清空", clearSelection, "usage-facet-clear");
      reset.setAttribute("aria-label", "清空" + name);
      group.append(append(el("div", "usage-facet-heading"), el("strong", "", name), caption, reset));
      if (key === "model" || key === "provider") {
        const search = Object.assign(el("input"), { type: "search", placeholder: "搜索" + name, autocomplete: "off" });
        search.setAttribute("aria-label", search.placeholder);
        search.addEventListener("input", () => {
          const query = search.value.trim().toLowerCase();
          for (const row of rows) row.hidden = !row.textContent.toLowerCase().includes(query);
          emptyText.textContent = query ? "没有匹配的" + name : "暂无可选" + name;
          emptyText.hidden = rows.some((row) => !row.hidden);
        });
        group.append(search);
      }
      list.addEventListener("change", ({ target }) => {
        if (target.checked) selected.set(target.value, options.get(target.value));
        else selected.delete(target.value);
        updateCount();
      });
      updateCount();
      group.append(list);
      grid.append(group);
    }
    footer.prepend(button("清空全部", () => resets.forEach((reset) => reset()), "button subtle"));
    form.append(grid, footer);
    openModal("筛选调用", "", form);
    $("input[type=search]", form).focus();
  }

  function renderTokenTrend(trend) {
    const points = trend?.buckets || [];
    if (!points.length || !trend.known_fields) {
      const message = points.length ? "匹配的调用未记录 Token 用量。"
        : trend?.missing_time ? "匹配的调用缺少有效时间，无法绘制趋势。" : "当前筛选范围没有可绘制的调用。";
      replace("#usage-trend", el("p", "trend-message", message));
      return;
    }
    const svg = (name, attrs, text) => {
      const node = document.createElementNS("http://www.w3.org/2000/svg", name);
      Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, value));
      if (text !== undefined) node.textContent = text;
      return node;
    };
    const granularity = { hour: "按小时", day: "按日", month: "按月", year: "按年" }[trend.unit];
    const max = Math.max(1, ...points.map(p => p.input_tokens + p.output_tokens));
    const magnitude = 10 ** Math.floor(Math.log10(max));
    const ceiling = [1, 2, 4, 6, 8, 10].find(n => n * magnitude >= max) * magnitude;
    const axis = el("div", "trend-axis");
    [ceiling, ceiling / 2, 0].forEach(n => axis.append(el("span", "", shortNumber(n))));
    const plot = svg("svg", { class: "trend-plot", role: "group", "aria-label": "输入与输出 Token 堆叠柱状图，" + granularity + "，本地时间" });
    [0, 50, 100].forEach(y => plot.append(svg("line", { x1: 0, x2: "100%", y1: y + "%", y2: y + "%", class: "trend-gridline" })));
    const labels = svg("svg", { class: "trend-labels", "aria-hidden": "true" });
    const meta = [];
    if (trend.partial) meta.push(number(trend.partial) + " 次调用缺少完整用量，仅汇总已知值");
    if (trend.missing_time) meta.push(number(trend.missing_time) + " 次调用缺少有效时间");
    const readout = el("p", "trend-readout", meta.join(" · "));
    const step = 100 / points.length;
    const tickEvery = Math.max(1, Math.ceil((points.length - 1) / 4));
    points.forEach((p, i) => {
      const values = trendPointLabel(p, trend.unit) + "　·　本地时间";
      const group = svg("g", { class: "trend-point", tabindex: 0, role: "img", "aria-label": values });
      const slot = svg("svg", { x: i * step + "%", width: step + "%", height: "100%", "aria-hidden": "true" });
      let bottom = 100;
      for (const [type, count] of [["input", p.input_tokens], ["output", p.output_tokens]]) {
        const height = 100 * count / ceiling;
        bottom -= height;
        slot.append(svg("rect", { class: "trend-bar-" + type, y: bottom + "%", height: height + "%" }));
      }
      group.append(slot);
      group.append(svg("rect", { class: "trend-hit", x: i * step + "%", y: 0, width: step + "%", height: "100%" }));
      group.addEventListener("mouseenter", () => { readout.textContent = values; });
      group.addEventListener("mouseleave", () => { if (!plot.contains(document.activeElement)) readout.textContent = meta.join(" · "); });
      group.addEventListener("focus", () => { readout.textContent = values; });
      group.addEventListener("blur", () => { readout.textContent = meta.join(" · "); });
      plot.append(group);
      if ((i % tickEvery === 0 && (points.length - 1 - i >= tickEvery / 2 || i === 0)) || i === points.length - 1) {
        const label = trend.unit === "hour" ? p.period.slice(11, 16) : trend.unit === "day" ? p.period.slice(5) : p.period;
        const first = i === 0, last = i === points.length - 1;
        const single = points.length === 1;
        labels.append(svg("text", { x: (single ? 50 : first ? 0 : last ? 100 : (i + .5) * step) + "%",
          y: 15, "text-anchor": single ? "middle" : first ? "start" : last ? "end" : "middle" }, label));
      }
    });
    const chart = append(el("div", "trend-chart"), axis, plot, labels);
    replace("#usage-trend", chart, readout);
  }

  function changeUsagePage(page, delay = 0, keepSnapshot = false) {
    clearTimeout(usageDebounce);
    usageDebounce = null;
    usagePage = page;
    if (!keepSnapshot) {
      usageThrough = null;
      usageSnapshotBounds = null;
    }
    usageResult = null;
    usageRequest = null;
    renderStats("#usage-stats", {});
    if (!keepSnapshot) replace("#usage-trend", el("p", "trend-message", "正在查询用量…"));
    $("#usage-count").textContent = "";
    replace("#usage-events", notice("正在查询调用记录…"));
    for (const selector of ["#usage-export-button", "#usage-prev", "#usage-next"]) $(selector).disabled = true;
    if (delay) {
      usageDebounce = setTimeout(() => { usageDebounce = null; renderUsage(); }, delay);
    } else {
      renderUsage(keepSnapshot);
    }
  }

  async function renderUsage(keepSnapshot = false) {
    if (currentPage !== "usage" || !token) return;
    if (usageDebounce !== null || usageRequest) return;
    const params = new URLSearchParams({
      q: $("#usage-search").value.trim(), page: String(usagePage),
      trend_zone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
    });
    appendUsageSelections(params);
    const pinned = (keepSnapshot || usagePage > 1) && usageThrough !== null;
    const bounds = pinned ? usageSnapshotBounds : usageTimeBounds();
    if (bounds?.error) {
      replace("#usage-events", empty("时间范围无效", bounds.error));
      replace("#usage-trend", el("p", "trend-message", bounds.error));
      return;
    }
    if (bounds) {
      params.set("from", bounds.from);
      params.set("to", bounds.to);
    }
    if (pinned) params.set("through", String(usageThrough));
    usageRequest = params;
    try {
      const result = await api("/api/usage/events?" + params, undefined, 20000);
      if (usageRequest !== params) return;
      const previousTrend = usageResult?.trend;
      usageResult = result;
      usagePage = result.page;
      usageThrough = result.through;
      usageSnapshotBounds = bounds;
      const events = result.events;
      const filtered = bounds || ["q", "source", "status", "model", "provider"].some((key) => params.get(key));
      renderStats("#usage-stats", result.summary || (filtered ? {} : state.summary));
      if (!previousTrend || JSON.stringify(previousTrend) !== JSON.stringify(result.trend)) renderTokenTrend(result.trend);
      replace("#usage-events", events.length ? eventTable(events) : filtered ? empty("没有匹配的调用", "", clearUsageFilters, "清除全部筛选") : eventTable([]));
      $("#usage-count").textContent = `共 ${number(result.total)} 条记录 · 第 ${number(result.page)} / ${number(result.pages)} 页`;
      $("#usage-prev").disabled = result.page <= 1;
      $("#usage-next").disabled = result.page >= result.pages;
      $("#usage-export-button").disabled = !events.length;
    } catch (error) {
      if (usageRequest !== params) return;
      $("#usage-count").textContent = "调用记录查询失败";
      if (!usageResult) {
        replace("#usage-events", empty("无法读取调用记录", error.message, renderUsage, "重试"));
        replace("#usage-trend", el("p", "trend-message", "无法读取 Token 用量。"));
      }
    } finally {
      if (usageRequest === params) usageRequest = null;
    }
  }

  const networkStates = {
    disabled: ["已关闭", "neutral", "断网重连"], checking: ["检测中", "purple", "检测中"],
    online: ["互联网已连接", "good", "外网正常"], offline: ["互联网未连接", "warn", "外网断开"],
    portal: ["需要网页认证", "warn", "需认证"], reconnecting: ["正在重拨", "purple", "重拨中"],
    unavailable: ["暂时无法重拨", "warn", "检查网络"],
  };

  function openNetworkMonitor() {
    navigate("settings");
    $("#network-monitor-title").focus({ preventScroll: true });
    $("#network-monitor-panel").scrollIntoView({ block: "center" });
  }

  function renderNetworkShortcut(data) {
    const shortcut = $("#network-monitor-shortcut");
    const [, color, text] = networkStates[data?.state] || ["", "neutral", "断网重连"];
    shortcut.className = "button compact " + (color === "warn" ? "danger" : "subtle");
    $("span", shortcut).textContent = text;
    shortcut.title = "断网重连设置" + (data?.message ? " · " + data.message : "");
    shortcut.setAttribute("aria-label", "断网重连设置" + (data?.enabled ? "，" + text : ""));
  }

  function renderNetworkMonitor(data) {
    renderNetworkShortcut(data);
    const [label, color] = networkStates[data.state] || ["状态未知", "neutral"];
    const badge = $("#network-monitor-state");
    badge.className = "tag " + color;
    if (badge.textContent !== label) badge.textContent = label;
    const message = $("#network-monitor-message");
    if (message.textContent !== data.message) message.textContent = data.message || "";
    message.hidden = !data.message || (!data.settings_error && ["disabled", "online", "checking"].includes(data.state));
    $(".network-monitor-status dl").hidden = !data.enabled && !data.last_checked_at;
    $("#network-monitor-checked").textContent = date(data.last_checked_at);
    $("#network-monitor-attempt").textContent = date(data.last_attempt_at);
    $("#network-monitor-next").textContent = data.enabled && !data.next_check_at ? "进行中" : date(data.next_check_at);
    $("#network-monitor-target").textContent = data.target || "—";
    const warning = $("#network-monitor-target-error");
    warning.textContent = data.enabled && data.target_error || "";
    warning.hidden = !warning.textContent || warning.textContent === message.textContent;
    const retry = $("#network-monitor-retry");
    retry.hidden = !data.attempts;
    const scheduled = data.state === "offline" && Date.parse(data.retry_not_before) > Date.now();
    $("dd", retry).textContent = `${data.attempts || 0} 次` + (scheduled ? " · 最早重试时间 " + date(data.retry_not_before) : "");

    // Refresh short transitions without waiting for the next 15-second dashboard poll.
    clearTimeout(networkMonitorTimer);
    const delay = data.next_check_at ? Date.parse(data.next_check_at) - Date.now() + 500 : 1500;
    if (data.enabled && delay < 15000) {
      networkMonitorTimer = setTimeout(() => {
        if (currentPage === "settings" && !document.hidden && !sessionExpired) loadNetworkMonitor();
      }, Math.max(1500, delay));
    }

    const form = $("#network-monitor-form");
    const profiles = data.profiles || [];
    const profileError = $("#network-monitor-profile-help");
    profileError.textContent = data.profiles_error || (!profiles.length && data.enabled && !warning.textContent
      ? "未找到宽带连接，请先在 Windows 设置中创建 PPPoE 连接。" : "");
    profileError.hidden = !profileError.textContent || profileError.textContent === warning.textContent;
    const select = form.elements.profile;
    const selected = networkMonitorDirty ? select.value : data.profile || "";
    const choices = [["", "自动选择"], ...profiles.map(name => [name, name])];
    if (selected && !profiles.includes(selected)) choices.push([selected, selected + "（当前不可用）"]);
    if (select.options.length !== choices.length || choices.some(([value, text], i) =>
      select.options[i].value !== value || select.options[i].text !== text)) {
      select.replaceChildren(...choices.map(([value, text]) => new Option(text, value)));
    }
    select.value = selected;
    if (!networkMonitorDirty) {
      form.elements.enabled.checked = data.enabled;
      form.elements.interval_seconds.value = data.interval_seconds ?? 60;
    }
    $("#network-monitor-controls").disabled = false;
  }

  async function loadNetworkMonitor() {
    if ($("#network-monitor-form").getAttribute("aria-busy") === "true") return;
    clearTimeout(networkMonitorTimer);
    const request = ++networkMonitorRequest;
    try {
      const data = await api("/api/network-monitor", undefined, 15000);
      if (request === networkMonitorRequest) renderNetworkMonitor(data);
    } catch (error) {
      if (request !== networkMonitorRequest) return;
      const badge = $("#network-monitor-state");
      badge.className = "tag warn";
      badge.textContent = "读取失败";
      renderNetworkShortcut();
      $("#network-monitor-message").textContent = error.message;
      $("#network-monitor-message").hidden = false;
    }
  }

  function renderSettings() {
    replace("#local-info", kv([["程序版本", desktopInfo?.version || state.version], ["运行方式", desktopReady ? "独立桌面窗口" : "本地网页界面"], ["本地转发地址", state.proxy_origin], ["数据目录", state.data_dir || state.root], ["Codex App 配置目录", state.codex.home], ["Codex CLI 配置目录", state.codex_cli?.home], ["凭据存储", state.secret_storage || "Windows DPAPI（当前用户）"], ["元数据采集", "记录模型、强度、Token 和状态，不保存请求与回复正文。"]]));
    renderPriceList();
  }

  function renderPriceList() {
    const prices = state.settings.model_prices || {};
    const official = state.official_prices || {};
    const catalog = official.models || {};
    const usage = state.summary?.by_model || {};
    const active = new Set([...Object.keys(usage), ...Object.keys(prices),
      ...state.providers.flatMap(p => [p.model, ...arr(p.extra_models)])].filter(id => id && id !== "unknown"));
    const expanded = new Set($$("#price-list details[data-model][open]").map(node => node.dataset.model));
    const query = $("#price-search").value.trim().toLowerCase();
    const references = [...Object.keys(catalog), ...Object.keys(official.agentrouter || {})];
    if (official.auto_review) references.push("codex-auto-review");
    const models = [...new Set([...active, ...references])]
      .filter(id => id.toLowerCase().includes(query))
      .sort((a, b) => (usage[b]?.requests || 0) - (usage[a]?.requests || 0) || a.localeCompare(b, "en", { numeric: true }));
    const rateText = rate => `输入 ${money(rate.input, "—")} · 缓存读 ${money(rate.cached_input, "—")} · 输出 ${money(rate.output, "—")}`
      + (known(rate.write_30m) ? ` · 缓存写入 30 分钟 ${money(rate.write_30m)} / 12 小时 ${money(rate.write_12h)}` : "");
    const sourceLink = (label, url) => {
      const link = el("a", "", label);
      link.href = url; link.target = "_blank"; link.rel = "noopener noreferrer";
      return link;
    };
    const row = model => {
      const base = Object.hasOwn(official.aliases || {}, model) ? official.aliases[model] : model;
      const entry = Object.hasOwn(catalog, base) ? catalog[base] : null;
      const agent = Object.hasOwn(official.agentrouter || {}, model) && official.agentrouter[model];
      const any = Object.hasOwn(official.anyrouter || {}, model) && official.anyrouter[model];
      const review = model === "codex-auto-review" && official.auto_review;
      const saved = Object.hasOwn(prices, model) && prices[model];
      const custom = saved && ["input", "cached_input", "output"].some(k => known(saved[k])) ? saved : null;
      const rate = custom || entry?.short || agent;
      const origin = custom ? "自定义" : base !== model ? "折算" : entry?.vendor || (agent ? "分组参考" : review ? "Codex" : "未公布");
      const details = el("details", "price-item");
      details.dataset.model = model;
      details.open = expanded.has(model);
      const name = el("strong", "", model);
      name.title = model;
      const line = append(el("summary", "price-line"), name,
        tag(origin, custom ? "purple" : base !== model ? "good" : "neutral"));
      if (rate) {
        for (const key of ["input", "cached_input", "output"]) line.append(el("span", "", money(rate[key], "—")));
      } else {
        line.append(el("span", "price-condition", review ? "ChatGPT 登录免费" : "暂无公开单价"));
      }
      const info = el("div", "price-details");
      const source = (label, url, verified) => append(el("p"), sourceLink(label + " ↗", url),
        verified && el("span", "", "　核对日期 " + verified));
      if (custom) info.append(el("p", "", "自定义报价　" + rateText(custom)));
      if (entry) {
        if (base !== model) info.append(el("p", "", "参考模型　" + base + "（标准 API 单价折算）"));
        if (custom || known(entry.short.write_30m)) info.append(el("p", "", "标准 API　" + rateText(entry.short)));
        if (entry.threshold) info.append(el("p", "", `输入超过 ${number(entry.threshold)} Token 时，${rateText(entry.long)}`));
        if (entry.previous_rates) info.append(el("p", "", `${entry.effective} 之前　${rateText(entry.previous_rates)}`));
        if (entry.next_rates) info.append(el("p", "", `自 ${entry.effective} 起　${rateText(entry.next_rates)}`));
        info.append(source(entry.vendor + " 官方价目表", entry.source, official.verified));
      }
      if (review) info.append(el("p", "", review.note), source("OpenAI 自动审批说明", review.source, official.verified));
      if (agent) {
        append(info, el("p", "", "AgentRouter 1 倍分组参考　" + rateText(agent) + "（缓存单价未公布）"),
          model === "gemini-4-neon1" && el("p", "", "仅限 neon 和 test 分组。请按账号实际倍率自定义单价。"),
          source("AgentRouter 分组倍率", official.agentrouter_source, official.verified));
      }
      if (any) info.append(el("p", "", "AnyRouter 默认分组　" + rateText(any) + "（缓存单价未公布）"),
        source("AnyRouter 价目表", official.anyrouter_source, official.anyrouter_verified));
      if (!info.childElementCount) info.append(el("p", "", "未匹配到公开报价，可按服务商账单填写单价。"));
      details.append(line, info);
      const edit = button(custom ? "编辑" : "自定义", () => priceDialog(model, custom || {}), "button compact");
      edit.setAttribute("aria-label", edit.textContent + " " + model + " 单价");
      return append(el("div", "price-row"), details, edit);
    };
    if (!models.length) {
      replace("#price-list", el("div", "empty", query ? "没有匹配的模型" : "暂无报价"));
      return;
    }
    const fold = !query && active.size > 0;
    const rest = fold ? models.filter(name => !active.has(name)) : [];
    const rows = models.filter(name => !fold || active.has(name)).map(row);
    if (rest.length) {
      const more = el("details", "price-more");
      more.open = !!$("#price-list .price-more[open]");
      more.append(el("summary", "", `其他模型（${rest.length}）`), ...rest.map(row));
      rows.push(more);
    }
    replace("#price-list", rows);
  }

  function renderSync() {
    const sync = state.usage_sync;
    if (!sync) return;
    const running = sync.phase === "scanning" || sync.phase === "waiting";
    const parts = [];
    if (running) parts.push(sync.files && sync.phase === "scanning" ? `正在同步会话日志（${number(sync.processed)} / ${number(sync.files)} 个文件）` : "正在检查本机会话日志");
    else if (sync.phase === "error") parts.push("本次同步中断，将自动重试");
    else parts.push("上次同步 " + date(sync.last_completed));
    if (sync.files || !running) {
      parts.push(`发现 ${number(sync.codex_files)} 份 Codex 日志`);
      parts.push(sync.antigravity_files ? `${number(sync.antigravity_files)} 份 Antigravity 导出日志` : "未发现 Antigravity 导出日志");
    }
    if (sync.errors) parts.push(`${number(sync.errors)} 项读取失败，将自动重试`);
    if (sync.malformed) parts.push(`${number(sync.malformed)} 行格式异常`);
    const syncStatus = $("#usage-sync-status");
    syncStatus.hidden = !running && sync.phase !== "error" && !sync.errors && !sync.malformed;
    syncStatus.textContent = parts.join(" · ");
    const syncButton = $("#usage-sync-button");
    syncButton.title = syncStatus.textContent;
    syncButton.disabled = running;
  }

  function render() {
    if (!appearanceSaving) renderAppearance();
    renderUsageFilters();
    renderOverview();
    renderCodex();
    renderAgy();
    renderCheckins();
    renderSync();
    renderUsage();
    renderSettings();
    if (currentPage === "subagents") renderSubagents();
  }

  /* --- Subagent Hub (Member Monitor, Pool Whitelist, MCP Bridge) --- */

  const saActiveStatuses = new Set(["pending", "queued", "running", "waiting", "cancelling"]);
  const saStatusLabels = {
    running: "正在工作",
    waiting: "等待子任务",
    queued: "并发队列",
    pending: "尚未开始",
    cancelling: "正在中止",
    completed: "工作已完成",
    failed: "执行失败",
    cancelled: "已中止",
  };
  const saPermRank = { workspace_read: 1, workspace_write: 2, full_access: 3 };
  const saApiModeLabels = {
    codex_app: "Codex App · 后台执行",
    antigravity_app: "Antigravity App · 后台执行",
    codex_cli: "Codex Exec CLI 直连（本地监听）",
    codex_terminal: "Codex CLI 直连（可见终端，本地监听）",
    gemini_cli: "Gemini CLI 直连（本地监听）",
    responses: "OpenAI Responses（旧版）",
    chat: "OpenAI Chat（旧版）",
    gemini: "Gemini 原生（旧版）",
  };
  function saApiModeOptions(protocol) {
    const modes = protocol === "gemini" ? ["gemini_cli"] : ["codex_cli", "codex_terminal"];
    return modes.map(mode => [mode, saApiModeLabels[mode]]);
  }
  const saPermLabels = {
    none: "纯文本推理",
    read_only: "只读工作区",
    workspace_read: "工作区只读",
    workspace_write: "工作区修改",
    full_access: "完全访问 (Full Access)",
  };
  const saPermOptions = [
    ["workspace_read", "工作区只读"],
    ["workspace_write", "工作区修改（直接修改所选目录的真实文件）"],
    ["full_access", "完全访问（可在工作区外读写文件和执行命令，无需逐项审批）"],
  ];
  const saWorkspaceHelp = "写入会直接更改所选目录中的文件。选择正式仓库就会修改该仓库。系统不会复制整个工作区，取消或失败也不会自动回滚。";
  const saWritingModeShortLabels = {
    serial: "串行撰稿",
    parallel: "并发撰稿",
    single_pass: "整稿连贯",
  };
  const saExecutionModes = { autonomous: "自主执行", stage_by_stage: "逐阶段交接" };
  const saCompletionPolicies = { all: "全部成功", any: "至少一个成功", minimum: "指定成功数量", collect: "收集结果后交主 Agent" };
  const saPipelineStatusMeta = {
    pending: ["等待启动", "neutral"],
    running: ["正在运行", "purple"],
    waiting_confirm: ["旧版交接点", "warn"],
    awaiting_agent: ["待主 Agent 决策", "purple"],
    cancelling: ["正在中止", "warn"],
    completed: ["本轮完成", "good"],
    completed_with_warnings: ["已完成，需复核", "warn"],
    failed: ["执行失败", "bad"],
    cancelled: ["已中止", "neutral"],
  };
  const saTaskCategories = ["coding", "research", "writing", "drawing", "general"];
  const saTaskCategoryLabels = {
    coding: "编程与代码工程",
    research: "技术分析与检索",
    writing: "写作与翻译润色",
    drawing: "画图与图表制作",
    general: "其他常规任务",
  };
  const saTaskCategoryOptions = [
    ["coding", "编程与代码工程（开发、代码审查、调试）"],
    ["research", "技术分析与检索（架构分析、代码与资料检索）"],
    ["writing", "写作与翻译润色（文档、论文、文本翻译润色）"],
    ["drawing", "画图与图表制作（统计图、架构图、SVG/PPT 插图）"],
    ["general", "其他常规任务"],
  ];
  const saStepLabels = { status: "状态", model_call: "推理", tool_call: "工具", retry: "重试", failover: "切换", isolation: "隔离", verify: "验证", output: "输出", error: "错误" };
  const saFormatLabels = {
    sanitized_ok: ["已隔离摘要", "good"],
    native_passthrough: ["纯原生直通 · 原文已归档", "good"],
    repaired_via_subagent: ["自动补修摘要", "good"],
    quarantined_unstructured: ["未按格式输出 · 原文已隔离", "warn"],
    bypassed: ["未启用隔离", "neutral"],
  };

  function saElapsedText(run) {
    const startRaw = run.started_at || run.created_at;
    if (!startRaw) return "";
    const startMs = Date.parse(startRaw);
    if (!Number.isFinite(startMs)) return "";
    const active = saActiveStatuses.has(run.status);
    const endMs = active ? Date.now() : (Date.parse(run.finished_at || "") || startMs);
    const diffSec = Math.max(0, Math.floor((active ? endMs - startMs : Date.now() - endMs) / 1000));
    if (active) {
      if (diffSec < 5) return "刚刚";
      if (diffSec < 60) return diffSec + " 秒";
      if (diffSec < 3600) return Math.floor(diffSec / 60) + " 分钟";
      return Math.floor(diffSec / 3600) + " 小时";
    }
    if (diffSec < 60) return "刚刚";
    if (diffSec < 3600) return Math.floor(diffSec / 60) + " 分钟";
    if (diffSec < 86400) return Math.floor(diffSec / 3600) + " 小时";
    return Math.floor(diffSec / 86400) + " 天";
  }

  function saRoleClass(role) {
    const lower = String(role || "").toLowerCase();
    if (lower.includes("steward") || lower.includes("captain") || lower.includes("plan")) return "role-steward";
    if (lower.includes("research") || lower.includes("analyst") || lower.includes("explore")) return "role-researcher";
    if (lower.includes("review") || lower.includes("audit") || lower.includes("check")) return "role-reviewer";
    return "role-builder";
  }

  function saVendorMark(protocol) {
    return protocol === "gemini" ? ["✦", "gemini"] : ["◎", "openai"];
  }

  function startSubagentTicker() {
    if (subagentsState.tickerTimer) return;
    subagentsState.tickerTimer = setInterval(() => {
      if (currentPage !== "subagents" || document.hidden) return;
      const hasActive = subagentsState.runs.some((r) => saActiveStatuses.has(r.status));
      if (hasActive) {
        renderSubagentRoster();
        for (const output of $$("[data-research-elapsed]")) {
          const run = subagentsState.runs.find(r => r.id === output.dataset.researchElapsed);
          if (run) output.textContent = researchDuration(run);
        }
      }
      if (!$("#sa-pipeline-pane").hidden) {
        const expired = arr(subagentsState.researchPipelines?.research?.tasks).filter(t => t.deadline && Date.parse(t.deadline) <= Date.now()).map(t => t.id).join(",");
        if (expired !== researchView.expired) {
          researchView.expired = expired;
          renderResearchPipelines();
        }
      }
    }, 1000);
  }

  function stopSubagentTicker() {
    if (subagentsState.tickerTimer) {
      clearInterval(subagentsState.tickerTimer);
      subagentsState.tickerTimer = null;
    }
  }

  function disconnectSubagentStream() {
    if (subagentsState.reconnectTimer) {
      clearTimeout(subagentsState.reconnectTimer);
      subagentsState.reconnectTimer = null;
    }
    if (subagentsState.streamAbort) {
      subagentsState.streamAbort.abort();
      subagentsState.streamAbort = null;
    }
    subagentsState.streamConnected = false;
  }

  function updateSubagentStreamPill() {
    const pill = $("#sa-stream-indicator");
    if (!pill) return;
    pill.textContent = subagentsState.streamConnected ? "实时同步" : "重连中";
    pill.classList.toggle("offline", !subagentsState.streamConnected);
  }

  async function loadSubagents() {
    if (!token) return;
    const reqGen = ++subagentsState.listGen;
    const data = await api("/api/subagents/state", undefined, 20000);
    if (reqGen !== subagentsState.listGen) return;
    subagentsState.deletedIds.clear();
    subagentsState.pool = arr(data.pool);
    subagentsState.hiddenPool = arr(data.hidden_pool);
    if (data.provider_groups) state.settings.provider_groups = data.provider_groups;
    subagentsState.domainPolicies = arr(data.domain_policies);
    subagentsState.availableSkills = arr(data.available_skills);
    subagentsState.runs = arr(data.runs);
    subagentsState.counts = data.counts || {};
    subagentsState.settings = data.settings || subagentsState.settings;
    subagentsState.mcp = data.mcp || state.subagent_mcp || null;
    if (data.research_pipelines) {
      subagentsState.researchPipelines = data.research_pipelines;
      const pList = arr(data.research_pipelines.summaries || data.research_pipelines.pipelines);
      if (!subagentsState.selectedPipelineId && pList.length) {
        subagentsState.selectedPipelineId = pList[0].id;
      } else if (subagentsState.selectedPipelineId && !pList.some((p) => p.id === subagentsState.selectedPipelineId)) {
        subagentsState.selectedPipelineId = pList[0]?.id || "";
      }
    }
    if (subagentsState.selectedRunId) {
      const stillExists = subagentsState.runs.some((r) => r.id === subagentsState.selectedRunId);
      if (stillExists) {
        renderSubagents();
        loadSubagentDetail(subagentsState.selectedRunId, true).catch(() => {});
      } else {
        subagentsState.selectedRunId = "";
        subagentsState.selectedDetail = null;
        subagentsState.detailLoading = false;
        renderSubagents();
      }
    } else {
      renderSubagents();
    }
  }

  async function loadSubagentDetail(runId, silent = false) {
    if (!runId || !token) return;
    const switching = subagentsState.selectedRunId !== runId;
    subagentsState.selectedRunId = runId;
    if (switching || (subagentsState.selectedDetail && subagentsState.selectedDetail.id !== runId)) {
      subagentsState.selectedDetail = null;
      subagentsState.detailLoading = true;
      renderSubagentInspector();
    }
    renderSubagentRoster();
    const reqId = ++subagentsState.detailReqId;
    try {
      const data = await api("/api/subagents/run?id=" + encodeURIComponent(runId), undefined, 15000);
      if (reqId !== subagentsState.detailReqId || subagentsState.selectedRunId !== runId) return;
      subagentsState.detailLoading = false;
      subagentsState.selectedDetail = data.run || null;
      renderSubagentInspector();
    } catch (error) {
      if (reqId === subagentsState.detailReqId && subagentsState.selectedRunId === runId) {
        subagentsState.detailLoading = false;
        renderSubagentInspector();
      }
      if (!silent) showError(error);
    }
  }

  function applySubagentEvent(msg) {
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "snapshot" && msg.data) {
      subagentsState.listGen += 1;
      subagentsState.deletedIds.clear();
      subagentsState.pool = arr(msg.data.pool);
      if (msg.data.provider_groups) state.settings.provider_groups = msg.data.provider_groups;
      subagentsState.hiddenPool = arr(msg.data.hidden_pool);
      subagentsState.domainPolicies = arr(msg.data.domain_policies);
      if (msg.data.available_skills) subagentsState.availableSkills = arr(msg.data.available_skills);
      subagentsState.runs = arr(msg.data.runs);
      subagentsState.counts = msg.data.counts || {};
      subagentsState.settings = msg.data.settings || subagentsState.settings;
      subagentsState.mcp = msg.data.mcp || subagentsState.mcp;
      if (msg.data.research_pipelines) subagentsState.researchPipelines = msg.data.research_pipelines;
      if (subagentsState.selectedRunId) {
        const stillExists = subagentsState.runs.some((r) => r.id === subagentsState.selectedRunId);
        if (!stillExists) {
          subagentsState.selectedRunId = "";
          subagentsState.selectedDetail = null;
          subagentsState.detailLoading = false;
        } else {
          loadSubagentDetail(subagentsState.selectedRunId, true).catch(() => {});
        }
      }
      renderSubagents();
      return;
    }
    if (msg.type === "run_deleted" && msg.data?.run_id) {
      subagentsState.listGen += 1;
      const delId = msg.data.run_id;
      subagentsState.deletedIds.add(delId);
      subagentsState.runs = subagentsState.runs.filter((r) => r.id !== delId);
      if (subagentsState.selectedRunId === delId) {
        subagentsState.selectedRunId = "";
        subagentsState.selectedDetail = null;
        subagentsState.detailLoading = false;
        renderSubagentInspector();
      }
      renderSubagentRoster();
      renderSubagentLiveStatus();
      return;
    }
    if (msg.type === "run_updated" && msg.data?.id) {
      subagentsState.listGen += 1;
      const incoming = msg.data;
      if (subagentsState.deletedIds.has(incoming.id)) return;
      const idx = subagentsState.runs.findIndex((r) => r.id === incoming.id);
      if (idx >= 0) subagentsState.runs[idx] = incoming;
      else subagentsState.runs.unshift(incoming);
      if (subagentsState.selectedRunId === incoming.id) {
        loadSubagentDetail(incoming.id, true).catch(() => {});
      }
      renderSubagentRoster();
      renderSubagentLiveStatus();
      if (incoming.pipeline_id === subagentsState.selectedPipelineId && !$("#sa-pipeline-pane").hidden) renderResearchPipelines();
      return;
    }
    if (msg.type === "step_added" && msg.data?.run_id && msg.data.run_id === subagentsState.selectedRunId) {
      loadSubagentDetail(msg.data.run_id, true).catch(() => {});
      return;
    }
    if (msg.type === "research_updated" && msg.data) {
      const rp = subagentsState.researchPipelines ??= { modules: [], templates: [], pipelines: [], pool_summary: {} };
      const incoming = arr(msg.data.tasks)[0];
      if (incoming && !arr(rp.research?.tasks).length) researchView.taskId = incoming.id;
      rp.research = msg.data;
      renderResearchPipelines();
      return;
    }
    if (msg.type === "pipeline_updated" && msg.data?.id) {
      const rp = subagentsState.researchPipelines || { modules: [], templates: [], pipelines: [], pool_summary: {} };
      const list = arr(rp.pipelines);
      const idx = list.findIndex((p) => p.id === msg.data.id);
      if (idx >= 0) list[idx] = msg.data;
      else list.unshift(msg.data);
      rp.pipelines = list;
      if (Array.isArray(rp.summaries)) {
        const pos = rp.summaries.findIndex(p => p.id === msg.data.id);
        if (pos < 0) rp.summaries.unshift(msg.data);
        else rp.summaries[pos] = msg.data;
      }
      if (!subagentsState.selectedPipelineId) subagentsState.selectedPipelineId = msg.data.id;
      renderResearchPipelines();
      renderSubagentLiveStatus();
      return;
    }
    if (msg.type === "pipeline_deleted" && msg.data?.pipeline_id) {
      const rp = subagentsState.researchPipelines;
      if (rp) {
        rp.pipelines = arr(rp.pipelines).filter((p) => p.id !== msg.data.pipeline_id);
        if (rp.summaries) rp.summaries = rp.summaries.filter(p => p.id !== msg.data.pipeline_id);
        if (subagentsState.selectedPipelineId === msg.data.pipeline_id) {
          subagentsState.selectedPipelineId = rp.pipelines[0]?.id || "";
        }
      }
      renderResearchPipelines();
      renderSubagentLiveStatus();
      return;
    }
    if (msg.type === "pool_updated" || msg.type === "runs_cleared" || msg.type === "pipeline_templates_updated") {
      loadSubagents().catch(() => {});
    }
  }

  async function connectSubagentStream() {
    if (!token || currentPage !== "subagents" || document.hidden) return;
    disconnectSubagentStream();
    const controller = new AbortController();
    subagentsState.streamAbort = controller;
    try {
      const response = await fetch("/api/subagents/stream", {
        headers: { "X-Agent-Switch-Token": token },
        signal: controller.signal,
        credentials: "omit",
        cache: "no-store",
      });
      if (!response.ok || !response.body) throw new Error("SSE stream unavailable");
      subagentsState.streamConnected = true;
      updateSubagentStreamPill();
      const reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let boundary;
        while ((boundary = buffer.indexOf("\n\n")) !== -1) {
          const block = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          const dataLines = block.split(/\r?\n/).filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart());
          if (!dataLines.length) continue;
          try { applySubagentEvent(JSON.parse(dataLines.join("\n"))); } catch (_) {}
        }
      }
    } catch (_) {
      if (controller.signal.aborted) return;
    } finally {
      if (subagentsState.streamAbort === controller) {
        subagentsState.streamConnected = false;
        updateSubagentStreamPill();
        if (currentPage === "subagents" && !document.hidden) {
          subagentsState.reconnectTimer = setTimeout(() => connectSubagentStream(), 3000);
        }
      }
    }
  }

  function renderSubagentLiveStatus() {
    const enabledNodes = subagentsState.pool.filter((n) => n.enabled);
    const activeRuns = subagentsState.runs.filter((r) => saActiveStatuses.has(r.status)).length;
    const pipes = arr(subagentsState.researchPipelines?.summaries || subagentsState.researchPipelines?.pipelines);
    const activePipes = pipes.filter((p) => ["pending", "running", "awaiting_agent", "waiting_confirm", "cancelling"].includes(p.status)).length;
    const badge = $("#sa-pool-enabled-badge");
    if (badge) badge.textContent = enabledNodes.length ? `(${enabledNodes.length})` : "";
    const pipeBadge = $("#sa-pipeline-active-badge");
    if (pipeBadge) pipeBadge.textContent = activePipes ? `(${activePipes})` : "";
    const statusText = enabledNodes.length
      ? `已启用 ${enabledNodes.length} 个节点 · ${activeRuns} 个子任务运行中` + (activePipes ? ` · ${activePipes} 条流水线进行中` : "")
      : "尚未勾选可用节点";
    replace("#sa-live-status", el("span", "switch-secondary", statusText));
    const dispatchBtn = $("#sa-dispatch-button");
    if (dispatchBtn) dispatchBtn.disabled = enabledNodes.length === 0;
  }

  function buildSubagentTree(runs) {
    const byId = new Map(runs.map((r) => [r.id, r]));
    const children = new Map();
    const roots = [];
    for (const run of runs) {
      if (run.parent_id && byId.has(run.parent_id)) {
        const list = children.get(run.parent_id) || [];
        list.push(run);
        children.set(run.parent_id, list);
      } else {
        roots.push(run);
      }
    }
    const flattened = [];
    function walk(node, depth) {
      flattened.push({ run: node, depth });
      const kids = (children.get(node.id) || []).slice().sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)));
      for (const kid of kids) walk(kid, Math.min(depth + 1, 3));
    }
    for (const root of roots) walk(root, 0);
    return flattened;
  }

  function subagentMemberRow(run, depth) {
    const [vendorGlyph, vendorCls] = saVendorMark(run.protocol);
    const avatarWrap = el("div", "sa-avatar-wrap");
    const avatar = el("div", "sa-avatar " + saRoleClass(run.role), (run.role || "W").slice(0, 1).toUpperCase());
    const vBadge = el("span", "sa-vendor-badge " + vendorCls, vendorGlyph);
    const dot = el("span", "sa-status-dot " + (run.status || "pending"));
    append(avatarWrap, avatar, vBadge, dot);

    const pill = el("span", "sa-model-pill");
    pill.append(el("span", "sa-pill-main", run.model || run.provider_name || "未指定"));
    if (run.effort) {
      pill.append(el("span", "sa-pill-effort" + (run.effort === "high" ? " high" : ""), run.effort));
    }

    const top = append(
      el("div", "sa-member-top"),
      el("span", "sa-member-title", `${run.role || "Worker"} · ${run.title || "未命名任务"}`),
      pill,
    );
    const stateLabel = el("span", "sa-state-label " + (run.status || "pending"), saStatusLabels[run.status] || run.status);
    const actionText = run.current_action && run.current_action !== saStatusLabels[run.status]
      ? "· " + run.current_action
      : (run.provider_name ? "· " + run.provider_name : "");
    const statusWrap = append(el("span", "sa-member-status-wrap"), stateLabel, actionText ? el("span", "sa-member-action", actionText) : null);
    const meta = append(el("div", "sa-member-meta"), statusWrap, el("span", "sa-member-time", saElapsedText(run)));

    const row = el("button", "sa-member" + (depth > 0 ? " sa-depth-" + depth : "") + (subagentsState.selectedRunId === run.id ? " selected" : ""));
    row.type = "button";
    append(row, avatarWrap, append(el("div", "sa-member-copy"), top, meta));
    row.addEventListener("click", () => loadSubagentDetail(run.id));
    return row;
  }

  function renderSubagentRoster() {
    const mcp = subagentsState.mcp || state.subagent_mcp || {};
    // App and CLI share a source. Keep active tasks visible when a client is hidden.
    const shown = [];
    for (const client of mcpClients.filter(c => !c.source)) {
      const group = mcpClients.filter(c => (c.source || c.key) === client.key);
      const active = subagentsState.runs.filter(r => r.client_source === client.key && saActiveStatuses.has(r.status)).length;
      if (!active && !group.some(visibleClient)) continue;
      const connected = group.some(c => mcp[c.key]?.state === "connected");
      const sub = active ? `正在调度 ${active} 个子任务` : connected ? "已接入 MCP · 空闲" : "未接入 MCP";
      shown.push({ ...client, name: client.title.replace(/ App$/, ""), active, connected, sub });
    }
    $("#sa-roster-orchestrators").hidden = !shown.length;
    replace("#sa-roster-orchestrators", shown.map((o) => {
      const avWrap = el("div", "sa-avatar-wrap");
      const av = el("div", "sa-avatar");
      const img = el("img");
      img.src = o.logo;
      img.alt = "";
      av.append(img);
      append(avWrap, av, el("span", "sa-vendor-badge " + o.vendor, o.glyph), el("span", "sa-status-dot " + (o.active ? "running" : o.connected ? "completed" : "cancelled")));
      const pill = append(el("span", "sa-model-pill"), el("span", "sa-pill-main", o.connected ? "MCP 已就绪" : "待接入"));
      const top = append(el("div", "sa-orch-top"), el("span", "sa-orch-name", o.name), pill);
      return append(el("div", "sa-orch-row"), avWrap, append(el("div", "sa-orch-copy"), top, el("div", "sa-orch-sub", o.sub)));
    }));

    const runs = subagentsState.runs;
    const running = runs.filter((r) => r.status === "running").length;
    const waiting = runs.filter((r) => r.status === "waiting").length;
    const queued = runs.filter((r) => r.status === "queued").length;
    const pending = runs.filter((r) => r.status === "pending").length;
    const idleNodes = subagentsState.pool.filter((n) => n.enabled && n.active_runs === 0 && n.healthy).length;
    const stripItems = [
      ["running", `${running} 正在工作`],
      ["waiting", `${waiting} 等待中`],
      ["queued", `${queued} 排队中`],
      ...(pending ? [["pending", `${pending} 尚未开始`]] : []),
      ["idle", `${idleNodes} 空闲节点`],
    ];
    replace("#sa-roster-summary", stripItems.map(([cls, text]) => append(el("span", "sa-stat-chip " + cls), el("i"), document.createTextNode(text))));

    if (!runs.length) {
      replace("#sa-roster-tree", el("div", "sa-roster-empty", "暂无成员"));
      return;
    }

    const existingDetails = $("#sa-roster-tree .sa-collapsed");
    if (existingDetails) subagentsState.finishedGroupOpen = existingDetails.open;
    const renderGen = ++subagentsState.rosterGen;

    const activeTreeRuns = runs.filter((r) => saActiveStatuses.has(r.status));
    const activeRoots = new Set(activeTreeRuns.map((r) => r.root_id));
    const foreground = runs.filter((r) => activeRoots.has(r.root_id));
    const finishedOnly = runs.filter((r) => !activeRoots.has(r.root_id));

    const nodes = [];
    if (foreground.length) {
      for (const item of buildSubagentTree(foreground)) nodes.push(subagentMemberRow(item.run, item.depth));
    } else if (finishedOnly.length) {
      nodes.push(el("div", "sa-idle-banner", "暂无运行中的成员"));
    }
    if (finishedOnly.length) {
      const doneOk = finishedOnly.filter((r) => r.status === "completed").length;
      const doneFail = finishedOnly.filter((r) => r.status === "failed").length;
      const summaryBits = [`已结束的成员 · ${finishedOnly.length}`];
      if (doneOk || doneFail) {
        summaryBits.push(`（成功 ${doneOk}` + (doneFail ? ` / 失败 ${doneFail}` : "") + "）");
      }
      const details = el("details", "sa-collapsed");
      details.open = !!subagentsState.finishedGroupOpen;
      details.addEventListener("toggle", () => {
        if (renderGen === subagentsState.rosterGen && details.isConnected) {
          subagentsState.finishedGroupOpen = details.open;
        }
      });
      details.append(el("summary", "", summaryBits.join("")));
      const list = el("div", "sa-collapsed-list");
      for (const item of buildSubagentTree(finishedOnly)) list.append(subagentMemberRow(item.run, item.depth));
      details.append(list);
      nodes.push(details);
    }
    replace("#sa-roster-tree", nodes);
  }

  function renderSubagentInspector() {
    const matchedDetail = subagentsState.selectedDetail && subagentsState.selectedDetail.id === subagentsState.selectedRunId
      ? subagentsState.selectedDetail
      : null;
    const summaryRun = subagentsState.selectedRunId
      ? subagentsState.runs.find((r) => r.id === subagentsState.selectedRunId)
      : null;
    const run = matchedDetail || summaryRun;
    if (!run) {
      const enabledCount = subagentsState.pool.filter((n) => n.enabled).length;
      replace("#sa-detail-content", empty(
        subagentsState.runs.length ? "选择成员查看详情" : enabledCount ? "暂无任务" : "尚未启用节点",
        "",
        () => enabledCount ? subagentDispatchDialog() : selectContentTab($("#sa-pool-tab")),
        enabledCount ? "手动派发任务" : "前往节点池",
      ));
      return;
    }
    const isActive = saActiveStatuses.has(run.status);
    const isCancelling = run.status === "cancelling";
    const hasVerdictWarn = run.status === "completed" && run.delivery_verdict === "completed_with_warnings";
    const isVerified = run.status === "completed" && run.delivery_verdict === "verified";
    const statusKind = hasVerdictWarn ? "warn" : run.status === "completed" ? "good" : run.status === "failed" ? "bad" : run.status === "running" ? "purple" : run.status === "waiting" || run.status === "queued" || isCancelling ? "warn" : "neutral";
    const statusLabelText = hasVerdictWarn ? "已完成（含审计/验证告警）" : isVerified ? "验收通过" : (saStatusLabels[run.status] || run.status);
    const actions = el("div", "heading-actions");
    const targetRunId = run.id;
    if (isActive) {
      const cancelBtn = button(isCancelling ? "正在中止…" : "中止任务", (_, b) => busy(b, async () => {
        const res = await api("/api/subagents/cancel", { id: targetRunId });
        toast(res.message);
        await loadSubagentDetail(targetRunId, true);
      }, "中止中"), "button danger compact");
      if (isCancelling || subagentsState.detailLoading) cancelBtn.disabled = true;
      actions.append(cancelBtn);
    } else {
      const retryBtn = button("立即重试", (_, b) => busy(b, async () => {
        const res = await api("/api/subagents/retry", { id: targetRunId });
        toast(res.message);
        await loadSubagents();
        if (res.run?.id) await loadSubagentDetail(res.run.id, true);
      }, "重试中"), "button primary compact");
      const iso = run.isolation && typeof run.isolation === "object" ? run.isolation : null;
      const editBtn = button("编辑重跑", () => subagentDispatchDialog({
        title: run.title, prompt: run.prompt, role: run.role, node_id: run.node_id,
        model: run.model, effort: run.effort,
        task_category: run.task_category || "coding",
        exclude_domains: arr(run.exclude_domains).join(", "),
        skills: arr(run.skills),
        permission_mode: run.permission_mode, workspace_dir: run.workspace_dir,
        output_isolation: run.output_isolation !== false,
        baseline_assumptions: arr(iso?.baseline_assumptions).join("\n"),
        allowed_paths: arr(iso?.allowed_paths).join("\n"),
        verification_commands: arr(iso?.verification_commands).join("\n"),
      }), "button compact");
      const delBtn = button("删除", (_, b) => busy(b, async () => {
        const res = await api("/api/subagents/delete", { id: targetRunId });
        toast(res.message);
        subagentsState.deletedIds.add(targetRunId);
        if (subagentsState.selectedRunId === targetRunId) {
          subagentsState.selectedRunId = "";
          subagentsState.selectedDetail = null;
        }
        await loadSubagents();
      }, "删除中"), "button danger compact");
      if (subagentsState.detailLoading) {
        retryBtn.disabled = true;
        editBtn.disabled = true;
        delBtn.disabled = true;
      }
      if (!saPermRank[run.permission_mode]) {
        retryBtn.disabled = true;
        retryBtn.title = "原权限已停用。请使用「编辑重跑」选择新的任务权限。";
      }
      if (run.pipeline_id) actions.append(tag("科研任务由主 Agent 接续", "purple"));
      else actions.append(retryBtn, editBtn, delBtn);
    }
    const head = append(
      el("div", "sa-detail-head"),
      append(
        el("div"),
        el("h3", "", `${run.role || "Worker"} · ${run.title || "未命名任务"}`),
        append(
          el("div", "sa-detail-sub"),
          tag(statusLabelText, statusKind),
          el("span", "", `来源：${({ antigravity: "Antigravity MCP", codex: "Codex MCP", devin: "Devin MCP", ui: "手动派发", mcp: "MCP 客户端" })[run.client_source] || run.client_source}`),
          el("span", "", `创建于 ${date(run.created_at)}`),
          run.client_source === "ui" && button("复制任务 ID", async (_, b) => {
            try {
              await navigator.clipboard.writeText(targetRunId);
              toast("任务 ID 已复制，可发给主 Agent 查询结果。");
            } catch {
              b.replaceWith(el("code", "sa-run-id", targetRunId));
              toast("无法访问剪贴板，请手动复制任务 ID。", "warning");
            }
          }, "button subtle compact"),
        ),
      ),
      actions,
    );

    const tokenText = (known(run.input_tokens) || known(run.output_tokens))
      ? `入 ${number(run.input_tokens)} / 出 ${number(run.output_tokens)}` + (run.reasoning_tokens ? `（推理 ${number(run.reasoning_tokens)}）` : "")
      : "—";
    const modelAndEffort = `${saApiModeLabels[run.api_mode] || run.api_mode || run.protocol} · ${appModelLabel(run.model) || "—"}` + (run.effort ? ` (${run.effort})` : "（默认强度）");
    const iso = run.isolation && typeof run.isolation === "object" ? run.isolation : null;
    const isoEnabled = Boolean(run.output_isolation && iso?.enabled);
    const fmtEntry = saFormatLabels[run.format_status] || (isoEnabled ? ["已开启隔离", "purple"] : ["未启用隔离", "neutral"]);
    const catDisplay = (run.task_category ? (saTaskCategoryLabels[run.task_category] || run.task_category) : "未指定")
      + (arr(run.skills).length ? ` · Skill: ${arr(run.skills).join(", ")}` : "")
      + (arr(run.exclude_domains).length ? ` · 排除 ${arr(run.exclude_domains).join(", ")}` : "");
    const facts = [
      ["执行节点", run.provider_name || run.node_id],
      ["协议 / 模型 / 强度", modelAndEffort],
      ["任务分类 / 权限", `${catDisplay} · ${saPermLabels[run.permission_mode] || run.permission_mode || "未记录"}`],
      ["耗时 / HTTP", `${known(run.latency_ms) ? number(run.latency_ms) + " ms" : saElapsedText(run)} · HTTP ${display(run.http_status, "—")}`],
      ["Token 用量", tokenText],
      ["输出隔离 / 切换", fmtEntry[0] + (run.failover_from ? ` · 切换自 ${run.failover_from}` : "")],
    ];
    const factsGrid = el("div", "sa-detail-facts");
    for (const [k, v] of facts) {
      factsGrid.append(append(el("div"), el("small", "", k), el("strong", "", display(v, "—"))));
    }

    const parts = [head, factsGrid];
    if (run.error_message) parts.push(notice(run.error_message, "danger"));

    if (isoEnabled && (iso.delivery_summary || iso.native_excerpt || iso.unstructured_notice || iso.scope_audit || iso.verification_report)) {
      const card = el("div", "sa-iso-card");
      card.append(append(
        el("div", "sa-iso-head"),
        el("strong", "", "输出隔离与审计摘要（主 Agent 可查询）"),
        tag(fmtEntry[0], fmtEntry[1]),
      ));
      const ds = iso.delivery_summary;
      if (ds) {
        if (ds.summary) card.append(el("p", "sa-iso-summary", ds.summary));
        if (ds.self_check) card.append(el("div", "sa-iso-meta", "自检说明：" + ds.self_check));
        const assumptions = arr(ds.assumption_changes);
        if (assumptions.length) {
          card.append(notice("假设 / 参数变更（" + assumptions.length + "）：" + assumptions.join("；"), "warning"));
        }
        const risks = arr(ds.open_risks);
        if (risks.length) {
          card.append(el("div", "sa-iso-meta", "遗留风险：" + risks.join("；")));
        }
      } else if (iso.native_excerpt) {
        card.append(el("div", "sa-iso-meta", "原文已归档，主 Agent 查询时默认获取以下摘录"));
        card.append(el("p", "sa-iso-summary", iso.native_excerpt));
      } else if (iso.unstructured_notice) {
        card.append(notice("模型未提供结构化摘要，原始回复已在本地保存。主 Agent 可按需读取原文。", "warning"));
      }

      const sa = iso.scope_audit;
      if (sa && sa.git_available) {
        const changed = arr(sa.actual_changed_files);
        const unclaimed = arr(sa.unclaimed_changes);
        const outOfScope = arr(sa.out_of_scope_files);
        const auditBits = [`Git 实际变动 ${changed.length} 个文件`];
        if (unclaimed.length) auditBits.push(`未声明改动 ${unclaimed.length} 个`);
        if (outOfScope.length) auditBits.push(`超出 allowed_paths ${outOfScope.length} 个`);
        const auditBox = append(el("div", "sa-iso-row"), el("strong", "", "范围审计："), el("span", "", auditBits.join(" · ")));
        card.append(auditBox);
        if (outOfScope.length) card.append(notice("越界修改文件：" + outOfScope.join(", "), "danger"));
        else if (unclaimed.length) card.append(notice("未在摘要中声明的改动：" + unclaimed.join(", "), "warning"));
      }

      const vr = iso.verification_report;
      if (vr && vr.configured) {
        const checks = arr(vr.checks);
        const vHead = append(
          el("div", "sa-iso-row"),
          el("strong", "", "独立本地验证："),
          tag(vr.all_passed ? "全部通过" : "存在失败", vr.all_passed ? "good" : "bad"),
        );
        card.append(vHead);
        const vList = el("ul", "sa-iso-list");
        for (const c of checks) {
          vList.append(el("li", "", `${c.passed ? "✓" : "✕"} ${c.command}（exit=${c.exit_code}, ${c.duration_ms}ms）`));
        }
        card.append(vList);
      }

      if (iso.quarantine?.dir) {
        card.append(el("div", "sa-iso-path", `隔离目录：${iso.quarantine.dir}（原文 ${number(iso.quarantine.full_message_chars || 0)} 字 / 推导 ${number(iso.quarantine.derivation_chars || 0)} 字）`));
      }
      parts.push(card);
    }

    parts.push(el("h4", "sa-section-title", "执行时间线"));
    if (subagentsState.detailLoading && !matchedDetail) {
      parts.push(el("p", "muted", "正在加载成员详情与步骤记录…"));
    } else {
      const steps = [...arr(run.steps)].reverse();
      if (steps.length) {
        const timeline = el("div", "sa-timeline");
        for (const step of steps) {
          timeline.append(append(
            el("div", "sa-step"),
            el("span", "sa-step-kind " + (step.kind || "status"), saStepLabels[step.kind] || step.kind),
            el("strong", "", step.title || ""),
            el("span", "sa-member-time", date(step.created_at, { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })),
            step.detail ? el("div", "sa-step-detail", step.detail) : null,
          ));
        }
        parts.push(timeline);
      } else {
        parts.push(el("p", "muted", "等待步骤事件上报…"));
      }
    }

    if (run.result_text) {
      if (isoEnabled) {
        const rawFold = el("details", "sa-raw-fold");
        rawFold.append(
          el("summary", "", "查看隔离原文"),
          el("pre", "code-block", run.result_text),
        );
        parts.push(rawFold);
      } else {
        parts.push(el("h4", "sa-section-title", "返回结果"));
        parts.push(el("pre", "code-block", run.result_text));
      }
    }
    parts.push(el("h4", "sa-section-title", "任务提示词（Prompt）"));
    parts.push(el("pre", "code-block", run.prompt || ""));
    replace("#sa-detail-content", parts);
  }

  function renderSubagentPool() {
    const pool = subagentsState.pool;
    const hidden = sortedList(subagentsState.hiddenPool, "pool");
    const restrictedCount = arr(subagentsState.domainPolicies).filter((d) => d.restricted).length;
    const domainBadge = $("#sa-domain-policy-badge");
    if (domainBadge) domainBadge.textContent = restrictedCount ? `(${restrictedCount})` : "";
    $("#sa-pool-count").textContent = `${pool.filter((n) => n.enabled).length} / ${pool.length} 已启用` + (hidden.length ? ` · 已移出 ${hidden.length} 个` : "");
    if (!pool.length) {
      replace("#sa-pool-list", empty(hidden.length ? "暂无可用节点" : "尚未添加节点", "", () => subagentEndpointDialog(), "添加公益站节点"));
    } else {
      const renderNode = node => {
        const row = el("article", "switch-row" + (node.enabled ? " is-active" : ""));
        const isApp = node.source_kind === "app";
        const sourceLabel = isApp ? "当前账号" : node.source_kind === "endpoint" ? "独立公益站" : (node.source_client === "codex" ? "复用 Codex 服务商" : "复用 Antigravity 服务商");
        const badgeText = node.unavailable_reason ? "不可用" : node.healthy ? sourceLabel : `冷却中 (${node.cooldown_remaining}s)`;
        const identity = switchIdentity(node.name, isApp ? "独立后台会话" : node.base_url, badgeText, node.protocol);
        const tagsText = node.tags?.length ? " · 标签：" + node.tags.join(", ") : "";
        const domainRuleText = node.domain_policy?.restricted ? ` · 域名限制：${node.domain_policy.summary}` : "";
        const reserveText = node.reserve_quota_usd > 0
          ? ` · 保底 $${node.reserve_quota_usd}` + (known(node.known_balance_usd) ? `（当前 $${node.known_balance_usd}${node.reserve_blocked ? " · 已护底停接自动路由" : ""}）` : "")
          : "";
        const permText = node.permission_review_required ? "旧权限已停用，请在策略中重新选择" : saPermLabels[node.max_permission_mode];
        const modelCount = arr(node.available_models).length;
        const modelSummary = isApp ? [appModelLabel(node.model), node.effort].filter(Boolean).join(" · ")
          : modelCount > 1 ? `${node.model}（已同步 ${modelCount} 个模型，#1 出战）` : node.model;
        const meta = append(
          el("div", "switch-row-meta"),
          el("strong", "", `${modelSummary} · ${saApiModeLabels[node.api_mode] || node.api_mode}`),
          el("span", "", `并发 ${node.active_runs ?? 0}/${node.max_concurrency}${node.queued_runs ? `（排队 ${node.queued_runs}）` : ""} · 优先级 ${node.priority} · 上限：${permText}${reserveText}${domainRuleText}${tagsText}`),
        );

        if (node.unavailable_reason) meta.append(el("span", "warning-inline", node.unavailable_reason));
        const toggleLabel = el("label", "sa-pool-toggle" + (node.enabled ? " enabled" : ""));
        const checkbox = el("input");
        checkbox.type = "checkbox";
        checkbox.checked = node.configured_enabled ?? node.enabled;
        checkbox.disabled = Boolean(node.permission_review_required || (node.unavailable_reason && !checkbox.checked));
        checkbox.setAttribute("aria-label", `允许将 ${node.name} 作为 Subagent 调用`);
        checkbox.addEventListener("change", async () => {
          checkbox.disabled = true;
          try {
            const res = await api("/api/subagents/pool/update", { node_id: node.node_id, enabled: checkbox.checked });
            subagentsState.pool = arr(res.pool);
            if (res.hidden_pool) subagentsState.hiddenPool = arr(res.hidden_pool);
            if (res.domain_policies) subagentsState.domainPolicies = arr(res.domain_policies);
            renderSubagents();
            toast(checkbox.checked ? `已启用「${node.name}」加入 Subagent 池。` : `已停用「${node.name}」。`);
          } catch (error) {
            checkbox.checked = !checkbox.checked;
            showError(error);
          } finally {
            checkbox.disabled = false;
          }
        });
        toggleLabel.append(checkbox, document.createTextNode(node.enabled ? "已允许调用" : "允许调用"));

        const actions = append(
          el("div", "card-actions"),
          toggleLabel,
          button("策略", () => subagentPolicyDialog(node), "button"),
        );
        if (node.cooldown_remaining > 0) {
          actions.append(button("解除冷却", (_, b) => busy(b, async () => {
            const res = await api("/api/subagents/pool/reset-cooldown", { node_id: node.node_id });
            subagentsState.pool = arr(res.pool);
            if (res.hidden_pool) subagentsState.hiddenPool = arr(res.hidden_pool);
            renderSubagents();
            toast(res.message);
          }, "重置中"), "button"));
        }
        if (node.source_kind === "endpoint") {
          actions.append(button("编辑", () => subagentEndpointDialog(node), "button"));
          actions.append(button("删除", () => subagentDeleteEndpointDialog(node), "button danger"));
        } else if (!isApp) {
          const hideBtn = button("移出调度池", (_, b) => busy(b, async () => {
            const res = await api("/api/subagents/pool/update", { node_id: node.node_id, hidden: true });
            subagentsState.pool = arr(res.pool);
            subagentsState.hiddenPool = arr(res.hidden_pool);
            if (res.domain_policies) subagentsState.domainPolicies = arr(res.domain_policies);
            renderSubagents();
            toast(res.message);
          }, "移出中"), "button subtle");
          hideBtn.title = "仅从 Subagent 调度列表移出，不会删除 Codex / Antigravity 中的供应商";
          actions.append(hideBtn);
        }
        row.append(append(el("div", "switch-row-line"), identity, meta, actions));
        return row;
      };
      replace("#sa-pool-list", groupedProviders(pool, "pool").map(entry =>
        entry.group ? providerGroupCard(entry, "pool", renderNode) : renderNode(entry)));
    }

    const existingHidden = $("#sa-pool-hidden .sa-hidden-pool");
    if (existingHidden) subagentsState.hiddenPoolOpen = existingHidden.open;
    if (!hidden.length) {
      replace("#sa-pool-hidden");
      return;
    }
    const details = el("details", "sa-hidden-pool");
    details.open = !!subagentsState.hiddenPoolOpen;
    details.addEventListener("toggle", () => {
      if (details.isConnected) subagentsState.hiddenPoolOpen = details.open;
    });
    details.append(el("summary", "", `已从调度池移出的服务商（${hidden.length}）`));
    const hiddenList = el("div", "sa-hidden-list");
    for (const node of hidden) {
      const sourceLabel = node.source_client === "codex" ? "Codex 服务商" : "Antigravity 服务商";
      const hRow = el("article", "switch-row sa-hidden-row");
      const identity = switchIdentity(node.name, node.base_url, sourceLabel, node.protocol);
      const meta = append(
        el("div", "switch-row-meta"),
        el("strong", "", node.model),
        el("span", "", "已移出 Subagent 调度"),
      );
      const restoreBtn = button("恢复到调度池", (_, b) => busy(b, async () => {
        const res = await api("/api/subagents/pool/update", { node_id: node.node_id, hidden: false });
        subagentsState.pool = arr(res.pool);
        subagentsState.hiddenPool = arr(res.hidden_pool);
        if (res.domain_policies) subagentsState.domainPolicies = arr(res.domain_policies);
        renderSubagents();
        toast(res.message);
      }, "恢复中"), "button");
      hRow.append(append(el("div", "switch-row-line"), identity, meta, append(el("div", "card-actions"), restoreBtn)));
      hiddenList.append(hRow);
    }
    details.append(hiddenList);
    replace("#sa-pool-hidden", details);
  }

  function renderSubagentMCP() {
    const mcp = subagentsState.mcp || state.subagent_mcp || {};
    const cards = mcpClients.filter(visibleClient).map((client) => {
      const item = {...client, info: mcp[client.key] || {}};
      const stateMap = {
        connected: ["已接入", "good"],
        disabled: ["已禁用", "neutral"],
        needs_update: ["地址已变更，请更新", "warn"],
        unreadable: ["配置文件格式异常", "bad"],
        not_configured: ["未接入", "neutral"],
      };
      const isCodex = item.key === "codex" || item.key === "codex_cli";
      const needsLongTimeout = item.info.state === "connected" && isCodex && !item.info.timeout_ready;
      const [label, kind] = needsLongTimeout
        ? ["已接入 · 建议更新超时", "warn"]
        : (stateMap[item.info.state] || ["未接入", "neutral"]);
      const card = el("article", "client-card");
      const logo = el("img", "client-logo");
      logo.src = item.logo;
      logo.alt = "";
      const head = append(el("div", "client-card-head"), logo, el("h2", "", item.title), tag(label, kind));
      const info = append(
        el("div", "client-info"),
        append(el("div"), el("small", "", "配置文件路径"), el("strong", "", display(item.info.path, item.subtitle?.replace(/^写入 /, "") || "默认目录"))),
        append(el("div"), el("small", "", "本地 MCP 地址"), el("strong", "", display(mcp.masked_url, "本地 127.0.0.1"))),
      );
      if (isCodex && item.info.configured) {
        const timeoutText = item.info.timeout_ready
          ? `${item.info.tool_timeout_sec} 秒`
          : `${item.info.tool_timeout_sec ? item.info.tool_timeout_sec + " 秒" : "默认 60 秒"}（重新写入可延长至 3600 秒）`;
        info.append(append(el("div"), el("small", "", "工具静默等待上限"), el("strong", "", timeoutText)));
      }
      const actions = el("div", "heading-actions");
      actions.append(button(item.info.state === "connected" ? "重新写入" : "一键接入 " + item.title, (_, b) => busy(b, async () => {
        const res = await api("/api/subagents/mcp/configure", { client: item.key, enable: true });
        subagentsState.mcp = res.status;
        state.subagent_mcp = res.status;
        renderSubagents();
        toast(res.message);
      }, "写入中"), "button primary compact"));
      if (item.info.configured) {
        actions.append(button("移除接入", (_, b) => busy(b, async () => {
          const res = await api("/api/subagents/mcp/configure", { client: item.key, enable: false });
          subagentsState.mcp = res.status;
          state.subagent_mcp = res.status;
          renderSubagents();
          toast(res.message);
        }, "移除中"), "button compact"));
      }
      const foot = append(el("div", "client-card-foot"), actions);
      return append(card, head, info, foot);
    });
    replace("#sa-mcp-clients", cards.length ? cards :
      empty("支持 MCP 的客户端入口已隐藏", "", () => navigate("settings"), "管理客户端显示"));

    const guide = $("#sa-mcp-guide");
    if (guide.firstElementChild) return;
    const toolTags = [
      "research_guide", "research_open", "research_status", "research_update", "research_wait",
      "subagent_list_pool", "subagent_spawn", "subagent_spawn_batch", "subagent_status", "subagent_wait", "subagent_cancel",
      "pipeline_list", "pipeline_save_template", "pipeline_run", "pipeline_status", "pipeline_resume", "pipeline_cancel",
    ];
    guide.append(append(el("details"),
      el("summary", "", "调度使用指南"),
      el("p", "", "接入前会加密备份已有配置。写入后，请在 Codex 中重新打开会话，或在 Antigravity 中重新加载 MCP。"),
      el("p", "", "接入 MCP 后无需另装 Skill。在主会话说“用 Agent Switch 持续迭代当前论文”。主 Agent 读取 research_guide、核对 research_status，再用 research_open 登记目标，按需调用 pipeline_run。"),
      el("p", "", "接手已有论文时，在 pipeline_run 中设置 start_mode 为 existing，manuscript_filename 填写主稿相对路径。takeover_scopes 可单选 auto，或组合 text、figures、experiments 和 review。"),
      append(el("div", "sa-mcp-tools"), ...toolTags.map((t) => tag(t, t.startsWith("pipeline_") ? "good" : "purple"))),
      el("p", "", "默认自主执行。主 Agent 派工后用 wait=true 静默等待整条流水线完成、中断或到达交接点。等待超时后，对原流水线调用 pipeline_status(wait=true) 续等。多条流水线用 research_wait 等待任一条返回。"),
      el("p", "", "收到 awaiting_agent 后，主 Agent 核对结果，带上任务凭据、pipeline_id、handoff_id 和后续要求调用 pipeline_resume。请保持客户端与 Agent Switch 连接，断线后回到原会话接续。"),
    ));
  }

  function renderSubagents() {
    renderSubagentLiveStatus();
    renderSubagentRoster();
    renderSubagentInspector();
    renderResearchPipelines();
    renderSubagentPool();
    renderSubagentMCP();
    updateSubagentStreamPill();
  }

  function appModelLabel(model) {
    return model === "app-default" ? "官方后台默认模型" : model;
  }

  function subagentPolicyDialog(node) {
    const isApp = node.source_kind === "app";
    const initialModels = arr(node.model_priority).length
      ? [...arr(node.model_priority)]
      : (arr(node.available_models).length ? [...arr(node.available_models)] : [node.model]);
    let modelOrder = [...initialModels];

    const { form, footer } = modalForm("保存策略", async (formNode, modal) => {
      const v = formObject(formNode);
      const maxConc = Number(v.max_concurrency);
      const priority = Number(v.priority);
      const cooldown = Number(v.cooldown_seconds);
      const reserveUsd = isApp || v.reserve_quota_usd === "" ? 0 : Number(v.reserve_quota_usd);
      if (!Number.isInteger(maxConc) || maxConc < 1 || maxConc > 16) throw new Error("单站最大并发必须是 1 至 16 的整数。");
      if (!Number.isInteger(priority) || priority < 1 || priority > 999) throw new Error("路由优先级必须是 1 至 999 的整数。");
      if (!Number.isInteger(cooldown) || cooldown < 5 || cooldown > 600) throw new Error("熔断冷却时间必须是 5 至 600 的整数。");
      if (!Number.isFinite(reserveUsd) || reserveUsd < 0 || reserveUsd > 100000) throw new Error("保底保留额度需在 0 至 100000 美元之间。");
      const res = await api("/api/subagents/pool/update", {
        node_id: node.node_id,
        enabled: formNode.elements.enabled.checked,
        ...(isApp ? { model_override: v.model_override.trim() } : {
          model: modelOrder[0], model_priority: modelOrder, api_mode: v.api_mode,
        }),
        effort: v.effort.trim(),
        tags: v.tags,
        max_concurrency: maxConc,
        priority,
        cooldown_seconds: cooldown,
        reserve_quota_usd: reserveUsd,
        max_permission_mode: v.max_permission_mode,
      });
      subagentsState.pool = arr(res.pool);
      if (res.hidden_pool) subagentsState.hiddenPool = arr(res.hidden_pool);
      if (res.domain_policies) subagentsState.domainPolicies = arr(res.domain_policies);
      modal.close();
      renderSubagents();
      toast(res.message);
    });
    const enabledRow = append(el("label", "field-inline full-width"), Object.assign(el("input"), { type: "checkbox", name: "enabled", checked: node.enabled }), el("span", "", "允许调用此节点"));
    const apiOptions = saApiModeOptions(node.protocol);
    if (node.unavailable_reason) {
      $("input", enabledRow).disabled = true;
      enabledRow.append(el("small", "warning-inline", node.unavailable_reason));
    }

    const priorityBox = el("div", "sa-priority-box full-width");
    const priorityHead = el("div", "sa-priority-head");
    priorityHead.append(append(el("strong", "", `模型优先顺序（${modelOrder.length}）`),
      helpButton("首位是默认模型。自动调度每站只用一个模型。如需按顺序尝试多个模型，在科研流水线的节点策略中复制候选并分别选择模型。", "模型优先顺序说明")));
    if (node.source_kind === "provider") {
      const srcProvider = state.providers.find((p) => p.id === node.provider_id);
      if (srcProvider) {
        priorityHead.append(button("去服务商添加/管理模型 ↗", () => {
          closeModal();
          providerDialog(srcProvider.client, srcProvider);
        }, "button subtle compact"));
      }
    } else {
      priorityHead.append(button("编辑节点模型 ↗", () => {
        closeModal();
        subagentEndpointDialog(node);
      }, "button subtle compact"));
    }
    const priorityList = el("div", "sa-priority-list");
    const renderModelOrder = () => {
      priorityList.replaceChildren(...modelOrder.map((mid, idx) => {
        const item = el("div", "sa-priority-item" + (idx === 0 ? " is-first" : ""));
        const left = append(
          el("div", "sa-priority-left"),
          tag(idx === 0 ? "#1 首选" : `#${idx + 1}`, idx === 0 ? "good" : "neutral"),
          el("code", "", mid),
        );
        item.append(left);
        if (modelOrder.length > 1) {
          const btns = el("div", "sa-priority-actions");
          if (idx > 0) {
            btns.append(button("置顶", () => {
              modelOrder = [mid, ...modelOrder.filter((_, i) => i !== idx)];
              renderModelOrder();
            }, "button subtle compact"));
          }
          const upBtn = button("↑", () => {
            if (idx <= 0) return;
            [modelOrder[idx - 1], modelOrder[idx]] = [modelOrder[idx], modelOrder[idx - 1]];
            renderModelOrder();
          }, "button subtle compact");
          upBtn.disabled = idx === 0;
          upBtn.title = "上移优先级";
          const downBtn = button("↓", () => {
            if (idx >= modelOrder.length - 1) return;
            [modelOrder[idx], modelOrder[idx + 1]] = [modelOrder[idx + 1], modelOrder[idx]];
            renderModelOrder();
          }, "button subtle compact");
          downBtn.disabled = idx === modelOrder.length - 1;
          downBtn.title = "下移优先级";
          btns.append(upBtn, downBtn);
          item.append(btns);
        }
        return item;
      }));
    };
    renderModelOrder();
    priorityBox.append(priorityHead, priorityList);

    const dp = node.domain_policy || { domain: node.domain || "", restricted: false, summary: "无特殊限制", rules_text: "" };
    const domainBox = el("div", "sa-priority-box full-width");
    const domainHead = append(
      el("div", "sa-priority-head"),
      append(
        el("div", "sa-domain-title"),
        append(el("strong", "", "域名限制"), helpButton("同一域名下的所有账号共用这套策略。", "域名限制说明")),
        node.domain ? el("code", "", node.domain) : null,
        tag(dp.summary || "无特殊限制", dp.restricted ? "warn" : "good"),
      ),
      button("配置该域名限制 ↗", () => {
        closeModal();
        const existing = arr(subagentsState.domainPolicies).find((d) => d.domain === node.domain) || dp;
        subagentEditDomainPolicyDialog(existing, false);
      }, "button subtle compact"),
    );
    domainBox.append(domainHead);
    if (dp.rules_text) {
      domainBox.append(el("div", "sa-domain-rules-preview", dp.rules_text));
    }

    let modelField = priorityBox;
    let effortOptions;
    if (isApp) {
      const isCodex = node.source_client === "codex";
      modelField = field("后台模型（可选）", "model_override", {
        value: node.model_override || "", full: true, placeholder: appModelLabel(node.app_model),
        help: isCodex
          ? "留空沿用 Codex App 的配置文件默认模型。当前对话中临时选择的模型仅对该对话有效。"
          : "可选或填入 agy models 列出的模型。留空沿用 App 配置中的模型 ID，只有内部编号时使用官方后台默认模型。工作区权限下仅使用文件工具，运行命令需要完全访问。",
      });
      if (!isCodex) {
        const list = el("datalist");
        list.id = "sa-agy-models";
        for (const model of ["gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "Orchestrator (Neon)", "Orchestrator (Carbon)"]) {
          list.append(new Option(model, model));
        }
        $("input", modelField).setAttribute("list", list.id);
        modelField.append(list);
      }
      const efforts = isCodex ? ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"] : ["none", "low", "medium", "high", "xhigh", "max"];
      effortOptions = [["", node.app_effort ? `沿用 App（${node.app_effort}）` : "模型默认"], ...efforts.map(value => [value, value])];
    }
    const grid = append(
      el("div", "form-grid"),
      enabledRow,
      modelField,
      domainBox,
      isApp ? null : field(node.protocol === "openai" ? "OpenAI 接口模式" : "接口模式", "api_mode", { value: node.api_mode || apiOptions[0][0], options: apiOptions, full: true }),
      field("最高允许权限（免审批）", "max_permission_mode", { value: node.permission_review_required ? "" : node.max_permission_mode, options: saPermOptions, required: true, full: true }),
      node.permission_review_required ? notice("旧权限已停用。请选择新的权限，并勾选「允许调用此节点」。", "warning") : null,
      field("思考强度（可选）", "effort", { value: isApp ? node.effort_override || "" : node.effort, options: effortOptions, placeholder: "留空使用节点默认强度" }),
      field("用途标签（逗号分隔）", "tags", { value: arr(node.tags).join(", "), placeholder: "例如 coding, review, fast" }),
      field("单站最大并发", "max_concurrency", { type: "number", min: 1, max: 16, step: 1, value: node.max_concurrency, required: true }),
      field("路由优先级", "priority", { type: "number", min: 1, max: 999, step: 1, value: node.priority, required: true, help: "数字越小越优先。优先级相同时按负载分配。" }),
      field("429/5xx 冷却时间（秒）", "cooldown_seconds", { type: "number", min: 5, max: 600, step: 1, value: node.cooldown_seconds, required: true }),
      isApp ? null : field("保留额度（USD）" + (known(node.known_balance_usd) ? ` · 已知余额 $${node.known_balance_usd}` : ""), "reserve_quota_usd", {
        type: "number", min: 0, max: 100000, step: "0.01", value: node.reserve_quota_usd ?? 0,
        help: "签到页查得的余额不高于保留额度时，暂停接收后台流水线和自动路由任务。填 0 不限制。",
      }),
    );
    append(form, grid, footer);
    openModal("配置 Subagent 策略 · " + node.name, "", form);
  }

  function subagentSettingsDialog() {
    const cfg = subagentsState.settings || { retention_max_runs: 100, retention_days: 7, notify_on_complete: true, default_permission_mode: "workspace_write", output_isolation: true, output_isolation_mode: "all" };
    const currentIsoMode = cfg.output_isolation_mode || (cfg.output_isolation === false ? "off" : "all");
    const isoModeOptions = [
      ["all", "全部任务返回摘要"],
      ["coding_only", "仅编程与代码工程任务返回摘要"],
      ["off", "关闭隔离，返回原文"],
    ];
    const { form, footer } = modalForm("保存全局设置", async (formNode, modal) => {
      const v = formObject(formNode);
      const maxRuns = Number(v.retention_max_runs);
      const days = Number(v.retention_days);
      if (!Number.isInteger(maxRuns) || maxRuns < 0 || maxRuns > 2000) throw new Error("自动保留最近条数必须是 0 至 2000 的整数。");
      if (!Number.isInteger(days) || days < 0 || days > 365) throw new Error("自动清理过期天数必须是 0 至 365 的整数。");
      const res = await api("/api/subagents/settings/save", {
        default_permission_mode: v.default_permission_mode,
        output_isolation_mode: v.output_isolation_mode || "all",
        retention_max_runs: maxRuns,
        retention_days: days,
        notify_on_complete: formNode.elements.notify_on_complete.checked,
      });
      subagentsState.settings = res.settings;
      modal.close();
      await loadSubagents();
      toast(res.message);
    });
    const notifyRow = append(
      el("label", "field-inline full-width"),
      Object.assign(el("input"), { type: "checkbox", name: "notify_on_complete", checked: cfg.notify_on_complete !== false }),
      el("span", "", "托盘运行时，整批子任务完成后发送桌面通知"),
    );
    const grid = append(
      el("div", "form-grid"),
      field("默认派发权限", "default_permission_mode", { value: cfg.default_permission_mode || "workspace_write", options: saPermOptions, full: true }),
      field("默认输出隔离策略", "output_isolation_mode", { value: currentIsoMode, options: isoModeOptions, full: true, help: "只影响主 Agent 收到的回复，工作区文件不隔离。启用原生直通的域名使用独立规则。" }),
      field("已结束任务保留条数", "retention_max_runs", { type: "number", min: 0, max: 2000, step: 1, value: cfg.retention_max_runs ?? 100, required: true, help: "自动清理更早的记录。填 0 不限制条数。" }),
      field("已结束任务保留天数", "retention_days", { type: "number", min: 0, max: 365, step: 1, value: cfg.retention_days ?? 7, required: true, help: "自动清理过期记录。填 0 不按天清理。" }),
      notifyRow,
    );
    append(form, grid, footer);
    openModal("Subagent 全局调度设置", "", form);
  }

  function subagentDomainPoliciesDialog() {
    const policies = arr(subagentsState.domainPolicies);
    const wrap = el("div", "sa-domain-modal");
    const toolbar = append(
      el("div", "sa-domain-toolbar"),
      el("strong", "", `${policies.length} 个域名`),
      button("＋ 按域名添加策略", () => subagentEditDomainPolicyDialog(null, true), "button compact"),
    );
    const list = el("div", "sa-domain-list");
    if (!policies.length) {
      list.append(empty("暂无域名策略", ""));
    } else {
      for (const item of policies) {
        const card = el("div", "sa-domain-card" + (item.restricted ? " is-restricted" : ""));
        const actions = el("div", "sa-model-actions");
        actions.append(button("编辑限制", () => subagentEditDomainPolicyDialog(item, true), "button compact"));
        if (item.restricted || item.has_saved_policy) {
          actions.append(button("恢复无限制", (_, b) => busy(b, async () => {
            const modal = captureModal(b);
            const res = await api("/api/subagents/domains/delete", { domain: item.domain });
            subagentsState.domainPolicies = arr(res.domain_policies);
            subagentsState.pool = arr(res.pool);
            subagentsState.hiddenPool = arr(res.hidden_pool);
            renderSubagents();
            toast(res.message);
            if (modal.isCurrent()) subagentDomainPoliciesDialog();
          }, "重置中"), "button subtle compact"));
        }
        const head = append(
          el("div", "sa-domain-head"),
          append(
            el("div", "sa-domain-title"),
            el("code", "", item.domain),
            tag(item.summary || "无特殊限制", item.restricted ? "warn" : "good"),
          ),
          actions,
        );
        const nodeText = item.node_count
          ? `关联 ${item.node_count} 个节点（已启用 ${item.enabled_node_count}）：${arr(item.node_names).join("、")}`
          : "暂无关联节点";
        card.append(head, el("div", "sa-domain-nodes", nodeText));
        if (item.rules_text) {
          card.append(el("div", "sa-domain-rules-preview", item.rules_text));
        }
        list.append(card);
      }
    }
    const footer = append(el("div", "form-footer"), button("关闭", closeModal, "button primary"));
    append(wrap, toolbar, list, footer);
    openModal("公益站域名限制策略", "同一域名下的账号共用策略，手动指定、自动调度和故障切换均遵守限制。", wrap);
  }

  function subagentEditDomainPolicyDialog(policyItem = null, returnToList = true) {
    const existingCats = new Set(arr(policyItem?.allowed_categories).length ? arr(policyItem.allowed_categories) : saTaskCategories);
    const { form, footer } = modalForm("保存域名策略", async (formNode, modal) => {
      const v = formObject(formNode);
      const selectedCats = saTaskCategories.filter((cat) => formNode.querySelector(`input[data-cat="${cat}"]`)?.checked);
      if (!selectedCats.length) {
        throw new Error("请至少勾选一种允许的任务分类；若需完全停用某站点，请在链接池取消勾选「允许调用」。");
      }
      const res = await api("/api/subagents/domains/save", {
        domain: (policyItem?.domain || v.domain || "").trim(),
        allowed_categories: selectedCats,
        require_workspace: formNode.elements.require_workspace.checked,
        disable_output_contract: formNode.elements.disable_output_contract.checked,
        disallow_skills: formNode.elements.disallow_skills.checked,
        rules_text: (v.rules_text || "").trim(),
        blocked_keywords: v.blocked_keywords || "",
      });
      subagentsState.domainPolicies = arr(res.domain_policies);
      subagentsState.pool = arr(res.pool);
      subagentsState.hiddenPool = arr(res.hidden_pool);
      renderSubagents();
      toast(res.message);
      if (returnToList) {
        if (modal.isCurrent()) subagentDomainPoliciesDialog();
      } else modal.close();
    });
    if (returnToList) {
      const cancelBtn = $("button", footer);
      if (cancelBtn) {
        cancelBtn.replaceWith(button("返回列表", () => subagentDomainPoliciesDialog(), "button"));
      }
    }

    const domainField = field("公益站域名", "domain", {
      value: policyItem?.domain || "",
      placeholder: "例如 provider.example 或 api.example（支持粘贴完整 URL 自动提取域名）",
      required: true,
      full: true,
      help: policyItem?.node_count ? `将同步应用于该域名下的 ${policyItem.node_count} 个节点：${arr(policyItem.node_names).join("、")}` : undefined,
    });
    if (policyItem?.domain) {
      const domInput = $("input", domainField);
      domInput.readOnly = true;
    }

    const catChecks = new Map();
    const catGrid = el("div", "sa-cat-grid");
    for (const cat of saTaskCategories) {
      const cb = Object.assign(el("input"), { type: "checkbox", checked: existingCats.has(cat) });
      cb.dataset.cat = cat;
      catChecks.set(cat, cb);
      catGrid.append(append(el("label", "sa-cat-chip"), cb, el("span", "", saTaskCategoryLabels[cat])));
    }
    const presetBtns = append(
      el("div", "sa-priority-actions"),
      button("全选（无限制）", () => { for (const cb of catChecks.values()) cb.checked = true; }, "button subtle compact"),
      button("仅允许编程", () => { for (const [k, cb] of catChecks.entries()) cb.checked = (k === "coding"); }, "button subtle compact"),
    );
    const catBox = append(
      el("div", "sa-cat-box full-width"),
      append(el("div", "sa-cat-head"), el("strong", "", "允许的任务分类"), presetBtns),
      catGrid,
    );

    const reqWsRow = append(
      el("label", "field-inline full-width"),
      Object.assign(el("input"), { type: "checkbox", name: "require_workspace", checked: Boolean(policyItem?.require_workspace) }),
      el("span", "", "必须指定本地工作目录"),
    );
    const noContractRow = append(
      el("label", "field-inline full-width"),
      Object.assign(el("input"), { type: "checkbox", name: "disable_output_contract", checked: Boolean(policyItem?.disable_output_contract) }),
      el("span", "", "原生 Prompt 直通，归档原文并返回摘录"),
    );
    const noSkillsRow = append(
      el("label", "field-inline full-width"),
      Object.assign(el("input"), { type: "checkbox", name: "disallow_skills", checked: Boolean(policyItem?.disallow_skills) }),
      el("span", "", "禁止挂载外部 Skill"),
    );

    const grid = append(
      el("div", "form-grid"),
      domainField,
      catBox,
      reqWsRow,
      noContractRow,
      noSkillsRow,
      field("站点限制说明（可选）", "rules_text", {
        type: "textarea",
        value: policyItem?.rules_text || "",
        placeholder: "填写站点允许或禁止的使用场景",
        full: true,
        help: "最多 2000 字，将在派工前提供给主 Agent。",
      }),
      field("禁用关键词（可选）", "blocked_keywords", {
        value: arr(policyItem?.blocked_keywords).join(", "),
        placeholder: "用逗号分隔",
        help: "任务标题或提示词包含这些关键词时跳过该域名。",
        full: true,
      }),
    );
    append(form, grid, footer);
    openModal(
      policyItem?.domain ? `编辑域名限制策略 · ${policyItem.domain}` : "新增公益站域名限制策略",
      "同域名的所有账号共用此策略。未勾选的任务分类无法派往该域名。",
      form,
    );
  }

  function subagentEndpointDialog(node = null) {
    const modelsEditor = providerModelEditor({
      model: node?.model || "",
      extra_models: arr(node?.available_models).filter((m) => m !== node?.model),
    });
    const { form, footer } = modalForm(node ? "保存修改" : "添加公益站节点", async (formNode, modal) => {
      const v = formObject(formNode);
      const maxConc = Number(v.max_concurrency);
      const priority = Number(v.priority);
      if (!Number.isInteger(maxConc) || maxConc < 1 || maxConc > 16) throw new Error("并发上限必须是 1 至 16 的整数。");
      if (!Number.isInteger(priority) || priority < 1 || priority > 999) throw new Error("优先级必须是 1 至 999 的整数。");
      const modelValues = modelsEditor.values();
      const payload = {
        name: v.name.trim(),
        protocol: v.protocol,
        api_mode: v.api_mode,
        base_url: v.base_url.trim(),
        model: modelValues.model,
        extra_models: modelValues.extra_models,
        effort: v.effort.trim(),
        tags: v.tags,
        max_concurrency: maxConc,
        priority,
        max_permission_mode: v.max_permission_mode,
        enabled: formNode.elements.enabled.checked,
      };
      if (node) payload.id = node.provider_id;
      if (v.api_key.trim()) payload.api_key = v.api_key.trim();
      const res = await api("/api/subagents/endpoints/save", payload);
      subagentsState.pool = arr(res.pool);
      if (res.hidden_pool) subagentsState.hiddenPool = arr(res.hidden_pool);
      if (res.domain_policies) subagentsState.domainPolicies = arr(res.domain_policies);
      modal.close();
      renderSubagents();
      toast(res.message);
    });
    const protoField = field("协议", "protocol", { value: node?.protocol || "openai", options: [["openai", "OpenAI 兼容（Codex CLI）"], ["gemini", "Gemini 原生（Gemini CLI）"]] });
    const modeOptions = saApiModeOptions(node?.protocol);
    const modeField = field("接口模式", "api_mode", {
      value: node?.api_mode || modeOptions[0][0], options: modeOptions,
    });
    const concurrencyField = field("并发上限", "max_concurrency", { type: "number", min: 1, max: 16, step: 1, value: node?.max_concurrency ?? 1, required: true });
    const modeSelect = $("select", modeField);
    let openaiMode = node?.protocol === "openai" ? node.api_mode : "codex_cli";
    $("select", protoField).addEventListener("change", event => {
      if (modeSelect.value !== "gemini_cli") openaiMode = modeSelect.value;
      const options = saApiModeOptions(event.target.value);
      modeSelect.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
      modeSelect.value = event.target.value === "gemini" ? "gemini_cli" : openaiMode;
    });
    const enabledRow = append(el("label", "field-inline full-width"), Object.assign(el("input"), { type: "checkbox", name: "enabled", checked: node ? node.enabled : true }), el("span", "", "保存后立即允许作为 Subagent 调用"));
    const grid = append(
      el("div", "form-grid"),
      field("节点名称", "name", { value: node?.name || "", placeholder: "例如 NewAPI 公益站 A", required: true }),
      protoField,
      modeField,
      field("API 地址", "base_url", { value: node?.base_url || "", placeholder: "https://example.com/v1", required: true, full: true }),
      field("API 密钥", "api_key", { type: "password", placeholder: node ? "留空保持已保存密钥不变" : "sk-... 或 AIza...", required: !node, full: true }),
      modelsEditor.section,
      field("思考强度（可选）", "effort", { value: node?.effort || "", placeholder: "留空默认" }),
      field("最高允许权限（免审批直通）", "max_permission_mode", { value: node?.permission_review_required ? "" : (node?.max_permission_mode || "workspace_write"), options: saPermOptions, required: true, full: true }),
      field("用途标签（可选）", "tags", { value: arr(node?.tags).join(", "), placeholder: "fast, review, research" }),
      concurrencyField,
      field("优先级", "priority", { type: "number", min: 1, max: 999, step: 1, value: node?.priority || 50, required: true }),
      enabledRow,
    );
    append(form, grid, footer);
    openModal(node ? "编辑独立公益站节点" : "添加独立公益站节点", "独立节点只用于 Subagent 调度，密钥由 Windows DPAPI 加密保存。", form);
  }

  function subagentDeleteEndpointDialog(node) {
    const { form, footer } = modalForm("确认删除", async (_, modal) => {
      const res = await api("/api/subagents/endpoints/delete", { id: node.provider_id });
      subagentsState.pool = arr(res.pool);
      if (res.hidden_pool) subagentsState.hiddenPool = arr(res.hidden_pool);
      if (res.domain_policies) subagentsState.domainPolicies = arr(res.domain_policies);
      modal.close();
      renderSubagents();
      toast(res.message);
    });
    $("button[type=submit]", footer).className = "button danger";
    append(form, kv([["节点名称", node.name], ["API 地址", node.base_url], ["默认模型", node.model]]), footer);
    openModal("删除独立公益站节点", "将移除该独立节点及其本地加密保存的 API 密钥。", form, { warning: true });
  }

  function subagentDispatchDialog(prefill = {}) {
    const enabled = subagentsState.pool.filter((n) => n.enabled);
    if (!enabled.length) {
      toast("请先在「节点池」勾选至少一个允许调用的节点。", "warning");
      selectContentTab($("#sa-pool-tab"));
      return;
    }
    const availSkills = arr(subagentsState.availableSkills);
    const prefillSkills = new Set(arr(prefill.skills));
    const skillChecks = new Map();
    const { form, footer } = modalForm("立即派发", async (formNode, modal) => {
      const v = formObject(formNode);
      const chosenSkills = [...skillChecks.entries()].filter(([, cb]) => cb.checked).map(([name]) => name);
      const res = await api("/api/subagents/spawn", {
        title: v.title.trim(),
        role: v.role.trim() || "Worker",
        node_id: v.node_id || null,
        model: v.model.trim() || null,
        effort: v.effort.trim() || null,
        task_category: v.task_category || "coding",
        exclude_domains: v.exclude_domains || "",
        skills: chosenSkills,
        permission_mode: v.permission_mode,
        workspace_dir: v.workspace_dir.trim() || null,
        prompt: v.prompt,
        output_isolation: formNode.elements.output_isolation.checked,
        baseline_assumptions: v.baseline_assumptions || "",
        allowed_paths: v.allowed_paths || "",
        verification_commands: v.verification_commands || "",
      });
      const closed = modal.close();
      toast(res.message);
      if (closed) selectContentTab($("#sa-monitor-tab"));
      await loadSubagents();
      if (res.run?.id) await loadSubagentDetail(res.run.id, true);
    });
    const requestedPerm = prefill.permission_mode || subagentsState.settings?.default_permission_mode || "workspace_write";
    const defaultPerm = saPermRank[requestedPerm] ? requestedPerm : "";
    const defaultCategory = saTaskCategoryLabels[prefill.task_category] ? prefill.task_category : "coding";
    const stalePrefillNode = Boolean(prefill.node_id && !enabled.some((n) => n.node_id === prefill.node_id));
    const nodeOptions = [
      ...(stalePrefillNode ? [["__invalid__", "原节点已停用或移除（请重新选择）"]] : []),
      ["", "自动路由"],
      ...enabled.map((n) => [n.node_id, `${n.name} · ${appModelLabel(n.model)} (${saPermLabels[n.max_permission_mode] || n.max_permission_mode}${n.domain_policy?.restricted ? " · " + n.domain_policy.summary : ""})`]),
    ];
    const categoryField = field("任务分类", "task_category", { value: defaultCategory, options: saTaskCategoryOptions, required: true, full: true });
    const nodeField = field("目标节点", "node_id", { value: stalePrefillNode ? "__invalid__" : (prefill.node_id || ""), options: nodeOptions, full: true });
    const excludeDomainsField = field("排除公益站域名（可选，逗号分隔）", "exclude_domains", { value: prefill.exclude_domains || "", placeholder: "例如 api.example", full: true });
    let skillsBox = null;
    if (availSkills.length) {
      const skGrid = el("div", "sa-cat-grid");
      for (const sk of availSkills) {
        const cb = Object.assign(el("input"), { type: "checkbox", checked: prefillSkills.has(sk.name) });
        skillChecks.set(sk.name, cb);
        const chip = append(el("label", "sa-cat-chip"), cb, el("span", "", sk.name));
        if (sk.description) chip.title = sk.description;
        skGrid.append(chip);
      }
      skillsBox = append(
        el("div", "sa-cat-box full-width"),
        append(el("strong", "sa-cat-head", "挂载本机 Skill（可选）"), el("span", "muted", `共 ${availSkills.length} 项`)),
        skGrid,
      );
    }
    const permField = field("工具权限（免审批直通）", "permission_mode", { value: defaultPerm, options: saPermOptions, required: true, full: true });
    const wsField = pathField("工作目录（工作区修改时必填）", "workspace_dir", "subagent_workspace", {
      value: prefill.workspace_dir, placeholder: "例如 D:\\projects\\demo", browseLabel: "选择文件夹…", full: true, help: saWorkspaceHelp,
    });
    const wsInput = $("input", wsField);
    const compatHint = el("div", "full-width");
    const submitBtn = $("button[type=submit]", footer);
    const checkNodeClientCompat = (n, mode, cat, hasWs, exDomains, hasSkills) => {
      if ((saPermRank[n.max_permission_mode] ?? 0) < (saPermRank[mode] ?? 0)) {
        return `最高允许权限为「${saPermLabels[n.max_permission_mode] || n.max_permission_mode}」，无法执行「${saPermLabels[mode] || mode}」任务`;
      }
      const dom = String(n.domain || "").toLowerCase();
      if (dom && exDomains.some((d) => dom === d || dom.endsWith("." + d))) {
        return `域名 ${dom} 已被列入排除列表`;
      }
      const dp = n.domain_policy;
      if (dp) {
        const allowedCats = arr(dp.allowed_categories);
        if (allowedCats.length && allowedCats.length < saTaskCategories.length && !allowedCats.includes(cat)) {
          return `域名 ${dom} 不允许「${saTaskCategoryLabels[cat] || cat}」任务（${dp.summary}）`;
        }
        if (dp.require_workspace && !hasWs) {
          return `域名 ${dom} 要求提供工作目录（workspace_dir）`;
        }
        if (dp.disallow_skills && hasSkills) {
          return `域名 ${dom} 禁止挂载外部 Skill`;
        }
      }
      return "";
    };
    const syncPermAndNode = () => {
      const mode = $("select", permField).value;
      const chosenId = $("select", nodeField).value;
      const cat = $("select", categoryField).value || "coding";
      wsInput.required = mode === "workspace_write";
      wsInput.title = wsInput.value.trim();
      const hasWs = Boolean(wsInput.value.trim()) || wsInput.required;
      const exDomains = $("input", excludeDomainsField).value.split(/[,，;；\s]+/).map((s) => s.trim().toLowerCase()).filter(Boolean);
      const hasSkills = [...skillChecks.values()].some((cb) => cb.checked);
      let blockReason = "";
      if (!mode) {
        blockReason = "原任务的权限已停用，请为新任务选择权限。";
      } else if (chosenId === "__invalid__") {
        blockReason = "原任务使用的节点已停用或移除，请重新选择一个已启用节点或切换为「自动路由」。";
      } else if (chosenId) {
        const targetNode = enabled.find((n) => n.node_id === chosenId);
        if (targetNode) {
          const reason = checkNodeClientCompat(targetNode, mode, cat, hasWs, exDomains, hasSkills);
          if (reason) blockReason = `节点「${targetNode.name}」不满足限制条件：${reason}。`;
        }
      } else {
        const anyPerm = enabled.some((n) => (saPermRank[n.max_permission_mode] ?? 0) >= (saPermRank[mode] ?? 0));
        if (!anyPerm) {
          blockReason = `当前已启用的节点均未开放「${saPermLabels[mode] || mode}」权限，请先在「节点池 → 策略」中调高至少一个节点的最高允许权限。`;
        } else {
          const anyCompliant = enabled.some((n) => !checkNodeClientCompat(n, mode, cat, hasWs, exDomains, hasSkills));
          if (!anyCompliant) {
            blockReason = `当前没有已启用的节点同时满足「${saTaskCategoryLabels[cat] || cat}」任务分类与域名限制策略，请调整任务分类、挂载 Skill 或域名限制策略。`;
          }
        }
      }
      compatHint.hidden = !blockReason;
      compatHint.replaceChildren(blockReason ? notice(blockReason, "warning") : "");
      submitBtn.disabled = Boolean(blockReason);
    };
    $("select", permField).addEventListener("change", syncPermAndNode);
    $("select", nodeField).addEventListener("change", syncPermAndNode);
    $("select", categoryField).addEventListener("change", syncPermAndNode);
    wsInput.addEventListener("input", syncPermAndNode);
    $("input", excludeDomainsField).addEventListener("input", syncPermAndNode);
    for (const cb of skillChecks.values()) cb.addEventListener("change", syncPermAndNode);
    syncPermAndNode();
    const isoDefault = prefill.output_isolation !== undefined ? Boolean(prefill.output_isolation) : (subagentsState.settings?.output_isolation !== false);
    form.classList.add("sa-dispatch-form");
    const grid = append(
      el("div", "form-grid sa-dispatch-grid"),
      append(
        el("div", "form-grid"),
        field("任务标题", "title", { value: prefill.title || "", placeholder: "例如 审查 proxy.py 异常处理" }),
        field("成员角色", "role", { value: prefill.role || "Researcher", placeholder: "Researcher / Reviewer / Analyst" }),
        wsField,
        field("任务提示词（Prompt）", "prompt", { type: "textarea", value: prefill.prompt || "", placeholder: "写明需要该 Subagent 完成的具体任务和输出格式…", required: true, full: true }),
        skillsBox,
      ),
      append(
        el("div", "form-grid"),
        categoryField,
        nodeField,
        permField,
        field("模型覆盖（可选）", "model", { value: prefill.model || "", placeholder: "留空使用节点默认模型" }),
        field("思考强度（可选）", "effort", { value: prefill.effort || "", placeholder: "留空使用节点默认" }),
        excludeDomainsField,
        compatHint,
      ),
      append(
        el("div", "form-grid sa-dispatch-audit full-width"),
        append(
          el("label", "field-inline full-width"),
          Object.assign(el("input"), { type: "checkbox", name: "output_isolation", checked: isoDefault }),
          el("span", "", "启用输出隔离。主 Agent 查询时默认获取摘要或摘录，可按需读取原文。工作区文件不隔离。"),
        ),
        field("基线假设与约束（每行一条，可选）", "baseline_assumptions", { type: "textarea", value: prefill.baseline_assumptions || "", placeholder: "例如：保持公开接口签名不变" }),
        field("预期改动路径（每行一条，可选）", "allowed_paths", { type: "textarea", value: prefill.allowed_paths || "", placeholder: "例如：agent_switch/\ntests/", help: "用于核对指定工作目录中的 Git 变更。" }),
        field("本地验证命令（每行一条，可选）", "verification_commands", { type: "textarea", value: prefill.verification_commands || "", placeholder: "例如：python -m unittest discover -s tests", help: "任务权限和节点权限上限均为「完全访问」时才可使用。命令由当前 Windows 用户执行。" }),
      ),
    );
    append(form, grid, footer);
    openModal("手动派发 Subagent 任务", "", form);
  }

  /* --- Research pipelines --- */

  function pipelineNodeNames(order, models = {}) {
    return arr(order).map((id) => {
      const name = subagentsState.pool.find((n) => n.node_id === id)?.name || id;
      return Object.hasOwn(models, id) ? `${name} · ${models[id]}` : name;
    }).join(" → ");
  }

  function pipelineModelPicker(node, current, onChange) {
    const { name } = node;
    const isApp = node.source_kind === "app";
    const input = el(isApp ? "input" : "select", "sa-pipe-model");
    const defaultLabel = `节点默认 · ${appModelLabel(node.model) || "自动"}`;
    if (isApp) {
      input.placeholder = defaultLabel;
      input.autocomplete = "off";
      input.title = node.protocol === "gemini" ? "填写 agy 模型名称，留空使用节点默认模型" : "填写 Codex 模型 ID，留空使用节点默认模型";
    } else {
      const choices = arr(node.available_models).length ? node.available_models : [node.model].filter(Boolean);
      input.append(new Option(defaultLabel, ""));
      if (current && !choices.includes(current)) input.append(new Option(`${current}（节点已移除）`, current));
      for (const model of choices) input.append(new Option(model, model));
    }
    input.value = current;
    input.setAttribute("aria-label", `${name} 的模型`);
    input.addEventListener(isApp ? "input" : "change", () => onChange(input.value.trim()));
    return input;
  }

  function policyRows(rule) {
    return rule?.node_choices?.map(row => ({ ...row })) ||
      arr(rule?.node_order).map(id => ({ node_id: id, model: rule.node_models?.[id] || "" }));
  }

  function policyRoute(rows) {
    const ids = rows.map(r => r.node_id);
    if (new Set(ids).size < ids.length) return { node_choices: rows };
    return { node_order: ids, node_models: Object.fromEntries(rows.filter(r => r.model).map(r => [r.node_id, r.model])) };
  }

  function policyLabel(rows) {
    return rows.map(r => pipelineNodeNames([r.node_id], r.model ? { [r.node_id]: r.model } : {})).join(" → ");
  }

  function pipelineRouteLabel(route) {
    return route?.node_choices?.length ? policyLabel(route.node_choices) : pipelineNodeNames(route?.node_order, route?.node_models);
  }

  function inactiveChoice(id, model) {
    const node = subagentsState.pool.find(n => n.node_id === id);
    if (!node || !node.enabled || node.unavailable_reason) return true;
    return !!model && node.source_kind !== "app" && !(arr(node.available_models).length ? node.available_models : [node.model]).includes(model);
  }

  function priorityButtons(rows, idx, label, onMove) {
    return [-1, 1].map(offset => {
      const next = idx + offset;
      const move = button(offset < 0 ? "↑" : "↓", () => {
        [rows[idx], rows[next]] = [rows[next], rows[idx]];
        onMove(next);
      }, "button compact");
      move.disabled = next < 0 || next >= rows.length;
      move.setAttribute("aria-label", (offset < 0 ? "上移 " : "下移 ") + label);
      return move;
    });
  }

  function policyNodePicker(items, { title, requireSelection = false, onChange } = {}) {
    const box = el("details", "sa-pipe-nodes full-width rs-choice-picker");
    const summary = el("summary");
    const list = el("div", "sa-priority-list");
    const heading = el("strong", "", title);
    heading.append(helpButton("勾选节点后可调整顺序。用「复制」为同一节点指定其他模型。", title));
    box.append(summary, list);
    box.open = true;

    function render() {
      const order = items.map(r => r.node_id);
      const nodes = new Map(subagentsState.pool.map(n => [n.node_id, n]));
      function updateSummary() {
        summary.replaceChildren(heading, el("span", "", policyLabel(items) || (requireSelection ? "尚未选择节点" : "自动调度")));
        if (items.some(row => inactiveChoice(row.node_id, row.model))) summary.append(tag("含未启用或不可用节点", "warn"));
      }
      updateSummary();
      if (!box.open) return;
      const makeRow = (id, idx = -1) => {
        const node = nodes.get(id);
        const name = node?.name || id;
        const selected = idx !== -1;
        const reason = !node ? "已移出节点池" : node.unavailable_reason || (!node.enabled ? "未启用" : "");
        if (selected && reason) {
          return append(el("div", "sa-priority-item"), el("span", "warning-inline", (idx + 1) + ". " + [name, items[idx].model, reason].filter(Boolean).join(" · ")),
            button("移除失效项", () => {
              items.splice(idx, 1);
              render();
              onChange?.();
            }, "button compact"));
        }
        const cb = Object.assign(el("input"), { type: "checkbox", checked: selected });
        cb.setAttribute("aria-label", name);
        cb.addEventListener("change", () => {
          if (cb.checked) items.push({ node_id: id, model: "" });
          else items.splice(idx, 1);
          render();
          onChange?.();
        });
        const cap = saPermLabels[node.max_permission_mode];
        const info = [appModelLabel(node.model), node.domain, cap && "权限上限为" + cap].filter(Boolean).join(" · ");
        const label = append(el("label"), cb, selected ? tag(String(idx + 1), "purple") : null,
          append(el("span"), el("strong", "", name), el("small", "", info)));
        const row = append(el("div", "sa-priority-item" + (selected ? " is-selected" : "")), label);
        if (selected) {
          row.append(pipelineModelPicker(node, items[idx].model, model => {
            items[idx].model = model;
            updateSummary();
            onChange?.();
          }));
          const copy = button("复制", () => {
            const used = new Set(items.filter(r => r.node_id === id).map(r => r.model || node.model));
            const next = arr(node.available_models).find(m => !used.has(m));
            if (!next && node.source_kind !== "app") {
              return toast("没有其他可选模型，请先在服务商中添加模型。", "warning");
            }
            if (!items[idx].model && node.model !== "app-default") items[idx].model = node.model;
            items.splice(idx + 1, 0, { node_id: id, model: next || "" });
            render();
            onChange?.();
            $$(".sa-priority-item", list)[idx + 1]?.querySelector(".sa-pipe-model")?.focus();
          }, "button compact");
          copy.setAttribute("aria-label", "复制 " + name);
          row.append(append(el("div", "sa-priority-actions"), copy, priorityButtons(items, idx, name, () => {
            render();
            onChange?.();
          })));
        }
        return row;
      };
      const openGroups = new Set($$("details[open]", list).map(d => d.dataset.group));
      list.replaceChildren(...order.map(makeRow));
      const available = [...nodes.values()].filter(node => !order.includes(node.node_id) && !inactiveChoice(node.node_id));
      for (const entry of groupedProviders(available, "pool")) {
        if (!entry.group) list.append(makeRow(entry.node_id));
        else {
          const group = el("details", "rs-choice-group");
          group.dataset.group = entry.group.id;
          group.open = openGroups.has(entry.group.id);
          group.append(el("summary", "", entry.name + " · " + entry.routes.map(n => modelFamily(n.model)).join(" / ")),
            ...entry.routes.map(n => makeRow(n.node_id)));
          list.append(group);
        }
      }
      if (!list.childElementCount) list.append(el("small", "muted", "暂无可选节点"));
    }
    box.addEventListener("toggle", render);
    render();
    return box;
  }

  function newTemplateStep(type, research) {
    const rule = research.policies?.[type.id];
    return {
      module_id: "custom_task", task_type: type.id, title: type.name, preferred_protocol: "any",
      permission_mode: rule?.permission_mode === "workspace_read" ? "workspace_read" : type.permission_mode,
      custom_instructions: rule?.instructions || "", node_order: [],
    };
  }

  function templateStages(tpl, research) {
    const stages = arr(tpl?.stages);
    if (!tpl?.from_task_types) return stages;
    // The starter follows changes made on the policy tab until the first save.
    return arr(research.types).map(type => ({ title: type.name, steps: [newTemplateStep(type, research)] }));
  }

  function parallelLabel(stage) {
    if (stage.completion_policy === "collect") return "收集结果";
    if (stage.completion_policy === "minimum" || stage.completion_policy === "any") {
      return `至少 ${stage.completion_policy === "any" ? 1 : stage.min_success}/${arr(stage.steps).length} 成功`;
    }
    return saCompletionPolicies.all;
  }

  function templateFlow(stages, mode) {
    const flow = el("ol", "sa-template-flow");
    stages.forEach((st, idx) => {
      const handoff = idx < stages.length - 1 && (mode === "stage_by_stage" || st.checkpoint_after || st.completion_policy === "collect");
      const label = st.title || arr(st.steps).map(step => step.title).join(" + ");
      const item = append(el("li"), el("span", "", idx + 1), el("strong", "", label));
      if (st.parallel) item.append(tag(st.completion_policy && st.completion_policy !== "all" ? parallelLabel(st) : "并行", "purple"));
      if (handoff) item.append(el("b", "", "⏸"));
      item.title = [label, st.parallel && "并行 · " + parallelLabel(st), handoff && "完成后交主 Agent"].filter(Boolean).join(" · ");
      flow.append(item);
    });
    return flow;
  }

  function isMethodPaper(config) {
    return config?.workflow === "method_paper";
  }

  const takeoverScopes = { auto: "智能接手", text: "文字精修", figures: "图片提升", experiments: "实验增强", review: "审稿返修" };
  function methodHistory(pipe) {
    const decisions = {
      assessed: "现稿已评估", updated: "原稿已改进", verified: "实验已核验",
      feasible: "路线可行", monitor: "静默监督", ready: "实验完成",
      improve: "继续改进", first: "综合第一", draft: "初稿完成", revise: "需要返修",
      accept: "审稿通过", supplement: "补充实验", revised: "返修完成", final: "已定稿", blocked: "受阻",
    };
    const history = arr(pipe.artifacts?.research?.history);
    const list = el("ol", "sa-method-history");
    for (const entry of [...history].reverse()) {
      const stage = arr(pipe.stages)[entry.stage - 1];
      const commits = arr(entry.commits).map((sha) => String(sha).slice(0, 10));
      const executedBy = [entry.node_id && pipelineNodeNames([entry.node_id]), appModelLabel(entry.model)].filter(Boolean).join(" · ");
      const kind = ["first", "final", "accept"].includes(entry.decision) ? "good" : entry.decision === "blocked" ? "bad" : "purple";
      list.append(append(el("li"),
        append(el("div"), tag(decisions[entry.decision] || entry.decision, kind),
          el("strong", "", `${entry.stage} · ${stage?.title || "阶段"}` + (entry.round && [2, 3, 5, 6].includes(entry.stage) ? ` · 第 ${entry.round} 轮` : "")),
          entry.rank ? el("span", "", `综合第 ${entry.rank} 名`) : null,
          executedBy ? el("span", "", executedBy) : null,
          commits.length ? el("code", "", "Git " + commits.join(" · ")) : null),
        entry.summary ? el("p", "", entry.summary) : null));
    }
    return history.length ? [el("h4", "sa-section-title", "迭代记录"), list] : [];
  }

  const researchView = { section: "projects", taskId: "", fetching: "", expired: "", sortingTypes: false };
  const researchPermissions = { workspace_read: "只读", workspace_write: "工作区修改", full_access: "完全访问" };
  const researchClient = { codex: "Codex", antigravity: "Antigravity", devin: "Devin", mcp: "MCP" };

  function researchDuration(run) {
    const ms = (Date.parse(run.finished_at) || Date.now()) - Date.parse(run.started_at || run.created_at);
    if (!(ms >= 0)) return "";
    const sec = Math.floor(ms / 1000);
    return sec < 60 ? sec + " 秒" : Math.floor(sec / 60) + " 分 " + sec % 60 + " 秒";
  }

  function researchGuide() {
    const content = el("div", "rs-guide");
    for (const [title, body] of [
      ["1　连接主 Agent", "在「客户端接入」连接 Codex 或 Antigravity。MCP 已内置科研指南，无需另装 Skill。升级后请重新连接 MCP。"],
      ["2　选择可用节点", "在节点池启用账号后，到「节点策略」设置模型方案。关联同一方案的任务共用节点和模型顺序，权限和附加要求分别设置。也可以独立指定顺序或沿用节点池。"],
      ["3　在主会话说明目标", "例如“用 Agent Switch 持续迭代当前论文，目标 TII，仅用 CPU，明早 5 点收尾”。主 Agent 自行判断是否派工，短任务也能使用节点策略。"],
      ["4　选择交接方式", "默认自主执行。主 Agent 派工后静默等待，Agent Switch 连续推进各阶段，直到流水线完成、中断、需要授权或到达指定交接点。若每个阶段都需要主 Agent 复核，在「流程模板」选择「逐阶段交接」。"],
      ["调整任务", "可随时在主会话补充要求。显示“待主 Agent 决策”时由主 Agent 核对并接续。显示“等待用户授权”时请回到原会话处理。"],
      ["截止与中断", "到点停止新开和重跑，进行中的流水线可正常交接收尾。保持主会话和本机服务在线。断开后回到原对话继续，丢失主控凭据时先中止旧任务再重新登记。"],
    ]) content.append(el("h3", "", title), el("p", "", body));
    content.append(button("知道了", closeModal, "button primary"));
    openModal("怎样使用科研流水线", "", content);
  }

  function confirmResearch(title, message, label, path, body) {
    const { form, footer } = modalForm(label, async (_, modal) => {
      const res = await api(path, body);
      modal.close();
      if (res.research_pipelines) {
        subagentsState.researchPipelines = res.research_pipelines;
        renderSubagents();
      } else if (res.research) {
        subagentsState.researchPipelines.research = res.research;
        renderResearchPipelines();
      } else await loadSubagents();
      toast(res.message);
    });
    form.append(footer);
    openModal(title, message, form, { warning: true });
  }

  function researchTypeSections(research) {
    const groups = arr(research.type_groups);
    const types = arr(research.types);
    const sections = groups.map(g => ({ ...g, types: types.filter(t => t.group_id === g.id) }));
    sections.push({ name: "", types: types.filter(t => !groups.some(g => g.id === t.group_id)) });
    return sections.filter(section => section.types.length);
  }

  function planPreview(plan) {
    const choices = policyRows(plan);
    const box = append(el("div", "rs-plan-preview"), policyCandidateList(choices, choices.length));
    if (choices.some(c => inactiveChoice(c.node_id, c.model))) box.append(tag("含不可用候选", "warn"));
    return box;
  }

  function skillModuleList(binding, files, update) {
    const panel = el("div", "rs-skill-modules");
    const selected = new Set(binding.modules);
    const available = new Set(files);
    const paths = [...new Set([...selected, ...files])];
    const list = el("div", "rs-module-list");
    const search = Object.assign(el("input"), { type: "search", placeholder: "搜索子模块路径" });
    search.setAttribute("aria-label", "搜索 " + binding.name + " 子模块");
    search.hidden = paths.length < 8;
    search.addEventListener("keydown", event => { if (event.key === "Enter") event.preventDefault(); });
    search.addEventListener("input", render);
    function render() {
      const query = search.value.trim().toLowerCase();
      const matches = paths.filter(path => path.toLowerCase().includes(query));
      list.replaceChildren();
      // Some research suites contain over a thousand Markdown files.
      function more(start) {
        const batch = matches.slice(start, start + 60);
        for (const path of batch) {
          const check = Object.assign(el("input"), { type: "checkbox", checked: selected.has(path) });
          check.setAttribute("aria-label", path);
          check.addEventListener("change", () => {
            if (check.checked && selected.size >= 16) {
              check.checked = false;
              return toast("每个 Skill 最多选择 16 个子模块。", "warning");
            }
            if (check.checked) selected.add(path);
            else selected.delete(path);
            update([...selected]);
          });
          list.append(append(el("label", "field-inline"), check, el("span", "", path),
            !available.has(path) && tag("未找到", "warn")));
        }
        if (start + batch.length < matches.length) list.append(button("显示更多子模块", (_, b) => {
          b.remove();
          more(start + batch.length);
        }, "button subtle compact"));
      }
      if (matches.length) more(0);
      else list.append(el("span", "rs-dim", "没有匹配的子模块"));
    }
    render();
    return append(panel, search, list);
  }

  function researchSkillPicker(type, target, { policy, expanded } = {}) {
    const inTemplate = !!expanded;
    const recommended = type?.recommended_skill_bindings ??
      arr(type?.recommended_skills).map(name => ({ name, required: false, modules: [] }));
    const defaults = policy?.skill_bindings ?? recommended;
    const available = new Map(subagentsState.availableSkills.map(skill => [skill.name.toLowerCase(), skill]));
    const box = el("div", "rs-skills full-width");
    const body = el("div", "rs-skill-body");
    const preview = el("span");
    const toggle = button("", () => {
      if (body.hidden) expanded?.add(target);
      else expanded?.delete(target);
      show(!body.hidden);
    }, "rs-skill-toggle");
    toggle.append(el("strong", "", "Skill 与子模块"), preview);
    const help = helpButton("每个任务最多选 8 个 Skill。每个 Skill 包含 SKILL.md，还可选 16 个子模块。必需项缺失或无法核实阅读时会停止该步骤，可选项不可用时跳过。任务用途和附加要求中明确指定的技能仍然生效。", "Skill 设置说明");
    const reset = button(inTemplate ? "恢复跟随节点策略" : "恢复自动推荐", () => set(null), "button subtle compact");
    const clear = button("清空 Skill", () => set([]), "button subtle compact");
    const list = el("div", "rs-skill-list");
    body.append(append(el("div", "rs-skill-tools"), reset, clear), list);
    box.append(append(el("div", "rs-skill-head"), toggle, help), body);
    function selected() { return target.skill_bindings ?? defaults; }
    function summarize() {
      const rows = selected();
      const custom = target.skill_bindings != null;
      const source = custom ? "单独设置" : inTemplate ? "跟随节点策略" : "自动推荐";
      const names = rows.map(r => r.name + (r.required ? "（必需）" : "（可选）"));
      const missing = rows.filter(r => {
        const info = available.get(r.name.toLowerCase());
        return !info || arr(r.modules).some(path => !arr(info.modules).includes(path));
      });
      const blocked = missing.some(r => r.required);
      const summary = source + " · " + (names.join("、") || "未选择");
      preview.textContent = (blocked ? "缺少必需项 · " : missing.length ? "将跳过缺失的可选项 · " : "") + summary;
      preview.classList.toggle("warning-inline", blocked);
      preview.title = preview.textContent;
      reset.hidden = !custom;
      clear.hidden = custom && !rows.length;
    }
    function set(rows) {
      target.skill_bindings = rows;
      summarize();
      render();
    }
    function render() {
      const bound = new Map(selected().map(s => [s.name.toLowerCase(), s]));
      const keys = [...new Set([...bound.keys(), ...available.keys()])];
      list.replaceChildren();
      if (!keys.length) list.append(el("span", "rs-dim", "本机未安装可用 Skill，默认可直接运行。"));
      for (const key of keys) {
        const info = available.get(key);
        const row = bound.get(key);
        const name = row?.name || info.name;
        const mode = el("select");
        mode.setAttribute("aria-label", name + " 使用方式");
        mode.append(new Option("不使用", "off"), new Option("可选", "optional"), new Option("必须使用", "required"));
        mode.value = !row ? "off" : row.required ? "required" : "optional";
        mode.addEventListener("change", () => {
          if (!row && bound.size >= 8) {
            mode.value = "off";
            return toast("每个任务最多选择 8 个 Skill。", "warning");
          }
          if (mode.value === "off") bound.delete(key);
          else bound.set(key, { name, required: mode.value === "required", modules: bound.get(key)?.modules || [] });
          set([...bound.values()]);
          $$("select", list).find(input => input.getAttribute("aria-label") === name + " 使用方式")?.focus();
        });
        const title = el("strong", "", name);
        title.title = info?.description || name;
        const line = append(el("div", "rs-skill-line"), title, !info && tag("未安装", "warn"), mode);
        const item = append(el("div", "rs-skill-item"), line);
        const files = arr(info?.modules);
        if (row && (files.length || row.modules.length)) {
          let modules;
          const browse = button("", () => {
            if (!modules) {
              modules = skillModuleList(row, files, paths => {
                bound.set(key, { ...row, modules: paths });
                target.skill_bindings = [...bound.values()];
                summarize();
                count();
              });
              item.append(modules);
            } else modules.hidden = !modules.hidden;
            browse.setAttribute("aria-expanded", String(!modules.hidden));
          }, "button compact");
          function count() {
            const paths = bound.get(key).modules;
            browse.textContent = "子模块 · " + paths.length;
            browse.title = paths.join("\n") || "选择要读取的 Markdown 文件";
            browse.classList.toggle("warning-inline", paths.some(path => !files.includes(path)));
          }
          count();
          browse.setAttribute("aria-label", name + " 子模块");
          browse.setAttribute("aria-expanded", "false");
          line.insertBefore(browse, mode);
        }
        list.append(item);
      }
    }
    function show(hidden) {
      body.hidden = hidden;
      toggle.setAttribute("aria-expanded", String(!hidden));
      if (!hidden) render();
    }
    summarize();
    show(!expanded?.has(target));
    return box;
  }

  function editResearchPolicy(type) {
    const research = subagentsState.researchPipelines.research || {};
    const rule = research.policies?.[type?.id] || {};
    const choices = policyRows(rule);
    const skills = { skill_bindings: rule.skill_bindings };
    const { form, footer } = modalForm("保存设置", async (node, modal) => {
      const v = formObject(node);
      const body = type ? { task_type: type.id, policy: {
        ...(v.route_plan_id ? { route_plan_id: v.route_plan_id } : policyRoute(choices)), ...skills, instructions: v.instructions,
        max_parallel: Number(v.max_parallel), effort: v.effort, permission_mode: v.permission_mode || undefined,
      } } : { preferences: v.preferences };
      const res = await api("/api/subagents/research/settings", body);
      subagentsState.researchPipelines.research = res.research;
      modal.close();
      renderResearchPipelines();
      toast(res.message);
    });
    const grid = el("div", "form-grid");
    if (type) {
      const permissions = Object.entries(researchPermissions);
      if (rule.inherit_permissions) permissions.unshift(["", "沿用任务和模板原有权限"]);
      const permission = field("权限上限", "permission_mode", { options: permissions,
        value: rule.inherit_permissions ? "" : rule.permission_mode || type.permission_mode,
        help: "实际权限仍受节点和步骤限制。完全访问允许操作工作区外文件。" });
      const plans = arr(research.route_plans);
      const picker = el("div", "full-width rs-policy-picker");
      const independent = () => policyNodePicker(choices, { title: "按顺序尝试" });
      if (plans.length) {
        const planField = field("模型方案", "route_plan_id", { full: true, value: rule.route_plan_id || "",
          options: [["", "独立设置"], ...plans.map(p => [p.id, p.name])],
          help: "关联后，模型顺序随方案更新。改回独立设置可保留原顺序并单独调整。" });
        const select = $("select", planField);
        const render = () => picker.replaceChildren(select.value ? planPreview(research.route_plans[select.value]) : independent());
        select.addEventListener("change", render);
        if (!research.policies?.[type.id]) {
          // Choosing a plan alone must not introduce a permission limit.
          const cap = $("select", permission);
          const inherit = new Option("沿用任务和模板原有权限", "");
          let edited = false;
          cap.addEventListener("change", () => { edited = !!cap.value; });
          select.addEventListener("change", () => {
            if (select.value) cap.prepend(inherit);
            else inherit.remove();
            if (!edited) cap.value = select.value ? "" : type.permission_mode;
          });
        }
        render();
        grid.append(planField);
      } else picker.append(independent());
      grid.append(
        picker, permission,
        field("推理强度", "effort", { options: [["", "沿用节点设置"], ["none", "无"], ["low", "低"], ["medium", "中"], ["high", "高"], ["xhigh", "很高"], ["max", "最高"]], value: rule.effort || "" }),
        field("同类任务并发上限", "max_parallel", { type: "number", min: 0, max: 16, step: 1, value: rule.max_parallel ?? 0, help: "跨项目合计。0 表示只受节点池限制。", full: true }),
        researchSkillPicker(type, skills),
        field("附加要求", "instructions", { type: "textarea", value: rule.instructions, full: true,
          help: "填写额外约束或指定技能，例如“调用 paper-workflow 技能”。临时派发时直接使用，模板选中类型时复制一份，可单独编辑或清空。", placeholder: "例如，请逐条列出证据位置和需要修改的原句。" }),
      );
    } else {
      grid.append(field("所有项目共用的协作要求", "preferences", { type: "textarea", value: research.preferences, full: true,
        placeholder: "例如，优先复用已有实验证据，独立审稿后由主 Agent 整合意见。",
        help: "会发送给主 Agent 和科研子代理。请勿填写凭据。截止时间、资源限制和操作授权请在当次对话中说明。" }));
    }
    if (type && research.policies?.[type.id]) {
      footer.prepend(button("恢复默认", () => confirmResearch("恢复「" + type.name + "」默认设置",
        "取消这一类型的节点、模型、技能、权限上限、并发和额外要求。后续派工将沿用节点池、模板及任务指定的范围。",
        "恢复默认", "/api/subagents/research/settings", { task_type: type.id, policy: null }), "button compact"));
    }
    form.append(grid, footer);
    openModal(type ? type.name + " · 节点策略" : "协作偏好", type
      ? "对模板和临时任务都生效。候选节点必须同时符合模板与任务限制，无法匹配时停止派工。" : "长期保存工作习惯。项目目录和稿件要求由主 Agent 按项目登记。", form);
  }

  function batchResearchRoutes(research, plan = null) {
    const types = arr(research.types);
    const saved = new Map(types.map(t => [t.id, policyRows(research.policies?.[t.id])]));
    const checks = new Map();
    const selected = () => types.filter(t => checks.get(t.id).checked);
    const linked = t => research.route_plans?.[research.policies?.[t.id]?.route_plan_id];
    let choices = [];
    const { form, footer } = modalForm(plan ? "保存方案" : "批量应用", async (node, modal) => {
      const task_types = selected().map(t => t.id);
      const problem = routeProblem();
      if ((!plan && !task_types.length) || problem) throw new Error(problem || "请先勾选任务类型。");
      let body;
      if (plan) {
        const route_plan = { id: plan.id, name: formObject(node).name, node_choices: choices };
        if (!plan.id || types.some(t => checks.get(t.id).checked !== (linked(t)?.id === plan.id))) {
          route_plan.task_types = task_types;
        }
        body = { route_plan };
      } else if (research.route_plans?.[source.value]) {
        body = { task_types, route_plan_id: source.value };
      } else {
        body = { task_types, ...(source.value === "pool" ? { use_pool: true } : { node_choices: choices }) };
      }
      const res = await api("/api/subagents/research/settings", body);
      subagentsState.researchPipelines.research = res.research;
      modal.close();
      renderResearchPipelines();
      toast(res.message);
    });
    form.classList.add("rs-batch-form");
    const apply = $("button[type=submit]", footer);
    const feedback = el("span");
    const selection = el("strong");
    const summary = append(el("div", "rs-batch-feedback"), selection, feedback);
    summary.setAttribute("aria-live", "polite");
    footer.prepend(summary);
    if (plan?.id) {
      footer.prepend(button("删除方案", () => confirmResearch("删除「" + plan.name + "」",
        "关联任务将改为独立设置，保留删除前的节点、模型和尝试顺序。", "删除方案",
        "/api/subagents/research/settings", { remove_route_plan: plan.id }), "button danger compact"));
    }

    const count = el("span", "rs-dim");
    const all = Object.assign(el("input"), { type: "checkbox" });
    const targets = el("div", "rs-batch-targets");
    for (const section of researchTypeSections(research)) {
      if (section.name) targets.append(el("h4", "rs-type-group", section.name));
      for (const type of section.types) {
        const check = Object.assign(el("input"), { type: "checkbox", value: type.id });
        check.setAttribute("aria-label", type.name);
        check.checked = !!plan?.id && linked(type)?.id === plan.id;
        check.addEventListener("change", update);
        checks.set(type.id, check);
        const current = linked(type)?.name || policyLabel(saved.get(type.id)) || "沿用节点池";
        const item = append(el("label"), check, append(el("span"), el("strong", "", type.name), el("small", "", current)));
        item.title = type.name + " · " + current;
        if (!section.name && research.type_groups?.length) item.classList.add("rs-standalone-type");
        targets.append(item);
      }
    }
    all.addEventListener("change", () => {
      for (const check of checks.values()) check.checked = all.checked;
      update();
    });
    const left = append(el("section", "rs-batch-left"),
      append(el("div", "rs-batch-head"), el("strong", "", plan ? "关联任务" : "任务类型"), count,
        append(el("label"), all, "全选")), targets);

    const plans = plan ? [] : arr(research.route_plans).map(p => [p.id, "关联方案 · " + p.name]);
    const presets = types.filter(t => saved.get(t.id).length).map(t => [t.id, "复制一次 · " + t.name]);
    const sourceField = field("顺序来源", "route_source", { options: [
      ["", plan?.id ? "方案当前顺序" : "手动设置节点和模型"], ...plans, ...presets,
      ...(!plan ? [["pool", "沿用节点池（清除指定顺序）"]] : []),
    ] });
    const source = $("select", sourceField);
    const picker = el("div", "rs-batch-picker");
    const same = button("勾选同顺序的任务", () => {
      const rows = saved.get(source.value);
      for (const [id, other] of saved) {
        if (rows.length === other.length && rows.every((row, i) =>
          row.node_id === other[i].node_id && row.model === other[i].model)) checks.get(id).checked = true;
      }
      update();
    }, "button compact");
    const nameField = plan && field("方案名称", "name", { required: true, value: plan.name, placeholder: "例如 调研与设计" });
    if (nameField) $("input", nameField).maxLength = 60;
    const right = append(el("section", "rs-batch-right"), nameField,
      append(el("div", "rs-batch-source"), sourceField, same), picker);

    function routeProblem() {
      if (source.value === "pool") return "";
      if (!choices.length) return "请先选择节点或套用已有顺序。";
      const used = new Map();
      for (const { node_id, model } of choices) {
        if (inactiveChoice(node_id, model)) return "请先移除失效项或改选可用模型。";
        const models = used.get(node_id) || new Set();
        if (models.size && (!model || models.has("") || models.has(model))) return "同一节点的每一行都要指定不同的模型。";
        models.add(model);
        used.set(node_id, models);
      }
      return "";
    }
    function update() {
      const tasks = selected();
      const n = tasks.length;
      $(".modal-error", form)?.remove();
      all.checked = n === types.length;
      all.indeterminate = n > 0 && !all.checked;
      count.textContent = "已选 " + n + " / " + types.length;
      selection.hidden = !n;
      selection.textContent = tasks.map(t => t.name).join("、");
      selection.title = selection.textContent;
      const problem = routeProblem();
      const hint = source.value === "pool" ? "沿用节点池" : choices.length + " 个候选";
      const detach = !plan && !research.route_plans?.[source.value] && tasks.some(linked);
      feedback.textContent = !n && !plan ? "" : problem || hint + (detach ? " · 解除所选任务的方案关联" : "");
      feedback.classList.toggle("warning-inline", !!problem && !!choices.length || detach);
      if (!apply.hasAttribute("aria-busy")) {
        apply.disabled = !plan && !n || !!problem;
        apply.textContent = plan ? (n ? "保存并同步 " + n + " 类任务" : "保存方案")
          : n ? "应用到 " + n + " 类任务" : "批量应用";
      }
    }
    function loadSource() {
      const selectedPlan = research.route_plans?.[source.value];
      choices = policyRows(selectedPlan || (source.value ? research.policies?.[source.value] : plan));
      same.hidden = !saved.has(source.value);
      picker.replaceChildren(selectedPlan ? planPreview(selectedPlan) : source.value === "pool"
        ? notice("将清除所选任务的指定节点和模型，恢复自动调度。节点池、模板和单步限制仍然有效。", "warning")
        : policyNodePicker(choices, { title: "尝试顺序", requireSelection: true, onChange: update }));
      update();
    }
    source.addEventListener("change", loadSource);
    loadSource();
    form.append(append(el("div", "rs-batch-grid"), left, right), footer);
    openModal(plan ? (plan.id ? "编辑模型方案" : "新建模型方案") : "批量设置节点",
      plan ? "勾选的任务会同步方案的节点和模型顺序。取消关联后保留原顺序。各任务的权限与附加要求独立保存。"
        : "关联方案后自动同步。复制一次或手动设置后独立使用。各任务的权限、推理强度、并发上限和附加要求保持不变。", form);
  }

  function editTaskType(type = null, copy = false) {
    const { form, footer } = modalForm("保存类型", async (node, modal) => {
      const definition = formObject(node);
      if (type) definition[copy ? "copy_from" : "id"] = type.id;
      const res = await api("/api/subagents/research/settings", { type_definition: definition });
      subagentsState.researchPipelines.research = res.research;
      const closed = modal.close();
      renderResearchPipelines();
      toast(res.message);
      if (closed && (!type || copy)) {
        const created = arr(res.research.types).find(t => t.id === res.task_type);
        if (created) editResearchPolicy(created);
      }
    });
    const grid = el("div", "form-grid");
    grid.append(field("任务名称", "name", { value: copy ? type.name + "（副本）" : type?.name,
      placeholder: "例如 论文摘要润色", required: true, full: true }));
    const groups = arr(subagentsState.researchPipelines.research?.type_groups);
    if (groups.length) grid.append(field("任务分组", "group_id", { value: type?.group_id || "", full: true,
      options: [...groups.map(g => [g.id, g.name]), ["", "单独列出"]], help: "用于归类显示，不改变站点适用范围。" }));
    if (!type) {
      grid.append(field("站点任务类别", "category", { options: saTaskCategoryOptions, value: "general" }),
      field("短任务默认权限", "permission_mode", { value: "workspace_read",
        options: ["workspace_read", "workspace_write"].map(key => [key, researchPermissions[key]]) }));
    }
    grid.append(field("任务用途", "purpose", { type: "textarea", full: true, value: type?.purpose,
      placeholder: "例如 仅修改语法和表达，保留原文的主张及证据。", help: "说明这类任务要做什么、交付什么。主 Agent 据此选择任务，模板和临时派发的子代理都会收到。具体约束可写在附加要求里。" }));
    $("input[name=name]", grid).maxLength = 60;
    $("textarea", grid).maxLength = 600;
    form.append(grid, footer);
    openModal(copy ? "复制任务类型" : type ? "编辑任务类型" : "新增任务类型", copy
      ? "新类型会沿用原任务的模型方案或独立顺序，复制权限、并发和附加要求。保存后可单独调整。"
      : type ? "修改名称和用途后，原有模板与节点设置会继续关联该类型。" : "保存类型后可以配置候选节点、模型和权限。", form);
  }

  function enableTaskTypeSorting(rows, types) {
    let source = -1;
    const clearDrag = () => {
      if (source < 0) return;
      source = -1;
      for (const row of rows.children) row.classList.remove("dragging", "drop-before", "drop-after");
      if (subagentsState.researchPipelines?.research?.types !== types) renderResearchPipelines();
    };
    async function move(from, to, keyboard = false) {
      if (from < 0 || from === to || to < 0 || to >= types.length || rows.ariaBusy === "true") return;
      const order = types.map(type => type.id);
      order.splice(to, 0, ...order.splice(from, 1));
      rows.ariaBusy = "true";
      try {
        const res = await api("/api/subagents/research/settings", { type_order: order });
        subagentsState.researchPipelines.research = res.research;
        renderResearchPipelines();
        if (keyboard && researchView.section === "policies") $$(".rs-policy-grip")[to]?.focus();
      } catch (error) {
        showError(error);
      } finally {
        rows.removeAttribute("aria-busy");
      }
    }
    for (const [index, row] of [...rows.children].entries()) {
      const grip = $(".rs-policy-grip", row);
      grip.draggable = true;
      grip.addEventListener("dragstart", event => {
        if (rows.ariaBusy === "true") return event.preventDefault();
        source = index;
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("application/x-agent-switch-task-index", String(index));
        event.dataTransfer.setDragImage(grip.parentElement, grip.offsetWidth / 2, grip.parentElement.offsetHeight / 2);
        row.classList.add("dragging");
      });
      grip.addEventListener("dragend", clearDrag);
      grip.addEventListener("keydown", event => {
        if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
        event.preventDefault();
        move(index, index + (event.key === "ArrowUp" ? -1 : 1), true);
      });
      row.addEventListener("dragover", event => {
        if (source < 0 || source === index) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        row.classList.add(source < index ? "drop-after" : "drop-before");
      });
      row.addEventListener("dragleave", event => {
        if (!row.contains(event.relatedTarget)) row.classList.remove("drop-before", "drop-after");
      });
      row.addEventListener("drop", event => {
        if (source < 0) return;
        event.preventDefault();
        move(source, index);
        clearDrag();
      });
    }
  }

  function policyCandidateList(choices, limit = 4) {
    if (!choices.length) return el("div", "", "沿用节点池");
    const list = el("ol", "rs-policy-candidates");
    for (const [index, choice] of choices.slice(0, limit).entries()) {
      const node = subagentsState.pool.find(n => n.node_id === choice.node_id);
      const model = choice.model || appModelLabel(node?.model) || "节点默认";
      list.append(append(el("li", "", (index + 1) + "、"), el("span", "", node?.name || choice.node_id), " · " + model));
    }
    return list;
  }

  function routePlanCards(research) {
    const cards = el("div", "rs-plan-cards");
    for (const plan of arr(research.route_plans)) {
      const members = arr(research.types).filter(t => research.policies?.[t.id]?.route_plan_id === plan.id);
      const choices = policyRows(plan);
      const edit = button("编辑", () => batchResearchRoutes(research, plan), "button compact");
      edit.setAttribute("aria-label", "编辑方案 " + plan.name);
      const count = el("span", "rs-plan-count", members.length + " 类任务 · " + choices.length + " 个候选");
      count.title = members.map(t => t.name).join("、");
      cards.append(append(el("section", "panel rs-plan-card"),
        append(el("div", "rs-row"), el("h3", "", plan.name), edit),
        append(el("div", "rs-row"), count, choices.some(c => inactiveChoice(c.node_id, c.model)) && tag("含不可用候选", "warn")),
        policyCandidateList(choices)));
    }
    return cards;
  }

  function renderResearchPolicies(research) {
    const root = $("#rs-policies");
    // Keep the drag source mounted while live pipeline events refresh the view.
    if ($(".rs-policy.dragging", root)) return;
    const types = arr(research.types);
    const hasGroups = arr(research.type_groups).length > 0;
    const grouped = hasGroups && !researchView.sortingTypes;
    const sections = grouped ? researchTypeSections(research) : [{ name: "", types }];
    const lists = sections.map(section => {
      const rows = el("div", "panel rs-policy-list");
      if (section.name) rows.append(el("h3", "rs-type-group", section.name));
      for (const type of section.types) rows.append(policyRow(type));
      if (!grouped) enableTaskTypeSorting(rows, types);
      return rows;
    });
    function policyRow(type) {
      const rule = research.policies?.[type.id];
      const plan = research.route_plans?.[rule?.route_plan_id];
      const choices = policyRows(rule);
      const unavailable = choices.filter(c => inactiveChoice(c.node_id, c.model)).length;
      const effort = ({ none: "无", low: "低", medium: "中", high: "高", xhigh: "很高", max: "最高" })[rule?.effort];
      const meta = [(rule && !rule.inherit_permissions ? "上限 · " : "短任务 · ") + researchPermissions[rule?.permission_mode || type.permission_mode], effort && "推理" + effort,
        rule?.max_parallel ? "并发 " + rule.max_parallel : "", rule?.instructions ? "有附加要求" : "",
        rule?.skill_bindings != null && "Skill " + rule.skill_bindings.length].filter(Boolean);
      const edit = button("配置", () => editResearchPolicy(type), "button compact");
      edit.setAttribute("aria-label", "配置" + type.name);
      const rename = button("编辑", () => editTaskType(type), "button compact");
      const copy = button("复制", () => editTaskType(type, true), "button compact");
      rename.setAttribute("aria-label", "编辑类型 " + type.name);
      copy.setAttribute("aria-label", "复制类型 " + type.name);
      const grip = button("", null, "rs-policy-grip");
      grip.title = "拖动或使用上下方向键调整顺序";
      grip.setAttribute("aria-label", "调整顺序 " + type.name);
      grip.setAttribute("aria-keyshortcuts", "ArrowUp ArrowDown");
      const identity = append(el("div"), el("strong", "", type.name), el("small", "", rule ? "已配置" : "默认设置"));
      identity.title = type.purpose || "";
      const source = plan ? button(plan.name, () => batchResearchRoutes(research, plan), "rs-plan-link") : policyCandidateList(choices);
      if (plan) source.setAttribute("aria-label", "编辑" + type.name + "关联的方案 " + plan.name);
      return append(el("div", "rs-policy"),
        append(el("div", "rs-policy-name"), !grouped && grip, identity),
        source,
        append(el("span", "rs-dim", meta.join(" · ")), unavailable ? tag(unavailable === choices.length ? "所选节点不可用" : "部分候选已失效", "warn") : null),
        append(el("div", "rs-policy-actions"), edit, rename, copy));
    }
    const cards = routePlanCards(research);
    const header = append(el("div", "rs-row"), append(el("h2", "", "模型方案"),
      helpButton("设置节点和模型的尝试顺序，关联同一方案的任务随之更新。每个任务单独保存权限、推理强度、并发上限和附加要求。", "模型方案说明")),
      append(el("div", "heading-actions"), button("＋ 新建方案", () => batchResearchRoutes(research, {}), "button primary compact")));
    const taskHeader = append(el("div", "rs-row"), append(el("h2", "", "任务类型"),
      helpButton("节点范围和权限上限适用于临时任务和流程模板。未配置时，短任务使用默认权限，模板沿用各步骤的权限。", "节点策略说明")),
      append(el("div", "heading-actions"),
        hasGroups && button(grouped ? "调整任务顺序" : "完成排序", () => {
          researchView.sortingTypes = grouped;
          renderResearchPolicies(research);
        }, "button compact"),
        types.length && button("批量设置节点", () => batchResearchRoutes(research), "button compact"),
        button("＋ 新增任务类型", () => editTaskType(), "button compact")));
    root.replaceChildren(header, ...(cards.childElementCount ? [cards] : []), taskHeader, ...lists);
    if (!types.length) root.append(empty("暂无任务类型", ""));
  }

  function taskBadge(task, pipes) {
    if (task.status === "completed") return ["任务已完成", "good"];
    if (task.status === "cancelled") return ["已中止", "neutral"];
    if (task.status === "waiting_user") return ["等待用户授权", "warn"];
    if (task.expired || Date.parse(task.deadline) <= Date.now()) return ["截止收尾中", "warn"];
    if (pipes.some(p => ["awaiting_agent", "waiting_confirm"].includes(p.status))) return ["待主 Agent 决策", "purple"];
    if (pipes.some(p => p.status === "running" && (p.experiment_pending || p.artifacts?.research?.experiment_pending) === "monitor")) return ["实验监督中", "purple"];
    if (pipes.some(p => ["pending", "running", "cancelling"].includes(p.status))) return ["子代理执行中", "good"];
    if (pipes[0]?.status === "failed" && Date.parse(pipes[0].finished_at) >= Date.parse(task.updated_at)) return ["执行失败 · 待处理", "bad"];
    return ["主 Agent 处理中", "purple"];
  }

  async function revisionHistory(task) {
    const data = await api("/api/subagents/research/task?id=" + encodeURIComponent(task.id));
    if (researchView.taskId !== task.id) return;
    const root = el("div", "rs-history");
    const reports = arr(data.task?.reports);
    for (let i = reports.length - 1; i >= 0; i--) {
      const report = reports[i], previous = reports[i - 1];
      const before = arr(previous?.issues), current = arr(report.issues);
      const closed = before.filter(item => !current.includes(item));
      const added = current.filter(item => !before.includes(item));
      const box = append(el("article", "rs-revision"),
        append(el("div", "rs-row"), el("strong", "", report.version || "进展记录"), el("small", "", date(report.updated_at))),
        el("p", "", report.summary || report.action));
      if (previous) box.append(el("small", "", "相比上一条记录，新增 " + added.length + " 项，移出待办 " + closed.length + " 项。"));
      for (const item of current) box.append(el("p", "rs-issue", (added.includes(item) ? "新增 · " : "待处理 · ") + item));
      for (const item of closed) box.append(el("p", "rs-closed", "移出待办 · " + item));
      for (const path of arr(report.artifacts)) box.append(el("div", "sa-iso-path", path));
      const linked = arr(data.pipelines).find(p => p.id === report.pipeline_id);
      if (linked) box.append(button("查看流水线 · " + linked.title, () => {
        closeModal();
        selectResearchPipeline(linked.id);
      }, "button compact"));
      root.append(box);
    }
    if (!reports.length) root.append(empty("暂无版本记录", ""));
    openModal("版本与审稿意见", "按主 Agent 上报的时间排列。问题按原文对照，移出待办也可能源于改写。", root);
  }

  function selectResearchPipeline(id) {
    subagentsState.selectedPipelineId = id;
    renderResearchPipelines();
  }

  function renderResearchProjects(research, pipes) {
    const root = $("#rs-projects"), projects = arr(research.projects);
    const deleted = projects.filter(p => p.deleted_at);
    const hiddenIds = new Set(deleted.map(p => p.id));
    const tasks = arr(research.tasks).filter(t => !hiddenIds.has(t.project_id));
    const old = pipes.filter(p => !p.task_id && !p.config?.task_id);
    const byTask = id => pipes.filter(p => (p.task_id || p.config?.task_id) === id);
    const isOpen = t => !["completed", "cancelled"].includes(t.status);
    const active = tasks.filter(isOpen);
    if (!tasks.some(t => t.id === researchView.taskId) && !(researchView.taskId === "legacy" && old.length)) {
      researchView.taskId = active[0]?.id || tasks[0]?.id || (old.length ? "legacy" : "");
    }
    const selected = tasks.find(t => t.id === researchView.taskId);
    const choose = task => {
      researchView.taskId = task.id;
      subagentsState.selectedPipelineId = "";
      renderResearchPipelines();
    };
    const cards = el("div", "rs-project-list");
    const projectOrder = [...new Set([...active, ...tasks].map(task => task.project_id))];
    for (const id of projectOrder) {
      const project = projects.find(p => p.id === id);
      if (!project) continue;
      const latest = tasks.find(t => t.project_id === project.id);
      if (!latest) continue;
      const runs = byTask(latest.id);
      const card = button("", () => choose(latest), "rs-project");
      card.setAttribute("aria-pressed", String(project.id === selected?.project_id));
      card.title = project.workspace_dir;
      const working = runs.find(p => ["running", "pending", "awaiting_agent"].includes(p.status));
      append(card, append(el("div", "rs-row"), el("strong", "", project.name), tag(...taskBadge(latest, runs))),
        el("span", "rs-current", working?.current_action || latest.action || latest.goal),
        el("small", "", [project.venue, researchClient[latest.client] || "主 Agent", runs.length + " 条流水线"].filter(Boolean).join(" · ")));
      cards.append(card);
    }
    const tools = el("div", "heading-actions");
    if (deleted.length) tools.append(button("已删除项目 (" + deleted.length + ")", () => {
      const list = el("div", "rs-history");
      for (const item of deleted) {
        const restore = button("恢复", async () => {
          const res = await api("/api/subagents/research/project", { project_id: item.id, deleted: false });
          subagentsState.researchPipelines = res.research_pipelines;
          researchView.taskId = arr(research.tasks).find(t => t.project_id === item.id)?.id || "";
          subagentsState.selectedPipelineId = "";
          closeModal();
          renderSubagents();
          toast(res.message);
        }, "button compact");
        list.append(append(el("div", "rs-revision"),
          append(el("div", "rs-row"), el("h3", "", item.name), restore),
          el("small", "", item.workspace_dir + " · " + date(item.deleted_at) + " 删除")));
      }
      openModal("已删除项目", "恢复后可查看所有历史任务。在原工作区登记新任务也会自动恢复项目。", list);
    }, "button compact"));
    if (old.length) tools.append(button("旧版记录 (" + old.length + ")", () => choose({ id: "legacy" }), "button compact"));
    const title = append(el("div", "rs-row rs-title"), el("h2", "", "科研项目"),
      el("span", "rs-dim", active.length + " 项进行中 · " + tasks.length + " 次科研任务"), tools);
    root.replaceChildren(title, cards);
    if (!selected) {
      if (!tasks.length) {
        root.append(empty("暂无科研任务", "", researchGuide, "如何发起任务"));
      }
      if (old.length) root.append(append(el("h3", "", "旧版运行记录"),
        helpButton("接续工作时，请主 Agent 核对现有成果后登记新任务。", "接续旧版任务")));
      return { pipelines: old, selectedTask: null };
    }
    const project = selected.project || projects.find(p => p.id === selected.project_id) || {};
    const runs = byTask(selected.id);
    const summary = el("article", "panel rs-task");
    const history = tasks.filter(t => t.project_id === selected.project_id);
    const picker = el("select", "rs-task-picker");
    picker.setAttribute("aria-label", "切换科研任务");
    history.forEach((task, i) => picker.append(new Option((i ? "历史 · " : "最近 · ") + date(task.created_at) + " · " + task.goal, task.id)));
    picker.value = selected.id;
    picker.addEventListener("change", () => choose(history.find(t => t.id === picker.value)));
    const actions = append(el("div", "heading-actions"),
      button("版本与审稿意见", () => revisionHistory(selected), "button compact"));
    if (!history.some(isOpen) && !history.some(t => byTask(t.id).some(p =>
      ["pending", "running", "cancelling", "waiting_confirm", "awaiting_agent"].includes(p.status)))) {
      actions.append(button("删除项目", () => confirmResearch("删除项目「" + project.name + "」？",
        "将从项目进展中移除整个项目及其 " + history.length + " 次任务。工作区文件和记录都会保留，可从「已删除项目」恢复。",
        "删除项目", "/api/subagents/research/project", { project_id: selected.project_id, deleted: true }),
      "button compact danger"));
    }
    if (isOpen(selected)) actions.append(button("中止任务", () => confirmResearch("中止整个科研任务？",
      "将停止本次任务的所有后续派工并中止关联流水线。独立实验、外部监视器和主 Agent 需单独停止，已写入的文件会保留。",
      "中止任务", "/api/subagents/research/stop", { task_id: selected.id }), "button compact danger"));
    summary.append(append(el("div", "rs-row"), el("h3", "", selected.goal), tag(...taskBadge(selected, runs)), actions));
    if (history.length > 1) summary.append(picker);
    const facts = el("div", "rs-facts");
    const deadline = selected.deadline ? date(selected.deadline, { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }) + " 北京时间" : "";
    for (const [label, value] of [
      ["主 Agent 动态", selected.action], ["当前版本", selected.version || "尚未上报"],
      ["审稿待办", arr(selected.issues).length + " 项"], ["截止收尾", deadline || "未指定时间"],
    ]) facts.append(append(el("div"), el("small", "", label), el("strong", "", value || "—")));
    summary.append(facts);
    if (selected.status === "waiting_user") summary.append(notice("请回到主会话处理授权。", "warning"));
    if (isOpen(selected) && (selected.expired || Date.parse(selected.deadline) <= Date.now())) {
      summary.append(notice("已到截止时间。现有流水线可以完成交接，不再新开或重跑。", "warning"));
    }
    if (selected.summary) summary.append(el("p", "rs-copy", selected.summary));
    const more = append(el("details", "rs-context"), el("summary", "", "项目约定与本次限制"));
    const context = [["工作区", project.workspace_dir], ["主稿", project.manuscript_filename], ["代码目录", project.code_workspace_dir],
      ["论文类型", project.kind], ["投稿目标", project.venue], ["语言", ({ zh: "中文", en: "英文", bilingual: "中英文同步" })[project.language]],
      ["项目约定", project.conventions], ["实验协议", project.experiment_protocol], ["本轮重点", selected.focus],
      ["计算资源", selected.resources], ["仅用 CPU", selected.cpu_only ? "新派发的本地子进程隐藏 CUDA 和 ROCm 设备，外部作业需另行核对。" : ""],
      ["停止条件", selected.stop_condition],
      ["本地提交授权", selected.allow_git_commit ? "本次允许" : "未授权"], ["任务编号", selected.id]];
    more.open = researchView.expandedTask === selected.id;
    more.addEventListener("toggle", () => {
      if (more.isConnected) researchView.expandedTask = more.open ? selected.id : "";
    });
    more.append(kv(context.filter(([, value]) => value)));
    summary.append(append(el("div", "rs-row"), more, el("small", "", "主 Agent 最近上报 " + date(selected.updated_at))));
    root.append(summary);
    if (!runs.length) root.append(el("p", "rs-copy", "本次任务暂无流水线记录"));
    return { pipelines: runs, selectedTask: selected };
  }

  function renderResearchPipelines() {
    const tplRoot = $("#sa-pipeline-templates");
    const listRoot = $("#sa-pipeline-list");
    const detailRoot = $("#sa-pipeline-detail");
    if (!tplRoot || !listRoot || !detailRoot) return;

    const rp = subagentsState.researchPipelines || { modules: [], templates: [], pipelines: [], pool_summary: {} };
    const section = researchView.section;
    $$("[data-research-view]").forEach(btn => btn.setAttribute("aria-pressed", String(btn.dataset.researchView === section)));
    for (const id of ["projects", "policies", "templates"]) $("#rs-" + id).hidden = section !== id;
    $("#rs-pipelines").hidden = section !== "projects";
    if (section === "policies") return renderResearchPolicies(rp.research || {});
    const banner = $("#sa-pipeline-pool-banner");
    if (banner) {
      const active = subagentsState.pool.filter((n) => n.enabled && !n.unavailable_reason);
      banner.textContent = `已启用 ${active.length} 个节点`;
    }

    const templates = arr(rp.templates);
    $("#sa-pipeline-new-method-button").hidden = !rp.method_paper_template || templates.some((t) => t.id === "method_paper");
    tplRoot.replaceChildren(...templates.map((tpl) => {
      const card = el("article", "sa-tpl-card");
      const stages = templateStages(tpl, rp.research || {});
      const mode = tpl.execution_mode || "autonomous";
      const head = append(el("div", "sa-tpl-head"),
        append(el("h3", "", tpl.name), tpl.description && helpButton(tpl.description, "模板简介")),
        tag(saExecutionModes[mode] + " · " + stages.length + " 个阶段", "purple"));
      const actions = el("div", "sa-model-actions");
      actions.append(button("编辑模板", () => pipelineTemplateDialog(tpl), "button compact"));
      actions.append(button("复制", () => pipelineTemplateDialog({ ...tpl, id: undefined, name: `${tpl.name}（副本）` }), "button compact"));
      actions.append(button("删除", () => {
        const { form, footer } = modalForm("删除模板", async (_, modal) => {
          const res = await api("/api/subagents/pipelines/template/delete", { id: tpl.id });
          subagentsState.researchPipelines.templates = arr(res.templates);
          modal.close();
          renderResearchPipelines();
          toast(res.message);
        });
        form.append(footer);
        openModal(`删除「${tpl.name}」？`, "删除模板会移除其中的自定义配置。已有运行记录和工作区文件将保留。", form, { warning: true });
      }, "button danger compact"));
      const fullAccess = stages.some(st => arr(st.steps).some(step => step.permission_mode === "full_access"));
      return append(card, head, templateFlow(stages, mode),
        append(el("div", "sa-tpl-foot"), fullAccess && tag("含完全访问步骤", "warn"), actions));
    }));

    if (section !== "projects") return;
    const detailed = new Map(arr(rp.pipelines).map(p => [p.id, p]));
    const all = Array.isArray(rp.summaries) ? rp.summaries.map(p => detailed.get(p.id) || p) : arr(rp.pipelines);
    const { pipelines, selectedTask } = renderResearchProjects(rp.research || {}, all);
    const previousListScroll = listRoot.scrollTop;
    $("#rs-pipelines").hidden = !pipelines.length;
    if (!pipelines.length) {
      listRoot.replaceChildren();
      detailRoot.replaceChildren();
      return;
    }

    if (!subagentsState.selectedPipelineId || !pipelines.some((p) => p.id === subagentsState.selectedPipelineId)) {
      subagentsState.selectedPipelineId = pipelines[0].id;
    }

    listRoot.replaceChildren(...pipelines.map((p) => {
      const [stText, stKind] = saPipelineStatusMeta[p.status] || [p.status, "neutral"];
      const btn = el("button", "sa-pipe-item" + (subagentsState.selectedPipelineId === p.id ? " selected" : ""));
      btn.type = "button";
      btn.title = p.title;
      append(btn, append(el("div", "sa-pipe-item-top"),
        el("strong", "", p.title || "科研流水线"), tag(stText, stKind)),
        el("div", "sa-pipe-item-sub", [date(p.created_at), (p.stage_count || arr(p.stages).length) + " 个阶段"].join(" · ")),
        el("div", "sa-pipe-item-sub", p.current_action || ""));
      btn.addEventListener("click", () => {
        subagentsState.selectedPipelineId = p.id;
        renderResearchPipelines();
      });
      return btn;
    }));

    const cur = pipelines.find((p) => p.id === subagentsState.selectedPipelineId) || pipelines[0];
    listRoot.scrollTop = previousListScroll;
    if (!detailed.has(cur.id)) {
      detailRoot.replaceChildren(el("p", "rs-copy", "正在读取本轮详情…"));
      if (researchView.fetching !== cur.id) {
        researchView.fetching = cur.id;
        api("/api/subagents/pipeline?id=" + encodeURIComponent(cur.id)).then(res => {
          if (!res.pipeline || res.pipeline.id !== cur.id) throw new Error("运行记录不可用");
          if (rp !== subagentsState.researchPipelines || arr(rp.pipelines).some(p => p.id === cur.id)) return;
          rp.pipelines.push(res.pipeline);
        }).catch(error => {
          if (subagentsState.selectedPipelineId === cur.id) detailRoot.replaceChildren(notice(error.message, "danger"));
        }).finally(() => {
          if (researchView.fetching === cur.id) researchView.fetching = "";
          if (subagentsState.selectedPipelineId === cur.id && (rp !== subagentsState.researchPipelines || arr(rp.pipelines).some(p => p.id === cur.id))) renderResearchPipelines();
        });
      }
      return;
    }
    const [curStText, curStKind] = saPipelineStatusMeta[cur.status] || [cur.status, "neutral"];
    const isRunning = ["pending", "running", "cancelling"].includes(cur.status);
    const isWaitingConfirm = cur.status === "waiting_confirm";
    const method = isMethodPaper(cur.config);
    // Old method-paper runs handed off at each stage. Saved templates use the new default.
    const executionMode = cur.config?.execution_mode || (method ? "stage_by_stage" : "autonomous");
    const existing = method && cur.config.start_mode === "existing";
    const awaitingAgent = cur.status === "awaiting_agent";
    const research = cur.artifacts?.research || {};

    const headActions = el("div", "heading-actions");
    if (isRunning || awaitingAgent || isWaitingConfirm) {
      headActions.append(button(cur.status === "cancelling" ? "正在中止…" : "中止流水线", (_, b) => busy(b, async () => {
        const res = await api("/api/subagents/pipelines/cancel", { id: cur.id });
        if (res.research_pipelines) subagentsState.researchPipelines = res.research_pipelines;
        renderSubagents();
        toast(res.message);
      }, "中止中"), "button danger compact"));
    } else {
      if (!cur.config?.task_id || ["completed", "cancelled"].includes(selectedTask?.status)) {
        headActions.append(button("删除记录", () => confirmResearch("删除这条运行记录？", "仅移除本机运行记录，工作区文件保持不变。", "删除记录", "/api/subagents/pipelines/delete", { id: cur.id }), "button danger compact"));
      }
    }

    const detailHead = append(
      el("div", "sa-detail-head"),
      append(
        el("div"),
        el("h3", "", cur.title),
        append(
          el("div", "sa-detail-sub"),
          tag(curStText, curStKind),
          tag(method ? research.phase || "方法论文" : arr(rp.research?.types).find(t => t.id === cur.stages?.[cur.current_stage_idx]?.steps?.[0]?.task_type)?.name || "自定义流程", "purple"),
          cur.template_name ? el("span", "", `模板：${cur.template_name}`) : null,
          el("span", "", `创建于 ${date(cur.created_at)}`),
        ),
      ),
      headActions,
    );

    const facts = [
      ["当前进度", `${existing ? "已处理 " : ""}${cur.completed_stages || 0} / ${cur.stage_count || arr(cur.stages).length} 阶段 · ${cur.current_action || "—"}`],
      ["执行模式", cur.config?.auto_continue ? "旧版记录" : saExecutionModes[executionMode]],
      ["节点优先顺序", pipelineRouteLabel(cur.config) || (arr(cur.stages).some(stage => arr(stage.steps).some(s => arr(s.node_order).length)) ? "按各步骤的节点策略" : "沿用节点池")],
      ["论文外层工作区", cur.workspace_dir || "—"],
      ["内层代码实验仓", cur.code_workspace_dir || "复用外层目录"],
      ["文稿配置", `${cur.config?.language || "en"} · ${cur.config?.manuscript_format || "latex"} · ${cur.config?.manuscript_filename || "paper_main.tex"}` + (cur.config?.page_limit ? ` · 限 ${cur.config.page_limit} 页` : "")],
      ["目标顶会 / 图风", [cur.config?.venue, cur.config?.figure_style].filter(Boolean).join(" · ") || "默认学术规范"],
      ["文稿路径", cur.artifacts?.versioned_manuscript_path || cur.artifacts?.manuscript_path || "—"],
    ];
    if (method) {
      facts.splice(1, 0,
        ["实验轮次", cur.stages?.[1]?.status === "skipped" ? "已跳过" : `${research.experiment_round ?? 0} / ${cur.config.max_experiment_rounds} · 每 ${cur.config.monitor_minutes} 分钟检查`],
        ["审稿轮次", `${research.review_round ?? 0} / ${cur.config.max_review_rounds}`],
        ["Git 本地自动提交", cur.config.git_commit ? "已启用" : "已关闭"]);
      const protocol = research.protocol;
      if (protocol?.checks) facts.splice(3, 0,
        ["定向实验目标", protocol.objective], ["核验项", arr(protocol.checks).join("、")]);
      else if (protocol) facts.splice(3, 0,
        ["最近一次验证集综合排名", research.rank ? `第 ${research.rank} 名 · 共 ${arr(protocol.baselines).length + 1} 种方法` : "等待实验结果"],
        ["评测基准", protocol.benchmark],
        ["综合指标", `${protocol.metric} · ${protocol.direction === "min" ? "越低越好" : "越高越好"} · ${protocol.aggregation}`]);
      if (existing) {
        const labels = scopes => arr(scopes).map(scope => takeoverScopes[scope] || scope).join("、");
        facts.splice(1, 0, ["接手已有论文", labels(cur.config.takeover_scopes)],
          ["评估后执行范围", labels(research.actions) || "等待现稿评估"]);
        if (cur.artifacts?.original_manuscript_path) facts.push(["原主稿备份", cur.artifacts.original_manuscript_path]);
      }
      if (cur.artifacts?.pdf_path) facts.push(["定稿 PDF", cur.artifacts.pdf_path]);
      if (arr(cur.artifacts?.figures).length) facts.push(["论文图件", cur.artifacts.figures.join(" · ")]);
    }
    const factsGrid = el("div", "sa-detail-facts");
    for (const [k, v] of facts) {
      factsGrid.append(append(el("div"), el("small", "", k), el("strong", "", display(v, "—"))));
    }

    const stageBar = el("div", "stage-map");
    arr(cur.stages).forEach((stage, i) => {
      const node = button(stage.title || "阶段 " + (i + 1), () => {
        const card = stagesWrap.children[i];
        card?.scrollIntoView({block: "nearest"});
        card?.focus({preventScroll: true});
      }, "stage-jump " + (stage.status || "pending"));
      node.dataset.step = String(i + 1);
      stageBar.append(node);
    });
    const parts = [detailHead, stageBar];
    const live = subagentsState.runs.filter(r => r.pipeline_id === cur.id && saActiveStatuses.has(r.status));
    for (const run of live) {
      const elapsed = el("span", "", researchDuration(run));
      elapsed.dataset.researchElapsed = run.id;
      parts.push(append(el("div", "rs-activity"),
        el("strong", "", [run.provider_name, run.model, run.effort].filter(Boolean).join(" · ")),
        el("span", "", (run.current_action || saStatusLabels[run.status] || "正在执行") + "　"), elapsed));
    }
    if (research.monitor) {
      const m = research.monitor;
      parts.push(append(el("div", "rs-activity"), el("strong", "", "最近一次实验监督 · " + date(m.updated_at)),
        el("span", "", [({ running: "运行中", complete: "已完成", unknown: "待核实", paused: "暂停", interrupted: "中断" })[m.state] || m.state,
          m.stage, ...Object.entries(m.counts || {}).map(([key, value]) => key + " " + value), m.progress, m.summary, m.detail].filter(Boolean).join(" · "))));
    }
    parts.push(factsGrid);
    if (cur.error_message) parts.push(notice(cur.error_message, "danger"));
    if (research.experiment_pending === "monitor") {
      parts.push(notice("中止流水线会停止等待和后续派工。独立运行的实验和监视器需要单独管理。", "warning"));
    }
    if (isWaitingConfirm || (awaitingAgent && !cur.config?.task_id)) {
      $("h3", detailHead).append(helpButton("旧版检查点需由主 Agent 核对已有产物，在新任务中接续。", "旧版交接说明"));
    } else if (awaitingAgent && selectedTask?.status !== "waiting_user") {
      $("h3", detailHead).append(helpButton("主 Agent 核对结果后继续派工。若会话断开，请回到原对话接续。", "交接说明"));
    }
    if (method) parts.push(...methodHistory(cur));
    parts.push(el("h4", "sa-section-title", method ? "阶段与产物" : "各阶段与产物"));
    const stagesWrap = el("div", "sa-pipe-stages");
    arr(cur.stages).forEach((st, idx) => {
      const stStatus = st.status || "pending";
      const stBadgeMap = {
        pending: ["待执行", "neutral"],
        running: ["执行中", "purple"],
        completed: ["已完成", "good"],
        completed_with_warnings: ["完成·含提示", "warn"],
        skipped: ["已跳过", "neutral"],
        failed: ["执行失败", "bad"],
        cancelled: ["已中止", "neutral"],
      };
      const [bLabel, bKind] = stBadgeMap[stStatus] || [stStatus, "neutral"];
      const stCard = el("div", "sa-pipe-stage-card " + stStatus);
      stCard.tabIndex = -1;
      const stepLabels = arr(st.steps).map((s) => {
        const route = pipelineRouteLabel(s);
        if (method) return route || "继承流水线";
        let extra = "";
        if (s.module_id === "section_writer") extra = `（${saWritingModeShortLabels[s.writing_mode || cur.config?.writing_mode || "serial"]}）`;
        if (route) extra += `（节点优先顺序 · ${route}）`;
        return s.module_id === "custom_task" ? s.title + extra : `[${s.module_code || s.module_id}] ${s.title}${extra}`;
      });

      const rightBtns = el("div", "sa-model-actions");
      rightBtns.append(tag(bLabel, bKind));
      if (st.parallel) rightBtns.append(tag("并行 · " + parallelLabel(st)));
      if (method && stStatus !== "skipped" && st.steps?.[0]?.permission_mode === "full_access") rightBtns.append(tag("完全访问", "warn"));
      if (stStatus !== "skipped" && idx < cur.stages.length - 1 &&
          (st.checkpoint_after || st.completion_policy === "collect" || (executionMode === "stage_by_stage" && !cur.config?.auto_continue))) {
        rightBtns.append(tag("完成后交主 Agent", "purple"));
      }

      stCard.append(append(
        el("div", "sa-pipe-stage-head"),
        el("strong", "", `阶段 ${idx + 1} · ${st.title}`),
        rightBtns,
      ));
      const results = arr(st.step_results);
      if (stStatus !== "skipped" && results.length) {
        const list = el("ol", "sa-step-results");
        stepLabels.forEach((label, i) => {
          const result = results[i] || {};
          const [status, kind] = stBadgeMap[result.status] || stBadgeMap.pending;
          const pending = stStatus === "running" && result.status === "pending";
          const retained = stStatus === "failed" && st.saved_steps?.[i];
          const row = append(el("li"), tag(pending ? "待返回" : status, kind),
            result.reused ? tag("已复用", "purple") : retained && tag("已保留", "purple"), el("span", "", `${i + 1} · ${label}`));
          if (result.error_message) row.append(el("div", "danger-text", result.error_message));
          list.append(row);
        });
        stCard.append(list);
      } else if (stStatus !== "skipped") {
        stCard.append(el("div", "sa-pipe-stage-meta", (method ? "节点与模型 · " : "任务 · ") + stepLabels.join(st.parallel ? "  ∥  " : "  →  ")));
      }
      if (st.summary && st.summary !== cur.error_message) stCard.append(el("div", "sa-pipe-stage-meta", "阶段摘要 · " + st.summary));
      const checks = arr(st.gate_notes).filter(note => !st.summary?.includes(note) &&
        !results.some(result => result?.error_message && note.includes(result.error_message)));
      if (checks.length) stCard.append(el("div", "sa-pipe-stage-meta", "检查结果 · " + checks.join(" · ")));
      if (arr(st.artifacts).length) {
        stCard.append(el("div", "sa-iso-path", `产出文件：${arr(st.artifacts).join(" , ")}`));
      }
      const rids = [...new Set([...arr(st.run_ids), ...(st.status === "running" || st.status === "failed"
        ? arr(cur.child_run_ids).filter(id => !arr(cur.stages).some(s => arr(s.run_ids).includes(id))) : [])])];
      if (rids.length) {
        const runsRow = el("div", "sa-pipe-runs-row");
        runsRow.append(el("small", "muted", "关联子代理："));
        for (const rid of rids) {
          const rMatch = subagentsState.runs.find((r) => r.id === rid);
          const label = rMatch ? [rMatch.provider_name, rMatch.model, rMatch.effort, saStatusLabels[rMatch.status], researchDuration(rMatch)].filter(Boolean).join(" · ") : rid.slice(0, 8);
          const jumpBtn = button(label + " ↗", () => {
            selectContentTab($("#sa-monitor-tab"));
            loadSubagentDetail(rid);
          }, "button subtle compact");
          runsRow.append(jumpBtn);
        }
        stCard.append(runsRow);
      }
      stagesWrap.append(stCard);
    });
    parts.push(stagesWrap);
    if (cur.topic) {
      parts.push(el("h4", "sa-section-title", "研究主题与总体要求"));
      parts.push(el("pre", "code-block", cur.topic));
    }
    if (existing && cur.config.review_feedback) {
      parts.push(append(el("details", "sa-dispatch-iso"), el("summary", "", "已有审稿意见"), el("pre", "code-block", cur.config.review_feedback)));
    }
    detailRoot.replaceChildren(...parts);
  }

  function pipelineTemplateDialog(existingTpl = null) {
    const rp = subagentsState.researchPipelines;
    const research = rp.research || {};
    const types = arr(research.types);
    if (!types.length) return toast("请先在节点策略中添加任务类型。", "warning");
    const byId = new Map(types.map(type => [type.id, type]));
    const scope = { node_order: [...arr(existingTpl?.node_order)] };
    if (existingTpl?.node_choices?.length) scope.node_choices = structuredClone(existingTpl.node_choices);
    const nodes = new Map(subagentsState.pool.map(n => [n.node_id, n]));
    const modelId = row => row.model || nodes.get(row.node_id)?.model || nodes.get(row.node_id)?.available_models?.[0] || "";
    const pairKey = row => JSON.stringify([row.node_id, modelId(row)]);
    const poolRows = [], scopeRows = [];
    for (const node of nodes.values()) {
      const models = new Set(arr(node.available_models).length ? node.available_models : [node.model || ""]);
      const choice = model => ({ node_id: node.node_id, model });
      poolRows.push(...[...models].map(choice));
      if (node.source_kind === "app") {
        for (const rule of Object.values(research.policies || {})) {
          for (const row of policyRows(rule)) if (row.node_id === node.node_id && row.model) models.add(row.model);
        }
      }
      scopeRows.push(...[...models].map(choice));
    }
    const stages = structuredClone(templateStages(existingTpl, research));
    const newStage = () => ({ title: types[0].name, parallel: false, checkpoint_after: false, steps: [newTemplateStep(types[0], research)] });
    if (!stages.length) stages.push(newStage());
    for (const stage of stages) {
      for (const step of stage.steps) {
        delete step.node_models;
        const type = byId.get(step.task_type);
        if (type) {
          step.title ||= type.name;
          step.custom_instructions ??= research.policies?.[type.id]?.instructions || "";
        }
      }
    }
    const mode = field("执行模式", "execution_mode", {
      value: existingTpl?.execution_mode || "autonomous", options: Object.entries(saExecutionModes), required: true,
      help: "自主执行时按流程连续推进，在指定阶段交接。逐阶段交接时，每个阶段结束后都交主 Agent 核对。",
    });
    const modeSelect = $("select", mode);
    const list = el("div", "sa-builder-list full-width");
    const openNotes = new Set();
    const openRoutes = new Set();
    const openSkills = new WeakSet();
    // A temporary blank list lets the user pick a few models from scratch.
    // Untouched routes stay live and follow the current policy on every launch.
    const cleared = new WeakSet();
    const limit = Math.max(20, types.length);

    function orderedRows(rows, order) {
      if (!order?.length) return rows;
      const result = rows.filter(row => order.includes(row.node_id));
      const priority = [...new Set(result.map(row => row.node_id))];
      if (priority.some((id, i) => id !== order[i])) {
        result.sort((a, b) => order.indexOf(a.node_id) - order.indexOf(b.node_id));
      }
      return result;
    }

    function templateRows(target) {
      const primary = target === scope;
      const rules = primary ? [] : policyRows(research.policies?.[target.task_type]);
      let candidates = primary ? scopeRows : rules.length ? rules : poolRows;
      if (!primary && scope.node_choices) {
        const keys = new Set(rules.map(pairKey));
        candidates = scope.node_choices.filter(row => !rules.length || keys.has(pairKey(row)));
      } else if (!primary) {
        candidates = orderedRows(candidates, scope.node_order);
      }
      const order = arr(target.node_order);
      const automatic = !target.node_choices && !order.length && !cleared.has(target);
      const available = candidates.filter(row => !inactiveChoice(row.node_id, row.model));
      const selected = target.node_choices || (order.length ? orderedRows(candidates, order) : automatic ? available : []);
      const keys = new Set(candidates.map(pairKey));
      const invalid = selected.some(row => !keys.has(pairKey(row))) || (order.length > 0 && !selected.length) ||
        (!primary && scope.node_order.length > 0 && (!candidates.length || order.some(id => !scope.node_order.includes(id))));
      return { candidates, selected, keys, invalid, automatic, available };
    }

    function templatePicker(target) {
      const primary = target === scope;
      const title = primary ? "流水线节点" : "节点与模型";
      const picker = el("details", "sa-pipe-nodes full-width");
      const summary = el("summary");
      const heading = el("strong", "", title);
      heading.append(helpButton(primary
        ? "默认勾选全部可用模型。各步骤按任务策略选择。手动调整后，整条流水线只在勾选范围内尝试。"
        : "默认跟随任务类型的模型方案，勾选流水线范围内的全部可用模型。手动勾选或排序后按步骤设置执行，点「恢复全选」可重新跟随。", title));
      const reset = button("清空选择", () => change([]), "button subtle compact");
      reset.title = "清空后可重新勾选。留空保存会恢复默认全选。";
      const restore = button("恢复全选", () => change(null), "button subtle compact");
      const choices = el("div", "sa-priority-list");
      picker.append(summary, reset, restore, choices);
      picker.open = openRoutes.has(target);

      function change(next, moved) {
        if (next?.length === 0) cleared.add(target);
        else cleared.delete(target);
        target.node_order = [...new Set((next || []).map(row => row.node_id))];
        if (next?.length) target.node_choices = next;
        else delete target.node_choices;
        render();
        if (primary) renderBuilder();
        if (moved !== undefined) choices.children[moved].scrollIntoView({ block: "nearest" });
      }

      function render() {
        const { candidates, selected, keys, invalid, automatic, available } = templateRows(target);
        reset.hidden = !selected.length;
        restore.hidden = automatic;
        const label = policyLabel(selected.map(row => ({ ...row, model: appModelLabel(modelId(row)) || "节点默认" })));
        const plan = !primary && research.route_plans?.[research.policies?.[target.task_type]?.route_plan_id];
        const fallback = primary ? "按任务类型选择" : "按流水线范围和任务策略选择";
        const source = plan ? (scope.node_order.length ? "流水线范围内跟随" : "跟随") + "「" + plan.name + "」" : "";
        const preview = el("span", "sa-node-preview", automatic && available.length
          ? `默认全选 ${available.length} 个模型 · ${source || (primary ? fallback : label)}`
          : label || (available.length ? `留空保存后恢复全选 · ${fallback}` : "暂无可用模型"));
        preview.title = label;
        summary.replaceChildren(heading, preview);
        if (invalid) {
          preview.textContent = "节点或模型范围不匹配";
          preview.classList.add("warning-inline");
        } else if (selected.some(row => inactiveChoice(row.node_id, row.model))) {
          summary.append(tag("含不可用模型", "warn"));
        }
        if (!picker.open) return;
        const used = new Set(selected.map(pairKey));
        const rows = [...selected, ...candidates.filter(row => !used.has(pairKey(row)))];
        const counts = new Map();
        for (const row of rows) counts.set(row.node_id, (counts.get(row.node_id) || 0) + 1);
        const options = rows.map((row, idx) => {
          const node = nodes.get(row.node_id);
          const checked = idx < selected.length;
          const name = node?.name || row.node_id;
          const model = appModelLabel(modelId(row)) || "节点默认";
          const caption = counts.get(row.node_id) > 1 ? name + " · " + model : name;
          const reason = !keys.has(pairKey(row)) ? "超出范围" : !node ? "节点已移除" :
            node.unavailable_reason || (!node.enabled ? "未启用" : inactiveChoice(row.node_id, row.model) ? "模型不可用" : "");
          const cb = Object.assign(el("input"), { type: "checkbox", checked, disabled: !checked && !!reason });
          cb.setAttribute("aria-label", caption);
          cb.addEventListener("change", () => change(cb.checked ? [...selected, row] : selected.filter((_, i) => i !== idx)));
          const entry = append(el("div", "sa-priority-item" + (checked ? " is-selected" : "")),
            append(el("label"), cb, checked && tag(String(idx + 1), "purple"), el("strong", "", name),
              el("span", "sa-choice-model", model), reason && tag(reason, "warn")));
          if (checked) entry.append(append(el("div", "sa-priority-actions"),
            priorityButtons(selected, idx, caption, next => change(selected, next))));
          return entry;
        });
        choices.replaceChildren(...options);
        if (!options.length) choices.append(el("small", "muted", "没有符合当前范围的节点与模型"));
      }
      picker.addEventListener("toggle", () => {
        render();
        if (!picker.open) openRoutes.delete(target);
        else if (!openRoutes.has(target)) {
          // Only reveal a newly opened list, not every open step rebuilt by renderBuilder.
          openRoutes.add(target);
          picker.scrollIntoView({ block: "nearest" });
        }
      });
      render();
      return picker;
    }

    function renderStep(stage, step, index) {
      const row = el("div", "sa-builder-step");
      const type = byId.get(step.task_type);
      const rule = research.policies?.[step.task_type];
      const select = el("select");
      select.setAttribute("aria-label", "科研任务类型");
      select.required = true;
      if (!type) select.append(new Option("请选择任务类型", ""));
      for (const section of researchTypeSections(research)) {
        const group = section.name ? Object.assign(el("optgroup"), { label: section.name }) : select;
        for (const t of section.types) group.append(new Option(t.name, t.id));
        if (group !== select) select.append(group);
      }
      select.value = type?.id || "";
      select.addEventListener("change", () => {
        const next = byId.get(select.value);
        if (!next) return;
        const replacement = newTemplateStep(next, research);
        if (step.step_id) replacement.step_id = step.step_id;
        if (stage.steps.length === 1 && (!stage.title || stage.title === type?.name || stage.title === step.title)) stage.title = next.name;
        stage.steps[index] = replacement;
        if (replacement.custom_instructions || openNotes.has(step)) openNotes.add(replacement);
        if (openSkills.has(step)) openSkills.add(replacement);
        renderBuilder();
      });
      const permission = el("select");
      permission.setAttribute("aria-label", "步骤权限");
      for (const key of ["workspace_read", "workspace_write", "full_access"]) {
        if (key === "full_access" && step.permission_mode !== key) continue;
        const option = new Option(saPermLabels[key], key);
        option.disabled = key === "workspace_write" && !rule?.inherit_permissions && rule?.permission_mode === "workspace_read";
        permission.append(option);
      }
      permission.value = step.permission_mode || type?.permission_mode || "workspace_read";
      permission.addEventListener("change", () => {
        step.permission_mode = permission.value;
        renderBuilder();
      });
      const actions = el("div", "sa-priority-actions");
      const notes = el("div", "sa-builder-note-row");
      const text = Object.assign(el("textarea"), { rows: 3, maxLength: 8000, placeholder: "填写本步骤的附加要求", value: step.custom_instructions || "" });
      text.setAttribute("aria-label", "附加要求");
      const copy = button("重新复制策略要求", () => {
        text.value = step.custom_instructions = rule.instructions;
        updateNotes();
        text.focus();
      }, "button subtle compact");
      const toggle = button("", () => {
        if (openNotes.has(step)) openNotes.delete(step);
        else openNotes.add(step);
        updateNotes();
        if (!notes.hidden) text.focus();
      }, "button compact");
      function updateNotes() {
        notes.hidden = !openNotes.has(step);
        toggle.setAttribute("aria-expanded", String(!notes.hidden));
        toggle.textContent = notes.hidden ? (text.value.trim() ? "附加要求 ✓" : "附加要求") : "收起要求";
        copy.hidden = !rule?.instructions || text.value === rule.instructions;
      }
      text.addEventListener("input", () => {
        step.custom_instructions = text.value;
        updateNotes();
      });
      updateNotes();
      notes.append(text, copy);
      actions.append(toggle);
      if (stage.steps.length > 1) {
        const remove = button("×", () => {
          stage.steps.splice(index, 1);
          renderBuilder();
        }, "button danger compact");
        remove.setAttribute("aria-label", "移除任务");
        actions.append(remove);
      }
      const picker = templatePicker(step);
      row.append(select, permission, actions);
      const wrap = append(el("div", "sa-builder-task"), row, notes, picker,
        researchSkillPicker(type, step, { policy: rule, expanded: openSkills }));
      if (step.permission_mode === "full_access") wrap.append(notice("完全访问允许在工作区外读写文件和执行命令。", "warning"));
      return wrap;
    }

    function completionControl(stage) {
      stage.parallel = stage.steps.length > 1 && (stage.parallel ?? true);
      if (!stage.parallel) {
        delete stage.completion_policy;
        delete stage.min_success;
        return null;
      }
      const readOnly = stage.steps.every(step =>
        (step.permission_mode || byId.get(step.task_type)?.permission_mode) === "workspace_read" &&
        !["section_writer", "figure_builder", "typeset_archive", "code_experiment"].includes(step.module_id) &&
        !(step.module_id === "data_audit" && step.max_repair_rounds > 0));
      const select = el("select");
      select.setAttribute("aria-label", "完成条件");
      for (const [key, label] of Object.entries(saCompletionPolicies)) select.append(new Option(label, key));
      select.disabled = !readOnly;
      stage.completion_policy = readOnly ? stage.completion_policy || "all" : "all";
      select.value = stage.completion_policy;
      select.addEventListener("change", () => {
        stage.completion_policy = select.value;
        renderBuilder();
      });
      const row = append(el("div", "sa-completion"), append(el("label"), "完成条件", select),
        helpButton(readOnly
          ? "并行任务分别执行，全部结束后再判断。收集结果时，至少要有一项成功，再交主 Agent 决定是否继续。"
          : "含写入或自动修复的阶段必须全部成功。只有所有任务均为只读时才可调整完成条件。", "完成条件说明"));
      if (stage.completion_policy === "minimum") {
        const count = el("select");
        count.setAttribute("aria-label", "最少成功数");
        for (let i = 1; i <= stage.steps.length; i++) count.append(new Option(i + " 个", i));
        stage.min_success = Math.min(stage.steps.length, Math.max(1, stage.min_success || 2));
        count.value = stage.min_success;
        count.addEventListener("change", () => { stage.min_success = Number(count.value); });
        row.append(append(el("label"), "最少成功数", count));
      } else {
        delete stage.min_success;
      }
      return row;
    }

    function renderBuilder() {
      const perStage = modeSelect.value === "stage_by_stage";
      addStage.disabled = stages.length >= limit;
      list.replaceChildren(...stages.map((stage, index) => {
        const box = el("section", "sa-builder-stage");
        const title = Object.assign(el("input"), {
          type: "text", value: stage.title || "", maxLength: 120, placeholder: "阶段名称",
        });
        title.setAttribute("aria-label", "阶段 " + (index + 1) + " 名称");
        title.addEventListener("input", () => { stage.title = title.value; });
        const header = append(el("div", "sa-builder-stage-head"), tag("阶段 " + (index + 1), "purple"), title);
        const controls = el("div", "sa-builder-controls");
        const completion = completionControl(stage);
        function check(label, checked, disabled, onChange) {
          const input = Object.assign(el("input"), { type: "checkbox", checked, disabled });
          input.addEventListener("change", () => onChange(input.checked));
          controls.append(append(el("label", "sa-pool-toggle"), input, document.createTextNode(label)));
        }
        if (index < stages.length - 1) {
          const handoff = perStage || stage.completion_policy === "collect";
          check("完成后交主 Agent", handoff || !!stage.checkpoint_after, handoff, value => { stage.checkpoint_after = value; });
        }
        if (stage.steps.length > 1) check("同阶段并行", !!stage.parallel, false, value => {
          stage.parallel = value;
          renderBuilder();
        });
        const actions = el("div", "sa-priority-actions");
        const reviews = byId.has("review") && stage.steps.every(step => step.task_type === "review");
        const add = button("＋ 同阶段任务", () => {
          stage.steps.push(newTemplateStep(reviews ? byId.get("review") : types[0], research));
          stage.parallel = true;
          renderBuilder();
        }, "button subtle compact");
        add.disabled = stage.steps.length >= 6;
        actions.append(add);
        if (reviews) actions.append(helpButton("每个独立模拟审稿任务生成一份意见。可添加同阶段任务，分别选择模型和审稿要求，再设置最少成功数。", "多份审稿说明"));
        for (const offset of [-1, 1]) {
          const target = index + offset;
          const move = button(offset < 0 ? "↑" : "↓", () => {
            [stages[index], stages[target]] = [stages[target], stages[index]];
            renderBuilder();
            list.children[target].scrollIntoView({ block: "nearest" });
          }, "button compact");
          move.disabled = target < 0 || target >= stages.length;
          move.setAttribute("aria-label", (offset < 0 ? "上移阶段 " : "下移阶段 ") + (index + 1));
          actions.append(move);
        }
        const remove = button("移除阶段", () => {
          stages.splice(index, 1);
          renderBuilder();
        }, "button danger compact");
        remove.disabled = stages.length <= 1;
        actions.append(remove);
        controls.append(actions);
        return append(box, header, controls, completion, append(el("div", "sa-builder-steps"), stage.steps.map((step, i) => renderStep(stage, step, i))));
      }));
    }

    const addStage = button("＋ 添加新阶段", () => {
      stages.push(newStage());
      renderBuilder();
      list.lastElementChild.scrollIntoView({ block: "nearest" });
      $("input", list.lastElementChild).select();
    }, "button compact");
    modeSelect.addEventListener("change", renderBuilder);
    renderBuilder();

    const { form, footer } = modalForm("保存流水线模板", async (node, modal) => {
      const v = formObject(node);
      for (const [index, stage] of stages.entries()) {
        for (const step of stage.steps) {
          const label = "阶段 " + (index + 1) + "「" + step.title + "」";
          const ids = arr(step.node_order);
          if (scope.node_order.length && ids.some(id => !scope.node_order.includes(id))) throw new Error(label + "包含流水线未勾选的节点。");
          if (templateRows(step).invalid) throw new Error(label + "与流水线范围或节点策略不匹配，请调整所选模型。");
        }
      }
      const res = await api("/api/subagents/pipelines/template/save", {
        id: existingTpl?.id, name: v.name.trim(), description: v.description.trim(),
        execution_mode: v.execution_mode, default_writing_mode: existingTpl?.default_writing_mode || "serial",
        ...scope, stages,
      });
      subagentsState.researchPipelines.templates = arr(res.templates);
      modal.close();
      renderResearchPipelines();
      toast(res.message);
    });
    form.classList.add("sa-template-editor");
    const primary = templatePicker(scope);
    const grid = append(el("div", "form-grid"),
      field("模板名称", "name", { value: existingTpl?.name || "", required: true, placeholder: "输入模板名称" }), mode,
      field("模板简介（可选）", "description", { value: existingTpl?.description || "", full: true }),
      primary,
      append(el("div", "sa-priority-head full-width"), el("strong", "", "流程阶段"), addStage), list);
    append(form, grid, footer);
    const editing = existingTpl?.id && arr(rp.templates).some(tpl => tpl.id === existingTpl.id);
    openModal(editing ? "编辑流水线 · " + existingTpl.name : "新建流程模板", "", form);
  }

  function openModal(title, description, content, { warning = false } = {}) {
    hideHelp();
    ++activeModalSeq;
    renderOpenModelList = null;
    $("#modal-title").textContent = title;
    const help = $("#modal-help");
    help.hidden = warning || !description;
    help.dataset.help = help.hidden ? "" : description;
    const alert = $("#modal-description");
    alert.hidden = !warning || !description;
    alert.className = alert.hidden ? "" : "notice warning";
    alert.textContent = alert.hidden ? "" : description;
    replace("#modal-content", content);
    if (!$("#modal").open) $("#modal").showModal();
  }

  function closeModal() {
    hideHelp();
    ++activeModalSeq;
    renderOpenModelList = null;
    $("#modal").close();
    $$("input[type=password], textarea[data-secret]", $("#modal-content")).forEach((input) => { input.value = ""; });
    replace("#modal-content");
  }

  function captureModal(content) {
    const sequence = activeModalSeq;
    const isCurrent = () => sequence === activeModalSeq && $("#modal-content").contains(content);
    return {
      isCurrent,
      close() {
        if (!isCurrent()) return false;
        closeModal();
        return true;
      },
    };
  }

  function field(labelText, name, { type = "text", value = "", placeholder = "", required = false, help, options, full = false, min, max, step } = {}) {
    const label = el("label", full ? "full-width" : "");
    label.append(document.createTextNode(labelText));
    let input;
    if (options) {
      input = el("select");
      options.forEach(([optionValue, text]) => input.append(new Option(text, optionValue)));
    } else if (type === "textarea") input = el("textarea");
    else { input = el("input"); input.type = type; }
    input.name = name;
    input.value = known(value) ? value : "";
    if (placeholder) input.placeholder = placeholder;
    input.required = required;
    input.autocomplete = type === "password" ? "new-password" : "off";
    if (type === "number") {
      input.min = min !== undefined ? String(min) : "0";
      if (max !== undefined) input.max = String(max);
      input.step = step !== undefined ? String(step) : "any";
    }
    if (name === "effort") input.setAttribute("list", "effort-list");
    if (name === "timezone") input.setAttribute("list", "timezone-list");
    if (help) {
      input.id = "form-field-" + ++nativePathSequence;
      label.htmlFor = input.id;
      label.className = "";
      return append(el("div", "help-field" + (full ? " full-width" : "")), label,
        helpButton(help, labelText + "说明"), input);
    }
    label.append(input);
    return label;
  }

  function pathField(labelText, name, kind, options = {}) {
    const wrapper = el("div", "path-field" + (options.full ? " full-width" : ""));
    const id = "native-path-" + ++nativePathSequence;
    const label = el("label", "", labelText);
    label.htmlFor = id;
    const input = el("input");
    input.id = id;
    input.name = name;
    input.type = "text";
    input.autocomplete = "off";
    input.value = options.value || "";
    input.placeholder = options.placeholder || "";
    input.required = !!options.required;
    const browse = button(options.browseLabel || "浏览…", (_, b) => busy(b, () => chooseNativePath(input, typeof kind === "function" ? kind() : kind), "选择中"), "button native-control");
    browse.hidden = !desktopReady;
    const heading = options.help ? append(el("div", "help-heading"), label, helpButton(options.help, labelText + "说明")) : label;
    append(wrapper, heading, append(el("div", "path-input-row"), input, browse));
    return wrapper;
  }

  function modalForm(submitLabel, onSubmit) {
    const form = el("form", "modal-form");
    form.noValidate = false;
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const modal = captureModal(form);
      if (!modal.isCurrent()) return;
      const submit = $("button[type=submit]", form);
      const errorBox = $(".modal-error", form);
      if (errorBox) errorBox.remove();
      await busy(submit, async () => {
        try { await onSubmit(form, modal); }
        catch (error) {
          if (!modal.isCurrent()) return;
          const box = notice(error.message, "danger modal-error");
          box.setAttribute("role", "alert");
          form.insertBefore(box, $(".form-footer", form));
          box.scrollIntoView({ block: "center" });
        }
      }, "正在提交");
    });
    const footer = append(el("div", "form-footer"), button("取消", closeModal));
    const submit = el("button", "button primary", submitLabel);
    submit.type = "submit";
    footer.append(submit);
    return { form, footer };
  }

  function formObject(form) { return Object.fromEntries(new FormData(form).entries()); }

  function providerModelEditor(provider) {
    const section = el("fieldset", "provider-model-editor full-width");
    const rows = el("div", "provider-model-rows");
    const addButton = button("添加模型", () => addRow("").focus(), "button compact");
    const inputs = () => $$("input[type=text]", rows);

    function updateControls() {
      const entries = [...rows.children];
      for (const entry of entries) {
        $("button", entry).disabled = entries.length === 1;
        entry.classList.toggle("is-default", $("input[type=radio]", entry).checked);
      }
      addButton.disabled = entries.length >= 65;
    }
    function addRow(value) {
      if (rows.children.length >= 65) throw new Error("每家服务商最多可设置 65 个模型。");
      const entry = el("div", "provider-model-row");
      const input = el("input");
      input.type = "text";
      input.value = value;
      input.required = true;
      input.maxLength = 160;
      input.placeholder = "输入服务商模型 ID";
      input.setAttribute("aria-label", "模型 ID");
      const choice = el("input");
      choice.type = "radio";
      choice.name = "default_model_row";
      choice.checked = !rows.children.length;
      choice.addEventListener("change", updateControls);
      const remove = button("移除", () => {
        const wasDefault = choice.checked;
        entry.remove();
        if (wasDefault) $("input[type=radio]", rows).checked = true;
        updateControls();
      }, "button compact");
      rows.append(append(entry, input, append(el("label"), choice, document.createTextNode("默认")), remove));
      updateControls();
      return input;
    }
    const initial = [...new Set([provider.model || "", ...arr(provider.extra_models)])];
    initial.forEach(addRow);
    append(section, el("legend", "", "供应商模型"), rows, addButton);
    return {
      section,
      addModels(models) {
        const existing = new Set(inputs().map((input) => input.value.trim()).filter(Boolean));
        const added = [...new Set(models)].filter((id) => !existing.has(id));
        if (added.length + inputs().filter((input) => input.value.trim()).length > 65) {
          throw new Error("每家服务商最多可设置 65 个模型。");
        }
        for (const model of added) {
          const empty = inputs().find((input) => !input.value.trim());
          if (empty) empty.value = model; else addRow(model);
        }
      },
      values() {
        const ids = inputs().map((input) => input.value.trim());
        if (ids.some((id) => !id)) throw new Error("请填写每行的模型 ID，或移除空白行。");
        if (new Set(ids).size !== ids.length) throw new Error("模型 ID 重复，请修改或移除重复行。");
        const model = $("input[type=radio]:checked", rows).closest(".provider-model-row").querySelector("input[type=text]").value.trim();
        return { model, extra_models: ids.filter((id) => id !== model) };
      }
    };
  }

  function providerDialog(client, provider = null) {
    const protocols = providerProtocols[client];
    const data = provider || { protocol: protocols[0][0], prices: {} };
    const agy = client === "antigravity";
    const claude = client === "claude";
    const aliases = ["haiku", "sonnet", "opus", "fable"];
    const clientName = clientLabels[client] || pageNames[client];
    const modelsEditor = providerModelEditor(data);
    const { form, footer } = modalForm("保存服务商", async (formNode, modal) => {
      const values = formObject(formNode);
      const payload = { ...values, client, prices: { input: values.price_input === "" ? null : Number(values.price_input), cached_input: values.price_cached === "" ? null : Number(values.price_cached), output: values.price_output === "" ? null : Number(values.price_output) } };
      ["price_input", "price_cached", "price_output"].forEach((key) => delete payload[key]);
      Object.assign(payload, modelsEditor.values());
      delete payload.default_model_row;
      if (claude) {
        if (values.protocol === "openai") payload.auth_type = "auth_token";
        payload.model_aliases = {};
        for (const name of aliases) {
          const model = payload["alias_" + name].trim();
          if (model) payload.model_aliases[name] = model;
          delete payload["alias_" + name];
        }
      }
      if (typeof values.aggregate_levels === "string") {
        payload.aggregation_capabilities = {
          image_input: values.aggregate_input === "image",
          reasoning_levels: values.aggregate_levels.split(/[\s,，、]+/u).filter(Boolean),
        };
        delete payload.aggregate_input;
        delete payload.aggregate_levels;
      }
      if (provider) payload.id = provider.id;
      if (!payload.api_key) delete payload.api_key;
      await api("/api/providers/save", payload);
      formNode.elements.api_key.value = "";
      modal.close();
      toast(clientName + " 服务商已保存。");
      await refresh({ silent: true });
    });
    const addressHelp = { antigravity: "Gemini 请填写 /v1beta 之前的根地址。OpenAI 可保留 /v1。",
      claude: "Anthropic 填写 /v1/messages 之前的根地址。OpenAI 地址可包含 /v1，无需填写 /chat/completions。",
      dsh: "OpenAI 接口填写兼容地址，Anthropic 接口填写 /v1/messages 之前的根地址。" };
    const grid = append(el("div", "form-grid"),
      field("名称", "name", { value: data.name, placeholder: agy ? "例如 AnyRouter" : "例如 工作 API", required: true }),
      field("协议", "protocol", { value: data.protocol, options: protocols }),
      field("API 地址", "base_url", { value: data.base_url, type: "url", placeholder: agy ? "https://anyrouter.top" : "https://example.com/v1", required: true, full: true, help: addressHelp[client] }),
      claude ? field("认证方式", "auth_type", { value: data.auth_type || "auth_token", full: true,
        options: [["auth_token", "Bearer Token · ANTHROPIC_AUTH_TOKEN"], ["api_key", "x-api-key · ANTHROPIC_API_KEY"]] }) :
        field(agy ? "调度思考强度" : "请求思考强度", "effort", { value: data.effort, placeholder: "留空使用客户端设置",
          help: agy ? "仅供调度节点使用。交互式 agy 可在启动时选择，或在会话中用 /effort 调整。" : "" }),
      field("API 密钥", "api_key", { type: "password", placeholder: provider?.has_key ? "已保存，留空保留原密钥" : "仅在本机加密保存", required: !provider?.has_key, full: true }),
      modelsEditor.section);
    if (claude) {
      const protocol = $("[name=protocol]", grid);
      const auth = $("[name=auth_type]", grid);
      const apiKey = $("[name=api_key]", grid);
      const keyHint = apiKey.placeholder;
      const relayHint = el("p", "field-help full-width", "OpenAI 使用 Bearer Token 认证，仅支持本地转发。请保持 Agent Switch 运行以转换 Claude Code 请求。");
      auth.parentElement.after(relayHint);
      const updateProtocol = () => {
        const openai = protocol.value === "openai";
        auth.parentElement.hidden = auth.disabled = openai;
        relayHint.hidden = !openai;
        $("[name=base_url]", grid).placeholder = openai ? "https://example.com/v1" : "https://api.anthropic.com";
        const changed = provider?.has_key && provider.protocol !== protocol.value;
        apiKey.required = !provider?.has_key || changed;
        apiKey.placeholder = changed ? "协议已改变，请重新填写密钥" : keyHint;
      };
      protocol.addEventListener("change", updateProtocol);
      updateProtocol();
      const mapping = el("details", "full-width provider-options");
      mapping.open = !!Object.keys(data.model_aliases || {}).length;
      append(mapping, el("summary", "", "按模型系列指定 ID（可选）"),
        append(el("div", "form-grid"), ...aliases.map(name => field(name[0].toUpperCase() + name.slice(1), "alias_" + name,
          { value: data.model_aliases?.[name], placeholder: "留空使用默认模型" }))));
      grid.append(mapping);
    }
    if (agy) {
      const agyField = field("CLI 模型显示名（可选）", "antigravity_model", { value: data.antigravity_model, placeholder: "agy CLI 模型菜单中的名称", full: true, help: "修改默认模型在 agy 菜单中的显示名称，实际请求使用服务商模型 ID。" });
      const protocolInput = $("[name=protocol]", grid);
      const updateAgyModelField = () => {
        agyField.hidden = protocolInput.value !== "gemini";
        $("input", agyField).disabled = agyField.hidden;
      };
      grid.append(agyField);
      protocolInput.addEventListener("change", updateAgyModelField);
      updateAgyModelField();
    }
    if (provider?.has_key) {
        const picker = el("div", "full-width");
        const fetchButton = button("从已保存的服务商获取模型", (_, trigger) => busy(trigger, async () => {
          if (form.elements.base_url.value.trim() !== provider.base_url || form.elements.api_key.value || form.elements.protocol.value !== provider.protocol
              || (claude && form.elements.auth_type.value !== provider.auth_type)) {
            throw new Error("请先保存新的连接设置，再获取模型列表。");
          }
          const { models } = await api("/api/providers/models", { client, id: provider.id });
          if (!models.length) throw new Error("服务商返回了空列表，可手动填写模型 ID。");
          const select = el("select");
          select.multiple = true;
          select.size = Math.min(6, models.length);
          select.setAttribute("aria-label", "可添加的模型");
          select.replaceChildren(...models.map((m) => new Option(m, m)));
          const add = button("添加所选模型", () => {
            modelsEditor.addModels([...select.selectedOptions].map((option) => option.value));
          });
          picker.replaceChildren(select, add);
        }, "获取中"), "button subtle");
        picker.append(fetchButton);
        grid.append(picker);
    }
    if (client === "codex") {
      const caps = data.aggregation_capabilities || {};
      append(grid,
        field("Codex 输入类型", "aggregate_input", { value: caps.image_input ? "image" : "text", options: [["text", "仅文本"], ["image", "文本和图片"]] }),
        field("Codex 推理档位", "aggregate_levels", { value: arr(caps.reasoning_levels).join(", "), placeholder: "例如 low, medium, high", help: "输入类型和推理档位需所有模型支持，重新启用后生效。可选 none、minimal、low、medium、high、xhigh。留空时仅主模型沿用兼容的请求强度。" }),
      );
    }
    const priceGrid = append(el("div", "prices-grid"), field("输入", "price_input", { type: "number", value: data.prices?.input, placeholder: "留空用参考价" }), field("缓存输入", "price_cached", { type: "number", value: data.prices?.cached_input, placeholder: "留空用参考价" }), field("输出", "price_output", { type: "number", value: data.prices?.output, placeholder: "留空用参考价" }));
    if (client === "codex") {
      append(form, grid, el("h3", "", "默认模型单价（美元 / 百万 Token）"), priceGrid, footer);
    } else {
      const prices = el("details", "full-width provider-options");
      prices.open = Object.values(data.prices || {}).some(known);
      append(prices, el("summary", "", "默认模型单价（美元 / 百万 Token，可选）"), priceGrid);
      grid.append(prices);
      append(form, grid, footer);
    }
    openModal((provider ? "编辑 " : "添加 ") + clientName + " 服务商", "", form);
  }

  function deleteProviderDialog(provider) {
    const clientName = clientLabels[provider.client] || pageNames[provider.client];
    const { form, footer } = modalForm("删除服务商", async (_, modal) => {
      const result = await api("/api/providers/delete", { client: provider.client, id: provider.id });
      modal.close();
      toast(result.message);
      await refresh({ silent: true });
    });
    const confirm = $("button[type=submit]", footer);
    confirm.className = "button delete-confirm";
    const scopeText = siblingSlots[provider.client] ? clientName + "（App 与 CLI 共用列表）" : clientName;
    append(form, kv([["服务商", provider.name], ["地址", provider.base_url], ["默认模型", provider.model]]),
      el("p", "", "将从 " + scopeText + " 移除这项配置及其保存的 API 密钥。历史用量和已有的客户端配置备份会保留。"), footer);
    openModal("删除 " + clientName + " 服务商", "", form);
  }

  function nameDialog(action) {
    const modes = {
      "codex-save": { title: "保存当前 Codex App 账号", route: "/api/codex/save", submit: "保存账号" },
      "codex-cli-save": { title: "保存当前 Codex CLI 账号", route: "/api/codex-cli/save", submit: "保存账号" },
      "codex-login": { title: "登录新的 Codex 账号", route: "/api/codex/login", submit: "开始登录", page: "codex" },
      "codex-cli-login": { title: "登录新的 Codex 账号", route: "/api/codex-cli/login", submit: "开始登录", page: "codex-cli" },
      "agy-save": { title: "保存当前 Antigravity 账号", route: "/api/antigravity/save", submit: "保存账号" },
    };
    const mode = modes[action];
    const { form, footer } = modalForm(mode.submit, async (formNode, modal) => {
      const values = formObject(formNode);
      const result = await api(mode.route, values);
      if (action === "codex-login" || action === "codex-cli-login") {
        const id = result.id || result.login_id;
        const target = action === "codex-cli-login" ? "codex_cli" : "codex";
        if (id) pendingLogins.set(id, { ...result, name: values.name, target });
        const closed = modal.close();
        toast(result.message || "已启动官方登录，请在打开的窗口中完成授权。", "warning");
        renderLogins();
        if (closed) navigate(mode.page);
      } else {
        modal.close();
        toast(result.message || "账号已加密保存。");
        await refresh({ silent: true });
      }
    });
    append(form, field("账号名称", "name", { placeholder: "例如 工作账号 / 个人账号", required: true }), footer);
    openModal(mode.title, "", form);
  }

  function renderLogins() {
    const buildRows = () => [...pendingLogins.entries()].map(([id, login]) => append(el("div", "login-row"), append(el("div"), el("strong", "", "正在登录：" + login.name), el("p", "", login.message || "在官方授权窗口完成后，点击右侧按钮读取并保存登录态。")), button("我已完成登录", (_, b) => busy(b, async () => {
      const finishRoute = login.target === "codex_cli" ? "/api/codex-cli/login-finish" : "/api/codex/login-finish";
      const result = await api(finishRoute, { id });
      if (result.pending || result.status === "pending") { toast(result.message || "登录尚未完成，请继续在官方窗口授权。", "warning"); return; }
      pendingLogins.delete(id);
      toast(result.message || "新账号已保存，可以进行切换。");
      await refresh({ silent: true });
      renderLogins();
    }, "读取登录"), "button")));
    replace("#codex-logins", buildRows());
    replace("#codex-cli-logins", buildRows());
  }

  async function switchCodex(kind, id, slot = "codex") {
    if (codexSwitching) return;
    codexSwitching = true;
    const isCli = slot === "codex_cli";
    try {
      if (isCli && codexCliRouteSave) await codexCliRouteSave;
      if (!isCli && codexRouteSave) await codexRouteSave;
      const result = await api(isCli ? "/api/codex-cli/switch" : "/api/codex/switch", { kind, id });
      toast(result.message || (isCli ? "Codex CLI 已切换，新终端会话生效。" : "Codex App 已切换，请重启客户端读取新配置。"));
      await refresh({ silent: true });
    } finally {
      codexSwitching = false;
    }
  }

  function configureAgyDialog(provider = null) {
    const desktop = state.antigravity.desktop || {};
    const mode = provider ? "provider" : "official";
    const proxyEnabled = $("#agy-route").value === "proxy";
    const { form, footer } = modalForm(provider ? "备份并启用" : "备份并恢复", async (formNode, modal) => {
      if (agyRouteSave) await agyRouteSave;
      const values = formObject(formNode);
      const payload = { mode };
      if (provider) payload.provider_id = provider.id;
      if (values.executable.trim()) payload.executable = values.executable.trim();
      const result = await api("/api/antigravity/configure", payload);
      if (values.executable.trim()) $("#agy-executable").value = values.executable.trim();
      const launchForm = $("#agy-launch-form");
      launchForm.elements.surface.value = "desktop";
      launchForm.elements.mode.value = mode;
      agyLaunchInitialized = true;
      updateAgyLaunch();
      if (provider) launchForm.elements.provider_id.value = provider.id;
      modal.close();
      toast(result.message || (provider ? "桌面 API 连接已保存，请重新启动 Antigravity。" : "已恢复官方连接，请重新启动 Antigravity。"), result.restart_required ? "warning" : "");
      await refresh({ silent: true });
    });
    const details = provider ? [["服务商", provider.name], ["API 地址", provider.base_url], ["模型 ID", provider.model], ["协议", provider.protocol === "openai" ? "OpenAI Chat Completions" : "Gemini 原生 API"], ["连接方式", proxyEnabled ? "本地转发（记录用量）" : "客户端直连"]] : [["连接方式", "官方 Google 登录"]];
    if (desktop.config_path) details.push(["桌面配置", desktop.config_path]);
    let restartHelp = "请先退出 Antigravity。保存时将备份当前网关配置，重启后生效。";
    if (provider) restartHelp += proxyEnabled ? "转发期间请保持 Agent Switch 运行。" : "直连会将 API 密钥写入 Antigravity 本机配置。";
    const executable = $("#agy-launch-form").elements.surface.value === "desktop" ? $("#agy-executable").value : "";
    append(form, kv(details), pathField("桌面程序路径（可选）", "executable", "antigravity_executable", { value: executable, placeholder: "留空自动检测 Antigravity.exe" }), notice(restartHelp, "warning"), footer);
    openModal(provider ? "启用桌面 API 连接" : "恢复官方连接", "", form);
  }

  function confirmAgySwitch(account) {
    const content = append(el("div", "modal-body-text"), el("p", "", `切换到官方账号「${account.name}」。`), notice("请先退出 Antigravity，避免写回旧登录态。切换前会加密备份当前凭据，切换后请重启客户端。", "warning"));
    append(content, append(el("div", "modal-actions"), button("取消", closeModal), button("备份并切换", (_, b) => busy(b, async () => {
      const modal = captureModal(b);
      const result = await api("/api/antigravity/switch", { id: account.id });
      modal.close();
      toast(result.message || "官方账号已切换，请重新启动 Antigravity。");
      await refresh({ silent: true });
    }, "正在切换"), "button primary")));
    openModal("切换 Antigravity 账号", "", content);
  }

  function siteDialog(site = null) {
    const data = site || { adapter: "newapi", auth_mode: "bearer" };
    const { form, footer } = modalForm("保存站点账号", async (formNode, modal) => {
      const values = formObject(formNode);
      if (site) values.id = site.id;
      if (values.adapter === "agentrouter") {
        values.base_url = sitePresets.agentrouter.origin;
        for (const name of ["user_id", "script_path", "checkin_path"]) delete values[name];
      }
      if (values.auth_mode !== "bearer" || !values.credential) delete values.credential;
      if (values.auth_mode !== "password" || !values.username) delete values.username;
      if (values.auth_mode !== "password" || !values.password) delete values.password;
      if (values.auth_mode !== "oauth") delete values.login_provider;
      const result = await api("/api/sites/save", values);
      if (site) siteBalances.delete(site.id);
      modal.close();
      toast(values.auth_mode === "oauth" && !result.site?.has_credential ? "站点账号已保存。点击「连接已有 Chrome」或「单独登录」完成授权。" : "站点账号已保存。");
      await refresh({ silent: true });
    });
    const siteTypes = [["newapi", "NewAPI · 按月查询后签到"], ["sign_in", "直接提交 · sign_in"],
      ["chatflows", "查询后领取 · ChatFlows 格式"], ["check_in", "查询后领取 · 轻享 AI 格式"],
      ["wududu", "NewAPI · wududu"], ["anyrouter", "专用令牌 · AnyRouter"], ["agentrouter", "登录奖励 · AgentRouter"]];
    const authTypes = [["bearer", "访问令牌（Bearer）"], ["password", "账号密码"], ["oauth", "第三方官网登录"]];
    if (site?.adapter === "anyrouter-script") {
      siteTypes.push(["anyrouter-script", "AnyRouter 已关联的旧脚本"]);
      authTypes.push(["script", "沿用已有脚本凭据"]);
    }
    const defaults = sitePresets[data.adapter];
    const initialAuth = authTypes.some(([mode]) => mode === data.auth_mode) ? data.auth_mode : defaults?.auth || "bearer";
    const authField = field("认证方式", "auth_mode", { value: initialAuth, options: authTypes });
    const userField = field("用户 ID（如站点要求）", "user_id", { value: data.user_id, placeholder: "New-Api-User 对应的数字 ID" });
    const grid = append(el("div", "form-grid"), field("站点 / 账号名称", "name", { value: data.name, placeholder: "例如 ChatFlowsAI · 主账号", required: true }), field("签到方式", "adapter", { value: data.adapter, options: siteTypes }), field("站点地址", "base_url", { type: "url", value: data.base_url, placeholder: "https://example.com", required: true, full: true }), authField, userField);
    const providerField = field("官网登录方式", "login_provider", { value: data.login_provider || "github", options: [["github", "GitHub"], ["linuxdo", "Linux DO"]] });
    const credentialField = field("访问令牌", "credential", { type: "password", placeholder: site ? "留空保留已保存凭据" : "保存在本机加密存储中", full: true });
    const usernameField = field("用户名", "username", { value: data.username, placeholder: site ? "留空保留已保存用户名" : "站点登录用户名" });
    const passwordField = field("密码", "password", { type: "password", placeholder: site ? "留空保留已保存密码" : "站点登录密码" });
    const checkinPathField = field("签到接口路径", "checkin_path", { value: data.checkin_path || defaults?.path || "/api/user/checkin", placeholder: "/api/user/checkin" });
    const statusPathField = field("状态接口路径", "status_path", { value: data.status_path || defaults?.status });
    const pagePathField = field("签到页面路径", "page_path", { value: data.page_path || defaults?.page });
    const resetField = field("每日重置时间", "reset_time", { type: "time", value: data.reset_time || defaults?.reset || "00:00" });
    const scriptField = site?.adapter === "anyrouter-script" && pathField("现有脚本路径", "script_path", "anyrouter_script", { value: data.script_path, placeholder: "已有 AnyRouter 脚本目录中的 run.cjs", full: true, help: "沿用原脚本的账号与账本。仅在本机时间 08:00 后执行签到。" });
    const timezoneField = field("签到日时区", "timezone", { value: data.timezone || "Asia/Shanghai", required: true });
    append(grid, providerField, credentialField, usernameField, passwordField, scriptField, statusPathField,
      checkinPathField, pagePathField, timezoneField, resetField);
    const auth = $("[name=auth_mode]", grid);
    const baseUrl = $("[name=base_url]", grid);
    const method = $("[name=adapter]", grid);
    const siteName = $("[name=name]", grid);
    const presets = el("div", "site-presets");
    const destination = () => baseUrl.value.trim().replace(/\/+$/, "");
    let previousOrigin = destination();
    let automaticName = "";
    const accountHelp = helpButton("", "站点认证说明");
    function toggleField(field, visible) {
      field.hidden = !visible;
      $("input", field).disabled = !visible;
    }
    function updateAuth() {
      const adapter = $("[name=adapter]", grid).value;
      const scriptMode = adapter === "anyrouter-script";
      const agentRouter = adapter === "agentrouter";
      const daily = !!sitePresets[adapter]?.status;
      const officialChatFlows = adapter === "chatflows" && destination() === sitePresets.chatflows.origin;
      baseUrl.readOnly = agentRouter || scriptMode;
      if (agentRouter) baseUrl.value = sitePresets.agentrouter.origin;
      const officialAnyRouter = isOfficialAnyRouter({adapter, base_url: baseUrl.value});
      const current = sitePresets[adapter]?.origin === destination() ? adapter : "custom";
      for (const button of $$("[data-preset]", presets)) button.setAttribute("aria-pressed", String(button.dataset.preset === current));
      auth.querySelector('option[value="bearer"]').disabled = agentRouter || scriptMode;
      const scriptOption = auth.querySelector('option[value="script"]');
      if (scriptOption) scriptOption.disabled = !scriptMode;
      auth.querySelector('option[value="password"]').disabled = officialAnyRouter || (!["anyrouter", "sign_in", "agentrouter"].includes(adapter) && !daily);
      auth.querySelector('option[value="oauth"]').disabled = !agentRouter;
      for (const option of auth.options) option.hidden = option.disabled;
      if (scriptMode) auth.value = "script";
      else if (!auth.value || auth.selectedOptions[0]?.disabled) auth.value = sitePresets[adapter]?.auth || "bearer";
      const oauthMode = auth.value === "oauth";
      const passwordMode = auth.value === "password";
      providerField.hidden = !oauthMode;
      $("select", providerField).disabled = !oauthMode;
      credentialField.hidden = auth.value !== "bearer";
      usernameField.hidden = !passwordMode;
      passwordField.hidden = !passwordMode;
      if (scriptField) {
        scriptField.hidden = !scriptMode;
        $("input", scriptField).required = scriptMode;
        $("input", scriptField).disabled = !scriptMode;
      }
      const pathInput = $("input", checkinPathField);
      if (officialAnyRouter) pathInput.value = "/api/user/checkin";
      else if (adapter === "anyrouter" && pathInput.disabled) pathInput.value = "/api/user/sign_in";
      const apiPaths = daily && !officialChatFlows;
      toggleField(statusPathField, apiPaths);
      toggleField(checkinPathField, !scriptMode && !officialAnyRouter && !agentRouter && (!daily || apiPaths));
      toggleField(pagePathField, daily && !officialChatFlows);
      toggleField(resetField, daily && !officialChatFlows);
      toggleField(userField, !scriptMode && !agentRouter && !daily);
      toggleField(timezoneField, !scriptMode && !officialChatFlows);
      authField.hidden = scriptMode;
      const sameAccount = site?.adapter === adapter && site.auth_mode === auth.value && site.base_url === baseUrl.value.replace(/\/+$/, "");
      for (const field of [credentialField, usernameField, passwordField]) {
        const input = $("input", field);
        input.disabled = field.hidden;
        input.required = !field.hidden && !sameAccount;
      }
      usernameField.firstChild.textContent = daily ? "官网登录邮箱" : agentRouter ? "邮箱或用户名" : "用户名";
      $("input", usernameField).type = daily ? "email" : "text";
      $("input", usernameField).placeholder = sameAccount ? "留空保留已保存账号" : daily ? "官网注册邮箱" : agentRouter ? "AgentRouter 邮箱或用户名" : "站点登录用户名";
      credentialField.firstChild.textContent = daily ? "官网登录令牌" : officialAnyRouter ? "站点访问令牌" : "访问令牌";
      $("input", credentialField).placeholder = sameAccount ? "留空保留已保存凭据" : "保存在本机加密存储中";
      $("input", passwordField).placeholder = sameAccount ? "留空保留已保存密码" : "站点登录密码";
      if (daily) {
        const help = {
          password: "使用本站注册邮箱和密码。需额外验证时可改用官网登录令牌。",
          bearer: "请使用网页登录令牌（auth_token），过期后需更新。模型 API 密钥无法用于签到。",
        };
        accountHelp.dataset.help = help[auth.value] + (officialChatFlows ? "" :
          adapter === "check_in" ? " 本格式识别 checked_in_today 和 reward_amount。" : " 本格式识别 can_checkin 和 amount。");
      } else if (agentRouter) {
        accountHelp.dataset.help = oauthMode ? "保存后点击「连接已有 Chrome」或「单独登录」完成官网授权。"
          : "使用 AgentRouter 官网的邮箱或用户名和密码，凭据在本机加密保存。签到时会通过独立的临时 Chrome 会话自动登录。若需额外验证，请在官网完成。";
      } else if (officialAnyRouter && auth.value === "bearer") {
        accountHelp.dataset.help = "在 AnyRouter 官网「个人设置 → 安全 → 个人访问令牌」创建令牌，勾选 profile:read、wallet:read 和 wallet:write。";
      } else {
        accountHelp.dataset.help = "";
      }
      accountHelp.hidden = !accountHelp.dataset.help;
    }
    function clearAccount() {
      for (const field of [credentialField, usernameField, passwordField, userField]) $("input", field).value = "";
    }
    function applyMethod(adapter, quick = false) {
      const preset = sitePresets[adapter];
      const customAddress = destination() && !Object.values(sitePresets).some(p => p.origin === destination());
      method.value = adapter;
      if (quick || !customAddress || adapter === "agentrouter" || adapter === "anyrouter") {
        baseUrl.value = preset?.origin || (adapter === "anyrouter-script" ? anyRouterOrigin : "");
      }
      if (!siteName.value || siteName.value === automaticName) {
        automaticName = destination() === preset?.origin ? preset.name : "";
        siteName.value = automaticName;
      }
      auth.value = preset?.auth || "bearer";
      $("input", checkinPathField).value = preset?.path || (adapter === "sign_in" ? "/api/user/sign_in" : "/api/user/checkin");
      $("input", statusPathField).value = preset?.status || "";
      $("input", pagePathField).value = preset?.page || "";
      $("input", resetField).value = preset?.reset || "00:00";
      if (quick) $("input", timezoneField).value = "Asia/Shanghai";
      previousOrigin = destination();
      clearAccount();
      updateAuth();
    }
    for (const [id, preset] of Object.entries({ ...sitePresets, custom: { name: "自定义" } })) {
      const choice = button(preset.name, () => applyMethod(id === "custom" ? "newapi" : id, true), "button compact");
      choice.dataset.preset = id;
      presets.append(choice);
    }
    auth.addEventListener("change", () => {
      for (const field of [credentialField, usernameField, passwordField]) $("input", field).value = "";
      updateAuth();
    });
    baseUrl.addEventListener("input", () => {
      if (destination() !== previousOrigin) {
        clearAccount();
        if (siteName.value === automaticName) siteName.value = automaticName = "";
      }
      previousOrigin = destination();
      const match = Object.keys(sitePresets).find(id => sitePresets[id].origin === destination());
      if (sitePresets[match]?.status && match !== method.value && (method.value === "newapi" || sitePresets[method.value]?.status)) {
        applyMethod(match, true);
      } else updateAuth();
    });
    method.addEventListener("change", () => applyMethod(method.value));
    updateAuth();
    presets.append(accountHelp);
    append(form, presets, grid, footer);
    openModal(site ? "编辑站点账号" : "添加站点账号", "", form);
  }

  function deleteSiteDialog(site) {
    const { form, footer } = modalForm("删除站点账号", async (_, modal) => {
      const result = await api("/api/sites/delete", { id: site.id });
      siteBalances.delete(site.id);
      for (const [id, login] of pendingSiteLogins.entries()) {
        if (login.site_id === site.id) pendingSiteLogins.delete(id);
      }
      modal.close();
      toast(result.message || "站点账号已删除。");
      await refresh({ silent: true });
    });
    $("button[type=submit]", footer).className = "button delete-confirm";
    append(
      form,
      kv([["站点账号", site.name], ["站点地址", site.base_url], ["适配方式", siteMethodLabel(site)], ["认证方式", siteAuthLabel(site)]]),
      el("p", "", "将移除该签到账号及其本机加密保存的登录凭据，后续不再对其执行自动或一键签到。已有的签到记录会保留。"),
      footer,
    );
    openModal("删除签到站点账号", "", form);
  }

  function openSite(site) {
    if (window.pywebview?.api?.open_checkin_site) return window.pywebview.api.open_checkin_site(site.id);
    const url = new URL(site.base_url);
    if (url.protocol !== "https:" && url.protocol !== "http:") throw new Error("站点地址无效。");
    if (site.adapter === "wududu" || isOfficialAnyRouter(site)) url.pathname = "/profile";
    else if (sitePresets[site.adapter]?.page) url.pathname = site.page_path || sitePresets[site.adapter].page;
    else if (["https://anyrouter.top", "https://agentrouter.org"].includes(url.origin)) url.pathname = "/login";
    window.open(url.href, "_blank", "noopener,noreferrer");
  }

  async function checkin(id) {
    if (localCheckinRunning || state.checkin_running) throw new Error("已有签到任务运行中，请等待完成。");
    localCheckinRunning = true;
    renderCheckins();
    try {
      const selected = state.sites.filter((site) => id ? site.id === id : site.enabled !== false);
      const needsWindow = selected.some((site) => site.adapter === "agentrouter" && site.login_provider === "linuxdo" && site.has_credential);
      toast(needsWindow ? "正在签到。Linux DO 如需授权，请在打开的官网窗口中完成操作。" : id ? "正在提交该账号签到。" : "正在依次处理站点账号。");
      const timeout = selected.reduce((total, site) => {
        if (site.adapter === "agentrouter" && site.login_provider === "linuxdo") return total + 900000;
        if (isOfficialAnyRouter(site)) return total + anyRouterRequestTimeout;
        return total + (site.adapter === "anyrouter-script" ? 600000 : 180000);
      }, 30000);
      const result = await api("/api/checkin/run", id ? { id } : { all: true }, timeout);
      const records = arr(result.results || result.checkins || (result.status ? [result] : []));
      selected.forEach((site) => siteBalances.delete(site.id));
      const pendingReward = records.filter(acceptedUnverified).length;
      const signed = pendingReward + records.filter((record) => ["success", "already"].includes(record.status)).length;
      const attention = records.length - signed;
      const summary = [`${signed} 个已签到`];
      if (pendingReward) summary.push(`其中 ${pendingReward} 个到账待核实`);
      if (attention) summary.push(`${attention} 个请查看签到记录`);
      toast(result.message || (records.length ? summary.join("，") + "。" : "没有要处理的站点账号。"), attention || pendingReward ? "warning" : "");
      await refresh({ silent: true });
    } finally { localCheckinRunning = false; renderCheckins(); }
  }

  function eventDialog(event) {
    const content = el("div");
    const facts = [
      ["时间", date(event.timestamp, { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false })],
      ["来源", sourceName(event.source)], ["服务商", event.provider_name || event.provider_id], ["协议", event.protocol], ["代理角色", event.role],
      [event.source === "codex_session" ? "会话请求模型" : "请求模型", event.request_model], ["转发模型", event.forwarded_model], ["服务端返回模型", event.response_model || responseNote(event)],
      ...(event.response_model ? [["返回模型来源", responseSourceLabel(event.response_model_source, event)]] : []),
      ["请求思考强度", event.requested_effort], ["服务端返回强度", event.response_effort || responseNote(event)],
      ...(event.response_effort ? [["返回强度来源", responseSourceLabel(event.response_effort_source, event)]] : []),
      ["思考预算", known(event.thinking_budget) ? number(event.thinking_budget) : null],
      ["输入 Token", number(event.input_tokens)], ["缓存输入 Token", number(event.cached_input_tokens)],
      ...(known(event.tool_input_tokens) ? [["其中工具输入 Token", number(event.tool_input_tokens)]] : []),
      ["输出 Token", number(event.output_tokens)], ["推理 Token", number(event.reasoning_tokens)], ["用量数据来源", event.usage_source],
      ["估算费用", money(event.estimate_usd)], ["费用依据", event.price_note || ({ api_equivalent_from_session_model: "会话模型的 API 等价估价", api_equivalent_from_returned_model: "按服务端返回模型的 API 等价估价", user_configured_usd_per_million: "按自定义美元单价估算", official_standard_api: "官方标准 API 等价估价", anyrouter_default_group_equivalent: "AnyRouter 公开默认分组等价估价" })[event.price_source] || event.price_source], ["计价模型", event.price_model], ["汇总计入", event.excluded_from_totals ? "未计入（来源去重）" : "已计入 / 无需去重"],
      ["HTTP 状态", event.http_status], ["耗时", known(event.latency_ms) ? number(event.latency_ms) + " ms" : null], ["错误代码", event.error_code || "无"],
      ...(event.recovery_reason ? [["已尝试恢复", geminiRecoveryReason(event.recovery_reason)]] : []),
      ["会话 ID", event.session_id], ["请求 ID", event.request_id], ["响应 ID", event.response_id],
    ];
    append(content, kv(facts, "key-values event-detail"), append(el("div", "modal-actions"), button("关闭", closeModal, "button primary")));
    openModal("调用详情", "返回模型名由服务商声明，无法据此核实底层模型。推理 Token 数量不能确定思考强度。", content);
  }

  function importDialog() {
    const { form, footer } = modalForm("导入日志", async (formNode, modal) => {
      const path = formNode.elements.path.value.trim();
      const payload = { source: formNode.elements.source.value };
      if (path) payload.path = path;
      const result = await api("/api/usage/import", payload, 300000);
      let message = result.message;
      if (!message) {
        const added = result.imported ?? result.inserted ?? result.added;
        message = known(added) ? `日志导入完成，新增 ${number(added)} 条记录。` : "日志导入完成，请查看调用明细。";
        if (result.errors || result.malformed) message += " 部分记录无法解析，详见返回统计。";
      }
      toast(message);
      if (modal.isCurrent() && (result.errors || result.malformed)) {
        const detail = append(el("div", "modal-body-text"), el("pre", "code-block", JSON.stringify(result, null, 2)), append(el("div", "modal-actions"), button("关闭", closeModal, "button primary")));
        openModal("日志导入统计", "", detail);
      } else modal.close();
      await refresh({ silent: true });
    });
    append(form, field("日志来源", "source", { value: "codex", options: [["codex", "Codex 会话日志"], ["antigravity", "Antigravity 官方日志"]] }), pathField("会话目录或日志文件（可选）", "path", () => form.elements.source.value === "antigravity" ? "antigravity_log" : "codex_log", { placeholder: "留空使用默认目录" }), footer);
    openModal("导入客户端历史", "仅读取本机日志，自动去重。日志缺失的响应信息保持未知。", form);
  }

  function priceDialog(model = "", price = {}) {
    const { form, footer } = modalForm("保存模型价格", async (formNode, modal) => {
      const values = formObject(formNode);
      const payload = { model: values.model };
      ["input", "cached_input", "output"].forEach((key) => { payload[key] = values[key] === "" ? null : Number(values[key]); });
      await api("/api/prices/save", payload);
      modal.close();
      toast("模型价格已保存。");
      await refresh({ silent: true });
    });
    append(form, field("精确模型 ID", "model", { value: model, placeholder: "与日志中的模型名一致", required: true }), el("h3", "", "美元 / 百万 Token"), append(el("div", "prices-grid"), field("输入", "input", { type: "number", value: price.input, placeholder: "USD" }), field("缓存输入", "cached_input", { type: "number", value: price.cached_input, placeholder: "USD" }), field("输出", "output", { type: "number", value: price.output, placeholder: "USD" })), footer);
    openModal("模型价格", "按 API 单价估算会话费用，不能视为订阅账单。留空表示未知。", form);
  }

  async function exportCSV() {
    const events = usageResult?.events;
    if (!events?.length) return;
    const fields = ["timestamp", "source", "provider_name", "role", "request_model", "forwarded_model", "response_model", "response_model_source", "requested_effort", "response_effort", "response_effort_source", "thinking_budget", "input_tokens", "cached_input_tokens", "tool_input_tokens", "tool_pricing", "output_tokens", "reasoning_tokens", "estimate_usd", "price_source", "price_note", "price_model", "status", "http_status", "error_code", "usage_source", "model_source", "effort_source", "session_id", "request_id", "response_id", "excluded_from_totals"];
    const quote = (value) => {
      let text = known(value) ? String(value) : "";
      if (/^[=+\-@\t\r]/.test(text)) text = "'" + text;
      return '"' + text.replaceAll('"', '""') + '"';
    };
    const content = [fields.join(","), ...events.map((event) => fields.map((key) => quote(event[key])).join(","))].join("\r\n");
    const suggestedName = "agent-switch-usage-" + new Date().toISOString().slice(0, 10) + "-page-" + usageResult.page + ".csv";
    if (desktopReady && window.pywebview?.api) {
      const saved = await window.pywebview.api.export_csv("\ufeff" + content, suggestedName);
      if (saved === true) toast(`已保存本页 ${events.length} 条记录。`);
      return;
    }
    const url = URL.createObjectURL(new Blob(["\ufeff", content], { type: "text/csv;charset=utf-8" }));
    const a = el("a");
    a.href = url;
    a.download = suggestedName;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(`已导出本页 ${events.length} 条记录。`);
  }

  const backupKindLabels = {
    codex: "Codex App 配置备份",
    "codex-cli": "Codex CLI 配置备份",
    "codex-cli-shim": "终端 codex 接管环境备份",
    "codex-mcp": "Codex App MCP 备份",
    "codex-cli-mcp": "Codex CLI MCP 备份",
    "antigravity-credential": "Antigravity 官方账号凭据备份",
    "antigravity-desktop-config": "Antigravity 桌面连接备份",
    "antigravity-cli-config": "Antigravity CLI 独立配置备份",
    "antigravity-cli-shim": "agy 终端入口备份",
    "antigravity-cli-mcp": "Antigravity CLI MCP 备份",
    "claude-config": "Claude CLI 配置备份",
    "dsh-config": "DeepSeek Harness 配置与凭据备份",
    "antigravity-mcp": "Antigravity MCP 备份",
    "devin-mcp": "Devin MCP 备份",
  };

  async function loadBackups() {
    if (!token) return;
    const result = await api("/api/backups");
    const backups = arr(result.backups || result.items || result);
    replace("#backup-list", backups.length ? backups.map((backup) => {
      const stamp = el("p", "", date(backup.timestamp || backup.created_at, { dateStyle: "medium", timeStyle: "medium", hour12: false }));
      stamp.title = backup.id;
      return append(el("div", "backup-row"), append(el("div"), el("h3", "", backupKindLabels[backup.kind] || backup.kind || backup.name || "配置备份"), stamp), button("恢复…", () => restoreDialog(backup), "button"));
    }) : empty("尚无配置备份"));
  }

  function restoreDialog(backup) {
    const content = append(el("div", "modal-body-text"), el("p", "", `恢复备份「${backup.kind || backup.name || backup.id}」，时间 ${date(backup.timestamp || backup.created_at)}。`), notice("请先关闭相关客户端。恢复将写回该备份对应的配置；当前配置也会另行备份。", "warning"));
    append(content, append(el("div", "modal-actions"), button("取消", closeModal), button("确认恢复", (_, b) => busy(b, async () => {
      const modal = captureModal(b);
      const result = await api("/api/backups/restore", { id: backup.id });
      modal.close();
      toast(result.message || "备份已恢复，请重新启动相关客户端。");
      await refresh({ silent: true });
      await loadBackups();
    }, "恢复中"), "button primary")));
    openModal("恢复配置备份", "", content);
  }

  initAppearance();
  function selectContentTab(selected) {
    for (const tab of $$("[role=tab]", selected.closest("[role=tablist]"))) {
      const active = tab === selected;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      document.getElementById(tab.getAttribute("aria-controls")).hidden = !active;
    }
    if (selected.id.startsWith("sa-")) updateNavigation();
  }
  $$("[role=tablist] [role=tab]").forEach((tab) => {
    tab.addEventListener("click", () => selectContentTab(tab));
    tab.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const tabs = $$("[role=tab]", tab.closest("[role=tablist]"));
      const offset = event.key === "ArrowLeft" ? -1 : 1;
      const next = event.key === "Home" ? tabs[0] : event.key === "End" ? tabs.at(-1) : tabs[(tabs.indexOf(tab) + offset + tabs.length) % tabs.length];
      selectContentTab(next);
      next.focus();
    });
  });
  $$("[data-go]").forEach((node) => node.addEventListener("click", () => navigate(node.dataset.go)));
  $(".brand").addEventListener("click", (event) => { event.preventDefault(); navigate("overview"); });
  $$("[data-action=provider-add]").forEach((node) => node.addEventListener("click", () => providerDialog(node.dataset.client)));
  $("#codex-aggregation-config").addEventListener("click", () => aggregationDialog("codex"));
  $("#codex-cli-aggregation-config").addEventListener("click", () => aggregationDialog("codex_cli"));
  $("#refresh-button").addEventListener("click", (event) => busy(event.currentTarget, () => refresh(), "刷新中").catch(showError));
  $("#codex-save-button").addEventListener("click", () => nameDialog("codex-save"));
  $("#codex-login-button").addEventListener("click", () => nameDialog("codex-login"));
  $("#codex-cli-save-button").addEventListener("click", () => nameDialog("codex-cli-save"));
  $("#codex-cli-login-button").addEventListener("click", () => nameDialog("codex-cli-login"));
  $("#codex-cli-terminal-button").addEventListener("click", (event) => busy(event.currentTarget, async () => {
    const res = await api("/api/codex-cli/open-terminal", {});
    toast(res.message);
  }, "启动中").catch(showError));
  $("#codex-route").addEventListener("change", async (event) => {
    const select = event.currentTarget;
    select.disabled = true;
    try {
      codexRouteSave = api("/api/settings/save", { codex_proxy_enabled: select.value === "proxy" });
      const saved = await codexRouteSave;
      state.settings = saved.settings;
      toast(saved.message);
    } catch (error) {
      select.value = state.settings.codex_proxy_enabled ? "proxy" : "direct";
      showError(error);
    } finally {
      codexRouteSave = null;
      select.disabled = false;
    }
  });
  $("#codex-cli-route").addEventListener("change", async (event) => {
    const select = event.currentTarget;
    select.disabled = true;
    try {
      codexCliRouteSave = api("/api/settings/save", { codex_cli_proxy_enabled: select.value === "proxy" });
      const saved = await codexCliRouteSave;
      state.settings = saved.settings;
      toast(saved.message);
    } catch (error) {
      select.value = state.settings.codex_cli_proxy_enabled ? "proxy" : "direct";
      showError(error);
    } finally {
      codexCliRouteSave = null;
      select.disabled = false;
    }
  });
  $("#agy-save-button").addEventListener("click", () => nameDialog("agy-save"));
  $("#site-add-button").addEventListener("click", () => siteDialog());
  $("#balance-all-button").addEventListener("click", () => queryEnabledBalances().catch(showError));
  $("#checkin-all-button").addEventListener("click", (event) => busy(event.currentTarget, () => checkin(), "签到中").catch(showError));
  $("#usage-import-button").addEventListener("click", importDialog);
  $("#usage-sync-button").addEventListener("click", async () => {
    const target = $("#usage-sync-button");
    target.disabled = true;
    try {
      state.usage_sync = await api("/api/usage/sync", {});
      renderSync();
      await refresh({ silent: true });
    } catch (error) { target.disabled = false; showError(error); }
  });
  $("#usage-export-button").addEventListener("click", (event) => busy(event.currentTarget, exportCSV, "导出中").catch(showError));
  $("#usage-prev").addEventListener("click", () => changeUsagePage(usagePage - 1, 0, true));
  $("#usage-next").addEventListener("click", () => changeUsagePage(usagePage + 1, 0, true));
  $("#usage-period").addEventListener("change", () => {
    if ($("#usage-period").value === "custom" && !$("#usage-from").value && !$("#usage-to").value) {
      const now = new Date();
      const today = localDayString(now);
      const allDay = $("#usage-whole-days").checked;
      $("#usage-from").value = allDay ? today : today + "T00:00";
      $("#usage-to").value = allDay ? today : localDayString(nextLocalMidnight(now)) + "T00:00";
    }
    notifyUsageRange();
  });
  $("#usage-whole-days").addEventListener("change", switchUsageDayMode);
  for (const id of ["usage-from", "usage-to"]) $("#" + id).addEventListener("input", notifyUsageRange);
  document.addEventListener("usage-range-change", () => changeUsagePage(1));
  $("#usage-search").addEventListener("input", () => changeUsagePage(1, 225));
  $("#usage-filter-button").addEventListener("click", usageFilterDialog);
  $("#backups-refresh-button").addEventListener("click", (event) => busy(event.currentTarget, loadBackups, "刷新中").catch(showError));
  $("#sa-settings-button").addEventListener("click", () => subagentSettingsDialog());
  $("#sa-dispatch-button").addEventListener("click", () => subagentDispatchDialog());
  $("#sa-endpoint-add-button").addEventListener("click", () => subagentEndpointDialog());
  addSortMenu("codex", "Codex App 服务商", $("#codex-route").parentElement, () => renderCodexSurface("codex"));
  addSortMenu("codex_cli", "Codex CLI 服务商", $("#codex-cli-route").parentElement, () => renderCodexSurface("codex_cli"));
  addSortMenu("antigravity", "Antigravity 服务商", $("#agy-route").parentElement, renderAgy);
  addSortMenu("sites", "站点账号", $("#checkin-schedule"), renderCheckins);
  addSortMenu("pool", "节点池", $("#sa-pool-merge-button"), renderSubagentPool);
  $("#sa-pool-merge-button").addEventListener("click", () => providerGroupDialog().catch(showError));
  $("#sa-domain-policy-button").addEventListener("click", () => subagentDomainPoliciesDialog());
  $("#sa-pool-add-button").addEventListener("click", () => subagentEndpointDialog());
  $("#sa-pipeline-new-tpl-button")?.addEventListener("click", () => pipelineTemplateDialog(null));
  $("#sa-pipeline-new-method-button")?.addEventListener("click", () => pipelineTemplateDialog(subagentsState.researchPipelines.method_paper_template));
  $$("[data-research-view]").forEach(btn => btn.addEventListener("click", () => {
    researchView.section = btn.dataset.researchView;
    renderResearchPipelines();
  }));
  $("#rs-guide").addEventListener("click", researchGuide);
  $("#rs-preferences").addEventListener("click", () => editResearchPolicy());
  $("#sa-pipeline-clear-button").addEventListener("click", () => confirmResearch("清理所有已结束项目的流水线记录？",
    "将移除所有项目中已结束任务的流水线记录及已结束的旧版记录。保留项目、版本记录、进行中的任务和工作区文件。", "清理记录", "/api/subagents/pipelines/clear-finished", {}));
  $("#sa-clear-finished-button").addEventListener("click", (event) => busy(event.currentTarget, async () => {
    const res = await api("/api/subagents/clear-finished", {});
    toast(res.message);
    await loadSubagents();
  }, "清理中").catch(showError));
  $("#sa-mcp-rotate-button").addEventListener("click", () => {
    const { form, footer } = modalForm("重置密钥", async (_, modal) => {
      const res = await api("/api/subagents/mcp/rotate-key", {});
      modal.close();
      subagentsState.mcp = res.status;
      state.subagent_mcp = res.status;
      renderSubagents();
      toast(res.message, "warning");
    });
    form.append(notice("重置后，所有已接入的客户端都需重新写入配置。已隐藏的客户端可先在「设置与恢复」中重新显示。", "warn"), footer);
    openModal("重置本地 MCP 密钥", "", form);
  });
  $("#price-search").addEventListener("input", renderPriceList);
  $("#price-add-button").addEventListener("click", () => priceDialog());
  $("#agy-browse-button").addEventListener("click", (event) => busy(event.currentTarget, async () => {
    await chooseNativePath($("#agy-executable"), "antigravity_executable");
    updateAgyLaunch();
  }, "选择中").catch(showError));
  $("#agy-restore-button").addEventListener("click", () => configureAgyDialog());
  $("#agy-route").addEventListener("change", async (event) => {
    const select = event.currentTarget;
    select.disabled = true;
    updateAgyLaunch();
    try {
      agyRouteSave = api("/api/settings/save", { antigravity_proxy_enabled: select.value === "proxy" });
      const saved = await agyRouteSave;
      state.settings = saved.settings;
      toast(saved.message || "连接方式已保存，将在下次启用或启动服务商时生效。");
    } catch (error) {
      select.value = state.settings.antigravity_proxy_enabled !== false ? "proxy" : "direct";
      showError(error);
    } finally {
      agyRouteSave = null;
      select.disabled = false;
      updateAgyLaunch();
    }
  });
  $("#open-data-folder-button").addEventListener("click", (event) => busy(event.currentTarget, async () => {
    if (!desktopReady || !window.pywebview?.api) return;
    const opened = await window.pywebview.api.open_data_folder();
    if (opened !== true) throw new Error("未能打开数据目录，请查看下方路径。");
  }, "打开中").catch(showError));
  $("#modal-close").addEventListener("click", closeModal);
  $("#modal").addEventListener("cancel", (event) => { event.preventDefault(); closeModal(); });
  $("#modal").addEventListener("click", (event) => { if (event.target === $("#modal")) { const bounds = $("#modal").getBoundingClientRect(); if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) closeModal(); } });
  $("#agy-launch-form").addEventListener("change", updateAgyLaunch);
  $("#agy-launch-form [name=executable]").addEventListener("input", updateAgyLaunch);
  $("#agy-launch-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    busy($("button[type=submit]", form), async () => {
      if (agyRouteSave) await agyRouteSave;
      const values = formObject(form);
      delete values.route;
      ["account_id", "provider_id", "executable"].forEach((key) => { if (!values[key]) delete values[key]; });
      if (values.mode === "provider") delete values.account_id; else delete values.provider_id;
      const result = await api("/api/antigravity/launch", values);
      toast(result.message || "已请求启动客户端。请在客户端窗口继续操作。");
      await refresh({ silent: true });
    }, "正在启动").catch(showError);
  });
  $("#checkin-schedule-form").addEventListener("input", () => { scheduleDirty = true; });
  $("#network-monitor-shortcut").addEventListener("click", openNetworkMonitor);
  $("#network-monitor-reload").addEventListener("click", (event) => busy(event.currentTarget, loadNetworkMonitor, "刷新中").catch(showError));
  $("#network-monitor-probe").addEventListener("click", (event) => busy(event.currentTarget, async () => {
    const result = $("#network-monitor-probe-result");
    result.hidden = true;
    try {
      const data = await api("/api/network-monitor/probe", {}, 15000);
      const text = { online: "互联网连接正常。", offline: "未检测到外网连接。", portal: "请在浏览器中完成网页认证。" };
      result.textContent = `手动检测 · ${date(data.checked_at)} · ${text[data.result] || "暂时无法确认外网状态。"}`;
      result.className = "notice " + (data.result === "online" ? "success" : "warning");
    } catch (error) {
      result.textContent = error.message;
      result.className = "notice danger";
    }
    result.hidden = false;
  }, "检测中").catch(showError));
  $("#network-monitor-form").addEventListener("input", () => { networkMonitorDirty = true; });
  $("#network-monitor-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const controls = $("#network-monitor-controls");
    if (controls.disabled) return;
    busy($("button[type=submit]", form), async () => {
      ++networkMonitorRequest; // Discard a status read that started before this save.
      form.setAttribute("aria-busy", "true");
      controls.disabled = true;
      try {
        const fields = form.elements;
        const data = await api("/api/network-monitor/settings", {
          enabled: fields.enabled.checked, interval_seconds: fields.interval_seconds.valueAsNumber, profile: fields.profile.value,
        });
        networkMonitorDirty = false;
        renderNetworkMonitor(data);
        toast("宽带重拨设置已保存。");
      } finally {
        controls.disabled = false;
        form.removeAttribute("aria-busy");
      }
    }, "保存中").catch(showError);
  });
  $("#checkin-schedule-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    busy($("button[type=submit]", form), async () => {
      const settings = { checkin_enabled: form.elements.checkin_enabled.checked, checkin_time: form.elements.checkin_time.value };
      await api("/api/settings/save", { settings });
      scheduleDirty = false;
      toast("自动签到设置已保存。");
      await refresh({ silent: true });
    }, "保存中").catch(showError);
  });

  // Poll only when the tab is visible. Forms and pending login controls are not reset.
  setInterval(() => { if (!document.hidden && !sessionExpired && !reconnectDelay) refresh({ silent: true }); }, 15000);
  window.addEventListener("online", () => {
    if (!document.hidden && !sessionExpired && reconnectDelay && !refreshing) refresh({ silent: true });
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      if (!sessionExpired) refresh({ silent: true });
      if (currentPage === "subagents") {
        loadSubagents().catch(() => {});
        connectSubagentStream();
      }
    } else {
      disconnectSubagentStream();
    }
  });
  document.addEventListener("usage-range-change", () => renderOverviewUsage(true));
  $("#overview-stats").before($("#usage-time-controls"));
  render();
  refresh({ silent: false });
})();
