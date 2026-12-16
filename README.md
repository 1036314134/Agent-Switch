# Agent Switch

当前版本为 4.2.2。

Windows 桌面账号、公益签到与 Agent 调用管理工具。中文界面运行在独立窗口中，支持系统托盘。Python 后端默认只监听 `127.0.0.1:19876`。涉及 AnyRouter 或 AgentRouter 的浏览器操作另需本机 Chrome、Node.js 和 Playwright，支持复用 Codex 附带的 Node.js 和 Playwright。

## 启动

可从 [GitHub Releases](https://github.com/1036314134/Agent-Switch/releases/latest) 下载已发布的 Windows x64 便携 ZIP，解压整个目录，双击 **Agent Switch.exe**，同目录的 `_internal` 必须保留。运行便携版无需安装 Python。系统需为 Windows 10 / 11 x64，并安装 .NET Framework 4.6.2 或更新版本，以及 [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/en-us/microsoft-edge/webview2/)。WebView2 是内嵌网页运行库，管理界面不会占用浏览器标签页。

点击窗口的关闭按钮会隐藏到系统托盘，代理和已开启的自动签到、宽带重拨会继续运行。从托盘菜单退出程序会停止这些服务。如果托盘不可用，关闭窗口会直接退出。官方账号登录仍按客户端自身流程打开授权页面。

从源码启动，先在本目录准备项目虚拟环境：

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
.\.venv\Scripts\python.exe -m agent_switch
```

环境准备好后，也可双击 **Start Agent Switch.cmd**。桌面启动和打包细节见 [桌面说明](docs/desktop.md)。

桌面版提供原生文件选择、CSV 另存为和打开数据目录。「打开站点」会在默认浏览器中打开已保存的签到站点。

```powershell
# 指定自己的数据位置或端口
.\.venv\Scripts\python.exe -m agent_switch --data-dir "D:\AgentSwitchData" --port 19876
# 仅运行本地服务供调试，不创建桌面窗口，不接触默认 Codex 配置
.\.venv\Scripts\python.exe -m agent_switch --data-dir .runtime\test --codex-home .runtime\codex --headless
# 生成桌面目录和可选便携压缩包
powershell -NoProfile -File scripts\build-desktop.ps1 -BundleName "Agent Switch 4.2.2" -Zip
```

`--headless` 保留命令行调试方式，`--no-browser` 是其兼容别名。命令行服务按 `Ctrl+C` 退出。切换后 Codex 配置会引用此端口，改变端口后需重新预览并应用服务商切换。

## 功能与支持范围

| 功能 | 当前实现 |
|---|---|
| Codex 官方多账号 | 保存文件登录态；通过官方 CLI 在独立目录登录新账号；加密快照和切换 |
| Codex App / CLI 独立目录 | 分别管理桌面 App（`~/.codex`）与终端 CLI（`~/.codex-cli`），共享服务商与官方账号池，终端直接输入 `codex` 自动走独立 CLI 配置 |
| Codex 第三方 API | 一键切换 Responses 兼容服务商，支持直连或通过本地代理。写入前加密备份，失败时恢复 |
| Codex 模型聚合 | 将多家 Responses 服务商加入同一模型选择器。服务商即使使用相同模型 ID，也能分别选择和计量 |
| 公益站签到 | 支持 NewAPI、直接提交和查询后领取，可套用五个常用站点或自定义地址。查余额和签到各有独立入口，可单独操作或批量处理已启用的账号 |
| 定时签到 | 在「公益签到 → 自动签到」设置每日时间，跟随 Windows 本机时区。默认关闭，软件运行期间生效 |
| 校园网断线重拨 | 在「设置与恢复」开启宽带断线重拨，选择 Windows 已保存的 PPPoE 宽带连接和检测间隔。默认关闭，开启后在托盘中也能工作 |
| Antigravity 官方多账号 | Windows 指定凭据条目快照、切换前备份、回存更新后的凭据、运行中拒绝切换 |
| Antigravity CLI | 独立目录和模型设置，与 App 共用服务商列表。可单独选择 Google 登录、OpenAI 或 Gemini 网关。检测到 `agy.exe` 后，终端命令 `agy` 默认使用独立配置 |
| Antigravity 桌面第三方 | App 2.15.0+ 原生 Gateway；OpenAI / Gemini 服务商切换、本地转发或客户端直连、官方连接恢复和加密备份 |
| Claude CLI | 切换 Claude Code 的 Anthropic Messages 服务商、认证方式和各系列模型，支持恢复官方连接 |
| DeepSeek Harness | 安装前即可配置服务商和默认模型，支持 OpenAI Chat Completions、OpenAI Responses 和 Anthropic Messages |
| Subagent 调度（公益站池 + MCP） | 通过本机官方 CLI 直连已启用的 OpenAI（Codex CLI）/ Gemini（Gemini CLI）服务商，支持原生只读/修改/完全访问三档沙盒、站点保底保留额度、阻塞等待与 SSE 保活、按域名配置准入限制与纯原生直通、按需原生挂载本机 Skill、按策略切换模型与站点、同目录写保护与输出隔离 |
| [科研流水线](docs/research-iteration.md) | 主 Agent 登记项目、按需派工并完成多轮论文迭代。按任务类型和模板约束节点，查看多项目进度、实验监督、版本与审稿问题 |
| [方法论文自主科研](docs/method-paper.md) | 按节点策略中的任务类型生成可编辑阶段。接手现稿和显式选择旧版七阶段流程时，支持实验核验、审稿返修、定稿和获授权的本地提交 |
| 调用记录 | OpenAI、Gemini 和 Anthropic 本地流式代理，记录模型、强度、token、状态及耗时，不保存对话正文 |
| 历史用量 | 启动后自动同步 Codex 活动与归档会话（含 JSONL.ZST），以及 Antigravity 已导出的 JSONL 转录。支持按时间、模型、供应商、来源和状态筛选、全库搜索、分页与当前页 CSV 导出 |
| 估价 | 内置可溯源的模型参考价，支持自定义报价。按输入、缓存读取、可核对的缓存写入及输出用量计算，调用详情显示估价依据 |

### 界面和客户端

打开「设置与恢复 → 界面主题」即可切换布局，选择会自动保存在本机。默认的「晴岚」使用侧栏和服务商卡片。「夜航」使用深色紧凑导航，在总览显示 Token 用量趋势。「橘调」使用顶部导航，左侧选择服务商，右侧查看详情。

在「客户端显示」中可分别开关 Codex App、Codex CLI、Antigravity App、Antigravity CLI、Claude CLI 和 DeepSeek Harness 的入口。隐藏客户端会同时收起导航、总览和已有的 MCP 接入入口，保留配置、连接、调度节点和调用记录。全部隐藏后，可以从总览或设置重新开启。将指针移到标题旁的问号上或用 Tab 键选中它，即可查看说明。

### App 子代理与流水线节点

在「Subagent 调度 → 节点池」单独启用 Codex App 或 Antigravity App。两个节点默认关闭，批量启用会跳过它们。启用后，子任务会使用对应客户端当前的官方登录和额度。每个任务通过 [Codex Exec](https://developers.openai.com/codex/noninteractive/) 或 [Antigravity CLI](https://antigravity.google/docs/cli/headless/) 新建独立会话，在「成员监控」查看结果。需要本机 Codex App 自带的执行程序和对应的官方登录。使用 Antigravity 时还需可用的 `agy.exe`，可放在程序目录的 `tools` 子目录，或使用已安装的 [官方 CLI](https://antigravity.google/docs/getting-started/)。客户端切到第三方服务时请选择相应的服务商节点。

Codex App 更新后，Agent Switch 会在刷新节点池和派发任务时自动查找新版 `codex.exe`。更新期间如果暂时找不到执行程序，节点会显示不可用。新程序就绪后，已启用的节点会自动恢复，无需重启 Agent Switch。

在节点「策略」中设置后台模型、思考强度、并发上限和权限。Codex 默认读取 App 配置。Antigravity 配置只有内部编号时，首次使用预填 `gemini-4-neon` 和 `high`，可改为账号支持的其他模型和档位。清空模型后优先读取可识别的客户端默认模型，缺少时使用官方后台默认值。设置仅影响之后派发的子任务，不会改动桌面主会话，也不会跟随某个对话临时切换的模型。

**连接 MCP 即可使用科研流水线，无需另装 Skill。** 升级后重新连接 MCP，让主会话获取新版工具和内置指南。在「Subagent 调度 → 科研流水线」设置协作偏好、节点策略和流程模板，然后在原工作区告诉主 Agent 目标。例如“用 Agent Switch 继续打磨这篇论文，优先处理上轮审稿意见，只用 CPU，明早 5 点收尾”。只有持有本次任务凭据的主 Agent 可以启动、接续和重试。软件提供进度、版本对照和中止操作。

默认采用**自主执行**。主 Agent 通过 `research_guide` 读取[持续迭代指南](docs/research-iteration.md)，用 `research_status` 核对历史后登记本次任务。派工后主会话保持连接并静默等待，Agent Switch 连续推进已授权的阶段，直到完成、中断或需要交接。可派发独立复审、自定义多步骤流程，或[接手已有论文](docs/method-paper.md#接手已有论文)。如需每个阶段都由主 Agent 审核，在「流程模板」中选择**逐阶段交接**。

新用户可从 14 类任务和 6 条可编辑模板开始。「方法论文自主科研」在独立模拟审稿后安排一次「依据审稿意见返修」，随后排版与最终核验。另有「实验结果增强」「参考文献更新」「单个章节重写」「理论保证增强」和「图片增强」五条专项模板。安装包不携带个人节点、账号、密钥或签到配置。升级时保留本机已保存的模板库。

「节点策略」把任务分为研究与理论、代码与实验、论文写作、论文制图、审核与交付五组，另将「其他科研任务」单独列在末尾。点「调整任务顺序」可拖动手柄或用上下方向键排序。任务选择菜单按组显示，组内沿用保存的顺序。「方法论文自主科研」初始按总顺序为每类任务生成一个阶段，保存后按编辑好的阶段执行。

新建模板、添加任务或更换任务类型时，默认勾选当前范围内全部可用模型，顺序跟随节点策略。在「流水线节点」或步骤的「节点与模型」中可逐个取消勾选，用上下箭头调整尝试顺序。「恢复全选」会重新跟随当前策略。选择任务类型时，模板会复制该类型的附加要求，可以修改或清空。按模板启动时使用模板保存的要求，临时派工优先使用节点策略中的要求。所有派工都会附上任务用途。

在「节点策略 → 配置 → Skill 与子模块」选择本机 Skill 和需要阅读的 Markdown 文件。模板步骤默认跟随当前策略，可单独修改或恢复跟随。默认推荐和可选项缺失时自动跳过。选择「必须使用」后，派工前检查文件，步骤完成前核验每份文件的阅读回执。详见[科研流水线](docs/research-iteration.md#skill-与子模块)。

按任务类型、模板和步骤勾选节点并上下排序。临时派工和模板运行都受类型策略限制。主 Agent 可用 `node_order` 在允许范围内缩小候选集合。并行步骤轮流分配起始节点，同一工作目录的写任务排队。故障切换与重跑遵守原有范围，全部不可用时停止派发。未指定范围时由节点池调度。

多类任务可在「科研流水线 → 节点策略」共用[模型方案](docs/research-iteration.md#模型方案)。修改方案会同步所有关联任务的节点、模型和尝试顺序。权限、推理强度、并发上限和附加要求分别保存。只需复制一次时，可在「批量设置节点」选择已有任务的顺序并独立使用。

在「节点池 → 合并服务商」勾选同一服务商的多条线路，例如 AnyRouter 的 GPT 和 Gemini，填写合并名称。展开卡片可分别调整每条线路的模型、权限和「允许调用」。在「管理合并」可修改成员或拆分。合并保留各线路的地址、密钥和原有策略，也不会自动启用节点。

服务商列表、节点池和签到站点分别记住排序选择。名称排序支持拼音和数字，模型种类按默认模型归类。签到站点根据同域名服务商的模型分类，未关联的排在末尾，也可按签到方式排序。列表排序不改变派工优先级。

子代理任务有三档权限，均受节点的最高允许权限约束。

- **工作区只读**适合并行审查和评估。同一目录可同时运行多个只读任务。
- **工作区修改**直接编辑所选目录中的真实文件。选择正式仓库就会修改该仓库。任务不会创建项目副本，取消、失败或关闭本地自动提交也不会自动撤销编辑。需要隔离改动时，请选择预先准备的副本或独立 Git 工作树。
- **完全访问**允许以当前 Windows 用户的权限免审批执行命令并读写工作区外的文件。

Antigravity App 在两种工作区权限下只可使用相应的文件工具。旧版方法论文七阶段流程的第 2、4、6、7 阶段需要运行命令。要让 Antigravity App 单独执行这些阶段，须先获得相应授权，再通过 MCP [明确设置该步骤的权限和节点](docs/method-paper.md#节点与模型)。只提高节点权限上限不会改变任务权限。第 1、3、5 阶段保持只读。

Subagent 的 OpenAI 兼容节点提供两种接口模式。在节点策略或独立公益站设置中选择 **Codex Exec CLI 直连（本地监听）**，任务通过 `codex exec` 在后台执行；选择 **Codex CLI 直连（可见终端，本地监听）**，Agent Switch 会在指定工作目录打开 Windows 控制台，启动交互式 `codex` 并自动提交任务。已有节点默认使用 Exec 模式。Gemini 节点使用本机 `gemini -o stream-json`。

两种 Codex 模式都使用所选节点的服务地址、模型和独立配置目录，并保留 Codex CLI 最多 5 次原生断点重试；后台模式在单站点重试耗尽后会将故障节点置入冷却，并按站点优先级切换至下一健康站点。自动路由优先按站点健康状态、空闲槽位与优先级选择公益站，再匹配该站点支持的模型。单独派发子节点时使用 `subagent_spawn(wait=true)` 静默等待。并发派工后用 `subagent_wait(run_ids=[...])` 一起等待，超时沿用原 ID。「成员监控」同步显示执行进度。可见终端模式从本次会话记录中识别工具调用及所派任务的完成事件；CLI 如显示启动确认，可在终端处理。任务完成后即可读取结果，终端保留本轮输出，按 Enter 可关闭窗口。若提前关闭终端且没有完成记录，任务会显示失败。

任务长度超过 Windows 启动参数可容纳的范围时，Agent Switch 通过临时 UTF-8 文件交付完整任务。工作区修改模式会在所选目录中创建 `.agent-switch-task-*.txt`，以便 Codex 的沙箱读取；任务结束时清理该文件。

子代理默认启用输出隔离，会将交付摘要要求附加到用户任务提示中。任务提示和工具返回的内容会发给所选模型服务商。MCP 默认返回交付摘要，原始回复保存在本机。指定 Git 工作目录后可核对实际变更和申报范围。任务和节点都设为「完全访问」时，才能运行派发时填写的本地验证命令或指定外部隔离目录。

## 校园网宽带重拨

先在 Windows 的「拨号」设置中确认宽带连接可以使用已保存的账号密码拨通。点击 Agent Switch 顶栏的「断网重连」，勾选「启用宽带自动重拨」，选择连接并保存。默认每 60 秒检查一次，可以改为 15 至 3600 秒。电脑保存了多个宽带连接时，建议直接选校园网那一项。只想检查当前网络时，点击「检测外网」即可，该操作不会拨号。

首次检测到断网后，软件会在 10 秒后复查。两次均无法联网时，软件才尝试重拨选定的 PPPoE 连接。拨通后会再次检查外网，持续断网则逐步将重拨间隔从 1 分钟延长到 15 分钟。设置页显示检测结果、重试次数和下一次检测时间。遇到校园网网页认证时，请在浏览器中完成登录。

顶栏的「本地已连接」表示窗口已连上本机服务。该连接中断时，窗口会自动重试读取状态，不会自动重复提交签到或切换账号等操作。

重拨时由 Windows 使用该连接已保存的密码，无需在 Agent Switch 中填写密码。要求 EAP 认证的宽带连接需在 Windows 中手动拨号。[Windows 拨号凭据说明](https://learn.microsoft.com/en-us/windows/win32/api/ras/nf-ras-rasgetentrydialparamsw)

## Codex

1. 在“Codex”保存当前官方账号，或点击“登录新账号”，完成官方浏览器授权后点“完成登录”。独立登录不覆盖当前账号。若当前登录由系统凭据库管理，采用新账号登录流程保存文件快照。
2. 添加第三方服务商，填写该站的 Responses API 地址和密钥。在模型列表中逐项添加模型 ID，选择默认模型，可选填思考强度。保存时不会发送模型请求。
3. 在 Codex 页选择「切换账号」或「启用服务商」。软件会备份当前文件并应用选择。已打开的 Codex 客户端请重新启动以读取新配置。
4. 在“设置”的备份列表可恢复配置及凭据；恢复前也会备份当前版本。

操作作用于 `CODEX_HOME`（默认 `~/.codex`）中的 `config.toml` / `auth.json`，不会代替另一个独立桌面账号系统的登录操作。已经运行的会话可能继续使用旧凭据并回写。项目级配置、命名 profile、命令行参数和会话选择可以覆盖默认模型和强度。已配置的登录方式/工作区限制发生冲突时停止切换，不会移除这些限制。

第三方服务商默认直连。直连时，Codex 从本机 `config.toml` 读取服务商密钥，不写入自定义 `model_catalog_json`，以保留 Codex 原生系统提示词。需要自定义多模型目录或采集服务端返回的模型、强度及 HTTP 状态时，在「API 服务商」把连接方式改为「通过本地代理」，再启用目标服务商。代理模式只向 Codex 配置写入本地代理密钥，并要求 Agent Switch 保持运行。两种模式均要求服务商兼容 Responses API。

Codex、Antigravity、Claude CLI 和 DeepSeek Harness 分别管理自己的服务商、密钥和模型列表。Codex 与 Antigravity 各自的 App 和 CLI 共用一份服务商列表，两端可独立选择连接。编辑共享的服务商会同时更新两端可见的资料。修改模型或启用方式后，在相应客户端页面重新启用服务商。删除前请先切换正在使用该服务商的所有连接或调整聚合成员。删除后保留调用历史和已有的客户端配置备份，依赖已删除服务商的转发配置需要重新设置。

首次从 0.8.0 或更早版本升级时，软件会备份旧状态，根据客户端设置和历史备份分配服务商。Gemini 原生服务商归入 Antigravity。旧版没有记录每张卡片的创建页面，因此缺少 Antigravity 使用记录的 OpenAI 兼容服务商会归入 Codex。两端都有配置记录时，各保留一份独立的服务商。若只需其中一份，可以在另一端删除多余的那份。

### 在 Codex 中聚合多家服务商

1. 在「Codex → API 服务商」保存每家的地址、密钥和模型列表。可以逐项手动添加，也可以从已保存的服务商查询后选择模型。图片输入和可选推理档位按服务商填写，请确认所列模型均支持所选能力。
2. 打开「模型聚合 → 配置聚合」，勾选成员并选择默认服务商。预览模型和服务商名称，确认后启用。只打开预览不会切换配置。
3. 完全退出并重开 Codex 桌面版。CLI 如使用托管守护进程，需在当前任务结束后重启该守护进程。在模型选择器中按「模型 · 服务商」选择线路。没有聚合前缀的请求发给默认服务商，指定其他服务商的请求只发送给所选站点。

聚合期间请保持 Agent Switch 运行。修改成员、模型列表或服务商地址后，请重新预览、启用聚合并重启 Codex。启用单个服务商或切回官方账号即可退出聚合。官方订阅账号使用独立的账号切换入口，Antigravity 使用其桌面 Gateway。

## 公益站

在「站点管理 → 添加站点账号」点常用站点，或选「自定义」并输入站点根地址。更换站点或认证方式后，需提供对应站点的登录信息。选择方式时以站点的签到流程和返回字段为准。

| 签到方式 | 适用站点与设置 |
| --- | --- |
| NewAPI 按月查询 | wududu 等兼容站点。默认在 `/api/user/checkin` 查询当月记录并签到 |
| 直接提交 | 使用 `/api/user/sign_in` 等接口直接签到，支持填写站内 API 路径 |
| 查询后领取 | ChatFlows 格式识别 `can_checkin` 和 `amount`，轻享 AI 格式识别 `checked_in_today` 和 `reward_amount`。可按站点调整页面路径，使用令牌或邮箱密码时可分别设置状态和领取接口 |
| 专用登录流程 | AnyRouter 个人访问令牌、AgentRouter 官网授权分别使用下方的专用预设 |

添加[轻享 AI](https://gogo.aiqingxiang.xyz/)时，点「轻享 AI」或在新表单粘贴站点地址即可套用设置。使用「已登录的 Chrome」前先在日常使用的 Chrome 登录该站。同一 Chrome 会话可分别连接不同站点，每站保留一张会话卡片。页面布局不同或无法确认状态时，请在官网核对，也可改用该站登录令牌。轻享 AI 的记录日期默认按北京时间零点划分，可按站点实际规则修改。每次领取前仍查询站点状态。

在「公益签到 → 站点管理」点击账号卡片上的「查看余额」或「刷新余额」。点击「一键查余额」会按当前排序依次查询已启用的账号。点击「停止后续查询」后，当前查询会完成，其余账号会跳过。查询余额不会触发签到。

余额旁会注明单位和读取时间。AnyRouter 使用该账号保存的凭据读取余额，AgentRouter 使用已授权的站点会话。如果只能取得历史余额，卡片会标为「上次记录的余额」并显示记录时间。

`wududu.edu.kg` 与常见 NewAPI 站点使用站点登录 Cookie 或站点账户 Bearer 凭据，通常还需要用户 ID。**模型推理 API key 与站点账户凭据用途不同**。凭据只在本地软件表单中输入，不要粘贴到聊天或提交到 Git。站点改变认证流程、开启人机验证或凭据过期时显示需人工处理。

### AnyRouter

在官网「个人设置 → 安全 → 个人访问令牌」创建令牌，选择 `profile:read`、`wallet:read` 和 `wallet:write`，用于核对账号、查询签到记录和领取奖励。在 Agent Switch 的「添加站点账号」选择「AnyRouter」，填写账号名称和对应令牌。原先使用用户名、密码的卡片可直接点击「配置访问令牌」。每个账号各自保存一张卡片，用户 ID 可用于核对令牌归属。[AnyRouter 个人设置](https://anyrouter.top/profile)

使用卡片的「签到」、「一键签到」或每日定时任务，软件会先读取该账号的官网签到状态，已领取时显示「当日已签」。奖励以官网签到记录为准。若站点要求人工验证，点击卡片的「打开站点」前往官网处理。

### ChatFlowsAI

先在日常使用的 Chrome 中通过 Linux DO 登录 ChatFlowsAI。在「公益签到 → 添加站点账号」选择「ChatFlowsAI」，保留默认的「已登录的 Chrome（Linux DO）」，填写账号名称并保存。这个模式使用当前 Chrome 中的一个账号。如果登录过期，在同一 Chrome 中重新登录官网即可。已有的邮箱密码和官网登录令牌也可继续使用。[ChatFlowsAI 控制台](https://ai.chatflowsai.com/dashboard)

启用的站点卡片会加入现有的每日自动签到计划，也可单独「签到」「查看余额」或参与「一键签到」。Chrome 模式会在单独的窗口打开官网签到页，读取本轮状态，可领取时点击一次签到。官网在北京时间每天 12:00 开启新一轮，例如每天 09:00 自动签到会领取前一天中午开启的那一轮。[ChatFlowsAI 每日签到](https://ai.chatflowsai.com/custom/daily-checkin)

### AgentRouter

[AgentRouter](https://agentrouter.org/login) 通过每日退出后重新完成 GitHub 或 Linux DO 登录领取额度。当前 Chrome 已登录这两个提供商时，可以将已有会话接入 Agent Switch。

1. 在「添加站点账号」选择「AgentRouter」，分别保存 GitHub 和 Linux DO 账号卡片。
2. 首次连接需在保存提供商登录的 Chrome 中安装程序附带的连接组件：打开扩展程序管理页面，启用「开发者模式」，选择「加载已解压的扩展程序」，再选择程序目录中的 browser-extension\agentrouter 文件夹。
3. 点击卡片的「连接已有 Chrome」（Linux DO 卡片在「管理」中），在独立窗口完成授权。软件会在本机加密保存会话，供后台签到使用。
4. 使用「签到」、「一键签到」，或在「自动签到」中设置每日时间。软件需要保持运行，可以隐藏到托盘。

签到会先退出已保存的官网会话，再用所选 GitHub 或 Linux DO 账号重新登录。手动点击「签到」或「一键签到」时，已连接的 Linux DO 账号会打开官网窗口，遇到授权页请点击「允许」。定时签到在后台运行，需要本人授权时会在对应账号上提示。默认按 Asia/Shanghai 的日期去重，两个登录方式若关联同一官网账号，当天只执行一次。

**为什么官网已经签到，额度仍待核实？** 首次签到会保存余额和累计用量作为基线。以后官网确认签到，且余额与累计用量之和较此前基线增加 25 美元时，软件才记录到账金额。

**一键签到提示「需授权」怎么办？** 尚未连接的账号可以点击「连接已有 Chrome」或「单独登录」。会话过期、需要再次授权或出现验证码时，请在打开的独立官网窗口内完成当次操作。软件会自动保存更新后的会话。连接组件的安装和端口设置见[组件说明](browser-extension/agentrouter/README.md)。

## Antigravity

桌面 API 服务商切换需要 Antigravity App **2.15.0 或更新版本**。软件读取程序版本后选择原生 Gateway 配置路径：2.15–2.29 使用 `~/.antigravity/settings.json`，2.30 起使用 `~/.gemini/config/config.json`。桌面应用支持 OpenAI Chat Completions 兼容协议和 Gemini 原生协议。

1. 在「Antigravity App」添加服务商，填写协议、API 地址和密钥，逐个添加可用的模型 ID 并指定默认模型。启用后，桌面应用可以从该服务商的模型列表中选择。
2. 完全退出 Antigravity 桌面应用，在「Antigravity App」中选择服务商。
3. 选择连接方式，再点击「启用到桌面应用」，或点击「应用配置并启动」。软件会备份并保存 Gateway、默认模型和模型列表；应用重新启动后读取新设置。
4. 要返回 Google 订阅登录，完全退出 Antigravity，再点击「恢复官方连接」。这会恢复启用前保存的官方模型设置；配置备份还可在「设置」中恢复。

**本地转发（默认）**：API 密钥保留在 Windows 加密存储，Antigravity 配置只包含代理的本机密钥。Agent Switch 必须保持运行，调用明细可记录经代理的请求、模型和用量。

若 OpenAI 兼容服务商要求模型 ID 带完整的强度后缀（例如 `gemini-4-neon-xhigh`），请选择「本地转发」。部分 Antigravity 版本发请求时会省略该后缀，代理会按服务商中登记的模型 ID 补全。可在调用明细中核对客户端请求的模型和实际转发的模型。

通过 AnyRouter 的 Gemini 原生接口使用桌面对话时，也请选择「本地转发」。代理会将桌面工具声明中的长度和数量限制转为 AnyRouter 接受的数值格式，保留工具名称、参数和约束。

带工具的对话有时只收到思考片段就断流。若尚未交付正文或工具调用，代理会向同一账号和模型发起一次普通 Gemini 请求，保留完整上下文，并将结果传回原对话。已经发出的工具调用不会因这项恢复机制而重复执行。中转站可能对两次请求分别计费。

**客户端直连**：Antigravity 自己连接服务商，Agent Switch 无需保持运行。按原生配置要求，上游 API 密钥会写入 Antigravity 的本机 JSON 文件。直连请求不会经过 Agent Switch 的代理，因此代理用量明细不包含这些请求。

AnyRouter 公布的模型 ID 包括 `gemini-4-neon` 和 `gemini-4-carbon`，主站 API 地址为 `https://anyrouter.top`。请按令牌所属分组和供应商说明选择 Gemini 原生 API 或 OpenAI Chat Completions。[站方公告](https://anyrouter.top/api/status) · [模型与可用分组](https://anyrouter.top/pricing)

使用本地转发时，点击「Antigravity → 最近转发诊断」可查看当前服务商及模型最近一次请求的时间、上游 HTTP 状态和返回模型。若提示上游返回了无效内容或缺少完成标记，请核对协议、API 根地址和令牌分组。客户端直连的请求需在 Antigravity 或服务商控制台排查。

管理员 Gateway 设置优先于用户文件，软件会提示相关覆盖并停止应用配置。已继承的 Gateway 环境变量也可能影响手动启动的 App；通过 Agent Switch 启动会只为该子进程清理或设置这些变量。修改前会备份完整原文件；配置损坏时，可以从有效备份恢复原始内容。

官方账号只读写 Windows Generic Credential 中明确匹配的 `gemini:antigravity` 条目。保存当前账号后，在 Antigravity 官方登录界面登录另一个账号并再次保存，即可在软件中切回。切换官方账号前必须关闭 Antigravity / agy 进程，避免旧会话回写。

### 单独切换 Antigravity CLI

在「Antigravity CLI」启用服务商或恢复官方连接后，直接在新终端输入 `agy`，也可以点击「启动 agy」。App 可以保持 Google 登录，CLI 单独使用中转站，反过来也可以。两端都用官方连接时，共用 Windows 当前的 Google 登录。

启动需要支持原生 Gateway 和 `--gemini_dir` 的 [Antigravity CLI](https://antigravity.google/docs/getting-started/)。程序自动查找已安装的 `agy.exe` 和本地工具目录，也可在启动时指定路径。独立配置和会话保存在 Agent Switch 数据目录的 `antigravity\cli` 下。切换后请新开 CLI 会话。

在「Subagent 调度 → 客户端接入」选择「一键接入 Antigravity CLI」。首次启动留下的空白 `mcp_config.json` 会在接入时初始化，App 配置保持独立。重新打开终端后可用 `agy mcp list` 确认 `agent-switch-subagents` 已启用。

CLI 默认跟随模型的思考强度。可在启动窗口按需选择，或在会话里用 [`/effort`](https://antigravity.google/docs/cli/commands/effort/) 调整。指定模型不支持的档位会导致启动失败。服务商里的「调度思考强度」只用于 Subagent 调度。

Agent Switch 启动时、切换 CLI 连接时和从页面启动 CLI 时都会检查终端入口。检测到 `agy.exe` 后，程序默认将独立启动脚本目录加入当前用户的 PATH。首次设置后请重新打开终端。直接运行原始 `agy.exe` 仍使用它的默认配置目录。如果终端入口无法更新，页面会显示原因，仍可用「启动 agy」直接打开独立会话。

Antigravity 官方模式的历史用量需要客户端已经导出对应的 `transcript_full.jsonl`；界面显示实际找到的日志。

## Claude CLI 和 DeepSeek Harness

在对应页面添加服务商，填写协议、API 地址、密钥和默认模型，然后点击「启用」。默认使用本地转发，需保持 Agent Switch 运行。选择「客户端直连」后重新启用，密钥会写入对应客户端的本机配置。切换前自动加密备份，可在「设置与恢复」还原原文件。「恢复官方连接」会解除第三方连接，官方登录由各客户端完成。

**Claude CLI** 使用 [Claude Code 用户设置](https://code.claude.com/docs/en/settings)，默认路径为 `~/.claude/settings.json`。如已设置 `CLAUDE_CONFIG_DIR`，使用该目录。填写 Anthropic 兼容网关的根地址，按服务商要求选择 Bearer Token 或 x-api-key。可单独指定 Haiku、Sonnet、Opus 和 Fable 的模型 ID，留空的系列沿用默认模型。切换会保留权限、Hooks 等无关配置。重新打开 Claude Code 后生效，项目设置和外部环境变量仍可能影响实际连接。

**DeepSeek Harness** 无需预装即可切换。默认目录为 `~/.dsh`，也支持 `DSH_HOME`。程序将服务商及默认模型写入 Web 和 Desktop 的 `profiles/<名称>/cordis.patch.yml`，同步已初始化的 Headless 和 ACP，保留 SDK 配置。密钥通过 `.credentials.yaml` 引用。安装后首次启动或新建会话即可使用指定的默认模型，已有会话请在模型菜单中重新选择。后续首次使用 Headless 或 ACP 时，在本页重新启用服务商即可同步。详见 [DeepSeek Harness 服务商配置](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/user/guide/providers.md)。

## 模型、思考强度和计费含义

「总览」和「调用明细」共用时间范围和一个「筛选」按钮。默认显示本机今天的统计，也可选择最近一段时间、全部历史或自定义起止日期。点击「筛选」可以同时多选模型、供应商、来源和状态，留空表示不限。模型和供应商支持搜索选项。勾选两个模型和一个供应商后，点击「应用筛选」，即可查看该供应商调用这两个模型中任意一个的记录。模型匹配请求、转发或返回的完整名称，供应商选项来自调用历史。

「调用明细」还支持输入关键词搜索。汇总卡片和 Token 趋势图统计全部匹配记录，CSV 导出当前页的明细。

打开“调用明细”即可查看本机已有历史。程序启动后优先读取近期活动会话，随后在后台补齐归档，每轮完成后约 30 秒检查一次新增用量。首次同步较大的历史目录需要一些时间，页面显示已处理的文件数。也可点击“立即同步”，或用“导入其他日志”选择自定义文件或目录。

Codex 使用当前 `CODEX_HOME` 下的 `sessions` 与 `archived_sessions`。有逐响应记录时按响应标识统计，旧版会话从可区分的用量快照还原。日志缺少用量的请求或失败尝试可能仅在本地代理记录中可见。Antigravity 默认查找桌面与 CLI 各自 `brain` 目录下的 `transcript_full.jsonl`。界面会显示找到的日志份数。

- **请求模型**来自发送的 JSON 或历史会话上下文；**转发模型**显示发生的显式路由映射；**返回模型**来自服务商的响应字段。第三方返回的名称不是对底层权重身份的独立证明。
- **请求强度**记录 OpenAI `reasoning.effort` / `reasoning_effort` 或 Gemini `thinkingLevel`；Gemini `thinkingBudget` 单独记录。**返回强度**仅在上游显式提供时显示。不能用耗时、模型名称后缀或推理 token 数推断远端真实采用的档位。
- 列表优先显示有来源的返回模型和返回强度。仅有会话日志时，模型和强度分别标为「会话模型」和「会话设置」。打开调用详情可分别核对请求、返回值、来源和 HTTP 状态。
- 「设置与恢复 → 模型价目表」可搜索型号。展开行可查看来源、核对日期、长上下文和缓存写入费率。自定义报价优先。内置的 [OpenAI](https://developers.openai.com/api/docs/pricing) 和 [Google Gemini](https://aistudio.google.com/docs/pricing) 标准文本价核对于 2026-12-15。调价按调用时间（UTC）生效。带思考强度的 Gemini 型号和已识别的路由别名按基础型号折算，调用明细保留原始名称。
- [AgentRouter](https://agentrouter.org/api/pricing) 展示分组倍率为 1 时的参考价，`gemini-4-neon1` 需按账号实际报价填写。[AnyRouter](https://anyrouter.top/pricing) 仍采用 2026-11-27 核对的默认分组参考价。使用 ChatGPT 账号登录时，[Codex 自动审批](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan)免费，登录方式无法确认时不按零元计入。订阅实付、服务等级和附加费用以服务商账单为准。
- 历史调用也可使用参考价。缺少可匹配的模型 ID、必要的 Token 计数或对应的单价时，详情会说明未计价原因。已经记录的估价会保留。
- Gemini 原生接口单列工具输入 Token。URL Context 和 File Search 返回的工具输入按相应输入费率计算，Google Search 检索内容按站方搜索规则处理。混合工具缺少分项计数时，详情会说明无法准确计价。[Google 工具计费](https://aistudio.google.com/docs/pricing#pricing-for-tools)
- OpenAI 输出 token 通常已经包含推理 token；Gemini 单独返回候选输出与思考 token 时合并为计费输出。缓存输入先从总输入中扣除，不重复相加。
- 本地代理记录与明确标识为本代理的导入记录避免重复汇总。旧版客户端未记录 provider 时无法保证跨来源识别；导入结果仍保留来源供核对。

## 数据与安全

默认数据目录为 `%LOCALAPPDATA%\AgentSwitch`，与程序和便携压缩包分开保存。`state.json` 保存账号名称、服务商地址和配置等元数据，`secrets/*.dpapi` 保存 Windows 当前用户加密的凭据和备份，`usage.sqlite3` 是元数据用量数据库。界面不会收到已保存的上游密钥或官方 OAuth token。选择客户端直连时，上游密钥按原生要求写入相应客户端的本机文件。UI 管理 API 使用随机会话令牌、同源检查和 Host 检查，代理使用每个服务商独立的本地密钥。

DPAPI 文件与 Windows 用户绑定，复制到其他用户或机器通常无法解密；本版本没有跨机器凭据导出。请保留原 Windows 账户或重新登录。不要将应用数据放进公开目录或版本控制。官方客户端自身仍可能把它需要的登录凭据保存在其标准文件位置。

## Git 与隐私

源码仓库不包含运行数据、账号凭据、浏览器资料、虚拟环境及便携构建产物。提交前检查与初始历史说明见 [版本管理与隐私](docs/version-control.md)。克隆后需按该说明启用本地提交钩子。

## 验证与开发

```powershell
python -m unittest discover -s tests -v
python -m compileall -q agent_switch
node --check web/app.js
node --test tests/browser_session_extension.test.cjs
```

测试使用隔离文件、虚拟凭据或临时 DPAPI 数据，以及仅本机的假上游。覆盖配置恢复、并发变更、流式透传、认证隔离、重定向、用量去重、思考字段、计费和签到状态；不需要真实 API key，不触发付费模型调用。浏览器验收也使用独立的 Codex 配置目录，已验证服务商保存、切换预览、应用和备份恢复。

调研来源、与 ccauth / cc-switch 的差异和协议支持依据见 [调研记录](docs/research.md)。
