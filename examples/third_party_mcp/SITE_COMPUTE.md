# 在自建 Web 上使用站点计算

站点会话使用站点的模型、MCP、技能和异步任务。桌面与浏览器登录同一站点、账号和空间时，共用 Web 的会话、Job Protocol 和看板。本机项目继续使用本机配置。

## 给成员的操作

1. 登录 Web 或在桌面直接点选站点下的项目与会话。到「扩展 → MCP 服务」查看本站已授权的工具。
2. 在聊天中说清需求。有文件时用附件按钮上传或从本站文件选择。确认上传后才能作为任务输入。在对话里粘贴路径无法让站点访问本机文件。缺少文件或用途不明确时先补充信息。
3. 在「任务 → 远程计算」查看当前会话的异步任务，点「打开看板」查看当前工作区或全部可见任务。打开详情查看时间线、取消仍可取消的任务。状态不明时先按原号核实，避免再次提交。看到允许离开的提示后才能确认本次计算可在客户端退出后继续。
4. 结果默认留在站点。点「查看结果文件」核对清单，选择需要的文件并确认保存。下载不代表已验证研究结论。
5. 在看板点已结束任务的垃圾桶，或点「多选删除」勾选几条任务。确认后，本站该账号的桌面和 Web 看板都会移除这些记录，保留原会话、执行回执和结果文件。运行中、取消待确认和正在保存结果的任务要等状态确定后才能删除。

## 在 Web 配置站点异步任务

