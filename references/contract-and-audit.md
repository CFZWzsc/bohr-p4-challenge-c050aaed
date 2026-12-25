# 运行时契约对齐与非阻塞终审修复说明

本手册说明如何动态适配不同评测案例的 `output_contract`，以及阶段二 `audit --autofix` 的无损收敛逻辑。

## 1. 运行时契约动态解析

- `/input/case.json` 中的 `output_contract` 是唯一权威口径，支持三种形态：普通键值说明字典、JSON Schema（`properties` + `required`）以及字段对象列表（`name` / `key` / `field`）。
- 契约中若包含路径型交付声明（如 `{"type": "path", "value": "annotation-curation-report.md"}`），对应文件必须真实存在于 `/app/output/` 且非空，并在 `result.json` 对应根键写入该相对路径。
- 所有契约键必须直接镜像在 `result.json` 根层；若初稿误将某些键包裹在 `result` / `data` / `deliverables` 等子字典内，`audit --autofix` 会自动将其提升至根层。

## 2. 状态枚举映射纪律

- 审计器自动读取 `output_contract["status"]` 声明的合法状态枚举。
- **健康工单优先 `"answered"`**：只要输入目录包含可读资料并已成功完成盘点与交付（即使语料中本就包含需要隔离的损坏/零字节文件或需要拒答的库外问题），均视为完整履约，优先映射为 `"answered"`（若契约明确枚举为 `"complete"` 或 `"success"` 等成功词则精确对齐），**绝不在健康输入下无故默认降级为 `"partial"`**。
- 仅当输入目录缺失、空目录、`case.json` 损坏或全库零可读文档时，才诚实降级为 `insufficient_evidence` / `insufficient_input` / `failed`。

## 3. 引文自动对齐、22 KiB 无损压缩与非阻塞警告

- **引文对齐（`>= 0.88`）**：审计器递归扫描 `result.json` 内显式引文字段（`quote`、`verbatim_quote`、`source_quote`、`exact_quote` 等），对非完全子串但与原文候选池相似度 `>= 0.88` 的轻度标点/空白偏差自动对齐至原文逐字片段。
- **22,528 B 无损体积护栏**：若 `result.json` UTF-8 字节数超过 `22,528 B`，按三梯队依次压缩：① 切换紧凑分隔符（完全无损）；② 仅裁剪次要长叙述字段，严格锁死所有引文、SHA-256 哈希、坐标定位、文件路径与契约根键；③ 仅在极端溢出时移除非契约冗余顶层字段并标注截断计数。
- **非阻塞启发式原则**：风格类或次要相似度提示只写入 `warnings` 而不置 `ok = false`；只要 `result.json` 语法合法、体积 `<= 22,528 B` 且所有 `output_contract` 根键与声明路径产物齐全非空，`audit --autofix` 即返回 `"ok": true` 并退出码 `0`。
