# 科研阅读批注策展与版本谱系回链技能（`corpus-marginalia-lineage-curator`）提交说明

## 一、科研场景痛点与分轮洁净室架构升级

科研人员长期积累的文献阅读痕迹——涵盖 PDF 注释、Word（`.docx`）高亮与批注、Markdown 摘录、HTML 网页剪藏、JSON/JSONL 阅读器导出、CSV/TSV 表格、YAML 侧车与 BibTeX 书目——往往分散在多级目录与多版本草稿中。直接由大语言模型单轮解析原始文件或纯模板脚本机械拼接报告，容易面临五类顽疾：

1. **原文定位断裂**：脱离原始文件后页码、几何框、段落与双栏阅读序丢失，疑点核对难以回到原句。
2. **标注类型与原色混同**：高亮、下划线、删除线、页边评注与手写墨迹被合并，原始色彩信息遗失。
3. **重复与版本演进串味**：重复副本被误删，或已取代草稿数值冒充定稿结论，缺乏清晰的版本演进剖析。
4. **模板腔或幻觉失守**：纯确定性模板输出缺乏连贯的学术知识综合；而缺乏硬校验的自由写作则容易引入库外 DOI、数字漂移或占位残留。
5. **超长响应截断**：单次写入超大 JSON 或长篇报告极易触发 16,384-token 上限截断。

为此，本版本全面升级为**三步洁净室增量精炼架构**：
- **Step 1（`prepare` 确定性基线全量交付）**：只读计算全量 SHA-256 与无损副本校验，完成多载体解析、并查集零删除去重、3-Color DFS + Kahn 防环拓扑与隔离诊断，**立即产出完整正态 `result.json`（`<= 16,500 B`，`"answered"` / `"completed"`）、单一声明主报告与全套 10+ 伴随台账**，同步写出状态快照 `/app/work/lineage_state.json` 及 `<= 6,000 B`/片的总览索引 `/app/work/lineage_index.md` 与全量详单分片 `/app/work/lineage_chunk_01.md`..。
- **Step 2（通读分片与可选学术精炼）**：读取索引与全部分片详单，无损掌握全部原文逐字引文、版本数值变更、隔离诊断与每道检索题的证据门控锁定状态；可选写出紧凑 JSON `/app/work/lineage_synth_payload.json`（目标 `4,000–6,500 B`，上限 `<= 10,500 B`，按 `citation_note_ids` 自动回填精确逐字原文并支持稀疏 `note_syntheses` 继承）与自然中文报告 `/app/work/lineage_curation_report.md`（目标 `5,000–7,000 B`，上限 `<= 10,500 B`）。
- **Step 3（`finalize --autofix` 确定性守恒终审与无损保底）**：非阻塞核验逐字引文对齐（`>= 0.88`）、外键完整、数字/单位/不等号/否定极性守恒、零外部 DOI/私有 URI/免责套话/占位残留及输入双次 SHA-256 零变动，单条违规精准回退至基线；若 Step 2 精炼文件缺失、为空或格式异常，则完整保留 Step 1 的正态 `result.json` 与全部伴随交付物，在 `<= 1,480 B` stdout 输出 `DONE_STOP_NOW` 且退出码恒为 `0`。

## 二、洁净室模块化工程实现

本技能包全量为纯 UTF-8 文本源码（共 25 个文件，零二进制载荷、零 `__pycache__`、零强制第三方依赖），由三层协同构建：

