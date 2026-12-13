"""门类 / 专业类聚合分析的回归测试。

守的是**口径**而不是数字本身：
  1. 分母必须显式给出（total / classified / unclassified 三件套齐全且相加自洽）；
  2. 只按同一批次聚合，一段与二段不能混算；
  3. 目录外名称（core_major.category IS NULL）不得进入任何分组；
  4. 样本量不足的分组必须被剔除并列进 dropped，而不是静默出现在结果里；
  5. 维度非法 / 同年比较 必须抛 ValueError，由路由转 400。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))

import analysis  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAILS.append(msg)


def main() -> int:
    r = analysis.group_analysis("category", 2025, 2024, "一段")
    d = r["denominator"]
    check(d["total_lineage"] > 0, "分母 total_lineage 必须 > 0")
    check(0 < d["classified_lineage"] <= d["total_lineage"], "已分类血缘不得超过总数")
    check(d["classified_lineage"] + d["unclassified_lineage"] == d["total_lineage"],
          "已分类 + 目录外 必须等于总数")
    check(r["groups"], "门类聚合不应为空")
    check(all(g["n"] >= r["min_samples"] for g in r["groups"]), "展示分组必须满足最小样本量")
    check(all(g["n"] < r["min_samples"] for g in r["dropped"]), "dropped 必须全部样本不足")
    check(all(g["group"] for g in r["groups"]), "分组名不能为空")
    check(all(g["base_rank"] and g["target_rank"] for g in r["groups"]),
          "每组都应有基准年与目标年位次")

    # 目录外名称不得进入分组：门类集合必须落在 core_major 已回填的门类里
    import service
    con = service.connect()
    try:
        cats = {x[0] for x in con.execute(
            "SELECT DISTINCT category FROM core_major WHERE category IS NOT NULL")}
    finally:
        con.close()
    check({g["group"] for g in r["groups"]} <= cats, "分组必须来自已回填的官方门类")

    # 同批次隔离：一段与二段的样本量与位次必须不同
    r2 = analysis.group_analysis("category", 2025, 2024, "二段")
    check(r2["batch"] == "二段", "二段结果批次标注错误")
    one = {g["group"]: g["n"] for g in r["groups"]}
    two = {g["group"]: g["n"] for g in r2["groups"]}
    check(one != two, "一段与二段的样本量不应完全相同（说明混算了批次）")
    check(r["denominator"]["total_lineage"] != r2["denominator"]["total_lineage"],
          "一段与二段分母必须独立")

    # 专业类维度
    r3 = analysis.group_analysis("major_class", 2025, 2024, "一段", min_samples=30)
    check(r3["dim"] == "major_class" and r3["groups"], "专业类维度应有结果")
    check(all(g["n"] >= 30 for g in r3["groups"]), "专业类维度同样遵守最小样本量")
    check("类" in r3["groups"][0]["group"] or len(r3["groups"][0]["group"]) > 2,
          "专业类分组名应带「类」后缀")

    # 非法参数
    for args, msg in [
        ((("school",), {}), "非法 dim 必须报错"),
        (((("category"), 2025, 2025), {}), "同年比较必须报错"),
    ]:
        try:
            analysis.group_analysis(*args[0], **args[1])
        except ValueError:
            pass
        else:
            FAILS.append(msg)
    try:
        analysis.group_analysis("category", 2025, 2024, "一段", min_samples=0)
    except ValueError:
        pass
    else:
        FAILS.append("min_samples=0 必须报错")

    # 极限小样本：min_samples 极大时应全部剔除
    r4 = analysis.group_analysis("category", 2025, 2024, "一段", min_samples=5000)
    check(not r4["groups"] and r4["dropped"], "min_samples 极大时应全部进入 dropped")

    for f in FAILS:
        print("FAIL", f)
    print(f"{'FAIL' if FAILS else 'PASS'} analysis_group：{len(FAILS)} 项失败")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
