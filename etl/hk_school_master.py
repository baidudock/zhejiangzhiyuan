"""G-06 港校主数据补齐 + 提前批台账院校名截断修复（幂等，默认 dry-run）。

## 代号口径（来自投档线册 2023–2025 原文，不是猜测）

| 代号 | 院校 | 证据 |
|---|---|---|
| 4447 | 香港中文大学(深圳) | `school_place` 栏读作「深圳)(内地与港澳台地区合作办学)(广东·深圳」，是校名单元格文字溢出；专业为「经济管理试验班 / 理科试验班 / 人文科学试验班」，均为港中深的大类招生名 |
| 8101 | 香港中文大学（本部） | `school_place='香港'`，专业为「人文类 / 理科类 / 工科类 / 商科类 / 本科入学奖学金类」 |
| 8102 | 香港城市大学（本部） | `school_place='香港'`，专业按学院招「商学院 / 工学院 / 理学院 / 法律学院 / 计算学院」 |

## 为什么不能只加本部两校

投档线册的院校名单元格宽度不够，「香港中文大学(深圳)」被截成「香港中文大学」。
若不纠正台账里的 7 行，这 7 行会被错挂到本部院校，港中深反而丢数据。
`normalize_school_key()` 只剥离「双一流/中外合作」等层次标注括号，
「(深圳)」「(北京)」这类办学地点括号会完整保留（见 MEMORY.md 踩坑 7）。

幂等：`INSERT ... WHERE NOT EXISTS` + 条件 UPDATE；重复执行结果不变。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gaokao.db"

# 校内 ID 用合成序号段（教育部代码体系不覆盖香港本部高校）
NEW_SCHOOLS = (
    ("SX00128", "香港中文大学", "8101", "中国香港", "中国香港"),
    ("SX00129", "香港城市大学", "8102", "中国香港", "中国香港"),
)

# 投档线册院校名单元格宽度不够，尾部括号溢出到「所在地」列。
# 全库扫描 school_place LIKE '%)%' 共 3 组，逐一确认后回写。
NAME_FIX = {
    "4447": ("香港中文大学(深圳)", "广东·深圳"),
    "3325": ("中国人民大学(苏州校区)", "江苏·苏州"),
    "9150": ("陆军工程大学(人防)", "江苏·南京"),
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只报告）")
    args = ap.parse_args()

    if not DB.exists():
        print(f"数据库不存在：{DB}")
        return 2
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    before = {}
    for code in ("4447", "8101", "8102"):
        before[code] = con.execute(
            "SELECT COUNT(*) FROM pre_batch_line WHERE school_code=?", (code,)
        ).fetchone()[0]

    print("台账按代号：", before)
    print("拟新增院校：", [(s[0], s[1], s[2]) for s in NEW_SCHOOLS])
    print("拟修正截断校名：", [(k, v[0]) for k, v in NAME_FIX.items()])
    print("拟回填港校 school_id：", sum(before.values()), "行")

    if not args.apply:
        print("dry-run，未写库。加 --apply 执行。")
        con.close()
        return 0

    # 1) 本部两校
    for sid, name, code, prov, city in NEW_SCHOOLS:
        exists = con.execute(
            "SELECT 1 FROM core_school WHERE school_id=? OR name=? OR zj_code=?",
            (sid, name, code)).fetchone()
        if exists:
            con.execute("""UPDATE core_school
                              SET zj_code=?, in_zj=1, province=?, city=?,
                                  level='本科', ownership='公办', first_year=2023,
                                  latest_year=2025, match_status='manual'
                            WHERE name=?""", (code, prov, city, name))
        else:
            con.execute("""INSERT INTO core_school(
                    school_id, name, name_raw, short_name, province, city, level,
                    ownership, zj_code, in_zj, first_year, latest_year, match_status)
                    VALUES(?,?,?,?,?,?,'本科','公办',?,1,2023,2025,'manual')""",
                        (sid, name, name, name, prov, city, code))

    # 2) 4447 → 港中深（已存在，但代号和在浙招生标记为空）
    con.execute("""UPDATE core_school
                      SET zj_code='4447', in_zj=1, first_year=2023, latest_year=2025
                    WHERE name=? AND (zj_code IS NULL OR zj_code<>'4447' OR in_zj<>1)""",
                (NAME_FIX["4447"][0],))

    # 3) 修正台账里被截断的校名/所在地
    for code, (name, place) in NAME_FIX.items():
        con.execute("""UPDATE pre_batch_line
                          SET school_name=?, school_place=?
                        WHERE school_code=? AND school_name<>?""",
                    (name, place, code, name))

    # 4) 回填 school_id（只填未挂接行；resolved 行不动）
    n = con.execute("""UPDATE pre_batch_line
                          SET school_id = (
                              SELECT s.school_id FROM core_school s
                               WHERE s.zj_code = pre_batch_line.school_code)
                        WHERE resolve_status='unresolved' AND school_id IS NULL
                          AND EXISTS (SELECT 1 FROM core_school s
                                       WHERE s.zj_code=pre_batch_line.school_code)""").rowcount
    con.commit()

    left = con.execute("""SELECT COUNT(*) FROM pre_batch_line
                           WHERE resolve_status='unresolved' AND school_id IS NULL""").fetchone()[0]
    by_code = dict(con.execute("""SELECT school_code, COUNT(*) FROM pre_batch_line
                                   WHERE resolve_status='unresolved'
                                   GROUP BY school_code""").fetchall())
    print(f"已回填 school_id：{n} 行；仍无 school_id：{left} 行")
    print("按代号：", by_code)
    con.close()
    return 0 if left == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
