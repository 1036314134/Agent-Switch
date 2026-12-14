---
name: research-iteration
description: 在 Agent Switch 中作为主 Agent 持续迭代论文、接手已有稿件、组织独立复审和补实验，或从上次科研任务恢复。适用于用户要求自主推进的研究，单次咨询、只读评估或仅讨论方案时不启动。
---

# 论文持续迭代

仅在主会话使用本技能。子代理只返回所派工作的结果，不登记科研任务，不自行派工。用户要求先讨论或拍板时先停在方案阶段。获得执行授权后，自行处理研究方向内的日常决策。只有影响科学结论、范围或权限且无法自行核实的分歧才交给用户。

## 接手项目

- 使用 Agent Switch 的 MCP 工具。若只有旧工具，请提示用户重新连接新版服务。不要改用界面、定时唤醒或另一个会话反复开工。
- 读项目规则和现有资产，用 `research_status(workspace_dir=论文工作区绝对路径)` 核对项目、上次版本与未解决问题。论文与代码可以分仓。核实当前主稿和证据，再决定从哪里继续。沿用项目约定，重新核实本次时间、算力、实验范围和 Git 授权。
- 同一任务已登记时用 `research_status(task_id=...)` 获取流水线及进展，先检查原作业和产物，避免重复派发。使用原主会话持有的 `task_id` 和 `lead_key`。若凭据丢失，回原会话找回或让用户中止原任务。不得代替用户绕过其他会话的控制权。
- 新任务用 `research_open` 登记 `workspace_dir` 和 `goal`。可登记项目字段 `name, venue, kind, language, manuscript_filename, code_workspace_dir, conventions, experiment_protocol` 及本次 `resources, cpu_only, focus, stop_condition, deadline`。要求仅用 CPU 时设 `cpu_only=true`，并核实主会话和外部作业也遵守。明确解除限制后同时更新资源要求和 `cpu_only=false`。相对时间按北京时间解析，跨日核对返回的日期。仅在用户明确允许时设置 `allow_git_commit`。本次允许本地提交不代表允许推送、投稿或公开材料。
- 私有 `lead_key` 只用于本次主 Agent 的工具参数。不要发给子代理、写入工作区、进度或聊天回复。用户说“继续上次”但上次任务已结束时，复核上次状态后登记新任务。

## 每轮如何决策

1. 确认贡献、目标读者、实证是否充分和当前最重要的缺口。已有论文可直接打磨指定部分。综述侧重文献覆盖、分类依据、来源和实证解释。方法论文侧重方法、代码与结果一致性。按需使用所在环境的论文写作、实验监督和绘图技能。
2. 你可以亲自写作、改稿、做实验和整合意见。需要独立视角时再发起短流水线。优先复用已经核实的代码、数据和检查点，遵循项目数据划分与实验授权。不同工作区的私有资料、修改和实验结果分开处理。
3. 在工作内容改变、外部实验需要等待、形成可核验版本或出现阻塞时用 `research_update` 上报 `action`。用户中途改变要求时立即同步对应字段。用 `version, summary, artifacts, issues` 记录本轮成果和完整待办列表，沿用未解决问题的原文，全部解决时传空数组。可附 `pipeline_id`。不用周期性汇报。
4. 根据证据逐条判断审稿意见，自己决定补实验、修改、复核或收窄结论。论文、图件或实证变化后针对改动独立复审。尊重主稿与证据的版本保护，避免主会话和子代理同时改同一文件。找不到原始依据时说明缺口，不补造结果。
5. 一条流水线完成或达到轮数上限后，检查总目标与剩余风险。仍有实质改进空间且在本次授权和预算内时自行继续。不要把子代理的通过意见直接当作可投稿结论。目标实现、到达约定的停止条件，或继续工作需要新增授权时结束当前循环。

## 派工与等待

- 每次派工、接续、取消、上报和多任务等待都带 `task_id`、`lead_key`。优先省略节点与模型，继承软件策略。可用 `pipeline_list` 检查策略和模板。不要为了临时任务改写用户模板或扩大候选范围。
- 单个问题用 `pipeline_run(task_type="review", topic="独立核对当前版本的核心主张和表格，给出原文位置和证据", ...)`。查看 `research_guide` 或 `research_status` 返回的 `types`，按用户设定的名称和用途选择任务 ID。论文撰写、大段重写使用 `writing`，保留原意的语言润色使用 `polish`。自定义模板可在 `custom_task` 步骤指定同一任务 ID。独立复审和交叉核验优先只读。限制只读时传 `permission_mode="workspace_read"`。只给执行者必要材料与范围，不让其操作 Git 或再次派工。
- 多个步骤可传 `stages`，例如 `[{"module_id":"custom_task","task_type":"audit","title":"代码复核","permission_mode":"workspace_read","checkpoint_after":true},{"module_id":"custom_task","task_type":"review","title":"独立复审","permission_mode":"workspace_read"}]`。需要根据第一步意见改稿时，在交接处整合修改后再派第二步。仅并行互不干扰的工作。
- 需要完整方法论文流程时指定 `template_id="method_paper"`。接手原稿传 `start_mode="existing"`、相对主稿路径和明确的 `takeover_scopes`。未获准实验时只选 `text, figures, review` 中需要的项，不能选 `auto`。未获提交授权时保持 `git_commit=false`。
- 单条任务用 `wait=true`，超时若仍运行就用同一 ID 的 `pipeline_status(wait=true)` 续等。有其他工作可做时异步派发，空闲后用 `research_wait(pipeline_ids=[...])` 等任一交接或结束，移出已处理的 ID。长实验保留原作业标识并使用本地监督。无需决策时静默等待。
- 收到 `awaiting_agent`，读取结果和实际产物，调用 `pipeline_resume`，传 `pipeline_id`、本次一次性 `handoff_id` 和针对性 `steering_note`。失败时区分等待超时、节点不可用、证据变化和科学目标未达成。先核对同一任务的状态，修复可恢复问题后再决定接续，不能自动重开用户已中止的工作。
- 到截止时间不再新开或重跑，只让当时在途的流水线完成正常交接。使用 `research_wait(drain=true, ...)` 等待收尾。收到取消立即停止后续工作，独立实验与监视器另行核对。
- 需要用户授权时用 `research_update(status="waiting_user", action=具体问题, ...)` 并直接询问。得到答复后恢复 `status="lead"`。核对最终版本、可复现性和真实遗留问题，全部在途工作结束后用 `research_update(status="completed", summary=核验结论, ...)` 结束整项任务，交付已验证文件及其适用范围。
