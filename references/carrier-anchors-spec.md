# 多载体只读盘点与批注锚点规范

本手册规定离线采集阶段在多类科研阅读载体上的扫描上限、坐标锚定规则、元数据出处分层与异常隔离标准。

## 1. 只读目录盘点与硬上限控制

- **确定性遍历顺序**：深度优先遍历 `/input`，目录名与文件名均按升序处理；跳过 `.` 开头隐藏项、`__pycache__` 以及控制文件 `case.json` 与 `task.md`（控制文件单独记录 SHA-256 供审计）。
- **符号链接与空目录透明登记**：永不跟随符号链接（目录或文件均记 `skipped: symlink_not_followed`）；非根空子目录登记 `skipped: empty_directory`。
- **只读副本与双次哈希校验**：所有可读文件采用流式 SHA-256 计算 64 位摘要，并逐字节复制至 `/app/output/preserved_copies/`，随后校验副本摘要与源文件完全相等；不可读文件仍进入清单（`sha256: null`、`readable: false`）。
- **显式上限（禁止静默截断）**：单次盘点上限 `400` 个文件、目录最大深度 `24` 层、文本载体读取上限 `4 MiB`（`4,194,304 B`）、PDF/DOCX 二进制检查上限 `32 MiB`。触发上限时在 `caps_triggered` 登记 `file_cap_reached`、`depth_cap` 或 `read_truncated`，在 `evidence.bytes_read_truncated` 记录实际读取字节数，并将截断文件排除在判重与版本推断之外。

## 2. 载体分派与锚点定位细则

| 载体 | 解析引擎与降级链 | 提取内容与定位器格式 | 缺失与边界处置 |
|---|---|---|---|
| PDF (`.pdf`) | 优先 `fitz`（PyMuPDF，受 `ImportError` 保护）→ 次选 `pypdf` → 兜底纯标准库 `/FlateDecode` 流扫描 | 遍历每页 `/Annots`，区分 `Highlight`、`Underline`、`StrikeOut`、`Squiggly`、`Text`、`FreeText`、`Ink`；保留 RGB 颜色、1-based 页码与 `page:N;rect:x0,y0,x1,y1`；双栏页面按中线分栏重排文本块并按 `Quad`/`Rect` 裁剪引文 | 缺 `%PDF-` 头记 `corrupted_pdf`；含 `/Encrypt` 记 `encrypted_pdf`；手写 `Ink` 固定 `quote=null` 记 `handwritten_ink_no_ocr`；无文本层记 `annotation_without_text_layer` 或 `scanned_pdf_no_text_layer`，绝不做 OCR 猜测 |
| Word (`.docx`) | 纯标准库 `zipfile + xml.etree.ElementTree`（零外部依赖） | 读取 `docProps/core.xml` 元数据、`word/comments.xml` 批注及 `word/document.xml` 中 `w:commentRangeStart`/`End` 锚定正文；同段落内相邻同样式运行合并提取 `w:highlight`（含颜色）、`w:u`（下划线）与 `w:strike`（删除线）；定位 `para:N` 或 `page:N;para:N` | 损坏归档或缺 `word/document.xml` 记 `invalid_docx`；无分页符时 `page=null`，不以段落序号冒充页码；旧版二进制 `.doc` 记 `unsupported_extension:.doc` 并保留原件 |
| Markdown / 文本 (`.md`/`.txt`) | 内置正则与头信息状态机 | 同步解析 `==...==` 高亮、`<mark>`、`[Type\|Color]` 颜色批注、`【批注：...】`/`[NOTE: ...]` 与 `> 引用`（各通道互不覆盖）；解析 YAML Frontmatter 与顶部 `Key:Value` 头信息；定位 `line:N` | 缺失页码固定 `page=null`；保留原始标注类型与色彩字面值，未明写时不臆测颜色含义 |
| JSON / JSONL (`.json`/`.jsonl`) | 标准库 `json`（UTF-8 BOM 容错） | 兼容顶层数组或 `annotations`/`highlights`/`items`/`notes`/`marks`/`records`/`comments`/`data` 字段；兼容 `quote`/`text`/`excerpt`/`highlight`、`note`/`comment`/`memo`、`page`/`page_number`/`pageno`、`color`/`colour`、`locator`/`bbox`/`rect` 同义键及纯字符串数组条目 | 语法损坏隔离至 `corrupted_json` 并定位出错行列；JSONL 仅剔除损坏行并记录 `partial_corrupt_jsonl`；兼容 `metadata_aliases.json` 与 `<file>.meta.json` 侧车文件 |
| HTML 剪藏 (`.html`/`.htm`) | 纯标准库 `HTMLParser` | 提取 `<title>`、`<meta>` 及 `<mark>`、`<blockquote>`、`<ins>`、`<del>` 与带高亮样式节点；保留 `data-color`/`style` 颜色与 `data-note`/`title` 评注；定位 `line:N;html:<tag>#idx` | 自动剥离脚本与样式噪声，保持原文文本顺序 |
| CSV / TSV / BibTeX / YAML | 标准库 `csv` / 正则 / 受保护 `yaml` | 提取表头或书目条目的作者、年份、标题、DOI、版本、`Supersedes` 与 `annote`/`note` 字段；多条目 `.bib` 逐条记录 `bib:<citekey>:line:N` | 多条目 `.bib` 不同文献的作者与年份属正常多记录，绝不误报为文件内元数据冲突 |

## 3. 元数据出处分层与置信度

- **高置信度（`high`）**：`case.json` 显式声明、侧车文件（`sidecar` / `metadata_aliases.json` / `<file>.meta.json`）、文档头信息（`yaml_frontmatter` / `header_kv` / `docx_core_xml` / `pdf_metadata` / `bibtex_entry` / `csv_table` / `html_meta`）。
- **中置信度（`medium`）**：文本首段线索或文件名正则提取的显式版本号与年份（`filename_pattern`），需在不确定性记录中注明来源边界。
- **零置信度（`null`）**：语料未提供某元数据时必须保持 `null` 或缺省，严禁联网查补 DOI、期刊名或编造作者全名。
