# 在自建 Web 上使用站点计算

已启用登录的具名站点可选用公开的整数求和与文件核对示例，均不依赖 TMCP、对话模型或个人令牌。未设置 `TCODE_SITE_COMPUTE` 的部署沿用原路径。以下配置仅供站点管理员使用。

## 给成员的操作

1. 在 Web 登录对应站点，或在桌面端授权连接该站点。打开「远程计算」。桌面端先在「任务位置」选择目标站，确认站点名称、域名与账号。选「本机任务」可回到原列表。
2. 选「新建计算」，输入整数或选取**本站已有**的文件或目录。本机文件可先在「管理文件」明确上传。提交不会上传本机会话、研究库、其他站点文件或屏幕。
3. 提交后按原任务查看进度。「正在交接」时还没有计算服务接收回执。遇到「提交结果待确认」，用同一账号点「找回任务」，不要重复创建。只有声明支持取消的目标才显示取消动作。
4. 结果默认留在执行站。打开「查看结果文件」后再选择需要的文件，桌面端确认保存位置后才会写入本机。文件登记、字节校验和确认科研结论各自独立。删除本机来源项目不会取消站点任务。

## 连接独立应用

站点管理员只对获准工具在对应目录条目同时设置 `external: true` 和 `integrations: true`。原来的桌面授权不会开启应用访问。成员登录 Web，在「账号与空间 → 第三方 MCP 客户端」创建有期限的独立授权。按需选择提交、文件、取消权限。请在应用的私密凭据存储中保管令牌，勿写入项目、命令行、聊天或日志。可在原处更换或撤销。撤销后由本人在原站核对已受理的任务。

- 在外部客户端选择 Streamable HTTP，填入管理页显示的 `https://站点/api/v1/mcp`，用 `Authorization: Bearer <应用令牌>` 认证。设备票据、浏览器 Cookie 和工作进程的文件票据不能替代应用授权。
- [独立客户端示例](site_client.py) 只依赖 Python 3.10+ 与 `httpx`。用 `python site_client.py https://lab.example.org targets` 查看本应用可用的目标、参数、输出与取消能力。请先核实地址，令牌不会替你核实收件方。示例只允许 HTTPS，适配本站的无状态 JSON 响应。
- 将审核过的提交内容保存为私有 JSON 文件。`submit request.json` 只发送一次，超时或未核实用 `lookup 原请求号` 查原回执，再用 `job 执行号` 查看结果。重试不能改变目标版本、参数、时限、业务上下文或输入版本。工具声明不能代替用户授权。取消还要核对 `allowed_actions`、轮次和最新修订。
- 纯 JSON 输入和输出用空 `inputs`，无需文件服务。文件场景另装公开 SDK。`with site.space("lab") as space:` 打开管理员告知的服务编号，`space.upload(选中的路径)` 返回已封存清单，可通过 `space.stat(版本引用)` 再次核实。使用 `space.save_member(结果引用, 序号, 新路径)` 明确下载。不可枚举账号文件或操作其他应用的上传。普通独立 MCP 沿用它自身的连接与凭据。

## 管理员配置

先按 [运行说明](../../docs/RUNNING.md) 部署有认证、固定 HTTPS 来源和租户的 Web。仅在允许完整服务的 `full` 运行模式启用。保留原有站点隔离与反向代理配置。示例服务和站点运行在同一受控主机，各用独立的私有数据目录和受限账户。不要给执行账户读取用户工作区、研究库或站点数据库的权限。

- 将 [目录模板](site-compute.example.json) 另存到站点用户控制的私有目录，建议权限 0600。`declaration` 以目录文件所在位置为基准，复制后改为对应插件声明的绝对路径。配置与声明必须是管理员或服务账户拥有的普通文件，禁用链接和组或其他用户写入。开发机使用的路径要先解析到实际目录。
- 将 `members` 中的 `lab` 和 `REPLACE_WITH_USER_ID` 换成当前租户 ID 及批准的用户 ID。`["*"]` 会向该租户全部成员开放。`external` 默认关闭，只有显式改为 `true` 才允许桌面在本机项目发起。`enabled: false` 停用执行，保留该配置和原授权供本人查回执。移出成员名单会同时关闭其回查权限。
- `queue` 与 `per_user` 限制尚未释放的任务总数与每人占用，`parallel` 与 `user_parallel` 限制同时执行数。`instance` 绑定计算服务的持久身份，变更服务或声明时更新 `revision`。不要将旧任务转交同名新服务。`run_origin: "started"` 只适用于能稳定报告实际开工时间的目标。只使用整数工具时可以删除文件目标，省略文件配置。
- 为两个服务分别生成不同的高强度服务密钥。站点从 `TCODE_COMPUTE_SUM` 和 `TCODE_COMPUTE_DEMO` 读取，两个独立进程分别只接收自身的 `JSON_ASYNC_TOKEN` 或 `EXAMPLE_MCP_TOKEN`。由部署系统分别注入相应值，不要写入仓库、启动参数、桌面配置或用户凭据。示例只监听受控回环端口，不要将其暴露为公开 MCP 端口。

基础 Web 依赖不包含计算网关。只在启用站点计算的 Web 环境补装已有锁定版本。安装后用同一 Python 运行站点。缺少 FastMCP 时不受理新任务，已登记站点保留原回执的只读查询。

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

- 设置 `TCODE_SITE_COMPUTE_PAUSED=1` 并受控重启，暂停新受理、后台领取、取消与文件授权续签。保留目录可供本人只读回查。已交给独立执行进程的工作仍可能运行，停写备份需单独协调停机。降级为聊天模式不会补跑旧任务。
- 站点使用有上限的随机退避。核对最多 8 次，等待从 250–500 毫秒起步，上限 60 秒。达到预算后保持待核对。仅证实未发送的永久错误或安全重试耗尽才能隔离为 `queue_state=dead`，不复制请求正文。未明交接保留原号和占用。只在排除故障、复核同版授权后逐项放行。
- 保全原控制记录、完整站点工作目录（包括 `.tcode/site-compute.sqlite3`、`.tcode/job-protocol/tcode-jobs.sqlite3`、认证、文件空间和工作区）、外部配置、两端服务密钥以及对应示例进程的数据库和文件。只在独立停写副本上做恢复。不要删库重建、编辑 SQLite 或让旧服务接管新记录。
- 进入已有停写恢复流程后，先核实原快照并只恢复聊天。停下站点进程，由授权维护者使用原站环境与独占工作目录运行 `python -m tcode_agent.maintenance.compute --help` 查看命令。维护命令均需 `--workdir`、`--reviewer` 和与原启动一致的 `--entry`。审核时去掉暂停环境变量，保持对外入口关闭。
- `probe --snapshot ID --tenant TENANT --user USER --target numbers` 用同一准入事务验证已登记的求和目标和真实容量。队列满时不能挤占未决任务。仅已核实终态能用 `settle --execution ID --revision N` 核销。探针成功后，逐项核对旧任务的原版本、主体、执行号、授权和期限，再用 `release --execution ID --revision N` 放行。查不到原号本身不能证明未发送。
- 仅持有能独立证明网关未受理的证据时，按原号运行 `not-sent --execution ID --revision N --evidence sha256:…`，传入已核实证据的完整摘要，保留原始证明。该操作只结案。已发或无法判断的任务保留原号和占用，继续核对原始回执。禁止用另一请求号补发。

复测入口为 `tests/p1b/test_compute.py`、`tests/p1b/test_compute_dispatch.py`、`tests/p1a/test_desktop_compute.py` 和 `tests/p1a/test_compute_reads.py`。使用隔离测试环境和合成数据。
