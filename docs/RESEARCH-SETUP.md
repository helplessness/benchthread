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
