# 配置指南

想开启课题、研究档案与研究包，请按[完整研究体验路线](RESEARCH-SETUP.md#2-启用研究能力)填写相关开关。默认基础聊天不启用这些功能；不要为了开启研究功能直接加载整份高级路由配置。

在仓库根目录运行 `./scripts/init_local_config.sh`，一次将全部 13 份[公开模板](../config/README.md)补齐到 `.tcode-local/`，已有文件不会覆盖。源码安装脚本已包含这一步。`.tcode-local/` 仅保存在本机，不提交 Git。

| 场景 | 必填或需确认 | 不使用时 |
| --- | --- | --- |
| 基础聊天 | 在 Web / 桌面设置中添加聊天服务，或在 `tcode.json` 中配置模型和服务地址 | 可以不配置视觉模型、Embedding、插件和 MCP |
| macOS 桌面 | 打开即进入本机工作区。在桌面模型设置或 `tcode.json` 配置模型。选择站点会话时改用站点配置 | 不需要改 `desktop.env` 就保持默认；`desktop-mcp.json` 由桌面管理 |
| MCP | 只添加并启用需要的服务，填写 URL 与相应认证，确认服务和工具的准入范围 | 服务清单保持 `{}`，不需要部署 TMCP |
| 多人部署 | 配置认证、服务凭据、隔离执行器、持久化路径和网络边界 | 不直接使用 README 的单机体验参数 |

`model` 使用 `provider-id/model-id` 格式。`baseURLEnv` 和 `apiKeyEnv` 引用环境变量名称，不是地址和密钥本身。JSON 文件保持标准格式，示例见[配置模板](../config/templates/)。不要把真实凭据写进公开模板。

### 区分本机与站点的工具

[添加自建站](RUNNING.md#局域网自建站) 后，本机与站点的项目按来源并列显示。桌面打开站点会话时与浏览器用同一工作台。站内成员按权限使用管理员配置的 [MCP 服务与异步任务](../examples/third_party_mcp/SITE_COMPUTE.md) 和本站技能。本机要直接调用远端服务时须自行配置相应的 MCP 连接和文件传输。下面的模型授权只影响本机会话调用站点推理。

### 允许桌面会话使用站点模型

在已启用站点身份和设备登录的 Web 服务上，部署者可以把指定聊天模型开放给指定成员。未配置时桌面看不到可用的站点模型，原来的 Web 聊天和本机自有模型照常使用。登录站点不会替换默认模型。普通成员没有修改服务、密钥或站点默认值的权限。

把下方的 `site_inference` 合并到站点 `TCODE_CONFIG_ROOT` 绝对目录内的 `tcode.json` 顶层，保留原有 `provider` 和 `model`。把示例名换成本站已有的 `提供商 ID/模型 ID`，使用已核实的租户 ID 和用户 ID，不能用邮箱或显示名代替。每个模型独立授权。

```json
{
  "site_inference": {
    "lab/chat-model": {
      "members": { "lab": ["user-id-from-this-site"] },
      "recipient": "实验室管理的推理服务",
      "revision": "1",
      "tools": true,
      "vision": false
    }
  }
}
```

- 仅支持流式 OpenAI 兼容 Chat Completions。使用提供商已有的密钥配置。通常沿用受限的公网 HTTPS 地址。仅文件配置的专用服务允许填写 `dedicated_url`，必须和去掉末尾斜线的 `baseURL` 完全一致，使用数字地址和显式端口（至少 1024）。环回地址 `127.0.0.1` 或 `::1` 可用 HTTP，内网地址须用 HTTPS，私有 CA 可在同一规则的 `ca` 字段中提供 PEM 证书。不要将私钥写入该字段。
- 如果站点所在网络使用透明代理，把公网 HTTPS 域名解析成 `198.18.0.0/15` 内的虚拟地址，可由部署者在对应 `site_inference` 规则中添加 `tunnel_url`，值须与文件配置的 `baseURL` 去掉尾斜线后一致。仅限 443 端口和原有的公网证书校验，仅允许该地址下的 `/chat/completions`。不与 `dedicated_url`、`ca` 或网页管理的服务混用。其他部署无需此项。
- `recipient` 将展示给用户，请如实说明实际处理方。更换上游、模型或处理范围时更新 `revision`。保存配置后在桌面刷新模型列表，重新选择并确认。移除对应成员或整条规则即可停止新的本机推理授权。已发出的数据无法撤回。
- 在本机工作区打开普通会话，连接并登录目标站点，再在模型列表中按站名和域名选择。发送前核对站点、账号、正文和已选资料。普通文字在输入框旁确认，可勾选本会话后续纯文字直接发送。点击「纯文字直发中 · 关闭」即可恢复逐条核对或选择历史。切换会话、接收方或重启后重新确认。附加文字文件时在输入框旁单独核对内容，点「查看发送内容」可展开完整预览和历史选择，点击「发送消息和附件」只发送一次。PNG 可在本机原图上拖动框选，也可按像素选择，核对选区预览后再发送。默认不带历史、记忆、知识库或工具输出。站点只接收本轮审批内容，不创建远端会话。站内 Web 会话仍按站点账号管理。
- 每轮最多四个本机附件。文本为 UTF-8，每份最多 96,000 字节。仅当 `vision` 和模型图片能力均已开启时可附一张 PNG 并指定区域。服务不会自动截图。`tools` 允许提出新建报告的建议，仍需本机另行确认，核对工作区、文件名与待写入的正文后，点「允许写入一次」仅可在工作区根目录新建一个 Markdown、文本、CSV 或 TSV 文件。不会自动覆盖、执行命令或远控电脑。
- 站点推理不启用辅助建议、压缩或自动提取。需要完整本机工具时主动切回「我的模型」，核对接收方及后续历史范围。遇到中断先查看「上次结果」并检查本机文件。状态待核实期间不要重复发送。切换或撤权不会撤销已执行的本机操作。

### 仅使用 OpenCode Go 订阅

适用于希望沿用本机 OpenCode 登录、让 BenchThread 继续执行工具和管理任务的单用户实例。模型请求发往 OpenCode 云端，仍会消耗套餐额度。发送的内容可能包括工具结果、截图、研究材料和选作向量索引的文本。请先确认工作区及材料允许发往该服务。

1. 在 OpenCode 中登录并选定已订阅的工作区。在 [Go subscription](https://opencode.ai/docs/console/go/#usage-beyond-limits) 关闭 **Use balance**，使用期间保持关闭。此开关由 OpenCode 管理。客户端在发送前无法通过普通用量接口读取它。
2. 在桌面「设置 → 订阅与模型 → 模型来源」找到 OpenCode Go，点击「查看并授权 → 允许读取账号与额度」。只在这一步后读取本机 OpenCode V2 登录，向官方查询工作区的额度和模型。取消后不会产生推理授权。
3. 核对工作区、滚动额度、周额度和月额度，选择支持原生工具的模型。电脑操作需要图片能力和单独授权。向量检索与快速判断可另选同一套餐的模型。切换向量模型后需要重建索引。选择超额保护方式，点击「授权并使用」。亲自核对关闭 Use balance 的确认有效 24 小时。零支出预算模式需要服务端预算读取权限，无法核实时暂停。
4. 新建任务，输入框旁应显示「OpenCode Go · 模型名」。点击或输入 `/model` 即可查看额度、直接更换模型或进入管理页解绑。解绑后暂停新请求。切回「我的模型」需要明确确认，原服务可能按量计费。内建主对话、子任务、研究、摘要、向量和快速判断共用来源限制。已有任务不会把旧授权自动迁移给新账号。插件、MCP 和命令若自行联网，其数据与费用由相应服务控制。

另见[桌面订阅、Codex 和本地模型](../desktop/SUBSCRIPTIONS.md)，以及[Claude Code、Gemini、Cursor 等客户端的接入条件](../desktop/CLIENTS.md)，包含首次授权、开发预览及不同客户端的功能限制。

**主机配置。** 普通桌面使用 `TCODE_CONFIG_ROOT/.subscriptions`，与命令行授权分开。如需让自托管主机始终锁定此模式，启动前把 `TCODE_GO_PROFILE` 设为专用目录的绝对路径，并在同一环境执行以下命令。该目录只存本机选择、授权绑定、确认时刻和请求记录。设置后不允许通过面板恢复其他服务。配置缺失或损坏会阻止推理。Web 设置只展示主机选择，授权由主机管理。

```sh
export TCODE_GO_PROFILE="$HOME/.local/share/benchthread/go-only"
python -m tcode_agent.providers.go_profile list
# 先在 OpenCode 核对当前工作区，下面三个 ID 必须来自上面列出的对应类别。
python -m tcode_agent.providers.go_profile connect --model "$CHAT" \
  --embedding "$EMBEDDING" --decision "$DECISION" --confirm-balance-disabled
python -m tcode_agent.providers.go_profile status
python -m tcode_agent.providers.go_profile audit
```

可省略两个辅助模型参数。默认只读本机 OpenCode V2 的当前登录，路径可用 `TCODE_GO_CLI_DB` 指定。没有 CLI 登录的主机可显式指定仅自己可读的 Go 专用凭据文件 `TCODE_GO_KEY_FILE`，它优先于本机登录。不要在工作区、聊天、启动参数或项目配置里存放密钥。锁定模式固定使用官方 Go 端点和当前目录明确包含的模型，不启用兼容协议重试。只有 Chat Completions 且支持工具的模型会出现在主模型列表中。

**如何查费用。** 每次发送前重新检查授权、可用模型和额度。额度用尽、检查失败或工作区变化会停止新推理。收到 429 后所有任务受同一冷却限制。研究任务还需设置请求次数、令牌、轮数等预算，现金上限无法限制套餐内的用量。宿主只在完整响应和有效的订阅回执后放行工具。回执中的 `cost` 是余额扣费，`opencode.allowance` 是套餐消耗，`opencode.list_cost` 是标价。历史用量弹窗按统一单价估算的金额不代表扣费。见 [OpenCode 计费字段](https://opencode.ai/docs/console/api/inference/#cost)。

**桌面中断恢复**

流式回复中断后，打开桌面订阅设置，按时间和模型核对 OpenCode 控制台。点击「刷新额度」更新用量和本机记录。总额度变化不能证明单次请求的扣费结果。确认是无回执的中断后，点击「隔离中断会话」并确认。原会话将永久禁止重发，记录仍为未核实。处理完待核对项后可新建会话。计费来源、金额或模型异常不能通过隔离解除，可用「复制诊断信息」获取本机请求编号。

也可以在请求结束后明确切回原有模型服务。切换会保留用量与隔离记录，切回 Go 后仍需核对未处理的请求。其他服务可能按量计费。

**命令行中断处理。** `audit` 会列出待核对的本地请求。连接中断且结果未知时禁止自动重发。先核对 OpenCode 控制台和本地日志。确认属于无回执的传输中断后，主机操作员可用 `python -m tcode_agent.providers.go_profile retire --request-id "$ID" --reviewed-usage` 永久隔离原会话。仅当聊天流收到 HTTP 200 后确实被截断且完全没有计费字段时，才额外指定 `--interrupted-stream`。记录仍标为未核实。此操作不能解除错误来源、非零扣费或模型不匹配的拦截。已有 MCP 任务应沿原回执恢复，避免重新投递。

### 在 Web 设置模型

打开 **设置 → 模型与执行 → Web 模型服务**，添加服务，填写协议、接口地址、模型 ID 和 API Key，再保存。可分别点击每个模型的「文本测试」和「图片测试」；只有正确识别内置测试图才算图片测试通过。测试不发送工作区内容，不验证工具调用。网页添加的模型测试结果会保留，修改接口地址或密钥后需要重测。

可分别选择实例默认对话模型和图片理解模型，也可选同一个支持图片的模型。已有会话和工作区的对话模型选择不会被强制替换。手工文件配置仍可用；管理员可以测试已有文件模型，或清除网页默认值以沿用文件配置。

共享部署须由实例管理员通过 HTTPS 操作。无登录配置仅允许后端明确绑定回环地址、浏览器直接从本机访问时使用，不要通过反向代理或隧道公开本机模式。网页新建的远程模型服务仅支持公网 HTTPS 地址；源码本机模式可连接回环模型服务（如本机 Ollama），其他内网模型由运维通过配置文件管理。

网页模型设置和密钥保存在后端的 `<运行数据目录>/.tcode/web-models.json`。按根 README 启动时就是 `workdirs/local/.tcode/web-models.json`；重启沿用同一 `--workdir` 即可保留。密钥不回传浏览器、不写进 `tcode.json`；不要提交或共享该文件。

### 从文件配置模型

如果选择文件配置，不用在网页重复添加。打开 `.tcode-local/tcode.json`，按以下步骤填写 OpenAI 兼容服务：

1. 确认有 `provider.demo`（见[公开模板](../config/templates/tcode.example.json)）。它使用 `@ai-sdk/openai-compatible`，通过 `options.baseURLEnv` 和 `options.apiKeyEnv` 引用地址与密钥变量。已有配置没有 `demo` 时，只设置环境变量不会新增模型；可以添加对应服务，不要覆盖已有配置。
2. 把 `provider.demo.models` 下的 `your-model-id` 键换成服务商提供的实际模型 ID。
3. 把顶层 `model` 改成 `demo/实际模型ID`，与上一步一致。`demo` 是服务名，`your-model-id` 是占位符，不是真实模型。只聊天可以不配图片模型，只有需要识图时才把 `vision_model` 指向支持图片输入的真实模型。

用你自己的值替换下方示例，并在**启动 Web 的同一终端**执行。OpenAI 兼容接口填写服务商的基础 URL（通常以 `/v1` 结尾），不要附加 `/chat/completions`；不鉴权的本地服务可用 `local` 作密钥占位。

```bash
export TCODE_DEMO_BASE_URL='https://your-provider.example/v1'
export TCODE_DEMO_API_KEY='replace-with-your-key'
```

从项目根目录用 `--local` 启动时，会自动读取已有的 `.tcode-local/tcode.json`。显式设置 `TCODE_CONFIG_ROOT` 时以指定目录为准；该变量不改变 `--workdir` 指定的会话数据目录。`--local` 不会加载 `.tcode-local/local.env`；使用[部署脚本](RUNNING.md#使用部署脚本)时，可以把这两个变量写进私有的 `local.env`。

配置完成后启动 Web（已运行则重启），在会话输入框确认选中了实际模型。地址和密钥变量不会替旧会话切换模型；需要时手工重新选择。

### 模型不显示或无法发送

- **没有可用的对话模型**：公开模板的 `demo/your-model-id` 和图片占位模型不进入可用列表。先在网页添加，或[填写文件配置](#从文件配置模型)。旧版本可能显示占位项并在发送时报 404，不需要为此删除会话。
- **确认后端读到了哪组模型**：访问当前 Web 地址的 [`/api/models`](http://127.0.0.1:8080/api/models)（端口以实际部署为准）。`models` 为空时，核对启动目录、`TCODE_CONFIG_ROOT` 和对应 `tcode.json` 的条目；有模型时，在聊天下拉框确认选择，或在设置里展开「测试文件中配置的模型」。这些模型不会出现在网页添加的服务主列表中。
- **`Provider not found: ollama`**：请求引用了未配置的 `ollama/…`。若本来要用 OpenAI 兼容接口，选择已配置的真实模型即可，不需要安装 Ollama。
- **有模型但测试或聊天失败**：核对接口路径、模型 ID、权限、密钥和网络。文本测试不验证模型的工具调用能力；`/api/health` 也不测试模型连接。

### 按需开启扩展

- `mcp.json` 是前台服务清单；`mcp_agent_config.json` 控制 Agent 可见范围。后台任务的服务配置与前台分开，见 [MCP 接入](../tcode_agent/MCP_QUICKSTART.md)。
- `plugins.json` 只登记已审阅的插件；安装包、权限申请和运行授权是不同环节。参照[插件配置模板](../config/templates/plugins.example.json)逐项授权。
- 新模板在 `human_review.json` 开启 `review_routed_submissions`，普通异步 MCP 每次提交须审核。旧配置仍按既有规则执行。关联实验的轮次固定逐次审核，拒绝、失效或已消费的回执不能复用。`sandbox_runner_tool_policy.json` 继续限制 Runner 侧工具权限。
- 仅手动合并已审阅的[专业角色、服务和审批规则](../plugins/protein_research/operator/)。安装插件本身不会授予远程工具权限。不要因连接失败而放宽授权。
- 新版 `local.env` 默认不加载 `symphony_route.env`；高级部署可审查后启用模板中的加载行，已有部署沿用原配置。`desktop.env` 与 `mcp_host.env` 分别用于桌面与独立服务主机；非对应场景无需填写。

### 执行配置与历史会话

通用的 `read-only` 用于只读审阅，`read-only-planning` 还允许计划工具。两者都保留对写入、Shell、外部计算和委派的限制。安装包可在 `extensions.json` 的 `execution_profiles` 中为已有策略声明名称和说明。专业扩展缺席时，历史会话按兼容表使用原有的基础策略。团队、工具和文件仍按各自的授权检查。

### 长对话的上下文压缩

桌面端和 Web 端的原生会话默认自动整理较早的对话。点击输入框旁的用量环可查看估算占用、触发阈值和手动压缩入口。模型改用摘要、用户要求和近期记录，聊天窗口保留原文。自动压缩需要同时开启 `TCODE_CONTEXT_COMPACTION_ENABLED` 和 `TCODE_COMPACTION_AUTO`。窗口大小和预留量见[配置模板](../config/templates/symphony_route.env.example)。

### 项目记忆的容量与保留

这些变量按需加入运行环境，默认值见 [symphony_route.env.example](../config/templates/symphony_route.env.example)。每个项目、团队、Worker 和会话分别计算活跃容量。

| 作用域 | 条数变量与默认值 | 字节变量与默认值 |
| --- | --- | --- |
| 项目 | `TCODE_MEMORY_MAX_ENTRIES=1000` | `TCODE_MEMORY_MAX_BYTES=4194304` |
| 团队 | `TCODE_TEAM_MEMORY_MAX_ENTRIES=500` | `TCODE_TEAM_MEMORY_MAX_BYTES=2097152` |
| Worker | `TCODE_WORKER_MEMORY_MAX_ENTRIES=1000` | `TCODE_WORKER_MEMORY_MAX_BYTES=4194304` |
| 会话 | `TCODE_SESSION_MEMORY_MAX_ENTRIES=200` | `TCODE_SESSION_MEMORY_MAX_BYTES=524288` |

条数范围是 2 到 100000，字节预算最低为 4096。常规写入、跨层提升和已有文件的加载都执行容量检查。超过条数上限时，系统保护最后写入的 ID，在较早的最多 64 条候选中选择相似记录合并。依赖其他作用域的记录单独保留或归档。设置 `TCODE_MEMORY_AUTO_COMPACT=0` 关闭项目层条数压缩，其他三层用 `TCODE_SCOPED_MEMORY_AUTO_COMPACT=0`，仍会执行字节预算。文件中无法验证的记录会隔离保留，实际文件可能大于活跃预算。

受管项目在写入后每天最多检查一次 `.tcode/memory.history/` 和各记忆文件旁的 `.archive/`。无引用版本或自动归档满 `TCODE_MEMORY_HISTORY_DAYS=90` 天可回收。总量超过 `TCODE_MEMORY_HISTORY_MAX_BYTES=268435456`（256 MiB）时优先回收较旧的数据。设为 0 可关闭对应条件，两项都为 0 时停止自动回收。仍在使用的来源链、人工归档 `memory_archive.json`、24 小时内新建的文件、操作回执和删除标记受保护，所以该值是回收目标。无法校验的快照会跳过回收。显式清空作用域时会删除该作用域的历史正文和归档。

Agent 写入与自动收集遵守 `TCODE_GLOBAL_MEMORY_WRITE_MODE`。设置 `none` 可关闭 Agent 的项目层写入。插件需要在 Manifest 中声明相应的[记忆权限](../tcode_agent/plugins/permissions.py)，例如 `memory.read` 和 `memory.write`。

### 记忆召回、更正与过期

项目、团队、Worker 和会话使用相同的召回规则。中文按相邻双字匹配，英文标识符按完整词匹配。本地哈希向量只参与有词项交集的排序。已配置的向量模型可以召回同义内容，检索会核对向量版本、记录 ID 和文本摘要。分数反映当前排序，不能当作正确率。空查询按时间列出记录，分数为 `null`，不增加命中次数。

| 配置项 | 默认值 | 行为 |
| --- | --- | --- |
| `TCODE_MEMORY_RECALL_MIN_SCORE` | `0.30` | 文本相关性和调整后的分数都需达到此值，范围为 0 到 1 |
| `TCODE_MEMORY_DETAIL_MIN_SCORE` | `0.78` | 提示词每个作用域最多为前两条高分结果展开 L2，每条最多 300 字符，范围为 0 到 1 |
| `TCODE_MEMORY_DECAY_DAYS` | `90` | 从最近命中或写入计时，每个周期完成剩余降权的一半。普通结果的时间权重逐渐接近 0.5，完整词项匹配的结果逐渐接近 0.875。范围为 0 到 36500 天，0 关闭时间降权 |

命中和有用、无用反馈分开统计。以项目记忆为例，`.tcode/memory.json.usage.json` 按 ID 和版本记录计数与最近命中时间，不含搜索词和正文。更正时保留原 ID，重新计算检索文本，新版本从零计数。删除、合并或清空作用域时同步清理统计。无有效期的旧记录只因时间降低优先级。需要限时记忆时，写入带时区的 `expires_at`，到期后下次访问会从活跃集合移除。已归档的内容与历史版本仍按各自保留策略处理。

普通本地主 Agent 使用 `memory` 工具。项目层对应当前工作区的 `scope=global`。用 `action=read` 获取完整 ID 和 `revision`，用 `action=write` 新增。更正时传入 `action=update`、`memory_id`、`expected_revision` 和新正文。使用 `action=feedback` 和布尔值 `helpful` 评价该版本。以当前回合实际提供的工具和权限为准，站点只读模式可能只提供 `memory_read`。更正会替换正文和结构化字段，省略标签或有效期时保留原值。受管项目中，仍依赖被更正版本的跨层副本停止召回，独立快照有自己的生命周期。

#### 项目约定如何影响回答

- 单独说“请记住：雪松项目的文档格式为 RST。”时，本地 Build 主 Agent 可以直接从用户原文构造写入请求。工具仍需通过权限、审批和钩子检查。系统回读有效记录，核对 ID、版本和正文后才确认已保存。复杂指令或多个任务混在一起时，仍由模型判断如何处理。
- 说“请把雪松项目的文档格式从 RST 改为 Markdown。”时，系统会核对原值和版本。若原值不符、目标不唯一或更正会丢失附加条件，会保留原记录并要求确认。“这次临时用 RST”只影响当前任务。
- 当同一字段有多条互相矛盾的可见记录时，读取结果会标明冲突和来源。直接询问该字段时，系统可列出候选值并请求确认。识别只覆盖能明确解析的字段和值，复杂的语义矛盾仍需人工判断。
- 对明确要求只输出字段值、拼接编号或标题、按指定表头生成单行 CSV 或 TSV 的请求，系统可以用当轮已召回的有效记录核对最终文本。可通过回复元数据 `memory_check` 查看检查类型、涉及的记录和是否修正了模型原答。自由写作仍由模型生成。
- 如果用户要求按项目格式生成单行表格，并明确说“格式未知就说未知”，新会话里缺少格式依据时，系统会检查模型是否自行猜了分隔符。用户给出了格式、存在项目规则或模型先调用工具时，会跳过这项缺失检查。

### 需要哪些服务？

基础聊天只需 BenchThread 和一个可访问的模型接口。SQLite 随项目使用，无需另起数据库；保留同一运行数据目录即可继续使用会话与运行状态。证据图和本体使用本地 SQLite 与图文件等存储，不需要 Neo4j；特定研究插件可能需要自备有权使用的数据和额外依赖。

| 按需能力 | 什么时候配置 |
| --- | --- |
| Redis | 仅为配置了 Redis 后端的部分通知和 Swarm 消息启用；不替代 SQLite，也不等于高可用。 |
| FAISS 与 Embedding | 需要证据语义召回时安装并配置；未启用语义索引时仍可使用关键词检索。 |
| 普通 MCP | 工具直接返回结果时，按[普通 MCP 配置](../tcode_agent/MCP_QUICKSTART.md#配置一个服务)接入；不需要 Job Protocol、TMCP 或 Docker。 |
| Job Protocol 和计算执行端 | 有远程异步任务才[启用网关和执行端](RUNNING.md#远程异步计算)。GPU、模型权重和领域工具由实际计算主机准备，不是 Web 启动依赖。 |
| Artifact 文件服务 | 只有工具要收发文件引用时才[配置及验证](RUNNING.md#文件服务artifact)；纯文本和纯 JSON 任务不需要。 |
| 工具隔离、Agent 浏览器 | 源码 Web 按需[部署工具沙箱](RUNNING.md#linux-web-可选容器部署)；[Docker Web](RUNNING.md#docker-本机体验)是另一条路线。桌面使用原生隔离，电脑控制按系统提示授权。 |

`./scripts/install_tcode.sh --full` 安装 swarm、Redis 客户端、FAISS 等可选 Python 依赖，不部署 Redis、不下载 Embedding 模型。共享部署前请先读[安全说明](../SECURITY.md)。

### 网页搜索（可选）

基础聊天不需要网页搜索。默认的 SearXNG 需能从 BenchThread 后端访问且允许 JSON 搜索，可用 `TCODE_SEARXNG_BASE_URL` 指定地址（默认 `http://127.0.0.1:8888`）。

也可在桌面或由 Web 实例管理员打开 **设置 → 网页搜索**，选择 SearXNG 并填写地址，或选 Brave 并填写 API Key。保存后用于后续搜索；没有保存过的字段仍取启动配置。点「测试连接」只发送一次固定查询，Brave 可能消耗额度；修改配置后需重新测试。密钥保存在对应后端的私有运行目录，不会回显；Web 和桌面分开配置。

若用启动环境配置 Brave，先从 [Brave Search API](https://api-dashboard.search.brave.com/documentation/guides/authentication)取得密钥，再设置并重启后端：

```bash
export TCODE_WEBSEARCH_PROVIDER=brave
export TCODE_BRAVE_SEARCH_API_KEY='replace-with-your-key'
```

Brave 后端的 `websearch` 仅用于普通网页搜索，每次最多请求一页；图片、视频和新闻等分类仍用 SearXNG。切回 SearXNG 时改回 `searxng` 或取消变量。失败不会自动切换；用 Brave 时，查询关键词会发送给 Brave。

### 产品技能与沙箱挂载

- 源码仓库自带的产品技能位于 [`.tcode/skills/`](../.tcode/skills/)，不需要安装 Claude；技能是用法指导，不等于已连接对应模型或 MCP。BenchThread 仍识别 `.claude/skills/`；已有自定义技能不用搬，开发辅助技能也保留原位。直接从非 editable 安装启动源码仓库的 Web 时，按 README 设置 `TCODE_PROJECT_ROOT`，让加载器能找到该仓库。
- Linux Sandbox Runner 模板列出新旧两个技能根。升级后如手工维护挂载白名单，将项目内的 `.tcode/skills` 加到 `TCODE_SANDBOX_RUNNER_ALLOWED_MOUNT_ROOTS`，仅在该目录由部署管理员维护时才纳入 `TCODE_SANDBOX_RUNNER_TRUSTED_MOUNT_ROOTS`。旧配置如果已列出同一 BenchThread 项目的 `.claude/skills`，Runner 会沿用该项配置兼容新路径；不会扩大到整个 `.tcode/` 或其他工作区。技能脚本仍只读挂载。不要把用户可写的工作区或个人技能目录列为可信根。
- `.tcode/` 的运行数据和本机安装的技能仍默认被 Git 忽略。只有确认要随源码交付的具体技能文件才显式加入版本控制。macOS 冻结后端仍只随包附带 `anatomy`、`docx` 和 `pdf`，统一从 `.tcode/skills/` 打包。

### 生效与本机数据

源码启动脚本默认使用 `.tcode-local/local.env`，可用 `TCODE_ENV_FILE` 显式指定环境文件；`TCODE_CONFIG_ROOT` 指定核心配置目录。修改环境文件后重启对应进程，桌面需完全退出再打开。运行记录、缓存和用户产物与配置分开。升级前请同时备份私有配置和实际使用的运行目录。

### 模型与短输出

新建流程沿用当前会话或所选运行环境的设置。请在 `tcode.json` 指定 `model` 或配置服务的 `models`。没有可用配置时，客户端提示配置模型。显式选择被拒绝时不会替换计费路径。

对内网 OpenAI 兼容的 Chat 端点，如服务明确支持模板参数，可在具体模型的配置中加上 `"shortOutput": {"maxTokens": 1024, "enableThinking": false}`。只有请求预算在声明范围内的研究短输出才使用此选项。不配置时不会因模型名称启用它。此项不改变模型、预算或审核结论。
