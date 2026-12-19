# 项目架构

TCode 的 Web 与 Electron 桌面共用主要界面和 Python 后端；基本聊天独立运行，按需接入模型服务、MCP、插件和隔离执行器。

| 路径 | 职责 |
| --- | --- |
| `web/src/`、`desktop/` | SolidJS 界面；Electron 窗口、原生交互和桌面后端生命周期 |
| `tcode_agent/server/` | HTTP、WebSocket、身份、工作区与任务入口 |
| `tcode_agent/harness/`、`context/`、`memory/`、`tools/` | Agent 循环、上下文与记忆、工具执行 |
| `tcode_agent/runtime/`、`session/`、`workflow/`、`workspace/` | 运行状态、会话、异步恢复、工作流与领域 Run |
| `tcode_agent/mcp/`、`plugins/`、`packages/artifact-sdk/` | MCP 客户端、插件接入及可独立安装的文件传输 SDK |
| `tcode_agent/research/` | 研究课题、实验与证据资产 |
| `config/`、`scripts/`、`tests/` | 公开模板、启动与开发入口、公开回归测试 |

一次对话由界面送入后端，Agent 读取任务上下文并调用当前获准的工具；结果和状态由后端回传。异步工作保留提交回执，再根据原任务引用查询状态和结果。提交状态不明时不要盲目重提；界面在线不代表远端任务已完成。同步聊天无需依赖这一链路。

目标模式下，上下文压缩或输入超限重试不得悄悄丢掉当前轮的目标、验收条件和补充指导。宿主在需要时补回原指令，不把完整聊天历史重新发给执行模型。独立验收从同一会话保留的本目标记录中选取相关证据；普通聊天和其他目标的工具结果不计入本目标证据。

对依赖证据的聊天式排序、推荐和关键比较，目标 Agent 保留用户要求的范围和逐项信息，在交付前把决定结论的事实绑定到已读原文；证据不足时标注等级和缺口，不擅自省略或凑数。宿主校验事实出现在答复中、片段可在本目标记录中回读，再交给同一次独立验收判断它是否支持结论。若完整报告与完成检查点同时发出，聊天最终结果与验收都使用报告正文，检查点摘要不替代正文。不要求其他聊天目标、文件交付或 Workflow 使用证据绑定协议。

## Harness 的修改入口与回归

`Agent.run()` 和 `Agent.run_stream()` 通过 [TurnDriver](../tcode_agent/harness/turn_driver.py) 消费同一个消息流。[执行引擎](../tcode_agent/harness/engine.py) 的 `_drive_turn()` 推进模型迭代，决定何时发布消息、重新规划或交付结果。`_drive_turn_with_lease()` 负责续租和流关闭时的清理。

[回合状态](../tcode_agent/harness/turn/state.py) 仅保存在本次调用中。`TurnState` 跨迭代保留预算、最新任务契约、证据补查和恢复记录。每次迭代新建 `Iteration`，每批工具新建 `ToolBatch`。工具批次结束后通常回到下一次迭代，已直接交付的批次通过 `finished` 通知主循环退出，避免再次收尾。会话检查点仍由引擎写入。

