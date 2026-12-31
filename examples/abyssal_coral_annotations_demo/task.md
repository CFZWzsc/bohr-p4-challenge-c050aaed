# 深海冷水珊瑚文献批注整理与谱系检索演示工单（合成接口样例）

> 声明：本目录内全部资料为合成演示文本，用于说明多载体批注策展与输出契约接口，不构成正式评测案例或真实发表数据。

## 演示任务清单

1. **只读盘点与逐字节副本核验**：扫描全部 9 份资料并保持 `/input` 零修改（`source_mutation: "none"`），将可读文件无损备份至 `/app/output/preserved_copies/` 并复核 SHA-256。
2. **多载体批注锚定**：同步解析 Markdown 行内高亮、`[Type|Color]` 标签与中文页边批注、JSON 阅读器导出（页码/坐标/颜色）、HTML 网页剪藏以及多条目 BibTeX 书目。
3. **重复保留与版本防环**：结合 `metadata_aliases.json` 与文档头 `Supersedes:` 声明，识别 `v2_final` 与 `v2_copy` 的重复簇（零删除），建立 `v1_draft -> v2_final` 无环有向边，保持各版本引文与行号独立。
4. **异常隔离与诚实问答**：隔离损坏 JSON 与零字节存根并给出恢复步骤；Q1、Q2 以权威版本原文逐字回链作答并透明披露旧版草稿数值，Q3 对语料外火星问题诚实拒答（`insufficient_evidence` + `"citations": []`）。
5. **中文报告与紧凑 JSON**：输出单一主报告 `/app/output/annotation-curation-report.md` 与 `<= 16,500 B` 的 `/app/output/result.json`。
