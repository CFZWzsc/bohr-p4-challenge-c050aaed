---
name: scholar-margin-curator
description: 面向科研阅读资料库的离线批注提取、结构化笔记、版本谱系归并与原文回链检索技能。当工作单要求盘点多格式文献与笔记（PDF 原生批注、Word 修订批注与高亮、Markdown、HTML 网页剪藏、JSON 批注导出、BibTeX 书目）、无损保留源文件副本、隔离损坏或零字节文件并交付符合运行时 output_contract 的中文报告与 result.json 时触发。
---

# 科研阅读批注策展与回链检索工作流

本技能用于在只读输入目录下完成「全量盘点 → 批注锚定 → 版本谱系归并 → 笔记与关联入库 → 检索核验」完整闭环。全部输入文件严禁原地修改、删除或覆盖；缺失信息、损坏文件与库外提问均须如实披露，绝不臆造。

## 适用边界与语言规范

- **适用情形**：多载体科研阅读材料整理、PDF/DOCX/MD/HTML/JSON/BibTeX 批注抽取、重复下载去重与多版本关系梳理、异常文件隔离恢复以及带原文回链的工单问答。
- **不适用情形**：在线检索外部数据库、替作者撰写论文综述、对纯扫描件或手写墨迹执行无依据猜测识别、捏造私有 Zotero 链接或库外 DOI。
- **交付语言强制要求**：综合 Markdown 报告以及 `result.json` 中的摘要、分析结论、版本冲突说明、隔离恢复建议与拒答解释**必须使用自然中文撰写**；所有原文引文（`quote` / `verbatim_quote`）**必须原样逐字复制自源文档或逐字引文池**，保持原文语种、数字与标点不变。

## 按需查阅参考手册

仅在遇到对应边缘情形时读取 `references/` 下相关文档，无需全量预读：
- `references/extraction-anchors.md`：PDF 双栏坐标对齐、纯标准库 DOCX XML 批注与无文本层手写标记规则。
- `references/lineage-and-graph.md`：并查集精确去重、Kahn 有向无环图版本排序与知识关联防过连阈值。
- `references/retrieval-and-honesty.md`：倒排索引过滤维度、逐字回链纪律、库外问题诚实拒答与红线清单。
- `references/contract-and-audit.md`：运行时 `output_contract` 动态键镜像、状态枚举映射与 22 KiB 无损压缩机制。

## 五步标准执行顺序

请严格按以下五步顺序推进：**全程禁止读取 `/skills/weekly-skill/` 下的脚本源码、禁止在 `/app/work` 编写临时探查脚本或用 `python3 -c` / `find` / `ls` 反复查看目录，也不要在同一轮并行写入两份大文件（避免 16,384-token 响应截断）**：

### 第一步：运行离线策展采集引擎（`harvest`）
直接调用单条命令完成只读盘点、SHA-256 无损归档、多载体批注抽取、谱系归并与可编辑产物落地：
```bash
python3 -B /skills/weekly-skill/bin/annot_curator_cli.py harvest --input /input --work /app/work --output /app/output
```
该命令静默执行（全部可选库均受 `ImportError` 保护），自动在 `/app/output/` 写入 `vault_archive/` 逐字节校验副本以及 `manifest.csv`、`annotations.jsonl`、`notes.jsonl`、`links.json`、`search-index.json`、`versions.json`、`operations.jsonl`，同时在 `/app/work/` 生成已包含全量台账、笔记、关联与检索命中的精简中文简报 `curator_brief.md` 与 `verbatim_pool.txt`。

### 第二步：单轮集中读取运行简报与工单契约（读完即刻动笔）
使用 `read_file` 同轮读取 `/app/work/curator_brief.md` 与 `/app/work/verbatim_pool.txt`（必要时补充读取 `/input/case.json`）。两份文件已完备汇总全部哈希、批注、关联、隔离原因与逐字引文，**读完后严禁再做冗余探查，下一轮必须立刻执行第三步**。

