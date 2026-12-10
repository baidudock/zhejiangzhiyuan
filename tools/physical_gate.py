"""G-11b 体检结论判定器：架构文档 C2 的可执行实现。

核心口径（来自教学〔2003〕3号原文）：
  - 第一部分「学校可以不予录取」→ block，所有专业
  - 第二部分「学校有关专业可不予录取」→ block，仅命中专业
  - 第三部分「不宜就读」→ **warn**，原文明确「学校不得以此为依据拒绝录取」
  把第三部分做成 block 是这类系统最常见的误杀。

用法：
    python tools/physical_gate.py --import-rules        # 导入国家标准规则
    python tools/physical_gate.py --demo                # 演示：色弱考生能报什么
    python tools/physical_gate.py --profile P001 --condition color_blind --program <id>
    python tools/physical_gate.py --profile P001 --condition corrected_800 --value 500 --json
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
RULES = ROOT / "data" / "physical_rules.json"

# 条件别名 / 指纹算法：**统一从共享模块取，不在本文件另写一份**。
# 见 etl/physical_fingerprint.py 的说明：引擎侧（查缓存）与判定器侧（写缓存）
# 必须算出同一个 profile_id，否则体检判定永远查不到缓存，会静默退回粗判。
sys.path.insert(0, str(ROOT / "etl"))
try:
    from physical_fingerprint import (ALIASES, CONDITION_GROUP,
                                      norm_condition, physical_profile_id)
except ImportError:                         # 作为包导入：from tools.physical_gate import ...
    from etl.physical_fingerprint import (ALIASES, CONDITION_GROUP,
                                          norm_condition, physical_profile_id)


def import_rules(con: sqlite3.Connection) -> int:
    data = json.loads(RULES.read_text(encoding="utf-8"))
    sys.path.insert(0, str(ROOT / "etl"))
    from schema_guard import assert_scoped, segment

    ddl = segment("G11B")
    assert_scoped(ddl, {"ref_physical_rule", "student_physical",
                        "cached_physical_gate", "v_physical_match"})
    con.executescript(ddl)
    for r in data:
        con.execute(
            """INSERT OR REPLACE INTO ref_physical_rule
               (rule_id,part,severity,condition_key,condition_cn,rule_text,major_list,source)
               VALUES (?,?,?,?,?,?,?,?)""",
            (r["rule_id"], r["part"], r["severity"], r["condition_key"],
             r["condition_cn"], r["rule_text"], r.get("major_list"), r.get("source", "教学〔2003〕3号")))
    con.commit()
    return len(data)


def expand_majors(major_list: str | None, key: str) -> set[str]:
    """展开专业清单，处理「色弱全部专业」「同III-1」两种引用。"""
    if not major_list:
        return set()
    out = {x.strip() for x in major_list.split("|") if x.strip()}
    if "色弱全部专业" in out:
        out.discard("色弱全部专业")
        out |= expand_majors(RULE_MAJORS.get("color_weak"), "color_weak")
    if "色盲全部专业" in out:
        out.discard("色盲全部专业")
        out |= expand_majors(RULE_MAJORS.get("color_blind"), "color_blind")
    if out == {"同III-1"}:
        out = expand_majors(RULE_MAJORS.get("organ_surgery"), "organ_surgery")
    return out


def match_major(major: str | None, school: str, allowed: set[str]) -> bool:
    """专业名匹配：支持 'XX类'、括号方向、精确名。学校名兜底只用于 reject。"""
    if not major or not allowed:
        return False
    # 招生专业常带方向：工科试验班(先进材料与绿色化学)、化学类(中外合作)
    # 括号内外都要能命中，否则色弱考生会被放进化类试验班
    variants = {major.strip()}
    import re as _re
    variants |= {v.strip() for v in _re.split(r"[（()）]", major) if v.strip()}
    for m in variants:
        if m in allowed:
            return True
        # 「化学类各专业」要能匹配「化学类」「化学」
        for a in allowed:
            if a.endswith("类") and (m == a[:-1] or m.startswith(a)):
                return True
            if m.endswith("类") and a.startswith(m[:-1]):
                return True
            # 「应用化学」「材料化学」等具体专业名也应命中「化学类」
            if a.endswith("类") and m.endswith(a[:-1]):
                return True
    return False


def load_rules(con: sqlite3.Connection) -> dict:
    global RULE_MAJORS
    RULE_MAJORS = {}
    out = {}
    for r in con.execute("SELECT * FROM ref_physical_rule"):
        d = dict(r)
        out[d["rule_id"]] = d
        RULE_MAJORS[d["condition_key"]] = d["major_list"]
    return out


CONDITION_CN = {
    "color_weak": "色弱（校级专项限制）",
    "color_blind": "色盲（校级专项限制）",
    "color_recognition": "色觉识别障碍（校级专项限制）",
    "height_male": "男生身高（校级专项要求）",
    "height_female": "女生身高（校级专项要求）",
    "naked_eye_48": "裸眼视力低于4.8（校级专项限制）",
    "naked_eye_50": "裸眼视力低于5.0（校级专项限制）",
    "hepatitis_surface_antigen": "乙肝表面抗原携带者（校级专项限制）",
}


def load_school_rules(con: sqlite3.Connection) -> dict:
    """载入 G-23c 从章程结构化的**校级**体检限制。

    国标 ref_physical_rule 只管教学〔2003〕3号的 20 条；各校自己加的专业清单
    此前只躺在 charter_clause.raw_text 里，判定器根本不读 → 全部漏报。
    这里按 (school_id, charter_year, condition_key) 建索引，判定单元时按
    **该单元实际采用的章程年份**匹配，避免拿 2022 年的老清单套 2026 的单元。

    表不存在时返回空 dict：老库没跑 G-23c 迁移时判定器仍可用（只是没有校规）。
    """
    out: dict = {}
    if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='school_physical_rule'").fetchone():
        return out
    sql = """SELECT rule_id,school_id,charter_year,condition_key,severity,major_list,
                    threshold_min,threshold_max,raw_text
               FROM school_physical_rule"""
    for r in con.execute(sql):
        key = (r[1], int(r[2]), r[3])
        out.setdefault(key, []).append({
            "rule_id": r[0],
            "condition_cn": CONDITION_CN.get(r[3], r[3]),
            "severity": r[4],
            "rule_text": re.sub(r"\s+", "", str(r[8] or ""))[:180],
            "_majors": {m for m in r[5].split("|") if m},
            "threshold_min": r[6],
            "threshold_max": r[7],
        })
    return out


def judge(con: sqlite3.Connection, profile_id: str, conditions: list[tuple[str, float | None]],
          program_ids: list[str] | None = None) -> list[dict]:
    """对指定招生单元（默认全部）判定体检结论。"""
    con.row_factory = sqlite3.Row
    rules = load_rules(con)
    # 写入考生档案
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for key, val in conditions:
        key = norm_condition(key)
        con.execute(
            "INSERT OR REPLACE INTO student_physical (profile_id,condition_key,value_num,value_text,created_at) "
            "VALUES (?,?,?,?,?)", (profile_id, key, val, None, now))
    con.commit()

    active = []
    # 数值型维度按「组」判定：报一次矫正度数，同时检查 >400 和 >800 两条规则
    seen_rules = set()
    for key, val in conditions:
        key = norm_condition(key)
        group = CONDITION_GROUP.get(key, key)
        for rid, r in rules.items():
            if r["condition_key"] not in CONDITION_GROUP:
                continue
            if CONDITION_GROUP[r["condition_key"]] != group:
                continue
            if rid in seen_rules:
                continue
            k = r["condition_key"]
            # 阈值判断：只有超过该条规则的阈值才算命中
            if k == "corrected_400" and (val is None or val <= 400):
                continue
            if k == "corrected_800" and (val is None or val <= 800):
                continue
            if k == "one_eye_blind" and (val is None or val <= 400):
                continue
            if k == "naked_eye_50" and (val is None or val >= 5.0):
                continue
            if k == "naked_eye_48" and (val is None or val >= 4.8):
                continue
            seen_rules.add(rid)
            allowed = expand_majors(r["major_list"], k)
            active.append((r, allowed))
        # 非数值维度：一一对应
        if group not in CONDITION_GROUP.values():
            for rid, r in rules.items():
                if r["condition_key"] == key and rid not in seen_rules:
                    seen_rules.add(rid)
                    active.append((r, expand_majors(r["major_list"], key)))

    school_rules = load_school_rules(con)
    # G-23r：校级专项键（hbsag/height_male/naked_eye_48…）在国标表里没有对应
    # 规则，不能只看 `active`——否则这些校规永远不会被取出来，又是一次「抓到
    # 却没用上」（踩坑 #60）。考生报了什么条件，就允许查什么校规。
    cond_values = {norm_condition(k): v for k, v in conditions}
    active_keys = {r["condition_key"] for r, _ in active} | set(cond_values)

    sql = """SELECT v.program_id,v.school_id,v.school_name,v.enroll_name,v.year,
                    v.charter_year
             FROM v_program_charter_gate v"""
    params: list = []
    if program_ids:
        sql += " WHERE v.program_id IN (%s)" % ",".join("?" * len(program_ids))
        params += program_ids
    # 必须按 program_id 去重。
    # v_program_gate_all 会因 core_subject_req 一对多挂接而**行放大**：
    # 实测 141,462 行里只有 126,954 个不同 program_id（14,508 个重复）。
    # 不去重的话，往 cached_physical_gate 写缓存会撞 UNIQUE 约束
    # (profile_id, program_id) 直接报错。
    sql += " GROUP BY v.program_id"
    rows = con.execute(sql, params).fetchall()

    results, cache = [], []
    for prog, school_id, school, major, year, charter_year in rows:
        decision, hits = "pass", []
        for r, allowed in active:
            if r["severity"] == "reject":
                decision = "block"
                hits.append((r, "所有专业"))
            elif match_major(major, school, allowed):
                if r["severity"] == "major":
                    decision = "block"
                elif decision != "block":
                    decision = "warn"
                hits.append((r, major))
        # --- G-23c/G-23r：校级专项清单（章程原文结构化）---
        # 只按**该单元采用的章程年份**取规则，不用「最新章程」硬套老单元。
        for key in active_keys:
            val = cond_values.get(key)
            for sr in school_rules.get((school_id, charter_year, key), ()):
                # 数值型校规必须再比一次阈值：考生报了身高但达标，不该命中
                # 「身高不足」；裸眼视力 4.9 也不该命中「低于 4.8」。
                tmin, tmax = sr.get("threshold_min"), sr.get("threshold_max")
                if key in ("height_male", "height_female"):
                    if val is None:
                        continue
                    if tmin is not None and val < tmin:
                        continue
                    if tmax is not None and val > tmax:
                        continue
                elif key in ("naked_eye_50", "naked_eye_48", "corrected_400", "corrected_800"):
                    if val is None:
                        continue
                    if key == "naked_eye_50" and val >= 5.0:
                        continue
                    if key == "naked_eye_48" and val >= 4.8:
                        continue
                    if key == "corrected_400" and val <= 400:
                        continue
                    if key == "corrected_800" and val <= 800:
                        continue
                if not match_major(major, school, sr["_majors"]):
                    continue
                sev = sr.get("severity")
                if sev in ("major", "reject", None, ""):
                    decision = "block"     # 旧行没有 advice 语义，保持原行为
                elif decision != "block":
                    decision = "warn"      # G-23r：无否定词/原则上 → 只提示
                hits.append((sr, major))
        results.append({
            "program_id": prog, "school_name": school, "enroll_name": major,
            "year": year, "decision": decision,
            "rules": [{"rule_id": r["rule_id"], "condition": r["condition_cn"],
                       "severity": r["severity"], "rule_text": r["rule_text"][:120]}
                      for r, _ in hits],
        })
        cache.append((profile_id, prog, decision,
                      hits[0][0]["rule_id"] if hits else None,
                      hits[0][0]["condition_cn"] if hits else None,
                      "; ".join(r["condition_cn"] for r, _ in hits), now))

    con.execute("DELETE FROM cached_physical_gate WHERE profile_id=?", (profile_id,))
    con.executemany(
        """INSERT INTO cached_physical_gate
           (profile_id,program_id,decision,rule_id,condition_cn,reason,computed_at)
           VALUES (?,?,?,?,?,?,?)""", cache)
    con.commit()
    return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--import-rules", action="store_true")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--profile", default="DEMO")
    ap.add_argument("--condition", action="append", default=[])
    ap.add_argument("--value", type=float)
    ap.add_argument("--program", action="append", default=[])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=10)
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    if args.import_rules:
        n = import_rules(con)
        print(f"导入国家标准规则 {n} 条")
        con.close()
        return 0

    if not con.execute("SELECT COUNT(*) FROM ref_physical_rule").fetchone()[0]:
        print("规则表为空，先运行 --import-rules", file=sys.stderr)
        con.close()
        return 2

    if args.demo:
        conditions, profile = [("color_weak", None)], "DEMO-色弱"
    elif args.condition:
        conditions = []
        for c in args.condition:
            if ":" in c:
                k, v = c.rsplit(":", 1)
                conditions.append((k.strip(), float(v)))
            else:
                conditions.append((c, args.value))
        profile = args.profile
    else:
        print("请给 --condition 或 --demo", file=sys.stderr)
        con.close()
        return 2

    out = judge(con, profile, conditions, args.program or None)
    stat = {}
    for x in out:
        stat[x["decision"]] = stat.get(x["decision"], 0) + 1

    if args.json:
        print(json.dumps({"profile": profile, "stat": stat, "results": out[:args.limit]},
                         ensure_ascii=False, indent=2))
    else:
        print(f"考生 {profile}：{len(out):,} 个招生单元 → {stat}")
        for x in out:
            if x["decision"] != "pass":
                print(f"  [{x['decision']}] {x['school_name']} / {x['enroll_name']} "
                      f"({x['year']}) → {x['rules'][0]['rule_id']} {x['rules'][0]['condition']}")
                if args.program:
                    for r in x["rules"]:
                        print("      ", r["rule_text"][:150])
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
