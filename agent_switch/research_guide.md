# Agent Switch 科研流水线

本指南由 Agent Switch 通过 MCP 提供，无需安装专用 Skill。只有主会话可以登记、派工、接续、重试和验收。子节点只执行获派步骤。用户仅要求讨论、评估或查进度时，不启动科研任务。

## 接手项目

1. 读项目规则和已有资产。用 `research_status(workspace_dir=论文工作区绝对路径)` 查项目，再按 `task_id` 查版本、审稿意见、原作业和在途流水线。先核实主稿、代码、数据与实验授权，避免重复派工。工作区间的私有资料、修改和结果分开处理。
2. 活动任务由持有 `task_id` 和 `lead_key` 的原主会话接续。凭据丢失时回原会话查找，或由用户中止旧任务。私钥只放在主控工具参数中，禁止发给子节点或写入文件、进度与回复。
3. 新任务用 `research_open(workspace_dir=..., goal=...)` 登记。可提供 `name, venue, kind, language, manuscript_filename, code_workspace_dir, conventions, experiment_protocol` 和本次的 `resources, focus, stop_condition, deadline`。按北京时间核对跨日截止时间。重新确认本次边界，旧授权不沿用。仅用 CPU 时设 `cpu_only=true`，主会话及外部作业也要遵守。解除限制时同步资源要求和开关。用户明确允许本地提交才设 `allow_git_commit=true`，推送与投稿另需授权。

## 一次派发，静默等待

1. 派工前确定目标、输入、产物、证据要求和停止条件。将已授权且顺序明确的工作合为一条 `execution_mode="autonomous"` 流水线。例如已授权审稿、返修和复核时，一次传入三个阶段，由 Agent Switch 传递结果。只在需要决策的位置设置检查点。沿用已选模板的模式和显式检查点。确需逐阶段判断时选 `stage_by_stage`。下一轮由主 Agent 决定。
2. 单条用 `pipeline_run(wait=true)` 或 `pipeline_resume(wait=true)`。派发后立即暂停主模型，保持会话和工具连接。等待期间不并行改稿、检索、编译、查看子节点、定时汇报或另开工作。除用户新指令外，等到完成、失败、中止、明确交接、授权变化或截止事件再决策。
3. **外层调用也必须阻塞。** 若宿主支持 `yield_time_ms`，发起等待和取回结果均选足够长的时长，例如 1200000 毫秒或宿主允许的最大值。若返回运行中的工具句柄，长等待原句柄。不要用毫秒级短等待、固定间隔轮询或独立定时唤醒。支持工具内部循环时，在同一次工具执行中续等正常超时，遇到事件、用户中止或断线即退出。
4. 仅等待超时且仍在运行时，用原 ID 调用 `pipeline_status(pipeline_id=..., wait=true)` 续等，不重派。只有用户要求快照或断线恢复时才用 `wait=false` 查询一次。断线先核实原作业和状态，不自动重启。
5. 并行工作优先用同一阶段的 `parallel=true`，只并行互不干扰的步骤。多条独立流水线用 `wait=false` 派完后立即 `research_wait(pipeline_ids=[...], wait_all=true)` 合并接收正常交付。交接、失败、中止或任务截止会提前返回。保留已收结果，仅续等 `pending_ids`。确需逐条处理时省略 `wait_all`。独立子节点用 `subagent_wait(run_ids=[...])`。外部实验使用本地监督，保留作业标识。
6. 换站、同会话重连和满足完成条件的只读缺项由流水线内部处理。运行中不重复派发。交付时检查 `stage_warnings` 和实际产物，缺项不能作为已验证的证据。

## 选择任务

