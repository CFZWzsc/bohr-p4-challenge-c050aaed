# 多载体批注锚定、元数据出处与谱系归并规范

本手册给出各类载体抽取、元数据置信度判定、去重与版本有向无环图（DAG）的核心规则，供遇到边缘输入时查阅。

## 1. 多载体批注与双栏锚定规则

- **PDF 文档**：优先尝试受 `try/except ImportError` 保护的 `fitz` 读取每页原生 `page.annots()`，保留原始注释子类型（`Highlight`→`highlight`、`Underline`→`underline`、`StrikeOut`→`strikeout`、`Squiggly`→`squiggly`、`Text`→`margin_note`、`FreeText`→`freetext`、`Ink`→`handwritten_ink`、`Square`→`square`）、RGB 颜色数组、1-based 页码与矩形坐标 `page:N;rect:x0,y0,x1,y1`。通过页面水平中线词框分布判断双栏版式，仅在同栏内按阅读序拼接与注释框重叠的文本层词框；若缺少 `fitz` 则回退至 `pypdf` 或纯标准库 `/FlateDecode` 字典扫描。
- **无文本层与手写墨迹**：`handwritten_ink` 或注释框内无重叠文本层词框时，一律写入 `quote = null` 并登记 `unresolved`（`handwritten_ink_no_ocr` / `annotation_without_text_layer`），严禁抓取相邻段落或臆造 OCR 文字。加密 PDF 或缺少 `%PDF-` 头的损坏件进入隔离区并附恢复步骤。
- **Word（`.docx`）**：纯标准库 `zipfile + xml.etree.ElementTree` 解析 `word/document.xml` 与 `word/comments.xml`，追踪 `w:commentRangeStart` / `w:commentRangeEnd` 锚定批注原文并聚合 `w:highlight` / `w:u` / `w:strike` 文本运行；流式文档 `page = null`，定位记为 `para:N` 或 `comment_id:ID;para:N`。
- **Markdown / HTML / JSON / CSV / BibTeX / YAML**：Markdown 识别 `==高亮==`、`<mark>`、`> 引用` 与 `【批注：...】`/`[NOTE: ...]`（`line:N`）；HTML 解析 `<mark>`、`<blockquote>`、`<aside>`、`<ins>`、`<del>`（`html_block:N`）；JSON/JSONL 提取批注列表及行政版本/别名指令；缺失页码记 `null`（严禁用序号充当页码），缺失类型记 `unknown`。

## 2. 元数据出处与置信度分级

`metadata.json` 对每个文件的标题、作者、年份、DOI、修订标记与文献族逐字段标注 `source` 与 `confidence`，未观测字段列入 `unknown_fields` 且取值为 `null`：

| `source` | 含义 | 默认 `confidence` |
|---|---|---|
| `sidecar` | 同名 `.meta.json` / `.yaml` 伴随文件 | `high` |
| `metadata_table` | 语料内元数据/别名清单（JSON/CSV/TSV） | `high` |
| `case_json` | `/input/case.json` 显式元数据 | `high` |
| `content` | 文档首段、YAML 头、HTML `<meta>` 或 BibTeX 字段 | `medium` |
| `filename` | 仅由文件名提取的年份或主干 | `low`（须在不确定性中注明） |
| `null` | 材料未出现 | `0` |

## 3. 去重、防环版本 DAG 与受控知识关联

1. **精确去重与别名（零删除）**：对 `size > 0` 且未截断的可读文件，基于完全一致的 64 位 `sha256` 及显式声明别名（`alias_of` / `same_as` / `duplicate_of`）构建无向连通分量，按非副本短路径选定 `canonical`，所有成员原样保留（`action: "keep_all_no_delete"`）；零字节文件永不参与判重。
2. **三色 DFS 防环版本拓扑**：整合显式行政说明（支持 JSON/YAML/CSV 字段及 Markdown/TXT 中的「替代/取代/supersedes/replaces」文本指令）与同主干修订词（`draft`/`preprint`/`v1`/`v2`/`final`/`published`）构建旧→新有向边。采用三色深度优先搜索检测环路：无环时输出 `dag_acyclic = true` 与拓扑序；遇环立即记录 `version_cycle_conflict`（`dag_acyclic = false`）并阻断死循环；同主干哈希不同却无修订标记或说明时记录 `stem_ambiguity` 冲突。
3. **跨版本 `work_id` 与防过连图谱**：同一谱系族共享 `work_id`，但各版本批注保留各自独立页码与引文，绝不合并改写；每条批注 1:1 映射带 `category_basis` 的结构化笔记；仅当两条笔记共享高区分词 `>= 2` 个或全词集合 Jaccard `>= 0.15` 时连边，每条最多保留 `3` 条出边。
