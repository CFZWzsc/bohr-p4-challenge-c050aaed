# 示例目录说明（合成接口演示，非正式评测案例）

> 本目录全部文档、数值、文献条目与批注均为**独立合成的离线接口演示材料**，仅用于展示目录约定、调用命令与输出契约，不代表任何官方固定测试案例或真实出版物原始 PDF。

## 示例案例：`abyssal_coral_annotations_demo/`

本演示模拟一套包含 9 份文件的深海冷水珊瑚（*Lophelia pertusa*）古海洋学阅读资料库，覆盖以下核心检验点：

1. **只读盘点与无损副本**：跨 `notes/` 与 `inbox/` 子目录扫描 9 份资料（含多载体与异常件），保持输入零修改（`source_mutation: "none"`），全部副本逐字节核验 SHA-256。
2. **多载体批注与颜色锚点**：覆盖 Markdown（同步含 `==...==` 高亮、`[Type|Color]` 颜色标记与 `【批注：...】`）、阅读器 JSON 导出（带页码、`bbox` 与 RGB 颜色）、HTML 网页剪藏（`<mark>` 与 `<blockquote>`）及多条目 BibTeX 书目（不误报元数据冲突）。
3. **并查集去重与 Kahn DAG 版本谱系**：识别 `rockall_coral_calcification_v2_final.md` 与 `rockall_coral_calcification_v2_copy.md` 的精确重复簇（保留全部副本不删档），以及 `v1_draft -> v2_final` 取代关系与跨版本承继疑点（不改写旧版定位、不合并跨版本引文）。
4. **异常隔离与库外诚实拒答**：隔离损坏 JSON（`truncated_export_corrupt.json`）与零字节存根（`empty_field_log.txt`）并给出恢复路径；Q1 采纳权威 v2 定稿并披露 v1 修订前数值，Q2 聚合 JSON 与 HTML 跨载体证据，Q3 针对语料外火星高氯酸盐问题强制返回 `insufficient_evidence` 与 `citations: []`。

## 本地复现命令（示例）

```bash
# 单步三态安全运行（自动完成 prepare + finalize --autofix）
python3 -B /skills/weekly-skill/scripts/run_skill.py \
  --case examples/abyssal_coral_annotations_demo/case.json \
  --output /tmp/coral_demo_out/result.json

# 三步增量协作模式（Step 1 立即落盘完整正态基线 + 全套台账与主报告 + <=6KB/片详单；Step 2 可选写入精炼载荷与报告；Step 3 无损终审封存）
python3 -B /skills/weekly-skill/scripts/run_skill.py prepare \
  --input examples/abyssal_coral_annotations_demo \
  --work /tmp/coral_demo_work \
  --output /tmp/coral_demo_out

python3 -B /skills/weekly-skill/scripts/run_skill.py finalize \
  --input examples/abyssal_coral_annotations_demo \
  --work /tmp/coral_demo_work \
  --output /tmp/coral_demo_out \
  --autofix
```
