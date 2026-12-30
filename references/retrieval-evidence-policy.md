# 检索回链、三态证据纪律与认识论红线

本手册规范离线倒排检索、工单问答排序、三态证据标注以及库外无据拒答的核验口径。

## 1. 多维倒排索引与召回诊断

- `/app/output/search-index.json` 导出按词项字典序排列的倒排索引 `terms`（`term -> sorted(note_ids)`），同时包含 `note_lookup`（`note_id -> annotation_ids, source_file, work_id, page, locator, category, version_role, version_continuity, year`），确保任一词项命中均可一步回溯至原文件与位置。
- 同步提供六维过滤视图：`tags`、`sources`、`works`、`years`、`colors`、`kinds`。
- **召回不足与误召回应对**：`retrieval_diagnostics` 显式披露离线索引保留原文词形并内置常见中英科学词桥接；面对未收录缩写或跨语种同义词，应联合检索原文英文实词与文献 `work_id`；为防止误召回，每条问答命中均须校验实体覆盖度并附逐字引文。

## 2. 权威优先问答与历史旧版透明披露

1. **角色权重序**：检索打分严格遵循 `authoritative > standalone > superseded`，并自动排除精确重复副本（`duplicate` / `duplicate_of_authoritative`）以免刷屏重复引用。
2. **多片段互补覆盖**：面向涉及多指标或多载体的复合问题，优先聚合同一权威文献族 `work_id` 下的互补定稿笔记，再按边际新词增益补充其他载体（如 JSON 批注导出与 HTML 网页剪藏），单题保留最多 `3` 条高信度互补引用。
3. **被取代旧版披露**：当答复命中 `authoritative` 定稿时，自动在 `superseded_disclosures` 中披露同 `work_id` 下已取代草稿中的原始数值与定位，并在中文答复末尾写明旧版仅作谱系留痕、不替代定稿，同时呈现修订原因。

## 3. 三态证据与库外诚实拒答

| 证据状态 | 触发条件 | 必填字段与输出约束 |
|---|---|---|
| `reported` | 语料库内存在直接原文或批注依据 | 必具 `source_file`、`locator` 与原样逐字 `verbatim_quote`；答复中所有数字、单位、区间与方法名称均须在引文或语料原文中可查 |
| `not_reported` | 工单问题声明 `answerable: false`、词项零命中、或专名/科学实体覆盖率 `< 0.45` | 强制输出 `"epistemic_status": "insufficient_evidence"`、`"verdict": "NO_EVIDENCE"`、`"citations": []`，并用自然中文明确说明语料库缺乏对应实体证据 |
| `not_applicable` | 载体类型或操作不适用某属性（如流式 Markdown/HTML 无物理页码） | `page` 填 `null`，绝不用出现序号或段落号冒充页码 |

## 4. 不可逾越的五条认识论红线

1. **逐字引文守恒**：`quote`/`verbatim_quote` 必须与源文档逐字一致，禁止改写、摘要替代、拼接非相邻段落或用相邻段落充数；批注评论 `margin_note` 与原文 `verbatim_quote` 分字段存储。
2. **严禁私有库幻觉**：绝不在报告或 JSON 中输出私有 `zotero://` URI 或声称连接了个人 Zotero 账户。
3. **严禁编造外部 DOI 与缺失原件**：凡未出现在 `/input` 语料中的外部 DOI（否定说明语境除外）、未提供的原始 PDF 路径或外部出版商修订版一律禁止写入；终审器自动运行外部 DOI 交叉审计并告警。
4. **严禁对无文本层执行猜测 OCR**：手写 `Ink` 与无文本层扫描 PDF 一律保持 `quote=null` 并登记 `unresolved`。
5. **严禁防御性套话与虚构分数**：禁用「由于缺乏数据……」等防御性免责套话，禁止捏造任何未实测的评测分数或对比提升数字。
