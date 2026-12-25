# 重复去重、版本谱系与知识关联规则

本手册规定如何把分散在多版本与重复副本中的阅读批注归并到可核验的文献谱系与受控知识网络中。

## 1. 并查集精确去重与别名保留

- **唯一字节判据**：仅当两个可读文件字节数均大于 `0`、未被上限截断且 64 位 `sha256` 完全一致时，才归入同一精确重复簇；`0` 字节文件永不参与判重。
- **别名融合**：若 `case.json` 或伴随元数据文件（如 `metadata_aliases.json`）明确声明 `alias_of` / `same_as` / `duplicate_of`，并查集将其与主文件纳入同一等价类，按非副本短路径选定 `canonical` 代表。
- **零删除原则**：重复簇内所有成员一律原样保留并记录 `action: "retain_all_readonly"`，严禁在输入或归档副本中删除任何成员。

## 2. 防环 Kahn 拓扑排序与跨版本批注承继

1. **有向版本边来源**：优先采纳显式行政版本说明（`superseded_by`、`supersedes`、`replaces`、`revised_by`）；其次在相同文件主干与扩展名下，仅当存在 `>= 2` 个不同 `sha256` 且至少一方带显式修订词（`v1`、`v2`、`draft`、`preprint`、`final`、`published` 等）时按修订秩与时间戳建立旧→新有向边。
2. **歧义与成环冲突披露**：若同主干文件哈希不同却既无修订标记又无行政说明，登记 `stem_ambiguity` 冲突而不擅自合并；执行 Kahn 入度队列拓扑排序后，若排序产出节点数小于参与边节点总数，立即判定 `dag_acyclic = false` 并记录 `version_cycle_conflict`，阻断死循环。
3. **跨版本 `work_id` 边界**：同一谱系族共享 `work_id`（如 `W001`），旧版批注标注承继状态（`carried_forward` / `revised_in_newer_version` / `superseded`），但**绝不合并不同版本的原文引文，也绝不改写旧版原始页码或坐标**。

## 3. 结构化笔记与防过度关联阈值

- **1:1 笔记溯源**：每条批注对应一条带 `annotation_id` 的结构化笔记，按中英双语线索词归入 `question`、`method`、`conclusion`、`reusable`、`to_verify` 或 `unclassified`，显式输出命中的 `category_basis`。
- **受控连边门槛**：对英文实词（去停用词）与中文连续二元组提取前 8 个高区分词，仅当两条笔记共享高区分词 `>= 2` 个**或**全词集合 Jaccard `>= 0.15` 时才建立知识边；每条笔记最多保留 `3` 条高分出边，并输出 `shared_terms` 与 `jaccard` 供第三方重算核验。单一共同术语不予连边，连边为空时须说明「无连边不代表业务无关」。
