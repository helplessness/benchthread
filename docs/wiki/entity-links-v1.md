# Wiki 正文实体链接

## 阅读条目

打开文献 Wiki，在搜索框输入实体名称或关键词，也可以直接选择实体类型。关键词和类型可以一起使用，类型筛选在服务端完成。打开结果后，阅读区占用整个 Wiki 面板。正文中带下划线的实体名可以通过鼠标点击或键盘激活。使用「返回上一篇」回到刚才的条目和阅读位置，再用「返回搜索结果」回到搜索列表。

例如，变体条目中提到一个蛋白，点击这个蛋白名即可打开蛋白条目。如果蛋白条目又链接到相关概念，可以继续跳转。

## 新 Proposal

1. 打开「变更审核」，选中 Proposal 并展开相应页面操作下的「审核正文实体链接」。
2. 点击「扫描正文」按标题和别名匹配，也可以填写正文中的准确文字并「查找位置」。每项候选显示正文片段和可选目标。必要时用「搜索其他目标条目」查找别名或缩写对应的目标。
3. 从下拉框选择目标。同名候选可用标题、类型和页面标识区分。选择「保留普通文字」会清除这一处的待应用链接。
4. 照常选择要应用的页面字段和 Claim，再点击「批准所选并应用」。正文未获批时，该处链接不会发布。对以 Claim 重建正文的课题 Proposal，只会保留能定位到获批正文的链接。

新条目也可以作为候选，界面标注「本次提议新建」。如果源页和目标页都获批，应用事务会分配真实页面 ID 并写入链接。如果目标新页未获批，该提及保留为普通文字。Proposal 内容、正文位置或目标状态发生冲突时，重新打开审核即可选择当前版本。

## 给已有 Wiki 补链

在自有条目里点击「补充实体链接」。可以先在正文选中文字，再点该按钮，或直接在面板填入文字。用「查找位置」精确定位，或用「扫描正文」取得建议。选择目标后点击「保存所选链接」。

扫描按名称优先提示首次可链接位置，会避开已有 Markdown 链接、代码和 Evidence 标记。页面正文版本改变时，保存接口要求重新打开页面。保存建立新的 Wiki 版本，保留原来的标题、摘要、Claim 和 Evidence。使用「版本历史」可以恢复含有指定链接状态的版本。

## Agent 按需补读

研究 Agent 先用现有 Wiki 搜索和详情工具读取主条目。当主条目的正文与证据足以回答时，直接回答。当问题还需要一个相连条目中的信息时，Agent 可以用现有详情工具的 `linked_page_id` 参数补读。例如，当前条目讲变体特征，而用户还询问它所对应的已链接蛋白条目的功能。

```json
{"page_id":"wiki-main","source_id":"","level":"claims","linked_page_id":"wiki-related"}
```

这个调用校验目标是否确实出现在源条目正文中，返回目标的有界正文、结论与证据 ID。返回的正文把链接显示为普通文字。会话工具依据当前回答的工具记录限制已经成功的链接补读，提示词也要求只在信息不足时补读一次。用户界面的连续浏览可以继续深入。共享来源沿用同一个 `source_id`，目标也须处于授权范围。条目链接提供导航线索，科研结论仍需相应证据。

## 存储与接口

沿用 Workspace 的独立 Wiki SQLite 库及已有页面版本。正文内部使用 `[显示文字](wiki:page-id)`，保存真实页面 ID。既有数据库可直接使用。目标的标题变更不改变链接指向。链接目标归档、删除或超出共享授权范围时，仍可留在原条目，界面会提示目标不可用。

| 接口 | 用途 |
|---|---|
| `GET /api/paper-wiki/pages/{page_id}/entity-links` | 在当前正文查找位置与候选 |
| `POST /api/paper-wiki/pages/{page_id}/entity-links` | 携带 `revision` 与 `links`，保存旧条目补链 |
| `GET /api/paper-wiki/proposals/{proposal_id}/entity-links` | 以 `operation_index` 获取待审正文的候选 |
| `POST /api/paper-wiki/proposals/{proposal_id}/approve` | 可附带按操作编号组织的 `entity_links` |

候选查询支持 `workspace_id` 和可选的 `q`。链接选择由服务端返回的 `start`、`label` 以及所选目标 `page_id` 组成。同 Proposal 中的新目标可以临时用 `@操作编号` 表示，正式正文只保存实际页面 ID。前端按原样提交服务端返回的字符位置。

## 验收与复现

后端使用临时 SQLite 测试 Proposal 应用、新建目标未选中、部分 Claim 选择、旧页版本冲突与回滚、类型筛选及 Agent 工具补读和共享权限。浏览器验收通过真实 Wiki 路由和隔离夹具，覆盖桌面宽屏布局、390px Web 窄屏键盘跳转、Proposal 发布和已有 Wiki 补链。Electron 验收加载同一个 Wiki 工作区，检查跳转到相连条目及逐级返回。Agent 验收执行实际工具调用，用户问题是否触发补读由运行时模型按提示词判断。

```sh
.venv/bin/python -m pytest -q scripts/tests/test_wiki_entity_links.py scripts/tests/test_topic_wiki_review.py scripts/tests/test_wiki_lexical_location.py
npm --prefix web test -- src/components/PaperWikiWorkspace.layout.test.ts src/utils/wikiEvidenceDisplay.test.ts src/utils/wikiSearchLocation.test.ts
npm --prefix web run build
```

界面验收可启动 `.venv/bin/python -m tests.wiki_updates_fixture`，另开终端执行 `TCODE_DEV_PROXY=http://127.0.0.1:8091 npm --prefix web run dev -- --host 127.0.0.1 --port 5189`。打开 `/tests/acceptance/wiki-entity-links.html`，附加 `?desktop` 使用桌面样式。运行 `desktop/node_modules/.bin/electron desktop/scripts/wiki-entity-links-test.cjs` 可复现 Electron 检查。夹具启动时创建临时测试数据。
