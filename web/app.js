"use strict";

(() => {
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const pageNames = { overview: "总览", codex: "Codex / Codex App", "codex-cli": "Codex / Codex CLI", antigravity: "Antigravity", subagents: "Subagent 调度", checkin: "公益签到 / 站点管理", "checkin-auto": "公益签到 / 自动签到", usage: "调用明细", settings: "设置与恢复" };
  const clientLabels = { codex: "Codex", antigravity: "Antigravity" };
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
  const fixedSiteOrigins = { agentrouter: "https://agentrouter.org", chatflows: "https://ai.chatflowsai.com" };
  const chatflowsChromeLabel = "已登录的 Chrome（Linux DO）";
  const anyRouterOrigin = "https://anyrouter.top";
  const anyRouterRequestTimeout = 375000;
  const expandedProviders = new Set();
  const providerModelSaves = new Map();
  // These POST endpoints do not change the state returned by /api/state.
  const readOnlyPosts = new Set([
    "/api/providers/models", "/api/antigravity/last-request", "/api/sites/balance",
    "/api/codex/plan", "/api/codex-cli/plan",
  ]);
  let currentPage = "overview";
  let overviewUsageRequest = 0;
  let refreshing = false;
  let refreshQueued = false;
  let refreshQueuedSilent = true;
  let stateMutationGen = 0;
  let activeModalSeq = 0;
  let renderOpenModelList = null;
  let scheduleDirty = false;
  let networkMonitorDirty = false;
  let networkMonitorRequest = 0;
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
  const renderedUsageChoices = new WeakMap();
  const nativePathKinds = new Set(["codex_log", "antigravity_log", "anyrouter_script", "antigravity_executable"]);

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
      $("#environment-label").textContent = "桌面应用";
      $("#runtime-footer").textContent = info.close_to_tray ? "关闭窗口后保留托盘运行" : "本地桌面服务";
      if (!info.close_to_tray) {
        $("#desktop-run-description").textContent = "已启用的本地代理、自动签到和宽带重拨随程序运行。";
        $("#desktop-close-description").textContent = "当前运行方式未启用关闭到托盘；关闭窗口会退出程序。";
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
    if (n >= 1e6) return (n / 1e6).toLocaleString("en-US", { maximumFractionDigits: 2 }) + "M";
    if (n >= 1e4) return (n / 1e3).toLocaleString("en-US", { maximumFractionDigits: 1 }) + "K";
    return number(n);
  }
  function money(value, fallback = "未计价") {
    return known(value) && Number.isFinite(Number(value)) ? "$" + Number(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 6 }) : fallback;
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
  function empty(title, subtitle, action, actionText) {
    const box = append(el("div", "empty"), el("div", "empty-icon", "◇"), el("strong", "", title), el("p", "", subtitle));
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
      if (!response.ok) throw new Error(result?.error || (response.status === 401 || response.status === 403 ? "连接令牌无效或已过期，请重新打开启动程序提供的地址。" : `请求失败（HTTP ${response.status}）。`));
      if (result?.error) throw new Error(result.error);
      return result || {};
    } catch (error) {
      if (error.name === "AbortError") throw new Error("等待操作结果超时。服务器可能仍在处理，请先刷新记录，避免重复提交。");
      if (error instanceof TypeError) throw new Error("无法连接本地服务。请确认 Agent Switch 仍在运行。");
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

  function connection(ok, message) {
    const indicator = $("#connection");
    indicator.className = "connection " + (ok ? "" : "error");
    $("span", indicator).textContent = ok ? "本地已连接" : "连接中断";
    const errorBox = $("#connection-error");
    errorBox.hidden = ok;
    if (!ok) errorBox.textContent = message;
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
    const generation = stateMutationGen;
    if (currentPage === "settings") loadNetworkMonitor();
    try {
      const data = await api("/api/state", undefined, 20000);
      if (generation !== stateMutationGen) {
        queueRefresh(silent);
        return;
      }
      Object.assign(state, data);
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
      for (const login of [...pendingSiteLogins.values()].filter((item) => item.ready && item.source !== "chrome")) {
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
      $("#last-update").textContent = "最近同步 " + date(Date.now(), { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
      $("#sidebar-version").textContent = state.version ? "v" + state.version : "本地服务";
    } catch (error) {
      connection(false, error.message);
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

  function expandCodexMenu(expanded) {
    $("#codex-menu").setAttribute("aria-expanded", String(expanded));
    $("#codex-submenu").hidden = !expanded;
  }

  function expandCheckinMenu(expanded) {
    $("#checkin-menu").setAttribute("aria-expanded", String(expanded));
    $("#checkin-submenu").hidden = !expanded;
  }

  function navigate(page) {
    if (typeof page !== "string" || !Object.hasOwn(pageNames, page)) return false;
    currentPage = page;
    $$(".page").forEach((section) => { section.hidden = section.id !== "page-" + page; });
    $$("nav [data-page]").forEach((nav) => {
      nav.classList.toggle("active", nav.dataset.page === page);
      if (nav.dataset.page === page) nav.setAttribute("aria-current", "page"); else nav.removeAttribute("aria-current");
    });
    const inCodex = page === "codex" || page === "codex-cli";
    $("#codex-menu").classList.toggle("in-section", inCodex);
    expandCodexMenu(inCodex);
    const inCheckin = page === "checkin" || page === "checkin-auto";
    $("#checkin-menu").classList.toggle("in-section", inCheckin);
    expandCheckinMenu(inCheckin);
    $("#breadcrumb-current").textContent = pageNames[page];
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
    if (page === "subagents") {
      loadSubagents().catch(showError);
      connectSubagentStream();
      startSubagentTicker();
    } else {
      disconnectSubagentStream();
      stopSubagentTicker();
    }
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
      const main = el("div", "stat-value", unpriced ? "未计价" : i === 3 ? money(value, "—") : shortNumber(value));
      if (unit && !unpriced) main.append(el("span", "stat-unit", unit));
      return append(card, append(el("div", "stat-label"), document.createTextNode(label), el("span", "stat-icon", icon)), main, el("div", "stat-note", note));
    }));
  }

  function activeId(client) {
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
      (provider.protocol === "openai" || (client === "antigravity" && provider.protocol === "gemini")));
  }

  async function renderOverviewUsage(clear = false) {
    if (currentPage !== "overview") return;
    const request = ++overviewUsageRequest;
    const bounds = usageTimeBounds();
    if (!bounds && !usageSelections.model.size && !usageSelections.provider.size) {
      renderStats("#overview-stats");
      replace("#overview-events", eventTable(state.events.slice(0, 5), true));
      return;
    }
    if (bounds?.error || !token) {
      renderStats("#overview-stats", {});
      replace("#overview-events", notice(bounds?.error || "等待连接本地服务。"));
      return;
    }
    if (clear) {
      renderStats("#overview-stats", {});
      replace("#overview-events", notice("正在查询调用记录…"));
    }
    try {
      const params = new URLSearchParams({ ...bounds, size: "5" });
      appendUsageSelections(params, ["model", "provider"]);
      const result = await api("/api/usage/events?" + params, undefined, 20000);
      if (request !== overviewUsageRequest || currentPage !== "overview") return;
      renderStats("#overview-stats", result.summary);
      replace("#overview-events", result.events.length ? eventTable(result.events, true) : empty("没有匹配的调用", "请调整时间范围、模型或供应商。"));
    } catch (error) {
      if (request !== overviewUsageRequest || currentPage !== "overview") return;
      renderStats("#overview-stats", {});
      replace("#overview-events", empty("无法读取调用记录", error.message, () => renderOverviewUsage(true), "重试"));
    }
  }

  function renderOverview() {
    renderOverviewUsage();
    const codex = state.codex;
    const codexCli = state.codex_cli || {};
    const agy = state.antigravity;
    const gateway = agy.desktop?.gateway || {};
    const agyProvider = gateway.mode === "provider" ? providersFor("antigravity").find((provider) => provider.id === gateway.provider_id) : null;
    const agyConnection = agyDesktopConnection(gateway);
    const cliSummary = codexCli.shim?.enabled
      ? `${codexConnection(codexCli)}${codexCli.model ? " · " + codexCli.model : ""}`
      : "跟随默认目录";
    const clientCards = [
      { title: "Codex", subtitle: "OpenAI · App 与独立 CLI", logo: "/codex.png", ready: ["official", "api"].includes(codex.auth_mode) || ["official", "api"].includes(codexCli.auth_mode), status: codex.auth_mode === "official" ? "App 官方登录" : codex.auth_mode === "api" ? "App 服务商模式" : "未识别登录方式", left: ["App 模式", `${codexConnection(codex)}${codex.model ? " · " + codex.model : ""}`], right: ["CLI 终端模式", cliSummary], count: `${state.codex_accounts.length} 个账号 · ${providersFor("codex").length} 个服务商`, page: "codex" },
      { title: "Antigravity", subtitle: "Google · 账号与 API", logo: "/antigravity.svg", ready: gateway.mode === "provider" && gateway.configured || !!agy.credential?.compatible, status: gateway.mode === "provider" && gateway.configured ? "已配置桌面 API" : agy.credential?.compatible ? "已识别官方账号" : agy.cli?.installed || agy.desktop?.installed ? "已检测客户端" : "未检测客户端", left: agyProvider ? ["桌面模型（配置）", agyProvider.model] : ["官方账号", agy.credential?.email || (agy.credential?.available ? "凭据格式待适配" : "未读取")], right: ["桌面连接", agyConnection], count: `${state.antigravity_accounts.length} 个账号 · ${providersFor("antigravity").length} 个服务商`, page: "antigravity" },
    ];
    replace("#overview-clients", clientCards.map((item) => {
      const card = el("article", "client-card");
      const logo = el("img", "client-logo");
      logo.src = item.logo;
      logo.alt = "";
      const head = append(el("div", "client-card-head"), logo, append(el("div"), el("h2", "", item.title), el("p", "", item.subtitle)), tag(item.status, item.ready ? "good" : "neutral"));
      const info = append(el("div", "client-info"), ...[item.left, item.right].map(([label, value]) => append(el("div"), el("small", "", label), el("strong", "", display(value, "未配置")))));
      const addProvider = button("添加服务商", () => providerDialog(item.page), "button compact");
      addProvider.setAttribute("aria-label", "添加 " + item.title + " 服务商");
      const actions = append(el("div", "heading-actions"), addProvider, button("管理配置 ↗", () => navigate(item.page), "button subtle compact"));
      const foot = append(el("div", "client-card-foot"), el("span", "", item.count), actions);
      return append(card, head, info, foot);
    }));
    const checkins = state.checkins.slice(0, 4);
    replace("#overview-checkins", checkins.length ? checkins.map((record) => {
      const status = checkinStatus(record);
      return append(el("div", "checkin-row"), el("div", "checkin-avatar", (record.site_name || "S").slice(0, 1).toUpperCase()), append(el("div"), el("h3", "", record.site_name || "站点账号"), el("p", "", `${record.day || date(record.timestamp)} · ${record.message || status[0]}`)), tag(status[0], status[1]));
    }) : empty("尚无签到记录", "添加站点账号后，可以手动签到或启用每日检查。", () => navigate("checkin"), "添加站点"));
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
    replace("#" + prefix + "-accounts", state.codex_accounts.length ? state.codex_accounts.map((account) => accountCard(account, slot)) : empty("尚未保存官方账号", "官方账号池在 Codex App 与 Codex CLI 间共用，保存一次即可分别选用。", () => nameDialog(isCli ? "codex-cli-save" : "codex-save"), isCli ? "保存当前 CLI 账号" : "保存当前账号"));
    const route = $("#" + prefix + "-route");
    if (!route.disabled) route.value = proxyEnabled ? "proxy" : "direct";
    replace("#" + prefix + "-providers", providers.length ? providers.map((p) => providerCard(p, slot)) : empty("尚未添加 API 服务商", "填写兼容 Responses API 的地址、模型和密钥。", () => providerDialog("codex"), "添加服务商"));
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
      const hintText = isCli ? "新打开终端输入 codex 后，可在模型选择器中切换以上模型。" : "重启 Codex App 后，可在模型选择器中切换以上模型。";
      replace("#" + prefix + "-aggregation-status", list.childElementCount ? [list, el("p", "switch-hint", hintText)] : empty("聚合中没有可用的 Codex 服务商", "请重新配置聚合成员。"));
    } else {
      replace("#" + prefix + "-aggregation-status", empty("尚未启用聚合", "选择多家 Responses 服务商，将它们的模型加入同一个模型选择器。"));
    }
    $("#" + prefix + "-aggregation-config").disabled = !providers.some((provider) => provider.has_key);
    if (isCli) {
      const shim = status.shim || {};
      const enabled = !!shim.enabled;
      const copy = append(
        el("div", "codex-cli-shim-copy"),
        tag(enabled ? "终端 codex · 独立目录已接管" : "终端 codex · 默认目录", enabled ? "good" : "neutral"),
        el("span", "", enabled
          ? `终端直接输入 codex 自动使用 ${display(shim.cli_home || status.home, "~/.codex-cli")}，Codex App 继续保持 ~/.codex 不变。`
          : "当前终端输入 codex 仍读取默认 ~/.codex；启用服务商时会自动开启接管，也可手动切换。"),
      );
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
      openModal("确认启用 " + targetName + " 模型聚合", "下列模型将出现在 " + targetName + " 模型选择器中。", confirm.form);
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
    append(form, ...choices.map((x) => x.row), defaultField, notice("未带聚合前缀的请求由默认服务商处理。启用后需保持 Agent Switch 运行。切换到单个服务商或官方账号即可退出聚合。"), footer);
    openModal("配置 " + targetName + " 模型聚合", "勾选要使用的服务商。各家的额外模型可在服务商编辑页添加。", form);
  }

  function switchConnection(label, entries, active, notes = []) {
    const control = button(label, () => openModal("连接详情", "", append(el("div"), kv(entries, "key-values event-detail"), ...notes.map((note) => el("p", "switch-hint", note)))), "switch-status-button");
    control.classList.toggle("connected", active);
    control.title = "查看连接详情";
    control.setAttribute("aria-label", label + "，查看连接详情");
    return control;
  }

  function switchIdentity(name, subtitle, badge, kind) {
    const mark = el("span", "switch-mark " + kind, [...name.trim()][0]?.toUpperCase() || "·");
    mark.setAttribute("aria-hidden", "true");
    const title = append(el("div", "switch-row-title"), el("h3", "", name), badge && el("span", "switch-row-badge", badge));
    return append(el("div", "switch-identity"), mark, append(el("div", "switch-row-copy"), title, el("p", "", subtitle)));
  }

  function accountCard(account, client) {
    const isCodex = client === "codex" || client === "codex_cli";
    const active = isCodex ? activeId(client) === account.id : state.antigravity.desktop?.gateway?.mode === "official" && !!account.email && account.email === state.antigravity.credential?.email;
    const otherSlot = client === "codex" ? "codex_cli" : client === "codex_cli" ? "codex" : "";
    const otherActive = otherSlot && activeId(otherSlot) === account.id;
    const badge = active ? "使用中" : otherActive ? (otherSlot === "codex_cli" ? "CLI 使用中" : "App 使用中") : "";
    const card = el("article", "account-card switch-row" + (active ? " is-active" : ""));
    card.dataset.rowId = account.id;
    const identity = switchIdentity(account.name || "未命名账号", account.email || account.account_id || "已保存的本地登录态", badge, isCodex ? "codex" : client);
    const saved = account.saved_at || account.created_at || account.updated_at;
    const meta = el("span", "switch-secondary", saved ? "保存于 " + date(saved) : "本机加密保存");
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

  function providerCard(provider, codexSlot = "codex") {
    const client = provider.client;
    const slot = client === "codex" ? codexSlot : client;
    const codexStatus = (slot === "codex_cli" ? state.codex_cli : state.codex) || {};
    const gateway = state.antigravity.desktop?.gateway || {};
    const active = client === "codex" ? activeId(slot) === provider.id : gateway.mode === "provider" && gateway.configured && gateway.provider_id === provider.id;
    const otherSlot = client === "codex" ? (slot === "codex_cli" ? "codex" : "codex_cli") : "";
    const otherActive = otherSlot && activeId(otherSlot) === provider.id;
    const protocolLabel = provider.protocol === "gemini" ? "Gemini API" : client === "antigravity" ? "Chat Completions" : "Responses API";
    const group = client === "codex" && codexStatus.connection === "aggregation" ? state.active?.[slot] : null;
    const member = group?.members?.includes(provider.id);
    const badge = active ? (client === "antigravity" && gateway.stale ? "配置待更新" : "使用中") : member ? (group.default_id === provider.id ? "聚合默认" : "聚合成员") : otherActive ? (otherSlot === "codex_cli" ? "CLI 使用中" : "App 使用中") : "";
    const card = el("article", "provider-card switch-row" + (active ? " is-active" : ""));
    card.dataset.rowId = provider.id;
    const identity = switchIdentity(provider.name, provider.base_url, badge, provider.protocol);
    const models = [...new Set([provider.model, ...arr(provider.extra_models)].filter(known))];
    const meta = append(el("div", "switch-row-meta"), el("strong", "", provider.model), el("span", "", protocolLabel + (models.length > 1 ? " · " + models.length + " 个模型" : "")));
    const facts = [["模型", models.join("、")], ["思考强度", provider.effort || "使用客户端参数"], ["API 密钥", provider.has_key ? "已加密保存" : "未配置"]];
    if (provider.protocol === "gemini" && provider.antigravity_model) facts.push(["CLI 模型显示名", provider.antigravity_model]);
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
    else {
      const configure = button(active ? "重新启用" : "启用", () => configureAgyDialog(provider), "button switch-enable");
      configure.dataset.agyConfigure = "provider";
      actions.append(configure);
      extra.append(button("选为启动服务商", () => {
        selectContentTab($("#agy-launch-tab"));
        const form = $("#agy-launch-form");
        form.elements.mode.value = "provider";
        if (form.elements.surface.value === "cli" && provider.protocol !== "gemini") form.elements.surface.value = "desktop";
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
    extra.append(button("删除服务商", () => deleteProviderDialog(provider), "button danger"));
    details.append(extra);
    return append(card, append(el("div", "switch-row-line"), identity, meta, actions), details);
  }

  function providerModelsDialog(provider, models) {
    const currentProvider = () => state.providers.find((item) => item.id === provider.id);
    const clientName = clientLabels[provider.client] || pageNames[provider.client] || provider.client;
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
    append(wrap, notice(`已从「${provider.name}」获取到 ${models.length} 个可用模型（仅本次手动触发，不会自动请求）。可直接设为默认模型，或加入该服务商的候选模型列表。`), search, list, footer);
    openModal("可用模型列表 · " + provider.name, `${provider.protocol === "gemini" ? "Gemini /v1beta/models" : "OpenAI /v1/models"} 实时查询结果（${clientName}）`, wrap);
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
    openModal("最近转发诊断", "读取此服务商和配置模型的本地调用记录。", content);
  }

  function renderAgy() {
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
    replace("#agy-accounts", state.antigravity_accounts.length ? state.antigravity_accounts.map((account) => accountCard(account, "antigravity")) : empty("尚未保存 Google 账号", "在 Antigravity 中完成官方登录后，保存当前账号。", () => nameDialog("agy-save"), "保存当前账号"));
    $("#agy-accounts-count").textContent = state.antigravity_accounts.length;
    $("#agy-providers-count").textContent = providers.length;
    replace("#agy-providers", providers.length ? providers.map(providerCard) : empty("尚未添加 API 服务商", "填写服务商的地址、API 密钥和精确模型 ID，再启用到桌面应用。", () => providerDialog("antigravity"), "添加服务商"));
    const accountSelect = $("#agy-launch-account");
    const accountValue = accountSelect.value;
    accountSelect.replaceChildren(new Option("当前登录账号", ""), ...state.antigravity_accounts.map((account) => new Option(account.name, account.id)));
    if ([...accountSelect.options].some((option) => option.value === accountValue)) accountSelect.value = accountValue;
    updateAgyLaunch();
  }

  function updateAgyLaunch() {
    const form = $("#agy-launch-form");
    const providerMode = form.elements.mode.value === "provider";
    const surface = form.elements.surface.value;
    const support = state.antigravity?.[surface] || {};
    const desktop = state.antigravity.desktop || {};
    const providers = providersFor("antigravity").filter((provider) => surface !== "cli" || provider.protocol === "gemini");
    const providerSelect = form.elements.provider_id;
    const previousProvider = providerSelect.value;
    providerSelect.replaceChildren(...(providers.length ? providers.map((provider) => new Option(provider.name + " · " + provider.model, provider.id)) : [new Option(surface === "cli" ? "请先添加 Gemini 服务商" : "请先添加 API 服务商", "")]));
    const configuredProvider = desktop.gateway?.mode === "provider" ? desktop.gateway.provider_id : "";
    const selectedProvider = providers.some((provider) => provider.id === previousProvider) ? previousProvider : providers.some((provider) => provider.id === configuredProvider) ? configuredProvider : providers[0]?.id || "";
    providerSelect.value = selectedProvider;
    $("#agy-account-field").hidden = providerMode;
    $("#agy-provider-field").hidden = !providerMode;
    form.elements.provider_id.required = providerMode;
    const proxyEnabled = $("#agy-route").value === "proxy";
    $("#agy-route-help").textContent = (proxyEnabled ? "启用后请保持 Agent Switch 运行，以转发请求并记录用量。" : "直连时 API 密钥会写入 Antigravity 本机配置。服务商要求完整模型强度后缀，或使用 AnyRouter 的 Gemini 桌面对话时，请选「本地转发」。") + "连接方式在下次启用或启动桌面服务商时生效。";
    const customExecutable = !!form.elements.executable.value.trim();
    const unsupported = !customExecutable && (providerMode ? support.provider_supported === false : support.official_supported === false);
    const missingProvider = providerMode && !form.elements.provider_id.value;
    $("button[type=submit]", form).disabled = unsupported || missingProvider;
    let help = "首次使用官方账号时，请在客户端完成登录。";
    if (unsupported) help = support.reason || "未找到支持此方式的客户端，请填写程序路径。";
    else if (missingProvider) help = surface === "cli" ? "agy CLI 需要 Gemini 原生 API 服务商。" : "请先添加并选择 API 服务商。";
    else if (providerMode) help = surface === "desktop" ? proxyEnabled ? "保存所选 API 连接并启动桌面应用。请先完整退出 Antigravity，并保持 Agent Switch 运行。" : "保存客户端直连配置并启动。请先完整退出 Antigravity；API 密钥会写入其本机配置。" : "通过 Gemini 原生接口启动 agy CLI；Agent Switch 需保持运行。";
    else if (surface === "desktop") help = "保存官方 Google 连接并启动。首次使用请在 Antigravity 中完成登录。";
    $("#agy-launch-help").textContent = help;
    $("#agy-launch-help").classList.toggle("warning-inline", unsupported || missingProvider);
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
    return ({ newapi: "NewAPI 签到接口", anyrouter: "AnyRouter 每日签到", agentrouter: "AgentRouter 官网登录签到", chatflows: "ChatFlowsAI 每日签到", wududu: "wududu 签到接口", "anyrouter-script": "现有五账号脚本" })[site.adapter] || site.adapter;
  }

  function siteAuthLabel(site) {
    return site.adapter === "agentrouter"
      ? `${siteLoginProvider(site)} 登录`
      : ({ cookie: "Cookie 会话", bearer: "访问令牌", password: "账号密码", chrome: chatflowsChromeLabel, script: "沿用原脚本凭据" })[site.auth_mode] || site.auth_mode;
  }

  function balanceAccount(site) {
    return JSON.stringify([site.adapter, site.base_url, site.auth_mode, site.user_id, site.login_provider, site.oauth_session_verified_at, site.updated_at]);
  }

  async function querySiteBalance(site) {
    const account = balanceAccount(site);
    const previous = siteBalances.get(site.id);
    if (previous?.account === account && previous.status === "loading") return;
    const request = { account, status: "loading" };
    siteBalances.set(site.id, request);
    renderCheckins();
    try {
      const result = await api("/api/sites/balance", { id: site.id }, isOfficialAnyRouter(site) ? anyRouterRequestTimeout : 180000);
      Object.assign(request, { status: "unavailable" }, result);
    } catch (error) {
      Object.assign(request, { status: "unavailable", message: error.message });
    }
    if (siteBalances.get(site.id) === request) renderCheckins();
  }

  function siteBalanceResult(balance) {
    if (!balance || balance.status === "loading") return null;
    const box = el("div", "site-balance");
    box.setAttribute("role", "status");
    const historical = balance.status === "historical";
    const accounts = (Array.isArray(balance.accounts) ? balance.accounts : [balance]).filter((item) => Number.isFinite(item?.amount));
    if ((historical || balance.status === "ok") && accounts.length) {
      box.append(el("span", "", historical ? "上次记录的余额" : "账户余额"));
      for (const item of accounts) {
        const row = el("div", "site-balance-reading");
        const amount = item.amount.toLocaleString("zh-CN", { maximumSignificantDigits: 16 });
        if (item.name) row.append(el("span", "", item.name));
        row.append(el("strong", "", [amount, item.unit].filter(Boolean).join(" ")));
        if (item.checked_at) {
          const checked = date(item.checked_at, { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
          row.append(el("small", "", (historical ? "记录于 " : "查询于 ") + checked));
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
    replace("#checkin-sites", state.sites.length ? state.sites.map((site) => {
      const oauth = site.adapter === "agentrouter";
      const needsAnyRouterToken = isOfficialAnyRouter(site) && site.auth_mode === "password";
      const loginError = oauth && site.last_login_error;
      const record = state.checkins.find((item) => {
        if (item.site_id !== site.id) return false;
        if (oauth) return site.user_id && item.agentrouter_user_id === site.user_id;
        if (isOfficialAnyRouter(site)) {
          if (item.anyrouter_user_id) return item.anyrouter_user_id === site.user_id;
          return !item.anyrouter_account && !["success", "already"].includes(item.status);
        }
        return true;
      });
      const login = [...pendingSiteLogins.values()].find((item) => item.site_id === site.id);
      const localDay = site.adapter === "anyrouter-script";
      const today = site.adapter === "chatflows" ? dayInTimezone("Asia/Shanghai", Date.now() - 12 * 3600000) : dayInTimezone(localDay ? "local" : site.timezone);
      const browserOnly = oauth && site.chrome_profile_verified_at && !site.has_credential;
      const siteStatus = record && record.day === today ? checkinStatus(record) : ["今日未签到", "neutral"];
      if (site.adapter === "chatflows") {
        if (!record || record.day !== today) siteStatus[0] = "本轮待签到";
        else if (["success", "already"].includes(record.status)) siteStatus[0] = "本轮已签到";
      }
      const status = login ? [login.source === "chrome" ? "正在连接 Chrome" : login.ready ? "登录处理完成" : "正在完成登录", "purple"] : loginError?.message ? ["登录未完成", "warn"] : browserOnly ? ["Chrome 账号已绑定", "good"] : oauth && !site.has_credential ? ["待接入会话", "warn"] : needsAnyRouterToken ? ["待配置访问令牌", "warn"] : siteStatus;
      const card = el("article", "site-card");
      card.dataset.siteId = site.id;
      const title = el("h3", "", site.name);
      const method = siteMethodLabel(site);
      const auth = siteAuthLabel(site);
      const identity = append(el("div", "site-identity"), title, append(el("div", "site-meta"), el("span", "site-url", site.base_url), el("span", "", auth)));
      const result = append(el("div", "site-result"), tag(status[0], status[1]));
      if (known(record?.reward)) result.append(el("span", "site-reward", "上次奖励 " + rewardText(record.reward, record.reward_unit)));
      const cachedBalance = siteBalances.get(site.id);
      const balance = cachedBalance?.account === balanceAccount(site) ? cachedBalance : null;
      const balanceButton = button(balance?.status === "loading" ? "查询中…" : balance ? "刷新余额" : "查看余额", () => querySiteBalance(site), "button site-balance-button");
      balanceButton.disabled = balance?.status === "loading";
      if (balanceButton.disabled) balanceButton.setAttribute("aria-busy", "true");
      const info = [["适配方式", method], ["签到日时区", localDay ? "本机时区" : site.timezone || "未设置"]];
      if (site.adapter === "chatflows") info.push(["签到日重置", "北京时间 12:00"]);
      if ((oauth || isOfficialAnyRouter(site)) && site.user_id) info.push(["登录账号", site.login_username || `用户 ${site.user_id}`]);
      if (oauth && site.chrome_profile_verified_at) info.push(["Chrome 身份核对", date(site.chrome_profile_verified_at)]);
      if (browserOnly) info.push(["会话位置", "当前 Chrome；后台签到需另外连接会话"]);
      if (record) info.push(["最近签到", date(record.timestamp)]);
      const details = append(el("div", "site-details"), kv(info, "site-facts"));
      details.id = "site-details-" + site.id;
      details.hidden = !openCards.has(site.id);
      const run = needsAnyRouterToken
        ? button("配置访问令牌", () => siteDialog(site), "button site-checkin-button")
        : button("签到", (_, b) => busy(b, () => checkin(site.id), "签到中"), "button site-checkin-button");
      run.disabled = !!state.checkin_running || localCheckinRunning || (oauth && (!site.has_credential || !!login));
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
    }) : empty("添加你的公益站账号", "支持 ChatFlowsAI、wududu、AnyRouter、AgentRouter 与提供签到接口的 NewAPI 站点。", () => siteDialog(), "添加站点账号"));
    if (focusedSite) {
      const card = $("#checkin-sites [data-site-id=" + CSS.escape(focusedSite) + "]");
      const control = card && $$("button", card).find((item) => item.className === focused.className && !item.disabled && !item.closest("[hidden]"));
      control?.focus({ preventScroll: true });
    }
    $("#checkin-all-button").disabled = !state.sites.some((site) => site.enabled !== false) || !!state.checkin_running || localCheckinRunning;
    replace("#checkin-history", checkinTable(state.checkins));
  }

  function rewardText(value, unit) {
    if (typeof value === "number") return value.toLocaleString("zh-CN") + (unit ? " " + unit : "（站点返回单位）");
    if (typeof value === "object") return JSON.stringify(value);
    return String(value);
  }

  function checkinTable(records) {
    if (!records.length) return empty("还没有签到记录", "签到结果会显示在这里。未核实的到账不会记为成功奖励。");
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
    append(cell, el("div", "primary-text model-pair", response || fallback || "—"),
      el("div", "secondary-text model-pair", response ? responseSourceLabel(source, event) : fallback ? label : responseNote(event)));
    if (response && request && response !== request) cell.append(el("div", "secondary-text model-pair", "请求 " + request));
    cell.title = `请求：${request || "未记录"}\n返回：${response || responseNote(event)}`;
    return cell;
  }

  function eventTable(events, compact = false) {
    if (!events.length) {
      const scanning = ["scanning", "waiting"].includes(state.usage_sync?.phase);
      return empty(scanning ? "正在同步本机会话" : "尚无调用记录",
        scanning ? "已读取的调用会陆续显示。" : "Codex 会话和 Antigravity 已导出的日志会自动同步。也可以选择其他日志目录。",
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
      if (known(event.thinking_budget)) effort.append(el("div", "secondary-text", "预算 " + number(event.thinking_budget)));
      append(row, timeCell, model, effort);
      if (compact) row.append(append(el("td", "numeric"), el("div", "primary-text", `${number(event.input_tokens)} / ${number(event.output_tokens)}`), el("div", "secondary-text", "推理 " + number(event.reasoning_tokens))));
      else {
        const input = append(el("td", "numeric"), el("div", "primary-text", number(event.input_tokens)), el("div", "secondary-text", "缓存 " + number(event.cached_input_tokens)));
        append(row, input, el("td", "numeric", number(event.output_tokens)), el("td", "numeric", number(event.reasoning_tokens)));
      }
      const cost = append(el("td", "numeric"), el("div", known(event.estimate_usd) ? "primary-text" : "unknown", money(event.estimate_usd)));
      if (event.excluded_from_totals) cost.append(el("div", "secondary-text", "重复来源，未计入汇总"));
      append(row, cost, append(el("td"), statusTag(event)));
      if (!compact) row.append(append(el("td"), button("详情", () => eventDialog(event), "text-link")));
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
    $("#usage-clear-period").hidden = $("#usage-period").value === "all";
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

  function appendUsageSelections(params, keys) {
    for (const key of keys) {
      for (const value of usageSelections[key].keys()) params.append(key, value);
    }
  }

  function updateUsageFilter(key, choices) {
    const name = usageFilterNames[key], selected = usageSelections[key];
    const options = new Map(choices);
    // Keep selected values visible even if a refresh removes them from the available history.
    for (const [value, label] of selected) {
      if (options.has(value)) selected.set(value, options.get(value));
      else options.set(value, label);
    }
    const signature = JSON.stringify([...options]);
    for (const filter of $$(`.usage-filter[data-filter="${key}"]`)) {
      const list = $(".usage-filter-options", filter);
      if (renderedUsageChoices.get(filter) !== signature) {
        const focused = list.contains(document.activeElement) ? document.activeElement.value : null;
        const scroll = list.scrollTop;
        const rows = Array.from(options, ([value, label]) => {
          const input = el("input");
          input.type = "checkbox";
          input.value = value;
          return append(el("label"), input, el("span", "", label));
        });
        list.replaceChildren(...(rows.length ? rows : [el("p", "usage-filter-empty", "暂无可选" + name)]));
        renderedUsageChoices.set(filter, signature);
        if (focused !== null) {
          const next = $$("input", list).find((input) => input.value === focused);
          (next || $("summary", filter)).focus({ preventScroll: true });
        }
        list.scrollTop = scroll;
        if (filter.open) positionUsageMenu(filter);
      }
      for (const input of $$("input", list)) input.checked = selected.has(input.value);
      const summary = $("summary", filter);
      const labels = [...selected.values()];
      summary.textContent = selected.size > 1 ? `${name} · ${selected.size} 项` : labels[0] || "全部" + name;
      summary.setAttribute("aria-label", name + "，" + (selected.size === 1 ? labels[0] : summary.textContent));
      summary.title = labels.length ? labels.join("、") : (key === "model" ? "按请求、转发或返回模型筛选" : "按" + name + "筛选");
      filter.classList.toggle("has-selection", selected.size > 0);
      $(".usage-filter-reset", filter).disabled = !selected.size;
    }
  }

  function renderUsageFilters() {
    const filters = state.summary.filter_options;
    updateUsageFilter("model", (filters?.models || []).map((model) => [model, model]));
    const configured = new Map(state.providers.map((p) => [p.id, p.name]));
    const byAccountLower = new Map();
    for (const [id, rawName] of Object.entries(filters?.providers || {})) {
      const resolved = String(configured.get(id) || rawName || id || "").trim();
      if (!resolved) continue;
      const low = resolved.toLowerCase();
      if (!byAccountLower.has(low) || configured.has(id)) {
        byAccountLower.set(low, resolved);
      }
    }
    const choices = [...byAccountLower.values()].map((acct) => [acct, acct]);
    choices.sort((a, b) => a[1].localeCompare(b[1], "zh-CN"));
    updateUsageFilter("provider", choices);
    updateUsageFilter("source", ["proxy", "subagent", "codex_session", "antigravity_session"].map((s) => [s, sourceName(s)]));
    updateUsageFilter("status", [["success", "成功"], ["error", "失败"], ["incomplete", "未完成"]]);
  }

  function positionUsageMenu(filter) {
    const menu = $(".usage-filter-menu", filter);
    const rect = filter.getBoundingClientRect();
    const rightLimit = document.documentElement.clientWidth - 8;
    menu.style.left = Math.max(8 - rect.left, Math.min(0, rightLimit - rect.left - menu.offsetWidth)) + "px";
    const below = window.innerHeight - rect.bottom;
    menu.classList.toggle("above", below < menu.offsetHeight + 8 && rect.top > below);
  }

  function initUsageFilters() {
    for (const filter of $$(".usage-filter")) {
      const key = filter.dataset.filter, name = usageFilterNames[key];
      function changed() {
        renderUsageFilters();
        changeUsagePage(1);
        if (key === "model" || key === "provider") renderOverviewUsage(true);
      }
      const reset = button("清除选择", () => {
        usageSelections[key].clear();
        filter.open = false;
        $("summary", filter).focus();
        changed();
      }, "usage-filter-reset");
      reset.setAttribute("aria-label", "清除" + name + "选择");
      const list = el("div", "usage-filter-options");
      list.setAttribute("role", "group");
      list.setAttribute("aria-label", name + "（可多选）");
      list.addEventListener("change", ({ target }) => {
        if (target.checked) usageSelections[key].set(target.value, target.parentElement.textContent);
        else usageSelections[key].delete(target.value);
        changed();
      });
      filter.append(append(el("div", "usage-filter-menu"), list, reset));
      filter.addEventListener("toggle", () => { if (filter.open) positionUsageMenu(filter); });
      filter.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && filter.open) {
          filter.open = false;
          $("summary", filter).focus();
          event.preventDefault();
        }
      });
      filter.addEventListener("focusout", (event) => {
        if (event.relatedTarget && !filter.contains(event.relatedTarget)) filter.open = false;
      });
    }
    document.addEventListener("click", ({ target }) => {
      for (const filter of $$(".usage-filter[open]")) {
        if (!filter.contains(target)) filter.open = false;
      }
    });
    window.addEventListener("resize", () => $$(".usage-filter[open]").forEach(positionUsageMenu));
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
    const plot = svg("svg", { class: "trend-plot", role: "group", "aria-label": "输入与输出 Token 堆叠柱状图" });
    [0, 50, 100].forEach(y => plot.append(svg("line", { x1: 0, x2: "100%", y1: y + "%", y2: y + "%", class: "trend-gridline" })));
    const labels = svg("svg", { class: "trend-labels", "aria-hidden": "true" });
    const meta = [granularity + " · 本地时间"];
    if (trend.partial) meta.push(number(trend.partial) + " 次调用缺少完整用量，仅汇总已知值");
    if (trend.missing_time) meta.push(number(trend.missing_time) + " 次调用缺少有效时间");
    const readout = el("p", "trend-readout", meta.join(" · "));
    const step = 100 / points.length;
    const tickEvery = Math.max(1, Math.ceil((points.length - 1) / 4));
    points.forEach((p, i) => {
      const full = trend.unit === "hour" ? p.period.replace("T", " ") : p.period;
      const values = p.requests === 0 ? full + "　无调用" : full
        + "　输入 " + (p.input_reports ? number(p.input_tokens) : "未记录")
        + "　输出 " + (p.output_reports ? number(p.output_tokens) : "未记录")
        + (p.partial ? "　已知合计 " : "　合计 ") + (p.input_reports || p.output_reports ? number(p.input_tokens + p.output_tokens) : "—");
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
    appendUsageSelections(params, Object.keys(usageSelections));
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
      replace("#usage-events", events.length ? eventTable(events) : filtered ? empty("没有匹配的调用", "请调整时间范围或调用筛选条件。", clearUsageFilters, "清除全部筛选") : eventTable([]));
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

  function renderNetworkMonitor(data) {
    const states = {
      disabled: ["已关闭", "neutral"], checking: ["检测中", "purple"], online: ["互联网已连接", "good"],
      offline: ["互联网未连接", "warn"], portal: ["需要网页认证", "warn"],
      reconnecting: ["正在重拨", "purple"], unavailable: ["暂时无法重拨", "warn"],
    };
    const [label, color] = states[data.state] || ["状态未知", "neutral"];
    const badge = $("#network-monitor-state");
    badge.className = "tag " + color;
    if (badge.textContent !== label) badge.textContent = label;
    const message = $("#network-monitor-message");
    if (message.textContent !== data.message) message.textContent = data.message || "";
    $("#network-monitor-checked").textContent = date(data.last_checked_at);
    $("#network-monitor-attempt").textContent = date(data.last_attempt_at);

    const form = $("#network-monitor-form");
    const profiles = data.profiles || [];
    $("#network-monitor-profile-help").textContent = data.profiles_error || (profiles.length
      ? "自动选择本次监测中最近使用的宽带连接，或系统中唯一的宽带连接。"
      : "未找到宽带连接。请先在 Windows 网络设置中创建 PPPoE 宽带连接。");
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
      form.elements.interval_seconds.value = data.interval_seconds;
    }
    $("#network-monitor-controls").disabled = false;
  }

  async function loadNetworkMonitor() {
    if ($("#network-monitor-form").getAttribute("aria-busy") === "true") return;
    const request = ++networkMonitorRequest;
    try {
      const data = await api("/api/network-monitor", undefined, 15000);
      if (request === networkMonitorRequest) renderNetworkMonitor(data);
    } catch (error) {
      if (request !== networkMonitorRequest) return;
      const badge = $("#network-monitor-state");
      badge.className = "tag warn";
      badge.textContent = "读取失败";
      $("#network-monitor-message").textContent = error.message;
    }
  }

  function renderSettings() {
    replace("#local-info", kv([["程序版本", desktopInfo?.version || state.version], ["运行方式", desktopReady ? "独立桌面窗口" : "本地网页界面"], ["本地转发地址", state.proxy_origin], ["数据目录", state.data_dir || state.root], ["Codex App 配置目录", state.codex.home], ["Codex CLI 配置目录", state.codex_cli?.home], ["凭据存储", state.secret_storage || "Windows DPAPI（当前用户）"], ["元数据采集", "记录模型、强度、Token 和状态，不保存请求与回复正文。"]]));
    const prices = state.settings.model_prices || {};
    const official = state.official_prices || {};
    const catalog = official.models || {};
    const usage = state.summary?.by_model || {};
    const expanded = new Set($$("#price-list details[open]").map(node => node.dataset.model));
    const models = [...new Set([...Object.keys(usage), ...Object.keys(prices), ...Object.keys(catalog)])]
      .filter(id => id !== "unknown").sort((a, b) => (usage[b]?.requests || 0) - (usage[a]?.requests || 0) || a.localeCompare(b));
    const rateText = rate => `输入 ${money(rate.input, "—")} · 缓存读 ${money(rate.cached_input, "—")} · 输出 ${money(rate.output, "—")}`
      + (known(rate.write_30m) ? ` · 缓存写入 30 分钟 ${money(rate.write_30m)} / 12 小时 ${money(rate.write_12h)}` : "");
    const sourceLink = (label, url) => {
      const link = el("a", "", label);
      link.href = url; link.target = "_blank"; link.rel = "noopener noreferrer";
      return link;
    };
    replace("#price-list", models.map(model => {
      const entry = Object.hasOwn(catalog, model) && catalog[model];
      const saved = Object.hasOwn(prices, model) && prices[model];
      const custom = saved && ["input", "cached_input", "output"].some(k => known(saved[k])) ? saved : null;
      const info = append(el("div"), el("h3", "", model));
      if (custom) info.append(el("p", "", "自定义报价　" + rateText(custom)));
      if (entry) {
        const details = el("details");
        details.dataset.model = model;
        details.open = expanded.has(model);
        details.append(el("summary", "", entry.vendor + " 标准 API　" + rateText(entry.short)));
        if (entry.threshold) details.append(el("p", "", `输入超过 ${number(entry.threshold)} Token 时，${rateText(entry.long)}`));
        if (entry.next_rates) details.append(el("p", "", `自 ${entry.effective} 起，${rateText(entry.next_rates)}`));
        details.append(append(el("p"), sourceLink(entry.vendor + " 官方价目表", entry.source),
          el("span", "", "　核对日期 " + official.verified)));
        if (official.anyrouter?.[model]) details.append(append(el("p"), sourceLink("AnyRouter 默认分组", official.anyrouter_source),
          el("span", "", "　" + rateText(official.anyrouter[model]) + "（缓存单价未公开）")));
        info.append(details);
      } else if (!custom) {
        info.append(el("p", "", "该模型 ID 尚无可核对的公开单价。"));
      }
      return append(el("div", "backup-row"), info, button(custom ? "编辑" : "自定义",
        () => priceDialog(model, custom || {}), "button"));
    }));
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
    $("#usage-sync-status").textContent = parts.join(" · ");
    $("#usage-sync-button").disabled = running;
  }

  function render() {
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
    ["workspace_read", "工作区只读（可查看工作区文件）"],
    ["workspace_write", "工作区修改（直接修改所选目录的真实文件）"],
    ["full_access", "完全访问（可在工作区外读写文件和执行命令，无需逐项审批）"],
  ];
  const saWorkspaceHelp = "写入会直接更改所选目录中的文件。选择正式仓库就会修改该仓库。系统不会复制整个工作区，取消或失败也不会自动回滚。";
  const saWritingModeOptions = [
    ["serial", "串行逐章精写（推荐：单写作节点即可稳跑，上下文前后承接最严密）"],
    ["parallel", "骨架先行 + 多站并发撰稿（需多个写作节点，多账号并行加速）"],
    ["single_pass", "整稿单次连贯撰稿（适合短篇草稿、单节补写或审稿定向改写）"],
  ];
  const saWritingModeShortLabels = {
    serial: "串行撰稿",
    parallel: "并发撰稿",
    single_pass: "整稿连贯",
  };
  const saPipelineStatusMeta = {
    pending: ["等待启动", "neutral"],
    running: ["正在运行", "purple"],
    waiting_confirm: ["待人工确认（检查点）", "warn"],
    awaiting_agent: ["等待主 Agent 派工", "warn"],
    cancelling: ["正在中止", "warn"],
    completed: ["全部完成", "good"],
    completed_with_warnings: ["已完成（含门禁提示）", "warn"],
    failed: ["阶段失败（可断点重跑）", "bad"],
    cancelled: ["已中止（可断点续跑）", "neutral"],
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
      if (hasActive) renderSubagentRoster();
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
    subagentsState.domainPolicies = arr(data.domain_policies);
    subagentsState.availableSkills = arr(data.available_skills);
    subagentsState.runs = arr(data.runs);
    subagentsState.counts = data.counts || {};
    subagentsState.settings = data.settings || subagentsState.settings;
    subagentsState.mcp = data.mcp || state.subagent_mcp || null;
    if (data.research_pipelines) {
      subagentsState.researchPipelines = data.research_pipelines;
      const pList = arr(data.research_pipelines.pipelines);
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
      return;
    }
    if (msg.type === "step_added" && msg.data?.run_id && msg.data.run_id === subagentsState.selectedRunId) {
      loadSubagentDetail(msg.data.run_id, true).catch(() => {});
      return;
    }
    if (msg.type === "pipeline_updated" && msg.data?.id) {
      const rp = subagentsState.researchPipelines || { modules: [], templates: [], pipelines: [], pool_summary: {} };
      const list = arr(rp.pipelines);
      const idx = list.findIndex((p) => p.id === msg.data.id);
      if (idx >= 0) list[idx] = msg.data;
      else list.unshift(msg.data);
      rp.pipelines = list;
      if (!subagentsState.selectedPipelineId) subagentsState.selectedPipelineId = msg.data.id;
      renderResearchPipelines();
      renderSubagentLiveStatus();
      return;
    }
    if (msg.type === "pipeline_deleted" && msg.data?.pipeline_id) {
      const rp = subagentsState.researchPipelines;
      if (rp) {
        rp.pipelines = arr(rp.pipelines).filter((p) => p.id !== msg.data.pipeline_id);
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
    const pipes = arr(subagentsState.researchPipelines?.pipelines);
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
    const agyCount = subagentsState.runs.filter((r) => r.client_source === "antigravity" && saActiveStatuses.has(r.status)).length;
    const codexCount = subagentsState.runs.filter((r) => r.client_source === "codex" && saActiveStatuses.has(r.status)).length;
    const devinCount = subagentsState.runs.filter((r) => r.client_source === "devin" && saActiveStatuses.has(r.status)).length;
    const codexConnected = mcp.codex?.state === "connected" || mcp.codex_cli?.state === "connected";
    const orchRows = [
      { name: "Codex", logo: "/codex.png", vendor: "openai", glyph: "◎", active: codexCount, connected: codexConnected, sub: codexCount ? `正在调度 ${codexCount} 个子任务` : (codexConnected ? "已接入 MCP · 空闲" : "未接入 MCP") },
      { name: "Devin", logo: "/devin.svg", vendor: "devin", glyph: "⬡", active: devinCount, connected: mcp.devin?.state === "connected", sub: devinCount ? `正在调度 ${devinCount} 个子任务` : (mcp.devin?.state === "connected" ? "已接入 MCP · 空闲" : "未接入 MCP") },
      { name: "Antigravity", logo: "/antigravity.svg", vendor: "gemini", glyph: "✦", active: agyCount, connected: mcp.antigravity?.state === "connected", sub: agyCount ? `正在调度 ${agyCount} 个子任务` : (mcp.antigravity?.state === "connected" ? "已接入 MCP · 空闲" : "未接入 MCP") },
    ];
    replace("#sa-roster-orchestrators", orchRows.map((o) => {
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
      replace("#sa-roster-tree", append(
        el("div", "sa-roster-empty"),
        el("strong", "", "当前还没有 Subagent 成员运行"),
        el("p", "", "先在「节点池」勾选可用节点，再通过 Antigravity / Codex MCP 派单或点击右上角手动派发测试任务。"),
      ));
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
      nodes.push(el("div", "sa-idle-banner", "当前无运行中成员 · 历史记录已收起在下方"));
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
        "选择左侧成员查看运行详情",
        enabledCount
          ? `当前已有 ${enabledCount} 个节点就绪。点击任意成员可查看推理步骤、工具读取记录与最终输出，或直接派发新任务。`
          : "请先在「节点池」勾选允许调用的 App 或服务商，再开始派发任务。",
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
      actions.append(retryBtn, editBtn, delBtn);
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
        el("strong", "", "输出隔离与审计摘要（已同步给主 Agent）"),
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
        card.append(el("div", "sa-iso-meta", "纯原生 Prompt 直通（未注入协议标签），已向主 Agent 返回精简摘录并归档原文："));
        card.append(el("p", "sa-iso-summary", iso.native_excerpt));
      } else if (iso.unstructured_notice) {
        card.append(notice("模型未输出 <DELIVERY_SUMMARY_JSON>，原始回复已隔离存盘，未透传给主 Agent。", "warning"));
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

    parts.push(el("h4", "sa-section-title", "执行时间线（最新在上）"));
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
          el("summary", "", "查看隔离原文（供人工审查，已从主 Agent MCP 返回中剥离）"),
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
    const hidden = subagentsState.hiddenPool;
    const restrictedCount = arr(subagentsState.domainPolicies).filter((d) => d.restricted).length;
    const domainBadge = $("#sa-domain-policy-badge");
    if (domainBadge) domainBadge.textContent = restrictedCount ? `(${restrictedCount})` : "";
    $("#sa-pool-count").textContent = `${pool.filter((n) => n.enabled).length} / ${pool.length} 已启用` + (hidden.length ? ` · 已移出 ${hidden.length} 个` : "");
    if (!pool.length) {
      replace("#sa-pool-list", hidden.length
        ? empty("当前调度池为空", `已有 ${hidden.length} 个供应商被移出本页调度池（原 Codex / Antigravity 供应商仍正常保留）。你可以在下方展开恢复，或添加独立公益站节点。`, () => subagentEndpointDialog(), "添加公益站节点")
        : empty("暂无可用的公益站或服务商链接", "你可以先在 Codex / Antigravity 中添加服务商，或直接在此添加独立公益站节点。", () => subagentEndpointDialog(), "添加公益站节点"));
    } else {
      replace("#sa-pool-list", pool.map((node) => {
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
          el("span", "", `并发 ${node.active_runs}/${node.max_concurrency}${node.queued_runs ? `（排队 ${node.queued_runs}）` : ""} · 优先级 ${node.priority} · 上限：${permText}${reserveText}${domainRuleText}${tagsText}`),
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
      }));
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
    details.append(el("summary", "", `已从调度池移出的供应商（${hidden.length}）— 仅在本页隐藏，Codex / Antigravity 供应商配置不受影响`));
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
    const clients = [
      { key: "codex", title: "Codex App", subtitle: "写入 ~/.codex/config.toml", logo: "/codex.png", info: mcp.codex || {} },
      { key: "codex_cli", title: "Codex CLI", subtitle: "写入 ~/.codex-cli/config.toml", logo: "/codex.png", info: mcp.codex_cli || {} },
      { key: "devin", title: "Devin", subtitle: "写入 %APPDATA%\\devin\\mcp_config.json", logo: "/devin.svg", info: mcp.devin || {} },
      { key: "antigravity", title: "Antigravity", subtitle: "写入 ~/.gemini/config/mcp_config.json", logo: "/antigravity.svg", info: mcp.antigravity || {} },
    ];
    replace("#sa-mcp-clients", clients.map((item) => {
      const stateMap = {
        connected: ["已接入", "good"],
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
      const head = append(el("div", "client-card-head"), logo, append(el("div"), el("h2", "", item.title), el("p", "", item.subtitle)), tag(label, kind));
      const info = append(
        el("div", "client-info"),
        append(el("div"), el("small", "", "配置文件路径"), el("strong", "", display(item.info.path, "默认目录"))),
        append(el("div"), el("small", "", "本地 MCP 地址"), el("strong", "", display(mcp.masked_url, "本地 127.0.0.1"))),
      );
      if (isCodex && item.info.configured) {
        const timeoutText = item.info.timeout_ready
          ? `${item.info.tool_timeout_sec} 秒（支持长时间等待）`
          : `${item.info.tool_timeout_sec ? item.info.tool_timeout_sec + " 秒" : "默认 60 秒"}（易提前断连，请点「重新写入」升级至 3600 秒）`;
        info.append(append(el("div"), el("small", "", "工具静默等待上限"), el("strong", "", timeoutText)));
      }
      if (item.key === "devin" && item.info.configured) {
        const permText = item.info.auto_approved
          ? "已自动放行 mcp__agent-switch-subagents__*（免审批直通，底层走原生 Codex/Gemini CLI）"
          : "点击「重新写入」可同步写入免审批权限规则";
        info.append(append(el("div"), el("small", "", "权限与反风控链路"), el("strong", "", permText)));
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
      const foot = append(el("div", "client-card-foot"), el("span", "", "写入前自动加密备份原配置"), actions);
      return append(card, head, info, foot);
    }));

    const guide = $("#sa-mcp-guide");
    const toolTags = [
      "subagent_list_pool", "subagent_spawn", "subagent_spawn_batch", "subagent_status", "subagent_wait", "subagent_cancel",
      "pipeline_list", "pipeline_save_template", "pipeline_run", "pipeline_status", "pipeline_resume", "pipeline_cancel",
    ];
    guide.replaceChildren(
      el("h3", "", "在 Codex / Devin / Antigravity 中如何调度子任务与科研流水线"),
      el("p", "", "与主 Agent 确定方向后，使用 pipeline_list 选择方法论文模板，再用 pipeline_run 启动。用 subagent_list_pool 查询节点 ID，通过 node_order 设置优先顺序，通过步骤的 node_models 为各节点指定模型。"),
      el("p", "", "接手已有论文时，在 pipeline_run 中设置 start_mode 为 existing，manuscript_filename 填写主稿相对路径。takeover_scopes 可单选 auto，或组合 text、figures、experiments 和 review。"),
      append(el("div", "sa-mcp-tools"), ...toolTags.map((t) => tag(t, t.startsWith("pipeline_") ? "good" : "purple"))),
      el("p", "", "主 Agent 使用 wait=true 静默等待。收到 awaiting_agent 后，主 Agent 核对结果，带上 pipeline_id、handoff_id 和后续要求调用 pipeline_resume。等待超时时可用 pipeline_status 继续等待。请保持客户端与 Agent Switch 连接，断开的会话需要重新接入。"),
    );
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
    const enabledRow = append(el("label", "field-inline full-width"), Object.assign(el("input"), { type: "checkbox", name: "enabled", checked: node.enabled }), el("span", "", "允许将此链接作为 Subagent 调用"));
    const apiOptions = saApiModeOptions(node.protocol);
    if (node.unavailable_reason) {
      $("input", enabledRow).disabled = true;
      enabledRow.append(el("small", "warning-inline", node.unavailable_reason));
    }

    const priorityBox = el("div", "sa-priority-box full-width");
    const priorityHead = el("div", "sa-priority-head");
    priorityHead.append(el("strong", "", `模型优先顺序（共 ${modelOrder.length} 个）`));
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
    const syncNote = el(
      "small",
      "field-help",
      node.source_kind === "provider"
        ? "候选模型与所属 Codex / Antigravity 服务商实时同步（新增或移除模型请在服务商处操作）。调度时仅使用排在 #1 的首选模型；若该模型失败则立即停止本站并切往下一合规公益站（不在同站切换其他模型重试）。可通过「置顶」随时更换当前主力模型。"
        : "调度时仅使用排在 #1 的首选模型；若该模型失败则立即停止本站并切往下一合规公益站。可通过「置顶」随时更换主力模型，增删模型请在节点「编辑」中操作。",
    );
    priorityBox.append(priorityHead, priorityList, syncNote);

    const dp = node.domain_policy || { domain: node.domain || "", restricted: false, summary: "无特殊限制", rules_text: "" };
    const domainBox = el("div", "sa-priority-box full-width");
    const domainHead = append(
      el("div", "sa-priority-head"),
      append(
        el("div", "sa-domain-title"),
        el("strong", "", "所属域名限制策略"),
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
    domainBox.append(el("small", "field-help", "同一域名下的所有账号共享一套限制策略。主 Agent 派发前会先过滤不适用域名，再按站点优先级调度。"));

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
      isApp ? null : field(node.protocol === "openai" ? "OpenAI 接口模式" : "接口模式", "api_mode", { value: node.api_mode || apiOptions[0][0], options: apiOptions, full: true, help: node.protocol === "openai" ? "Exec 在后台运行。可见终端自动带入任务，两种模式均可在成员监控查看进度和结果。" : undefined }),
      field("最高允许权限（免审批直通）", "max_permission_mode", { value: node.permission_review_required ? "" : node.max_permission_mode, options: saPermOptions, required: true, full: true, help: node.permission_review_required ? "旧权限已停用。请选择新的权限，并勾选允许调用以重新启用节点。" : "该权限是此节点可接受的任务权限上限。" }),
      field("思考强度（可选）", "effort", { value: isApp ? node.effort_override || "" : node.effort, options: effortOptions, placeholder: "例如 low / medium / high", help: isApp ? "仅影响之后派发的子任务。可选档位取决于模型。" : "留空则使用节点默认强度。" }),
      field("用途标签（逗号分隔）", "tags", { value: arr(node.tags).join(", "), placeholder: "例如 coding, review, fast" }),
      field("单站最大并发", "max_concurrency", { type: "number", min: 1, max: 16, step: 1, value: node.max_concurrency, required: true, help: "超出上限的任务将进入并发队列排队（1-16）。" }),
      field("路由优先级", "priority", { type: "number", min: 1, max: 999, step: 1, value: node.priority, required: true, help: "数字越小越优先被自动路由选中（1-999）；相同优先级会按负载自动均衡。" }),
      field("429/5xx 熔断冷却（秒）", "cooldown_seconds", { type: "number", min: 5, max: 600, step: 1, value: node.cooldown_seconds, required: true, help: "遇限流或上游故障时暂停自动分配的时长（5-600）。" }),
      isApp ? null : field("保底保留额度（USD，可选）", "reserve_quota_usd", { type: "number", min: 0, max: 100000, step: "0.01", value: node.reserve_quota_usd ?? 0, help: (known(node.known_balance_usd) ? `当前已知余额 $${node.known_balance_usd}。` : "结合签到页查得的账号余额生效。") + "当已知余额 ≤ 保底线时自动停接后台流水线与自动路由（0 表示不限）。" }),
    );
    append(form, grid, footer);
    openModal("配置 Subagent 策略 · " + node.name, "设置该节点的模型优先顺序、并发与权限上限；保存策略不会发起任何上游请求。", form);
  }

  function subagentSettingsDialog() {
    const cfg = subagentsState.settings || { retention_max_runs: 100, retention_days: 7, notify_on_complete: true, default_permission_mode: "workspace_write", output_isolation: true, output_isolation_mode: "all" };
    const currentIsoMode = cfg.output_isolation_mode || (cfg.output_isolation === false ? "off" : "all");
    const isoModeOptions = [
      ["all", "全部任务默认启用摘要隔离（勾选「原生直通」的域名自动免除协议尾缀）"],
      ["coding_only", "仅「编程与代码工程」启用摘要契约（检索/写作/画图直接返回结论正文）"],
      ["off", "默认关闭输出隔离契约（直接返回子代理原文）"],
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
      el("span", "", "整批子任务全部完成后弹出 Windows 桌面通知（托盘运行期间生效）"),
    );
    const grid = append(
      el("div", "form-grid"),
      field("默认派发权限", "default_permission_mode", { value: cfg.default_permission_mode || "workspace_write", options: saPermOptions, full: true, help: "当调用方未指定 permission_mode 时的默认值（仍受所选节点最高权限约束）。" }),
      field("默认输出隔离策略", "output_isolation_mode", { value: currentIsoMode, options: isoModeOptions, full: true, help: "控制主 Agent 收到的回复内容，不隔离工作区文件。可在「域名限制策略」中单独开启原生 Prompt 直通。" }),
      field("自动保留最近条数", "retention_max_runs", { type: "number", min: 0, max: 2000, step: 1, value: cfg.retention_max_runs ?? 100, required: true, help: "仅针对已结束任务；0 表示不限制条数（0-2000）。" }),
      field("自动清理过期天数", "retention_days", { type: "number", min: 0, max: 365, step: 1, value: cfg.retention_days ?? 7, required: true, help: "超过该天数的已结束记录自动清理；0 表示不按天清理（0-365）。" }),
      notifyRow,
    );
    append(form, grid, footer);
    openModal("Subagent 全局调度设置", "控制默认免审批权限、灵活输出隔离策略、历史记录自动清理与完成通知。", form);
  }

  function subagentDomainPoliciesDialog() {
    const policies = arr(subagentsState.domainPolicies);
    const wrap = el("div", "sa-domain-modal");
    const toolbar = append(
      el("div", "sa-domain-toolbar"),
      el("p", "", "按域名统一设置任务准入限制（同域名多账号自动继承）。主 Agent 派发前会先匹配适合该任务的站点，再按站点优先级派发；自动切站同样遵守此限制。"),
      button("＋ 按域名添加策略", () => subagentEditDomainPolicyDialog(null, true), "button compact"),
    );
    const list = el("div", "sa-domain-list");
    if (!policies.length) {
      list.append(empty("暂无可配置的公益站域名", "请先添加服务商或独立公益站节点，或点击右上角手动输入域名配置策略。", () => subagentEditDomainPolicyDialog(null, true), "手动添加域名策略"));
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
          : "当前调度池暂无该域名节点（策略已保留，后续添加同域名节点将自动生效）";
        card.append(head, el("div", "sa-domain-nodes", nodeText));
        if (item.rules_text) {
          card.append(el("div", "sa-domain-rules-preview", item.rules_text));
        }
        list.append(card);
      }
    }
    const footer = append(el("div", "form-footer"), button("关闭", closeModal, "button primary"));
    append(wrap, toolbar, list, footer);
    openModal("公益站域名限制策略", "防止主 Agent 或自动切站将不适用的任务误发给有特定规则的公益站。", wrap);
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
      placeholder: "例如 agentrouter.org 或 api666.xyz（支持粘贴完整 URL 自动提取域名）",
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
      append(el("div", "sa-cat-head"), el("strong", "", "允许接收的任务分类（本地硬拦截）"), presetBtns),
      catGrid,
      el("small", "field-help", "未勾选的任务分类在自动选站、手动点名及故障跨站切换（Failover）时均会自动跳过该域名。"),
    );

    const reqWsRow = append(
      el("label", "field-inline full-width"),
      Object.assign(el("input"), { type: "checkbox", name: "require_workspace", checked: Boolean(policyItem?.require_workspace) }),
      el("span", "", "要求必须绑定本地工作区目录（workspace_dir）— 拦截无项目上下文的纯聊天问答调用"),
    );
    const noContractRow = append(
      el("label", "field-inline full-width"),
      Object.assign(el("input"), { type: "checkbox", name: "disable_output_contract", checked: Boolean(policyItem?.disable_output_contract) }),
      el("span", "", "禁用输出隔离协议注入（纯原生 Prompt 直通）— 不向该站发送 <DELIVERY_SUMMARY_JSON> 尾缀防巡检识别，本地仍归档原文并回传精简摘录"),
    );
    const noSkillsRow = append(
      el("label", "field-inline full-width"),
      Object.assign(el("input"), { type: "checkbox", name: "disallow_skills", checked: Boolean(policyItem?.disallow_skills) }),
      el("span", "", "禁止向该域名挂载外部 Skill — 携带 skills 的任务自动跳过该域名，仅路由至不限制的站点"),
    );

    const grid = append(
      el("div", "form-grid"),
      domainField,
      catBox,
      reqWsRow,
      noContractRow,
      noSkillsRow,
      field("站点详细限制说明（同步给主 Agent 派单前审阅，可选）", "rules_text", {
        type: "textarea",
        value: policyItem?.rules_text || "",
        placeholder: "例如：\n- AgentRouter：不喜欢非编程用户和非支持 Agent 的调用；\n- api666：粘贴该站列出的具体禁用场景说明。\n主 Agent 调取 MCP 工具时会直接看到这段规则，若当前任务触发禁忌会自动将此域名加入 exclude_domains。",
        full: true,
        help: "支持自由填写最多 2000 字。修改保存后对后续 MCP 调用立即生效。",
      }),
      field("本地禁用关键词硬拦截（可选，逗号或换行分隔）", "blocked_keywords", {
        value: arr(policyItem?.blocked_keywords).join(", "),
        placeholder: "可选，例如：翻译全文, 角色扮演（任务标题或 Prompt 命中时直接跳过该域名）",
        full: true,
      }),
    );
    append(form, grid, footer);
    openModal(
      policyItem?.domain ? `编辑域名限制策略 · ${policyItem.domain}` : "新增公益站域名限制策略",
      "先由主 Agent 结合站规筛选适合该任务的站点，再由 Agent Switch 在合规站点内按优先级调度。",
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
    append(form, grid, notice("独立节点仅用于 Subagent 池，不会修改 Codex 或 Antigravity 的主力服务商配置。密钥使用 Windows DPAPI 加密保存。"), footer);
    openModal(node ? "编辑独立公益站节点" : "添加独立公益站节点", "Codex 可见终端会自动带入任务。所有模式的进度和结果均可在成员监控中查看。", form);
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
    append(form, kv([["节点名称", node.name], ["API 地址", node.base_url], ["默认模型", node.model]]), el("p", "", "将移除该独立节点及其本地加密保存的 API 密钥。"), footer);
    openModal("删除独立公益站节点", "确认删除该节点？", form);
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
      ["", "自动路由（先筛符合限制策略的站点，再按优先级选择）"],
      ...enabled.map((n) => [n.node_id, `${n.name} · ${appModelLabel(n.model)} (${saPermLabels[n.max_permission_mode] || n.max_permission_mode}${n.domain_policy?.restricted ? " · " + n.domain_policy.summary : ""})`]),
    ];
    const categoryField = field("任务分类", "task_category", { value: defaultCategory, options: saTaskCategoryOptions, required: true, full: true, help: "用于自动跳过不允许该类任务的公益站域名。" });
    const nodeField = field("目标节点", "node_id", { value: stalePrefillNode ? "__invalid__" : (prefill.node_id || ""), options: nodeOptions, full: true });
    const excludeDomainsField = field("排除公益站域名（可选，逗号分隔）", "exclude_domains", { value: prefill.exclude_domains || "", placeholder: "例如 api666.xyz", full: true });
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
        append(el("div", "sa-cat-head"), el("strong", "", "按需挂载本机原生 Skill（可选，默认不挂最省 Token）")),
        skGrid,
        el("small", "field-help", "以官方 CLI 原生 skills/ 目录方式挂载进独立隔离目录，不拼接任何自定义系统提示词。"),
      );
    }
    const permField = field("工具权限（免审批直通）", "permission_mode", { value: defaultPerm, options: saPermOptions, required: true, full: true });
    const wsField = field("工作目录（工作区修改必填，完全访问可选）", "workspace_dir", { value: prefill.workspace_dir || "", placeholder: "例如 D:\\projects\\demo", full: true, help: saWorkspaceHelp });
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
      const hasWs = Boolean($("input", wsField).value.trim()) || mode === "workspace_write";
      const exDomains = $("input", excludeDomainsField).value.split(/[,，;；\s]+/).map((s) => s.trim().toLowerCase()).filter(Boolean);
      const hasSkills = [...skillChecks.values()].some((cb) => cb.checked);
      $("input", wsField).required = mode === "workspace_write";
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
      compatHint.replaceChildren(blockReason ? notice(blockReason, "warning") : "");
      submitBtn.disabled = Boolean(blockReason);
    };
    $("select", permField).addEventListener("change", syncPermAndNode);
    $("select", nodeField).addEventListener("change", syncPermAndNode);
    $("select", categoryField).addEventListener("change", syncPermAndNode);
    $("input", wsField).addEventListener("input", syncPermAndNode);
    $("input", excludeDomainsField).addEventListener("input", syncPermAndNode);
    for (const cb of skillChecks.values()) cb.addEventListener("change", syncPermAndNode);
    syncPermAndNode();
    const isoDefault = prefill.output_isolation !== undefined ? Boolean(prefill.output_isolation) : (subagentsState.settings?.output_isolation !== false);
    const isoDetails = el("details", "sa-dispatch-iso full-width");
    if (prefill.baseline_assumptions || prefill.allowed_paths || prefill.verification_commands) isoDetails.open = true;
    isoDetails.append(
      el("summary", "", `输出隔离与审计契约（${isoDefault ? "默认开启" : "默认关闭"}）— 可选填写基线假设、允许目录与验证命令`),
      append(
        el("div", "form-grid"),
        append(
          el("label", "field-inline full-width"),
          Object.assign(el("input"), { type: "checkbox", name: "output_isolation", checked: isoDefault }),
          el("span", "", "本地保存原始回复，只向主 Agent 返回摘要。工作区文件不隔离。"),
        ),
        field("基线假设与约束（每行一条，可选）", "baseline_assumptions", { type: "textarea", value: prefill.baseline_assumptions || "", placeholder: "例如：保持公开接口签名不变", full: true }),
        field("预期改动路径（每行一条，可选）", "allowed_paths", { type: "textarea", value: prefill.allowed_paths || "", placeholder: "例如：agent_switch/\ntests/", full: true, help: "用于核对指定工作目录中的 Git 变更。" }),
        field("本地验证命令（每行一条，可选）", "verification_commands", { type: "textarea", value: prefill.verification_commands || "", placeholder: "例如：python -m unittest discover -s tests", full: true, help: "任务权限和节点权限上限均为「完全访问」时才可使用。命令由当前 Windows 用户执行。" }),
      ),
    );
    const grid = append(
      el("div", "form-grid"),
      field("任务标题", "title", { value: prefill.title || "", placeholder: "例如 审查 proxy.py 异常处理" }),
      field("成员角色", "role", { value: prefill.role || "Researcher", placeholder: "Researcher / Reviewer / Analyst" }),
      categoryField,
      nodeField,
      excludeDomainsField,
      skillsBox,
      field("模型覆盖（可选）", "model", { value: prefill.model || "", placeholder: "留空使用节点默认模型" }),
      field("思考强度（可选）", "effort", { value: prefill.effort || "", placeholder: "留空使用节点默认" }),
      permField,
      compatHint,
      wsField,
      field("任务提示词（Prompt）", "prompt", { type: "textarea", value: prefill.prompt || "", placeholder: "写明需要该 Subagent 完成的具体任务和输出格式…", required: true, full: true }),
      isoDetails,
    );
    append(form, grid, footer);
    openModal("手动派发 Subagent 任务", "任务将在后台异步运行，并在「成员监控」树中实时更新状态。", form);
  }

  /* --- Research pipelines --- */

  function pipelineNodeNames(order, models = {}) {
    return arr(order).map((id) => {
      const name = subagentsState.pool.find((n) => n.node_id === id)?.name || id;
      return Object.hasOwn(models, id) ? `${name} · ${models[id]}` : name;
    }).join(" → ");
  }

  function pipelineModelPicker(node, models, onChange) {
    const { node_id: id, name } = node;
    const current = Object.hasOwn(models, id) ? models[id] : "";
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
    input.addEventListener(isApp ? "input" : "change", () => {
      const model = input.value.trim();
      if (model) models[id] = model;
      else delete models[id];
      onChange();
    });
    return input;
  }

  function pipelineNodePicker(order, { title = "流水线节点", parentOrder, models, editing = false, requiresCommands = false, exclusive = false, onChange } = {}) {
    const box = el("details", "sa-pipe-nodes full-width");
    const summary = el("summary");
    const list = el("div", "sa-priority-list");
    box.append(summary, el("p", "", exclusive
      ? "可在工作区外读写文件和执行命令，无需逐项审批。此节点不可用时不会改派。"
      : parentOrder
      ? "默认继承流水线设置。勾选后仅使用所选节点，可逐个指定模型。排在前面的节点优先。"
      : "不勾选时自动调度。勾选后仅使用所选节点，按顺序优先分配，仍须满足权限和站点限制。"), list);
    box.open = !parentOrder;

    function render() {
      const nodes = new Map(subagentsState.pool.map((n) => [n.node_id, n]));
      const choices = parentOrder?.length ? parentOrder : [...nodes.keys()];
      const invalid = parentOrder?.length && order.some((id) => !parentOrder.includes(id));
      const inactive = order.some((id) => !nodes.get(id)?.enabled || nodes.get(id)?.unavailable_reason);
      const fallback = parentOrder ? "继承流水线" : "自动调度";
      const route = el("span", "", pipelineNodeNames(order, models) || fallback);
      summary.replaceChildren(el("strong", "", title), route);
      if (exclusive) summary.append(tag("仅此节点", "warn"));
      if (invalid || inactive) summary.append(tag(invalid ? "请核对范围" : "含未启用或不可用节点", "warn"));
      if (!box.open) return;
      const ids = exclusive ? order : [...new Set([...order, ...choices])];
      list.replaceChildren(...ids.map((id) => {
        const node = nodes.get(id);
        const name = node?.name || id;
        const idx = order.indexOf(id);
        const selected = idx !== -1;
        const noCommands = requiresCommands && node?.api_mode === "antigravity_app";
        const reason = !node ? "已移出节点池" : !choices.includes(id) ? "未在流水线中勾选" : noCommands ? "工作区模式禁用终端"
          : node.unavailable_reason || (!node.enabled ? "未启用" : "");
        const cb = Object.assign(el("input"), {
          type: "checkbox", checked: selected,
          disabled: exclusive || (!selected && (!node || noCommands || !!node.unavailable_reason || (!editing && !node.enabled))),
        });
        cb.setAttribute("aria-label", name);
        cb.addEventListener("change", () => {
          if (cb.checked) order.push(id);
          else {
            order.splice(idx, 1);
            if (models) delete models[id];
          }
          render();
          onChange?.();
        });
        const cap = saPermLabels[node?.max_permission_mode];
        const info = [appModelLabel(node?.model), node?.domain, cap && "权限上限为" + cap, reason].filter(Boolean).join(" · ");
        const row = append(el("div", "sa-priority-item" + (selected ? " is-selected" : "")),
          append(el("label"), cb, selected ? tag(String(idx + 1), "purple") : null,
            append(el("span"), el("strong", "", name), el("small", reason ? "warning-inline" : "", info))));
        if (selected) {
          if (node && models) row.append(pipelineModelPicker(node, models, () => {
            route.textContent = pipelineNodeNames(order, models);
            onChange?.();
          }));
          if (exclusive) return row;
          const actions = el("div", "sa-priority-actions");
          for (const offset of [-1, 1]) {
            const next = idx + offset;
            const move = button(offset < 0 ? "↑" : "↓", () => {
              [order[idx], order[next]] = [order[next], order[idx]];
              render();
              onChange?.();
            }, "button compact");
            move.disabled = next < 0 || next >= order.length;
            move.setAttribute("aria-label", (offset < 0 ? "上移 " : "下移 ") + name);
            actions.append(move);
          }
          row.append(actions);
        }
        return row;
      }));
      if (!ids.length) list.append(el("small", "muted", "请先在节点池中添加节点。"));
    }
    box.addEventListener("toggle", render);
    render();
    return box;
  }

  const agyAppId = "app:antigravity";

  function agyAccessIssue(order) {
    const node = subagentsState.pool.find((n) => n.node_id === agyAppId && n.api_mode === "antigravity_app");
    if (!node || node.unavailable_reason) return node?.unavailable_reason || "节点池中没有 Antigravity App。";
    if (!node.enabled) return "请先在节点池启用 Antigravity App。";
    if (node.max_permission_mode !== "full_access") return "如需单独执行，请先在「节点池 → Antigravity App → 策略」将最高允许权限设为完全访问。";
    if (order.length && !order.includes(agyAppId)) return "请先在「流水线节点」中勾选 Antigravity App。";
    return "";
  }

  function validatePipelineNodes(order, stages, { launching = false, method = false, intake } = {}) {
    const available = new Set(subagentsState.pool.filter((n) => n.enabled && !n.unavailable_reason).map((n) => n.node_id));
    function check(ids, label) {
      if (launching && ids.length && !ids.some((id) => available.has(id))) {
        throw new Error(`${label}所选节点均不可用，请调整选择或先到节点池启用。`);
      }
    }
    check(order, "流水线");
    stages.forEach((stage, idx) => {
      const experiment = [1, 2].includes(idx) && experimentPolicy(intake);
      if (experiment === "skip") return;
      for (const step of arr(stage.steps)) {
        const ids = arr(step.node_order);
        const label = `阶段 ${idx + 1}「${intake ? takeoverStages[idx] : step.title || step.module_id}」`;
        if (method && step.permission_mode === "full_access") {
          if (ids.length !== 1 || ids[0] !== agyAppId) throw new Error(`${label}完全访问仅允许 Antigravity App 单独执行。`);
          const issue = agyAccessIssue(order);
          if (issue && launching && experiment !== "optional") throw new Error(label + issue);
        }
        if (order.length && ids.some((id) => !order.includes(id))) {
          throw new Error(`${label}包含流水线未勾选的节点，请调整选择。`);
        }
        if (experiment === "optional") continue;
        for (const [id, model] of Object.entries(step.node_models || {})) {
          const node = subagentsState.pool.find((n) => n.node_id === id);
          if (!ids.includes(id)) throw new Error(`${label}的模型指定了未勾选的节点。`);
          if (node && node.source_kind !== "app" && !(arr(node.available_models).length ? node.available_models : [node.model]).includes(model)) {
            throw new Error(`${label}的节点「${node.name}」已无模型 ${model}，请重新选择。`);
          }
        }
        check(ids, label);
      }
    });
  }

  function pipelineWritingMode(stages, defaultMode = "serial") {
    const modes = new Set(arr(stages).flatMap((st) => arr(st.steps))
      .filter((step) => step.module_id === "section_writer").map((step) => step.writing_mode || defaultMode));
    return modes.size > 1 ? "by_step" : [...modes][0] || defaultMode;
  }

  function isMethodPaper(config) {
    return config?.workflow === "method_paper";
  }

  const takeoverScopes = { auto: "智能接手", text: "文字精修", figures: "图片提升", experiments: "实验增强", review: "审稿返修" };
  const takeoverStages = ["现稿评估", "补充实验", "实验核验", "原稿提升", "独立审稿", "分析意见与返修", "核验与定稿"];

  function experimentPolicy(scopes) {
    if (!scopes) return "required";
    if (scopes.includes("auto")) return "optional";
    return scopes.includes("experiments") ? "required" : "skip";
  }

  function methodSettings(tpl) {
    const rounds = { type: "number", min: 1, max: 100, step: 1, required: true };
    const git = Object.assign(el("input"), { type: "checkbox", name: "git_commit", checked: tpl.git_commit !== false });
    return append(el("div", "sa-method-settings full-width"),
      append(el("div", "sa-method-limits"),
        field("实验轮数上限", "max_experiment_rounds", { ...rounds, value: tpl.max_experiment_rounds ?? 5 }),
        field("审稿轮数上限", "max_review_rounds", { ...rounds, value: tpl.max_review_rounds ?? 3 }),
        field("实验检查间隔（分钟）", "monitor_minutes", { ...rounds, max: 1440, value: tpl.monitor_minutes ?? 30 })),
      el("p", "sa-new-paper-rule", "验证集综合排名第一（含并列）后撰稿。审稿返修可补实验，达到轮数上限仍未通过时停止。"),
      append(el("label", "sa-method-commit"), git, document.createTextNode("自动在本地提交本任务的代码和文稿更改")),
      el("p", "", "开启后请填写论文仓库根目录。代码可放在同一仓库，或另填代码仓库根目录。只提交本任务申报的源码和文本，不推送到 GitHub。关闭后文件改动仍会保留。"));
  }

  function methodSettingsData(v) {
    return {
      workflow: "method_paper",
      max_experiment_rounds: v.max_experiment_rounds ? Number(v.max_experiment_rounds) : undefined,
      max_review_rounds: Number(v.max_review_rounds),
      monitor_minutes: v.monitor_minutes ? Number(v.monitor_minutes) : undefined,
      git_commit: v.git_commit === "on",
    };
  }

  function methodAccessNotice(stages, editing = false, intake) {
    const nums = stages.flatMap((st, i) => st.steps?.[0]?.permission_mode === "full_access"
      && (i !== 1 || experimentPolicy(intake) !== "skip") ? [i + 1] : []);
    const alert = el("div", "sa-method-access full-width");
    alert.hidden = !nums.length;
    if (nums.length) {
      const condition = intake ? "如需运行，" : "";
      alert.append(el("strong", "", `${condition}第 ${nums.join("、")} 阶段由 Antigravity App 单独执行，拥有完全访问权限。`),
        document.createTextNode("可在工作区外读写文件和执行命令，无需逐项审批。" + (editing ? "保存后，使用此模板时会沿用该授权方式。" : "")));
    }
    return alert;
  }

  function pipelineRouteSettings(tpl, order, stages, { editing = false, onChange, intake } = {}) {
    const method = isMethodPaper(tpl);
    const stepList = el("details", "sa-dispatch-iso");
    let accessNotice = method && methodAccessNotice(stages, editing, intake);
    const alternateRoutes = new Map();

    function stagePicker(st, index, step) {
      const mod = arr(subagentsState.researchPipelines?.modules).find((m) => m.id === step.module_id);
      const mode = !method && step.module_id === "section_writer" && saWritingModeShortLabels[step.writing_mode || tpl.default_writing_mode];
      const name = intake ? takeoverStages[index] : method ? st.title : step.title || mod?.name || st.title;
      const experiment = [1, 2].includes(index) && experimentPolicy(intake);
      if (experiment === "skip") return el("div", "sa-pipe-stage-meta", `${index + 1} · ${name} · 本次跳过`);
      const exclusive = method && step.permission_mode === "full_access";
      const picker = pipelineNodePicker(step.node_order ??= [], {
        title: [index + 1, name, mode, saPermLabels[step.permission_mode || mod?.default_permission], experiment === "optional" && "按需执行"].filter(Boolean).join(" · "),
        models: step.node_models ??= {}, parentOrder: order, editing, onChange, exclusive,
        requiresCommands: method && step.permission_mode === "workspace_write",
      });
      if (!method) return picker;

      if (exclusive || step.permission_mode === "workspace_write") {
        const issue = agyAccessIssue(order);
        const select = el("select");
        select.append(new Option("工作区修改", "workspace_write"), new Option("完全访问 · Antigravity App 单独执行", "full_access"));
        select.value = step.permission_mode;
        select.options[1].disabled = !!issue;
        select.disabled = !!issue && !exclusive;
        select.addEventListener("change", () => {
          if (select.value === step.permission_mode) return;
          // Keep the inactive mode's priorities and model choices out of the saved task.
          const route = alternateRoutes.get(step) || { node_order: exclusive ? [] : [agyAppId], node_models: {} };
          alternateRoutes.set(step, { node_order: step.node_order, node_models: step.node_models });
          Object.assign(step, route, { permission_mode: select.value });
          const next = stagePicker(st, index, step);
          next.open = true;
          picker.replaceWith(next);
          $("select", next).focus();
          const warning = methodAccessNotice(stages, editing, intake);
          accessNotice.replaceWith(warning);
          accessNotice = warning;
          onChange?.();
        });
        const label = append(el("label", "sa-method-mode"), document.createTextNode("执行方式"), select);
        $("summary", picker).after(label);
        if (issue) label.after(el("div", "warning-inline", issue));
      }
      const notes = Object.assign(el("textarea"), {
        value: step.custom_instructions || "", rows: 2, maxLength: 8000,
        placeholder: "可补充数据来源、交付要求或验收标准",
      });
      notes.addEventListener("input", () => {
        step.custom_instructions = notes.value;
        onChange?.();
      });
      picker.append(append(el("label", "sa-method-notes"), document.createTextNode(`${name}的补充要求`), notes));
      return picker;
    }

    const renderSteps = () => {
      const steps = stages.flatMap((st, index) => arr(st.steps).map((step) => stagePicker(st, index, step)));
      stepList.replaceChildren(el("summary", "", method ? "各阶段节点、模型和补充要求" : "各步骤节点、模型和优先顺序"));
      if (method && subagentsState.pool.some((n) => n.api_mode === "antigravity_app")) {
        stepList.append(el("p", "sa-pipe-stage-meta", "需要运行命令时，Antigravity App 仅支持完全访问。可逐阶段选择由它单独执行。"));
      }
      stepList.append(...steps);
    };
    renderSteps();
    stepList.open = method || stages.some((st) => arr(st.steps).some((s) => arr(s.node_order).length));
    const primary = pipelineNodePicker(order, { editing, onChange: renderSteps });
    if (method) primary.open = !!order.length;
    return append(el("div", "sa-pipe-node-settings full-width"), primary, accessNotice, stepList);
  }

  function methodFlow(tpl) {
    const stages = arr(tpl.stages);
    const flow = el("ol", "sa-method-flow");
    const names = ["路线论证", "实现与实验", "评估改进", "撰稿制图", "独立审稿", "返修补实验", "定稿"];
    stages.forEach((st, idx) => {
      const item = append(el("li"), el("span", "", idx + 1), document.createTextNode(names[idx] || st.title));
      item.title = st.title;
      if ([1, 2, 4, 5].includes(idx)) item.className = "is-loop";
      flow.append(item);
    });
    return append(el("div", "sa-method-flow-wrap"), flow,
      append(el("div", "sa-method-rules"),
        el("span", "", `2 ⇄ 3　综合第一后撰稿，最多 ${tpl.max_experiment_rounds ?? 5} 轮实验`),
        el("span", "", `5 ⇄ 6　按需补实验，最多 ${tpl.max_review_rounds ?? 3} 轮审稿`)));
  }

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
    return history.length ? [el("h4", "sa-section-title", "迭代记录 · 最新在前"), list] : [];
  }

  function renderResearchPipelines() {
    const tplRoot = $("#sa-pipeline-templates");
    const listRoot = $("#sa-pipeline-list");
    const detailRoot = $("#sa-pipeline-detail");
    if (!tplRoot || !listRoot || !detailRoot) return;

    const rp = subagentsState.researchPipelines || { modules: [], templates: [], pipelines: [], pool_summary: {} };
    const banner = $("#sa-pipeline-pool-banner");
    if (banner) {
      const active = subagentsState.pool.filter((n) => n.enabled && !n.unavailable_reason);
      banner.textContent = `已启用 ${active.length} 个节点，可为各阶段指定模型和优先顺序。`;
    }

    const templates = arr(rp.templates);
    $("#sa-pipeline-new-method-button").hidden = !rp.method_paper_template || templates.some((t) => t.id === "method_paper");
    $("#sa-pipeline-start-button").disabled = !templates.length || !subagentsState.pool.some((n) => n.enabled && !n.unavailable_reason);
    tplRoot.replaceChildren(...templates.map((tpl) => {
      const method = isMethodPaper(tpl);
      const card = el("article", "sa-tpl-card" + (method ? " is-method" : ""));
      const label = method ? "方法论文" : saWritingModeShortLabels[pipelineWritingMode(tpl.stages, tpl.default_writing_mode)] || "分步撰稿";
      const head = append(
        el("div", "sa-tpl-head"),
        append(el("div"), el("h3", "", tpl.name), el("p", "sa-tpl-desc", tpl.description || "")),
        tag(label, method ? "purple" : "neutral"),
      );
      const stages = arr(tpl.stages);
      const chain = method ? methodFlow(tpl) : el("div", "sa-tpl-chain");
      if (!method) stages.forEach((st, idx) => {
        if (idx > 0) chain.append(el("span", "sa-tpl-arrow", "→"));
        const codes = arr(st.steps).map((s) => s.module_code || s.module_id).join(st.parallel ? "+" : "/");
        chain.append(el("span", "sa-tpl-step-pill", `${codes} ${st.title.slice(0, 10)}` + (st.checkpoint_after ? " ⏸" : "")));
      });
      const actions = el("div", "sa-model-actions");
      actions.append(button("▶ 以此启动", () => pipelineStartDialog(tpl), "button primary compact"));
      actions.append(button("编辑编排", () => pipelineTemplateDialog(tpl), "button compact"));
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
        openModal(`删除「${tpl.name}」？`, "删除模板会移除其中的自定义配置。已有运行记录和工作区文件将保留。", form);
      }, "button danger compact"));
      const meta = method ? `每 ${tpl.monitor_minutes ?? 30} 分钟检查实验 · ${tpl.git_commit === false ? "自动提交已关闭" : "Git 本地自动提交"}` : `共 ${stages.length} 个阶段`;
      const foot = append(el("div", "sa-tpl-foot"), el("small", "muted", meta), actions);
      const order = pipelineNodeNames(tpl.node_order);
      return append(card, head, chain, method && methodAccessNotice(stages), order ? el("div", "sa-pipe-stage-meta", "节点优先顺序 · " + order) : null, foot);
    }));

    const pipelines = arr(rp.pipelines);
    if (!pipelines.length) {
      listRoot.replaceChildren(empty("暂无运行记录", "启动后可在这里查看进度和阶段产物。"));
      detailRoot.replaceChildren(empty(
        templates.length ? "从研究方向或已有论文开始" : "还没有流水线模板",
        templates.length ? "方法论文可从零开始，也可接手已有文稿进行提升。通过 MCP 由主 Agent 逐项派工，从这里启动则由 Agent Switch 在本地自动推进。" : "新建方法论文流水线，或自行组合调研、实验、撰稿和审稿等模块。",
      ));
      return;
    }

    if (!subagentsState.selectedPipelineId || !pipelines.some((p) => p.id === subagentsState.selectedPipelineId)) {
      subagentsState.selectedPipelineId = pipelines[0].id;
    }

    listRoot.replaceChildren(...pipelines.map((p) => {
      const [stText, stKind] = saPipelineStatusMeta[p.status] || [p.status, "neutral"];
      const btn = el("button", "sa-pipe-item" + (subagentsState.selectedPipelineId === p.id ? " selected" : ""));
      btn.type = "button";
      const wShort = isMethodPaper(p.config) ? [p.config.start_mode === "existing" && "已有论文", p.artifacts?.research?.phase || "方法论文"].filter(Boolean).join(" · ")
        : saWritingModeShortLabels[pipelineWritingMode(p.stages, p.config?.writing_mode)] || "分步撰稿";
      append(
        btn,
        append(el("div", "sa-pipe-item-top"), el("strong", "", p.title || "科研流水线"), tag(stText, stKind)),
        el("div", "sa-pipe-item-sub", `${p.completed_stages || 0}/${p.stage_count || arr(p.stages).length} 阶段 · ${wShort} · ${p.current_action || ""}`),
      );
      btn.addEventListener("click", () => {
        subagentsState.selectedPipelineId = p.id;
        renderResearchPipelines();
      });
      return btn;
    }));

    const cur = pipelines.find((p) => p.id === subagentsState.selectedPipelineId) || pipelines[0];
    const [curStText, curStKind] = saPipelineStatusMeta[cur.status] || [cur.status, "neutral"];
    const isRunning = ["pending", "running", "cancelling"].includes(cur.status);
    const isWaitingConfirm = cur.status === "waiting_confirm";
    const method = isMethodPaper(cur.config);
    const existing = method && cur.config.start_mode === "existing";
    const awaitingAgent = cur.status === "awaiting_agent";
    const research = cur.artifacts?.research || {};

    const headActions = el("div", "heading-actions");
    if (method && !research.limit_reached && ["failed", "cancelled", "awaiting_agent"].includes(cur.status)) {
      headActions.append(button("继续执行", () => pipelineResumeDialog(cur), "button primary compact"));
    }
    if (isRunning || awaitingAgent) {
      headActions.append(button(cur.status === "cancelling" ? "正在中止…" : "中止流水线", (_, b) => busy(b, async () => {
        const res = await api("/api/subagents/pipelines/cancel", { id: cur.id });
        if (res.research_pipelines) subagentsState.researchPipelines = res.research_pipelines;
        renderSubagents();
        toast(res.message);
      }, "中止中"), "button danger compact"));
    } else {
      if (isWaitingConfirm) {
        headActions.append(button("✓ 确认检查点并继续执行", () => pipelineResumeDialog(cur, cur.current_stage_idx, true), "button primary compact"));
      } else if (!method) {
        headActions.append(button("断点续跑 / 重跑某阶段…", () => pipelineResumeDialog(cur, null, false), "button primary compact"));
      }
      headActions.append(button("删除记录", (_, b) => busy(b, async () => {
        const res = await api("/api/subagents/pipelines/delete", { id: cur.id });
        if (res.research_pipelines) subagentsState.researchPipelines = res.research_pipelines;
        renderSubagents();
        toast(res.message);
      }, "删除中"), "button danger compact"));
    }

    const detailHead = append(
      el("div", "sa-detail-head"),
      append(
        el("div"),
        el("h3", "", cur.title),
        append(
          el("div", "sa-detail-sub"),
          tag(curStText, curStKind),
          tag(method ? research.phase || "方法论文" : saWritingModeShortLabels[pipelineWritingMode(cur.stages, cur.config?.writing_mode)] || "分步撰稿", "purple"),
          cur.template_name ? el("span", "", `模板：${cur.template_name}`) : null,
          el("span", "", `创建于 ${date(cur.created_at)}`),
        ),
      ),
      headActions,
    );

    const facts = [
      ["当前进度", `${existing ? "已处理 " : ""}${cur.completed_stages || 0} / ${cur.stage_count || arr(cur.stages).length} 阶段 · ${cur.current_action || "—"}`],
      ["节点优先顺序", pipelineNodeNames(cur.config?.node_order) || "自动调度"],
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
        ["调度方式", cur.config.auto_continue ? "本地自动推进" : "主 Agent 逐项派工"],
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

    const parts = [detailHead, factsGrid];
    if (cur.error_message) parts.push(notice(cur.error_message, "danger"));
    if (research.experiment_pending === "monitor") {
      parts.push(notice("中止流水线会停止等待和后续派工。独立运行的实验和监视器需要单独管理。", "warning"));
    }
    if (awaitingAgent) {
      parts.push(notice(`等待主 Agent 核对结果并派发下一项任务。若客户端断开，可让主 Agent 用 pipeline_status 查询流水线 ${cur.id}，或点击「继续执行」在本地接手。`, "warning"));
    }
    if (isWaitingConfirm) {
      parts.push(notice(`流水线已停在人工检查点：${cur.current_action}。你可以先核查工作区产物，再点击右上角「确认检查点并继续执行」（可附带补充修改指示）。`, "warning"));
    }

    if (method) parts.push(...methodHistory(cur));
    parts.push(el("h4", "sa-section-title", method ? "阶段与产物" : "阶段执行链路（支持从任意阶段断点重跑，自动复用前序产物）"));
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
      const stepLabels = arr(st.steps).map((s) => {
        if (method) return pipelineNodeNames(s.node_order, s.node_models) || "继承流水线";
        let extra = "";
        if (s.module_id === "section_writer") extra = `（${saWritingModeShortLabels[s.writing_mode || cur.config?.writing_mode || "serial"]}）`;
        if (arr(s.node_order).length) extra += `（节点优先顺序 · ${pipelineNodeNames(s.node_order, s.node_models)}）`;
        return `[${s.module_code || s.module_id}] ${s.title}${extra}`;
      }).join(st.parallel ? "  ∥  " : "  →  ");

      const rightBtns = el("div", "sa-model-actions");
      rightBtns.append(tag(bLabel, bKind));
      if (method && stStatus !== "skipped" && st.steps?.[0]?.permission_mode === "full_access") rightBtns.append(tag("完全访问", "warn"));
      if (st.checkpoint_after) rightBtns.append(tag("检查点 ⏸", "warn"));
      if (!isRunning && !method) {
        rightBtns.append(button(`从阶段 ${idx + 1} 重跑`, () => pipelineResumeDialog(cur, idx, false), "button subtle compact"));
      }

      stCard.append(append(
        el("div", "sa-pipe-stage-head"),
        el("strong", "", `阶段 ${idx + 1} · ${st.title}`),
        rightBtns,
      ));
      if (stStatus !== "skipped") stCard.append(el("div", "sa-pipe-stage-meta", (method ? "节点与模型 · " : "模块组成 · ") + stepLabels));
      if (st.summary) stCard.append(el("div", "sa-pipe-stage-meta", `阶段摘要：${st.summary}`));
      if (arr(st.gate_notes).length) {
        stCard.append(el("div", "sa-pipe-stage-meta", `质量门禁：${arr(st.gate_notes).join(" ； ")}`));
      }
      if (arr(st.artifacts).length) {
        stCard.append(el("div", "sa-iso-path", `产出文件：${arr(st.artifacts).join(" , ")}`));
      }
      const rids = arr(st.run_ids);
      if (rids.length) {
        const runsRow = el("div", "sa-pipe-runs-row");
        runsRow.append(el("small", "muted", "关联子代理："));
        for (const rid of rids) {
          const rMatch = subagentsState.runs.find((r) => r.id === rid);
          const label = rMatch ? `${rMatch.provider_name || "节点"} · ${rMatch.title.slice(0, 18)}` : rid.slice(0, 8);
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
    parts.push(el("h4", "sa-section-title", "研究主题与总体要求"));
    parts.push(el("pre", "code-block", cur.topic || ""));
    if (existing && cur.config.review_feedback) {
      parts.push(append(el("details", "sa-dispatch-iso"), el("summary", "", "已有审稿意见"), el("pre", "code-block", cur.config.review_feedback)));
    }
    detailRoot.replaceChildren(...parts);
  }

  function methodIntakeFields(onChange) {
    const mode = el("div", "sa-start-mode full-width");
    mode.setAttribute("role", "radiogroup");
    mode.setAttribute("aria-label", "启动方式");
    for (const [value, text] of [["new", "从零开始"], ["existing", "接手已有论文"]]) {
      const radio = Object.assign(el("input"), { type: "radio", name: "start_mode", value, checked: value === "new" });
      mode.append(append(el("label"), radio, document.createTextNode(text)));
    }
    mode.addEventListener("change", onChange);

    const choices = el("div", "sa-takeover-choices");
    const options = Object.entries(takeoverScopes).map(([value, text]) => {
      const cb = Object.assign(el("input"), { type: "checkbox", name: "takeover_scopes", value, checked: value === "auto" });
      choices.append(append(el("label"), cb, document.createTextNode(text)));
      return cb;
    });
    const feedback = field("已有审稿意见（可选）", "review_feedback", {
      type: "textarea", placeholder: "粘贴审稿意见，或在提升要求中注明意见文件路径。意见仅在所选范围内处理。",
    });
    $("textarea", feedback).maxLength = 16000;
    const note = el("p");
    note.setAttribute("aria-live", "polite");
    const controls = append(el("div", "sa-method-settings sa-takeover full-width"),
      field("已有主稿路径（相对论文工作区）", "existing_manuscript", {
        placeholder: "例如 paper/main.tex 或 draft.md",
        help: "选择 UTF-8 文稿。启动时仅备份主稿，随后在原目录修改。",
      }),
      append(el("fieldset"), el("legend", "", "提升范围 · 可组合选择"), choices, note),
      append(el("details"), el("summary", "", "附上审稿意见（可选）"), feedback));
    choices.addEventListener("change", event => {
      const selected = event.target;
      if (selected.checked) {
        for (const option of options) {
          if ((selected.value === "auto") !== (option.value === "auto")) option.checked = false;
        }
        if (selected.value === "review") $("details", controls).open = true;
      }
      onChange();
    });
    function update(method) {
      mode.hidden = !method;
      const existing = method && $("input:checked", mode).value === "existing";
      controls.hidden = !existing;
      $("input[name=existing_manuscript]", controls).required = existing;
      if (!existing) return null;
      const scopes = options.filter(input => input.checked).map(input => input.value);
      const experiment = experimentPolicy(scopes);
      if (!scopes.length) note.textContent = "请选择智能接手，或至少选择一项具体工作。";
      else if (experiment === "optional") note.textContent = "先只读评估现稿，再决定改进范围。可能补做实验。";
      else if (experiment === "required") note.textContent = "先只读评估现稿，复用已有结果。补充实验经核验后写回原稿。";
      else {
        const preserve = scopes.length === 1 && scopes[0] === "figures" ? "保留主稿内容，" :
          scopes.length === 1 && scopes[0] === "text" ? "保留图文件，" : "";
        note.textContent = "先只读评估现稿。" + preserve + "跳过实验和排名检查。";
      }
      return scopes;
    }
    return { mode, controls, update };
  }

  function pipelineStartDialog(template = null, prefill = {}) {
    const enabled = subagentsState.pool.filter((n) => n.enabled && !n.unavailable_reason);
    if (!enabled.length) {
      toast("请先在节点池中启用至少一个可用节点。", "warning");
      selectContentTab($("#sa-pool-tab"));
      return;
    }
    const templates = arr(subagentsState.researchPipelines?.templates);
    const chosenTpl = template || templates.find((t) => t.id === "method_paper") || templates[0];
    if (!chosenTpl) return pipelineTemplateDialog(subagentsState.researchPipelines?.method_paper_template);
    const tplOptions = templates.map((t) => [t.id, `${t.name}（${arr(t.stages).length} 阶段）`]);
    const nodeSettings = el("div", "sa-pipe-node-settings full-width");
    const launchFields = methodIntakeFields(updateLaunch);
    const topic = field("", "topic", { type: "textarea", value: prefill.topic || "", required: true, full: true });
    const newFormat = field("文稿格式", "manuscript_format", { value: prefill.manuscript_format || "latex", options: [["latex", "LaTeX (.tex)"], ["markdown", "Markdown (.md)"]] });
    const newFilename = field("主稿文件名", "manuscript_filename", { value: prefill.manuscript_filename || "", placeholder: "默认按格式采用 paper_main.tex 或 .md" });
    let nodeOrder, stages, stepsChanged, method, intake, selected, settings;

    function updateLaunch() {
      intake = launchFields.update(method);
      newFormat.hidden = newFilename.hidden = sections.hidden = !!intake;
      topic.firstChild.textContent = intake ? "提升要求与限制（必填）" : "研究主题、核心创新点与实验说明（必填）";
      $("textarea", topic).placeholder = intake
        ? "说明希望改善的部分、已有资产路径和需保留的内容。例如仅调整图 2 和图 3，保留原始数据。"
        : "写明商定的研究方向、可复用的 benchmark 与已有资产路径、综合排名口径和资源限制。";
      if (method) {
        $(".sa-new-paper-rule", settings).hidden = !!intake;
        const skip = experimentPolicy(intake) === "skip";
        for (const input of $$("[name=max_experiment_rounds],[name=monitor_minutes]", settings)) {
          input.disabled = input.parentElement.hidden = skip;
        }
      }
      const routes = pipelineRouteSettings(selected, nodeOrder, stages, { intake, onChange: () => { stepsChanged = true; } });
      nodeSettings.replaceChildren(...(settings ? [settings, routes] : [routes]));
    }

    function loadTemplateNodes(tpl) {
      selected = tpl;
      method = isMethodPaper(tpl);
      nodeOrder = [...arr(tpl?.node_order)];
      stages = structuredClone(arr(tpl?.stages));
      stepsChanged = false;
      wModeField.hidden = method;
      $("select", wModeField).disabled = method;
      settings = method && methodSettings(tpl);
      updateLaunch();
    }

    const { form, footer } = modalForm("启动流水线", async (formNode, modal) => {
      const v = formObject(formNode);
      let filename = v.manuscript_filename.trim();
      let format = v.manuscript_format;
      if (intake) {
        if (!intake.length) throw new Error("请至少选择一项提升范围。");
        filename = v.existing_manuscript.trim();
        if (!/\.(tex|md)$/i.test(filename) || /^[\\/]|[:*?"<>|]/.test(filename) ||
            filename.split(/[\\/]/).some(part => !part || part === ".." || part === ".")) {
          throw new Error("请填写论文工作区内已有主稿的相对路径，扩展名须为 .tex 或 .md。");
        }
        format = /\.md$/i.test(filename) ? "markdown" : "latex";
      }
      validatePipelineNodes(nodeOrder, stages, { launching: true, method, intake });
      const pageLimit = v.page_limit.trim() ? Number(v.page_limit) : null;
      if (pageLimit !== null && (!Number.isInteger(pageLimit) || pageLimit < 1 || pageLimit > 200)) {
        throw new Error("目标页数需为 1 至 200 的整数（留空表示不限页数）。");
      }
      const sectionsList = !intake && v.sections.trim()
        ? v.sections.split(/[\r\n]+/).map((s) => s.trim()).filter(Boolean)
        : undefined;
      const res = await api("/api/subagents/pipelines/start", {
        title: v.title.trim(),
        template_id: v.template_id,
        ...(method ? { ...methodSettingsData(v), start_mode: v.start_mode } : {}),
        ...(intake ? { takeover_scopes: intake, review_feedback: v.review_feedback.trim() || undefined } : {}),
        node_order: nodeOrder,
        stages: method || stepsChanged ? stages : undefined,
        writing_mode: v.writing_mode === "by_step" ? undefined : v.writing_mode,
        workspace_dir: v.workspace_dir.trim(),
        code_workspace_dir: v.code_workspace_dir.trim() || null,
        language: v.language,
        manuscript_format: format,
        manuscript_filename: filename || undefined,
        venue: v.venue.trim(),
        page_limit: pageLimit,
        figure_style: v.figure_style.trim(),
        sections: sectionsList,
        topic: v.topic.trim(),
      });
      if (res.research_pipelines) subagentsState.researchPipelines = res.research_pipelines;
      if (res.pipeline?.id) subagentsState.selectedPipelineId = res.pipeline.id;
      const closed = modal.close();
      if (closed) selectContentTab($("#sa-pipeline-tab"));
      renderSubagents();
      toast(res.message);
    });

    const tplField = field("选择流水线模板", "template_id", {
      value: chosenTpl?.id || "",
      options: tplOptions,
      required: true,
      full: true,
    });
    const wModeField = field("M5 主笔写作模式", "writing_mode", {
      value: prefill.writing_mode || pipelineWritingMode(chosenTpl?.stages, chosenTpl?.default_writing_mode),
      options: [["by_step", "按模板各步骤的写作模式执行"], ...saWritingModeOptions],
      required: true,
      full: true,
      help: "选择统一的写作模式会覆盖本次运行的所有 M5 步骤。",
    });
    const sections = field("自定义章节顺序（可选，每行一章，留空采用标准四段式学术章节）", "sections", {
      type: "textarea",
      value: prefill.sections || "",
      placeholder: "1. Problem Formulation & Proposed Method（先锁符号与算法框）\n2. Introduction & Related Work\n3. Theoretical Analysis & Experimental Evaluation\n4. Abstract & Conclusion",
      full: true,
    });
    loadTemplateNodes(chosenTpl);
    $("select", tplField).addEventListener("change", (ev) => {
      const found = templates.find((t) => t.id === ev.target.value);
      loadTemplateNodes(found);
      $("select", wModeField).value = pipelineWritingMode(found?.stages, found?.default_writing_mode);
    });

    const advFold = el("details", "sa-dispatch-iso full-width");
    advFold.append(
      el("summary", "", "高级文稿设置（可选）"),
      append(
        el("div", "form-grid"),
        field("文稿语种", "language", { value: prefill.language || "en", options: [["en", "英文论文 (English)"], ["zh", "中文论文 / 专著 / 基金"], ["bilingual", "中英双语对照"]] }),
        newFormat,
        newFilename,
        field("目标会议 / 期刊（可选）", "venue", { value: prefill.venue || "", placeholder: "例如 ICML / NeurIPS / VLDB / SIGMOD" }),
        field("严格目标页数（可选）", "page_limit", { type: "number", min: 1, max: 200, step: 1, value: prefill.page_limit || "", placeholder: "例如 9 或 12" }),
        field("图表视觉风格说明（可选）", "figure_style", { value: prefill.figure_style || "", placeholder: "例如 顶会沉稳蓝灰配色、四面全包裹坐标框" }),
        sections,
      ),
    );

    const grid = append(
      el("div", "form-grid"),
      tplField,
      launchFields.mode,
      field("流水线任务标题（可选）", "title", { value: prefill.title || "", placeholder: "留空自动根据模板与研究主题生成", full: true }),
      field("论文外层工作区目录（必填，存放论文手稿、图表与流水线产物）", "workspace_dir", { value: prefill.workspace_dir || "", placeholder: "例如 D:\\Papers\\Demo", required: true, full: true }),
      launchFields.controls,
      field("代码与实验目录（可选，留空则沿用论文工作区）", "code_workspace_dir", { value: prefill.code_workspace_dir || "", placeholder: "例如 D:\\Papers\\Demo\\CodeRepo", full: true, help: saWorkspaceHelp }),
      topic,
      nodeSettings,
      wModeField,
      advFold,
    );
    append(form, grid, footer);
    openModal("启动科研流水线", "由 Agent Switch 在本地调度。这里的设置仅用于本次运行，原模板保持不变。", form);
  }

  function pipelineResumeDialog(pipe, stageIndex = null, isCheckpointConfirm = false) {
    const method = isMethodPaper(pipe.config);
    const awaitingAgent = pipe.status === "awaiting_agent";
    const stages = arr(pipe.stages);
    const defaultIdx = stageIndex !== null ? stageIndex : Math.min(pipe.current_stage_idx || 0, Math.max(0, stages.length - 1));
    const stageOptions = stages.map((st, idx) => [String(idx), `阶段 ${idx + 1}：${st.title}（当前：${st.status || "pending"}）`]);

    const { form, footer } = modalForm(method ? "继续执行" : isCheckpointConfirm ? "确认并继续执行" : "开始断点重跑", async (formNode, modal) => {
      const v = formObject(formNode);
      const res = await api("/api/subagents/pipelines/resume", {
        id: pipe.id,
        from_stage: method ? undefined : Number(v.from_stage),
        handoff_id: awaitingAgent ? pipe.artifacts?.research?.handoff_id : undefined,
        auto_continue: v.auto_continue === "yes" || undefined,
        writing_mode: v.writing_mode || undefined,
        steering_note: v.steering_note.trim(),
      });
      if (res.research_pipelines) subagentsState.researchPipelines = res.research_pipelines;
      modal.close();
      renderSubagents();
      toast(res.message);
    });

    const grid = append(
      el("div", "form-grid"),
      method && methodAccessNotice(stages, false, pipe.config.takeover_scopes),
      !method && field("起始执行阶段（此前已完成的阶段产物将直接复用）", "from_stage", { value: String(defaultIdx), options: stageOptions, required: true, full: true }),
      !method && field("后续 M5 写作模式", "writing_mode", { value: "", options: [["", "保留原步骤的写作模式"], ...saWritingModeOptions], full: true }),
      awaitingAgent && field("后续调度", "auto_continue", { options: [["", "执行下一项，完成后交回主 Agent"], ["yes", "改由本地自动推进"]], full: true }),
      field("补充指导或修改要求（可选）", "steering_note", {
        type: "textarea",
        value: "",
        placeholder: "例如：请将方法第 3.2 节的复杂度界收紧，图表配色改用深蓝+暖橙对比…",
        full: true,
      }),
    );
    append(form, grid, footer);
    openModal(
      method ? `继续执行 · ${pipe.title}` : isCheckpointConfirm ? `确认检查点 · ${pipe.title}` : `断点重跑 · ${pipe.title}`,
      method ? `沿用当前进度和轮次。Git 本地自动提交${pipe.config.git_commit ? "已启用" : "已关闭"}。` : "前序已产出的蓝图、实验汇总与草稿会自动保留，仅重跑所选阶段及其后续阶段。",
      form,
    );
  }

  function pipelineTemplateDialog(existingTpl = null) {
    const nodeOrder = [...arr(existingTpl?.node_order)];
    const draftStages = structuredClone(arr(existingTpl?.stages));
    if (isMethodPaper(existingTpl)) {
      return pipelineTemplateForm(existingTpl, nodeOrder, draftStages, [
        methodSettings(existingTpl),
        pipelineRouteSettings(existingTpl, nodeOrder, draftStages, { editing: true }),
      ]);
    }
    const modules = arr(subagentsState.researchPipelines?.modules);
    const modOptions = (modules.length ? modules : [
      { id: "lit_survey", code: "M1", name: "文献调研与对比矩阵" },
      { id: "blueprint_spec", code: "M2", name: "方案构思与全文蓝图" },
      { id: "code_experiment", code: "M3", name: "代码实现与实验跑数" },
      { id: "data_audit", code: "M4", name: "代码与数据独立审计" },
      { id: "section_writer", code: "M5", name: "分章节主笔撰稿" },
      { id: "figure_builder", code: "M6", name: "双轨学术制图闭环" },
      { id: "cross_review", code: "M7", name: "跨模型双盲审稿挑刺" },
      { id: "typeset_archive", code: "M8", name: "返修定稿与满页排版归档" },
      { id: "custom_task", code: "M9", name: "自定义扩展模块" },
    ]).map((m) => [m.id, `${m.code} · ${m.name}`]);
    const modNameMap = Object.fromEntries(modOptions.map(([id, label]) => [id, label.split(" · ")[1] || label]));

    if (!draftStages.length) draftStages.push(
      { title: "提炼蓝图与符号表", parallel: false, checkpoint_after: false, steps: [{ module_id: "blueprint_spec", title: "方案构思与全文蓝图", preferred_protocol: "any", writing_mode: "serial", max_repair_rounds: 0 }] },
      { title: "串行分章节主笔撰稿", parallel: false, checkpoint_after: false, steps: [{ module_id: "section_writer", title: "分章节主笔撰稿", preferred_protocol: "any", writing_mode: "serial", max_repair_rounds: 1 }] },
      { title: "跨模型双盲审稿挑刺", parallel: false, checkpoint_after: false, steps: [{ module_id: "cross_review", title: "跨模型双盲审稿挑刺", preferred_protocol: "any", review_mode: "dual_blind", max_repair_rounds: 0 }] },
      { title: "返修收口与版本归档", parallel: false, checkpoint_after: false, steps: [{ module_id: "typeset_archive", title: "返修定稿与满页排版归档", preferred_protocol: "any", max_repair_rounds: 1 }] },
    );

    const builderBox = el("div", "sa-priority-box full-width");
    const builderList = el("div", "sa-builder-list");
    const writingDefault = field("默认主笔写作模式", "default_writing_mode", { value: existingTpl?.default_writing_mode || "serial", options: saWritingModeOptions });
    const defaultSelect = $("select", writingDefault);

    const renderBuilder = () => {
      builderList.replaceChildren(...draftStages.map((st, sIdx) => {
        const stBox = el("div", "sa-builder-stage");
        const titleInput = Object.assign(el("input"), { type: "text", value: st.title || "", placeholder: `阶段 ${sIdx + 1} 标题` });
        titleInput.style.flex = "1";
        titleInput.addEventListener("input", () => { st.title = titleInput.value; });

        const cpCb = Object.assign(el("input"), { type: "checkbox", checked: Boolean(st.checkpoint_after) });
        cpCb.addEventListener("change", () => { st.checkpoint_after = cpCb.checked; });
        const cpLabel = append(el("label", "sa-pool-toggle"), cpCb, document.createTextNode("完成后暂停确认"));

        const parCb = Object.assign(el("input"), { type: "checkbox", checked: Boolean(st.parallel) && arr(st.steps).length > 1, disabled: arr(st.steps).length < 2 });
        parCb.addEventListener("change", () => { st.parallel = parCb.checked; });
        const parLabel = append(el("label", "sa-pool-toggle"), parCb, document.createTextNode("同阶段并行"));

        const stBtns = el("div", "sa-priority-actions");
        const upBtn = button("↑", () => {
          if (sIdx <= 0) return;
          [draftStages[sIdx - 1], draftStages[sIdx]] = [draftStages[sIdx], draftStages[sIdx - 1]];
          renderBuilder();
        }, "button subtle compact");
        upBtn.disabled = sIdx === 0;
        const downBtn = button("↓", () => {
          if (sIdx >= draftStages.length - 1) return;
          [draftStages[sIdx], draftStages[sIdx + 1]] = [draftStages[sIdx + 1], draftStages[sIdx]];
          renderBuilder();
        }, "button subtle compact");
        downBtn.disabled = sIdx === draftStages.length - 1;
        const addStepBtn = button("＋ 同阶段模块", () => {
          if (arr(st.steps).length >= 6) return;
          st.steps.push({ module_id: "custom_task", title: "自定义扩展模块", preferred_protocol: "any", max_repair_rounds: 0 });
          st.parallel = st.steps.length > 1;
          renderBuilder();
        }, "button subtle compact");
        const delStBtn = button("移除阶段", () => {
          if (draftStages.length <= 1) return;
          draftStages.splice(sIdx, 1);
          renderBuilder();
        }, "button danger compact");
        delStBtn.disabled = draftStages.length <= 1;
        append(stBtns, cpLabel, parLabel, addStepBtn, upBtn, downBtn, delStBtn);

        stBox.append(append(el("div", "sa-builder-stage-head"), tag(`阶段 ${sIdx + 1}`, "purple"), titleInput, stBtns));

        const stepsWrap = el("div", "sa-builder-steps");
        arr(st.steps).forEach((step, kIdx) => {
          const row = el("div", "sa-builder-step");
          const modSel = el("select");
          modOptions.forEach(([val, text]) => modSel.append(new Option(text, val)));
          modSel.value = step.module_id || "section_writer";
          modSel.addEventListener("change", () => {
            // Normalized templates include the old module's permissions, category and gates.
            const title = modNameMap[modSel.value] || modSel.value;
            st.steps[kIdx] = {
              step_id: step.step_id, module_id: modSel.value, title, preferred_protocol: "any",
              node_order: step.node_order, node_models: step.node_models, custom_instructions: step.custom_instructions,
              max_repair_rounds: step.max_repair_rounds,
            };
            if (st.steps.length === 1) st.title = title;
            renderBuilder();
          });

          let modeControl;
          if (step.module_id === "section_writer") {
            modeControl = el("select");
            [["serial", "串行逐章精写"], ["parallel", "多站并发撰稿"], ["single_pass", "单次整稿"]].forEach(([v, t]) => modeControl.append(new Option(t, v)));
            modeControl.value = step.writing_mode || defaultSelect.value;
            modeControl.addEventListener("change", () => { step.writing_mode = modeControl.value; });
          } else if (step.module_id === "cross_review") {
            modeControl = el("select");
            [["dual_blind", "双模型盲审"], ["single", "单审稿人"]].forEach(([v, t]) => modeControl.append(new Option(t, v)));
            modeControl.value = step.review_mode || "dual_blind";
            modeControl.addEventListener("change", () => { step.review_mode = modeControl.value; });
          } else if (step.module_id === "figure_builder") {
            modeControl = el("select");
            [["data_eps", "统计图 (.eps)"], ["concept_pptx", "架构图 (.pptx+.eps)"]].forEach(([v, t]) => modeControl.append(new Option(t, v)));
            modeControl.value = step.figure_track || "data_eps";
            modeControl.addEventListener("change", () => { step.figure_track = modeControl.value; });
          } else {
            modeControl = el("select");
            [["0", "不自动返修"], ["1", "硬伤自动返修 1 轮"], ["2", "硬伤自动返修 2 轮"]].forEach(([v, t]) => modeControl.append(new Option(t, v)));
            modeControl.value = String(step.max_repair_rounds ?? 0);
            modeControl.addEventListener("change", () => { step.max_repair_rounds = Number(modeControl.value); });
          }

          const stepAct = el("div", "sa-priority-actions");
          const noteRow = el("div", "sa-builder-note-row");
          noteRow.hidden = !step.custom_instructions && step._noteOpen !== true;
          const noteInput = Object.assign(el("input"), {
            type: "text",
            value: step.custom_instructions || "",
            placeholder: `本环节专属提示词要求（例如重点公式、评测数据集或写作侧重，可选）…`,
          });
          noteInput.addEventListener("input", () => {
            step.custom_instructions = noteInput.value.trim();
            promptBtn.textContent = step.custom_instructions ? "收起要求 ✓" : "附加要求";
          });
          noteRow.append(noteInput);
          const promptBtn = button(step.custom_instructions ? "收起要求 ✓" : "附加要求", () => {
            step._noteOpen = noteRow.hidden;
            noteRow.hidden = !noteRow.hidden;
            if (!noteRow.hidden) noteInput.focus();
          }, "button subtle compact");
          stepAct.append(promptBtn);
          if (st.steps.length > 1) {
            stepAct.append(button("×", () => {
              st.steps.splice(kIdx, 1);
              if (st.steps.length < 2) st.parallel = false;
              renderBuilder();
            }, "button danger compact"));
          }
          append(row, modSel, modeControl, stepAct);
          const permission = step.permission_mode || modules.find((m) => m.id === step.module_id)?.default_permission;
          const picker = pipelineNodePicker(step.node_order ??= [], {
            title: ["步骤节点", saPermLabels[permission]].filter(Boolean).join(" · "),
            parentOrder: nodeOrder, models: step.node_models ??= {}, editing: true,
          });
          stepsWrap.append(row, picker, noteRow);
        });
        stBox.append(stepsWrap);
        return stBox;
      }));
    };
    let previousMode = defaultSelect.value;
    defaultSelect.addEventListener("change", () => {
      for (const step of draftStages.flatMap((st) => arr(st.steps))) {
        if (step.module_id === "section_writer" && (!step.writing_mode || step.writing_mode === previousMode)) {
          step.writing_mode = defaultSelect.value;
        }
      }
      previousMode = defaultSelect.value;
      renderBuilder();
    });
    renderBuilder();

    builderBox.append(
      append(
        el("div", "sa-priority-head"),
        el("strong", "", "自定义阶段编排（自由组合 M1~M9 模块、串并行、门禁返修与检查点）"),
        button("＋ 添加新阶段", () => {
          if (draftStages.length >= 20) return;
          draftStages.push({ title: "新增阶段", parallel: false, checkpoint_after: false, steps: [{ module_id: "section_writer", title: "分章节主笔撰稿", preferred_protocol: "any", writing_mode: defaultSelect.value, max_repair_rounds: 1 }] });
          renderBuilder();
        }, "button compact"),
      ),
      builderList,
    );

    pipelineTemplateForm(existingTpl, nodeOrder, draftStages, [
      pipelineNodePicker(nodeOrder, { editing: true, onChange: renderBuilder }),
      builderBox,
    ], writingDefault);
  }

  function pipelineTemplateForm(existingTpl, nodeOrder, draftStages, controls, writingDefault) {
    const method = isMethodPaper(existingTpl);
    const editing = existingTpl?.id && arr(subagentsState.researchPipelines?.templates).some((tpl) => tpl.id === existingTpl.id);
    const { form, footer } = modalForm("保存流水线模板", async (formNode, modal) => {
      const v = formObject(formNode);
      validatePipelineNodes(nodeOrder, draftStages, { method });
      const res = await api("/api/subagents/pipelines/template/save", {
        id: existingTpl?.id,
        name: v.name.trim(),
        description: v.description.trim(),
        ...(method ? methodSettingsData(v) : { default_writing_mode: v.default_writing_mode }),
        node_order: nodeOrder,
        stages: draftStages,
      });
      if (!subagentsState.researchPipelines) subagentsState.researchPipelines = {};
      subagentsState.researchPipelines.templates = arr(res.templates);
      modal.close();
      renderResearchPipelines();
      toast(res.message);
    });

    const grid = append(
      el("div", "form-grid"),
      field("模板名称", "name", { value: existingTpl?.name || "我的自定义论文流水线", required: true, full: method }),
      writingDefault,
      field("模板简介（可选）", "description", { value: existingTpl?.description || "", placeholder: "简述该流水线适用的论文或实验场景", full: true }),
      ...controls,
    );
    append(form, grid, footer);
    openModal(
      editing ? `编辑流水线 · ${existingTpl.name}` : method ? "新建方法论文流水线" : "新建自定义科研流水线模板",
      method ? "可调整实验与审稿轮数，为七个阶段分别设置执行要求、节点、模型和优先顺序。" : "保存后的模板可在这里启动，也可通过本地 MCP 供 Codex / Devin / Antigravity 调用。",
      form,
    );
  }

  function openModal(title, description, content) {
    ++activeModalSeq;
    renderOpenModelList = null;
    $("#modal-title").textContent = title;
    $("#modal-description").textContent = description || "";
    replace("#modal-content", content);
    if (!$("#modal").open) $("#modal").showModal();
  }

  function closeModal() {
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
    label.append(input);
    if (help) label.append(el("small", "", help));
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
    const browse = button("浏览…", (_, b) => busy(b, () => chooseNativePath(input, typeof kind === "function" ? kind() : kind), "选择中"), "button native-control");
    browse.hidden = !desktopReady;
    append(wrapper, label, append(el("div", "path-input-row"), input, browse));
    if (options.help) wrapper.append(el("small", "field-help", options.help));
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
    const data = provider || { protocol: "openai", prices: {} };
    const agy = client === "antigravity";
    const clientName = clientLabels[client] || pageNames[client];
    const modelsEditor = providerModelEditor(data);
    const { form, footer } = modalForm("保存服务商", async (formNode, modal) => {
      const values = formObject(formNode);
      const payload = { ...values, client, prices: { input: values.price_input === "" ? null : Number(values.price_input), cached_input: values.price_cached === "" ? null : Number(values.price_cached), output: values.price_output === "" ? null : Number(values.price_output) } };
      ["price_input", "price_cached", "price_output"].forEach((key) => delete payload[key]);
      Object.assign(payload, modelsEditor.values());
      delete payload.default_model_row;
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
    const protocols = agy ? [["openai", "OpenAI Chat Completions"], ["gemini", "Gemini 原生 API"]] : [["openai", "OpenAI Responses API"]];
    const grid = append(el("div", "form-grid"),
      field("名称", "name", { value: data.name, placeholder: agy ? "例如 AnyRouter" : "例如 工作 API", required: true }),
      field("协议", "protocol", { value: data.protocol, options: protocols }),
      field("API 地址", "base_url", { value: data.base_url, type: "url", placeholder: agy ? "https://anyrouter.top" : "https://example.com/v1", required: true, full: true, help: agy ? "按服务商说明选择协议。OpenAI 可填写 API 根地址或带 /v1 的地址，Gemini 填写 /v1beta 前的根地址。" : "填写兼容 OpenAI Responses API 的 HTTPS 地址，通常以 /v1 结尾。" }),
      field("请求思考强度", "effort", { value: data.effort, placeholder: "留空使用客户端设置", help: "支持的档位取决于模型与客户端。" }),
      field("API 密钥", "api_key", { type: "password", placeholder: provider?.has_key ? "已保存，留空保留原密钥" : "仅在本机加密保存", required: !provider?.has_key, full: true }),
      modelsEditor.section);
    if (agy) {
      const agyField = field("CLI 模型显示名（可选）", "antigravity_model", { value: data.antigravity_model, placeholder: "填写 agy CLI 模型菜单中的显示名称", full: true, help: "CLI 请求已登记的模型 ID 时使用该模型，其他 CLI 别名映射到默认模型。" });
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
          if (form.elements.base_url.value.trim() !== provider.base_url || form.elements.api_key.value || form.elements.protocol.value !== provider.protocol) {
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
    if (!agy) {
      const caps = data.aggregation_capabilities || {};
      append(grid,
        field("Codex 输入类型", "aggregate_input", { value: caps.image_input ? "image" : "text", options: [["text", "仅文本"], ["image", "文本和图片"]], help: "适用于此服务商的 Codex 模型。仅在每个模型都支持图片时启用。" }),
        field("Codex 推理档位", "aggregate_levels", { value: arr(caps.reasoning_levels).join(", "), placeholder: "例如 low, medium, high", help: "填写所有模型共同支持的档位，可选 none、minimal、low、medium、high、xhigh。留空时仅主模型沿用上方兼容的请求思考强度。重新启用服务商或聚合后生效。" }),
      );
    }
    const priceGrid = append(el("div", "prices-grid"), field("输入 / 百万 Token", "price_input", { type: "number", value: data.prices?.input, placeholder: "USD" }), field("缓存输入 / 百万 Token", "price_cached", { type: "number", value: data.prices?.cached_input, placeholder: "USD" }), field("输出 / 百万 Token", "price_output", { type: "number", value: data.prices?.output, placeholder: "USD" }));
    append(form, grid, el("h3", "", "默认模型自定义单价（美元 / 百万 Token）"), priceGrid, notice("留空可使用公开参考价。其他模型的自定义报价可在「设置与恢复 → 模型价目表」填写。"), footer);
    openModal((provider ? "编辑 " : "添加 ") + clientName + " 服务商", "密钥只发送到本机服务，不会在列表或日志中回显。", form);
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
    const scopeText = provider.client === "codex" ? "Codex（App 与 CLI 共用列表）" : clientName;
    append(form, kv([["服务商", provider.name], ["地址", provider.base_url], ["默认模型", provider.model]]),
      el("p", "", "将从 " + scopeText + " 移除这项配置及其保存的 API 密钥。历史用量和已有的客户端配置备份会保留。"), footer);
    openModal("删除 " + clientName + " 服务商", "确认要移除这个服务商吗？", form);
  }

  function nameDialog(action) {
    const modes = {
      "codex-save": { title: "保存当前 Codex App 账号", description: "读取默认 ~/.codex 当前官方登录态并加入共享官方账号池。", route: "/api/codex/save", submit: "保存账号" },
      "codex-cli-save": { title: "保存当前 Codex CLI 账号", description: "读取独立 ~/.codex-cli 当前官方登录态并加入共享官方账号池。", route: "/api/codex-cli/save", submit: "保存账号" },
      "codex-login": { title: "登录新的 Codex 账号", description: "启动 Codex 官方授权流程。保存后在 Codex App 与 Codex CLI 中均可切换使用。", route: "/api/codex/login", submit: "开始登录", page: "codex" },
      "codex-cli-login": { title: "登录新的 Codex 账号", description: "启动 Codex 官方授权流程。保存后在 Codex App 与 Codex CLI 中均可切换使用。", route: "/api/codex-cli/login", submit: "开始登录", page: "codex-cli" },
      "agy-save": { title: "保存当前 Antigravity 账号", description: "保存受支持的 Google 官方登录凭据，供后续切换。", route: "/api/antigravity/save", submit: "保存账号" },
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
    openModal(mode.title, mode.description, form);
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
    const restartHelp = provider ? proxyEnabled ? "请先完整退出 Antigravity。当前网关配置会备份；保存后重新启动桌面应用，并保持 Agent Switch 运行以转发 API 调用。" : "请先完整退出 Antigravity。当前网关配置会备份；直连时 API 密钥会写入 Antigravity 本机配置，Agent Switch 内仍加密保存。保存后重新启动桌面应用。" : "请先完整退出 Antigravity。当前网关配置会备份；保存后重新启动桌面应用，在客户端继续使用官方账号。";
    const executable = $("#agy-launch-form").elements.surface.value === "desktop" ? $("#agy-executable").value : "";
    append(form, el("p", "", provider ? "将桌面应用的 API 连接切换到「" + provider.name + "」。" : "将桌面应用切回官方 Google 登录连接。"), kv(details), pathField("桌面程序路径（可选）", "executable", "antigravity_executable", { value: executable, placeholder: "留空自动检测 Antigravity.exe", help: "未自动检测到桌面应用时，请选择其程序文件。" }), notice(restartHelp, "warning"), footer);
    openModal(provider ? "启用 API 到桌面应用" : "恢复官方连接", "保存到 Antigravity 的桌面配置，后续从正常快捷方式启动也会使用此连接。", form);
  }

  function confirmAgySwitch(account) {
    const content = append(el("div", "modal-body-text"), el("p", "", `切换到官方账号「${account.name}」。请先退出 Antigravity，以免客户端写回旧登录态。`), notice("切换前会保存当前凭据的加密备份。切换完成后重新启动客户端。", "warning"));
    append(content, append(el("div", "modal-actions"), button("取消", closeModal), button("备份并切换", (_, b) => busy(b, async () => {
      const modal = captureModal(b);
      const result = await api("/api/antigravity/switch", { id: account.id });
      modal.close();
      toast(result.message || "官方账号已切换，请重新启动 Antigravity。");
      await refresh({ silent: true });
    }, "正在切换"), "button primary")));
    openModal("切换 Antigravity 账号", "只修改明确支持的凭据条目。", content);
  }

  function siteDialog(site = null) {
    const data = site || { adapter: "newapi", auth_mode: "cookie" };
    const { form, footer } = modalForm("保存站点账号", async (formNode, modal) => {
      const values = formObject(formNode);
      if (site) values.id = site.id;
      if (!values.credential) delete values.credential;
      if (!values.password) delete values.password;
      if (values.adapter === "agentrouter") {
        values.auth_mode = "oauth";
        values.base_url = "https://agentrouter.org";
        for (const name of ["credential", "username", "password", "user_id", "script_path", "checkin_path"]) delete values[name];
      }
      else if (values.adapter === "anyrouter-script") { values.auth_mode = "script"; delete values.credential; delete values.password; delete values.username; }
      else if (values.auth_mode === "password") delete values.credential;
      else { delete values.username; delete values.password; }
      if (values.adapter !== "agentrouter") delete values.login_provider;
      const result = await api("/api/sites/save", values);
      if (site) siteBalances.delete(site.id);
      modal.close();
      toast(values.adapter === "agentrouter" && !result.site?.has_credential ? "站点账号已保存。点击「连接已有 Chrome」接入会话，登录成功后会自动保存。" : "站点账号已保存。");
      await refresh({ silent: true });
    });
    const siteTypes = [["newapi", "NewAPI 签到接口"], ["chatflows", "ChatFlowsAI 每日签到"], ["wududu", "wududu"], ["anyrouter", "AnyRouter 每日签到"], ["agentrouter", "AgentRouter（GitHub / Linux DO 登录）"]];
    const authTypes = [["chrome", chatflowsChromeLabel], ["cookie", "Cookie 会话"], ["bearer", "访问令牌（Bearer）"], ["password", "用户名和密码"], ["oauth", "第三方官网登录"]];
    if (site?.adapter === "anyrouter-script") {
      siteTypes.push(["anyrouter-script", "AnyRouter 已关联的旧脚本"]);
      authTypes.push(["script", "沿用已有脚本凭据"]);
    }
    const authField = field("认证方式", "auth_mode", { value: data.auth_mode || "cookie", options: authTypes });
    const userField = field("用户 ID（如站点要求）", "user_id", { value: data.user_id, placeholder: "New-Api-User 对应的数字 ID" });
    const grid = append(el("div", "form-grid"), field("站点 / 账号名称", "name", { value: data.name, placeholder: "例如 ChatFlowsAI · 主账号", required: true }), field("站点类型", "adapter", { value: data.adapter, options: siteTypes }), field("站点地址", "base_url", { type: "url", value: data.base_url, placeholder: "https://example.com", required: true, full: true }), authField, userField);
    const providerField = field("官网登录方式", "login_provider", { value: data.login_provider || "github", options: [["github", "GitHub"], ["linuxdo", "Linux DO"]], help: "每个账号单独保存。保存后在账号卡片中登录，无需填写第三方账号密码。" });
    const credentialField = field("Cookie / 访问令牌", "credential", { type: "password", placeholder: site ? "留空保留已保存凭据" : "保存在本机加密存储中", full: true, help: "只填写此站点的凭据。站点会话过期后需要更新。" });
    const usernameField = field("用户名", "username", { value: data.username, placeholder: site ? "留空保留已保存用户名" : "站点登录用户名" });
    const passwordField = field("密码", "password", { type: "password", placeholder: site ? "留空保留已保存密码" : "站点登录密码" });
    const checkinPathField = field("签到接口路径", "checkin_path", { value: data.checkin_path || "/api/user/checkin", placeholder: "/api/user/checkin", help: "自定义站点可填写其提供的签到接口路径。" });
    const scriptField = site?.adapter === "anyrouter-script" && pathField("现有脚本路径", "script_path", "anyrouter_script", { value: data.script_path, placeholder: "已有 AnyRouter 脚本目录中的 run.cjs", full: true, help: "复用原脚本的五账号凭据与账本；仅本机 08:00 后运行。保存后点击签到才执行。" });
    const timezoneField = field("签到日时区", "timezone", { value: data.timezone || "Asia/Shanghai", required: true, help: "按该时区判断是否已签到。" });
    append(grid, providerField, credentialField, usernameField, passwordField, scriptField, checkinPathField, timezoneField);
    const auth = $("[name=auth_mode]", grid);
    const baseUrl = $("[name=base_url]", grid);
    let previousAdapter = data.adapter;
    let otherBaseUrl = fixedSiteOrigins[data.adapter] || isOfficialAnyRouter(data) ? "" : data.base_url || "";
    const accountHelp = notice("");
    function updateAuth() {
      const adapter = $("[name=adapter]", grid).value;
      const scriptMode = adapter === "anyrouter-script";
      const oauthMode = adapter === "agentrouter";
      const chatflows = adapter === "chatflows";
      baseUrl.readOnly = !!fixedSiteOrigins[adapter];
      if (baseUrl.readOnly) baseUrl.value = fixedSiteOrigins[adapter];
      const officialAnyRouter = isOfficialAnyRouter({adapter, base_url: baseUrl.value});
      auth.querySelector('option[value="chrome"]').disabled = !chatflows;
      auth.querySelector('option[value="cookie"]').disabled = chatflows;
      const scriptOption = auth.querySelector('option[value="script"]');
      if (scriptOption) scriptOption.disabled = !scriptMode;
      auth.querySelector('option[value="password"]').disabled = officialAnyRouter || (adapter !== "anyrouter" && !chatflows);
      auth.querySelector('option[value="oauth"]').disabled = !oauthMode;
      for (const option of auth.options) option.hidden = option.disabled;
      if (scriptMode) auth.value = "script";
      else if (oauthMode) auth.value = "oauth";
      else if (auth.selectedOptions[0]?.disabled) auth.value = officialAnyRouter ? "bearer" : chatflows ? "chrome" : "cookie";
      const passwordMode = auth.value === "password";
      providerField.hidden = !oauthMode;
      $("select", providerField).disabled = !oauthMode;
      credentialField.hidden = passwordMode || scriptMode || oauthMode || auth.value === "chrome";
      usernameField.hidden = !passwordMode || scriptMode || oauthMode;
      passwordField.hidden = !passwordMode || scriptMode || oauthMode;
      if (scriptField) {
        scriptField.hidden = !scriptMode;
        $("input", scriptField).required = scriptMode;
        $("input", scriptField).disabled = !scriptMode;
      }
      const pathInput = $("input", checkinPathField);
      if (officialAnyRouter) pathInput.value = "/api/user/checkin";
      else if (adapter === "anyrouter" && pathInput.disabled) pathInput.value = "/api/user/sign_in";
      checkinPathField.hidden = scriptMode || officialAnyRouter || oauthMode || chatflows;
      userField.hidden = scriptMode || oauthMode || chatflows;
      pathInput.disabled = checkinPathField.hidden;
      $("input", userField).disabled = userField.hidden;
      timezoneField.hidden = scriptMode || chatflows;
      $("input", timezoneField).disabled = timezoneField.hidden;
      authField.hidden = scriptMode || oauthMode;
      const sameAccount = site?.adapter === adapter && site.auth_mode === auth.value && site.base_url === baseUrl.value.replace(/\/+$/, "");
      for (const field of [credentialField, usernameField, passwordField]) {
        const input = $("input", field);
        input.disabled = field.hidden;
        input.required = !field.hidden && !sameAccount;
      }
      usernameField.firstChild.textContent = chatflows ? "官网登录邮箱" : "用户名";
      $("input", usernameField).type = chatflows ? "email" : "text";
      $("input", usernameField).placeholder = sameAccount ? "留空保留已保存账号" : chatflows ? "官网注册邮箱" : "站点登录用户名";
      credentialField.firstChild.textContent = chatflows ? "官网登录令牌" : officialAnyRouter && auth.value === "bearer" ? "站点访问令牌" : "Cookie / 访问令牌";
      $("input", credentialField).placeholder = sameAccount ? "留空保留已保存凭据" : "保存在本机加密存储中";
      $("input", passwordField).placeholder = sameAccount ? "留空保留已保存密码" : "站点登录密码";
      if (chatflows) {
        const help = {
          chrome: "签到和查询余额会在单独的 Chrome 窗口打开官网，沿用当前登录的账号。如果登录已过期，请先在日常使用的 Chrome 中通过 Linux DO 登录 ChatFlowsAI。",
          password: "请填写 ChatFlowsAI 的注册邮箱和密码。",
          bearer: "先在浏览器登录 ChatFlowsAI，再打开开发者工具 → 应用 → 本地存储，在本站域名下复制 auth_token 的值。官网登录令牌过期后请在此更新。",
        };
        accountHelp.textContent = help[auth.value];
      } else if (officialAnyRouter && auth.value === "bearer") {
        accountHelp.textContent = "在 AnyRouter 官网「个人设置 → 安全 → 个人访问令牌」创建令牌，勾选 profile:read、wallet:read 和 wallet:write。可填写用户 ID 供软件核对身份。";
      } else {
        accountHelp.textContent = oauthMode ? "保存后点击「连接已有 Chrome」，使用本地连接组件接入所选账号。官网要求授权或验证时，请在打开的登录窗口完成操作。会话保存后可用于每日签到。" : "站点要求验证码或浏览器登录时，请按签到记录中的提示处理。奖励以站点返回的数据为准。";
      }
    }
    auth.addEventListener("change", updateAuth);
    $("[name=base_url]", grid).addEventListener("input", updateAuth);
    $("[name=adapter]", grid).addEventListener("change", () => {
      const adapter = $("[name=adapter]", grid).value;
      $("input", checkinPathField).value = "/api/user/checkin";
      const wasPreset = fixedSiteOrigins[previousAdapter] || previousAdapter === "anyrouter";
      const isPreset = fixedSiteOrigins[adapter] || adapter === "anyrouter";
      if (!wasPreset && isPreset) otherBaseUrl = baseUrl.value;
      if (wasPreset && !isPreset) baseUrl.value = otherBaseUrl;
      if (adapter === "anyrouter") {
        baseUrl.value = anyRouterOrigin;
        auth.value = "bearer";
      } else if (adapter === "chatflows") {
        auth.value = "chrome";
      } else if (previousAdapter === "anyrouter" && auth.value === "bearer") {
        auth.value = "cookie";
      }
      if (previousAdapter !== adapter) {
        for (const field of [credentialField, usernameField, passwordField]) $("input", field).value = "";
      }
      previousAdapter = adapter;
      updateAuth();
    });
    updateAuth();
    append(form, grid, accountHelp, footer);
    openModal(site ? "编辑站点账号" : "添加站点账号", "每个账号单独保存，支持同站点多账号。", form);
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
    openModal("删除签到站点账号", "确认要移除这个签到账号吗？", form);
  }

  function openSite(site) {
    if (window.pywebview?.api?.open_checkin_site) return window.pywebview.api.open_checkin_site(site.id);
    const url = new URL(site.base_url);
    if (url.protocol !== "https:" && url.protocol !== "http:") throw new Error("站点地址无效。");
    if (site.adapter === "wududu" || isOfficialAnyRouter(site)) url.pathname = "/profile";
    else if (site.adapter === "chatflows" && url.origin === fixedSiteOrigins.chatflows) url.pathname = "/custom/daily-checkin";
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
    append(content, kv(facts, "key-values event-detail"), notice("服务商返回的模型名称是其声明，无法据此独立验证底层模型。未知强度不会根据推理 Token 数量推断。"), append(el("div", "modal-actions"), button("关闭", closeModal, "button primary")));
    openModal("调用详情", "分别展示请求参数、转发路由与响应数据。", content);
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
        const detail = append(el("div", "modal-body-text"), el("p", "", "导入结果"), el("pre", "code-block", JSON.stringify(result, null, 2)), append(el("div", "modal-actions"), button("关闭", closeModal, "button primary")));
        openModal("日志导入统计", "无法解析的记录不会补造模型或用量数据。", detail);
      } else modal.close();
      await refresh({ silent: true });
    });
    append(form, field("日志来源", "source", { value: "codex", options: [["codex", "Codex 会话日志"], ["antigravity", "Antigravity 官方日志"]] }), el("div", "small-meta", " "), pathField("会话目录或日志文件（可选）", "path", () => form.elements.source.value === "antigravity" ? "antigravity_log" : "codex_log", { placeholder: "留空使用所选客户端的默认目录", help: "只读导入；重复导入会按记录去重。" }), notice("导入历史日志可获取已记录的模型、思考强度和 Token；日志未包含的服务端响应信息保持未知。"), footer);
    openModal("导入客户端历史", "读取本机已有会话日志，不会向模型服务商发起请求。", form);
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
    append(form, field("精确模型 ID", "model", { value: model, placeholder: "与日志中的模型名一致", required: true }), el("h3", "", "美元 / 百万 Token"), append(el("div", "prices-grid"), field("输入", "input", { type: "number", value: price.input, placeholder: "USD" }), field("缓存输入", "cached_input", { type: "number", value: price.cached_input, placeholder: "USD" }), field("输出", "output", { type: "number", value: price.output, placeholder: "USD" })), notice("会话日志使用此价目表计算 API 等价费用，不能视为订阅账单。请依据你使用的服务商当前报价填写。"), footer);
    openModal("模型价格", "价格由你维护；未填写的字段保持未知。", form);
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
    "antigravity-mcp": "Antigravity MCP 备份",
    "devin-mcp": "Devin MCP 备份",
  };

  async function loadBackups() {
    if (!token) return;
    const result = await api("/api/backups");
    const backups = arr(result.backups || result.items || result);
    replace("#backup-list", backups.length ? backups.map((backup) => append(el("div", "backup-row"), append(el("div"), el("h3", "", backupKindLabels[backup.kind] || backup.kind || backup.name || "配置备份"), el("p", "", `${date(backup.timestamp || backup.created_at)} · ${backup.id}`)), button("恢复…", () => restoreDialog(backup), "button"))) : empty("尚无配置备份", "执行账号切换时会自动创建备份。"));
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
    openModal("恢复配置备份", "备份凭据不会在工作台中展示。", content);
  }

  $$("[data-page]").forEach((node) => node.addEventListener("click", () => navigate(node.dataset.page)));
  $("#codex-menu").addEventListener("click", () => {
    if ($("#codex-submenu").hidden && currentPage !== "codex-cli") navigate("codex");
    else expandCodexMenu($("#codex-submenu").hidden);
  });
  $("#checkin-menu").addEventListener("click", () => {
    if ($("#checkin-submenu").hidden && currentPage !== "checkin-auto") navigate("checkin");
    else expandCheckinMenu($("#checkin-submenu").hidden);
  });
  function selectContentTab(selected) {
    for (const tab of $$("[role=tab]", selected.closest("[role=tablist]"))) {
      const active = tab === selected;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      document.getElementById(tab.getAttribute("aria-controls")).hidden = !active;
    }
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
  $("#usage-clear-period").addEventListener("click", () => {
    $("#usage-period").value = "all";
    notifyUsageRange();
  });
  $("#usage-whole-days").addEventListener("change", switchUsageDayMode);
  for (const id of ["usage-from", "usage-to"]) $("#" + id).addEventListener("input", notifyUsageRange);
  document.addEventListener("usage-range-change", () => changeUsagePage(1));
  $("#usage-search").addEventListener("input", () => changeUsagePage(1, 225));
  initUsageFilters();
  $("#backups-refresh-button").addEventListener("click", (event) => busy(event.currentTarget, loadBackups, "刷新中").catch(showError));
  $("#sa-settings-button").addEventListener("click", () => subagentSettingsDialog());
  $("#sa-dispatch-button").addEventListener("click", () => subagentDispatchDialog());
  $("#sa-endpoint-add-button").addEventListener("click", () => subagentEndpointDialog());
  $("#sa-domain-policy-button").addEventListener("click", () => subagentDomainPoliciesDialog());
  $("#sa-pool-add-button").addEventListener("click", () => subagentEndpointDialog());
  $("#sa-pipeline-new-tpl-button")?.addEventListener("click", () => pipelineTemplateDialog(null));
  $("#sa-pipeline-start-button")?.addEventListener("click", () => pipelineStartDialog(null));
  $("#sa-pipeline-new-method-button")?.addEventListener("click", () => pipelineTemplateDialog(subagentsState.researchPipelines.method_paper_template));
  $("#sa-pipeline-clear-button")?.addEventListener("click", (event) => busy(event.currentTarget, async () => {
    const res = await api("/api/subagents/pipelines/clear-finished", {});
    if (res.research_pipelines) subagentsState.researchPipelines = res.research_pipelines;
    renderSubagents();
    toast(res.message);
  }, "清理中").catch(showError));
  $("#sa-clear-finished-button").addEventListener("click", (event) => busy(event.currentTarget, async () => {
    const res = await api("/api/subagents/clear-finished", {});
    toast(res.message);
    await loadSubagents();
  }, "清理中").catch(showError));
  $("#sa-mcp-rotate-button").addEventListener("click", (event) => busy(event.currentTarget, async () => {
    const res = await api("/api/subagents/mcp/rotate-key", {});
    subagentsState.mcp = res.status;
    state.subagent_mcp = res.status;
    renderSubagents();
    toast(res.message, "warning");
  }, "重置中").catch(showError));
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
  setInterval(() => { if (!document.hidden) refresh({ silent: true }); }, 15000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refresh({ silent: true });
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
