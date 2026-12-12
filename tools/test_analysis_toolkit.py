"""analysis_toolkit L1+L2 回归断言。

只读，不改库。运行：python tools/test_analysis_toolkit.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))

import analysis as A  # noqa: E402
import service  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}")


def main() -> int:
    con = service.connect()
    try:
        r = A.rank_deviation_scan(2025, 2024, 3000, limit=50)
        ok(r["total"] >= r["returned"], "偏差扫描总数不小于返回数")
        ok(all(x["base_rank"] and x["target_rank"] for x in r["rows"]),
           "偏差扫描每行都有两侧位次")
        ok(all(abs(x["delta"]) >= 3000 for x in r["rows"]),
           "偏差扫描结果全部达到阈值")
        # 一段/二段是两次独立投档，禁止跨段配对
        ok(all(x["batch"] in ("一段", "二段") for x in r["rows"]),
           "偏差扫描按批次配对并回传批次")
        zero = A.rank_deviation_scan(2025, 2024, 0, limit=1)
        ok(zero["total"] > r["total"], "阈值归零后命中数不减")
        try:
            A.rank_deviation_scan(2025, 2025, 3000)
            ok(False, "同年比较必须报错")
        except ValueError:
            ok(True, "同年比较必须报错")

        sid = con.execute("SELECT school_id FROM core_school WHERE name=?",
                          ("嘉兴南湖学院",)).fetchone()[0]
        emp = A.school_employment(sid)
        ok(emp["data"] and emp["rows"] > 0, "存活专业级就业可汇总")
        ok(all(m["metrics"] and all(x["source_url"] for x in m["metrics"])
               for m in emp["data"]), "每条就业指标可回指来源")
        # 就业表的 major_name 与 core_program.base_name 口径不完全一致，
        # 取交集里的专业做趋势测试，避免用「只在就业表出现」的名字。
        admit_majors = {x[0] for x in con.execute(
            "SELECT DISTINCT base_name FROM core_program WHERE school_id=?", (sid,))}
        shared = [m["major"] for m in emp["data"] if m["major"] in admit_majors]
        ok(bool(shared), "就业专业与招生专业存在可比对交集")
        major = shared[0] if shared else ""
        tr = A.school_major_trend(sid, major)
        ok(len(tr["rows"]) > 0, "某校某专业位次趋势可查")
        ok(all(tr["rows"][i]["year"] <= tr["rows"][i + 1]["year"]
               for i in range(len(tr["rows"]) - 1)), "趋势按年份升序")

        pid = con.execute("""SELECT program_id FROM core_program WHERE year=2025
                             ORDER BY program_id LIMIT 1""").fetchone()[0]
        td = A.rank_trend(pid)
        ok("lineage_key" in td and isinstance(td["history"], list),
           "招生单元趋势返回血缘与历年记录")
        sr = A.search_schools("嘉兴南湖")
        ok(any(x["school_id"] == sid for x in sr["results"]), "校名可检索到 school_id")
    finally:
        con.close()

    print(f"analysis_toolkit: PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
