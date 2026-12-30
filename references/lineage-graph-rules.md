# 重复归并、版本谱系 DAG 与知识关联规则

本手册定义去重、防环拓扑排序、跨版本批注承继、结构化笔记归类以及防过连知识网络的数学判据。

## 1. 精确重复簇与别名管理（零删除策略）

- **唯一字节判据**：仅当两个可读文件字节数 `> 0`、未被截断（`read_truncated=false`）且 64 位 SHA-256 哈希完全相同时，归入同一精确重复簇 `DUP001...`。`0` 字节文件永不参与判重。
- **权威代表选定**：簇内优先选取不含 `copy`/`dup`/`backup`/`alias` 且含 `final`/`published` 或路径较短的成员作为 `canonical_path`，供检索引用指向。
- **全部保留不删档**：所有重复成员及其原始路径均在输入与 `preserved_copies/` 中完整保留，严禁删除或覆盖任何副本。
- **显式别名登记**：从 `case.json`、`metadata_aliases.json`、文档头 `Alias:` 或 CSV 表中收集 `alias_of`/`same_as`/`duplicate_of` 关系，并归入同一文献工作族 `work_id`。

## 2. 版本有向无环图（3-Color DFS + Kahn 拓扑校验）

1. **有向边优先级**：
   - **一级（显式声明）**：`case.json` 与侧车 JSON 中的 `administrative_notes`/`version_notes`/`supersessions`/`lineage`（支持 `superseded_by`、`supersedes`、`replaces`、`revised_by`、`replaced_by`），以及文档头部 `Supersedes:`/`Superseded-By:` 与 CSV 取代列。
   - **二级（保守主干推断）**：同一目录、同一扩展名、同一去修订词主干下，存在 `>= 2` 个不同 SHA-256 的非空未截断文件，且至少一方具备显式修订词（`v1`/`v2`/`rev`/`r1`/`draft`/`preprint`/`revised`/`final`/`published`）且不存在反向显式声明时，按 `(版本号, 阶段秩, 路径)` 建旧→新边。
2. **歧义冲突阻断（`stem_ambiguity`）**：若两份健康文件拥有相同主干与扩展名、内容 SHA-256 不同，却既无显式修订词又无行政版本说明，则登记 `stem_ambiguity` 冲突，绝不强行合并。
3. **双算法检环**：同时运行三色深度优先搜索（`UNVISITED`/`IN_STACK`/`SETTLED`）提取精确环路，以及最小堆 Kahn 拓扑排序验证入度收敛；一旦检出循环立即置 `dag_acyclic=false`，将环上节点标为 `cyclic`、记录 `version_cycle_conflict` 并阻断自动定稿提升。
4. **节点角色与文献族 `work_id`**：无环图按连通分量分配 `W0001...`，区分六类角色：`authoritative`（有入边无出边的最新定稿）、`superseded`（有出边的被取代旧版）、`duplicate_of_authoritative`、`duplicate`、`standalone` 与 `cyclic`。
5. **跨版本引文边界与承继标签**：同一 `work_id` 下的不同版本批注**严禁跨版本合并引文或改写旧版页码**；仅计算 `version_continuity` 状态（`authoritative` / `carried_forward` 相似度 `>=0.90` / `revised_in_newer_version` 相似度 `0.55–0.90` / `superseded` / `duplicate_copy` / `standalone`）并对比数值单位修订（`measurement_revisions`），不做全文正文 diff。

## 3. 并查集同源去重、笔记分类与受控关联

- **同源引文归并**：路径压缩并查集（`DisjointSetForest`）严格限定在**同一文件内或同一 SHA-256 精确副本内**合并完全相同、包含关系（短串 `>=18` 字符）或相似度 `>=0.92` 的重叠引文（如同一行同时含 `==...==` 与 `[Type|Color]`），保留最长逐字引文与显式颜色/类型标签，绝不跨版本合并。
- **结构化笔记归类（附 `category_basis`）**：每条归并引文生成 1 条结构化笔记（保留全部 `annotation_ids` 与 `locator`），按声明规则表归入 `open_doubt`（仅匹配真实不确定线索如 `uncertain`/`drift`/`doubt`/`待验证`/`疑点`，**绝不将定稿 `recalibrated` 误判为疑点**）、`research_question`、`finding`、`method` 或 `reusable_point`，并如实记录命中标签或线索词 `category_basis`，不扩写原文未包含的推论。
- **防过度关联阈值**：英文去停用词并保留科学符号词元（如 `delta-d`、`ch4`、`lgm`、`16s`），中文取连续二元组；仅当两条笔记共享高区分词 `>= 2` 个**或**词集 `Jaccard >= 0.15` 时建立有向边，每条笔记按 `(-jaccard, -shared_count, target_id)` 最多保留 `3` 条出边；仅共享单个高频术语不连边，关联为空时如实说明「无关联边不等于主题无关」。
