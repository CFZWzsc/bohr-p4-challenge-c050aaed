# 科研阅读批注策展与回链检索技能（`scholar-margin-curator`）提交说明

## 好任务

科研人员在精读文献与整理调研资料时，往往在 PDF 双栏论文、Word 批注稿、Markdown 读书卡片、网页剪藏以及 JSON 导出的阅读记录之间来回切换。一旦批注被简单拷贝为扁平文本，就会立刻暴露出五类影响科研复现的痛点：第一，锚点脱节，双栏 PDF 被按横行串读或丢失页码与几何框，事后无法回到原句核对；第二，语义扁平化，高亮、下划线、删除线、页边短评与手写墨迹混为一谈，颜色标记被抹掉；第三，版本分裂，同一篇文献的草稿版、修订定稿与重复下载副本把批注拆得支离破碎；第四，知识图谱泛滥，仅因共享一个高频泛词就把无关笔记强行连边；第五，异常静默吞没，零字节、损坏包或纯扫描无文本层文档被悄悄跳过，甚至被模型凭空臆造内容。

本作品围绕上述真实科研资料治理场景，构建一套可独立离线运行、全流程留痕且支持第三方按哈希与定位器复跑验证的批注策展 Skill。无论输入是含多版本与异常文件的多文档工作单，还是带原生批注层的学术载体集合，系统都能在不改动任何源文件的前提下完成抽取、归并、沉淀与可信检索。

## 好作品

本提交包为完全独立构建的洁净室模块化中文架构（共 26 个纯 UTF-8 文本文件，零二进制载荷、零第三方强制依赖、零缓存残留），目录与职责划分清晰：

1. **核心领域引擎（`annot_curator/` 四大解耦模块）**：
   - `corpus_vault.py`：只读盘点器与无损归档引擎。按确定性字典序扫描目录树（不跟随符号链接、防目录深度与数量溢出），流式计算 64 位 SHA-256，识别零字节、损坏 JSON/DOCX/PDF、加密 PDF 与不受支持的旧版 `.doc`，将全部可读文件按原始字节复制到 `/app/output/vault_archive/` 并逐一验证 `src_sha256 == dst_sha256`。
   - `annot_parsers.py`：多载体批注分派器。遵循可选依赖隔离规范（`fitz`、`pypdf`、`yaml` 均包裹在 `try/except ImportError` 内），支持 PyMuPDF 原生 `page.annots()` 加双栏中线分栏词序重排、pypdf 次级回退与纯标准库 PDF 字典扫描；内置纯标准库 `zipfile + xml.etree.ElementTree` DOCX OOXML 批注区间与高亮/划线解析；支持 Markdown 内联高亮与页边标记、HTML 网页剪藏 `<mark>`/`<blockquote>`、JSON/JSONL 导出与 BibTeX/CSV 元数据抽取。凡遇无文本层或手写墨迹一律诚实写入 `quote=null` 并登记 `unresolved`。
   - `lineage_graph.py`：知识谱系与检索内核。通过路径压缩并查集（`DisjointCluster`）聚类精确重复副本与声明别名（全部保留不删除）；利用防环 Kahn 拓扑排序处理行政版本说明与修订标记，明确验证 `dag_acyclic` 并为同一文献族分配统一 `work_id`，同时严格保持各版本独立页码与引文（标明 `carried_forward` / `revised_in_newer_version` / `superseded`）；按中英双语线索词生成 1:1 结构化笔记与受控知识关联边（共享高区分词 `>= 2` 或 Jaccard `>= 0.15`，每条出边 `<= 3`），输出可编辑清单 `manifest.csv`、`annotations.jsonl`、`notes.jsonl`、`links.json`、`search-index.json`、`versions.json`、`operations.jsonl` 以及供模型单轮通读的中文简报 `curator_brief.md` 与 `verbatim_pool.txt`。
   - `contract_audit.py`：阶段二非阻塞审计与自动修复器。自动识别运行时 `output_contract`（兼容 dict / JSON Schema / list 形态与路径型产物声明），自动将误置于嵌套容器的契约键提升至根层、把 `status` 严格对齐到声明枚举（可读工单优先 `"answered"`）、对相似度 `>= 0.88` 的引文执行原文逐字对齐、在不破坏引文/哈希/坐标/路径的前提下将 `result.json` 无损压缩至 `22,528 B` 以内，并将风格类提示作为非阻塞警告输出。
2. **双入口 CLI 与渐进披露参考手册**：
   - `bin/annot_curator_cli.py` 提供 `harvest`、`audit --autofix` 与 `--selftest` 三个子命令；`scripts/run_skill_safe.py` 提供三态安全兜底入口（正常/缺失/空输入均返回退出码 `0` 与合法 JSON）。
   - `SKILL.md`（约 76 行自然中文）明确规定中文报告与逐字引文规范以及五步顺序单写节奏；配套 `references/` 下 4 份中文专题参考手册与 `samples/glacier_icecore_notes_demo/` 冰芯古气候 9 文档独立演示样例（含精确重复副本、v1→v2 版本取代、HTML 网页剪藏、损坏 JSON、零字节存根及库外拒答题）。

## 好效果

以下改进对照完全基于本地可复现工程验证与沙箱回放（不虚构任何未观测的外部评测分数）：

| 评估关注点 | 无 Skill 基础 Agent 常见风险 | `scholar-margin-curator` 工程保障 |
|---|---|---|
| PDF 与 DOCX 原生批注 | 仅提取平铺正文，丢失高亮颜色、坐标与 Word 批注锚点 | PyMuPDF 双栏词序重排 + 纯标准库 DOCX XML 区间匹配，手写与无文本层记 `quote=null` |
| 重复文件与跨版本谱系 | 重复下载割裂批注，或误删旧版、混淆定稿与草稿数值 | 并查集全保留去重 + 防环 Kahn 拓扑 DAG，`work_id` 关联而不篡改旧版页码 |
| 副本守恒与异常隔离 | 遗漏零字节/损坏文件，或凭文件名臆造正文与外部 DOI | 全量只读复制到 `vault_archive/` 并逐一核对 SHA-256；异常文件进隔离区附恢复方案 |
| 检索拒答与契约保真 | 强行作答语料外问题，或嵌套契约键、超 22 KiB 导致截断 | 库外查询显式标记 `NO_EVIDENCE_IN_CORPUS` 强制拒答；阶段二自动提升根键并无损压至 `<= 22,528 B` |
| 离线稳健性与可复用性 | 缺失可选库或空输入时崩溃非零退出 | 全可选依赖受 `ImportError` 保护；8/8 离线自检 + 三态冒烟全部退出码 `0` |

本地全套验证结果：内置 `--selftest` 8/8 通过（覆盖动态合成双栏带批注 PDF、DOCX OOXML 批注高亮、循环版本冲突阻断、嵌套键提升、引文自动对齐及 35 KB 膨胀 JSON 无损压至 `<= 22.5 KB`）；静态单包规范检查 `0` 错 `0` 警；正常/缺失/空输入三态冒烟 3/3 通过；16,384-token 本地沙箱全链路回放一次性产出完整中文策展报告、全部路径与清单产物及 `<= 22,528 B` 的 `"status": "answered"` 合法 `result.json`。
