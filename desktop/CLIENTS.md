# 在工作台使用本机客户端

桌面识别、登录核对、推理授权是三件事。新环境默认没有推理授权。开发者从 Git 检出后可以按[独立桌面说明](SUBSCRIPTIONS.md#从-git-运行独立桌面)启动，不需要在项目中添加账号或模型 API 密钥。目录按**当前主机**动态检测，不包含开发机路径或授权。

## 用户操作

1. 在「设置 → 订阅与模型 → 模型来源」搜索客户端名、命令名或适配器。未安装和缺少配套程序会显示原因。重新检测只检查文件，不运行客户端、不查看账号、不联网查询用量。
2. 先在受信任的官方客户端登录。点「查看并授权」，核对程序、参数与目录，再允许检查。CLI 此时可能联网刷新登录、查询目录或创建空会话，工作台不发送任务。核对返回的账号、模型与能力。账号无法识别时界面会标注，不能据此确认套餐。
3. 确认当前账号只用套餐，关闭额外消费、自动付费回退、自行执行工具或加载插件等选项，再点「授权并使用」。无法确认时请取消。新接入的客户端授权一小时有效，OpenCode Go 和 Codex 的确认期为 24 小时。换模型、刷新、重启均不续期。
4. 在任务输入框点固定宽度的模型名或输入 `/model`，直接切换当前授权允许的模型。悬停模型名可看完整名称和来源。长列表可搜索。有效授权下的切换不需要再进设置。改用另一来源需要明确确认。切换影响此桌面的后续请求，包含可能发送的会话历史、工具结果和图片。忙碌时先等任务结束或停止。
5. 授权到期或额度用完时可先保留草稿。授权过期需重新核对。用量恢复后可刷新。在设置解绑不退出客户端本身，旧任务不会自动改用别的账号或按量服务。解绑不能撤回已经发出的请求。

### 调整 Go 辅助模型

在输入框旁点当前模型，选择「调整辅助模型」。向量检索和快速判断可分别启用或关闭。保存之前不会发送任务，保存后主模型和费用确认的到期时间不变。只有本次核对的 Go 目录内模型可选。检索会把查询、记忆或知识片段等相应内容发给 Go 生成向量，快速判断会发送待判断内容。它们与对话共用订阅额度。保持关闭时不会额外接入其他模型服务。

### 额度怎样读

输入框底部的订阅图标位于草稿箱右侧。仅显示已绑定的订阅来源，不包含仅检测到的程序和本机权重。当前订阅排在最前，每页最多显示 3 个。超过 3 个时，用页码旁的箭头翻页。翻页不会切换来源或发起额度查询。点击每个图标可独立查看详情，按 Esc 或点空白处关闭。短条按各周期表示余量，窄窗口精简为图标。缺少读数时不估算额度。非当前订阅只展示已保存的上次核对信息，查看时不会启用、切换或启动对应客户端。

- **OpenCode Go** 分别显示 5 小时、本周和账期等窗口的剩余额度与重置时间。模型共享同一工作区的额度，换模型不会重置。先按[官方说明](https://opencode.ai/docs/console/go/#usage-beyond-limits)关闭 Use balance，或核实服务端零支出预算。普通用量查询无法确认付款开关。
- **Codex** 显示 [App Server](https://developers.openai.com/codex/app-server/) 返回的订阅窗口。点数未知、额外点数可用或套餐用量不可核实时暂停。
- **Claude Code** 仅展示官方 CLI 最近明确报告且仍有效的限额窗口，含适用的模型专属窗口。没有回报时可看 [Claude 用量](https://claude.ai/settings/usage)。无需为查询额度专门发起推理。[事件字段参考](https://github.com/anthropics/claude-agent-sdk-python/blob/6194733ee06e0a032d1c34afaafe0363d23aeb1e/src/claude_agent_sdk/_internal/message_parser.py#L362)。
- **Cursor、Gemini、其他 ACP** 无法从会话上下文推断套餐余量。未提供时如实标注。可查 [Cursor 用量](https://cursor.com/dashboard/usage) 或在有资格使用的 [Gemini CLI](https://geminicli.com/docs/get-started/) 执行 `/stats model`。
- 额度、上下文容量和令牌费用估算分别展示。「系统状态与用量」中的令牌估算不等于账单。网络失败时查看上次核对时间，重试不会发送草稿。

## 各类登录和安全边界

- **Claude Code** 仅在用户同意后通过本地官方 CLI 核对个人订阅与登录方式，拒绝 API 方式和显式额外用量。sonnet、opus、haiku 是候选别名，最终可用性受订阅与客户端版本限制。只供符合[个人套餐条件](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)和[客户端使用条款](https://code.claude.com/docs/en/legal-and-compliance)的本人本机使用。工作台不提取或转发 Claude 的 OAuth 令牌。
- **Gemini CLI** 要求单独的 Google 登录、可核对的组织身份和有效资格。检测到环境文件、MCP、钩子或 API 路由配置时停止。根据[个人版停服公告](https://developers.google.com/gemini-code-assist/docs/deprecations/code-assist-individuals)，个人账号不应当作仍可用的订阅。非 Gmail 邮箱也不证明[组织资格](https://docs.cloud.google.com/gemini/docs/codeassist/sunset)。Antigravity 是单独来源，不继承 Gemini 授权。
- **Cursor** 需要能正常报告登录身份和可锁定模型的版本，须关闭按量使用。同时核对登录、ACP 会话和 Cursor 的扩展模型目录。默认 Fast 加速、额外点数或按量消费标记会排除对应模型。旧版明确不支持扩展目录时使用标准 ACP 模型列表。系统凭据存储与私有配置目录的行为因平台而异。
- **其他客户端与自定义适配器** 首次核对时会显示专用目录。用客户端自己的登录流程在该目录设置独立 HOME、USERPROFILE 与对应 XDG 目录，关闭额外付费、回退和工具自动执行。不要把日常客户端配置、令牌或项目的 .env 复制到目录。系统密钥库或代理服务可能独立于 HOME，隔离工作目录和环境变量无法实现操作系统级沙箱。
- 工作台使用环境白名单与临时工作目录，不把项目目录用作客户端工作目录，不向客户端进程转交模型 API 环境变量。第三方进程本身仍可访问操作系统允许的文件与网络。只运行可信且经过核实的程序。即使开启审批，也无法拦截客户端没有通过 ACP 报告的操作、隐藏的内部路由或事后才通知的费用。
- **只允许有可核对回执的运行**时，优先使用 [Go 订阅模式](../docs/CONFIGURATION.md#仅使用-opencode-go-订阅)。通用 CLI 不提供等价保证。遇到显式按量计费、异常费用或不明消费时阻止当前操作或暂停授权。客户端已经产生的支出无法撤销。MCP、插件和命令本身的对外服务需另行核实。

在「订阅与模型」的当前来源或「系统状态与用量」中展开「已核实」即可看 Go 本机分模型明细。表格按当前账号的历史回执统计已核实请求、Token 和订阅用量折合值。前者不会随 5 小时窗口归零。回执报告的余额扣费单独统计，未核实的请求不会计为成功。会话统计含历史使用的其他来源，也可能缺少后台向量请求，因此与当前账号的订阅记录范围不同。不要将两组数字相加。

## 工作台保留什么

平台保留 Agent 循环、历史、分工、工具声明、参数校验、权限审批、工具执行、结果回传和工作台内的任务记录。Skill、插件和 MCP 继续由工作台加载，无须按客户端各安装一份。不会导入外部客户端的插件、工具或联机权限。外部客户端仅为每轮推理返回文本或一个结构化工具决策。新客户端不会自动接管旧的异步任务。

| 能力 | 新接入的 CLI / ACP |
| --- | --- |
| 原生工具与子 Agent | 每步由工作台重放必要上下文，模型必须遵守结构化协议。无效参数、跨会话消息、CLI 自行调用工具或索要权限会中止。模型不遵守协议、上下文不足或限流时会失败 |
| 会话与连续研究 | 支持普通多轮与工具往返，回复按完整决策返回，不逐字显示。不能保证可核验的逐笔成本，禁用要求硬预算的后台研究 |
| 记忆、Wiki、插件与证据 | 保留工作台侧文本、文件、工具与已有数据。不给这些入口另配外部模型。不提供向量模型或独立快速判断 |
| Computer Use、图像与可视化 | 工具和审批仍在工作台。识图需要客户端和已选模型都支持图像，电脑控制须单独授权。声明支持并不保证实测可看屏 |
| 异步任务、移动与网页 | 继续使用原有任务、权限与恢复机制。远端不能给本机授权。提交后的作业独立运行，后续推理仍受授权检查。收费和登录状态不会写入共享会话 |

## 开发者接入

[路由表](../tcode_agent/providers/client_routes.py)列出固定命令。[客户端目录](../tcode_agent/providers/client_catalog.py)只检测安装情况。[进程](../tcode_agent/providers/client_process.py)、[ACP](../tcode_agent/providers/client_acp.py)、[授权](../tcode_agent/providers/client_subscription.py)、[用量](../tcode_agent/providers/client_metering.py)与[模型适配器](../tcode_agent/providers/client.py)相互独立。界面只提交来源、程序指纹、票据、版本与模型，不接受任意命令、URL 或凭据。

以下是已有 Go、Codex、Ollama、LM Studio 和 llama.cpp 之外的 45 个目录项。34 个有客户端命令入口，4 个要求单独的配套程序，7 个提供自定义接入约定。表中命令是核对入口，不证明本机版本可用、有订阅、能够按套餐计费或通过真实推理。部分入口另有运行时依赖，如 Ante 的 ante-acp 和 Rovo Dev 的 ACP 组件。应用不执行包管理器、不下载模型、不自行安装任何适配器。

| 客户端 | 接入 | 核对命令或所需本地程序 |
| --- | --- | --- |
| Claude Code | Claude CLI | `claude --safe-mode --restricted auth status` |
| GitHub Copilot CLI | 客户端 ACP | `copilot --acp` |
| Gemini CLI | 客户端 ACP | `gemini --acp --approval-mode default` |
| Cursor CLI | 客户端 ACP | `cursor-agent --disable-auto-update acp` |
| Kiro CLI | 客户端 ACP | `kiro-cli acp` |
| Muse Code | 客户端 ACP | `muse acp` |
| Grok | 客户端 ACP | `grok agent stdio` |
| OMP | 客户端 ACP | `omp acp` |
| Prime Agent | 客户端 ACP | `prime-agent --mode acp` |
| Antigravity | 客户端 ACP | `agy acp --process-per-session` 或 `antigravity acp --process-per-session` |
| Ante | 客户端 ACP | `ante acp` |
| Goose | 客户端 ACP | `goose acp` |
| Kilo Code | 客户端 ACP | `kilo acp` |
| Charm Crush | 客户端 ACP | `crush acp` |
| Auggie | 客户端 ACP | `auggie --acp` |
| Autohand | 客户端 ACP | `autohand --acp` |
| Cline | 客户端 ACP | `cline --acp` |
| CodeBuddy | 客户端 ACP | `codebuddy --acp` 或 `cbc --acp` |
| Command Code | 客户端 ACP | `command-code acp` |
| DeepSeek Harness | 客户端 ACP | `dsh --profile acp` |
| Reasonix | 客户端 ACP | `reasonix acp` |
| Devin | 客户端 ACP | `devin acp` |
| Droid | 客户端 ACP | `droid exec --output-format acp-daemon` |
| Kimi Code | 客户端 ACP | `kimi acp` 或 `kimi-code acp` |
| MiniMax Code | 客户端 ACP | `mcode acp` |
| Qoder CLI | 客户端 ACP | `qodercli --acp` 或 `qoder --acp` |
| Qoder CLI CN | 客户端 ACP | `qoderclicn --acp` 或 `qodercn --acp` |
| Qwen Code | 客户端 ACP | `qwen --acp` |
| Atlassian CLI | 客户端 ACP | `rovo acp` 或 `acli rovodev acp` |
| Hermes | 客户端 ACP | `hermes acp` |
| OpenClaw | 客户端 ACP | `openclaw acp` |
| TRAE CLI | 客户端 ACP | `traecli acp serve` |
| MiMo Code | 客户端 ACP | `mimo acp` |
| JCode | 客户端 ACP | `jcode acp` |
| Pi | 另装适配器 | `pi-acp` |
| Amp | 另装适配器 | `amp-acp` |
| ZCode | 另装适配器 | `zcode-acp` |
| Mistral Vibe | 另装适配器 | `vibe-acp` |
| Orca CLI | 自行提供 | `benchthread-orca-acp` |
| Aider | 自行提供 | `benchthread-aider-acp` |
| Codebuff | 自行提供 | `benchthread-codebuff-acp` |
| Freebuff | 自行提供 | `benchthread-freebuff-acp` |
| Continue | 自行提供 | `benchthread-continue-acp` |
| MiniMax | 自行提供 | `benchthread-minimax-acp` |
| OpenClaude | 自行提供 | `benchthread-openclaude-acp` |

### 开发者离线回归

在安装本项目测试依赖的环境里，从仓库根目录运行以下命令。第一组是常规回归，第二组单独启动较多短进程，按需运行。

```sh
python -m pytest -q tests/p0/test_subscription_consent.py tests/p0/test_opencode_go.py
python -m pytest -q tests/p0/clients_acceptance.py
```

[逐项测试](../tests/p0/clients_acceptance.py)在测试专用目录中创建同名入口，保留主机的路由、参数和授权逻辑。进程加载器只运行[离线协议对端](../tests/p0/clients_peer.py)，不会执行本机安装的 CLI。覆盖 45 个入口的显式授权、模型切换、子 Agent 克隆、图像传递、工具往返和解绑，还覆盖 v1/v2、费用异常、账号切换、取消和拒绝。真实客户端的兼容性、服务方账单和模型表现必须分别核实。

### 如何接入受信任的 ACP 程序

- 对 7 个没有直接命令的来源和 4 个需要配套程序的来源，如果还没有可用的适配器，在「模型来源」搜索客户端，点击「选择适配器」。通过系统文件选择器指定本机已经安装的、无启动参数即可使用标准输入输出的独立 ACP 程序，Windows 限 .exe。不要选择普通交互终端、包管理器或项目脚本。目录记录不等于程序已具备 ACP 能力。
- 选择时不会执行文件。接着通过「查看并授权」核对实际路径、专用登录目录、账号、计费和模型。程序移动、升级或失效时停止使用。先解绑再「移除关联」，不会删除程序或凭证。授权和选择记录都保存在各自的桌面实例内，不写入 Git 或工作区。

- 主机环境可指定绝对目录 `TCODE_CLIENT_BIN_DIR`，否则在 `~/.local/share/benchthread/adapters` 查找自定义 `benchthread-<来源 ID>-acp`，Windows 使用可执行文件。显式放置的适配器优先于原生命令，桌面会展示具体路径。应用不从工作区读取启动参数。程序位置或文件标识变化后重新核对。特殊位置的原生登录目录可用 `TCODE_CLIENT_LOGIN_HOME` 指定。
- 通过标准输入输出使用 ACP JSON-RPC。支持 `initialize`、`session/new`、模型列表及设置、`session/prompt`、文本更新与结束通知。工作台不提供终端、文件系统或 MCP 服务器。仅支持自动路由、无可锁定模型、API 专用或要求跳过权限审批的客户端无法通过核对。
- 模型单步返回 `{"answer":"..."}` 或 `{"calls":[{"name":"...","arguments":{}}]}`。只接受工作台当步提供的工具与有效参数。工具结果在下一步由工作台传回。查看[离线契约用例](../tests/p0/test_subscription_consent.py)。
- 设计参考 [Orca 的启动命令](https://github.com/stablyai/orca/blob/e4c70a626078c5c119ce1f5423c211364a433afe/src/main/acp/launch/acp-launch-command.ts)和 [Cursor 模型目录](https://github.com/stablyai/orca/blob/e4c70a626078c5c119ce1f5423c211364a433afe/src/main/acp/acp-dialects/cursor-model-catalog.ts)、[T3 Code 的协议实现](https://github.com/pingdotgg/t3code/blob/main/packages/effect-acp/src/client.ts)与[提供商配置](https://github.com/pingdotgg/t3code/blob/main/docs/user/providers-acp.md)，并核对 [ACP 注册表](https://github.com/agentclientprotocol/registry)。[Wisp Science](https://github.com/xuzhougeng/wisp-science/blob/87c55c6cf2adac79d8d545a163cedba6852e3491/crates/wisp-llm/src/responses.rs)、[Pydantic AI 的订阅 Provider](https://github.com/pydantic/pydantic-ai/blob/89b3fac60bb227f6222f7f096e770dbc0b277875/pydantic_ai_slim/pydantic_ai/providers/openai_chatgpt.py)与[工具往返测试](https://github.com/pydantic/pydantic-ai/blob/89b3fac60bb227f6222f7f096e770dbc0b277875/tests/providers/test_openai_chatgpt.py#L664)用于对照分层和测试。每个来源单独核对认证和计费。
