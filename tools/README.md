# tools — 巡检、修复与校验

## 可重复执行的修复工具（改数据，需显式 `--apply`）

| 脚本 | 用途 | 幂等 |
|---|---|---|
| `_fix_s2_shift.py` | 修一段记录 `min_score_s2/min_rank_s2` 的列位错位（4,123 条）。干跑只报告；`--apply` 按同 program 的二段记录回填，取不到则置空不猜 | 是（修完再跑剩 0） |
| `_clean_pollution.py` | 清一段记录上被提前批污染的平均分（393 条） | 是 |
| `_rollback_scores.py` | 按 `_plan_rollback.json` 回滚被覆盖的投档分（95 条）。**只应执行一次**，重复执行会把正确值改错 | 否 |
| `_plan_rollback.py` | 生成 `_plan_rollback.json`，是 `_rollback_scores.py` 的输入 | 只读 |

## 巡检与校验（只读，不改数据）

| 脚本 | 用途 |
|---|---|
| `healthcheck.py` | 40 项「物理上不可能」断言，覆盖录取（A–H）、章程（I–M）、体检（N–O）、计划（P–Q）、军警专门标准（R–V）、就业薪资（W–Z）、公安提前批计划（AA–AF）、军校专业级计划（AG–AM）。`--strict` 有异常时退出码 1，可进 CI |
| `charter_gate.py` | 招生章程硬约束校验器，架构文档 C2–C5 的独立实现。输出 block/warn + 来源 URL，可复核 |
| `physical_gate.py` | G-11b 体检结论判定器（C2）。20 条国家标准规则，按三部分严重级别判定 |
| `special_gate.py` | G-13 军警专门准入判定器。42 条公安/军校规则，体测按「四项中三项合格」聚合 |
| `military_plan_import.py` | G-20 军校专业级计划导入（目录驱动）。`--status` 覆盖表、`--template` 生成骨架、`--apply` 建军籍单元 |
| `wx_fetch.py` | 微信公众号文章抓取。桌面 UA 会被风控打回空壳，**必须用移动 UA**；正文取 `#js_content` |
| `ppsuc_plan_fetch.py` | 中国人民公安大学官方招生计划采集。需 Csrf-Token + Origin + X-Requested-With，否则 403 |

```bash
python tools/healthcheck.py --strict
python tools/charter_gate.py --school 首都师范大学 --english 55 --limit 5
python tools/physical_gate.py --import-rules
python tools/physical_gate.py --demo                          # 色弱考生
python tools/charter_gate.py --program <id> --physical color_weak   # 合并判定

python tools/special_gate.py --import-rules                   # 军警专门规则
python tools/special_gate.py --stats                          # 范围命中统计
python tools/special_gate.py --demo --json                    # 虚拟公安专业判定
python tools/charter_gate.py --school 中国人民警察大学 --special gender:男 --special color_vision:color_weak
```

## G-11 采集（在 etl/，可重复执行）

```bash
python etl/charter_index.py                 # 抓 2,849 篇章程索引
python etl/charter_extract.py --apply       # 并发下载 + 条款抽取，幂等
python etl/import_profile.py --apply        # 导入学科评估与院校排名画像，幂等
python etl/plan_discover.py                 # 发现浙江高校招生计划页（可重复）
python etl/plan_extract.py --apply          # 解析HTML表格入库，幂等
python etl/plan_backfill.py --apply         # 学费/学制回填 core_program，幂等
python etl/plan_ocr.py --apply              # 图片表OCR（需 rapidocr-onnxruntime）
python etl/employment_import.py --apply     # 就业率/薪资画像种子数据，幂等
python etl/police_plan_import.py --check    # 公安提前批图片表格转录校验
python etl/police_plan_import.py --apply    # 公安提前批招生单元入库，幂等
python etl/special_plan_import.py --check   # 军校/部属公安院校总量校验
python etl/special_plan_import.py --apply   # 院校层级计划 + 部属公安专业级单元（目录驱动），幂等
python etl/military_plan_import.py --check  # 军校专业级计划校验
python etl/military_plan_import.py --apply  # 军校 18 校主数据 + 军籍单元 + 2025 录取分，幂等
python etl/military_plan_import.py --status # 22 所提前批院校专业级覆盖表
python etl/military_plan_import.py --template 陆军工程大学  # 生成填空骨架
python etl/wx_fetch.py <url> --grep 浙江     # 抓微信文章正文（移动 UA 才过风控）
```

原件缓存在 `data/charter/html/`，重跑不重复下载。详见
`docs/架构设计/06-招生章程结构化落地报告.md`。

## diag/ — 一次性诊断脚本（结论已进文档，仅作留证）

这批脚本是排查 G-03 过程中随手写的探针，各自只回答一个具体问题，**不再维护**：

- `_probe_admit*.py`：录取数与计划数的比值口径
- `_probe_bad*.py`：解析异常行定位（三轮迭代）
- `_probe_breakdown.py`：未匹配记录构成
- `_probe_guard.py`：批次守卫命中情况
- `_probe_page.py` / `_scan_heads.py`：PDF 页面与表头碎片
- `_probe_score_diff.py`：投档分不一致明细
- `_probe_split.py`：一/二段分写
- `_probe_unmatched.py`：未匹配院校/专业聚合

结论见 `docs/架构设计/05-实际录取数落地报告.md`。要复现某个数字时优先查报告的「复核方式」一节，
那里给的是可直接跑的正规 SQL，而不是这些脚本。

## G-21 取数修正（2026-12-05）

- **`cppsu`→`cppu`、`zzpc`→`zzpu`、`armyengineer`→`aeu`、`afeu`→`afeu.edu.cn`**：之前的「不可达」实为域名拼错。排查顺序：`nslookup` 看 NXDOMAIN → `--noproxy '*'` 直连对照 → 再怀疑代理。
- **部属公安 5 校专业级已 100% 落库**（191/191），数据文件在 `data/police/police_major/*.json`，导入器 `etl/special_plan_import.py --apply`。
- 详见 `docs/架构设计/13-G21取数阻断结论修正报告.md`。
