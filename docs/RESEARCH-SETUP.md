# 在 Linux Web 启用研究功能

需要课题、研究记录或研究包时，按下列步骤配置。基础聊天只需完成[快速开始](../README.md#快速开始)。

全程从仓库根目录操作。配置使用 `.tcode-local/`，Web 运行数据统一使用 `workdirs/local`。已有用户不要覆盖配置或更换运行目录；本指南不迁移旧数据。

## 1. 安装与首聊准备

需要 Git、Python 3.12（含 venv/pip）、Node.js 22.12+/npm，以及可访问的模型接口。需要使用工具时，请选择支持工具调用的模型。

```bash
git clone https://github.com/helplessness/benchthread.git
cd benchthread
./scripts/install_tcode.sh
```

安装会构建界面并生成配置，不会覆盖已有配置。`--full` 仅增加部分 Python 依赖，不启动服务，也不包含所有 MCP 依赖。

打开 `.tcode-local/local.env`，取消管理员配置行的注释，填写自己生成的强密码（至少 12 字符）。默认邮箱为 `admin@example.com`，可在首次创建账号前修改。密码不是模型 API Key，不能用示例密码，也不要发到聊天中。

```dotenv
# 去掉行首 # 后填写自己的值；已有管理员时不会重置密码。
# TCODE_BOOTSTRAP_EMAIL=admin@example.com
# TCODE_BOOTSTRAP_PASSWORD=
```

这条路线不使用 `--local`，以便加载运行环境配置。若已运行试聊，先用 Ctrl+C 停止它；保留原来的 `workdirs/local`。

## 2. 启用研究能力

在 **同一份 `.tcode-local/local.env` 末尾**加入下列内容。只改私有配置，不改公开模板。不必取消文件顶部 `source symphony_route.env` 的注释：那份高级配置还会引入其他路由与服务假设。

```bash
# research-experience-start
# 研究记录、候选归属与正式课题
TCODE_RESEARCH_ENABLED=true
TCODE_RESEARCH_JOURNAL_ENABLED=true
TCODE_RESEARCH_ATTRIBUTION_ENABLED=true
TCODE_RESEARCH_ATTRIBUTION_SHADOW_MODE=true
TCODE_RESEARCH_TOPICS_ENABLED=true
# 研究片段、检查点与关联资料
TCODE_RESEARCH_EPISODES_ENABLED=true
TCODE_RESEARCH_CHECKPOINTS_ENABLED=true
TCODE_RESEARCH_KNOWLEDGE_LINKS_ENABLED=true
TCODE_RESEARCH_RESUME_CONTEXT_ENABLED=true
# 研究包导出与导入
TCODE_RESEARCH_PACK_ENABLED=true
TCODE_RESEARCH_PACK_IMPORT_ENABLED=true
# research-experience-end
```

这些开关有依赖关系，不能只开 `TCODE_RESEARCH_PACK_ENABLED`。候选与资料归属仍要核对，不会把所有聊天自动收进研究包；这里也没有开启目标自动审核或放宽工具权限。

从仓库根目录启动。重启时沿用同一工作目录。

```bash
PYTHON_BIN="$PWD/.venv/bin/python" \
  ./scripts/start_web.sh --host 127.0.0.1 --port 8080 --workdir "$PWD/workdirs/local"
```

打开 `http://127.0.0.1:8080` 登录。在 **设置 → 模型与执行** 添加真实模型服务，做文本测试并选为默认对话模型；需识图时再配置图片模型。完整表单步骤见[模型设置](CONFIGURATION.md#在-web-设置模型)。创建工作区和任务，发出第一条消息。接口应使用基础地址，不附加 `/chat/completions`。

如果 Linux 在远端，通过[SSH 转发](../README.md#方式-b带登录启动)访问带登录的 Web，不把免登录模式公开出去。网页新增模型地址有安全限制：内网模型按[文件配置](CONFIGURATION.md#从文件配置模型)接入，不通过关闭安全检查解决。

远程计算和文件服务可分别按[异步计算](RUNNING.md#远程异步计算)与[文件服务](RUNNING.md#文件服务artifact)配置。

## 3. 让课题主动回顾已有资料（可选）

**默认关闭。** 站点启用研究能力后，已有聊天、实验和知识页仍需按课题授权。无需重新上传资料、填写问题清单或另设定时任务。

1. 首次使用时，进入「设置 → 自主研究」，开启科研建议，选择课题、后台研究频率和额度。勾选「主动回顾历史，发现新问题」，核对来源、模型接收端和可能的费用后确认。已配置后台研究的课题，可直接在「问题与判断」点同名入口，再点「确认开启」。
2. 在「调整范围与提醒」中，可以把某类资料改为「仅在本站核对」或「不使用」。允许脱敏分析的材料可能被发给确认页显示的模型服务。同一账号在本站的各课题共用额度。
3. 服务运行时，即使没有新输入，也会继续核对尚未比较的旧资料。没有待核对的内容时会停止。出现值得追问的线索后，从课题或铃铛进入「查看问题与依据」，可展开原件，也可选择「稍后」或「忽略」。**跟踪只保存问题和依据。运行实验需要另行确认。**

**怎样核对一条提醒。** 先看问题会影响哪项选择，再展开「两种可能的解释」。两种解释应当对同一项检查给出不同的预期。例如，同一页有多个扫描版本时，可以先用馆藏号和页码检查它们是否分在评测划分的两侧，再把同一页的所有版本归到同一侧，复算召回率。在「依据与反例」中可查看原文。即使一项预期符合记录，仍需考虑其他可能的原因。

没有新提醒时，可以展开「历史回顾」查看进度。原始明细不全、证据无法区分原因，或模型回复没有通过核验时，系统会说明情况。不会为修补一条回复而自动多发一次请求，也不需要你补写提示词。

在课题的「历史回顾 → 范围与关闭」可撤销授权。关闭后清除回顾内容，保留已跟踪的问题和已发生的用量。如只想暂时停下，可暂停后台研究。科研动态提醒单独管理，关闭通知不会停止模型调用。

## 用自己的 MCP 做多轮实验

在当前课题中选定未冻结的实验。桌面或本地工作台可以用已获准的异步工具关联运行。TCode 从现有 Job Protocol 读取完整的工具 Schema、参数归属和文件声明，在本机合并参数。工具不需要实现轮次服务，普通 MCP 也不需要开启研究功能。

1. 第一次申请时，在 `submit_job` 的目标服务、方法同一层提供 `_tcode_research_experiment` 和业务参数。
2. 下一轮保持相同的目标、方法和实验，增加 `_tcode_research_from_run` 指向已完成的来源运行，只填写要换的字段。对象与列表按字段整体替换。只有当前内联 Schema 中可填写的业务字段可以继承。含只读、只写、运行时或部署字段的复合参数不能整体复用或提交。工具作者可将这些字段与可编辑参数分开声明。身份、部署参数、读取授权和旧审批均不继承。
3. 核对完整参数后单独审批。审批恢复时会再次检查归属、实验状态、来源记录、输入文件和工具版本。若工具离线、契约变化或无法证明旧审批对应的输入，保留历史记录，核对原回执后再决定是否重新申请。

例如，文本工具的首次提交可以包含 `{"text":"note","capital":false,"suffix":"!"}`。引用该次运行后只传 `{"capital":true}`，预览会保留原文本和后缀。文件仍须通过原有的文件声明和授权检查。站点队列不接收本机运行标识。

旧版 `_tcode_boltz_from_run` 仍可作为来源字段的别名，两种拼写不能同时提供。已保存的 `protein_runs`、任务编号、产物链接和原目录保持不变。在对话中引用历史运行不会启动任务。原任务的状态查询、取消与结果领取继续使用原服务和原回执。