| 修改内容 | 负责模块 | 回归时重点检查 |
| --- | --- | --- |
| 每轮准备和工具目录 | [preparation.py](../tcode_agent/harness/turn/preparation.py)、[policy.py](../tcode_agent/harness/turn/policy.py) | 先应用用户指导，再按当前契约选择工具。浏览器和桌面快捷步骤交回模型时恢复完整上下文 |
| 模型等待和回复处理 | [model.py](../tcode_agent/harness/turn/model.py)、[response.py](../tcode_agent/harness/turn/response.py) | 异常或取消时恢复流式回调。先排除截断或越界调用，再记录可执行的工具请求 |
| 来源补查和替代方法 | [sources.py](../tcode_agent/harness/turn/sources.py)、[recovery.py](../tcode_agent/harness/turn/recovery.py) | 保留来源范围、候选链接和已尝试的方法。工具缺失或被拒绝时不增加授权 |
| 工具批次和单次回执 | [batch.py](../tcode_agent/harness/turn/batch.py)、[tool_call.py](../tcode_agent/harness/turn/tool_call.py) | 整批发布后和逐条执行前都检查新指导。回执保存并发布后再决定是否继续，关闭流时不得执行剩余调用 |
| 重复观察和工具终止 | [observations.py](../tcode_agent/harness/turn/observations.py)、[terminal.py](../tcode_agent/harness/turn/terminal.py) | 区分重新规划、仅总结、工作流直接交付和确定性停止，避免重放界面操作 |
| 回答验收和收尾 | [delivery.py](../tcode_agent/harness/turn/delivery.py) | 修订后的消息要先发布，再检查最后到达的指导。最后一次迭代的有效答复仍可交付 |
| 进度事件和展示文案 | [progress.py](../tcode_agent/harness/events/progress.py)、[presentation.py](../tcode_agent/harness/events/presentation.py) | 工具进度消息先保存再发布，控制台预览不进入公开事件 |
| 工具快照和回执匹配 | [snapshot.py](../tcode_agent/harness/state/snapshot.py) | 兼容单个和批量待执行字段，按调用 ID 排除已有回执 |
| 迭代和工具预算 | [budget.py](../tcode_agent/harness/core/budget.py) | Workflow 步数下限、配置优先级、超限调用跳过执行 |
| 失败重试 | [loop_guard.py](../tcode_agent/harness/tools/loop_guard.py) | 匹配本轮失败记录，区分子任务、文件修订和新的界面观察，复核缓存的重试意见 |
| 模型调度 | [invocation.py](../tcode_agent/harness/model/invocation.py) | 暂停期间不计入调用超时，快捷路径移交时恢复完整工具目录，已完成的回复优先于同时到达的指导信号 |
| 模型请求和响应 | [provider.py](../tcode_agent/harness/model/provider.py)、[response.py](../tcode_agent/harness/model/response.py) | 输入超限时保留恢复上下文，续写时禁用工具，截断的工具调用不能执行，损坏的参数只重新生成一次 |
| 运行中的指导和中断 | [guidance.py](../tcode_agent/harness/core/guidance.py)、[execution.py](../tcode_agent/harness/tools/execution.py)、[interrupt.py](../tcode_agent/harness/tools/interrupt.py) | 候选通知不触发重跑，取消进程前确认已领取指导，后台任务的迟到结果不能覆盖父回合回执 |
| 工具分派 | [dispatch.py](../tcode_agent/harness/tools/dispatch.py) | 在同一条工具管线中执行已授权的调用，区分本地执行超时和上游超时，保留执行前后钩子和回执顺序 |

模型输入仍由 [AgentPromptBuilder](../tcode_agent/harness/prompt_builder.py) 组装。每次实际请求经过 `_provider_chat()` 记录调用，重建提示词时回到 `call_llm()`。新工具和插件应通过 [AgentToolExecutor.execute()](../tcode_agent/harness/tool_executor.py) 进入参数校验、策略和审批流程。内部的 `execute_approved()` 只负责后续分派。MCP 工具在即将执行时再次核对准入、定义和参数，审批期间撤销的权限必须生效。

回归时在独立会话中回放相同输入，比较普通和流式入口的消息、工具参数、检查点、事件和验收状态。两条路径共享主循环，还要对照修改前的记录，单独检查写入顺序、工具执行次数和日志重放结果。重点确认中断后保留已有回执、不会重复提交，最后一次迭代得到的有效回答仍能正常交付。

## 普通聊天如何判断做够了

简单问答直接回复。对启用了意图规划的复杂自由文本任务，规划器在用户范围内推断可检验的交付标准；主模型在执行时看到本轮草案，独立验收再核对实际结果。草案不写入聊天消息、不能增加权限，也不是强制搜索或增加篇幅的指令。用户中途改口时以新要求为准。显式 Workflow 契约、目标模式检查点和异步任务的既有回执不使用这份提示。

测试区分三件事：用户看到了什么、工具实际做了什么、证据能否支持结论。可用以下两条命令复查：

- `node desktop/scripts/turn-quality-e2e.cjs --check-cases`：离线检查评分断言和真实模型测试的凭据发送地址；无需模型 Key。该桌面测试仅接受 DeepSeek 官方 HTTPS 地址，不影响产品的自定义模型配置。
- `TCODE_DESKTOP_KEEP_TEST_DATA=1 node desktop/scripts/launch-test.cjs --fixture turn-quality-e2e.cjs`：可选的真实模型桌面验收，需要已构建的桌面前端、后端及本地已配置的 DeepSeek。会消耗模型额度，只用独立工作区的合成数据。覆盖简单问答、故障诊断、约束比较、双来源调研、精确修改和材料缺失。结果及工具回执摘要保存在终端显示的独立实例目录的 `turn-quality-results.json`。这是功能回归，不是跨模型或跨 Harness 的质量排名。

## 数据边界

- `config/templates/` 与 `docs/` 随仓库发布；`.tcode-local/` 是初始化后产生的私有配置。
- 工作区、运行记录、日志和产物依启动方式保存在工作区或运行数据目录；仓库内的 `.tcode/`、`runs/`、`workdirs/` 不进入 Git。桌面另有应用数据目录，清理源码目录不等于清空桌面记录。
- 模型凭据、真实服务地址、账号绑定、用户附件和产物均不属于公开文档。提交示例时使用占位符和无敏感数据的夹具。
