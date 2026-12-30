# 运行时契约对齐、终审自修与字节预算协议

本手册说明如何动态解析 `/input/case.json` 中的 `output_contract`，并在阶段终审（`finalize --autofix`）实现根键保真、引文对齐与 `<= 19,000 B` 无损压缩。

## 1. 四种运行时契约形态与路径交付物

`parse_output_contract()` 以 `/input/case.json` 的 `output_contract` 为唯一权威，统一兼容四种结构：
1. **键值说明字典**：`{"vault_file_inventory": "数组说明（array[object]）", "duplicate_and_version_lineage": "谱系（object）"}` —— 自动识别中英文括号容器提示（如 `（object）`、`（array[object]）`、`object 或 array[object]`）。
2. **路径型交付声明**：`{"curation_report_path": {"type": "path", "value": "annotation-curation-report.md"}}` —— 自动在 `/app/output/` 落盘并镜像该相对路径文件，同时在 `result.json` 对应根键写入精确路径字面值。
3. **JSON Schema 形态**：`{"properties": {...}, "required": [...]}` —— 合并解析全部声明属性与必填键。
4. **字段列表/包装形态**：`{"fields": [...]}` 或 `["key1", {"name"|"key"|"field": "key2", ...}]`。

## 2. 常见契约键位同义映射

| 契约根键关键词（大小写不敏感） | 自动回填数据与容器类型 |
|---|---|
| `*_path` / `type:"path"` | 声明的相对报告路径字面值（默认 `curation-report.md`），并核验磁盘文件真实非空 |
| `inventory` / `manifest` / `files` / `records` / `items` | 全量文件台账（`source_file`、`carrier`、`bytes`、`sha256`、`preserved_copy`、`copy_verified`、`work_id`、`version_role`、`status`） |
| `annotation_and_note_ledger` / `note_ledger` | 对象型含 `counts` + `structured_notes` + `top_links` + `full_links_artifact`；数组型返回 `structured_notes` |
| `structured_knowledge_notes` / `structured_notes` / `notes` | 1:1 结构化笔记列表（含 `note_id`、`annotation_ids`、`category`、`category_basis`、`version_continuity`、`locator`、`verbatim_quote`） |
| `annotations` / `highlights` / `marks` | 规范化去重后的批注锚点列表（保留 `type`、`raw_type`、`color`、`page`、`locator`） |
| `duplicate_and_version_lineage` / `version_conflicts` / `versions` / `lineage` | 对象型返回含 `dag_acyclic`、`topo_order`、`work_groups`、`roles`、`duplicate_clusters`、`supersession_edges`、`conflicts` 的谱系对象；数组型返回冲突与谱系条目列表 |
| `quarantine_and_recovery` / `skipped` / `anomalies` | 损坏/零字节/加密/未解决文件隔离诊断、副本路径与可操作恢复步骤（真实无异常时诚实返回 `[]`） |
| `retrieval_qa_results` / `queries` / `questions` / `answers` | 逐题问答数组（含 `query_id`、`epistemic_status`、`verdict`、`answer`、`citations`、`superseded_disclosures`） |
| `links` / `relations` / `edges` | 受控知识关联边数组（`from`、`to`、`shared_terms`、`jaccard`、`basis`） |
| `search_index` / `retrieval_index` / `index` | 多维倒排索引与 `note_lookup` 及召回诊断 |
| `verification_and_audit_summary` / `verification` / `audit` | 只读守恒、哈希核对率、DAG 无环、副本校验与检索边界检查结果 |
| `evidence` / `provenance` / `metadata` / `operations` / `summary` / `uncertainty` / `missing_information` | 对应审计证据、元数据出处索引、递增操作日志、中文摘要与结构化不确定性条目 |

## 3. 状态枚举映射纪律

- 自动从 `output_contract["status"]` 解析枚举（支持 `"answered | insufficient_evidence | partial | failed"` 或 `{"enum": [...]}`）。
- **健康语料优先成功态**：当可读语料已完成盘点与问答、DAG 无环且输入哈希零变更时，若异常文件均已完成无损隔离与恢复说明且契约允许 `"answered"`，映射为 `"answered"`；无任何跳过项时映射为 `"complete"`（或对齐至契约成功同义词 `answered`/`complete`/`completed`/`success`），**绝不在健康输入下无故退化为 `"partial"`**。
- **诚实降级**：存在版本循环、未解决无文本层锚点或未隔离跳过项时标 `"partial"`；输入缺失、空目录或空 `{}` 标 `"insufficient_input"`（或对齐 `"insufficient_evidence"`）；`case.json` 语法损坏标 `"failed"`；所有异常路径均保证输出合法 JSON 且进程退出码为 `0`。

## 4. `finalize --autofix` 四重收敛与 `19,000 B` 无损压紧

1. **根键提升与类型强对齐**：自动将误放进 `result`/`data`/`output`/`payload`/`deliverables`/`sections` 子字典的契约键提升至 JSON 顶层，并按契约声明校正对象/数组/路径类型。
2. **引文对齐与红线清洗**：对相似度 `>= 0.88` 的近似引文自动对齐回原文逐字池；清除误入的私有 `zotero://` 链接与防御性免责套话；扫描未在语料出现的外部 DOI 并写入非阻塞告警。
3. **问答完整性与拒答加固**：补齐遗漏的 `query_id`，并强制确保语料无据题维持 `insufficient_evidence` + `NO_EVIDENCE` + `citations: []`。
4. **四阶无损压缩（上限 `19,000 B` UTF-8）**：先切换紧凑 JSON 分隔符并优先剔除非契约临时顶层键与已落盘辅助副本；其次仅移除非核心冗余子键（`tags`/`matched_terms`/`retrieval_notes` 等），严格保护全部 `case_id`、`status`、契约根键、逐字引文、坐标定位、SHA-256 哈希与检索引用，确保不触发下游响应截断。
