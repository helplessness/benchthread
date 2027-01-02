# 订阅与本地模型

BenchThread 负责对话历史、Agent 调度、工具选择、审批和任务恢复。每个接入适配器负责本机识别、账号核对、模型目录、请求和回执。使用已经支持的来源，无须给每个客户端再装一份 BenchThread 插件。原生 Skill、插件和 MCP 服务仍由工作台加载。其他客户端安装的插件、记忆、MCP 配置和授权不会自动导入。

## 首次使用

1. 在官方客户端登录，或在自己管理的本地服务中加载模型。
2. 在桌面打开「设置 → 订阅与模型 → 模型来源」。检测只检查命令和登录数据库是否存在。重新检测不会执行客户端、读取账号、探测端口或开始推理。
3. 点击「查看并授权」。第一次确认只允许读取这次的账号、额度与模型目录，或查询指定本地端口的已加载模型。此时可以取消。
4. 核对工作区或脱敏邮箱、模型和能力，确认费用保护后点击「授权并使用」。本机仅保存选择、账号绑定摘要、展示信息和用量记录，不复制客户端的令牌。核对票据一次有效，五分钟过期。
5. 新建任务，点击输入框旁的模型名或输入 `/model` 可切换模型或选择其他已有授权。模型栏宽度固定，悬停可查看完整名称和来源。
6. 在输入框底部「草稿箱」右侧查看已绑定的订阅。当前订阅排在第一页首位，每页最多 3 个。超过 3 个时，用左右箭头翻页。点任一图标可查看该账号可用的额度信息和重置时间。翻页和查看详情都不会切换模型。需要解绑时点「管理订阅与模型」。

