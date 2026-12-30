# 科研阅读批注策展与版本谱系回链技能（`corpus-marginalia-lineage-curator`）提交说明

## 好任务

科研团队在长期追踪领域文献时，高亮、下划线、删除线、页边短评、网页剪藏与读书笔记往往分散在 PDF、Word、Markdown、HTML、阅读器 JSON/JSONL 导出、CSV 与 BibTeX 等异构文件中。一旦简单摘录为平面文本，五类关键科研可复核性问题便会集中爆发：

1. **来源锚点断裂**：脱离原始文件后页码、坐标框、段落号与双栏阅读顺序丢失，事后写作或核查疑点时无法回到原文复核。
2. **标注语义抹平**：高亮、下划线、删除线、页边批注与手写墨迹被混作一类，颜色信息与批注评语被丢失或主观臆测。
3. **跨版本与重复分裂**：同一文献的初稿版、校准定稿版与重复下载副本并存时，批注被拆散或被误删，旧版过时指标容易冒充定稿数据。
4. **知识网络失真**：仅因共享一个高频泛词就把无关笔记强行连边，或者缺乏诚实拒答边界而对语料库外实体强行臆造回答与外部 DOI。
5. **异常静默吞没**：零字节存根、截断损坏的 JSON/DOCX/PDF、加密文档或无文本层扫描件被悄悄忽略，且缺少运行前后哈希守恒记录供他人复跑核对。

本技能直面上述痛点，提供一套完全离线、只读留痕、契约保真且可独立复跑核验的科研阅读批注策展与谱系回链方案。

## 好作品

本提交包采用纯 UTF-8 文本的洁净室模块化架构（共 25 个文件，零二进制载荷、零字节码残留、零强制第三方依赖），由三层有机协同组成：

1. **四模块离线核心引擎（`annot_lineage_engine/`）与统一 CLI（`scripts/run_skill_safe.py`）**：
   - `carrier_harvester.py`：确定性只读盘点与多载体采集层。拒绝跟随符号链接，显式记录目录深度（24 层）、文件数（400 个）与单文件读取上限（文本 `4 MiB` 标 `read_truncated=true` 并排除判重），流式计算 SHA-256 并逐字节校验复制至 `preserved_copies/`。同步解析 Markdown（`==...==`、`[Type|Color]`、`【批注：...】`、`> 引用` 及头信息互不覆盖）、纯标准库 `zipfile + ElementTree` 读取 DOCX OOXML（相邻同样式运行合并提取 `w:highlight`/`w:u`/`w:strike` 及 `w:commentRangeStart`/`End` 批注）、受 `ImportError` 保护的 PyMuPDF 双栏分栏 PDF 与 `pypdf`/标准库 `/FlateDecode` 回退（手写 `Ink` 与无文本层诚实置 `quote=null` 入 `unresolved`），以及 JSON/JSONL/HTML/CSV/YAML/BibTeX。
   - `dag_reconciler.py`：谱系防环与只读守恒审计层。基于完整非截断 SHA-256 聚类精确重复副本并全部保留不删除；融合显式 `Supersedes`/`administrative_notes` 与保守主干修订规则构建有向版本图，同步运行三色深度优先搜索与最小堆 Kahn 拓扑排序严格验证无环性，自动拦截循环声明与无标记同主干歧义（`stem_ambiguity`），同时避免对多条目 `.bib` 书目误报冲突；在运行前后执行双次 SHA-256 快照比对以证明 `source_mutation: "none"`。
   - `quote_coalescer.py`：同源并查集归并、结构化笔记与诚实检索层。路径压缩并查集仅在同文件或同哈希副本内融合重叠引文，绝不跨版本合并或篡改旧版页码，并为每条笔记计算跨版本承继状态（`version_continuity`）、声明式分类依据（`category_basis`，准确区分定稿校准结论与未解疑点）与受控知识关联边（共享高区分词 `>=2` 或 `Jaccard >= 0.15`，单笔记出边 `<=3`）；输出含 `note_lookup`、六维过滤与召回诊断的多维 `search-index.json`，在工单问答中严格执行权威定稿优先、历史旧版透明披露与库外实体 `NO_EVIDENCE`（`insufficient_evidence` + `citations: []`）拒答。
   - `ledger_verifier.py`：运行时契约终审与无损压紧层。动态兼容键值字典（含中文 `（object）`/`（array[object]）` 提示）、路径型声明（`type:"path"`）、JSON Schema（`properties+required`）与列表四种 `output_contract` 形态；自动落盘 `manifest.csv`、`metadata.json`、`annotations.jsonl`、`notes.jsonl`、`links.json`、`search-index.json`、`versions.json`、`operations.jsonl`、`run-review.md` 及契约声明报告路径；`finalize --autofix` 负责根键提升、状态枚举精准映射（健康工单按契约优先 `"answered"`/`"complete"`）、`>=0.88` 近似引文逐字对齐、私有 `zotero://` 与外部 DOI 红线审计，以及严格保护引文/哈希/坐标/路径的四阶无损压缩（控制在 `19,000 B` UTF-8 以内）。
