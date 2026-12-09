# DSH 开发验证

公开快照从仓库根目录运行 `python scripts/dsh.py smoke` 验证入口。该命令使用本机协议桩，不需要模型密钥。可用 `python scripts/dsh.py --help` 查看分项命令。依赖私有测试材料的完整门禁不属于本快照的验证范围。

运行 `python scripts/dsh.py test` 会按 `pyproject.toml` 中的 pytest 测试路径逐模块执行。需要单独核对本机旧测试时，可以指定 `--include 'tests.模块名'`。

改动工具、事件或配置后，可运行 `python scripts/dsh.py catalog` 在本地生成目录，再用 `catalog --check` 检查是否漂移。公开快照缺少私有 Transcript Fixture 时，目录仍会生成，场景和事件计数显示为零。第一次安装与运行从[仓库首页](../../README.md#快速开始)开始。

运行 `python scripts/dsh.py contracts --check` 检查版本库里的 Provider API、Plugin SDK 公开清单和就绪度 JSON。需要同步时运行 `python scripts/dsh.py contracts`。插件管理 API 返回随发行包携带的仓库证据快照，目标平台和线上运行结果需要单独验证。
