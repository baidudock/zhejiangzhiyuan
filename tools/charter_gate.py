"""章程硬约束校验器：架构文档 C2–C5 的独立实现。

为什么独立：架构设计要求「生成时过滤」与「提交前校验」双实现互校。
本模块只读数据库和考生画像，不调用任何生成逻辑，也不会自行放宽条件。
每条拦截结论都带章程来源 URL，可人工复核。

重要口径：
  - 章程未提及（字段为 NULL）一律按「未知」处理，只给 warn，绝不按「无限制」放行。
  - 体检限制需要结构化体检结论，当前只输出 warn，不做自动拦截（见 G-11 剩余缺口）。
  - 单科门槛带 scope（专业名），只在该专业上生效，不误伤同校其他专业。

用法：
    python tools/charter_gate.py --school 中国刑事警察学院 --gender 女 --english 100
    python tools/charter_gate.py --program 2025-S4133010335-229b7ef5 --english 100
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "data" / "gaokao.db"
SUBJECT_MIN_RE = re.compile(r"^(?P<scope>[^:]+):(?P<subject>[^>]+)>=(?P<value>\d+)分$")


def parse_subject_min(s: str | None) -> list[dict]:
    if not s:
        return []
    out = []
    for part in s.split("; "):
        m = SUBJECT_MIN_RE.match(part.strip())
        if m:
            out.append({
                "scope": m.group("scope"),
                "subject": m.group("subject"),
                "min": int(m.group("value")),
            })
    return out


def scope_matches(scope: str, enroll_name: str | None, school_name: str) -> bool:
    """章程里的专业范围能否覆盖到这个招生单元。"""
    if scope in ("all", "全校", "所有专业"):
        return True
    name = enroll_name or school_name
    # 章程写「涉外警务专业」，招生专业名常写作「涉外警务」或「涉外警务类」
    s = re.sub(r"(专业|方向|类)$", "", scope.strip())
    return s in name or name in s


def check(con: sqlite3.Connection, rows: list[sqlite3.Row], profile: dict,
          physical: dict | None = None, special: dict | None = None) -> list[dict]:
    results = []
    scores = profile.get("scores") or {}
    scores.update({k: v for k, v in (profile.get("scores") or {}).items()})
    # 考生通常只报英语成绩，而章程常写「外语」——两者视为同一科
    if profile.get("english") is not None:
        scores.setdefault("英语", profile["english"])
        scores.setdefault("外语", profile["english"])
    scores.setdefault("语文", profile.get("chinese"))
    scores.setdefault("数学", profile.get("math"))

    for r in rows:
        r = dict(r)
        blocks = []
        warns = []

        for item in parse_subject_min(r.get("subject_min")):
            if not scope_matches(item["scope"], r.get("enroll_name"), r["school_name"]):
                continue
            label = "全校" if item["scope"] == "all" else item["scope"]
            got = scores.get(item["subject"])
            if got is None:
                warns.append(f"章程要求{label}{item['subject']}≥{item['min']}分，未提供该科成绩")
            elif got < item["min"]:
                blocks.append(f"{label}{item['subject']}要求≥{item['min']}分，实际{got}分")

        lang = r.get("language_limit")
        if lang:
            want = profile.get("language")
            if not want:
                warns.append(f"章程限外语语种 {lang}，未提供语种")
            elif want not in lang:
                blocks.append(f"章程限外语语种 {lang}，考生为 {want}")

        gender = r.get("gender_limit")
        if gender:
            g = profile.get("gender")
            if not g:
                warns.append(f"章程有性别要求：{gender}，未提供性别")
            elif ("男生" in gender and g != "男") or ("女生" in gender and g != "女"):
                blocks.append(f"章程性别要求：{gender}，考生为 {g}")

        # C2 体检：优先用 G-11b 标准规则判定结果；没有体检档案时仍只给提醒
        pg = physical.get(r["program_id"]) if physical else None
        if pg:
            if pg["decision"] == "block":
                for rule in pg["rules"]:
                    if rule["severity"] in ("reject", "major"):
                        blocks.append(f"体检不符：{rule['condition']}（{rule['rule_id']}）")
            elif pg["decision"] == "warn":
                for rule in pg["rules"]:
                    if rule["severity"] == "advice":
                        warns.append(f"体检提示：{rule['condition']}（{rule['rule_id']}，不宜就读≠不得录取）")
        elif r.get("physical_limit"):
            warns.append("章程有体检限制，未提供考生体检结论，需人工核对")
        if r.get("physical_advice"):
            warns.append("章程有身高/体检提示，建议人工确认")
        # G-13 公安/军校专门准入标准：独立于章程，命中范围时优先于章程结论
        sp = special.get(r["program_id"]) if special else None
        if sp and sp.get("scope"):
            blocks.extend(sp["blocks"])
            warns.extend(f"专门标准：{w}" for w in sp["warns"])
        if not any([r.get("subject_min"), r.get("language_limit"), r.get("language_free"),
                    r.get("gender_limit"), r.get("gender_free"), r.get("physical_limit"),
                    r.get("physical_ref")]):
            warns.append("未采集到本章程的硬约束条款，不能视为无限制")

        results.append({
            "program_id": r["program_id"],
            "school_name": r["school_name"],
            "enroll_name": r.get("enroll_name"),
            "year": r["year"],
            "charter_year": r.get("charter_year"),
            "action": "block" if blocks else ("warn" if warns else "pass"),
            "blocks": blocks,
            "warns": warns,
            "charter_url": r.get("charter_url"),
        })
    return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--program", help="单个 program_id")
    ap.add_argument("--school", help="按校名模糊匹配")
    ap.add_argument("--gender", choices=["男", "女"])
    ap.add_argument("--language")
    ap.add_argument("--english", type=int)
    ap.add_argument("--chinese", type=int)
    ap.add_argument("--math", type=int)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--physical", action="append", default=[],
                    help="体检条件，如 color_blind / corrected_800:500")
    ap.add_argument("--special", action="append", default=[],
                    help="军警专门标准条件，如 gender:男 / height_cm:172 / fitness_50m_s:9.0")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    profile = {k: v for k, v in vars(args).items()
               if v is not None and k in ("gender", "language", "english", "chinese", "math")}
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    where, params = [], []
    if args.program:
        where.append("v.program_id=?")
        params.append(args.program)
    if args.school:
        where.append("v.school_name LIKE ?")
        params.append(f"%{args.school}%")
    if not where:
        # 默认演示：只挑有明确硬约束的招生单元
        where.append("(g.subject_min IS NOT NULL OR g.language_limit IS NOT NULL"
                     " OR g.gender_limit IS NOT NULL OR g.physical_limit IS NOT NULL)")
    sql = "SELECT * FROM v_program_charter_gate v WHERE " + " AND ".join(where) + " LIMIT ?"
    params.append(args.limit)
    rows = con.execute(sql, params).fetchall()

    # 体检判定：用 G-11b 标准规则对同一批 program 批量判定
    physical = None
    if args.physical:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from physical_gate import judge
        conds = []
        for c in args.physical:
            if ":" in c:
                k, v = c.rsplit(":", 1)
                conds.append((k, float(v)))
            else:
                conds.append((c, None))
        pids = [r["program_id"] for r in rows]
        results = judge(con, profile.get("profile_id", "DEFAULT"), conds, pids)
        physical = {x["program_id"]: x for x in results}

    special = None
    if args.special:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from special_gate import judge as special_judge
        pids = [r["program_id"] for r in rows]
        sp_conditions = []
        for c in args.special:
            if ":" in c:
                k, v = c.split(":", 1)
                sp_conditions.append((k, v))
            else:
                sp_conditions.append((c, True))
        sp_results = special_judge(con, profile.get("profile_id", "DEFAULT"),
                                   sp_conditions, pids)
        special = {x["program_id"]: x for x in sp_results}

    out = check(con, rows, profile, physical, special)

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for x in out:
            tag = {"block": "拦截", "warn": "提醒", "pass": "通过"}[x["action"]]
            print(f"[{tag}] {x['school_name']} / {x['enroll_name']} ({x['year']}, 章程{x['charter_year']})")
            for b in x["blocks"]:
                print("   ⛔", b)
            for w in x["warns"][:2]:
                print("   ⚠ ", w)
            if x["charter_url"]:
                print("   来源", x["charter_url"])
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
