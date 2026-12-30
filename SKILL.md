---
name: corpus-marginalia-lineage-curator
description: 科研阅读资料库只读批注提取、结构化笔记沉淀、版本谱系防环校验与原文回链检索工作流。处理 PDF、Word（.docx）、Markdown、纯文本、HTML 网页剪藏、JSON/JSONL 导出、CSV/TSV、YAML 侧车及 BibTeX 混合语料，无损校验 SHA-256 副本并隔离损坏或零字节异常件，按运行时 output_contract 交付自然中文策展报告、全套可编辑台账与紧凑 /app/output/result.json。
---

# 科研阅读批注策展与版本谱系回链规程

## 适用场景、排除边界与交付语种

本规程将零散阅读痕迹转化为**可核验、可回链、可复跑**的知识资产，覆盖多载体批注提取、结构化笔记、受控知识关联、倒排与多维检索、只读盘点、重复与版本谱系、异常隔离恢复及带溯源的工单问答。

- **适用情形**：输入含多格式文献摘录、阅读器导出件、网页剪藏、别名表与行政版本说明，要求在不改动源文件的前提下输出清单、批注、笔记、关联、检索与契约完整的结构化结果。若材料缺正文锚点或仅要求诊断异常，须逐条报出文件定位与原因，不整段改写，不凭文件名臆造正文。
- **不适用情形**：联网查外部数据库或补 DOI/作者/期刊；替作者做学术写作或内容评判；制定机构归档制度；对手写墨迹或无文本层扫描件做猜测 OCR；原地修改、移动或删除输入文件。
- **交付语种纪律**：综合报告与 `result.json` 中的摘要、分析、修订原因、恢复步骤与拒答解释**统一采用自然中文**；所有原文引文（`quote` / `verbatim_quote`）**原样逐字复制自源文档或逐字引文池**，保持原始语种、数字、单位、不等号与标点不变。

## 只读守恒与证据底线（六项硬约束）

| # | 守恒维度 | 强制底线 |
|---|---|---|
| 1 | 输入零变动 | 运行前后 `/input` 全部文件的 `size`、`mtime` 与 64 位 `sha256` 恒等（`source_mutation: "none"`），可读件复制至 `/app/output/preserved_copies/` 并校验哈希一致 |
| 2 | 重复件零删除 | 字节一致的重复副本全部保留并登记重复簇，严禁删档；`0` 字节文件永不参与判重 |
| 3 | 证据可回查 | 批注按 `source_file` + `locator`（`page:N;rect:...` / `para:N` / `line:N`）回查；笔记按 `annotation_ids` 回查；关联边按 `shared_terms` 与 `jaccard` 复算 |
| 4 | 缺失留空 | 缺页码写 `null`、缺类型记 `unknown`、缺颜色写 `null`、手写或无文本层置 `quote=null` 入 `unresolved`；**绝不用顺序号冒充页码** |
| 5 | 引文逐字 | 非空 `quote`/`verbatim_quote` 必为原文逐字片段，禁止改写、拼接非相邻段或借邻段填充；评语 `margin_note` 与引文分字段存 |
| 6 | 跨版本不串味 | 同文献多版本共享 `work_id` 并记 `version_continuity`（`authoritative`/`carried_forward`/`revised_in_newer_version`/`superseded`），但**严禁合并跨版本引文或改写旧版页码** |

## 运行时契约对齐与键位映射

`/input/case.json` 中的 `output_contract` 是唯一权威，禁止硬编码字段名。解析器同步兼容四种结构：键值说明字典（含中文括号容器提示如 `（object）`/`（array[object]）`/`object 或 array[object]`）、路径型声明（`{"type": "path", "value": "annotation-curation-report.md"}`）、JSON Schema（`properties` + `required`）及列表/包装结构（`fields` 或 `name`/`key`/`field`）。

- **根层镜像与类型保真**：`case_id`、`status` 与全部契约键直接置于 `result.json` 顶层，绝不藏在 `result`/`data`/`output` 子对象内；对象给对象、数组给数组、路径给相对路径且磁盘文件非空。
- **状态枚举映射**：自动对齐 `output_contract["status"]` 枚举。健康语料完成盘点与问答、DAG 无环且异常件已无损隔离并附恢复步骤时，优先映射 `"answered"`（无此枚举时用 `"complete"`/`"success"`），**严禁无故降级 `"partial"` 或输出防御性免责套话**。存在版本环路、无文本层未解锚点或未隔离跳过时标 `"partial"`；输入缺失或空 `{}` 标 `"insufficient_input"`（或对齐 `"insufficient_evidence"`）；`case.json` 损坏标 `"failed"`。

