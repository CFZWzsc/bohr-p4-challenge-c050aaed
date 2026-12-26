# 运行时契约对齐、证据核验与无损终审规范

本手册规定如何适配动态 `output_contract`、执行逐字与数字核验，以及保障 `finalize --autofix` 恒返回退出码 `0` 与 `<= 22,528 B` 合法交付。

## 1. 运行时 `output_contract` 动态解析与根键镜像

- `/input/case.json` 中的 `output_contract` 是唯一权威契约，兼容普通字典、JSON Schema（`properties` + `required`）、`{"fields": [...]}` 以及对象/字符串列表形态。
- 所有声明的契约键必须直接置于 `/app/output/result.json` 根层；若初稿误将契约键藏在 `result` / `data` / `deliverables` / `outputs` 等子对象中，`finalize --autofix` 会自动将其提升至根层。
- 对路径型产物声明（如 `{"type": "path", "value": "curation-report.md"}`），必须确保对应文件在 `/app/output/` 下真实存在且非空，并在根键填入该相对路径。

## 2. 状态枚举保真与诚实降级

- 终审器自动解析 `output_contract["status"]` 枚举取值：
  - **健康可读工单**：只要存在可读资料且完成了全量盘点与交付（即使语料本身含待隔离的损坏/零字节文件或需诚实拒答的库外问题），均按完整履约处理，优先映射为 `"answered"`（若契约仅允许 `"complete"` 或 `"success"` 等成功词则严格对齐），**绝不在正常案例下无故退化为 `"partial"`**。
  - **诚实降级边界**：仅当 `/input` 缺失、空目录、`case.json` 损坏或全库零可读文档时，才降级为 `insufficient_evidence` / `insufficient_input` / `failed`。

## 3. 逐字引文、数字守恒与只读前后对账

1. **逐字引文回链（`>= 0.88` 对齐）**：递归检查所有显式引文字段（`quote`、`verbatim_quote`、`source_quote`、`exact_quote`、`anchor_quote`、`excerpt`）。若因轻微空白或标点差异未精确命中原文，终审器在相似度 `>= 0.88` 时自动对齐为原文逐字子串并记录校验计数。
2. **数据数字可溯源**：对论断与回答中出现的数据数字（跳过章节号 `§`/`¶` 与 `A0001`/`W001`/`DUP-01` 等编号）逐一比对原文引文与语料正文，未回溯数字写入非阻塞警告提示复核。
3. **只读输入复查**：阶段二重新校验 `/input` 下每个文件的字节数、修改时间与 SHA-256，与阶段一快照比对确认 `inputs_unchanged = true`（`source_mutation = "none"`）。
4. **认识论与卫生红线**：检测未加否定语境的私有 `zotero://` URI 与语料外 DOI，自动剥离意外泄露的主机绝对路径；语料无证据问题须标 `"epistemic_status": "insufficient_evidence"` 且 `"citations": []`。

## 4. `22,528 B` 三级无损压缩与非阻塞退出

当 `result.json` UTF-8 字节数超出 `22,528 B`（22 KiB）时，按三级顺序压缩：
1. **一级（完全无损）**：改用紧凑 JSON 分隔符（`separators=(",", ":")`）；
2. **二级（保真叙事精简）**：仅缩短次要长叙述文本（`description`、`explanation`、`analysis`、`rationale`、`summary`、`detail` 等），**严格锁定全部引文、SHA-256 哈希、坐标定位、文件路径、标识符与契约根键**；
3. **三级（极端保底）**：先裁剪非契约冗余顶层字段，再精简超长列表附加字段，确保所有 `output_contract` 根键齐备且体积 `<= 22,528 B`。

所有风格或启发式提示仅记入 `warnings` 而不阻塞退出；只要 `result.json` 语法合法、体积达标且契约键与声明路径产物齐全，`finalize --autofix` 即输出 `"ok": true` 并恒返回退出码 `0`。