- 派工、接续、取消、上报和多条等待都带 `task_id`、`lead_key`。先用 `pipeline_list` 查模板和策略，按 `research.types` 中的 ID 选择步骤。默认省略节点，按需用 `node_order` 限定允许的节点和顺序。模型默认继承类型策略。关联同一模型方案的任务自动同步候选顺序，各自保留权限和附加要求。模板或步骤已手动指定模型时，在策略允许范围内按保存的顺序尝试，同一节点的不同模型可穿插排列。不得擅自改模板、扩大候选范围或提升权限。
- 一个问题用 `task_type` 和 `topic`。按返回的 `types` 选任务 ID。撰写或大段重写用 `writing`，保留原意的润色用 `polish`。独立审稿、审计优先用 `permission_mode="workspace_read"`。只提供授权材料，不让子节点操作 Git 或再次派工。
- 普通审稿用一个 `review` 步骤。需要多份意见时再增加步骤。若要求不同来源，分别限定节点并核对实际执行节点。并行阶段等各项结束，默认 `completion_policy="all"`。全只读且已知最低要求时，可用 `any` 或 `minimum` 配合 `min_success` 自动继续。各项都必需时保留 `all`。只有必须由主控判断结果组合时才用 `collect`，至少一项成功后交接。
- 需要落实审稿意见时用 `revision`。已有意见时在 `topic` 中提供意见原文或文件路径、目标稿件和修改范围。需要先审后改时，将 `review`、`revision` 分成前后两个阶段，按需再接 `final`。返修一次后继续下一阶段，未解决的意见交主 Agent 判断。只要求审稿时保持只读。
- 临时组合多步时传 `stages`。每步指定 `task_type` 即可，`module_id` 默认为 `custom_task`。例如一次派发 `[{"title":"证据核验","steps":[{"task_type":"audit","permission_mode":"workspace_read"}]},{"title":"独立复审","steps":[{"task_type":"review","permission_mode":"workspace_read"}]}]`。临时派工优先采用节点策略的当前附加要求。仅在必须由主 Agent 处理结果后才能继续时设 `checkpoint_after=true`。
- 按模板派发时传 `template_id`，省略顶层 `task_type` 和 `stages`。步骤采用模板中保存的附加要求，清空后保持为空。`template_id="method_paper"` 运行可编辑的「方法论文自主科研」，初始按类型顺序每类一个阶段，保存后按用户设置执行。派工前核对全部阶段与授权范围。
- 专项任务按实际模板库匹配「实验结果增强」「参考文献更新」「单个章节重写」「理论保证增强」或「图片增强」。在 `topic` 中写清输入文件、目标范围和验收条件。实验要说明数据使用范围及预算，改写要唯一定位章节或段落，制图要标明图号与输出要求。
- 旧版七阶段流程须显式传 `workflow="method_paper"`，或在接手现稿时传 `start_mode="existing"`、相对主稿路径和明确的 `takeover_scopes`。未获准实验时只在 `text, figures, review` 中选，不能用 `auto`。未获提交授权时保持 `git_commit=false`。写作、绘图、实验可按项目需要使用已有专业工具。

任务用途会随模板和临时派工发给子代理。每步省略 `skill_bindings` 时跟随当前节点策略，默认推荐和可选项缺失时跳过。按需单独设置，例如 `"skill_bindings":[{"name":"paper-workflow","required":true,"modules":["06-review/MODULE.md"]}]`。模块相对 Skill 根目录，入口 `SKILL.md` 自动包含。`[]` 清空步骤选择。用途或附加要求中明确写的“调用 xxx 技能”仍检查可用性。

必需项缺失、站点不允许或未收齐阅读回执时，向主会话说明原因。不要擅自取消必需项或绕过站点规则。回执只证明子代理取得了各文件的回执，仍需验收产物。缺回执的任务可能已写入文件，重试前先检查工作区。

## 收到事件

- `awaiting_agent` 时核对 `last_result`、实际文件、证据和授权。需要接续时用 `pipeline_resume`，传 `pipeline_id`、本次一次性 `handoff_id` 和具体 `steering_note`。常规决策由主 Agent 处理。需要用户授权时用 `research_update(status="waiting_user", action=具体问题)` 并询问，答复后恢复 `status="lead"`。
- 失败先区分节点故障、证据变化、轮数上限与科学目标未达成。核实已写入的文件和独立作业，再决定修复、重试或结束。用户中止后不再派工或自动恢复。截止后禁止新开和重跑，用 `research_wait(drain=true, ...)` 等在途工作收尾。独立作业和监视器另行核对。
- 先看 `last_result.step_results`。并行阶段失败后用原 ID 调 `pipeline_resume`，省略 `from_stage` 以复用有效成果。在交接处只补失败项时带 `retry_failed=true` 和当次交接凭据，补跑完成后重新核对。补充指令只给尚未执行的任务。仅在确需整段重做时指定 `from_stage`，不得与 `retry_failed` 同用。
- 完成或带警告完成时验收实际结果，逐条核对审稿意见与可复现证据。项目允许且仍有实质改进空间时再规划下一轮。用 `research_update` 记录重要变化、版本、产物、完整未解决问题和必要的 `pipeline_id`，用户改变要求时同步约束。全部解决时传 `issues=[]`。按既定停止条件收尾，所有在途工作结束并核对最终交付后用 `status="completed"` 与 `summary` 结束科研任务。
