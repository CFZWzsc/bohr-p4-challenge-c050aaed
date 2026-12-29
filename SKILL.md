---
name: literature-annotation-lineage-curator
description: 面向多载体科研批注整理与版本谱系维护的离线确定性工具流。只读解析 Markdown、文本、JSON、CSV、HTML、BibTeX、DOCX 与 PDF 中的高亮、颜色标签、页边批注及头信息元数据，借助并查集归并同源冗余引文并运行有向无环图拓扑校验，交付严格遵循运行时 output_contract 的紧凑 result.json 与可复核谱系档案。
---

# 文献批注谱系策展规程

## 交付契约与目录约定
- **只读输入**：`/input/case.json`（含 `case_id`、`output_contract` 及可选 `queries`/`administrative_notes`）、`/input/task.md` 与全部语料目录；运行前后必须保持所有输入字节与 SHA-256 摘要零改动（`source_mutation: "none"`）。
- **工作区与主产物**：中间简报写入 `/app/work/`（`dossier.md`、`quotes_index.txt`、`input_snapshot.json`）；最终交付写入 `/app/output/`，核心文件包括紧凑 `result.json`（原始 UTF-8 体积不超过 `18,000 B`）、`curation-report.md`、`preserved_copies/`（SHA-256 一致性副本）及 `manifest.csv`、`metadata.json`、`annotations.jsonl`、`notes.jsonl`、`links.json`、`search-index.json`、`versions.json`、`operations.jsonl`。
- **契约根键保真**：`case_id`、`status` 以及 `output_contract` 声明的每个字段（例如 `vault_file_inventory`、`structured_knowledge_notes`、`version_conflicts`、`retrieval_qa_results`）均须直接置于 `result.json` 顶层，且严格遵守契约规定的数组/对象/字符串类型。
- **状态枚举与三态证据**：
  - `status` 取值受限于 `complete` / `partial` / `insufficient_input` / `failed`（若 `output_contract` 显式给出枚举则自动对齐）；语料完整可解且无跳过/环路/未解决项时**必须**标 `complete`，严禁无故降级为 `partial` 或输出免责套话。
  - 证据严格区分三态：`reported`（必具 `source_file` + `locator` + 逐字 `verbatim_quote`）、`not_reported`（语料无据时诚实标 `insufficient_evidence` / `NO_EVIDENCE` 且 `citations: []`）、`not_applicable`。

## 多载体解析与谱系护栏
| 维度 | 强约束规则 |
|---|---|
| 标记并存 | 同步解析 `==...==` 内联高亮与 `[Type\|Color]` 颜色批注，二者互不覆盖；保留原始颜色与页码（无页码填 `null`，绝不用序号冒充） |
| 办公与 PDF | 标准库 `zipfile + ElementTree` 解析 DOCX `word/comments.xml` 与高亮；PDF 优先双栏分栏读取并按注释坐标裁剪，无文本层只记 `unresolved` 不做 OCR 猜测 |
| 元数据溯源 | 提取 `Key:Value` / Frontmatter / `core.xml` / 文件名线索并逐项标注来源与置信度，禁止联网补 DOI 或输出 `zotero://` 链接 |
| 去重与谱系 | 并查集仅归并同文件或同 SHA-256 副本内的重叠引文，跨版本严禁混并；重复文件全部保留；`Supersedes` 图跑三色深搜与 Kahn 拓扑检环 |
| 关联与检索 | 笔记必带 `category_basis`；关联边须满足共享高区分词 `>=2` 或 Jaccard `>=0.15` 且出边 `<=3`；问答以权威版为主并披露被取代旧版，无据问题诚实拒答 |

## 标准四步闭环（严控 5–8 轮完成）
**硬性禁令**：禁止读取、grep、cat 或检查本技能 `scripts/` 与 `annot_lineage_engine/` 的 Python 源码，亦避免运行零散目录探查命令；严格按下列四步执行：

### 步骤一：执行只读采集与谱系建模（`harvest`）
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py harvest --input /input --work /app/work --output /app/output
```
该命令在只读模式下完成全量字节哈希留档、副本验证拷贝、多载体批注与头部元数据提取、同源并查集去重、`Supersedes` 防环拓扑分析、笔记关联与检索初稿，并按契约声明自动落盘报告路径文件，stdout 仅输出不超过 `2 KB` 的 JSON 摘要。

### 步骤二：并行查阅简报与逐字引文库
同轮并行读取 `/app/work/dossier.md`、`/app/work/quotes_index.txt` 与 `/input/case.json`（按需附读 `/input/task.md`）。简报涵盖全库哈希、权限模式、批注色彩与定位锚点、版本拓扑角色、异常清单及逐题检索证据，通读后直接撰写交付文件。

### 步骤三：分轮写入中文报告与精准 `result.json`
1. 单独写入契约声明的报告文件（如 `output_contract` 中 `curation_report_path` 指定的文件，默认 `/app/output/curation-report.md`），用简明中文汇总：文件盘点与副本哈希一致性、批注类型/色彩/定位锚点、结构化笔记分类依据与受控关联边、重复簇保留与防环版本谱系（区分 `authoritative`、`duplicate_of_authoritative` 与 `superseded` 角色）、异常隔离恢复方案以及逐题检索答复与旧版披露。
2. 随后单独写入 `/app/output/result.json`：核对并完善全部检索问答条目（从 `dossier.md` 与 `quotes_index.txt` 原样复制逐字引文，汇总权威定稿的多项数值与修正原因，对语料外问题严格保留 `insufficient_evidence` 与 `citations: []`），确保所有契约根键、`*_path` 路径字面值及 `object`/`array[object]` 容器类型零错位，整体 UTF-8 体积控制在 `18,000 B` 内。

### 步骤四：自动核验与收敛收尾（`finalize --autofix`）
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py finalize --input /input --work /app/work --output /app/output --autofix
```
终审器核查 `/input` 哈希零变更、镜像补齐全部契约声明的报告路径文件，自动提升误嵌套契约键、校正容器类型与 `status` 枚举（支持 `answered`/`complete` 等）、对齐漏填查询与无据拒答、将 `>=0.88` 近似引文校准回逐字原句，并在超限时无损压回 `18,000 B` 以内。stdout 出现 `"ok":true` 后立即停止工具调用并汇报简洁中文总结。

## 异常处理与离线自检
- **受损/无文本/环路隔离**：损坏 JSON/DOCX/PDF、零字节文件、加密 PDF、无文本层扫描件及版本循环边均记录诊断与恢复步骤，保留原始字节副本不编造内容。
- **单步直跑与三态兜底**：输入缺失、目录为空或 `case.json` 损坏时，使用 `--case <path> --output <result.json>` 同样以退出码 `0` 输出合法降级 `result.json`：
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py --case /input/case.json --output /app/output/result.json
```
- **内置离线自检**：
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py --selftest
```
- **最小调用示意（示例格式，非正式结果）**：给定含 `v1`/`v2` 修订文档与检索工单的目录，先跑 `harvest` 生成简报，再撰写报告与 `result.json`，最后运行 `finalize --autofix` 即可确认 `dag_acyclic: true`、`source_mutation: "none"` 及契约键完备。
