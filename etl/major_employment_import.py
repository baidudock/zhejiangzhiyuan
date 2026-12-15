"""G-10 专业级就业画像导入器（幂等）。

用法：
    python etl/major_employment_import.py            # 试跑，只报统计
    python etl/major_employment_import.py --apply    # 写库（须显式 --allow-full-reload）

    # 推荐的按校增量导入：不清空任何既有行
    python etl/major_employment_import.py --incremental --only-school 安徽财经大学
    python etl/major_employment_import.py --incremental --only-school 安徽财经大学 --apply

输入（由 etl/major_employment_extract.py 产出）：
    data/major_employment_candidates.json —— 专业级数值指标
    data/major_target_candidates.json     —— 专业级行业/职业去向

铁律：
    1. 一条 = 一个「学校 × 专业 × 指标 × 层次」的一次原始观测。
       同一组合有多条时不在原始层覆盖，交给 v_major_employment 加权聚合。
    2. major_id 可空：报告里的专业名可能是研究生学位点，或该校该专业
       在浙江普通类未招生，强行挂接只会造出错误画像。
    3. 学校必须能落到 core_school.school_id，落不进去的整校跳过并报告。
    4. 保留 source_line / source_caption，任何数值可回溯原文。
    5. ★ 增量模式（--incremental）只写指定学校，且默认排除「研究生」
       层：硕士专业名可能与在浙本科招生专业共用 major_id，混进来会把
       硕士就业画像挂到本科志愿上。整表重灌必须显式 --allow-full-reload。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
SCHEMA = ROOT / "data" / "schema.sql"
NUM_CAND = ROOT / "data" / "major_employment_candidates.json"
TXT_CAND = ROOT / "data" / "major_target_candidates.json"
sys.path.insert(0, str(ROOT / "etl"))

# 指标 → 口径单位。★ 2026-12-09（G-19）：这是 `ref_employment_indicator`
# 的**重复定义**，只作字典缺行时的兜底；正常路径一律读字典的 unit_canonical。
# 事故背景：这里写 `元`、校级导入写 `元/月`，同一指标两种单位并存，
# 聚合时被当成同量纲相加。
METRIC_UNIT = {
    "graduation_rate": "%",
    "employment_rate": "%",
    "further_study_rate": "%",
    "major_relatedness": "%",
    "avg_monthly_salary": "元/月",
}


def load_unit_map(con) -> dict[str, str]:
    """从 ref_employment_indicator 读权威单位；字典缺失才退回 METRIC_UNIT。"""
    try:
        rows = con.execute(
            "SELECT metric_code, unit_canonical FROM ref_employment_indicator"
        ).fetchall()
    except sqlite3.Error:
        return dict(METRIC_UNIT)
    m = {r[0]: r[1] for r in rows if r[1]}
    return m or dict(METRIC_UNIT)

SOURCE_TYPES = {"official_school", "official_edu", "media_quote", "third_party"}


def ddl() -> str:
    from schema_guard import assert_scoped, segment

    sql = segment("G10")
    assert_scoped(sql, {"ref_major_employment", "ref_major_target",
                        "v_major_employment", "v_major_target",
                        "v_major_profile", "v_program_employment"})
    return sql


def resolve_school(con, matcher, name: str) -> tuple[str, str]:
    """校名 → school_id；更名归并后落到 canonical id。"""
    if not name:
        return "", "empty"
    sid, how = matcher(name)
    if not sid:
        return "", how or "not_found"
    row = con.execute(
        "SELECT merged_into FROM core_school WHERE school_id=?", (sid,)
    ).fetchone()
    if row and row[0]:
        sid = row[0]
        how = (how or "") + "+merged"
    return sid, how


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", default=str(DB), help="数据库路径（测试用）")
    ap.add_argument("--num-file", default=str(NUM_CAND), help="数值候选文件")
    ap.add_argument("--txt-file", default=str(TXT_CAND), help="文本候选文件")
    ap.add_argument("--incremental", action="store_true",
                    help="按校增量导入，不清空任何表；必须配合 --only-school 或 --school-id")
    ap.add_argument("--only-school", default="", help="只导入指定校名（逗号分隔）")
    ap.add_argument("--school-id", default="", help="直接指定 school_id，跳过校名匹配")
    ap.add_argument("--include-graduate", action="store_true",
                    help="增量模式下也导入研究生层（默认排除，避免串层）")
    ap.add_argument("--allow-full-reload", action="store_true",
                    help="显式授权整表重灌（危险；增量导入不需要）")
    args = ap.parse_args()

    schools = {s.strip() for s in args.only_school.split(",") if s.strip()}

    if args.apply and not args.incremental and not args.allow_full_reload:
        print("拒绝：--apply 默认禁止整表重灌。请改用 "
              "--incremental --only-school <校名> --apply；"
              "确需全量重建请显式加 --allow-full-reload。")
        return 2
    if args.incremental and not (schools or args.school_id):
        print("拒绝：--incremental 必须指定 --only-school 或 --school-id。")
        return 2

    num_rows = json.loads(Path(args.num_file).read_text(encoding="utf-8"))
    txt_rows = json.loads(Path(args.txt_file).read_text(encoding="utf-8"))

    def keep(r: dict) -> bool:
        if schools and r.get("school") not in schools:
            return False
        if args.incremental and not args.include_graduate \
                and r.get("level_scope") == "研究生":
            return False
        return True

    skipped_school = sum(1 for r in num_rows + txt_rows
                         if schools and r.get("school") not in schools)
    skipped_graduate = sum(1 for r in num_rows + txt_rows
                           if args.incremental and not args.include_graduate
                           and r.get("level_scope") == "研究生")
    num_rows = [r for r in num_rows if keep(r)]
    txt_rows = [r for r in txt_rows if keep(r)]

    if args.apply and not args.incremental:
        # 全量重建必须留快照；apply_segment 自带 emergency_snapshot 与事务。
        from schema_guard import apply_segment
        apply_segment(Path(args.db), "G10",
                      allowed={"ref_major_employment", "ref_major_target",
                               "v_major_employment", "v_major_target",
                               "v_major_profile", "v_program_employment"},
                      allow_data_loss=True)

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row

    if args.apply:
        if args.incremental:
            # ★ 绝不跑 ddl()：G10 段自带 DROP TABLE，会把既有行清空。
            for t in ("ref_major_employment", "ref_major_target"):
                if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                   (t,)).fetchone():
                    print(f"拒绝：增量模式下目标表 {t} 不存在；请先在空库上初始化 schema。")
                    return 2
        else:
            con.execute("DELETE FROM ref_major_employment")
            con.execute("DELETE FROM ref_major_target")

    matcher = None
    if not args.school_id:
        from charter_extract import build_matcher
        matcher = build_matcher(con)

    school_cache: dict[str, str] = {}
    unknown_schools: list[tuple[str, str]] = []
    n_emp = n_tgt = 0
    no_major = Counter()
    metric_ct = Counter()
    unit_map = load_unit_map(con)
    selected: list[dict] = []
    for r in num_rows:
        sch = r.get("school") or ""
        if sch not in school_cache:
            sid, how = (args.school_id, "explicit") if args.school_id \
                else resolve_school(con, matcher, sch)
            school_cache[sch] = sid
            if not sid:
                unknown_schools.append((sch, how))
        sid = school_cache[sch]
        if not sid:
            continue
        metric = r["metric"]
        if metric not in unit_map:
            continue
        st = r.get("source_type") or "media_quote"
        if st not in SOURCE_TYPES:
            st = "media_quote"
        conf = "high" if st in ("official_school", "official_edu") else "medium"
        if not r.get("major_id"):
            no_major[metric] += 1
        metric_ct[metric] += 1
        if args.apply:
            con.execute(
                """INSERT OR REPLACE INTO ref_major_employment
                   (school_id,major_id,major_name,metric_code,value_num,unit,
                    level_scope,grad_count,employed_count,college,grad_year,
                    source_type,source_title,source_url,source_caption,
                    source_line,confidence)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, r.get("major_id") or None, r["major"], metric,
                 r["value"], unit_map[metric],
                 r.get("level_scope") or "全体",
                 r.get("grad_count"), r.get("employed_count"),
                 r.get("college") or None, r.get("grad_year"),
                 st, r.get("source_title"), r.get("source_url"),
                 r.get("caption"), r.get("line"), conf))
        selected.append({"school": sch, "school_id": sid, "major": r["major"],
                         "major_id": r.get("major_id") or "", "metric": metric,
                         "value": r["value"], "level_scope": r.get("level_scope"),
                         "grad_year": r.get("grad_year"),
                         "caption": r.get("caption"), "source_url": r.get("source_url")})
        n_emp += 1

    for r in txt_rows:
        sch = r.get("school") or ""
        if sch not in school_cache:
            sid, how = (args.school_id, "explicit") if args.school_id \
                else resolve_school(con, matcher, sch)
            school_cache[sch] = sid
            if not sid:
                unknown_schools.append((sch, how))
        sid = school_cache[sch]
        if not sid:
            continue
        st = r.get("source_type") or "media_quote"
        if st not in SOURCE_TYPES:
            st = "media_quote"
        conf = "high" if st in ("official_school", "official_edu") else "medium"
        if not r.get("major_id"):
            no_major[r["target_type"]] += 1
        metric_ct[r["target_type"]] += 1
        if args.apply:
            con.execute(
                """INSERT OR REPLACE INTO ref_major_target
                   (school_id,major_id,major_name,target_type,target_value,
                    level_scope,college,grad_year,source_type,source_title,
                    source_url,source_caption,source_line,confidence)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, r.get("major_id") or None, r["major"],
                 r["target_type"], r["target"],
                 r.get("level_scope") or "全体", r.get("college") or None,
                 r.get("grad_year"), st, r.get("source_title"),
                 r.get("source_url"), r.get("caption"), r.get("line"), conf))
        n_tgt += 1

    if args.apply:
        con.commit()

    print("学校解析：")
    for sch, sid in sorted(school_cache.items()):
        print(f"  {'OK ' if sid else 'MISS'} {sch} -> {sid or '(未匹配)'}")
    if unknown_schools:
        print("未匹配学校：")
        for sch, how in unknown_schools:
            print(f"  ! {sch} ({how})")
    print()
    print("写入行数：数值", n_emp, " 文本", n_tgt)
    print("按指标：", dict(metric_ct))
    print("未能挂接 major_id：", dict(no_major))
    if args.incremental:
        print(f"过滤：非目标学校 {skipped_school} 条；"
              f"研究生层 {skipped_graduate} 条（默认不导入）")
        for r in selected:
            print("  逐条 | {school_id} | {major}({major_id}) | {metric}={value} "
                  "| {level_scope} | {grad_year} | {caption}".format(**r))
    if args.apply:
        print("库内计数：",
              "ref_major_employment", con.execute(
                  "SELECT COUNT(*) FROM ref_major_employment").fetchone()[0],
              "ref_major_target", con.execute(
                  "SELECT COUNT(*) FROM ref_major_target").fetchone()[0])
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
