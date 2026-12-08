# MCP Apps 真实链路示例

这个服务通过真实 Streamable HTTP MCP 握手提供工具元数据、`ui://` HTML Resource
和 App 发起的反向工具调用。它只绑定本机地址，适合开发与发布候选验收。

启动服务：

```bash
python -m examples.mcp_apps_server --port 10131
```

把 `mcp.example.json` 中的服务合并到当前 MCP 配置，设置
`TCODE_MCP_APPS_ENABLED=1` 后启动 BenchThread。在聊天中让 Agent 调用
`mcp_tcode-mcp-app-example_show_counter`，消息里会出现计数器 iframe。点击
“通过 Host 增加一次”后，BenchThread 会先在 iframe 外要求一次授权，再调用
`refresh_counter`。

这个示例不连接外网，也不读取文件、环境变量或凭据。生产 MCP App 仍需遵守
BenchThread 的 URI、MIME、大小、CSP、短期 Token 和 Tool Policy 限制。

### 已通过 Job Protocol 接入的异步服务

不需要为每个 App 安装前端插件或增加直连配置。在服务声明的 `execution.resultTool`
上设置 MCP Apps 元数据，例如 `meta={"ui":{"resourceUri":"ui://reports/chart"}}`，
并让同一个 MCP 提供该 URI 的 `text/html;profile=mcp-app` 资源。阻塞式目标则在实际计算工具上声明。
成功回传后，原聊天出现「打开交互结果」。页面经隔离 iframe 接收工具结果，不重新提交计算；
普通 JSON 或文件结果无需修改。升级之前已收取的结果不会自动补发入口。

异步结果页面如需读取更多数据，用同一资源 URI 声明对 App 可见的只读工具
（`annotations={"readOnlyHint": True}`），接受原远端 `job_id`，并在服务端检查任务和文件归属。
宿主要求用户确认反向调用；页面不能借此调用提交、取消或其他写入接口。
