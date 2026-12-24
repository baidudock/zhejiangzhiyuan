# tools/archive · 历史一次性诊断脚本归档

本目录存放**已结案、全仓无代码/文档引用**的历史诊断脚本，仅作溯源备查，不进入日常测试编排（`tools/verify_all.py` 的测试收集只扫 `tools/test_*.py`，不受影响）。

## diag_g06/（2026-12-24 归档，共 12 个）

来源：原 `tools/diag_g06_*.py`（2026-12-10 G-06 计划层 OCR 单元格切分/识别诊断阶段产物）。

归档筛选条件（全部满足才移动）：
1. git 已跟踪且工作区无未提交改动；
2. 全仓 `docs/`、`tools/`、`etl/`、`.github/workflows/`、`webapp/` 的 md/py/yml/html 文本中**零引用**；
3. 不属于 `test_*.py`，不被 `healthcheck.py` / `verify_all.py` 引用。

移动时同步调整：脚本内 `Path(__file__).resolve().parents[1]` → `parents[3]`，使脚本从深一层目录仍可定位项目根并运行。

清单：`diag_g06_ascii`、`diag_g06_cells`、`diag_g06_charocr`、`diag_g06_cols`、`diag_g06_iou`、`diag_g06_items`、`diag_g06_loo`、`diag_g06_margin`、`diag_g06_merge`、`diag_g06_perchar`、`diag_g06_reconly`、`diag_g06_table`。
