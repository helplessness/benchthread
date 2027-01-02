# 贡献指南

先按 [快速开始](README.md#快速开始) 建立独立环境。真实凭据、用户附件与运行目录不应进入补丁。

## 提交与打包前的公开检查

在主检出目录运行 `python3 scripts/install_public_hooks.py`，即可在提交前检查暂存对象，推送前检查目标树和新增提交中的文件。脚本保留自定义钩子，跳过其他工作树。使用 `--uninstall` 可仅移除本脚本安装且未经修改的钩子。关联工作树或已有钩子可自行调用 `python3 scripts/public_release.py --staged` 和 `python3 scripts/public_release.py --pre-push "$1"`。CI 会复查推送和 PR 的 Git 对象及源码包，推送前仍需本机检查。

- `--worktree` 检查未忽略的工作区文件，`--tree HEAD` 检查待发布的版本。内部研究样本、评审答案及其专用测试应留在受控环境中。不要把整个工作目录打包。添加样例或修改已核对样例时，请单独审查来源、内容和分发权限，再更新 `scripts/public_policy.py`。
- 使用 `git archive --prefix=tcode/ -o /tmp/tcode-source.tar HEAD` 后运行 `python3 scripts/public_release.py --source /tmp/tcode-source.tar`。无统一顶层目录的归档使用 `--bundle`。使用 `scripts/verify_release_artifacts.py` 核对 wheel、sdist 和 npm 包，使用 `--directory web/dist` 核对 Web 资源。
- 桌面构建使用 `tcode_agent/plugins/bundled.json` 决定随包交付的插件，运行时仍单独校验信任。构建脚本检查后端与 macOS 应用。交付前对最终副本运行 `python3 scripts/public_release.py --desktop 路径/TCode.app` 或 `--apk 路径/应用.apk`。
- 对单个镜像运行 `docker save -o 镜像.tar 镜像名`，再用 `python3 scripts/public_release.py --docker-save 镜像.tar` 扫描所有层。标签构建和手动 CI 也会执行。不要把运行配置放入构建上下文。即使后续删掉文件，前面的层仍可能保留内容。
- 检查覆盖已知路径、数据类型、凭据格式与合成排除标记。第三方原生二进制仅检查排除标记。检查无法识别所有自定义密钥、加密内容、业务敏感文本或判定许可证。发现疑似泄漏时，先停止分发，私下通知维护者核实，避免在日志或 issue 中粘贴值。

## 修改约定

- 优先修改负责该功能的模块，避免把新的领域 API 或完整交互面板继续加入主入口。
- 跨会话、工作区和租户操作须保留原请求的身份；异步返回后不要用当前选中的会话代替原会话。
- 新插件使用 [公共 SDK](tcode_agent/plugin_sdk/)，并声明权限和执行方式。
- 只为关键业务失败、越权或敏感信息泄漏、数据损坏或恢复失败、构建与发布故障保留长期回归。公开 Python 回归控制在 100～200 项，按 pytest 展开参数后的数量统计。新用例应能拦住现有测试漏掉的具体故障。
- 同一条件下的同义问法、文案和样式改动做一次性验证。优先复用现有用例，用参数区分确实不同的权限、状态和恢复边界。纯文档修改检查命令和链接即可。

## 本地检查

在独立环境中安装开发依赖。使用 uv 时，可运行 `uv sync --locked --extra dev`，再激活生成的虚拟环境。使用 pip 时运行 `python -m pip install -e '.[dev]'`。桌面集成测试还需安装 `desktop` 依赖。

按改动选择 Python 测试。DSH 逐模块串行运行。给任意 `test` 命令追加 `--list` 可以预览模块和筛选条件，不会启动测试。

| 场景 | 命令 |
| --- | --- |
| 日常检查 CI 配置、DSH 和公开发布规则 | `python scripts/dsh.py test` |
| 单个功能和依赖 | `python scripts/dsh.py test --include tests.test_goal_mode --include tests.test_goal_async_results` |
| 跨模块改动，执行 P0 并追加受影响的模块 | `python scripts/dsh.py test --tier core --include tests.test_goal_async_results` |
| 发布前完整公开回归 | `python scripts/dsh.py test --tier full` |

默认的 `quick` 只检查表中列出的基础模块。修改业务功能时补跑相关用例，单项可直接用 `python -m pytest -q 文件路径::测试函数名`。单独给出 `--include` 时只选指定模块，显式指定 `quick` 或 `core` 后再给出 `--include` 会追加模块。

`--exclude` 只能缩小单独使用 `--include` 选定的范围。用 `--framework unittest` 运行旧用例时也要指定 `--include`。两个框架的通配符都只匹配公开清单。单独运行内部研究测试时需要写出完整的模块名。

历史数据升级是独立专项。日常检查、指定模块和 P0 都会跳过它。用 `python scripts/dsh.py test --tier upgrade_snapshot` 演练旧库升级和回滚。旧版源码目录通过以下环境变量提供，缺少的版本会单独跳过。

| 历史库版本 | v27 | v28 | v29 | v30 | v32 | v33 |
| --- | --- | --- | --- | --- | --- | --- |
| 源码目录 | `RESEARCH_COMPAT_ROOT` | `RESEARCH_R4_ROOT` | `RESEARCH_R8_ROOT` | `RESEARCH_R12_ROOT` | `RESEARCH_R16_ROOT` | `RESEARCH_R20_ROOT` |

完整回归按 [项目配置](pyproject.toml) 同时运行默认回归和专项验收，不接受额外的包含或排除条件。[公开 CI](.github/workflows/protocol-v2.yml) 分两步执行，两步都必须通过。

- `python -m pytest -q` 运行默认回归。提供上述历史源码时会执行对应的升级检查。
- `python scripts/p0_ci.py acceptance` 运行桌面、站点、CLI 与 ACP、实验轮次和结果展示的专项验收。

Web 改动另做以下检查。

```bash
npm --prefix web ci
npm --prefix web test
npm --prefix web run build
```

涉及入口或跨模块集成时，运行快速开始中的 smoke 命令。新检出可以直接执行以下只读检查。

```bash
python scripts/dsh.py contracts --check
python scripts/generate_web_protocol.py --check
```

运行 `python scripts/dsh.py verify` 可依次检查契约、真实入口和 `quick` 回归，任一步失败时返回非零状态。可用 `--tier core` 或 `--tier full` 扩大范围。单独检查真实入口可用 `python scripts/dsh.py smoke`。确认接口变更后，运行 `python scripts/dsh.py contracts` 更新契约并审阅差异。

网络、容器和真实模型测试需要额外环境。请在提交中区分已验证、未运行和环境阻塞。

提交说明应写明用户遇到的问题、修复后的行为及验证结果。重构应说明模块职责和兼容性，不以减少行数作为唯一理由。

## 插件 SDK 兼容性

SDK 1.x 遵循语义化版本。新增可选能力可随次版本发布，破坏公开签名的变更只能进入下一主版本。常规弃用至少保留两个稳定次版本或 90 天，以较长者为准。高危安全问题可以立即停用相关能力，并提供安全说明与可识别的诊断。插件应声明实际支持的版本范围。

## 发布

发布版本以 `VERSION` 为准。运行 `python scripts/verify_release_artifacts.py --print-version` 校验 Python、Web、Desktop 和 AG-UI SDK 的版本。提交并保持工作树干净后运行 `./scripts/tag_release.sh` 创建带注释的本地标签。

前端改动准备交付时，先确认 `web/dist` 和 `tcode_agent/server/static` 里没有手写文件，停止并发构建。运行 `npm --prefix web ci` 和 `npm --prefix web run build:sync`。后者在临时目录完成类型检查和生产构建，校验全部入口后整目录替换两处生成物。审核并一并提交相应源码与内置资源。日常 `npm --prefix web run build` 仅更新开发目录。

验收或构建 Python 发布包前，在隔离的干净检出运行 `npm --prefix web ci`、`npm --prefix web run build` 和 `npm --prefix web run check:static`。最后一步只读检查已有两份产物，不能替代重新构建。CI 和 `scripts/validate_agui_release.sh` 仍独立运行 `diff -qr -x .DS_Store web/dist tcode_agent/server/static`。有未提交开发改动时，单独构建和验证开发版，勿把开发产物复制进发布检出。