2. **结构化操作手册与按需参考指南**：
   - `SKILL.md` 完整界定适用与排除边界、六项守恒底线、运行时契约同义映射表、五步单写执行节奏（避免 16,384-token 单轮截断）、七项交付核验门及异常降级矩阵。
   - `references/` 提供 4 份专题参考手册（`carrier-anchors-spec.md`、`lineage-graph-rules.md`、`retrieval-evidence-policy.md`、`contract-audit-protocol.md`），按需查阅降低上下文负载。
3. **独立合成演示样例（`examples/abyssal_coral_annotations_demo/`）**：
   - 提供全新的深海冷水珊瑚（*Lophelia pertusa*）9 文档纯文本合成接口案例（含精确重复副本、`v1 -> v2` 校准取代与承继疑点、多载体 JSON/HTML/BibTeX、损坏 JSON 与零字节存根、以及库外火星问题拒答用例），附 `examples/README.md` 复现命令，明确标明为合成演示而非正式考题。

## 好效果

以下工程对照全部源自本地离线复现测试与三态冒烟核验（不虚构任何未观测的线上评测分值）：

| 关键工程维度 | 通用推理直接处理的典型隐患 | 本技能可核验工程保障 |
|---|---|---|
| 多载体锚点与 DOCX/PDF 解析 | 丢失高亮色彩、拆分 OOXML 连续运行、双栏串行或臆造手写 OCR | 同段落同样式运行自动合并（高亮/下划线/删除线）+ 双栏坐标裁剪 + 手写/无文本层诚实置 `quote=null` |
| 重复归并与版本防环 | 重复副本割裂批注、误删旧版、或旧版初测值覆盖定稿结论 | SHA-256 零删除重复簇 + 三色 DFS 与 Kahn 拓扑双检环 + `work_id` 与 `version_continuity` 承继标注 |
| 异常隔离与只读守恒 | 静默跳过损坏/零字节文件或意外改动输入目录 | 全部可读件逐字节复制校验 SHA-256；损坏/零字节/加密件入隔离台账附恢复路径；双次快照证明 `source_mutation: "none"` |
| 契约保真与诚实拒答 | 嵌套契约键、遗漏路径报告、`result.json` 膨胀截断或强答库外题 | 动态支持 4 种契约形态与 `type:"path"`；自动对齐逐字引文并压至 `<=19,000 B`；库外实体强制 `insufficient_evidence` + `citations: []` |
| 离线健壮性与可复用性 | 缺少可选库或空输入崩溃，或无示例难以复跑 | 全可选依赖受 `ImportError` 保护；内置 11 项 `--selftest` 全通过；三态（多套正常样例/缺失目录/空 `{}`）均退出码 `0` 并产出合法 JSON |