使用 Go 时，在模型菜单中点「调整辅助模型」可开启或关闭向量检索和快速判断。两项都默认关闭，开启后会把相应内容发给同一个 Go 工作区。点击「系统状态与用量」中的令牌明细，再展开「已核实」可按模型核对订阅消耗和报告的余额扣费。详见[客户端与额度](CLIENTS.md#额度怎样读)。

切换影响这台桌面承载的主对话、子任务和受支持的辅助推理。在旧任务里切换会让新来源接收后续需要的历史内容，可能包括工具结果和已经授权附带的图片。后台任务仍受原有授权、模型快照及预算限制，过期或不匹配时需要先核对。运行中的任务需要先停止或完成。

撤销当前绑定会暂停后续调用，保留官方客户端的登录和已生成的任务记录。已提交的请求无法撤回。只有明确确认「切回我的模型」后才恢复原有服务，原有服务可能按量计费。网页和移动端不能代替本机桌面管理员授予权限。

## 来源与限制

| 来源 | 使用条件 | 能力边界 |
| --- | --- | --- |
| OpenCode Go | OpenCode V2 当前工作区有有效登录，Go 目录明确覆盖该模型，支持 Chat Completions 和工具 | 保留原生工具、分工与研究预算。仅在同一订阅明确提供时可选向量和快速判断模型。看屏还需要视觉模型和电脑控制权限 |
| Codex · ChatGPT | 官方 Codex CLI 支持隔离动态工具、临时线程、历史注入和套餐内可用状态。个人 Plus 或 Pro 系列需要通过逐次核对 | 仅允许标准速度。按模型声明接收内嵌图片。动态工具交回工作台审批执行。暂不提供向量、专用快速判断或硬预算后台研究。没有 Go 的逐笔扣费回执 |
| Ollama | 本机 11434 端口，通过 [运行模型列表](https://docs.ollama.com/api/ps) 和 [模型信息](https://github.com/ollama/ollama/blob/main/docs/api.md#show-model-information) 核对驻留模型 | 排除远程和云端标识。工具与图片依赖模型能力和本地服务协议 |
| LM Studio | 本机 1234 端口，读取 [已加载的 LLM 实例](https://lmstudio.ai/docs/developer/rest/list) | 未加载、仅向量和明确未训练工具调用的模型不会列出 |
| llama.cpp | 本机 8080 端口，核对 [llama-server](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) 中的已加载状态及单实例属性 | 工具依赖对话模板。训练窗口不能直接当作当前实例的上下文大小 |
| Claude Code、GitHub Copilot CLI、Gemini CLI、Cursor、Kiro、Pi 等 | 见[45 个客户端入口及使用条件](CLIENTS.md)，需要兼容版本、有效登录与可确认的计费设置 | 通过 CLI 或 ACP 获取单步决策。工作台负责执行工具。部分程序需安装适配器，不保证可核验余额或支持硬预算研究 |

本地模型只使用固定的 IPv4 回环地址，不转发模型密钥、环境代理或重定向，不下载模型。服务需要支持 OpenAI 兼容的 Chat Completions 和原生工具调用。没有工具能力元数据时，界面会提示需要实测。模型窗口需要容纳平台说明、工具、会话和回复。空间不足时，请增大客户端的上下文设置后重新授权。只有你能确认本机端口背后没有配置远程中转。当前本地适配器不提供向量、专用快速判断或硬预算后台研究。

## 工具调用时的行动说明

普通聊天、侧聊和工作流阶段共用同一套旁白规则。首次操作会交代要核对什么；有新发现、遇到障碍或改变方向时再补充。同一目的的连续查询不会逐次播报。没有工具操作的普通问题直接回答。

优先显示模型给出的公开文字。支持增量文字的来源可以边生成边显示，明确标记的阶段说明按段接收。只返回工具决策的来源可以在同一批里附带说明：支持并行函数调用时用 `update_topic`，客户端协议用 `calls` 旁的 `commentary`。完整校验后再显示，工作流也只把已分类的公开段落同步给主会话。两者都没有时，工作台根据操作类型提供简短提示，不会把私有推理或工具参数拿来补写。

说明本身不执行工具，也不算成功回执。工作台不会为补写旁白另调一个模型。若模型只返回说明而没有实际操作，该次仍计入原有回合预算，下一步不再提供独立说明入口。

## 费用与隐私

- **Go** 请先到 [OpenCode 控制台](https://opencode.ai/docs/console/go/#usage-beyond-limits)关闭对应工作区的 **Use balance** 并保持关闭。普通用量接口不能证明这个开关的状态。本机确认有效 24 小时，也可选择核实服务端工作区零支出预算。无权限读取预算时该选项无法通过。具体计费字段、无回执中断、限流与命令行模式见[仅使用 Go 订阅](../docs/CONFIGURATION.md#仅使用-opencode-go-订阅)。
- **Codex** 使用 [Codex App Server](https://developers.openai.com/codex/app-server/) 和 ChatGPT 登录。仅在标准套餐用量获准、无可用附加点数、额度可核对时启用。遇到 API Key 登录、团队方案、账号变化、未知点数或无法隔离工具的旧 CLI 会停止。确认有效 24 小时。[官方用量政策](https://developers.openai.com/codex/pricing/)可能发生变化。服务端没有提供 Go 式逐笔扣费凭证，不能用客户端统计证明零费用。
- **工具与插件** 模型授权不会开启电脑控制，也不会更改工具审批范围。独立 MCP 服务、插件和用户执行的命令可能自行联网或付费。它们不受模型 Provider 的请求限制。只启用已经审核并获准使用的服务。
- **外部客户端** 通用终端或 ACP 连接不能单独证明模型路由、工具权限和套餐计费。比如 [Claude Code 账号使用规则](https://code.claude.com/docs/en/legal-and-compliance)对第三方使用订阅登录有限制。这里不会导出其他客户端的密钥。

## 从 Git 运行独立桌面

在仓库根目录使用[桌面运行环境](README.md#打开方式)。macOS 开发环境需要 Python 3.12+ 和 Node.js 22.19+。首次依赖准备可能需要联网。无需把任何模型密钥写入仓库。

```sh
./scripts/start_desktop.sh --test-instance --preview-clients --show-test-ui
```

已有桌面环境和已构建的 Web 前端时可直接执行以下命令。默认创建一次性目录，关闭后清理。仅需要跨次保留独立预览时，可将 `TCODE_SUBSCRIPTION_PREVIEW_DIR` 指向父目录已存在、目标目录尚未创建的绝对路径。再次运行可复用本功能创建的专用目录。不要指定日常桌面的数据目录。

```sh
npm --prefix desktop run dev:subscriptions
```

桌面预览只向后台传递客户端位置，不继承桌面模型密钥或非交互 Go 授权。桌面管理和命令行独立。程序安装在特殊目录时，用主机环境指定 `TCODE_CLIENT_BIN_DIR`、`TCODE_CODEX_BIN` 或 `TCODE_OPENCODE_BIN`。OpenCode 登录数据库默认位于 XDG 数据目录下的 `opencode/opencode.db`，可用 `TCODE_GO_CLI_DB` 指向兼容的本机数据库。Codex 使用官方 `CODEX_HOME`。这些选项均使用绝对路径。没有本机账号、当前安装缺少所需协议或地址不可用时应显示原因。可执行文件检测兼容多个平台，完整桌面、原生驱动与系统权限仍以各平台支持范围为准。

## 扩展适配器

可参考 [Orca 的命令目录](https://github.com/stablyai/orca/blob/e4c70a626078c5c119ce1f5423c211364a433afe/src/shared/agent-launch/catalog/tui-agent-config.ts)、[T3 Code 的提供方设置](https://github.com/pingdotgg/t3code/blob/main/apps/web/src/components/settings/ProviderSettingsPanel.tsx)及 [ACP 接入说明](https://github.com/pingdotgg/t3code/blob/main/docs/user/providers-acp.md)。原生 Provider 的分层与工具回传测试参考 [Wisp Science](https://github.com/xuzhougeng/wisp-science/blob/87c55c6cf2adac79d8d545a163cedba6852e3491/crates/wisp-llm/src/responses.rs)和 [Pydantic AI](https://github.com/pydantic/pydantic-ai/blob/89b3fac60bb227f6222f7f096e770dbc0b277875/tests/providers/test_openai_chatgpt.py#L664)。不同服务的认证与计费条件独立核对。

1. 在 [客户端目录](../tcode_agent/providers/client_catalog.py)登记命令和别名，初始状态只允许识别。路径来自可信主机环境。
2. 在 [桌面授权](../tcode_agent/server/go_settings.py)区分读取、授权、刷新、切换和解绑。凭证由客户端持有。不得通过读取项目配置或探测性模型调用获权。
3. 接入 [Provider 工厂](../tcode_agent/providers/factory.py)及克隆，绑定账号、版本、模型与去向。工具请求经平台验证和审批，结果以同一调用标识回传。未获准的能力应明确关闭。
4. 先运行[离线授权测试](../tests/p0/test_subscription_consent.py)和 [Go 回执测试](../tests/p0/test_opencode_go.py)，覆盖撤销、过期、模型变化、异常计费与中断。真实订阅和平台能力另行验收。
