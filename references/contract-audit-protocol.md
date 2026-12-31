# 运行时契约对齐、分轮守恒终审与字节预算协议

本手册说明如何动态解析输入目录（自动兼容 `/input/case.json`、`/input/input.json`、`environment/cases/*/input.json`、`cases/*/input.json` 及 `--case` 路径）中的 `output_contract`，在 Step 1 `prepare` 立即落盘完整正态基线 `result.json`、全套伴随台账、单一主报告与分片详单，并在 Step 3 `finalize --autofix` 无损归并 Step 2 模型精炼成果、校验守恒并执行 `<= 16,500 B` 无损压紧。

## 1. 四种运行时契约形态与路径交付物

`parse_output_contract()` 以工单 `output_contract` 为唯一权威，统一兼容四种结构：
1. **键值说明字典**：`{"vault_file_inventory": "数组说明（array[object]）", "duplicate_and_version_lineage": "谱系（object）"}` —— 自动识别中英文括号容器提示（如 `（object）`、`（array[object]）`、`object 或 array[object]`）。
2. **路径型交付声明**：`{"curation_report_path": {"type": "path", "value": "annotation-curation-report.md"}}` —— 在 Turn-4 仅落盘该单一相对路径报告（不生成重复双报告），并在 `result.json` 对应根键写入精确路径字面值。
3. **JSON Schema 形态**：`{"properties": {...}, "required": [...]}` —— 合并解析全部声明属性与必填键。
4. **字段列表/包装形态**：`{"fields": [...]}` 或 `["key1", {"name"|"key"|"field": "key2", ...}]`。

## 2. 常见契约键位同义映射

| 契约根键关键词（大小写不敏感） | 自动回填数据与容器类型 |
|---|---|
| `*_path` / `type:"path"` | 声明的单一相对报告路径字面值（默认 `annotation-curation-report.md`），并核验磁盘文件真实非空 |
| `inventory` / `manifest` / `files` / `records` / `items` | 全量文件台账（`source_file`、`carrier`、`bytes`、`sha256`、`preserved_copy`、`copy_verified`、`work_id`、`version_role`、`status`） |
| `annotation_and_note_ledger` / `note_ledger` | 对象型含 `counts` + `structured_notes` + `top_links` + `full_links_artifact`；数组型返回 `structured_notes` |
| `structured_knowledge_notes` / `structured_notes` / `notes` | 1:1 结构化笔记列表（含 `note_id`、`annotation_ids`、`category`、`category_basis`、`synthesis_note`、`version_continuity`、`locator`、`verbatim_quote`） |
| `annotations` / `highlights` / `marks` | 规范化去重后的批注锚点列表（保留 `type`、`raw_type`、`color`、`page`、`locator`） |
| `duplicate_and_version_lineage` / `version_conflicts` / `versions` / `lineage` | 对象型返回含 `dag_acyclic`、`kahn_topological_order`、`work_groups`、`roles`、`duplicate_clusters`、`supersession_edges`（含 `evolution_rationale`）、`conflicts` 的谱系对象；数组型返回冲突与谱系条目列表 |
| `quarantine_and_recovery` / `skipped` / `anomalies` | 损坏/零字节/加密/未解决文件隔离诊断、副本路径与可操作中文恢复步骤（真实无异常时诚实返回 `[]`） |
| `retrieval_qa_results` / `queries` / `questions` / `answers` | 逐题问答数组（含 `query_id`、`epistemic_status`、`verdict`、`answer`、`version_disclosure`、`citations`、`superseded_disclosures`） |
| `links` / `relations` / `edges` | 受控知识关联边数组（`from`、`to`、`shared_terms`、`jaccard`、`basis`） |
| `search_index` / `retrieval_index` / `index` | 多维倒排索引与 `note_lookup` 及召回诊断 |
| `verification_and_audit_summary` / `verification` / `audit` | 只读守恒、哈希核对率、DAG 无环、副本校验、模型综合校验状态与检索边界检查结果 |
| `evidence` / `provenance` / `metadata` / `operations` / `summary` / `uncertainty` / `missing_information` | 对应审计证据、元数据出处索引、递增操作日志、中文摘要与结构化不确定性条目 |

## 3. 状态判定与正态枚举纪律

- **Step 1 基线即正态完整交付**：有效语料下 Step 1 `prepare` 直接编译契约合规 `result.json`（`<= 16,500 B`）并落盘单一主报告与全套伴随台账，状态直接映射为 `"answered"` 或 `"completed"`（或契约正态枚举 `"success"`）；输入缺失或空 `{}` 时标 `"insufficient_input"`（或对齐 `"insufficient_evidence"`），工单 JSON 损坏或零可解析文件时标 `"failed"`。
- **环路与异常透明披露**：存在版本环路、无文本层未解锚点或不可读权限异常时，保持 `"completed"` 并在 `duplicate_and_version_lineage` 与 `verification` 中显式写出 `dag_acyclic: false`、`cycle_detected: true`、`warnings` 及 `quarantine_and_recovery` 恢复指引；`main()` 顶层 `try/except` 保证任何异常路径均输出合法 JSON 且退出码恒为 `0`。
- **Step 3 无损保底终审**：Step 3 `finalize --autofix` 归并有效精炼内容后维持正态枚举；若 Step 2 精炼文件缺失、为空或格式异常，则完整保留 Step 1 正态基线成品与主报告。

## 4. Step 3 `finalize --autofix` 六重非阻塞核验与压紧（`<= 16,500 B`）

1. **结构化载荷守恒归并**：校验 `/app/work/lineage_synth_payload.json`（紧凑 JSON，目标 `4,000–6,500 B`，上限 `10,500 B`）的 `summary`、稀疏 `note_syntheses`（未改分类字段自动继承基线）、`conflict_evolutions`、`quarantine_guidance`、`retrieval_qa_synthesis`（优先按 `citation_note_ids` 从首轮逐字池自动回填精确原文与定位）与 `audit_highlights`；逐条核对外键、数字/单位/不等号/否定极性守恒、`recalibrated` 定稿保护、零外部 DOI 与零 `zotero://`，单条违规仅精准回滚该条并保留其余合规综合。
2. **中文报告验证与单一落盘**：验证 `/app/work/lineage_curation_report.md`（上限 `10,500 B`）无外部 DOI、无编造数字、无不等号反转与无占位残留后写入单一契约主报告路径；若缺失、为空或触发认识论拦截，则自动保留并刷新融合了合规综合结论的确定性中文报告。
3. **根键提升与零空键对齐**：将误嵌套在 `result`/`data`/`output`/`payload` 的契约键提升至顶层，确保全部契约键与核心锚点根键齐备、类型保真且契约根键无 `null`。
4. **引文对齐与残留清洗**：对相似度 `>= 0.88` 的近似引文对齐回原文逐字池；清除私有 `zotero://`、防御性免责套话与 `TODO`/`TBD`/`placeholder`/`None` 残留及宿主机路径。
5. **问答完整性与拒答加固**：补齐遗漏 `query_id`，强制语料外问题维持 `insufficient_evidence` + `NO_EVIDENCE` + `citations: []`。
6. **优先级无损压紧（上限 `16,500 B` UTF-8）**：永不删除契约键与核心锚点根键；优先将非契约冗余镜像压缩为伴随文件指针，再清理低价值辅助子键，完整保护契约内的逐字引文、坐标定位、SHA-256 哈希、模型综合字段与检索引用，并在 `<= 1,480 B` stdout 输出 `DONE_STOP_NOW`。
