# 服务器 CLI 和 ACP 接入

BenchThread 的交互终端、单轮调用和 [ACP Agent](https://agentclientprotocol.com/protocol/v1/initialization) 使用同一个 Python 包。默认在本机工作目录运行。指定 `--gateway` 和 `--workspace-id` 才会改用已有网关。下方 Orca 和 T3 Code 配置依据公开接口编写，尚未完成两个客户端的实际联调。

## 在 Ubuntu 上打开交互终端

在仓库根目录执行。只安装 CLI 需要 Python 3.12+、venv、pip 和可用的软件包源。无需 Node.js、npm 或 Web 前端。已有可用的完整安装可跳过安装这一步。

```bash
PYTHON_BIN="$(command -v python)" ./scripts/install_tcode.sh --cli-only
source .venv/bin/activate
export TCODE_CONFIG_ROOT="$PWD/.tcode-local"
mkdir -p workdirs/local
python -m tcode --workdir "$PWD/workdirs/local" --agent build
```

- 安装前若没有 `python` 命令，可直接用 `./scripts/install_tcode.sh --cli-only` 自动寻找可用解释器。脚本把包装进仓库的 `.venv`，不会安装到当前 Conda 环境。需要 Web 时重新运行完整的 `./scripts/install_tcode.sh`。
- 对话前先按[模型配置](CONFIGURATION.md)填写 `.tcode-local/tcode.json`，在启动进程中提供所需凭据。CLI 默认查找配置根下的 `config/symphony_route.env`。如需加载其他环境文件，显式指定 `TCODE_ENV_FILE` 的绝对路径。配置文件不能替换 CLI 自己正在使用的解释器。
- 激活环境后可以使用 `benchthread`、`python -m tcode`、`python -m tcode_agent` 或 `python -m tcode_agent.cli`。看到 Fickett TESTCODE 或 “Input nucleotide sequence(s)” 表示 shell 找到了 EMBOSS 的同名程序。可直接调用 `.venv/bin/benchthread`，无需删除 EMBOSS。
- 在已安装依赖的源码环境里，也可直接使用 `/path/to/python /path/to/benchthread/scripts/chat_cli.py`。从任意目录运行 `python -m tcode` 要先把本项目安装到所选解释器中。
- `workdirs/local` 是演示用的空运行目录。操作现有项目时，把 `--workdir` 改为那个项目的绝对路径。只对可信项目启用本地 Agent、插件和工具。省略时使用 `TCODE_WORKDIR`，再回退到当前目录。
- 进入终端后直接输入问题。用 `/session` 查看会话 ID，`/sessions` 查看历史，`/resume ID` 恢复，`/new build` 新建，`/agents` 查看可用 Agent，`/title 新名称` 改名，`/exit` 退出。交互终端可通过 `-p` 或 `--prompt` 发送首条消息。

## 单轮调用

在已激活的环境里，沿用同一个工作目录和配置。示例生成一个独立会话，第二条命令的 `--resume` 要求第一轮已经创建会话。

```bash
WORK="$PWD/workdirs/local"
SID="demo-$(date +%s)-$$"
benchthread exec --workdir "$WORK" --session-id "$SID" --run-id r1 \
  --execution-profile read-only --json "只读概括项目结构"
printf '%s\n' "刚才提到的入口文件在哪？" | benchthread exec \
  --workdir "$WORK" --session-id "$SID" --resume --run-id r2 --output-format stream-json
benchthread --workdir "$WORK" --list-sessions --json
benchthread --workdir "$WORK" --list-agents --json
```

`exec` 支持位置参数、`-p` 或标准输入。管道输入读到 EOF 为止。原有 `--once` 输出带标题的回复，`--result-only` 只把正文写到 stdout，交互提示和错误使用 stderr。JSON 模式不从终端读取审批或追问答案。普通 CLI 拒收误传到管道首行的 JSON-RPC 握手。

`--json` 等价于 `--output-format json`，返回一个对象。`--output-format stream-json` 和 `jsonl` 每行一个对象，可能包含 `run.started`、`message.delta`、`tool.started`、`tool.result`、`question.requested`、`permission.requested`、`permission.resolved`。最后一行 `type=result` 包含 `session_id`、`run_id`、`content`、`status` 和 `exit_code`。不要再次拼接终态正文。列表命令返回 `type=sessions` 或 `type=agents`。

| 退出码 | 状态 | 调用方处理 |
| --- | --- | --- |
| 0 | `completed` | 本轮已完成。独立后台任务仍需查看各自状态 |
| 1 | `failed` | 检查 `code` 和 `error`，修正模型、网络或运行配置 |
| 2 | `invalid_request` | 修正参数、输入、目录或需恢复的会话 ID |
| 3 | `awaiting_input` | 查看 `question` 或回复，下一轮用原会话 ID 补充答案 |
| 4 | `permission_denied` | 工具调用被拒绝。不要把摘要当作已执行的证明 |
| 5 | `partial`、`blocked` | 查看已交付部分和阻塞原因 |
| 6 | `conflict` | 区分运行 ID 冲突、工作区占用和维护保护 |
| 130、143 | `cancelled` | 发生取消、SIGINT 或 SIGTERM。已完成的外部操作不会自动回滚 |

**安全重试。** 如需重试，请在首次调用时同时指定 `--session-id` 和 `--run-id`。保持输入、模型和运行参数一致。已有终态会回放结果并返回 `replayed=true`。同一 ID 对应其他输入时返回冲突。每一轮新消息必须使用新的运行 ID。没有持久化终态时先核查执行记录，尤其是有外部副作用的操作。默认自动生成的本地运行 ID 只用于标识本轮，未开启回放。

**审批和问题。** 只有交互终端能现场批准 CLI 的工具申请，未回答时默认拒绝。工具自身配置的允许和禁止规则仍生效。`--question-policy auto-confirm` 与兼容别名 `skip` 只用于明确的确认类问题，不能授权工具。ACP 禁止通过这个选项代替用户确认。

## 接入 Orca 和 T3 Code

宿主需要能在**启动 Agent 的机器**上执行命令。以下为参数填写示例，将路径替换为那台机器上的安装路径。不要在参数栏使用 shell 变量、引号包裹整段命令或 `source`。

| 宿主入口 | 可执行程序 | 参数，每项单独填写 |
| --- | --- | --- |
| [Orca](https://orca.dev/docs/agents/supported) → Settings → Agents → Add agent → Chat UI (ACP) | `/path/to/benchthread/.venv/bin/benchthread` | `acp` |
| [T3 Code](https://t3.codes/docs/providers-acp) → Settings → Providers → Add provider → Set up manually → Run a local command | `/path/to/benchthread/.venv/bin/python` | `-m`、`tcode`、`acp` |
| Orca → Terminal (CLI) | `/path/to/benchthread/.venv/bin/benchthread` | `--agent`、`build`。首条提示由宿主通过 `-p` 注入 |

两个 ACP 配置等价。未安装包但已装好依赖时，命令可填 Python 绝对路径，参数分两项填 `/path/to/benchthread/scripts/chat_cli.py` 和 `acp`。为外部平台单独设置 `TCODE_CONFIG_ROOT`，不要依赖交互 shell 的激活脚本。部署到不同工作树时，分别配置私有目录、环境文件和 MCP 路径。

- 以 UTF-8 换行 JSON-RPC 2.0 传输，单个输入帧上限 8 MiB。握手协商 [ACP v1](https://agentclientprotocol.com/protocol/v1/initialization)。支持 `session/new`、`session/prompt`、`session/cancel`、`session/list`、`session/load`、`session/resume`、`session/close`。`load` 回放可见文本和工具状态，`resume` 只恢复上下文，`close` 释放会话而保留历史。
- 每个进程绑定一个目录。客户端传入的绝对 `cwd` 必须与启动目录或显式 `--workdir` 一致。如果宿主工作目录有别于目标项目，在参数中再分别填写 `--workdir` 和项目绝对路径。每条连接串行执行，本地操作结束后释放工作区。开启多个工作树请分别启动进程。
- 支持文本、内嵌文本资源和资源链接。链接仅按文字处理。暂不支持图片、音频、二进制资源、额外目录、宿主系统提示和宿主注入的 MCP 命令。传入的 MCP 列表不会执行，响应通过 `_meta.benchthread.clientMcpServers` 报告限制。使用 BenchThread 已配置的 MCP。
- 工具审批经 [session/request_permission](https://agentclientprotocol.com/protocol/v1/tool-calls) 请求，只接受明确的单次允许。客户端声明 [elicitation.form](https://agentclientprotocol.com/protocol/v1/elicitation) 时可交互回答普通选择题。其他必答问题通过文本呈现，下一轮补充答案。取消通知对应原请求的 `stopReason=cancelled`。本轮业务状态见 `_meta.benchthread.status`。

## 连接已有 Web 服务

Web 持有运行目录期间，本地 CLI 或本地 ACP 不能同时取得该目录的所有权。需要共享服务时，在完整服务端显式启用 `TCODE_AGUI_ENABLED=1`，使用与 CLI 同版本的服务端。仅聊天模式未开放这个网关。为账号的目标工作区和 `tcode-native` 签发范围受限的短期 API 密钥，提供 `threads:read`、`runtimes:execute`、`runs:create` 和 `runs:cancel`。由宿主或密钥管理器注入 `TCODE_AGUI_API_KEY`，不要放进命令参数、项目配置或版本库。

```bash
benchthread exec --gateway https://agent.example.org --workspace-id workspace-1 \
  --session-id review-01 --run-id first --json "概括当前服务端工作区"
benchthread acp --gateway https://agent.example.org --workspace-id workspace-1
```

远端需要 HTTPS。只有回环地址允许 HTTP。网关使用已授权的服务端工作区，客户端 `cwd` 是启动时绑定的本地目录，不会被当成服务端工作区 ID。请为每个工作区明确配置对应的启动目录和 ID。提示词与客户端随请求提供的文本上下文会发往所选网关，适配器不会自行同步本地文件。网关无法连接时不会切换成本地执行。

网关使用原生 `build`，支持 `fast`、`standard`、`deep` 和 `orchestrated`。网关会话列表和恢复限当前账号、工作区下未归档的原生 AG-UI 根会话，不会导入任意 Web 或桌面会话。本地 ACP 只恢复同目录下本地 CLI 或 ACP 创建的会话。

## 迁移和排查

| 提示 | 处理方式 |
| --- | --- |
| `/Users/.../python: No such file or directory` | 在目标服务器重建虚拟环境。可显式设置 `PYTHON_BIN="$(command -v python)"`。Web 先检查解释器版本，再把同一解释器传给工作进程。不要跨机器复制虚拟环境 |
| `model_configuration` | 核对目标机器的配置根、模型 ID 和密钥。可在修正配置后重新发起调用 |
| `owner_busy` | 本地单轮和 ACP 默认等待 10 秒，交互命令默认不等待。用 `--lock-timeout 0` 立即返回，或连接已有网关 |
| `reservation_conflict`、`configuration_changed` | 核对工作树、配置、环境文件和 MCP 的路径归属。恢复原登记路径，避免多实例共用受保护目录 |
| `approval_missing`、`unclean_shutdown` | 保留原目录、已有配置、登记和恢复数据，按[运行指南](RUNNING.md#启动排查)核实并恢复。不要直接删锁。仅有 `.tcode/skills` 的新检出可正常走首次登记 |

维护人员后续可运行定向回归 `python scripts/dsh.py test --include tests.test_cli_acp`。它使用临时工作目录和回环模拟服务，不会启动 Orca 或 T3 Code。两个客户端还需分别验收两轮对话、批准和拒绝、提问、取消后续聊、重启恢复、工作树隔离。
