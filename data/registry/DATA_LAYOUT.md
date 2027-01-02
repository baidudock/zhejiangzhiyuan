# 统一数据目录约定（2026-12-10 起）

目标：**`data/` 是唯一业务数据根目录**；代码、`docs/`、`tools/`、`etl/` 不再新增长期数据文件。
历史遗留的 `raw/`、`pdf_images/`、`out/`、`tmp_ocr/`、根目录 `*.xlsx/*.png` 属于待迁移资产，
迁移采用「先复制、校验、再改引用、最后删除」四步；未完成前不物理移动，避免打断开发。

## 目录分层

| 目录 | 用途 | 是否可自动瘦身 | 示例 |
|---|---|---|---|
| `data/gaokao.db` | 唯一活动库 | 否 | 所有引擎/Web 只读写它 |
| `data/snapshots/` | 近端回滚快照 | 是（仅保留最近 3 份 DB + sidecar） | `gaokao_*.db/.json` |
| `data/raw/` | 原始官方文件（PDF/HTML/图片/XLSX） | 否 | 考试院投档册、招生计划 PDF |
| `data/g06/` | G-06 章程、附件、人工转录清单、证据图 | 否 | `attachments/`、`verified_recovery_2026.json` |
| `data/charter/` | 章程正文缓存、章程图片、抽取输入 | 否 | `html/`、`img/` |
| `data/employment/` | 就业报告原件、OCR 页、状态与候选清单 | 否 | `reports/`、`ocr_pages/` |
| `data/police/` | 军警体检/计划证据与页面缓存 | 否 | `web/`、军校图片 |
| `data/registry/` | **权威源台账 + 目录约定 + 资产映射** | 否 | `authority_sources.csv`、`zjzs_source_ledger.json/.csv`（考试院原件台账）、`school_charter_originals.json`（校方普通高校招生章程原文页台账）、`parent_qa_review.json`（未收录候选人工核定台账）、`parent_qa_ui_map.json`（101 条家长问题 ↔ 界面功能对账台账）、`school_website_candidates.json`（G-WEB 官网线索与站点自证结果） |
| `data/audit/` | 准确性/权威性审计报告、家长问答未收录问题埋点与每周候选台账 | 可保留最近 N 份 | `authority_audit_*.json`、`parent_qa_unmatched.jsonl`、`parent_qa_weekly_*.json` |
| `data/slim/` | 瘦身体检报告 | 可保留最近 N 份 | `slim_report_*.json` |
| `data/archive/` | 项目内归档（不推荐主用） | — | 仅当没有外部归档目录时 |
| `data/exports/` | 面向家长/学生的导出物 | 是（可再生成） | CSV/MD/JSON 方案 |

## 数据分级

- **A 级 原始证据**：官方原件、章程图片、PDF、OCR 页、浏览器挑战后全文。永不自动删除；
  只允许压缩后移到项目外归档，并保留 SHA-256 清单。
- **B 级 派生数据**：活动库、已结构化表、方案库。活动库永不删；派生表可重建，但需先确保上游 A 级证据在。
- **C 级 可再生缓存**： `__pycache__`、`.tmp/`、`tmp_ocr/`、`data/tmp/`、陈旧日志。可在备份后清理。
- **D 级 回滚保险**：快照与 `gaokao.db.bak*`。项目内只留最近 3 份，其余压缩归档到项目外。
  - 口径已与 `tools/project_slim.py --keep-recent 3`（默认值）对齐：**保留 3 个 `.db` + 对应 sidecar**。
  - 2026-12-11 修正：此前 `project_slim.py` 的正则把根目录 `gaokao.db.bak*-shm/-wal` 也当作快照条目，
    报「共 N 个 DB / 原地保留 6 个」，与 `ls data/snapshots/*.db | wc -l` 对不上。已排除 `-shm/-wal`，
    并把文案改成「条目（含 sidecar）」，避免误判。
  - **2026-12-28 落地**：项目内仅保留最近 3 份快照，且每份经 `VACUUM INTO` 真空（各 256.2 MB，共 768.6 MB）；
    主库同样真空（316.2→256.2 MB）。此前 12 份全量快照（3.8 GB）的全部回滚点已用
    `tools/snapshot_page_archive.py` 压成「基库 zip 63.3 MB + 差异页 2.28 MB」存在项目外
    `D:/work/projects/zhejiangzhiyuan_archive/snapshot_page_archive/`（12/12 SHA-256 重建校验通过），
    任意历史点可用 `restore <标签>` 精确还原。旧原型库与 `.dryrun_*` 干跑中间产物（130 文件 / 239.1 MB）
    归档在同级 `zhejiangzhiyuan_archive/legacy_assets/2026-12-28/`，附 `ARCHIVE_MANIFEST.json`。
    异地备份由 `tools/offsite_backup.py` 输出到 `D:/BaiduSyncdisk/zhejiangzhiyuan_backup/<日期>/`，
    每月自动任务执行 create + verify + 保留巡检（最近 3 个自然月，超期版本只报告、不自动删）。
    详见 `docs/架构设计/61-数据库精简与备份恢复SOP.md`。

## 迁移映射（已完成 2026-12-12）

| 现有路径 | 目标路径 | 处理原则 | 状态 |
|---|---|---|---|
| `raw/` | `data/raw/` | 先复制 + SHA-256 校验，再改所有引用 | ✅ 已删原件 |
| `pdf_images/` | `data/raw/pdf_images/` | 同上 | ✅ 已删原件 |
| `2025/` | `data/raw/2025/` | 先确认是否仍是输入源 | ✅ 已删原件 |
| `out/` | `data/exports/` | 可再生，清理前确认无引用 | ✅ 已删原件 |
| 根目录 `*.xlsx/*.xls/*.png` | `data/raw/school_lists/` | 高校名单/示例图，哈希后迁移 | ✅ 已删原件 |
| `gaokao_system/` | `data/legacy/gaokao_system/` 或删除 | 已确认过期；保留一份归档即可 | ✅ 已删原件 |

**执行结果**：16 项 / 161 文件全部迁入并逐份核过 SHA-256（`bad 0`），清单
`legacy_migration_manifest.json`；代码引用 42 处改写（`tools/rewrite_legacy_refs.py`），
残留复查 0 处；`healthcheck --strict` 全通过，治理测试 64 PASS，权威审计 PASS/0 错。
迁移后项目体积 4.002 GiB → 瘦身至 **2.767 GiB**。

**踩过的两个坑**：

1. `tools/rewrite_legacy_refs.py` 的正则要求「年份 + 批次 + 路径」，而 `RANK_SOURCES`
   的元组是「年份 + 路径」没有批次，导致 4 条一分一段路径漏改。修法：把批次段改为
   可选 `(?:(?:"一段"|"二段"),\s*)?`。
2. 同一条正则的捕获组写成 `(\s*...\"raw/plan/)`，替换串用 `\1data/raw/plan/`，
   结果拼出 `raw/plan/data/raw/plan/`。**替换串不能既保留前缀又追加同名前缀**；
   改为整段替换（捕获组只留 `\(` 和年份部分）。


## 铁律

1. 任何数据文件移动都必须同时更新代码引用与 `asset_manifest`；禁止「悄悄挪走」。
2. 权威源必须能在 `authority_sources.csv` 找到，否则审计报错。
3. 第三方站点只能用于**发现**官方源，不能作为入库依据。
4. `tools/project_slim.py` 默认 dry-run；未显式 `--apply --delete-archived` 不删原件。
