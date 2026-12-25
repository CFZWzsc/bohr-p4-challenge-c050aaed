# 多载体批注抽取与锚点定位规范

本手册规定各类阅读载体在离线抽取时的坐标保留策略与异常隔离边界。

## 1. 载体分派与可选依赖降级

- **PDF 文档**：优先通过受 `try/except ImportError` 保护的 `fitz`（PyMuPDF）遍历每一页的原生 `page.annots()`，读取注释子类型（`Highlight`、`Underline`、`StrikeOut`、`Squiggly`、`Text`、`FreeText`、`Ink`、`Square`）、RGB 颜色数组、1-based 页码、矩形框 `rect` / 四点坐标 `vertices`、作者与附注文本。当环境缺少 `fitz` 时依次回退至 `pypdf` 与纯标准库 `/FlateDecode` 字典扫描；任何回退后端不得编造缺失页码或文本引文。
- **Word 文档（`.docx`）**：严格使用纯标准库 `zipfile` 与 `xml.etree.ElementTree` 解包 `word/document.xml` 与 `word/comments.xml`。通过追踪 `w:commentRangeStart` 与 `w:commentRangeEnd` 边界，将批注精准绑定到正文段落原文片段，同时聚合带 `w:highlight`、`w:u` 与 `w:strike` 样式的连续运行文本。由于流式排版无固定物理页码，`page` 固定写 `null`，定位记为 `para:N` 或 `comment_id:ID;para:N`。
- **Markdown / 纯文本 / HTML 网页剪藏**：Markdown 识别 `==高亮==`、`<mark>`、`> 引用行` 以及 `【批注：...】`/`[NOTE: ...]` 页边说明，定位为 `line:N`；HTML 使用标准库 `HTMLParser` 解析 `<mark>`、`<blockquote>`、`<aside>`、`<ins>`、`<del>` 与元标签，定位为 `html_block:N`。
- **JSON / JSONL 批注导出与 BibTeX / CSV**：识别顶层数组或 `annotations`/`highlights`/`notes`/`items`/`comments` 列表，缺省页码写 `null`、缺省类型写 `unknown`；BibTeX 与 sidecar JSON 的元数据标注出处与置信度，文件名为最低置信度线索。

## 2. 双栏排版保护与无文本层诚实原则

1. **中线沟槽分栏检测**：对每页词框统计落在页面中线左侧与右侧的词数，若跨中线词比例极低且左右栏均具一定规模，则判定为双栏页面，并在同栏内部匹配批注矩形，防止左栏行尾与右栏行首错位串行。
2. **手写墨迹与纯扫描件**：若批注类型为 `Ink`（手写标记）或批注矩形区域无任何重叠文本层词框，必须设置 `quote = null` 并在 `unresolved` 中登记原因（`handwritten_ink_no_ocr` / `annotation_without_text_layer`），严禁抓取相邻段落充数或凭空编造 OCR 文本。
3. **异常隔离不丢弃**：零字节文件、缺少 `%PDF-` 头的损坏 PDF、含 `/Encrypt` 的加密 PDF、非合法 ZIP 或缺 `word/document.xml` 的 `.docx`、以及语法错误的 JSON 均须按原始字节无损复制到 `vault_archive/quarantine_unreadable/`，登记具体诊断与可操作恢复步骤。