| 契约键位同义组 | 对应填充内容 |
|---|---|
| `*_path` / `type:"path"` | 声明的报告相对路径（默认 `curation-report.md`），对应文件须真实存在且非空 |
| `vault_file_inventory` / `manifest` / `files` | 盘点台账：路径、载体、字节、权限、SHA-256、副本校验、`work_id`、`version_role`、状态 |
| `annotation_and_note_ledger` / `structured_knowledge_notes` / `notes` | 1:1 结构化笔记（`note_id`、`annotation_ids`、`category`、`category_basis`、`version_continuity`、`locator`、`verbatim_quote`）与关联摘要 |
| `annotations` / `highlights` / `marks` | 保留原类型与色彩的批注锚点（`highlight`/`underline`/`strikeout`/`squiggly`/`margin_note`/`free_text`/`handwritten_ink`/`blockquote`） |
| `duplicate_and_version_lineage` / `version_conflicts` / `versions` | 重复簇（全保留）、别名、Kahn 拓扑序、`dag_acyclic` 校验、取代边与数值修订差异、冲突表 |
| `quarantine_and_recovery` / `skipped` / `unresolved` | 损坏/零字节/加密/无文本层/符号链接/超限隔离诊断、副本路径与恢复指引（无异常时诚实置 `[]`） |
| `retrieval_qa_results` / `queries` / `questions` / `answers` | 权威定稿优先答复、旧版草稿披露与逐字引用；库外题严格标 `insufficient_evidence`、`NO_EVIDENCE`、`citations: []` |
| `links` / `search_index` / `metadata` / `operations` | 受控知识边、多维倒排索引（含 `note_lookup` 与召回说明）、带出处与置信度元数据、递增操作日志 |
| `verification_and_audit_summary` / `verification` / `evidence` | 只读哈希校验率、DAG 无环、截断读取字节数、检索局限与结构化不确定性条目 |

## 产物布局、参考手册与合成样例

- **核心产出**：输入只读 `/input`；中间工作区 `/app/work/`（`dossier.md`、`quotes_index.txt`、`input_snapshot.json`）；最终交付 `/app/output/`，含紧凑 `result.json`（`<= 19,000 B`）、中文报告（`curation-report.md` 及声明的 `*_path` 文件）、`run-review.md`、`preserved_copies/`、`manifest.csv`、`metadata.json`、`annotations.jsonl`、`notes.jsonl`、`links.json`、`search-index.json`、`versions.json`、`operations.jsonl`。
- **按需查阅参考手册**（遇到边缘情形再读，无需启动全读）：
  - `references/carrier-anchors-spec.md`：PDF 双栏与 `Quad`/`Rect` 裁剪、手写 `Ink`、纯标准库 DOCX OOXML 高亮/下划线/删除线/批注、JSON/JSONL/YAML/HTML/BibTeX 及扫描上限。
  - `references/lineage-graph-rules.md`：并查集同源去重、3-Color DFS + Kahn 拓扑检环、`stem_ambiguity` 阻断、`version_continuity` 与关联阈值。
  - `references/retrieval-evidence-policy.md`：倒排过滤、权威优先问答、三态证据（`reported`/`not_reported`/`not_applicable`）、库外拒答与 DOI / `zotero://` 红线。
  - `references/contract-audit-protocol.md`：四形态契约解析、根键提升、状态映射、`>=0.88` 引文对齐与 `<=19,000 B` 四阶无损压紧。
- **合成接口演示**：`examples/abyssal_coral_annotations_demo/`（附 `examples/README.md`）提供 9 文档冷水珊瑚纯文本合成样例与复现命令（明确为接口示意，非正式案例）。

## 标准五步执行节奏（严控 5–8 轮）

**执行禁令**：禁止读取本技能 `scripts/` 与 `annot_lineage_engine/` 源码，禁止编写临时探查脚本或用 `find`/`ls` 反复扫盘，**禁止在同一轮并行写两份大文件**（规避 16,384-token 单轮响应截断）。

### 第一步：离线只读采集与谱系建模（`harvest`）
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py harvest --input /input --work /app/work --output /app/output
```
静默完成全量 SHA-256 盘点、副本校验、多载体抽取、同源并查集去重、`Supersedes` 防环拓扑分析、笔记关联与检索初稿，写出全套台账与 `/app/work/dossier.md`、`/app/work/quotes_index.txt`（stdout `<= 2 KB`）。

### 第二步：单轮通读简报与工单契约
同轮并行读取 `/app/work/dossier.md`、`/app/work/quotes_index.txt` 与 `/input/case.json`（按需附读 `/input/task.md`），读完立即进入第三步。

### 第三步：独立写入中文策展报告（单次 `write_file`）
单独调用 `write_file` 写出契约声明路径报告（如 `/app/output/annotation-curation-report.md`，默认 `/app/output/curation-report.md`），用自然中文覆盖五块内容：① 文件盘点、权限、SHA-256 与副本一致性；② 多载体批注类型、色彩与锚点定位；③ 结构化笔记依据、受控关联、零删除重复簇与无环谱系（`authoritative`/`duplicate_of_authoritative`/`superseded` 及 `version_continuity`）；④ 异常隔离诊断与恢复步骤；⑤ 权威优先问答、旧版差异披露与库外拒答。

### 第四步：独立写入紧凑 `/app/output/result.json`（单次 `write_file`）
另一轮单独调用 `write_file` 写出 `/app/output/result.json`：`case_id`、诚实 `status` 与全部契约根键齐全且类型准确；所有引文原样复制自 `quotes_index.txt`；权威定稿与旧版披露分明；库外题严格标 `"epistemic_status": "insufficient_evidence"`、`"verdict": "NO_EVIDENCE"` 与 `"citations": []`；UTF-8 体积控制在 `19,000 B` 内。

### 第五步：运行终审自修器（`finalize --autofix`）并收尾
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py finalize --input /input --work /app/work --output /app/output --autofix
```
复核 `/input` 双次哈希零变动、同步声明报告与 `run-review.md`、提升误嵌套根键、校准状态枚举与容器类型、补齐查询与拒答、将 `>=0.88` 引文对齐回逐字原文、执行外部 DOI 审计并无损压回 `19,000 B` 内。stdout 出现 `"ok":true` 后立即结束调用并汇报简洁中文总结。

