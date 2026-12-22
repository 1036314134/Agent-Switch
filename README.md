# Agent Switch

**在 Windows 上统一管理 AI 客户端的账号、模型和用量。**

Codex 桌面端可以保留个人账号，终端同时使用团队的 API。打开 Agent Switch，就能看到各客户端正在使用的服务商和模型、最近的调用记录以及预估费用。需要多个 Agent 协作时，还可以把代码审查、实验核验或论文返修分给不同的模型。

[**下载 Windows x64 便携版**](https://github.com/1036314134/Agent-Switch/releases/latest) · [快速开始](#快速开始) · [科研流水线](#科研流水线) · [常见问题](#常见问题) · [版本记录](https://github.com/1036314134/Agent-Switch/releases)

## 支持的客户端

| 客户端 | 可以做什么 | 第三方 API 协议 |
| --- | --- | --- |
| Codex App / CLI | 切换官方账号，分别配置桌面端和终端，在同一个模型菜单里选择多家服务商 | OpenAI Responses |
| Antigravity App / CLI | 切换 Google 账号，分别选择官方连接或第三方服务商 | OpenAI Chat Completions、Gemini 原生协议 |
| Claude CLI（Claude Code） | 切换服务商和认证方式，为不同模型系列指定模型 ID | Anthropic Messages、OpenAI Chat Completions |
| DeepSeek Harness | 预先配置服务商和默认模型，安装后即可使用 | OpenAI Chat Completions、OpenAI Responses、Anthropic Messages |

Codex 和 Antigravity 各自的桌面端与终端共享服务商列表，可以独立选择连接。Antigravity 两端都使用官方连接时，共用当前 Windows 用户的 Google 登录。Antigravity 桌面端接入第三方服务商需要 2.15.0 或更高版本。

## 快速开始

便携版适用于 Windows 10 / 11 x64，需要 .NET Framework 4.6.2 或更高版本和 [WebView2 Runtime](https://developer.microsoft.com/en-us/microsoft-edge/webview2/)，无需安装 Python。请另行安装要使用的 AI 客户端。

从[最新版本的下载列表](https://github.com/1036314134/Agent-Switch/releases/latest)中选择 Windows x64 便携包，完整解压后双击 **Agent Switch.exe**。保留同目录下的 `_internal` 和 `browser-extension` 文件夹。

### 给 Codex 终端单独配置 API

1. 打开「Codex CLI」，点击「添加服务商」，填写服务商名称、Responses API 地址、密钥和默认模型 ID，保存配置。
2. 在「服务商」页选择「直连服务商」或「通过本地代理」，点击服务商卡片上的「启用」并确认。
3. 新开终端运行 `codex`。回到「总览」，可以分别核对 Codex App 和 Codex CLI 的连接。

启用 Codex 终端接管时，Agent Switch 会备份并更新当前用户的 `PATH` 和 PowerShell 启动配置。可在「Codex CLI」点击「恢复默认目录」撤销接管。

如果只需切换 Codex 官方账号，打开「官方账号」页，选择「保存当前账号」或「登录新账号」。之后在账号卡片上点击「切换账号」，重启对应客户端即可。

### 直连和本地转发怎么选？

| 连接方式 | API 密钥保存在哪里 | 何时选用 |
| --- | --- | --- |
| 客户端直连 | 按客户端要求写入本机配置文件 | 希望退出 Agent Switch 后仍能继续调用 |
| 本地转发 | 上游密钥由 Windows 加密保存，客户端只持有本地代理密钥 | 需要核对转发模型、请求状态和耗时，或在 Codex 中聚合多家服务商 |

使用本地转发或模型聚合时，请保持 Agent Switch 运行。关闭窗口通常会隐藏到系统托盘，从托盘退出会停止代理、定时签到和自动重拨。若系统托盘不可用，关闭窗口会直接退出。

## 日常使用

### 在 Codex 中切换模型和服务商

两家服务商都提供同一个模型时，可以在「模型聚合 → 配置聚合」勾选两家，指定默认服务商，预览并启用。重启 Codex 后，模型菜单会按「模型 · 服务商」列出不同线路。选择哪一家，请求就发给哪一家，用量也分开统计。切回官方账号或单独启用一家服务商即可退出聚合。

### 在 Claude Code 中使用 OpenAI 兼容服务商

在「Claude CLI → 添加服务商」中选择 **OpenAI Chat Completions**，填写 API 地址（如 `https://example.com/v1`）、密钥和模型 ID。保存后点击「启用」，新开 Claude Code 会话。Agent Switch 会自动在本地转换请求，使用期间请保持程序运行。切回 Anthropic Messages 时仍按原来的直连或转发设置连接。

请选用支持工具调用的模型。图片输入取决于上游模型，Anthropic 专有的服务端工具和扩展思考选项不做转换。Claude Code 请求预估输入 Token 数时，代理在本地估算，调用明细仍使用服务商返回的实际用量。

### 按模型和服务商核对用量

在「调用明细」选定日期范围和模型，再按服务商筛选，就能比较同一模型在不同线路上的 Token 用量。打开单条记录可以核对请求模型、返回模型、耗时和计价依据。点击「导出本页 CSV」可保存当前页的明细。

Agent Switch 也能从 Codex 本地会话和 Antigravity 已导出的记录中补充历史用量。**费用为估算值**，可在「设置与恢复 → 模型价目表」填写自己的报价，实际扣费以服务商账单为准。

### 检查模型路由和推理表现

打开 **模型检测**，或在客户端的服务商列表中选择「更多 → 模型检测」。下拉菜单会随客户端配置更新，每条服务商配置只显示一次。App 和 CLI 共用的配置合并显示。要检测公益站，先将它作为服务商接入客户端并保存密钥。仅在节点池中配置的站点和仅通过官方登录接入的账号无法直接参与主动检测。

默认的 **模型可用性** 每次只检查一个模型。选择服务商、测试平台、模型和推理强度，确认后发送一道路径优化题。软件在本地核对答案，分别显示本次应答、上游报告的型号和答题结果。答错或格式不符也可能说明线路能正常应答。返回型号有差异时请核对映射，上游没有报告型号时无法确认实际模型。

选节点时，可在「最近可用性实测」查看不同服务商、模型、平台和强度的最近一次单题结果及时间。只列出目录的模型尚未经过实测。结果只反映当时的请求，不会改变节点优先级，也不能保证下一次可用。标为「本地受限」的配置会在页面中说明具体限制。

**测试平台** 优先沿用该服务商在节点池里的设置。Codex 和兼容的 Responses 线路默认使用 Codex Exec CLI，也可选 Codex CLI（可见终端）。Antigravity 的 OpenAI 线路使用 Codex CLI 时需要上游支持 Responses，Gemini 线路默认使用 Gemini CLI。仅支持 Chat Completions 或 Messages 的配置使用 API 直连。切换测试平台不会更改客户端或调度设置。

CLI 检测会启动本机安装的客户端，每题使用独立空目录。Agent Switch 在本机核对题目和模型，移除工作区上下文、工具和会话标识，再向指定服务商转发一次。检测请求与日常终端会话可能有差异。CLI 不可用或检测失败时会停止，不会自动切换到 API 直连。**请先确认服务商允许此类检测，使用 CLI 仍可能触发风控。** 点击「获取模型」会单独直查服务商的模型目录，结果仅供本次运行使用，不更改已保存的模型。

选择 **Codex CLI（可见终端）** 后，每题会打开一个终端，限时 2 分钟。若提示访问临时目录，选「Open restricted」以受限方式打开。若提示升级模型，选「Use existing model」保留要测试的型号。需要无人值守复测时，建议选择 Codex Exec CLI。

**近期路由核对** 展示最近 200 条调用中成功的本地代理和调度记录，优先列出返回型号或推理强度有差异的记录。它不主动请求模型。别名、快照版本和协议转换也会造成差异，上游未报告的字段无法核实。

| 主动检测 | 每轮请求 | 如何解读 |
|---|---:|---|
| 模型可用性 | 1 | 检查能否收到完整文本，并核对一道题的答案。只运行一次，不自动重试。 |
| 模型指纹 | 3 | 比较数字序列偏好，展示与本地参考库最接近的候选。相似度并非身份概率，缺少样本、型号未收录或候选接近时会提示证据不足。 |
| 推理能力 | 6 | 本地核对逻辑、代码和计数等短题的答案。可从相同测试平台、型号、协议和推理强度的历史中选一轮，用同一组题比较不同时间或线路。少答对至少两题时建议复测。4.3.0 的记录归入 API 直连。 |
| 加测 low 档 | 另加 6 | 把目标档和 low 档的同题请求随机排序。核对答题数和上游报告的推理 Token 中位数。两档用量相近不足以证明降档。 |

模型指纹和推理能力默认只运行一轮。勾选连续检测后，最多运行三轮，每轮结束 30 分钟后复测，最多共 45 次请求。**确认后可能消耗站点额度**，每次请求设置 4,096 个输出 Token 上限。推理模型可能在给出答案之前达到上限。检测用量单独显示在检测报告中，未计入调用明细。停止后不再追加请求，已发出的请求可能仍会计费。最小化到托盘后仍会运行，退出程序即停止。

检测失败时请先看报告中的失败阶段。本地校验拦截的请求不会发给服务商。连接异常无法确定服务商是否收到请求。收到 HTTP 200 也可能没有完整答案，例如上游报告 `MAX_TOKENS` 表示输出达到上限。报告只记录可识别的结束原因，旧记录缺失的原因无法补回。

最近 100 轮的检测摘要保存在本机数据目录的 `model-checks.json`，不保存密钥或回答正文。模型指纹采用 [Dubias 的公开参考数据](https://github.com/Ikaleio/dubias/tree/c45b73cf5f4ba68747c8c71c07b63da887b35728)，由 Agent Switch 在本地计算相似度。检测结果只反映这批请求的表现，不能证明服务器使用的权重或精确推理档位。

### 查询公益站余额，设置定时签到

在「公益签到 → 站点管理」添加站点账号，按需选择「一键查余额」或「一键签到」。查询余额不会触发签到。定时签到默认关闭，可在「自动签到」设置每天的执行时间，按 Windows 本机时区运行。

### 派发一次代码审查

在「Subagent 调度 → 节点池」启用节点，点击「派发 Subagent 任务」，选择项目目录和「工作区只读」权限。可以分别派发两个任务，让一个子代理审查代码改动，另一个查找遗漏的测试用例。在「成员监控」中可以查看各自的进度和结论。

## 科研流水线

把独立审稿、返修和最终核验保存为一条流水线，下次改稿时就能复用。每一步可以分别指定模型、权限和任务要求。只处理论文的一部分时，可以直接使用「单个章节重写」「参考文献更新」「图片增强」等[内置模板](docs/research-iteration.md#专项流程模板)。

普通审稿只需一个步骤。需要多份意见时，可以设置最低成功份数，也可以把收到的结果交给主 Agent 判断。[并行任务](docs/research-iteration.md#并行审稿与失败恢复)中有一项失败，其他任务会继续，恢复时可复用已完成的报告。

1. 在「Subagent 调度 → 客户端接入 (MCP)」连接主会话使用的 Codex 或 Antigravity 客户端。重新打开 Codex 会话或在 Antigravity 中重新加载 MCP。
2. 在「节点池」启用允许参与的账号或服务商，设置可用模型、并发数和文件权限。
3. 回到论文所在的工作区，向主 Agent 说明目标、可修改的文件和停止条件。

> 用 Agent Switch 独立审阅第三节，核对表 2 中的数字和原始实验记录。根据审稿意见返修一次，只改第三节正文。没有证据支持的地方列出来，不补跑实验。

默认模式会连续执行已授权的步骤，直到完成、中断或需要主 Agent 处理。也可选择「逐阶段交接」，让主 Agent 每一步都先检查结果。运行期间保持主会话在线，在「项目进展」查看当前步骤、模型和结果文件。

流水线无需额外安装 Skill。需要遵循特定写作或制图规范时，可在「节点策略」为任务选择 Skill 和子模块。模板步骤默认跟随策略，也能单独修改。缺失的可选项会跳过，选择「必须使用」后会逐份核验阅读回执。

[科研流水线指南](docs/research-iteration.md) · [编辑流程模板](docs/research-iteration.md#编辑流程模板) · [接手已有论文](docs/method-paper.md#接手已有论文)

## 数据与权限

- **账号和配置默认保存在本机**，数据目录为 `%LOCALAPPDATA%\AgentSwitch`。Agent Switch 保存的凭据和配置备份与当前 Windows 用户绑定，复制便携目录不会迁移账号。可在「设置与恢复」还原已备份的配置。
- **本地代理的用量记录不保存对话正文**。派发子任务时，任务说明和工具返回的内容会发送给所选模型服务商，任务结果保存在本机。使用 App 节点会消耗对应登录账号的额度。
- **「工作区修改」会直接编辑项目文件**，取消或失败不会自动回滚。只做检查时请选择「工作区只读」。「完全访问」允许子代理以当前 Windows 用户身份执行命令并读写工作区外的文件，无需逐项审批。

## 常见问题

<details>
<summary><strong>换了服务商，为什么客户端还在用原来的模型？</strong></summary>

修改服务商地址、模型列表或连接方式后，到对应客户端页面点击「重新启用」。使用 Codex 模型聚合时，请重新预览并启用聚合。已有会话可能继续使用旧配置，桌面端请完全退出后重开，命令行请新建会话。

- **Codex** 的项目配置、命名配置和启动参数可能覆盖默认模型。桌面端默认使用 `~/.codex`，启用独立终端入口后，新的 `codex` 会话使用 `~/.codex-cli`。
- **Antigravity** 切换官方账号前，先退出桌面应用和 `agy` 进程。使用第三方连接后要切回 Google 登录，请先「恢复官方连接」。管理员设置和环境变量也可能影响实际连接。
- **Claude CLI** 使用 `~/.claude/settings.json` 或 `CLAUDE_CONFIG_DIR` 指定目录中的设置。Anthropic Messages 可选择 Bearer Token 或 x-api-key，OpenAI Chat Completions 使用 Bearer Token。
- **DeepSeek Harness** 默认使用 `~/.dsh`，也支持 `DSH_HOME`。新会话读取默认模型，已有会话可在模型菜单中重新选择。首次使用 Headless 或 ACP 后，可重新启用服务商以同步配置。

</details>

<details>
<summary><strong>如何让 Antigravity CLI 单独连接服务商和 MCP？</strong></summary>

安装支持 Gateway 和 `--gemini_dir` 的 [Antigravity CLI](https://antigravity.google/docs/getting-started/)。

Agent Switch 检测到 `agy.exe` 后，会把独立启动脚本目录加入当前用户的 `PATH`。在「Antigravity CLI」启用服务商后，新开终端输入 `agy`，或点击「启动 agy」。直接运行原始 `agy.exe` 仍会使用它的默认目录。

在「Subagent 调度 → 客户端接入 (MCP)」选择「一键接入 Antigravity CLI」。重新打开终端，运行 `agy mcp list`，确认 `agent-switch-subagents` 已启用。升级 Agent Switch 后，重新连接 MCP 或重启客户端可刷新工具列表。

使用 AnyRouter 的 Gemini 接口进行桌面对话，或服务商要求模型 ID 保留完整的思考强度后缀时，请选择「本地转发」。在「最近转发诊断」可以核对请求状态和返回模型。若 Gemini 流式请求在交付正文或工具调用前中断，代理可能用同一模型补发一次普通请求，服务商可能分别计费。

</details>

<details>
<summary><strong>为什么有些调用没有记录，或者看不到费用？</strong></summary>

直连请求不经过本地代理。Codex 可从活动和归档会话中同步用量，Antigravity 需要已导出的 `transcript_full.jsonl`。首次同步可能需要一些时间，可以在「调用明细」点击「立即同步」或「导入其他日志」。

记录缺少模型、Token 数或单价时，详情会说明未计价原因。缓存读取量会从普通输入中扣除，避免重复计费。服务商未返回模型或思考强度时，页面会标明请求或会话中的设置来源。

</details>

<details>
<summary><strong>不同公益站需要哪种登录凭据？</strong></summary>

站点登录凭据与调用模型的 API 密钥用途不同。请在「添加站点账号」中选择对应预设，按站点要求授权。

| 站点 | 接入方式 |
| --- | --- |
| AnyRouter | 在官网「个人设置 → 安全」创建个人访问令牌，授予 `profile:read`、`wallet:read` 和 `wallet:write` 权限 |
| AgentRouter | 选择「账号密码」，填写官网邮箱或用户名及密码，保存后点击「签到」或等待定时签到。使用 GitHub 或 Linux DO 时选择「第三方官网登录」，保存后单独登录或[连接已有 Chrome](browser-extension/agentrouter/README.md) |
| ChatFlowsAI、轻享 AI | 使用本站注册邮箱和密码，或填写官网登录令牌 |
| wududu 等 NewAPI 站点 | 使用账户访问令牌，按需填写用户 ID |

AgentRouter 登录需要 Chrome、Node.js 和 Playwright，可复用 Codex 附带的运行环境。账号密码在本机加密保存，无需预先登录 Chrome 或安装扩展。若官网要求额外验证，请在官网检查登录和签到状态。首次缺少余额基线时可能显示「到账未确认」。

从旧版升级时，原来选择「已登录的 Chrome」或「Cookie 会话」的站点需要重新选择认证方式并填写凭据。AgentRouter 的 GitHub 和 Linux DO 授权可继续使用。

</details>

<details>
<summary><strong>如何选择子代理并限制它能做的事？</strong></summary>

在「节点池」为每个节点设置模型和权限上限。Codex App 和 Antigravity App 节点默认关闭，需要单独启用并保持对应的官方登录。服务商节点使用本机的 Codex CLI 或 Gemini CLI。可在「成员监控」查看每个子任务的进度和结果。

只读任务可以在同一目录并行执行，写任务会排队。需要隔离改动时，请指定项目副本或独立的 Git 工作树。模板中的必读 Skill 缺失或未收齐回执时，该步骤会停止。回执只能确认子代理取得了文件中的标记，仍需检查实际交付物。详见 [Skill 与子模块](docs/research-iteration.md#skill-与子模块)。

</details>

<details>
<summary><strong>能在校园网断线后自动重拨吗？</strong></summary>

可以。先在 Windows 中保存能正常拨通的 PPPoE 宽带连接，再点击顶栏「断网重连」，选择连接并开启自动重拨。软件在首次检测到断网后等待 10 秒复查，仍然断网时才会重拨。网页认证和需要 EAP 认证的连接需手动处理。

</details>

## 从源码运行

在 Windows x64 上安装 Python 3.13，在项目根目录打开 PowerShell，执行以下命令。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
.\.venv\Scripts\python.exe -m agent_switch
```

本地服务默认监听 `127.0.0.1:19876`。可用 `--data-dir` 指定数据目录，`--port` 修改端口，`--headless` 只启动本地服务。修改端口后，使用本地转发的客户端需要重新启用相应服务商。

[桌面版与打包](docs/desktop.md) · [版本管理与隐私](docs/version-control.md) · [项目调研](docs/research.md)