使用[自建 Web](../../docs/RUNNING.md#局域网自建站) 或现有 HTTPS 站点。准备下文所列 FastMCP 依赖和一个独立运行的执行端。站点的 Job Protocol 随 Web 启动，存放在该站点的工作目录内，不必在成员电脑上启动网关或维护站点任务副本。

1. 管理员打开「扩展 → MCP 服务 → 添加 MCP」，如显示接入方式，选择「站点异步任务」。服务要提供 `tcode://async-target/v1` 声明及对应的提交、状态与结果方法。文件参数需声明文件或目录字段及必填关系，可用 `x-file-extensions` 辅助匹配。即时调用选择「站点直连」，需要服务按方法发布 `tcode/direct` 元数据（`version=1`、匹配的 `server` 与 `output=json` 或 `pdf`）。
2. 填写声明的服务名称、同机地址 `http://127.0.0.1:端口/mcp` 或远程 HTTPS 入口和独立服务令牌。端口可用范围为 1024 至 65535，HTTPS 另可使用 443。按需要选择全部或指定成员。保存时核实声明和工具，测试连接不会提交作业。
3. 配置保存在本站私有的 `mcp.json`。有未结束或正在保存结果的任务时，先等待结束再更换服务。停用或调整成员后重新检查工具列表与权限。使用文件的服务还需配置其执行端的文件访问方式。服务密钥由管理员保管。

本仓的整数示例（启用 `JSON_ASYNC_TOKEN`）和文件示例（`EXAMPLE_AUTH_MODE=station`）分别以 `numbers` 和 `report` 发布声明。运行时保留各自的 `plugin/async-targets.json` 和 `async-plugin/async-targets.json`。首次保存后，编辑服务、展开工具即可暂停接收新任务、允许成员授权第三方应用或设置单次结果的文件数和总大小。暂停不会取消已提交的任务。关闭外部访问后，原授权失效，重新开放仍需重新授权。

这种接入方式不需要 `TCODE_SITE_COMPUTE`。下文的部署文件适用于独立集成和预置目标，不能为相同服务重复登记。公开示例可用来独立核对协议和文件，不要求安装私有计算服务。

<a id="providers"></a>
## 配置远程供应商

在 Web「设置 → 模型与执行 → 管理模型供应商」配置模型地址、凭据和模型，在「设置 → MCP 服务」分别登记直连工具和异步任务。受信任公网 HTTPS 服务使用真实域名和有效证书。模型配置与每个 MCP 独立。首次启用应使用普通成员实测发现、消息与原任务，再用无权成员验证不可调用。连通性检查本身不会验收执行。

同一私网的独立端点由部署者在启动站点前逐项授权。举例来说，以下设置只授权一个模型 API 和两个 MCP 入口，实际配置须替换为部署方核实过的地址和 CA 证书。

```sh
export TCODE_SITE_MODEL_PRIVATE_ENDPOINTS=https://192.168.10.20:18443/v1
export TCODE_SITE_MCP_PRIVATE_ENDPOINTS=https://192.168.10.21:18444/mcp,https://192.168.10.22:18445/mcp
export TCODE_SITE_MODEL_CA_FILE=/srv/trust/model-ca.pem
export TCODE_SITE_MCP_CA_FILE=/srv/trust/tools-ca.pem
```

- 仅接受明确的 RFC 1918 或 IPv6 ULA 地址。模型授权覆盖指定 API 基址及其下级路径，MCP 地址须精确匹配，不跟随重定向。证书须覆盖所填 IP。私有 CA 文件只用于对应类别的已授权内网服务，公共信任链可省略它。运行中的工作进程也要使用相同的受信部署设置。
- 自建站无需官方账号或额外的计算仓库。提供者可保留原协议或选用[声明式执行扩展](../../packages/artifact-sdk/README.md#compute)。服务名、地址或凭据变化应单独核对。不要将同一入口同时登记为普通工具和受管目标。
- 排障时区分部署策略、证书错误、服务凭据、声明不一致及成员授权。先暂停受影响方法。保留历史记录，核实在途任务和结果后再更换连接。紧急撤权先关闭权限，恢复时重新验证。回退时先停新增，保留读旧记录所需的兼容版本，禁止转投其他服务。

### 远程交互结果加载慢

若任务已经完成，文件可下载，但交互界面偶尔超时，先查看原任务的 `/api/mcp-apps/v1/job-result` 请求。查询入口、读取界面和读取选中项各自计时。远程 HTTPS 界面文档的 40 秒包含连接、列出工具和读取资源。网络中断时可从原任务重新打开，无需重新提交计算。若返回 409，请核对原服务、任务归属和文件授权。

对于由你维护、每次请求只返回一个完整事件的无状态 MCP，可在其专用 HTTPS 反向代理的 `location` 内启用压缩，减少内嵌脚本的传输量。以下为 Nginx 片段，保留原有 TLS、访问控制和上游配置。

```nginx
proxy_buffering off;
gzip on;
gzip_types text/event-stream;
gzip_comp_level 4;
gzip_vary on;
```

只在确认响应适合压缩时启用。不要把这段配置放在全站、持续推送事件的 SSE 接口或混合凭据与用户输入的接口。对比同一任务在代理日志里的 `$upstream_response_length`、`$body_bytes_sent` 和 `$sent_http_content_encoding`，验证界面可以交互且任务执行次数不变。若出现事件延迟，撤回该入口的压缩配置，保留原任务和结果。

## 连接独立应用

自建站使用私有 CA 时，请从管理员处取得并核对该站的公开 CA 证书。在子命令前加 `--ca-file /path/to/ca.pem`，例如 `python site_client.py https://lab.example.org --ca-file /path/to/ca.pem targets`。该设置只对本次调用生效，仍会验证主机名。使用公信证书时无需此选项。

站点管理员只对获准工具在对应目录条目同时设置 `external: true` 和 `integrations: true`。原来的桌面授权不会开启应用访问。成员登录 Web，在「账号与空间 → 第三方 MCP 客户端」创建有期限的独立授权。按需选择提交、文件、取消权限。请在应用的私密凭据存储中保管令牌，勿写入项目、命令行、聊天或日志。可在原处更换或撤销。撤销后由本人在原站核对已受理的任务。

- 在外部客户端选择 Streamable HTTP，填入管理页显示的 `https://站点/api/v1/mcp`，用 `Authorization: Bearer <应用令牌>` 认证。设备票据、浏览器 Cookie 和工作进程的文件票据不能替代应用授权。
- [独立客户端示例](site_client.py) 只依赖 Python 3.10+ 与 `httpx`。用 `python site_client.py https://lab.example.org targets` 查看本应用可用的目标、参数、输出与取消能力。请先核实地址，令牌不会替你核实收件方。示例只允许 HTTPS，适配本站的无状态 JSON 响应。
- 将审核过的提交内容保存为私有 JSON 文件。`submit request.json` 只发送一次，超时或未核实用 `lookup 原请求号` 查原回执，再用 `job 执行号` 查看结果。重试不能改变目标版本、参数、时限、业务上下文或输入版本。工具声明不能代替用户授权。取消还要核对 `allowed_actions`、轮次和最新修订。
- 纯 JSON 输入和输出用空 `inputs`，无需文件服务。文件场景另装公开 SDK。`with site.space("lab") as space:` 打开管理员告知的服务编号，`space.upload(选中的路径)` 返回已封存清单，可通过 `space.stat(版本引用)` 再次核实。使用 `space.save_member(结果引用, 序号, 新路径)` 明确下载。不可枚举账号文件或操作其他应用的上传。普通独立 MCP 沿用它自身的连接与凭据。

## 管理员预置目标（可选）

先按 [运行说明](../../docs/RUNNING.md) 部署有认证、固定 HTTPS 来源和租户的 Web。仅在允许完整服务的 `full` 运行模式启用。保留原有站点隔离与反向代理配置。示例服务和站点运行在同一受控主机，各用独立的私有数据目录和受限账户。不要给执行账户读取用户工作区、研究库或站点数据库的权限。

- 将 [目录模板](site-compute.example.json) 另存到站点用户控制的私有目录，建议权限 0600。`declaration` 以目录文件所在位置为基准，复制后改为对应插件声明的绝对路径。配置与声明必须是管理员或服务账户拥有的普通文件，禁用链接和组或其他用户写入。开发机使用的路径要先解析到实际目录。
- 将 `members` 中的 `lab` 和 `REPLACE_WITH_USER_ID` 换成当前租户 ID 及批准的用户 ID。`["*"]` 会向该租户全部成员开放。`external` 默认关闭，使用独立应用另需明确允许 `integrations`。此项不会把站点工具加进本机项目。`enabled: false` 停用执行，保留该配置和原授权供本人查回执。移出成员名单会同时关闭其回查权限。
- `queue` 与 `per_user` 限制尚未释放的任务总数与每人占用，`parallel` 与 `user_parallel` 限制同时执行数。`instance` 绑定计算服务的持久身份，变更服务或声明时更新 `revision`。不要将旧任务转交同名新服务。`run_origin: "started"` 只适用于能稳定报告实际开工时间的目标。只使用整数工具时可以删除文件目标，省略文件配置。
- 为两个服务分别生成不同的高强度服务密钥。站点从 `TCODE_COMPUTE_SUM` 和 `TCODE_COMPUTE_DEMO` 读取，两个独立进程分别只接收自身的 `JSON_ASYNC_TOKEN` 或 `EXAMPLE_MCP_TOKEN`。由部署系统分别注入相应值，不要写入仓库、启动参数、桌面配置或用户凭据。示例只监听受控回环端口，不要将其暴露为公开 MCP 端口。

基础 Web 依赖不包含 FastMCP 客户端。只在启用站点计算的 Web 环境补装已有锁定版本。安装后用同一 Python 运行站点。缺少 FastMCP 时不受理新任务，已登记站点保留原回执的只读查询。

```sh
python -m pip install 'fastmcp==3.2.4' 'sse-starlette==3.7.1' 'typer==0.21.2'
python -m pip check
```

在仓库根目录准备示例所需的 Python 环境。执行机可直接安装本地 `./packages/artifact-sdk[example]` 或同版本的 wheel。JSON 示例只需 FastMCP。分别启动独立进程，示意路径和域名需换成部署值。

```sh
# 整数求和进程，已单独注入 JSON_ASYNC_TOKEN
JSON_ASYNC_DB=/srv/sum/jobs.sqlite JSON_ASYNC_PORT=10231 \
  python examples/third_party_mcp/json-async/server.py

# 文件任务进程，已单独注入 EXAMPLE_MCP_TOKEN
EXAMPLE_AUTH_MODE=station EXAMPLE_PORT=10230 EXAMPLE_DATA_ROOT=/srv/report \
  EXAMPLE_SITE_FILES=https://lab.example.org TMCP_ARTIFACT_SERVICE_ID=lab \
  python examples/third_party_mcp/remote_server.py
```

`EXAMPLE_SITE_FILES` 为管理员指定的站点根地址，使用组织 CA 时指定 `EXAMPLE_SITE_CA` 证书文件。`TMCP_ARTIFACT_SERVICE_ID` 是沿用的 SDK 环境变量，值必须与本站 `TCODE_SITE_FILES` 相同。执行进程只换取本任务的短期文件授权。独立第三方的 `shared` 与 `personal-tokens` 连接仍各自配置，不能共享站点凭据。

在 **Web 服务自身**的启动环境设置 `TCODE_SITE_COMPUTE=/etc/tcode/site-compute.json` 和可选的 `TCODE_SITE_FILES=lab`。启动原有站点。文件工具还要求本人有本站文件读写权，详见 [文件权限设置](../../docs/RUNNING.md)。首次验证可用 `2, 3` 求和，核对只产生一次执行、结果为 5，重开客户端能查回原任务。

## 停用、备份和恢复

重新发现同名的下架方法时，服务器保留原工具编号，默认暂停接单。核实新声明、文件额度和成员范围后，管理员可以单独恢复该方法。需要应用访问时重新授权。其他方法的开关保持原样。

在「编辑 MCP」展开某个方法，关闭「接收新任务」可留出核对历史结果和处理在途任务的时间。只要还有需要这份配置的站点回执（包括已下架方法和从看板移除的记录），整项删除会被拒绝。未产生任务的服务可以删除。需要紧急撤销访问时，按授权范围撤销成员、应用或上游凭据。停用与替换连接前先核对在途任务，不得为清理界面而删除原始记录。

文件示例执行端在站点模式下分别记录输入读取和结果发布的连续受阻次数。遇到临时网络故障、服务不可用或授权暂停，按 2、4、8、16、32、60、60 秒退避。第 8 次仍受阻就保留原任务和已有产物，停在待核实状态。重启不会清零次数。此时按原执行号核对站点权限、执行记录和发布清单。不要通过重新提交来取回结果。

- 设置 `TCODE_SITE_COMPUTE_PAUSED=1` 并受控重启，暂停新受理、后台领取、取消与文件授权续签。保留目录可供本人只读回查。已交给独立执行进程的工作仍可能运行，停写备份需单独协调停机。降级为聊天模式不会补跑旧任务。
- 站点使用有上限的随机退避。核对最多 8 次，等待从 250–500 毫秒起步，上限 60 秒。达到预算后保持待核对。仅证实未发送的永久错误或安全重试耗尽才能隔离为 `queue_state=dead`，不复制请求正文。未明交接保留原号和占用。只在排除故障、复核同版授权后逐项放行。
- 保全原控制记录、完整站点工作目录（包括 `.tcode/site-compute.sqlite3`、`.tcode/job-protocol/tcode-jobs.sqlite3`、认证、文件空间和工作区）、外部配置、两端服务密钥以及对应示例进程的数据库和文件。只在独立停写副本上做恢复。不要删库重建、编辑 SQLite 或让旧服务接管新记录。
- 进入已有停写恢复流程后，先核实原快照并只恢复聊天。停下站点进程，由授权维护者使用原站环境与独占工作目录运行 `python -m tcode_agent.maintenance.compute --help` 查看命令。维护命令均需 `--workdir`、`--reviewer` 和与原启动一致的 `--entry`。审核时去掉暂停环境变量，保持对外入口关闭。
- `probe --snapshot ID --tenant TENANT --user USER --target numbers` 用同一准入事务验证已登记的求和目标和真实容量。队列满时不能挤占未决任务。仅已核实终态能用 `settle --execution ID --revision N` 核销。探针成功后，逐项核对旧任务的原版本、主体、执行号、授权和期限，再用 `release --execution ID --revision N` 放行。查不到原号本身不能证明未发送。
- 仅持有能独立证明网关未受理的证据时，按原号运行 `not-sent --execution ID --revision N --evidence sha256:…`，传入已核实证据的完整摘要，保留原始证明。该操作只结案。已发或无法判断的任务保留原号和占用，继续核对原始回执。禁止用另一请求号补发。

复测入口为 `tests/p1b/test_compute.py`、`tests/p1b/test_compute_dispatch.py`、`tests/p1a/test_desktop_compute.py` 和 `tests/p1a/test_compute_reads.py`。使用隔离测试环境和合成数据。