## 交付前七项核验门（记入 `verification.checks`）

1. **契约与体积**：`result.json` 合法且 `<= 19,000 B`，`case_id` 一致，契约根键齐全无占位，声明 `*_path` 文件真实非空，无密钥或私密路径。
2. **锚点回溯**：每条批注含 `source_file` 与精确 `locator`，缺页码写 `null` 而非顺序号；抽检多条可回到原文具体位置。
3. **引文逐字**：非空 `quote`/`verbatim_quote` 为原文逐字片段；无文本层或手写置 `quote=null` 进 `unresolved`。
4. **类型与色彩**：高亮/下划线/删除线/波浪线/页边批注/自由文本/手写/引用分明保留原类型与原颜色，缺失记 `unknown`/`null`。
5. **笔记与数值守恒**：每条笔记带 `annotation_ids` 与非空 `category_basis`（`recalibrated` 定稿不误归 `open_doubt`），数字与单位皆可回查。
6. **关联与检索边界**：每条边满足共享高区分词 `>=2` 或 `Jaccard >= 0.15` 且出边 `<=3`；`search-index.json` 含 `note_lookup`、多维过滤与召回局限说明。
7. **只读与防环**：`manifest.csv` 与盘点逐行一致，重复簇同 `sha256` 全保留，版本链异 `sha256` 且 `dag_acyclic=true`，多条目 `.bib` 不误报冲突，`source_mutation == "none"`。

## 异常模式与降级处置矩阵

| 异常情形 | 规范处置动作 |
|---|---|
| 零字节 / 损坏 JSON / 损坏 DOCX 或 PDF | 保留原始字节至 `preserved_copies/`，登记诊断与恢复步骤，不臆造文本 |
| 加密 PDF / 无文本层扫描件 / 手写 `Ink` | 保留原件副本，批注置 `quote=null` 入 `unresolved`，严禁 OCR 猜写 |
| PDF 双栏串读或锚点漂移 | 先按中线分栏再按 `Quad`/`Rect` 裁剪；对齐失败置 `quote=null` 入 `unresolved` |
| 旧版 `.doc` / 符号链接 / 空目录 / 超限大文件 | 不跟随符号链接；`.doc` 记 `unsupported_extension`；超 `4 MiB` 标 `read_truncated=true` 并排除判重 |
| 版本成环 / 同主干歧义 / 元数据冲突 | 3-Color DFS + Kahn 阻断环路标 `partial`；无标记异哈希记 `stem_ambiguity`；多条目 `.bib` 不误报 |
| 单一泛词共现或语料外提问 | 单词不连边并说明无边不代表无关；库外提问强制 `insufficient_evidence` + `citations: []` |
| 缺少可选库或 `case.json` 缺失/空/损坏 | 可选库受 `ImportError` 保护回退标准库；异常输入仍输出合法降级 `result.json`，退出码 `0` |
| 预算逼近上限（接近 58 次调用或 800 秒） | 停止扩展，优先确保契约根键、清单、批注、哈希与报告完整落盘并如实汇报范围 |

## 确定性、离线依赖与安全复现入口

- **确定性与预算**：预算 64 次调用 / 900 秒 / 单次响应 16,384 tokens；路径升序扫描、确定性编号（`A0001`/`Q0001`/`N0001`/`W0001`）、`operations.jsonl` 无 wall-clock 递增序号，同输入重复运行结论恒定。
- **离线依赖**：核心仅用 Python 3.10+ 标准库且禁写字节码（`-B`）；可选 `fitz`/`pypdf`/`yaml` 均受 `try/except ImportError` 保护并自带标准库回退。
- **三态安全直跑**（覆盖正常、缺失、空目录三态，退出码恒为 `0`）：
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py --case /input/case.json --output /app/output/result.json
```
- **内置 11 项离线自检**：
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py --selftest
```
