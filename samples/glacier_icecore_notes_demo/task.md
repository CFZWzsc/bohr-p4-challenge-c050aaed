# 极地冰芯古气候文献批注整理与检索示例工单（合成演示）

> 注：本目录为独立合成接口演示样例，不代表任何正式评测案例或真实出版物原始 PDF。

## 任务要求

1. **只读盘点与无损副本**：覆盖 `/input` 下全部 9 份资料文件，保持源文件零改动，逐字节复制至 `/app/output/vault_archive/` 并校验 SHA-256 一致。
2. **多载体批注与元数据提取**：提取 Markdown 行内高亮与页边批注、JSON 阅读器导出的带页码/坐标/颜色批注、HTML 网页剪藏高亮引用与 BibTeX 书目信息。
3. **去重、别名与版本谱系**：依据 `metadata_aliases.json` 与内容哈希识别重复副本与 `v1_draft -> v2_final` 取代关系，确保不删除任何副本、不改写旧版引文与定位。
4. **异常隔离与诚实拒答**：隔离损坏 JSON 与零字节存根，提供恢复操作说明；Q1、Q2 采用权威版本原文逐字回链作答并披露旧版数值，Q3 因语料库缺乏相关证据必须诚实拒答（`insufficient_evidence` + `"citations": []`）。
5. **中文交付**：`/app/output/annotation-curation-report.md` 与 `/app/output/result.json` 中的分析叙述一律采用自然中文，所有 `verbatim_quote` 原样复制自源文档。
