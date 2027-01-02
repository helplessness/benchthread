# Project Rules

## Tool Usage
- 以下文献规则只约束已配置且当前可用的入口，不代表这些服务已经连接；入口不可用时说明缺口，不绕过既有下载限制。
- Use specialized tools over bash: `read` not `cat`, `edit` not `sed`, `write` not `echo >`
- Use relative paths like `src/main.py`, NOT `workdir/` prefix
- Complete tasks efficiently - stop when done
- 对远程论文或网页 PDF 下载：默认加载 `paper-literature-search` skill 做检索；检索和下载使用当前工作区明确配置并已准入的相应文献入口，不要直接选择底层文献数据源。只有统一下载 MCP 已穷尽内部 provider，仍返回 HTML/PDF viewer、JS 跳转、403/429、超时或无开放 PDF 后，才允许调用 `task` 并显式设置 `subagent_type="agent-browser"` 委派浏览器子代理作为最后兜底。主代理不得直接加载 `agent-browser` skill，也不得把 `webfetch`、直接 `curl` 或主代理直接调用 `browser` 当成默认下载器。
- 对远程论文或网页 PDF 下载：只有当本地文件已经落地，且运行 `python3 .tcode/skills/paper-literature-search/scripts/validate_downloaded_pdf.py <文件路径>` 返回 `ok=true` 时，才允许宣称“PDF 下载成功”。

## Async Domain MCP
项目说明不列出已安装的计算服务。先从当前会话已准入的能力或能力目录找到 Job Protocol；通过其只读目标描述查询当前账号的目标，按返回的实际名称选择服务、工具和适用的 Skill。说明文档、历史回执和用户提到的名称都不是当前可投递的证据。
计算型 MCP 禁止直调；确认目标契约后，仅通过 `mcp_job-protocol-mcp_submit_job` 投递。目标参数与 `target_server/target_tool` 放在同一个 `input_config`，不要额外嵌套。优先查询紧凑契约，只在必要时读取完整 Schema。每个子任务提交一次；返回 `LOCAL-*` 后本轮不调用状态/结果工具。

## Workflow
1. Understand the request
2. Use tools to complete it directly
3. Verify results work
   - 只保留关键业务、安全、数据恢复和发布回归。公开 Python 回归按 pytest 展开后的用例数控制在 100～200 项。优先复用已有用例，文案、样式、同义示例和局部实现细节按需一次性验证。
   - 日常按改动选测，先用 `python scripts/dsh.py test --list` 查看范围。默认不跑全量，历史库升级按需单独验证。
4. Stop - no unnecessary steps
