"use strict";

// Built with dashboard helpers so all external strings remain text nodes.
window.createModelChecks = function ({ $, el, append, replace, tag, button, date, number, notice,
  api, openModal, modalForm, navigate }) {
  const endpoint = "/api/model-checks";
  const target = $("#mc-target"), model = $("#mc-model"), effort = $("#mc-effort");
  const mode = $("#mc-mode"), anchor = $("#mc-anchor"), compare = $("#mc-compare"), repeat = $("#mc-repeat");
  const protocolNames = { responses: "Responses", chat: "Chat Completions", gemini: "Gemini", anthropic: "Messages" };
  const modes = { fingerprint: "模型指纹", capability: "推理能力", both: "指纹与能力" };
  const clients = { codex: "Codex", antigravity: "Antigravity", claude: "Claude", dsh: "DeepSeek Harness" };
  const routeName = t => [t.kind === "node" ? "节点池" : "服务商", clients[t.client], t.name].filter(Boolean).join(" · ");
  let targets = [], records = [], timer, generation = 0;
  const current = () => targets.find(t => t.id === target.value);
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
      if (seq === generation && Array.isArray(data.rows)) routes(data);
    } catch {
      if (seq === generation) replace("#mc-route-summary", "近期路由核对 · 刷新失败，保留上次记录");
    }
  }

  function updatePlan() {
    const t = current();
    const capability = mode.value !== "fingerprint";
    const canCompare = capability && ["medium", "high", "xhigh", "max"].includes(effort.value)
      && t?.efforts.includes("low");
    $("#mc-cap-options").hidden = !capability;
    compare.disabled = !canCompare;
    if (!canCompare) compare.checked = false;
    $("#mc-compare-hint").textContent = canCompare ? "随机排列同题的两档请求，比较正确数与推理用量。" : "选择 medium 或更高强度可加测 low 档。";
    const count = ((mode.value !== "capability" ? 3 : 0) + (capability ? (compare.checked ? 12 : 6) : 0)) * (repeat.checked ? 3 : 1);
    $("#mc-start").disabled = !t || !!t.disabled || !model.value;
    $("#mc-plan").textContent = !targets.length ? "暂无 API 线路" : !t ? "请选择有效线路" :
      t.disabled || ("最多 " + count + " 次请求 · 消耗站点额度");
    $("#mc-limit").textContent = !targets.length ? "请先添加 API 服务商或独立公益站节点。" :
      "每次输出上限 4,096 Token。强度支持以接口为准，检测不会更改当前配置。";
    return count;
  }

  function updateAnchors() {
    const t = current();
    const compatible = records.filter(r => r.state === "completed" && r.suite === 1 && r.capability?.total === 6
      && r.protocol === t?.protocol && r.model === model.value && r.effort === effort.value);
    const last = compatible.find(r => r.identity === t?.identity);
    options(anchor, [["", "生成新题 · 不引用历史"], ...compatible.map(r => [r.id,
      date(r.timestamp) + " · " + r.name + " · " + score(r.capability)])], last?.id || "");
    updatePlan();
  }

  function updateTarget(keep) {
    const t = current();
    $("#mc-protocol").textContent = protocolNames[t?.protocol] || "—";
    options(model, (t?.models || []).map(m => [m, m]), keep ? model.value : t?.model);
    options(effort, [["", "接口默认"], ...(t?.efforts || []).map(e => [e, e])], keep ? effort.value : t?.effort);
    updateAnchors();
    if (!keep) report(records.find(r => r.identity === t?.identity && r.model === model.value && r.effort === effort.value));
  }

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

  function report(r) {
    const overview = $("#mc-report");
    if (!r) {
      replace("#mc-badge");
      overview.replaceChildren(
        section(title("模型指纹"), note("通过三组数字序列，与本地 Dubias 参考库比对，查看最相近的型号。")),
        section(title("推理能力与降智监测"), note("用六道可核对答案的题目测试表现。选取历史记录可复用同一组题，也可加测低档，观察不同推理强度下的差异。")),
        section(title("判断依据"), note("型号、参数和答题表现分别展示。检测仅覆盖所选 API 线路，无法验证每次客户端请求的实际后端。")));
      return;
    }
    const ok = r.state === "completed";
    replace("#mc-badge", tag(ok ? "已完成" : r.state === "failed" ? "未完成" : "已停止", ok ? "good" : "warn"));
    const observed = [...new Set(r.routes.map(e => e.model).filter(Boolean))];
    const mismatches = r.routes.filter(e => e.effort && e.reported && e.effort !== e.reported).length;
    const details = r.routes.map(e => row(el("span", "", e.step),
      note("返回 " + (e.model || "未报告") + " · 强度 " + (e.reported || "未报告") + " · 推理 Token " + number(e.reasoning))));
    replace("#mc-report",
      section(row(el("strong", "", r.name), note(date(r.timestamp))),
        note([r.model, r.effort || "接口默认", protocolNames[r.protocol], modes[r.mode]].join(" · ")),
        r.message && notice(r.message, "warning")),
      r.fingerprint && fingerprint(r.fingerprint),
      r.capability && capability(r.capability, r.comparison),
      section(title("线路与用量"), note("上游报告型号　" + (observed.join("、") || "未报告")),
        r.model_difference && notice("返回型号与所选型号不同，请先核实模型别名和版本映射。", "warning"),
        mismatches ? notice(mismatches + " 次返回强度与请求不同，请核对线路配置。", "warning") : null,
        note("已应答 " + r.done + "/" + r.planned + " · 已报告输入 " + number(r.input_tokens) + " / 输出 " + number(r.output_tokens) + " Token"),
        details.length && fold("逐次返回信息", ...details)));
  }

  function history() {
    $("#mc-count").textContent = "本机保存最近 100 轮 · 已记录 " + records.length + " 轮";
    replace("#mc-history", records.length ? records.map(r => {
      const view = button(null, () => {
        report(r);
        $(".mc-results").scrollIntoView({ block: "nearest" });
      }, "mc-history-row");
      return append(view, el("span", "", date(r.timestamp)), el("strong", "", r.name),
        el("span", "", r.model + " · " + (r.effort || "默认")),
        el("span", "", modes[r.mode]), el("span", "", r.capability ? score(r.capability) :
          r.fingerprint?.status === "inconclusive" ? "证据不足" : r.fingerprint?.candidates[0]?.model || "—"),
        r.state !== "completed" ? tag(r.state === "failed" ? "未完成" : "已停止", "warn") :
          r.comparison?.review ? tag("建议复测", "warn") : tag("查看 ›"));
    }) : note("还没有检测记录。"));
  }

  function progress(active) {
    $("#mc-fields").disabled = !!active;
    if (!active) return replace("#mc-progress");
    const cancel = button(active.cancelling ? "等待当前请求结束" : "停止检测", async (_, b) => {
      b.disabled = true;
      try { progress((await api(endpoint + "/cancel", { id: active.id })).active); }
      finally { b.disabled = false; }
    }, "button compact");
    cancel.disabled = active.cancelling;
    const meter = el("progress");
    meter.max = active.planned;
    meter.value = active.done;
    meter.setAttribute("aria-label", "本轮检测进度");
    replace("#mc-progress", title(active.name + " · " + active.model),
      note("第 " + active.round + "/" + active.rounds + " 轮 · " + active.step +
        (active.due ? " · " + date(active.due) : " · " + active.done + "/" + active.planned)), meter, cancel);
  }

  function leave() {
    ++generation;
    clearTimeout(timer);
  }

  function poll(seq, active) {
    clearTimeout(timer);
    if (seq !== generation || !active) return;
    timer = setTimeout(async () => {
      try {
        const res = await api(endpoint + "/progress");
        if (seq !== generation) return;
        if (!res.active || res.latest !== (records[0]?.id || null)) return open(null, true);
        progress(res.active);
        poll(seq, res.active);
      } catch (error) {
        if (seq === generation) {
          replace("#mc-alert", notice(error.message, "warning"));
          poll(seq, active);
        }
      }
    }, active.due ? 10000 : 1500);
  }

  async function open(id, latest = false) {
    leave();
    const seq = generation;
    $("#mc-fields").disabled = true;
    try {
      const data = await api(endpoint);
      if (seq !== generation) return;
      const previous = target.value;
      targets = data.targets;
      records = data.history;
      const preferred = id || data.active?.target || previous || targets.find(t => !t.disabled)?.id;
      options(target, targets.map(t => [t.id, routeName(t) +
        (t.disabled ? "（不可用）" : "")]), preferred);
      if (preferred && target.value !== preferred) target.selectedIndex = -1;
      replace("#mc-alert", data.warning && notice(data.warning, "warning"),
        preferred && !current() && notice("所选线路已移除或停用，请重新选择。", "warning"));
      updateTarget(!id && previous && previous === target.value);
      routes(data.routes);
      history();
      if (latest) report(records[0]);
      else if (!id) report(records.find(r => r.identity === current()?.identity && r.model === model.value && r.effort === effort.value));
      progress(data.active);
      poll(seq, data.active);
    } catch (error) {
      if (seq === generation) replace("#mc-alert", notice(error.message, "danger"));
    }
  }

  target.addEventListener("change", () => updateTarget(false));
  for (const input of [model, effort]) input.addEventListener("change", () => {
    updateAnchors();
    report(records.find(r => r.identity === current()?.identity && r.model === model.value && r.effort === effort.value));
  });
  for (const input of [mode, compare, repeat]) input.addEventListener("change", updatePlan);
  $("#mc-refresh").addEventListener("click", () => open());
  $("#mc-start").addEventListener("click", () => {
    const t = current();
    if (!t || t.disabled) return;
    const body = { target: t.id, identity: t.identity, model: model.value, effort: effort.value,
      mode: mode.value, compare: compare.checked, repeat: repeat.checked, requests: updatePlan(),
      anchor: mode.value === "fingerprint" ? "" : anchor.value };
    const { form, footer } = modalForm("确认并开始", async (_, modal) => {
      const res = await api(endpoint + "/start", body);
      modal.close();
      if (!$("#page-model-checks").hidden) {
        leave();
        progress(res.active);
        poll(generation, res.active);
      }
    });
    form.append(note([routeName(t), body.model, body.effort || "接口默认", modes[body.mode]].join(" · ")),
      note(body.compare ? "每轮用相同的六道题加测 low 档。" : "本次不加测 low 档。"),
      note(body.repeat ? "共 3 轮，每轮结束 30 分钟后复测。最小化后仍会运行，退出软件即停止。" : "仅运行一轮。"),
      note("只向所选 API 发送测试题。每次最多请求 4,096 个输出 Token，按该线路实际计费。"), footer);
    openModal("确认模型检测", "最多发送 " + body.requests + " 次请求，可能产生费用或消耗公益站额度。", form, { warning: true });
  });
  return { open, leave, refreshRoutes };
};
