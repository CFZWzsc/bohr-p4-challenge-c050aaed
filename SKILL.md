---
name: margin-lineage-keeper
description: 面向科研阅读批注整理、版本谱系维护与原文回链检索的离线工作流技能。当工单提供 PDF、DOCX、Markdown、HTML、JSON、CSV 或 BibTeX 等阅读资料，要求只读盘点文件与权限、抽取带页码坐标与颜色类型的批注、记录元数据出处与置信度、归并重复副本与多版本关系、隔离损坏或无文本层文件，并交付中文报告与契约齐全的 /app/output/result.json 时启用。
---

# 科研阅读批注整理、谱系维护与回链检索

本技能在只读 `/input` 上执行「盘点与无损复制 → 多载体批注与元数据抽取 → 去重与无环版本归并 → 结构化笔记与检索入库 → 契约终审收敛」闭环。原始文件全程不得修改、移动或删除；缺失页码、手写无文本层、损坏文件与库外提问必须如实披露，绝不凭空补造。

## 适用边界与参考手册

- **适用**：多格式文献批注锚定、元数据出处溯源、重复下载与版本链治理、异常隔离恢复以及带原文逐字回链的检索问答。
- **不适用**：联网查询外部数据库或 DOI、代替作者撰写文献综述、对纯扫描件或手写墨迹猜测 OCR 文本、虚构私有 Zotero 链接或库外原件路径。
- **按需查阅**（仅遇边缘情形时打开，无需预先通读）：
  - `references/anchors-and-lineage.md`：PDF 双栏分栏与无文本层规则、纯标准库 DOCX 解析、元数据置信度分级、精确去重与防环版本图。
  - `references/contract-and-gates.md`：运行时 `output_contract` 动态映射、状态枚举保真、数字与引文核验及 `22,528 B` 无损压缩。

## 五步精简执行规范

严格按以下五步顺序完成，**全程禁止执行 `ls`、`cat`、`wc`、`find`、`tail`、`python3 -c` 等零散探查命令，禁止读取 `/skills/weekly-skill/scripts/*.py` 或 `marginkit/*.py` 源码，且禁止在同一轮同时写入报告与 `result.json`**：

### 第 1 步：执行只读采集与谱系构建（`ingest`）
运行单条命令完成盘点、权限记录、SHA-256 无损副本复制、多载体批注抽取、元数据溯源、去重与版本 DAG 及检索索引落地：
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py ingest --input /input --work /app/work --output /app/output
```
该命令在健康输入下**不预先写出空的 `result.json`**，而是自动在 `/app/output/` 生成 `preserved_copies/` 校验副本与 `manifest.csv`、`metadata.json`、`annotations.jsonl`、`notes.jsonl`、`links.json`、`search-index.json`、`versions.json`、`operations.jsonl`，并在 `/app/work/` 生成单次即可完整通读、不会截断的中文总览 `/app/work/dossier.md` 与去重引文库 `/app/work/quotes_index.txt`。

### 第 2 步：单轮通读简报与引文库（读完立即动笔）
在同一轮并行调用 `read_file` 读取 `/app/work/dossier.md` 与 `/app/work/quotes_index.txt`。两份文件已完整汇总全部文件哈希、权限、元数据出处、批注锚点、版本拓扑、异常隔离、工单检索命中及运行时 `output_contract` 根键清单，**读完后直接进入第 3 步，不再做任何额外探查**。

### 第 3 步：独立写出中文策展复核报告（单次 `write_file`）
单独调用一次 `write_file` 写出 `/app/output/curation-report.md`（若 `output_contract` 声明了其他路径文件名，按声明文件名写入）。报告使用自然中文，依次覆盖：
1. **文件盘点、权限与只读副本核验**：逐项给出相对路径、载体、字节数、权限位、SHA-256 前缀、归档副本路径及源/副本哈希一致证明。
2. **多载体批注锚点与元数据出处**：区分高亮、划线、删除线、页边批注、自由文本、手写墨迹与网页摘录，保留原始页码、坐标/段落/行号与颜色；列出各文档元数据来源与置信度，缺失项标明 `null`/`unknown`。
3. **笔记结构化、受控关联与版本谱系**：展示 1:1 笔记分类线索与受控知识边（共享高区分词 `>= 2` 或 Jaccard `>= 0.15`，每条最多 `3` 出边）；说明精确重复簇（全保留不删除）、防环版本拓扑序（`dag_acyclic`）与跨版本 `work_id` 承继边界（绝不合并不同版本引文或改写旧版页码）。
4. **异常隔离与可操作恢复路径**：列出损坏、零字节、加密或无文本层文件的故障诊断与恢复步骤，零臆造正文。
5. **工单逐题回链答复与召回局限**：权威版本优先作答并披露旧版差异，每条论断附精确逐字引文与定位；对语料无证据问题诚实拒答，并说明离线倒排检索的召回不足与误召回应对。

### 第 4 步：独立写出结构化交付 `/app/output/result.json`（单次 `write_file`）
在下一轮单独调用 `write_file` 写出 `/app/output/result.json`，满足：
- **契约根键镜像**：`case_id` 与输入一致，`output_contract` 全部键直接置于 JSON 根层，不隐藏在嵌套子键下；核心主键必须有实质内容，仅当真实异常/冲突/重复为零时对应列表可为 `[]`。
- **状态准确**：严格匹配 `output_contract["status"]` 声明枚举，健康可读工单优先设为 `"answered"`（仅当契约明确限定其他成功词如 `"complete"`/`"success"` 时对应映射，**严禁在正常案例下无故降级为 `"partial"`**）。
- **逐字与数字守恒**：所有引文字段直接原样复制自 `/app/work/quotes_index.txt`（保留原语种、数字与标点），论断中的全部数据数字须可在引文或原文中核对；库外无证据问题标 `"epistemic_status": "insufficient_evidence"` 且 `"citations": []`。
- **体积自律**：中文说明保持每条 1–2 句精炼表达，使 `result.json` 原始 UTF-8 体积控制在 `22,528 B` 以内。

### 第 5 步：执行非阻塞终审收敛（`finalize --autofix`）并结束
运行单条终审命令：
```bash
python3 -B /skills/weekly-skill/scripts/run_skill_safe.py finalize --input /input --work /app/work --output /app/output --autofix
```
终审器恒返回退出码 `0`：自动将误放嵌套层的契约键提升至根层、对齐运行时 `status` 枚举、补齐缺失契约键或声明路径文件、将相似度 `>= 0.88` 的轻度偏差引文对齐至原文逐字片段、复核数字依据与 `/input` 运行前后哈希零改动，并在超 `22,528 B` 时保护全部引文、哈希、坐标与路径实施无损压缩。看到 `"ok": true` 后**立即停止工具调用**，返回简明中文摘要。

## 核心红线与异常退路

- **严禁编造**：绝不输出私有 `zotero://` 链接、语料外 DOI、不存在的原始 PDF 路径或编造评测分数；页码缺失记 `null`（严禁用序号冒充），类型缺失记 `unknown`，手写/无文本层记 `quote=null` 进 `unresolved`。
- **输入异常恒安全**：当 `/input` 缺失、目录为空或 `case.json` 损坏时，工具链仍写出语法合法、状态诚实降级的 `result.json` 并以退出码 `0` 结束。
- **离线自检与三态冒烟**：`python3 -B /skills/weekly-skill/scripts/run_skill_safe.py --selftest`（6 项内置离线自检）；三态入口 `python3 -B /skills/weekly-skill/scripts/run_skill_safe.py --case /input/case.json --output /app/output/result.json`。