1. **四模块离线核心引擎（`annot_lineage_engine/`）与统一入口（`scripts/run_skill.py`）**：
   - **四拓扑适配与顶层容错入口（`scripts/run_skill.py`）**：自动识别 `/input/case.json`、`/input/input.json`、嵌套 `environment/cases/*/input.json` / `cases/*/input.json` 以及 `--case <path> --output <dir>` 四种输入布局；`main()` 顶层 `try/except` 保证正常、缺失、空 `{}`、损坏 JSON 或意外异常下均落盘合法 `result.json` 且退出码恒为 `0`。
   - **只读盘点与多载体锚点采集（`carrier_harvester.py`）**：按路径字典序扫描（拒绝跟随符号链接，显式登记 400 文件 / 24 层深度 / 4 MiB 文本截断上限），流式校验 64 位 SHA-256 并逐字节复制入 `preserved_copies/`；同步支持 Markdown 多通道抽取（`==...==`、`[Type|Color]`、`【批注：...】`、`> 引用`）、纯标准库 `zipfile + ElementTree` 合并 DOCX 同样式运行与提取 `word/comments.xml`、受 `ImportError` 保护的 `fitz`/`pypdf`/标准库 `/FlateDecode` 双栏 PDF 降级链（手写 `Ink` 与无文本层诚实记 `quote=null` 入 `unresolved`），以及 JSON/JSONL/HTML/CSV/YAML/多条目 BibTeX。
   - **防环版本谱系与双次快照审计（`dag_reconciler.py`）**：按非空未截断完整 SHA-256 聚类精确重复副本并零删除全量保留；融合显式 `Supersedes`/`administrative_notes` 与保守主干规则建有向版本图，联合 3-Color DFS 与最小堆 Kahn 拓扑严格检环，阻断循环与 `stem_ambiguity` 歧义，自动豁免多条目 `.bib` 误报；前后双次 SHA-256 快照核验 `source_mutation: "none"`。
   - **并查集归并、检索问答与分片详单生成（`quote_coalescer.py`）**：路径压缩并查集仅在同文件或同哈希副本内归并重叠引文，绝不跨版本合并或改写旧版定位；输出 `version_continuity`、`category_basis`（防止定稿 `recalibrated` 误判为 `open_doubt`）、受控知识边（共享高区分词 `>= 2` 或 `Jaccard >= 0.15`，出边 `<= 3`）与六维 `search-index.json`；严格执行 `authoritative > standalone > superseded` 优先级、历史旧版差异披露及库外实体 `NO_EVIDENCE` 拒答，并分片写出 `<= 6,000 B` 的 `/app/work/lineage_index.md` 与 `/app/work/lineage_chunk_*.md`。
   - **契约超集编译、分轮守恒核验与无损压紧（`ledger_verifier.py`）**：兼容键值字典（含中文括号容器提示）、`type:"path"` 路径声明、JSON Schema（`properties+required`）与列表包装四种 `output_contract`；Turn-4 逐项校验 `/app/work/lineage_synth_payload.json` 与 `/app/work/lineage_curation_report.md` 的外键、逐字引文、数值/不等号/否定守恒与零外部 DOI，刷新单一主报告与全套伴随台账（`run-review.md`、`manifest.csv`、`metadata.json`、`annotations.jsonl`、`notes.jsonl`、`links.json`、`search-index.json`、`versions.json`、`operations.jsonl`），并无损压紧 `result.json` 至 `<= 16,500 B`。
2. **分轮规程手册（`SKILL.md`）与专题参考指南（`references/`）**：
   - `SKILL.md` 明确界定适用边界、六项守恒底线、三步增量精炼工作流、单文件 `<= 10,500 B` 精炼预算与七项核验门；4 份参考指南按需沉淀多载体锚点、DAG 规则、检索红线与契约压紧协议。
3. **纯文本合成接口样例（`examples/abyssal_coral_annotations_demo/`）**：
   - 独立合成 9 文档深海冷水珊瑚（*Lophelia pertusa*）离线演示语料，完整覆盖多载体批注、精确重复簇、`v1 -> v2` 校准演进、损坏 JSON 与零字节隔离及火星库外拒答，附 `examples/README.md` 复现命令。

## 三、离线实测工程保障对照

下列保障均经本地离线复现测试、16 项内置 `--selftest` 与多拓扑核验确认（不虚构任何未观测线上分值）：

| 工程保障维度 | 典型退化与失真风险 | 本技能可复现离线保障 |
|---|---|---|
| 三步增量交付与无损保底 | 单轮手写超大产物易超 16,384-token 截断，缺精炼文件时易退化失败 | Step 1 即产出正态完整 `result.json`、全套伴随台账与单一主报告及 `<=6,000 B`/片分片详单；Step 2 可选分写精炼 JSON 与报告（各 `<=10,500 B`）；Step 3 无损归并并在缺件/坏件时完好保底 |
| 守恒核验与状态正态纪律 | 自由写作引入编造数值/外部 DOI/占位词，或健康终态误写不规范状态词 | Step 3 逐条校验逐字引文、外键、数字/不等号/否定极性、零外部 DOI 与零残留，违规单条精准回退；健康终态严格映射 `answered`/`completed`/`success`，检环时显式标注 `cycle_detected: true` 与 `warnings` |
| 多载体锚点与只读谱系 | 色彩丢失、DOCX 运行拆散、误删副本或旧版覆写定稿 | OOXML 同样式合并 + 双栏 PDF 分栏裁剪 + SHA-256 零删除重复簇 + 3-Color DFS/Kahn 双检环 + 双次快照核验 `source_mutation="none"` |
| 契约压紧与多拓扑容错 | 契约键遗漏、体积超限或异常输入崩溃非零退出 | 动态兼容 4 种契约与 4 种输入拓扑；优先级无损压紧稳控 `<= 16,500 B`；顶层 `try/except` 保证异常退出码恒为 `0` |