### 第三步：独立写入中文知识策展报告（单次 `write_file`）
单独调用一次 `write_file` 写出 `/app/output/annotation-curation-report.md`（若 `output_contract` 声明了其他报告路径，按声明路径写入）。报告须用中文清晰覆盖五块内容：
1. **文件盘点与只读副本核验**：列出全部输入文件的载体、字节数、SHA-256 前缀、所属分桶与副本哈希一致性证明。
2. **多载体批注与锚点台账**：区分高亮、划线、页边批注、自由文本、手写墨迹与网页摘录，保留原始页码、几何框/行号/段落定位、颜色标记与提取后端；无文本层或手写标记标明 `quote=null` 而不做猜测。
3. **结构化笔记、知识关联与跨版本谱系**：按问题/方法/结论/可复用要点/待验证疑点归类并给出线索依据；说明并查集去重簇、Kahn DAG 无环拓扑顺序、`work_id` 跨版本批注承继或失效状态（不合并不同版本引文、不改写旧版页码）；仅记录满足阈值且每条最多 3 条出边的关联。
4. **异常隔离与可操作恢复路径**：列出零字节、损坏 JSON/DOCX/PDF、加密文件或纯扫描件的诊断详情与恢复步骤，严禁填造文本。
5. **工单检索回链与拒答说明**：按权威版本优先作答并披露旧版差异，每条论断附逐字引文与文件定位；对语料库无证据问题诚实拒答。

### 第四步：独立写入结构化结果 `/app/output/result.json`（单次 `write_file`）
在另一轮单独调用 `write_file` 写出 `/app/output/result.json`，满足以下硬性约束：
- **根键齐备**：`case_id` 与 `/input/case.json` 一致；`output_contract` 声明的全部键直接置于 JSON 根层，不得仅藏于嵌套对象中；核心主键不可为空，仅当真实隔离/冲突/重复数量为零时对应列表方可为 `[]`。
- **状态准确**：`status` 严格遵循运行时契约枚举，可读工单优先设为 `"answered"`（仅当契约明确限定其他成功词如 `"complete"` 时对应映射，绝不在健康输入下无故退化为 `"partial"`）。
- **引文与诚实**：所有引文字段直接复制自 `verbatim_pool.txt`；库外无证据问题必须标注 `"epistemic_status": "insufficient_evidence"` 且 `"citations": []`。
- **体积自律**：每条中文说明保持 1–2 句精炼表述，确保 `result.json` 原始 UTF-8 体积控制在 `22,528 B`（22 KiB）以内。

### 第五步：运行非阻塞终审修复器（`audit --autofix`）并收尾
执行阶段二核验命令：
```bash
python3 -B /skills/weekly-skill/bin/annot_curator_cli.py audit --input /input --work /app/work --output /app/output --autofix
```
审计器将自动提升误放嵌套层的契约键、对齐运行时 `status` 枚举、把相似度 `>= 0.88` 的引文对齐到原文逐字片段、校验声明路径文件非空，并在超出 `22,528 B` 时保护引文/哈希/坐标/路径实施 UTF-8 无损压缩；风格类提示仅作为非阻塞警告输出。当返回 `"ok": true` 后立即停止工具调用，向评审输出简明中文完成摘要。

## 绝对红线与异常退路

- **严禁编造**：禁止输出虚构的私有 `zotero://` 链接、未出现在输入语料中的外部 DOI、不存在的原论文 PDF 路径或编造的评测分数。
- **页码与定位守恒**：缺失页码写 `null`、缺失类型写 `unknown`、手写或无文本层批注写 `quote=null` 并登记 `unresolved`，严禁用出现顺序冒充页码或借相邻段落填充。
- **关联防过连**：仅当两条笔记共享高区分词 `>= 2` 个或 Jaccard `>= 0.15` 时建立知识边（每条最多 `3` 条出边），并在检索说明中交代召回不足与误召回应对措施。
- **输入异常退出码恒为 0**：当 `/input` 缺失、目录为空或 `case.json` 损坏时，工具链仍写出语法合法、状态诚实降级的 `result.json` 并以退出码 `0` 结束。

## 异常场景快速处置表

| 观测异常 | 规范处置动作 |
|---|---|
| 零字节 / 损坏 JSON / 损坏 DOCX 或 PDF | 逐字节归档至 `vault_archive/quarantine_unreadable/`，写明诊断与恢复路径，不臆造文本 |
| 加密 PDF / 无文本层扫描件 / 手写墨迹 | 保留原件副本并登记 `unresolved`（`quote=null`），不执行无依据 OCR 猜写 |
| 行政版本说明成环或同主干无标记冲突 | Kahn 排序阻断循环，双侧如实写入 `conflicts`，绝不强行覆盖或删档 |
| 工单查询超出语料证据范围 | 显式标注 `"epistemic_status": "insufficient_evidence"` 与 `"citations": []`，用中文诚实拒答 |

## 离线复现与自检命令

- 三态冒烟入口：`python3 -B /skills/weekly-skill/scripts/run_skill_safe.py --case /input/case.json --output /app/output/result.json`
- 内置 8 项离线自检：`python3 -B /skills/weekly-skill/bin/annot_curator_cli.py --selftest`

