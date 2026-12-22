"use strict";

// Built with dashboard helpers so all external strings remain text nodes.
window.createModelChecks = function ({ $, el, append, replace, tag, button, date, number, notice,
  api, openModal, modalForm, navigate }) {
  const endpoint = "/api/model-checks";
  const target = $("#mc-target"), model = $("#mc-model"), effort = $("#mc-effort");
  const platform = $("#mc-platform"), fetchButton = $("#mc-fetch"), fetchStatus = $("#mc-fetch-status");
  const mode = $("#mc-mode"), anchor = $("#mc-anchor"), compare = $("#mc-compare"), repeat = $("#mc-repeat");
  const protocolNames = { responses: "Responses", chat: "Chat Completions", gemini: "Gemini", anthropic: "Messages" };
  const modes = { availability: "模型可用性", fingerprint: "模型指纹", capability: "推理能力", both: "指纹与能力" };
  const clients = { codex: "Codex", antigravity: "Antigravity", claude: "Claude CLI", dsh: "DeepSeek Harness" };
  const platforms = { codex_cli: "Codex Exec CLI", codex_terminal: "Codex CLI（可见终端）", gemini_cli: "Gemini CLI", api: "API 直连" };
  const cliWarning = "请确认服务商允许检测，使用 CLI 仍可能触发风控。";
  const terminalHint = "每题会打开独立终端。若提示访问临时目录，选 Open restricted。若提示更换模型，选 Use existing model。每题限时 2 分钟。";
  const limit = "每次最多请求 4,096 个输出 Token。";
  const single = () => mode.value === "availability";
  const singleHint = "只向所选模型发送一道路径优化题。单次检测仍可能触发服务商风控。";
  const routeName = t => [clients[t.client], t.name].filter(Boolean).join(" · ");
  const platformName = r => platforms[r.platform || "api"];
  let targets = [], records = [], timer, generation = 0;
  let catalog = [], fetching = false, fetchVersion = 0;
  const current = () => targets.find(t => t.id === target.value);
  const selectedPlatform = () => current()?.platforms.find(p => p.id === platform.value);
  const matches = r => (r.platform || "api") === platform.value && r.protocol === selectedPlatform()?.protocol
    && r.model === model.value && r.effort === effort.value;
  const showSelected = () => report(records.find(r => r.target === target.value && r.identity === current()?.identity &&
    matches(r) && (r.mode === "availability") === single()));
  const note = message => el("p", "mc-note", message);
  const title = text => el("h3", "", text);
  const row = (...nodes) => append(el("div", "mc-row"), nodes);
  const section = (...nodes) => append(el("div", "mc-section"), nodes);
  const fold = (name, ...nodes) => append(el("details", "mc-fold"), el("summary", "", name), nodes);
  const score = c => c ? c.correct + " / " + c.total : "—";
  const options = (control, pairs, value) => {
    control.replaceChildren(...pairs.map(([id, label]) => new Option(label, id)));
    if (pairs.some(([id]) => id === value)) control.value = value;
  };

  function routes(info) {
    const { total, different, unknown, rows } = info;
    replace("#mc-route-summary", el("strong", "", "近期路由核对"),
      tag(total + " 次成功调用"), different ? tag(different + " 次有差异", "warn") : null,
      unknown ? tag(unknown + " 次信息不全") : null,
      el("span", "mc-note", "被动监测 · 不消耗额度"));
    replace("#mc-routes",
      note("从最近 200 条调用中核对代理与调度的成功记录，最多展示 12 条，差异优先。上游别名、快照版本或参数映射均可能产生差异。"),
      rows.map(r => section(
        row(el("strong", "", r.name || "未命名线路"), note(date(r.timestamp)),
          r.status === "different" ? tag(r.fields.join("、") + "有差异", "warn") :
            r.status === "unknown" ? tag("信息不全") : tag("已报告字段一致", "good")),
        note("请求 " + (r.requested || "—") + " → 转发 " + (r.sent || "—") + " → 返回 " + (r.model || "未报告") +
          (r.effort ? "　强度 " + r.effort + " → " + (r.reported || "未报告") : "")))),
      button("查看调用明细", () => navigate("usage"), "button subtle compact"));
  }

  async function refreshRoutes() {
    const seq = generation;
    try {
      const data = await api(endpoint + "/routes", undefined, 10000);
      if (seq !== generation) return;
      if (Array.isArray(data.rows)) routes(data);
      if (data.targets && !$("#mc-fields").disabled) updateProviders(data.targets);
    } catch {
      if (seq === generation) replace("#mc-route-summary", "近期路由核对 · 刷新失败，保留上次记录");
    }
  }

  function updatePlan() {
    const t = current(), p = selectedPlatform();
    const capability = mode.value === "capability" || mode.value === "both";
    repeat.closest("label").hidden = repeat.disabled = single();
    anchor.disabled = !capability;
    if (single()) {
      repeat.checked = false;
      anchor.value = "";
    }
    const canCompare = capability && ["medium", "high", "xhigh", "max"].includes(effort.value)
      && p?.efforts.includes("low");
    $("#mc-cap-options").hidden = !capability;
    compare.disabled = !canCompare;
    if (!canCompare) compare.checked = false;
    $("#mc-compare-hint").textContent = canCompare ? "随机排列同题的两档请求，比较正确数与推理用量。" : "选择 medium 或更高强度可加测 low 档。";
    const count = single() ? 1 :
      ((mode.value !== "capability" ? 3 : 0) + (capability ? (compare.checked ? 12 : 6) : 0)) * (repeat.checked ? 3 : 1);
    fetchButton.disabled = !t || !!t.disabled || fetching;
    fetchButton.textContent = fetching ? "获取中…" : "获取模型";
    $("#mc-start").disabled = !p || !!t?.disabled || !model.value || fetching;
    $("#mc-plan").textContent = !targets.length ? "暂无客户端服务商" : !t ? "请选择服务商" :
      t.disabled ? "本地受限 · " + t.disabled : !p ? "请选择测试平台" : "最多 " + count + " 次请求 · 消耗服务商额度";
    $("#mc-limit").textContent = !targets.length ? "请先在客户端页面添加服务商并配置 API 密钥。" :
      !p ? "" : single() ? singleHint + limit : limit + (p.id === "api" ? "仅测试允许直连接口的服务商。" : cliWarning);
    return count;
  }

  function updateAnchors(keep = false) {
    const t = current();
    const compatible = records.filter(r => r.state === "completed" && r.suite === 1 && r.capability?.total === 6
      && matches(r));
    const last = compatible.find(r => r.identity === t?.identity);
    options(anchor, [["", "生成新题 · 不引用历史"], ...compatible.map(r => [r.id,
      date(r.timestamp) + " · " + r.name + " · " + score(r.capability)])], keep ? anchor.value : last?.id || "");
    updatePlan();
  }

  function updatePlatform(level, keep = false) {
    const p = selectedPlatform();
    $("#mc-protocol").textContent = protocolNames[p?.protocol] || "—";
    $("#mc-platform-hint").textContent = !p ? "" : p.id === "api" ? "直接请求服务商接口，不启动客户端。" :
      (p.id === "codex_terminal" ? terminalHint : "优先沿用节点池设置。") +
      "Agent Switch 过滤本机 CLI 的上下文后转发，失败后不会切换到 API 直连。「获取模型」会单独直查服务商目录。";
    options(effort, [["", "平台默认"], ...(p?.efforts || []).map(e => [e, e])], level);
    updateAnchors(keep);
  }

  function updateModels(selected) {
    const t = current();
    const saved = catalog.length && t?.configured_models || t?.models || [];
    const ids = new Set([...saved, ...catalog]);
    options(model, [...ids].map(m => [m, m]), selected);
    recent();
  }

  function updateTarget(keep, active, previous) {
    const t = current();
    if (!keep) {
      ++fetchVersion;
      fetching = false;
      catalog = [];
      fetchStatus.textContent = "";
    }
    const running = active && active.target === t?.id ? active : null;
    if (running && Object.hasOwn(modes, running.mode)) mode.value = running.mode;
    const choices = Object.keys(platforms).filter(id => t?.platforms.some(p => p.id === id));
    const followDefault = keep && previous.platform === platform.value && t.platform !== "api";
    const selected = running?.platform || (keep && !followDefault ? platform.value : t?.platform);
    options(platform, choices.map(id => [id, platforms[id] + (id === t.platform ? " · 默认" : "")]),
      selected);
    if (keep && platform.value !== selected) platform.selectedIndex = -1;
    updateModels(running?.model || (keep ? model.value : t?.model));
    updatePlatform(running?.effort ?? (keep ? effort.value : t?.effort), keep);
    showSelected();
  }

  fetchButton.addEventListener("click", async () => {
    const t = current();
    if (!t || t.disabled || fetching) return;
    const version = ++fetchVersion;
    fetching = true;
    fetchStatus.textContent = "";
    updatePlan();
    try {
      const data = await api(endpoint + "/models", { target: t.id, identity: t.identity }, 30000);
      if (version !== fetchVersion) return;
      if (!data.models?.length) {
        fetchStatus.textContent = "服务商未返回模型，已保留原列表。";
        return;
      }
      catalog = [...new Set(data.models)];
      const previous = model.value;
      updateModels(previous);
      if (model.value !== previous) {
        updateAnchors();
        showSelected();
      }
      fetchStatus.textContent = "目录返回 " + catalog.length + " 个模型。仅列出候选，尚未发起检测。";
    } catch (error) {
      if (version === fetchVersion) fetchStatus.textContent = error.message;
    } finally {
      if (version === fetchVersion) {
        fetching = false;
        updatePlan();
      }
    }
  });

  function fingerprint(f) {
    const status = { match: "接近声明型号", different: "其他候选更接近", inconclusive: "证据不足" };
    const candidates = f.candidates.slice(0, 3).map(item => {
      const meter = el("meter");
      meter.min = 0;
      meter.max = 1;
      meter.value = item.score;
      meter.setAttribute("aria-label", item.model + " 相似度");
      return append(el("div", "mc-candidate"), el("span", "", item.model), meter,
        el("span", "", item.score.toFixed(3)));
    });
    return section(row(title("模型指纹"), tag(status[f.status], f.status === "different" ? "warn" : "neutral")),
      note(f.detail), ...candidates, note(f.bank + " · 有效样本 " + f.valid + "/3。相似度仅用于库内排序，不代表真实身份概率。"));
  }

  function capability(c, change) {
    const rows = c.items.map(task => row(el("span", "", task.label),
      tag(task.correct ? "通过" : task.correct === false ? "未通过" : "无结果", task.correct ? "good" : "neutral"),
      c.low_total ? tag("low " + (task.low_correct ? "通过" : task.low_correct === false ? "未通过" : "无结果")) : null));
    const body = section(row(title("推理能力"), tag("答对 " + score(c), "purple"),
      c.low_total ? tag("low 档 " + c.low_correct + " / " + c.low_total) : null));
    if (change) {
      body.append(row(tag(change.review ? "建议复测" : "同题对照", change.review ? "warn" : "neutral"),
        note("相比 " + change.name + "（" + date(change.timestamp) + "）" +
          (change.delta ? (change.delta < 0 ? "少答对 " : "多答对 ") + Math.abs(change.delta) + " 题" : "正确数相同"))));
    }
    body.append(fold("查看各题表现", ...rows), note("6 道短题仅作抽测。题型、缓存和输出限制都会影响结果。"));
    if (c.low_total) {
      body.append(row(title("推理强度对照"), tag(c.pairs + " 对有效用量", c.status === "similar" ? "warn" : "neutral")),
        note("推理 Token 中位数　目标档 " + number(c.main_median) + "　low 档 " + number(c.low_median)),
        note(c.detail));
    }
    return body;
  }

  function outcome(r) {
    if (r.state === "cancelled") return ["已停止", "neutral"];
    if (r.state !== "completed") {
      const { stage, http_status: code } = r.failure || {};
      const labels = { local: "本题未发出", network: "连接异常", response: "响应不完整",
        client: "客户端未完成", internal: "检测异常", http: "HTTP 请求未通过" };
      if (stage === "http" && code) return ["HTTP " + code + (code >= 500 ? " 服务异常" : " 请求被拒"), "warn"];
      return [labels[stage] || "未完成", "warn"];
    }
    if (r.mode !== "availability") return ["已完成", "good"];
    if (typeof r.availability?.correct !== "boolean") return ["结果不详", "neutral"];
    if (r.model_difference) return ["已应答 · 型号不符", "warn"];
    if (!r.routes.some(e => e.model)) return ["已应答 · 型号未报告", "neutral"];
    return r.availability.correct ? ["本次可用", "good"] : ["已应答 · 未通过", "warn"];
  }

  function elapsed(r) {
    if (!Number.isFinite(r.elapsed_ms)) return "";
    return r.elapsed_ms < 1000 ? r.elapsed_ms + " 毫秒" : (r.elapsed_ms / 1000).toFixed(1) + " 秒";
  }

  function viewRecord(r, className) {
    return button(null, () => {
      if (!$("#mb-pane").hidden) return report(r, true);
      report(r);
      $(".mc-results").scrollIntoView({ block: "nearest" });
    }, className);
  }

  function recent() {
    const same = $("#mc-same-model").checked;
    const selectedModels = new Set(Array.from(model.options, option => option.value));
    const seen = new Set(), rows = [];
    // History is newest first. Keep only tests made with the current endpoint and credential revision.
    for (const r of records) {
      if (r.mode !== "availability" || r.state === "cancelled" || (same && model.value !== r.model)) continue;
      const t = targets.find(t => t.id === r.target && t.identity === r.identity);
      const p = t?.platforms.find(p => p.id === (r.platform || "api") && p.protocol === r.protocol);
      if (!p || (r.effort && !p.efforts.includes(r.effort))) continue;
      const key = JSON.stringify([t.id, r.model, p.id, r.effort]);
      if (seen.has(key)) continue;
      seen.add(key);
      const view = viewRecord(r, "mc-recent-row");
      view.title = "查看检测报告";
      const route = [routeName(t), platformName(r), r.effort || "平台默认"];
      if (t.disabled) route.push("当前本地受限");
      else if (!(t.id === target.value ? selectedModels.has(r.model) : t.models.includes(r.model))) route.push("当前列表未列出");
      rows.push(append(view, el("strong", "", r.model), tag(...outcome(r)),
        el("span", "mc-note", route.join(" · ")), el("span", "mc-note", date(r.timestamp))));
    }
    replace("#mc-recent-list", rows.length ? rows : note(same ? "当前模型暂无单题实测记录。" :
      "当前服务商配置暂无单题实测记录。获取模型目录不会验证可用性。"));
  }

  function report(r, dialog = false) {
    const overview = dialog ? el("div", "mb-detail") : $("#mc-report");
    if (!r) {
      replace("#mc-badge");
      if (single()) {
        overview.replaceChildren(section(title("尚无本配置的单题结果"),
          note("选择服务商、模型和平台，确认后检测一次。收到回答后会核对标准答案和上游报告的型号。"),
          note("一次答对只代表本次请求成功，无法证明模型身份或长期稳定性。")));
        return;
      }
      overview.replaceChildren(
        section(title("模型指纹"), note("通过三组数字序列，与本地 Dubias 参考库比对，查看最相近的型号。")),
        section(title("推理能力与降智监测"), note("用六道可核对答案的题目测试表现。选取历史记录可复用同一组题，也可加测低档，观察不同推理强度下的差异。")),
        section(title("判断依据"), note("型号、参数和答题表现分别展示。结果仅反映所选服务商和测试平台的本次表现，无法验证每次客户端请求的实际后端。")));
      return;
    }
    const ok = r.state === "completed";
    const badge = tag(...outcome(r));
    if (!dialog) replace("#mc-badge", badge);
    const observed = [...new Set(r.routes.map(e => e.model).filter(Boolean))];
    const mismatches = r.routes.filter(e => e.effort && e.reported && e.effort !== e.reported).length;
    const details = r.routes.map(e => row(el("span", "", e.step),
      note("返回 " + (e.model || "未报告") + " · 强度 " + (e.reported || "未报告") + " · 推理 Token " + number(e.reasoning))));
    overview.replaceChildren();
    append(overview,
      section(row(el("strong", "", r.name), note([date(r.timestamp), elapsed(r)].filter(Boolean).join(" · "))),
        note([r.model, r.effort || "平台默认", platformName(r), protocolNames[r.protocol], modes[r.mode]].join(" · ")),
        ok && r.availability && row(title(r.availability.label), r.availability.correct ? tag("答对", "good") : tag("未通过", "warn")),
        ok && r.availability && note(r.availability.correct ? "单题结果只反映本次调用，不能证明真实型号或长期稳定性。" :
          "已收到回答，答案错误或格式不符。不能据此判断站点不可用。"),
        r.state === "failed" && r.failure?.stage === "local" && note("本题在本地停止，未转发给服务商，无法据此判断模型可用性。"),
        r.state === "failed" && ["response", "client"].includes(r.failure?.stage) &&
          note((r.failure.http_status ? "已收到 HTTP " + r.failure.http_status + " 响应，" : "") +
            (r.failure.stage === "client" ? "客户端未完成本题。" : "未获得可完整评分的回答。")),
        r.state === "failed" && !r.failure && note("记录未注明失败阶段，无法判断请求是否到达服务商。"),
        r.state === "cancelled" && note("停止检测不代表服务商失效。"),
        r.message && notice(r.message, "warning")),
      r.fingerprint && fingerprint(r.fingerprint),
      r.capability && capability(r.capability, r.comparison),
      (r.routes.length || r.input_tokens != null || r.output_tokens != null) && section(title("线路与用量"), note("上游报告型号　" + (observed.join("、") || "未报告")),
        r.model_difference && notice("返回型号与所选型号不同，请先核实模型别名和版本映射。", "warning"),
        mismatches ? notice(mismatches + " 次返回强度与请求不同，请核对线路配置。", "warning") : null,
        note("已应答 " + r.done + "/" + r.planned + " · 已报告输入 " + number(r.input_tokens) + " / 输出 " + number(r.output_tokens) + " Token"),
        details.length && fold("逐次返回信息", ...details)));
    if (dialog) openModal("检测报告", "", [badge, overview]);
  }

  function history() {
    $("#mc-count").textContent = "本机保存最近 100 轮 · 已记录 " + records.length + " 轮";
    replace("#mc-history", records.length ? records.map(r => {
      const view = viewRecord(r, "mc-history-row");
      return append(view, el("span", "", date(r.timestamp)), el("strong", "", r.name),
        el("span", "", [r.model, r.effort || "默认", platformName(r)].join(" · ")),
        el("span", "", modes[r.mode]), el("span", "", r.mode === "availability" ? outcome(r)[0] : r.capability ? score(r.capability) :
          r.fingerprint?.status === "inconclusive" ? "证据不足" : r.fingerprint?.candidates[0]?.model || "—"),
        r.state !== "completed" && r.mode !== "availability" ? tag(...outcome(r)) :
          r.comparison?.review ? tag("建议复测", "warn") : tag("查看 ›"));
    }) : note("还没有检测记录。"));
  }

  const batch = window.createModelBatch({ $, el, append, button, tag, note, date, options, api, modalForm,
    openModal, modes, platforms, clients, routeName, outcome, elapsed, limit, terminalHint,
    view: r => report(r, true), refresh: () => open(), started(res) {
      if ($("#page-model-checks").hidden) return;
      leave();
      progress(res.active, res.batch);
      poll(generation, res.active);
    }
  });

  function progress(active, currentBatch) {
    batch.progress(active, currentBatch);
    $("#mc-fields").disabled = !!active;
    if (!active) return replace("#mc-progress");
    const cancel = button(active.cancelling ? "等待当前请求结束" : "停止检测", async (_, b) => {
      b.disabled = true;
      try {
        const res = await api(endpoint + "/cancel", { id: active.id });
        progress(res.active, res.batch);
      }
      finally { b.disabled = false; }
    }, "button compact");
    cancel.disabled = active.cancelling;
    if (active.batch) {
      cancel.id = "mb-cancel";
      replace("#mc-progress", batch.progressLine(active, cancel));
      return;
    }
    const meter = el("progress");
    meter.max = active.planned;
    meter.value = active.done;
    meter.setAttribute("aria-label", "本轮检测进度");
    replace("#mc-progress", title([active.name, active.model, platformName(active)].join(" · ")),
      note("第 " + active.round + "/" + active.rounds + " 轮 · " + active.step +
        (active.due ? " · " + date(active.due) : " · " + active.done + "/" + active.planned)), meter, cancel);
  }

  function leave() {
    ++generation;
    ++fetchVersion;
    fetching = false;
    clearTimeout(timer);
  }

  function poll(seq, active) {
    clearTimeout(timer);
    if (seq !== generation || !active) return;
    timer = setTimeout(async () => {
      try {
        const res = await api(endpoint + "/progress");
        if (seq !== generation) return;
        if (!res.active || (!res.active.batch && res.latest !== (records[0]?.id || null))) return open(null, true);
        progress(res.active, res.batch);
        poll(seq, res.active);
      } catch (error) {
        if (seq === generation) {
          replace("#mc-alert", notice(error.message, "warning"));
          poll(seq, active);
        }
      }
    }, active.due ? 10000 : 1500);
  }

  function updateProviders(items, id, active, force = false) {
    const providers = [...new Map(items.filter(t => t.id.startsWith("provider:")).map(t => [t.id, t])).values()];
    const order = Object.keys(clients);
    providers.sort((a, b) => order.indexOf(a.client) - order.indexOf(b.client));
    if (!force && JSON.stringify(targets) === JSON.stringify(providers)) return;
    const previous = current();
    targets = providers;
    batch.sources(targets, records);
    const preferred = id || active?.target || previous?.id || targets.find(t => !t.disabled)?.id;
    options(target, targets.map(t => [t.id, routeName(t) + (t.disabled ? "（本地受限）" : "")]), preferred);
    $(".mc-removed")?.remove();
    if (preferred && target.value !== preferred) {
      target.selectedIndex = -1;
      $("#mc-alert").append(notice("所选服务商已移除，请重新选择。", "warning mc-removed"));
    }
    const keep = !id && previous && previous.id === target.value && previous.identity === current()?.identity;
    if (!force && keep && JSON.stringify(previous) === JSON.stringify(current())) return recent();
    updateTarget(keep, active, previous);
  }

  async function open(id, latest = false) {
    leave();
    const seq = generation;
    $("#mc-fields").disabled = true;
    batch.loading();
    if (id) $("#mc-single-tab").click();
    try {
      const data = await api(endpoint);
      if (seq !== generation) return;
      records = data.history;
      if (data.active && !latest) $(data.active.batch ? "#mb-tab" : "#mc-single-tab").click();
      replace("#mc-alert", data.warning && notice(data.warning, "warning"));
      updateProviders(data.targets, id, data.active, true);
      routes(data.routes);
      history();
      if (latest && records[0] && records[0].identity === current()?.identity && matches(records[0])) report(records[0]);
      progress(data.active, data.batch || null);
      poll(seq, data.active);
    } catch (error) {
      if (seq === generation) replace("#mc-alert", notice(error.message, "danger"));
    }
  }

  target.addEventListener("change", () => {
    $(".mc-removed")?.remove();
    updateTarget(false);
  });
  platform.addEventListener("change", () => {
    updatePlatform(effort.value);
    showSelected();
  });
  for (const input of [model, effort]) input.addEventListener("change", () => {
    updateAnchors();
    if (input === model) recent();
    showSelected();
  });
  mode.addEventListener("change", () => {
    updateAnchors();
    showSelected();
  });
  $("#mc-same-model").addEventListener("change", recent);
  for (const input of [compare, repeat]) input.addEventListener("change", updatePlan);
  $("#mc-refresh").addEventListener("click", () => open());
  $("#mc-start").addEventListener("click", () => {
    const t = current();
    if (!t || t.disabled || !selectedPlatform() || fetching || !model.value) return;
    const requests = updatePlan();
    const body = { target: t.id, identity: t.identity, platform: platform.value, model: model.value, effort: effort.value,
      mode: mode.value, compare: compare.checked, repeat: repeat.checked, requests,
      anchor: anchor.disabled ? "" : anchor.value };
    const { form, footer } = modalForm("确认并开始", async (_, modal) => {
      const res = await api(endpoint + "/start", body);
      modal.close();
      if (!$("#page-model-checks").hidden) {
        leave();
        progress(res.active);
        poll(generation, res.active);
      }
    });
    form.append(note([routeName(t), platformName(body), body.model, body.effort || "平台默认", modes[body.mode]].join(" · ")),
      ...(body.platform === "codex_terminal" ? [note(terminalHint)] : []),
      note(single() ? "只发送一道路径优化题，不加测、不自动复测。单次请求也可能触发服务商风控。" :
        (body.compare ? "每轮用相同的六道题加测 low 档。" : "本次不加测 low 档。") +
        (body.repeat ? "共 3 轮，每轮结束 30 分钟后复测。最小化后仍会运行，退出软件即停止。" : "仅运行一轮。")),
      note((body.platform === "api" ? "仅测试允许直连接口的服务商。" :
        cliWarning + "失败后不会改用 API 直连。") + limit), footer);
    openModal("确认模型检测", "最多发送 " + body.requests + " 次请求，可能产生费用或消耗服务商额度。", form, { warning: true });
  });
  return { open, leave, refreshRoutes };
};
