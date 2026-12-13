# 结构化抽取导入 Wiki

桌面端和 Web 共用同一入口。抽取工具生成 `tcode.paper-extraction/v1` JSON 后，Wiki 通过现有 Paper Library、Workspace Wiki SQLite 和 EvidenceStore 审核发布。服务器不运行某个抽取工具，也不识别它的私有字段。

## 导入、审核和阅读

1. 打开「研究 Wiki → 待审核 → 导入论文抽取结果」。
2. 选择抽取 JSON 和原论文 PDF，点击「生成待审 Proposal」。`source.sha256` 会与 PDF 实际哈希比对，避免把记录挂到错误论文。
3. 逐条核对字段、数值、条件与原文位置。新增条目默认创建，资料与测量默认不勾选。勾选后再批准。「审核正文实体链接」会显示导入时预扫描的候选：正文中的实体提及若匹配已有条目的标题或别名，会列出目标；建议默认不选中，可逐条确认或采用唯一候选，批准后才会写入正文。
4. 发布后，条目按 `paper`、`entities`、`records` 的通用结构展示。测量收在「实验数据附录」，变体页默认展开「动力学与测量」。可导出本页已发布的测量，列为来源文档、测量 ID、实体、指标、数值、单位、条件、测量/测定/构建字段、原文位置和摘录。
5. 同一实体再次导入时追加来源与结论；`canonical_key` 相同的实体跨论文合并。没有稳定标识的实体保留论文内身份，避免同名误并。

## JSON 结构

完整示例见[合成的阅读记录](examples/reading-extraction.json)。它不包含真实论文摘录。若要实际导入，请按文末步骤同时生成 JSON 和与之匹配的 PDF。顶层字段：

```json
{
  "schema": "tcode.paper-extraction/v1",
  "source": {"title": "...", "sha256": "...", "doi": "...", "pmid": "...", "authors": ["..."], "journal": "...", "year": 2025},
  "paper": {"summary": "...", "sections": [{"title": "研究发现", "statement": "...", "fields": {}, "evidence": [{"page": 1, "locator": "Abstract", "quote": "..."}]}]},
  "entities": [],
  "records": []
}
```

### entities

```json
{
  "kind": "protein",
  "id": "P1",
  "name": "CcStP",
  "canonical_key": "protein:example:ccstp",
  "aliases": ["..."],
  "identifiers": {"uniprot": "P12345"},
  "parent": null,
  "reference": "",
  "standalone": true,
  "summary": "一句话简介",
  "sections": [{"title": "名称、分类与结构特征", "statement": "...", "fields": {}, "evidence": []}]
}
```

- `kind` 使用当前工作区已启用的页面类型，例如 `protein`、`mutation`、`compound`、`reading`。
- `canonical_key` 是跨论文身份。省略时按本文档和名称生成论文内身份。
- `identifiers` 支持 `uniprot`、`genbank`、`pdb`、`chebi`、`pubchem`。
- 变体用 `parent` 指向蛋白，用 `reference` 说明编号参考；`standalone: false` 表示不单独建页（例如 WT）。
- `sections` 是条目中的主题段落；`fields` 是结构化字段，界面按原键名显示。

### records

```json
{"kind": "measurement", "id": "M1", "entity": "V1", "assay": "A1", "construct": "C1", "metrics": [{"name": "kcat", "value": 1.5, "unit": "s^-1"}], "fields": {"error": 0.1}, "evidence": [{"page": 3, "locator": "Table 1", "quote": "..."}]}
```

支持 `construct`、`assay`、`measurement`、`inhibition`、`mechanism`、`observation`、`quality`，也可使用自定义 `kind`。`entity` 指向实体 ID；`assay`、`construct` 用于测量关联。`metrics` 只放实测数值，单位单独给出。

## 身份与证据

- 有 `canonical_key` 时按它合并；没有时按 `identifiers`；再没有时保留论文内身份。不要用同名直接合并不同物种或不同编号参考的对象。
- 每条可发布资料必须有 PDF 页码和位置。缺证据的记录进入警告，不生成 Claim。
- 原文摘录作为定位线索，数值和条件仍需审核人对照原图或原表核对。
- 已有页面再次导入时保留标题、正文、人工笔记和链接；新结论按 Claim 合并。只批准部分 Claim 时，未选内容不写入正式页面。

## 从其他抽取格式迁移

服务器只接受 `tcode.paper-extraction/v1`。其他格式应在抽取工具或离线脚本中转换，不要把字段名写进 Wiki 服务端代码。转换后仍需保留 PDF 页码、位置和摘录，不能凭空生成证据。

## 离线验收

在仓库根目录运行，先安装开发依赖（`uv sync --locked --extra dev --extra desktop`、`npm --prefix web ci`、`npm --prefix desktop ci`）。选择一个尚不存在的输出目录；生成器不会覆盖旧文件。三个终端应使用同一份代码和相同的示例目录。

```sh
# 终端 1：生成合成文件，并启动临时工作区服务
.venv/bin/python -m scripts.tests.wiki_reader_sources /tmp/tcode-wiki-demo
.venv/bin/python -m scripts.tests.wiki_extraction_fixture

# 终端 2
TCODE_DEV_PROXY=http://127.0.0.1:8091 npm --prefix web run dev -- --host 127.0.0.1 --port 5189 --strictPort

# 终端 3
desktop/node_modules/.bin/electron desktop/scripts/wiki-extraction-test.cjs --example \
  /tmp/tcode-wiki-demo/reading.json /tmp/tcode-wiki-demo/reading.pdf
```

测试通过表示：从生成建议、批准所选，到在 Alpha 条目查看两项读数（24 和 36）、定位摘录并打开原文 PDF 均成功。最后在隔离的临时库中核对删除确认：空值或错误 ID 不能提交；输入 `reading` 后只删除「读物」及其页面，保留论文类型。此测试不评估模型从真实论文中抽取数据的准确率。结束后关闭前两个终端中的服务。
