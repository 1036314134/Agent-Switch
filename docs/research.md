# Agent Switch 调研与兼容范围

核验日期：2026-11-25。以下区分上游公开能力、本项目实现和本机已验证条件；软件版本升级后，非公开的凭据格式及会话文件结构可能变化。

## 参考项目

### ccauth

ccauth 当前主脚本版本为 1.4.1，采用 MIT 许可证。它以命名快照保存登录态，支持 Claude Code、Gemini CLI 多账号，并扩展了 Antigravity 中转、Codex 模型分流、公益站签到、余额显示与图形界面。切换前回存当前凭据，避免丢失客户端轮换后的令牌。其 Windows 版覆盖账号与签到；README 明确 Antigravity 第三方桥和 Codex 分流仅在 macOS 提供。

- [项目中文说明](https://github.com/qzkinhit/ccauth/blob/main/README.zh-CN.md)
- [主脚本](https://github.com/qzkinhit/ccauth/blob/main/ccauth)
- [MIT 许可证](https://github.com/qzkinhit/ccauth/blob/main/LICENSE)

ccauth 切换命名账号前按身份匹配当前登录，回存客户端轮换后的凭据。它的 Codex 路由会从流式响应的完成事件读取用量。Agent Switch 同样区分客户端请求参数和上游响应元数据。[账号回存](https://github.com/qzkinhit/ccauth/blob/04d1780f254e7033f5ef16bd4730872dfe3056fb/ccauth#L483-L506) · [流式用量处理](https://github.com/qzkinhit/ccauth/blob/04d1780f254e7033f5ef16bd4730872dfe3056fb/ccauth#L3556-L3583)

ccauth 的桌面 Antigravity 接入通过本地桥实现：把生成请求转成 Gemini 接口，并处理客户端的账号、模型列表及配额请求。上游实现会缓存账号响应并改写部分模型和配额显示。这不等于 Antigravity 桌面原生支持任意 API 地址。本项目不使用模拟满额配额来表示实际服务状态。

### CC Switch

CC Switch 采用 MIT 许可证，提供供应商切换、本地路由、会话日志导入、用量统计和自定义定价。当前版本的用量来源包含路由响应和本地日志，已经存在 Antigravity 会话解析，包括 Orchestrator 每次生成所用的模型。因此不能把“所有版本均无法识别思考相关信息”作为产品前提。

- [项目说明](https://github.com/farion1231/cc-switch)
- [用量统计手册](https://github.com/farion1231/cc-switch/blob/main/docs/user-manual/zh/4-proxy/4.4-usage.md)
- [许可证](https://github.com/farion1231/cc-switch/blob/main/LICENSE)

CC Switch 4.0.42 将第三方 Codex 服务商投影到稳定的 `custom` 路由，账号登录态和服务商密钥分别处理。其会话导入会将会话模型同时写入模型与请求模型字段。Agent Switch 将这一来源标为「会话模型」，只有回包或能精确关联到同一响应的元数据才显示为返回模型。[Codex 路由配置](https://github.com/farion1231/cc-switch/blob/v4.0.42/src-tauri/src/live/project/codex.rs) · [会话用量入库](https://github.com/farion1231/cc-switch/blob/de14050163aca0d8341c0b66f25c8af2d65e268a/src-tauri/src/services/session_usage_codex.rs#L3025-L3040) · [用量柱状图](https://github.com/farion1231/cc-switch/blob/de14050163aca0d8341c0b66f25c8af2d65e268a/src/components/usage/UsageTrendChart.tsx)

本项目重点分别展示请求模型、服务端返回模型、请求思考参数和返回的推理 token 数，并保留证据来源。请求参数、服务端回显和本地配置代表不同层面的信息，不能合并成一个未经验证的“实际强度”。

## Antigravity 的两种接入范围

### CLI：官方支持 Gemini 兼容端点

官方文档说明，`agy` 的 API 模式需在 `~/.gemini/antigravity-cli/settings.json` 设置 `modelProvider: "gemini"`，并通过进程环境传入 `GEMINI_API_KEY`。自定义 Gemini 端点使用 `GOOGLE_GEMINI_BASE_URL`。仅设置 API key 不会启用这种模式。

- [官方认证及自定义端点文档](https://antigravity.google/docs/install/)
- [CLI 设置路径](https://antigravity.google/docs/cli/using/)
- [官方安装说明](https://antigravity.google/docs/getting-started/)

Agent Switch 为每个供应商创建独立的 `antigravity/profiles/<id>/antigravity-cli/settings.json`，通过 `agy --gemini_dir=<私有目录>` 启动。API key 和端点只存在于启动的子进程环境；上游密钥留在本地服务内，CLI 接收本地代理专用密钥。这个隔离方式也见于 [CC Switch 的 Antigravity 配置实现](https://github.com/farion1231/cc-switch/blob/main/src-tauri/src/agy_config.rs)。

独立目录有独立设置和会话。本版不自动共享官方目录中的 MCP、Skills 和自定义规则；需要这些配置时，应在对应 CLI 中配置。`settings.model` 使用客户端显示名，供应商的 API 模型 ID 不应直接视作显示名。界面可配置显示名或在 CLI 中选择其支持的模型。

Windows 官方默认安装目录为 `%LOCALAPPDATA%\agy\bin`。本机调研时未发现独立 `agy` CLI；安装与首次交互登录需要使用官方客户端。本项目不会通过安装脚本自动修改系统。

### 官方账号：精确凭据快照

ccauth 使用 go-keyring 的服务名 `gemini`、账号名 `antigravity`。go-keyring 的 Windows 实现以 `service:username` 作为通用凭据目标名。因此本项目仅操作精确条目 `gemini:antigravity`，不枚举其他凭据、不读取浏览器密码库。

- [ccauth 官方会话实现](https://github.com/qzkinhit/ccauth/blob/main/ccauth)
- [go-keyring Windows 条目命名实现](https://github.com/zalando/go-keyring/blob/master/keyring_windows.go)

本机已通过只读 `CredReadW` 核实该条目存在，且属于可识别的 JSON 会话格式。验证没有写回凭据，没有执行登录或推理。账号快照保存在本项目的加密凭据存储中。切换要求先退出 Antigravity 和 agy；切换前保存备份、回存当前账号的新令牌，写入后再次读取核验。校验失败会尝试恢复原值。未识别的格式直接报错，不覆盖现有登录态。

这种支持针对当前独立 App/CLI 的兼容凭据格式，不能推导为所有历史 IDE 版本均已支持。令牌失效后的重新认证仍由官方客户端完成。

### 桌面第三方：原生 Enterprise Gateway

本机安装的 Antigravity App 为 **2.35.2**。读取可执行文件版本信息和 `resources/app.asar` 中的配置路径，确认本版本使用 `~/.gemini/config/config.json`。原生 Gateway 从 App 2.15.0 起提供；2.15–2.29 的用户配置位于 `~/.antigravity/settings.json`，2.30 起使用新路径。

[官方部署说明](https://docs.cloud.google.com/gemini/enterprise/docs/ai-developer-tools/deploy-enterprise-gateway)定义的配置为：

```json
{
  "gateway": {
    "enabled": true,
    "url": "http://127.0.0.1:19876/proxy/<provider-id>",
    "apiKey": "<local-proxy-key>",
    "wireProtocol": "openai"
  },
  "models": {
    "defaultModelId": "gemini-4-carbon",
    "list": [{"modelId": "gemini-4-carbon"}]
  }
}
```

`wireProtocol` 为 `openai` 时，客户端追加 `/v1/models` 和 `/v1/chat/completions`；为 `genai` 时使用 `/v1beta/models/...:streamGenerateContent`。原生认证为 Bearer key。Gateway URL 应使用根地址或代理前缀，避免重复 `/v1`。[Magpie 的桌面集成](https://github.com/yetone/magpie/blob/e9921672ba01aa105aebd6ef0cd05a6c7174c0f9/internal/agent/antigravity.go)提供了同样的字段和版本路径，并使用本地 HTTP Gateway。

软件默认把原生 Gateway 指向已有本机代理，真实上游 key 留在 DPAPI 存储中；选择客户端直连时，按原生要求将上游 key 写入 Antigravity 本机配置，界面明确提示该存储方式。切换覆盖 Gateway、默认模型、模型列表及列表来源，保留其他语义字段，避免旧供应商的自定义认证头或模型目录继续生效。启用前的官方模型设置保存在本机加密存储中，用于恢复 Google 连接；每次文件变化另存完整加密备份。

[官方连接说明](https://docs.cloud.google.com/gemini/enterprise/docs/ai-developer-tools/connect-enterprise-gateway)给出的优先级为管理员文件、环境变量、用户配置。管理员文件位于 `%ProgramData%\Antigravity\admin_settings.json`，其中显式关闭、非空 URL / key / 协议 / 自定义头、证书或模型目录均可能覆盖用户选择。软件读取后阻止存在相关管理员覆盖的切换。Gateway 启用状态区分显式 `false` 与未填写；只有 URL 且未填写启用状态时，原生加载器会启用 Gateway。用户和管理员加载器支持注释及尾逗号，软件兼容读取，并在修改前备份原始字节。

应用配置前需要完全退出桌面应用。通过 Agent Switch 启动会保存所选连接设置，并清理或设置该子进程的 Gateway 环境变量。Gateway 模式与 Google 订阅路由分别使用，恢复官方连接不改写 OAuth 凭据。AnyRouter 的 Carbon / Neon 已发布公告不构成通道兼容性证据；真实站点调用仍需用户在本机配置后验证。

## 思考强度、模型与 token 的证据

Antigravity CLI 官方支持 `/effort`，可用档位取决于所选模型。`agy -p "/effort" --output-format json` 用于只读查询；`--effort` 只覆盖本次启动。保存的强度选择不保证第三方站点接受或执行相同档位。

- [官方 effort 命令](https://antigravity.google/docs/cli/commands/effort/)
- [模型选择说明](https://antigravity.google/docs/models/)

Gemini 请求中的 `generationConfig.thinkingConfig.thinkingLevel` 和 `thinkingBudget` 表示请求参数；响应 `usageMetadata.thoughtsTokenCount` 表示供应商报告的推理 token 数，`modelVersion` 表示返回的模型版本。缺少字段应显示未知，不从输出长度或延迟猜测强度。第三方服务可以改写模型字段，客户端观察不能独立证明服务端实际运行的权重或内部推理预算。

- [Gemini thinking 文档](https://aistudio.google.com/docs/thinking)
- [Gemini 生成响应字段](https://aistudio.google.com/api-reference/generate-content)

OpenAI 兼容请求应分别记录 `reasoning.effort`、返回 `reasoning` 信息和 usage 中的推理 token。供应商忽略参数时，软件仍只能展示请求事实及已返回的证据。订阅账户的 API 单价等价费用是估算，不能当作实际账单。

## 会话与用量解析依据

CC Switch 的 Antigravity 解析识别以下导出路径：

```text
~/.gemini/antigravity-cli/brain/<session>/.system_generated/logs/transcript_full.jsonl
~/.gemini/antigravity/brain/<session>/.system_generated/logs/transcript_full.jsonl
```

完成的 `PLANNER_RESPONSE` 行提供输入、输出、缓存读写计数；同一 `step_index` 的后续行可替换旧状态。模型缺失时不能套用今天的配置补写历史。伴随 `conversations/<session>.db` 保存逐次生成元数据；其 protobuf 字段属于版本相关结构，应只读处理，并在未知格式下保留未知结果。

- [转录文件解析](https://github.com/farion1231/cc-switch/blob/main/src-tauri/src/session_manager/providers/agy.rs)
- [Antigravity 用量导入](https://github.com/farion1231/cc-switch/blob/main/src-tauri/src/services/session_usage_agy.rs)
- [原生数据库模型解析](https://github.com/farion1231/cc-switch/blob/main/src-tauri/src/services/session_usage_agy/native_models.rs)

对 OpenAI/Gemini，输入 token 通常已包含缓存命中部分，计费时需避免重复计算。Gemini 的候选输出与思考 token 分开报告；解析器应根据协议语义形成计费输出。流式响应里的累计 usage 不能逐帧相加。缺失用量或价格应显示未知或未定价。

- [CC Switch 响应用量解析](https://github.com/farion1231/cc-switch/blob/main/src-tauri/src/proxy/usage/parser.rs)
- [CC Switch 计费实现](https://github.com/farion1231/cc-switch/blob/main/src-tauri/src/proxy/usage/calculator.rs)

## 公益站签到

ccauth 的 NewAPI 签到读取 `/api/user/checkin` 状态，按需 POST 签到，再查询 `/api/user/self`。站点账号令牌与模型 API key 是不同凭据。部分站点采用 Cookie、部分使用短期 bearer 和刷新凭证，部分在每日首次登录时发放额度；不能仅凭站点名称假定协议一致。

签到成功需要校验业务响应；HTTP 200 本身不足以判定。验证码或登录过期应显示需人工处理。额度单位与美元兑换比例依站点而异，不能把某个站点的换算常数用于所有站点。参考 [ccauth 签到实现和适用条件](https://github.com/qzkinhit/ccauth/blob/main/README.zh-CN.md#每日签到)。

### Wududu 公开前端核验

已只读检查 [Wududu 的个人页](https://wududu.edu.kg/profile) 对应的 [公开异步脚本](https://wududu.edu.kg/static/js/async/68669.399147b429.js)。该版本调用 `GET /api/user/checkin?month=YYYY-MM` 查询月份状态，调用 `POST /api/user/checkin` 签到；启用 Turnstile 时追加验证令牌。页面读取 `data.stats.records` 中的 `checkin_date` 和 `quota_awarded`，并读取当天状态。这个证据支持选用 NewAPI 签到接口，但不能证明用户登录凭据仍有效或实际奖励到账。调研没有携带 Cookie、没有发送签到 POST。

## 当前验证范围

Antigravity 适配器测试使用临时目录、模拟凭据存储和模拟进程启动，覆盖官方账号备份、原生桌面 Gateway、OpenAI / Gemini 协议、直连 / 本地转发、JSONC、管理员覆盖、版本迁移路径、官方模型恢复、并发变更保护和失败回滚。本地模拟上游覆盖模型列表、工具调用及逐块流式响应和用量解析。验证没有切换真实登录态或向第三方发送推理请求；真实 AnyRouter Carbon 调用和 CLI 实机端到端验证仍未进行。
