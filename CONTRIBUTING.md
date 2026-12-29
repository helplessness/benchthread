# 贡献指南

先按 [快速开始](README.md#快速开始) 建立独立环境。真实凭据、用户附件与运行目录不应进入补丁。

## 修改约定

- 优先修改负责该功能的模块，避免把新的领域 API 或完整交互面板继续加入主入口。
- 跨会话、工作区和租户操作须保留原请求的身份；异步返回后不要用当前选中的会话代替原会话。
- 新插件使用 [公共 SDK](tcode_agent/plugin_sdk/)，并声明权限和执行方式。
- 行为修复附上能复现问题的测试；纯文档修改检查命令和链接即可。

## 本地检查

在独立环境中安装开发依赖。使用 uv 时，可运行 `uv sync --locked --extra dev`，再激活生成的虚拟环境。桌面集成测试还需安装 `desktop` 依赖。

```bash
python -m pip install -e '.[dev]'
python -m pytest -q
npm --prefix web ci
npm --prefix web test
npm --prefix web run build
```

公开 Python 回归范围由 [pytest 配置](pyproject.toml) 指定，与 [CI](.github/workflows/protocol-v2.yml) 一致。

涉及入口或跨模块集成时，运行快速开始中的 smoke 命令。工具、Hook 和插件定义变化时，更新生成目录：

```bash
python scripts/dsh.py catalog
python scripts/dsh.py catalog --check
```

网络、容器和真实模型测试需要额外环境。请在提交中区分已验证、未运行和环境阻塞。

提交说明应写明用户遇到的问题、修复后的行为及验证结果。重构应说明模块职责和兼容性，不以减少行数作为唯一理由。

## 插件 SDK 兼容性

SDK 1.x 遵循语义化版本。新增可选能力可随次版本发布，破坏公开签名的变更只能进入下一主版本。常规弃用至少保留两个稳定次版本或 90 天，以较长者为准。高危安全问题可以立即停用相关能力，并提供安全说明与可识别的诊断。插件应声明实际支持的版本范围。

## 发布

发布版本以 `VERSION` 为准。运行 `python scripts/verify_release_artifacts.py --print-version` 校验 Python、Web、Desktop 和 AG-UI SDK 的版本。提交并保持工作树干净后运行 `./scripts/tag_release.sh` 创建带注释的本地标签。

前端改动准备交付时，先确认 `web/dist` 和 `tcode_agent/server/static` 里没有手写文件，停止并发构建。运行 `npm --prefix web ci` 和 `npm --prefix web run build:sync`。后者在临时目录完成类型检查和生产构建，校验三个入口后整目录替换两处生成物。审核并一并提交相应源码与内置资源。日常 `npm --prefix web run build` 仅更新开发目录。

验收或构建 Python 发布包前，在隔离的干净检出运行 `npm --prefix web ci`、`npm --prefix web run build` 和 `npm --prefix web run check:static`。最后一步只读检查已有两份产物，不能替代重新构建。CI 和 `scripts/validate_agui_release.sh` 仍独立运行 `diff -qr -x .DS_Store web/dist tcode_agent/server/static`。有未提交开发改动时，单独构建和验证开发版，勿把开发产物复制进发布检出。
