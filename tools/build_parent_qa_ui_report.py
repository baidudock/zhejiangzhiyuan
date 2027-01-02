"""从 parent_qa_ui_map.json 同源生成家长可读对账报告。只读数据库，只写报告文件。

运行：python tools/build_parent_qa_ui_report.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))

import parent_ui_map as M  # noqa: E402

OUT = ROOT / "docs" / "家长问答-界面功能对账报告.md"


def main() -> int:
    rep = M.coverage_report(include_catalog=True)
    s = rep["summary"]
    lines: list[str] = [
        "# 家长提问 ↔ 界面功能对账报告",
        "",
        f"- 生成日期：{M._load()['meta']['date']}｜依据：`docs/家长问答-题库草案.json`（101 条标准问题、609 个别问法）",
        "- 同源台账：`data/registry/parent_qa_ui_map.json`；界面入口：首页 →「问答↔功能」（`/api/parent/qa-coverage`）",
        "- 自检结论：" + ("通过" if not rep["consistency_errors"] else "失败：" + "；".join(rep["consistency_errors"])),
        "",
        "## 一、总体结论",
        "",
        f"101 条家长标准问题中，**{s['ui_operable']} 条（{round(s['ui_operable_ratio'] * 100, 1)}%）有明确的界面操作路径**；"
        f"其中 {s['by_coverage']['direct']} 条可直接在界面读出答案，{s['by_coverage']['partial']} 条由界面给出核心数据或口径片段、"
        "完整解释再由问答框与官方原文补全。其余 "
        f"{s['by_coverage']['qa_only']} 条为纯政策规则问答（界面无对应数据操作，但标准答案附考试院/教育部原文），"
        f"{s['by_coverage']['gap']} 条库内确实没有结构化记录，界面与问答都如实写「我们不知道」，不推测。",
        "",
        "| 覆盖方式 | 条数 | 判定标准 |",
        "|---|---:|---|",
    ]
    for k in ("direct", "partial", "qa_only", "gap"):
        lines.append(f"| {s['by_coverage_label'][k]} | {s['by_coverage'][k]} | {s['definitions'][k]} |")

    lines += ["", "## 二、按分类分布", "", "| 分类 | 总数 | 界面直接可答 | 界面数据+问答补全 | 仅规则问答 | 库内无记录 |", "|---|---:|---:|---:|---:|---:|"]
    for cat, c in s["by_category"].items():
        lines.append(f"| {cat} | {c['total']} | {c['direct']} | {c['partial']} | {c['qa_only']} | {c['gap']} |")

    lines += ["", "## 三、界面功能清单（19 项，均已上线）", "", "| 编号 | 功能 | 入口 | 可回答的主要内容 |", "|---|---|---|---|"]
    for f in rep["function_catalog"]:
        lines.append(f"| {f['id']} | {f['label']} | `{f['url']}` | {f['note']} |")

    for cov, title in [
        ("direct", "四、界面直接可答"),
        ("partial", "五、界面给数据/口径 + 问答补全"),
        ("qa_only", "六、仅规则问答 + 官方原文"),
        ("gap", "七、库内无记录，如实答「不知道」"),
    ]:
        rows = [r for r in rep["rows"] if r["coverage"] == cov]
        title = f"{title}（{len(rows)} 条）"
        lines += ["", f"## {title}", "",
                  "| 题号 | 标准问题 | 界面操作路径 | 依据 / 建议补功能 |",
                  "|---|---|---|---|"]
        for r in rows:
            fl = "；".join(f"{f['label']}（{f['url']}）" for f in r["functions"])
            basis = r["basis"].replace("|", "\\|")
            if r["suggested_feature"]:
                basis += f"；**建议补功能**：{r['suggested_feature']}"
            lines.append(f"| {r['id']} | {r['question']} | {fl}：{r['ui_operation']} | {basis} |")

    lines += [
        "", "## 八、本轮补齐的界面操作", "",
        "1. **位次 → 分数实时换算（Q17）**：首页「生成方案 → 按位次」输入 5800 即显示「对应分数约 665 分」，走 `/api/reference/score-rank?rank=`。",
        "2. **历年浙江普通类分段线表（Q74/Q75/Q76）**：首页「数据说明」新增 2021–2026 一段/二段/特控线真实入库表，每行附考试院当年原文；2021 二段线原文 266 与活库 280 的差异在表内如实标注，未擅改活库。",
        "3. **问答↔功能对账页（本自查结果本身）**：首页新增「问答↔功能」视图，可按分类/覆盖方式/关键词筛选 101 条映射，点功能直达对应页面，点「去提问」自动带入标准问题。",
        "4. **院校层次筛选（Q38）**：录取查询新增「院校层次」下拉与明细表列筛选（985 / 211 / 双一流 / 其他），按教育部核定主体院校口径，分校区/医学院等临时口径行不单独计入；浙江双一流筛选结果为浙江大学、中国美术学院、宁波大学 3 所，与 Q38 答案一致。活库 `core_school.is_211` 对宁波大学标 1 与教育部 211 工程名单（浙江仅浙大）的差异在页面明示并列待人工复核，未擅改活库。",
        "",
        "## 九、建议补功能（按优先级）", "",
        "- **P1**：人工核定 `core_school.is_211` 对宁波大学的标记（当前活库为 1，与 211 工程名单及 Q38 标准答案不一致）；核定前界面按活库真实标记呈现并明示差异。",
        "- **P1**：Q47/Q101 在招生单元详情展示该校学科评估与一流本科专业建设点清单（库内已有 `ref_discipline_eval`、`ref_first_class_major`）。",
        "- **P1**：Q56 首页顶部固定展示当年志愿填报时间窗（取自考试院原文台账）；Q05/Q11 在方案/单元详情口径说明中补「无服从调剂」「缴费与退档」提示。",
        "- **P1**：Q22 增设「特殊类型招生」政策专题页，集中三位一体/强基/军校/公安的报考条件与原文。",
        "- **P2**：Q80/Q91/Q97/Q103/Q105 属库内无权威结构化记录，只有取得校方官方后勤/收费原件后才可开放「校园生活成本」等功能；在此之前保持「我们不知道」，不用第三方点评或估算顶替。",
        "",
    ]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {OUT} ({len(lines)} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
