"use strict";

// Each checked row binds a saved provider revision to one model. Search and pagination only change visibility.
window.createModelBatch = function ({ $, el, append, button, tag, note, date, options, api, modalForm, openModal,
  modes, platforms, clients, routeName, outcome, elapsed, limit, terminalHint, view, refresh, started }) {
  const mode = $("#mb-mode"), platform = $("#mb-platform"), effort = $("#mb-effort");
  const search = $("#mb-search"), site = $("#mb-site"), filter = $("#mb-filter");
  const start = $("#mb-start"), all = $("#mb-all"), clear = $("#mb-clear"), fetchModels = $("#mb-fetch");
  const rows = $("#mb-rows"), message = $("#mb-message"), counts = $("#mb-count");
  const costs = {availability: 1, fingerprint: 3, capability: 6, both: 9};
  const pageSize = 100;
  const selected = new Set();
  const key = item => JSON.stringify([item.target, item.identity, item.model]);
  const exact = item => JSON.stringify([key(item), item.platform || "api", item.effort]);
  let targets = [], records = [], entries = [], visible = [], page = 0;
  let latest = null, active = null, submitted = null, loading = true, fetching = false;
  const locked = () => loading || !!active || fetching;
  const chosen = () => entries.filter(row => selected.has(row.id) && !row.reason);
  const passed = r => r?.state === "completed" && r.availability?.correct === true &&
    !r.model_difference && r.routes.some(e => e.model);

  options(mode, Object.entries(modes), "availability");
  options(platform, [["default", "跟随各站点默认"], ...Object.entries(platforms)], "default");
  options(effort, [["", "平台默认"], ...["none", "minimal", "low", "medium", "high", "xhigh", "max"].map(e => [e,e])], "");

  function sources(items, history) {
    targets = items;
    records = history;
    options(site, [["", "全部服务商"], ...targets.map(t => [t.id, routeName(t)])], site.value);
    rebuild(true);
  }

  function rebuild(checkRevision = false) {
    const old = new Map(entries.map(row => [row.id, row.item.platform]));
    const reports = new Map(), batchItems = new Map();
    for (const r of records) {
      if (r.mode === mode.value && r.state !== "cancelled" && !reports.has(exact(r))) reports.set(exact(r), r);
    }
    if (latest?.mode === mode.value) {
      for (const item of latest.items) {
        const k = exact(item), previous = reports.get(k);
        batchItems.set(k, item);
        if (item.report && item.state !== "cancelled" &&
            (!previous || previous.batch_id === latest.id || item.report.timestamp > previous.timestamp))
          reports.set(k, item.report);
      }
    }
    entries = [];
    const valid = new Set();
    for (const t of targets) {
      const method = platform.value === "default" ? t.platform : platform.value;
      const p = t.platforms.find(x => x.id === method);
      const reason = t.disabled || (!p ? "平台不兼容" :
        effort.value && !p.efforts.includes(effort.value) ? "不支持该强度" : "");
      for (const model of new Set(t.models)) {
        const item = {target:t.id, identity:t.identity, model, platform:method, effort:effort.value};
        const id = key(item), k = exact(item), batchItem = batchItems.get(k);
        const state = active?.batch ? batchItem?.state : undefined;
        const report = ["queued","running"].includes(state) ? null : reports.get(k);
        const row = {id, item, t, reason, report, state, batchItem, method:platforms[method] || "—"};
        entries.push(row);
        if (!reason && (!checkRevision || !old.has(id) || old.get(id) === method)) valid.add(id);
      }
    }
    const before = selected.size;
    if (!active?.batch) {
      for (const id of selected) if (!valid.has(id)) selected.delete(id);
      if (selected.size < before) message.textContent = "已取消勾选 " + (before - selected.size) +
        " 个配置已变化、受限或与当前设置不兼容的组合。";
    }
    const hasBatch = entries.some(row => row.batchItem);
    $("#mb-filter option[value=batch]").disabled = !hasBatch;
    if (!hasBatch && filter.value === "batch") filter.value = "";
    summary();
    draw();
  }

  function matches(row) {
    const r = row.report;
    switch (filter.value) {
      case "batch": return !!row.batchItem;
      case "selected": return selected.has(row.id);
      case "passed": return passed(r);
      case "answered": return r?.state === "completed";
      case "failed": return r?.state === "failed";
      case "untested": return !r && !row.state;
      case "blocked": return !!row.reason;
      default: return true;
    }
  }

  function draw() {
    const words = search.value.trim().toLowerCase().split(/\s+/);
    visible = entries.filter(row => {
      if ((site.value && site.value !== row.t.id) || !matches(row)) return false;
      const value = (routeName(row.t) + " " + row.item.model).toLowerCase();
      return words.every(word => value.includes(word));
    });
    const pages = Math.max(1, Math.ceil(visible.length / pageSize));
    page = Math.min(page, pages - 1);
    $("#mb-pages").hidden = pages === 1;
    $("#mb-page").textContent = "第 " + (page + 1) + " / " + pages + " 页";
    $("#mb-prev").disabled = page === 0;
    $("#mb-next").disabled = page === pages - 1;
    const empty = $("#mb-empty");
    empty.hidden = visible.length > 0;
    empty.textContent = !targets.length ? "请先在客户端中添加服务商和模型。" : "没有匹配的组合，请调整筛选条件。";
    rows.replaceChildren(...visible.slice(page * pageSize, (page + 1) * pageSize).map(render));
    controls();
  }

  function render(row) {
    const {t, id, item, reason} = row;
    const {report:r, state} = filter.value === "batch" ? row.batchItem : row;
    const tr = el("tr");
    tr.dataset.target = t.id;
    tr.dataset.model = item.model;
    const box = el("input");
    box.type = "checkbox";
    box.setAttribute("aria-label", routeName(t) + " · " + item.model);
    box.disabled = !!reason || locked();
    box.checked = selected.has(id);
    tr.classList.toggle("is-selected", box.checked);
    box.addEventListener("change", () => {
      if (box.checked) selected.add(id);
      else selected.delete(id);
      tr.classList.toggle("is-selected", box.checked);
      if (filter.value === "selected") draw();
      else controls();
    });
    tr.addEventListener("click", e => {
      if (!box.disabled && !e.target.closest("input,button") && !window.getSelection()?.toString()) box.click();
    });
    const result = el("td");
    const waiting = {queued:"等待中", running:"测试中", skipped:"未执行", cancelled:"已停止"};
    if (r) {
      const link = button(null, () => view(r), "mb-report");
      const status = outcome(r);
      if (r.state === "completed" && r.mode !== "availability") {
        if (r.model_difference) status.splice(0, 2, "型号有差异", "warn");
        else if (r.capability) status[0] = "答对 " + r.capability.correct + " / " + r.capability.total;
        else if (r.fingerprint?.status === "inconclusive") status.splice(0, 2, "证据不足", "neutral");
      }
      link.title = "查看检测报告";
      link.append(tag(...status));
      result.append(link, el("small", "", date(r.timestamp)));
    } else if (waiting[state]) {
      result.append(tag(waiting[state], state === "running" ? "purple" : "neutral"));
    } else if (!reason) result.append(el("span", "mc-note", "未测试"));
    if (reason) result.append(el("small", "mb-blocked", reason));
    return append(tr, append(el("td", "mb-pick"), box),
      append(el("td"), el("strong", "", t.name), el("small", "", clients[t.client] || t.client)),
      el("td", "mb-model", item.model), el("td", "", row.method), result,
      el("td", "mb-duration", r && elapsed(r) || "—"));
  }

  function controls() {
    const busy = locked();
    const permitted = visible.filter(row => !row.reason);
    const found = permitted.filter(row => selected.has(row.id)).length;
    const n = selected.size;
    all.disabled = busy || !permitted.length;
    all.checked = found > 0 && found === permitted.length;
    all.indeterminate = found > 0 && found < permitted.length;
    clear.disabled = busy || !n;
    start.disabled = busy || !n;
    $("#mb-settings").disabled = busy;
    const t = targets.find(x => x.id === site.value);
    fetchModels.disabled = busy || !t || !!t.disabled;
    fetchModels.textContent = fetching ? "获取中…" : "获取模型";
    fetchModels.title = t ? "直查 " + t.name + " 的模型目录，不修改配置" : "先筛选一家服务商，再直查其模型目录";
    const cost = costs[mode.value];
    $("#mb-hint").textContent = "逐项测试 · 每项 " + cost + " 次请求 · " +
      (mode.value === "availability" ? "发送一道路径优化题" : "不自动复测") + " · 可能消耗额度";
    counts.textContent = "已选 " + n + " 项 · 最多 " + (n * cost) + " 次请求";
    $("#mb-total").textContent = new Set(visible.map(row => row.t.id)).size + " 个站点 · " + visible.length + " 个组合";
    $("#mb-selection").textContent = n > found ? "另有 " + (n - found) + " 项已选但不在筛选结果中" :
      "表头全选筛选范围内的 " + permitted.length + " 个可选项" + (visible.length > pageSize ? "（含其他页）" : "");
    $("#mb-filter option[value=passed]").disabled = mode.value !== "availability";
  }

  function summary() {
    const box = $("#mb-summary");
    box.hidden = !latest || latest.mode !== mode.value || latest.state === "running";
    if (box.hidden) return;
    const items = latest.items, count = state => items.filter(i => i.state === state).length;
    const passedCount = items.filter(i => passed(i.report)).length;
    box.replaceChildren(el("strong", "", (latest.state === "cancelled" ? "上批已停止" : "上批已结束") +
      " · " + items.length + " 项"), tag("已完成 " + count("completed")),
      tag("失败 " + count("failed"), count("failed") ? "warn" : "neutral"));
    if (mode.value === "availability") box.append(tag("本次可用 " + passedCount, passedCount ? "good" : "neutral"));
    if (count("skipped") || count("cancelled")) box.append(tag("停止或未执行 " + (count("skipped") + count("cancelled"))));
  }

  function progress(next, batch) {
    loading = false;
    const restore = next?.batch && active?.id !== next.id;
    active = next;
    if (batch !== undefined) latest = batch;
    if (restore && latest) {
      mode.value = latest.mode;
      if (next.id !== submitted) {
        const defaults = new Map(targets.map(t => [t.id, t.platform]));
        const method = latest.items[0].platform;
        platform.value = latest.items.every(i => i.platform === method) &&
          latest.items.some(i => defaults.get(i.target) !== method) ? method : "default";
      }
      effort.value = latest.items[0].effort;
      selected.clear();
      for (const item of latest.items) selected.add(key(item));
      filter.value = "batch";
      search.value = site.value = message.textContent = "";
      page = 0;
      $(".mb-scroll").scrollTop = 0;
    }
    rebuild();
  }

  function progressLine(job, cancel) {
    const items = latest?.items || [];
    const complete = items.filter(item => ["completed", "failed"].includes(item.state)).length;
    const failed = items.filter(item => item.state === "failed").length;
    const meter = el("progress");
    meter.max = items.length || 1;
    meter.value = complete;
    meter.setAttribute("aria-label", "已处理的测试组合");
    return append(el("div", "mb-live"),
      append(el("div"), el("strong", "", "批量测试 " + complete + " / " + items.length + " · 失败 " + failed),
        note([job.name, job.model, job.step, job.done + "/" + job.planned].join(" · ")), meter), cancel);
  }

  function resetPage() {
    page = 0;
    $(".mb-scroll").scrollTop = 0;
    draw();
  }
  search.addEventListener("input", resetPage);
  for (const control of [site, filter]) control.addEventListener("change", resetPage);
  for (const control of [mode, platform, effort]) control.addEventListener("change", () => {
    if (filter.value === "batch" || (filter.value === "passed" && mode.value !== "availability")) filter.value = "";
    message.textContent = "";
    page = 0;
    rebuild();
  });
  for (const [id, delta] of [["#mb-prev", -1], ["#mb-next", 1]]) {
    $(id).addEventListener("click", () => {
      page += delta;
      $(".mb-scroll").scrollTop = 0;
      draw();
    });
  }
  clear.addEventListener("click", () => {
    selected.clear();
    if (["batch", "selected"].includes(filter.value)) filter.value = "";
    resetPage();
  });
  all.addEventListener("change", () => {
    for (const row of visible) if (!row.reason) {
      if (all.checked) selected.add(row.id);
      else selected.delete(row.id);
    }
    draw();
  });

  fetchModels.addEventListener("click", async () => {
    const t = targets.find(t => t.id === site.value);
    if (locked() || !t || t.disabled) return;
    fetching = true;
    message.textContent = "";
    draw();
    try {
      const data = await api("/api/model-checks/models", {target:t.id, identity:t.identity}, 30000);
      if (!$("#page-model-checks").hidden) await refresh();
      if (t.id === site.value && targets.some(x => x.id === t.id && x.identity === t.identity)) {
        message.textContent = data.models?.length ? "已获取 " + new Set(data.models).size +
          " 个模型。目录仅供选择，尚未发起测试。" : "没有获取到模型，保留原列表。";
      }
    } catch (error) {
      if (t.id === site.value) message.textContent = error.message;
    } finally {
      fetching = false;
      draw();
    }
  });

  start.addEventListener("click", () => {
    const chosenRows = chosen();
    if (locked() || !chosenRows.length) return;
    const items = chosenRows.map(row => row.item);
    const requests = items.length * costs[mode.value];
    const body = {mode:mode.value, items, requests};
    const { form, footer } = modalForm("确认并测试", async (_, modal) => {
      const res = await api("/api/model-checks/batch", body);
      modal.close();
      submitted = res.active.id;
      started(res);
    });
    const list = el("ol", "mb-confirm");
    for (const { t, item, method } of chosenRows) {
      list.append(append(el("li"), el("strong", "", routeName(t) + " · " + item.model),
        note(method + " · " + (item.effort || "平台默认"))));
    }
    const count = items.filter(item => item.platform === "api").length;
    form.append(note(modes[body.mode] + " · 依次测试以下所有勾选项，包含筛选隐藏的组合。单项失败后继续，停止后不再发出新请求。"),
      list, note((count ? count + " 项使用 API 直连。" : "") +
        "CLI 失败不自动改用直连。" + limit + "请确认各站点允许检测，仍可能触发风控。"));
    if (items.some(item => item.platform === "codex_terminal")) form.append(note(terminalHint));
    form.append(footer);
    openModal("确认批量测试", "已选 " + items.length + " 项，最多发送 " + requests +
      " 次请求，可能产生费用或消耗服务商额度。", form, {warning:true});
  });

  return {sources, progress, progressLine, loading() {
    loading = true;
    draw();
  }};
};
