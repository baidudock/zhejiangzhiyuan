"""G-13 军警类院校专门体检 / 体能 / 政治考察判定器。

与 physical_gate.py（G-11b）的区别：
  G-11b 是《普通高等学校招生体检工作指导意见》，面向全部普通专业。
  G-13  只面向公安院校公安专业、军校有军籍学员，属于准入标准，不满足即不予投档/录取。

三条不能踩的坑：
  1. 司法警官职业学院是司法行政系统院校，不是公安院校，禁止套用公安标准。
  2. 海军军医大学在库内都是无军籍地方生，禁止套用军检标准。
  3. 体测是「四项中三项合格」，单个项目失败不是一票否决。

用法：
    python tools/special_gate.py --import-rules
    python tools/special_gate.py --stats
    python tools/special_gate.py --scope police_public_security \
        --condition gender:男 --condition height_cm:168 --condition naked_vision:4.7 \
        --condition fitness_50m_s:9.0 --condition fitness_lj_cm:200 \
        --condition fitness_endurance_s:270 --condition fitness_strength_n:10 \
        --condition political_check:pass --condition interview:pass --condition psych_test:pass
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
RULES = ROOT / "data" / "special_rules.json"

GRADE_ORDER = {"A": 5, "B": 4, "C": 3, "D": 2, "E": 1}
FITNESS_ITEMS = ("50m", "lj", "endurance", "strength")


def _ddl() -> str:
    sys.path.insert(0, str(ROOT / "etl"))
    from schema_guard import assert_scoped, segment

    sql = segment("G13")
    assert_scoped(sql, {"ref_special_rule", "cached_special_gate",
                        "ref_special_post", "v_special_gate_scope"})
    return sql


def import_rules(con: sqlite3.Connection) -> int:
    data = json.loads(RULES.read_text(encoding="utf-8"))
    con.executescript(_ddl())
    scopes = data["scopes"]
    n = 0
    for r in data["rules"]:
        scope = scopes[r["scope"]]
        val = r.get("value")
        val2 = r.get("value2")
        when = r.get("when") or {}
        con.execute(
            """INSERT OR REPLACE INTO ref_special_rule
               (rule_id,scope,special_type,severity,condition_key,condition_cn,operator,
                value_num,value_num2,value_text,applies_to,unit,fitness_item,
                major_scope,school_scope,rule_text,source,source_url,note,
                post_scope,eval_mode,when_key,when_op,when_value)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (r["rule_id"], r["scope"], scope["special_type"], r["severity"],
             r["condition_key"], r["condition_cn"], r["operator"],
             val if isinstance(val, (int, float)) else None,
             val2 if isinstance(val2, (int, float)) else None,
             val if isinstance(val, str) else r.get("value_text"),
             r.get("applies_to"), r.get("unit"), r.get("fitness_item"),
             r.get("major_scope"), r.get("school_scope"), r["rule_text"],
             r["source"], r.get("source_url"), r.get("note"),
             r.get("post_scope"), r.get("eval_mode", "self"),
             when.get("key"), when.get("op"), when.get("value")))
        n += 1
    for p in data.get("posts", []):
        con.execute(
            """INSERT OR REPLACE INTO ref_special_post
               (post_code,post_cn,category,std_name,match_std,match_target,
                rule_text,note,source,source_url)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (p["post_code"], p["post_cn"], p["category"], p["std_name"],
             p.get("match_std"), p.get("match_target"), p.get("rule_text"),
             p.get("note"), p.get("source"), p.get("source_url")))
    con.commit()
    return n


def load_scopes() -> dict:
    return json.loads(RULES.read_text(encoding="utf-8"))["scopes"]


def load_rules(con: sqlite3.Connection) -> list[dict]:
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute("SELECT * FROM ref_special_rule ORDER BY rule_id")]


def norm_bool(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "y", "是", "有")


def _name_hit(name: str | None, token: str) -> bool:
    return bool(name) and token.strip("专业方向类") in str(name)


def rule_applicable(r: dict, vals: dict, gender: str | None,
                    major: str | None, school: str | None,
                    post_scopes: set[str] | None = None) -> bool:
    if r["applies_to"] and r["applies_to"] != gender:
        return False
    if r["school_scope"] and not _name_hit(school, r["school_scope"]):
        return False
    if r["major_scope"] and not _name_hit(major, r["major_scope"]):
        return False
    # 岗位补充标准：只有招生计划声明了该岗位才生效。
    # 通用标准（post_scope 为空）对所有岗位生效。
    if r.get("post_scope"):
        want = {x for x in r["post_scope"].split(",") if x}
        if not (want & (post_scopes or set())):
            return False
    # 条件触发：如「裸眼<4.8 才查矫正视力」。
    # 触发条件本身缺数据时，规则不生效（由核心项 M-GEN-VISION 负责提示补数据）。
    wk = r.get("when_key")
    if wk:
        if wk not in vals or vals[wk] is None:
            return False
        try:
            x, y = float(vals[wk]), float(r["when_value"])
        except (TypeError, ValueError):
            return False
        op = r.get("when_op")
        if op == "lt" and not x < y:
            return False
        if op == "le" and not x <= y:
            return False
        if op == "gt" and not x > y:
            return False
        if op == "ge" and not x >= y:
            return False
        if op == "eq" and not x == y:
            return False
    return True


def eval_rule(r: dict, vals: dict) -> tuple[str, str]:
    """返回 (ok / hit / unknown, 说明)。hit 表示考生不满足该规则。"""
    key = r["condition_key"]
    if key not in vals or vals[key] is None:
        return "unknown", f"未提供{key}"
    v = vals[key]
    op = r["operator"]
    lo, hi = r["value_num"], r["value_num2"]
    try:
        if op == "min":
            ok = float(v) >= float(lo)
        elif op == "max":
            ok = float(v) <= float(lo)
        elif op == "range":
            ok = lo is not None and hi is not None and lo <= float(v) <= hi
        elif op == "eq":
            ok = str(v).strip().lower() == str(r["value_text"]).strip().lower()
        elif op == "ne":
            # 反向等值：值不等于给定值才合格（如色觉 ≠ color_blind）
            ok = str(v).strip().lower() != str(r["value_text"]).strip().lower()
        elif op == "false":
            ok = not norm_bool(v)
        elif op == "pass":
            ok = norm_bool(v) or str(v).strip().lower() == "pass"
        elif op == "min_grade":
            got = str(v).strip().upper().rstrip("等")
            ok = GRADE_ORDER.get(got, 0) >= GRADE_ORDER.get(str(r["value_text"]).upper(), 5)
        elif op == "count_min":
            ok = float(v) >= float(lo)
        else:
            return "unknown", f"未知运算符 {op}"
    except (TypeError, ValueError):
        return "unknown", f"{key} 数值无法解析：{v}"
    if ok:
        return "ok", ""
    if op == "range":
        detail = f"{v}{r['unit'] or ''} 不在 {lo}–{hi}{r['unit'] or ''}"
    elif op == "min":
        detail = f"{v}{r['unit'] or ''} < {lo}{r['unit'] or ''}"
    elif op == "max":
        detail = f"{v}{r['unit'] or ''} > {lo}{r['unit'] or ''}"
    elif op == "eq":
        detail = f"{v} ≠ {r['value_text']}"
    elif op == "ne":
        detail = f"检出 {v}，该岗位不接受"
    elif op == "false":
        detail = f"存在{v}"
    elif op == "min_grade":
        detail = f"{v} 低于 {r['value_text']} 等"
    else:
        detail = f"{v} 不满足 {r['condition_cn']}"
    return "hit", detail


def resolve_targets(con: sqlite3.Connection, program_ids: list[str] | None) -> list[dict]:
    sql = "SELECT * FROM v_special_gate_scope"
    params: list = []
    if program_ids:
        sql += " WHERE program_id IN (%s)" % ",".join("?" * len(program_ids))
        params += program_ids
    return [dict(r) for r in con.execute(sql, params)]


def _virtual_target(con: sqlite3.Connection, scope: str,
                    school: str | None, major: str | None) -> dict:
    """虚拟目标必须复用真实目标的岗位标注。

    早期版本在这里硬编码学校/专业却不带 post_scopes，导致 `--scope military_active`
    这类试算完全绕过岗位补充标准（电子对抗/通信导航），给出「通过」的假结论。
    """
    sql = ["SELECT * FROM v_special_gate_scope WHERE scope=?"]
    params: list = [scope]
    if school:
        sql.append("AND school_name=?")
        params.append(school)
    if major:
        sql.append("AND enroll_name LIKE ?")
        params.append(f"%{major}%")
    sql.append("ORDER BY year DESC LIMIT 1")
    if school or major:
        row = con.execute(" ".join(sql), params).fetchone()
        if row:
            return dict(row)
    default = ("浙江警察学院", "侦查学") if scope == "police_public_security" \
        else ("国防科技大学", "计算机科学与技术")
    row = con.execute(
        """SELECT * FROM v_special_gate_scope
            WHERE scope=? AND school_name=? AND enroll_name=?
            ORDER BY year DESC LIMIT 1""",
        (scope, default[0], default[1])).fetchone()
    if row:
        return dict(row)
    return {
        "program_id": f"VIRTUAL-{scope}", "year": 2026,
        "school_name": school or default[0], "enroll_name": major or default[1],
        "special_type": scope.split("_")[0], "scope": scope,
        "gender_lock": None, "post_scopes": None,
    }


def judge(con: sqlite3.Connection, profile_id: str, conditions: list[tuple[str, object]],
          program_ids: list[str] | None = None, scope: str | None = None,
          school: str | None = None, major: str | None = None,
          include_na: bool = False) -> list[dict]:
    rules = load_rules(con)
    vals: dict = {}
    for k, v in conditions:
        vals[str(k).strip()] = v

    # 性别不参与规则表，但决定适用哪个性别阈值
    gender = vals.pop("gender", None)
    if gender is not None:
        gender = str(gender).strip()

    if program_ids:
        targets = resolve_targets(con, program_ids)
    elif scope:
        if scope not in load_scopes():
            raise ValueError(f"未知 scope：{scope}")
        targets = [_virtual_target(con, scope, school, major)]
    else:
        targets = resolve_targets(con, None)

    # 体测四项：单项失败不直接拦截，聚合为「至少三项合格」
    if any(r.get("fitness_item") for r in rules):
        passed = 0
        complete = True
        for item in FITNESS_ITEMS:
            item_rules = [r for r in rules if r.get("fitness_item") == item
                          and (not r["applies_to"] or r["applies_to"] == gender)]
            if not item_rules:
                continue
            key = item_rules[0]["condition_key"]
            if key not in vals or vals[key] is None:
                complete = False
                continue
            st, _ = eval_rule(item_rules[0], {key: vals[key]})
            if st == "ok":
                passed += 1
        if complete and "fitness_items_passed" not in vals:
            vals["fitness_items_passed"] = passed

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    results, cache = [], []
    for t in targets:
        blocks, warns, hits, pending = [], [], [], []
        sc = t["scope"]
        missing = []
        post_scopes = {x for x in (t.get("post_scopes") or "").split(",") if x}
        # 计划限性别：军校计划按男/女分行，报错性别是「不符合报考条件」，
        # 不是「体检不合格」，所以单独一条，优先于所有体检规则。
        lock = t.get("gender_lock")
        if lock and gender and lock != gender:
            blocks.append(f"该招生计划仅招{lock}生，考生为{gender}生（计划限性别）")
        for r in rules:
            if r["scope"] != sc:
                continue
            if not rule_applicable(r, vals, gender, t.get("enroll_name"),
                                   t.get("school_name"), post_scopes):
                continue
            if r.get("fitness_item"):
                # 单项只在说明里体现，判定权归 P-ZJ-FT-AGG
                key = r["condition_key"]
                if key in vals and vals[key] is not None:
                    st, detail = eval_rule(r, {key: vals[key]})
                    if st == "hit":
                        hits.append({"rule_id": r["rule_id"], "condition": r["condition_cn"],
                                     "severity": "item", "detail": detail,
                                     "source": r["source"], "source_url": r["source_url"]})
                continue
            st, detail = eval_rule(r, vals)
            if st == "hit":
                text = f"{r['condition_cn']}不符：{detail}（{r['rule_id']}）"
                if r["severity"] == "reject":
                    blocks.append(text)
                else:
                    warns.append(text)
                hits.append({"rule_id": r["rule_id"], "condition": r["condition_cn"],
                             "severity": r["severity"], "detail": detail,
                             "source": r["source"], "source_url": r["source_url"]})
            elif st == "unknown" and r["severity"] == "reject":
                if r.get("eval_mode") == "onsite":
                    # 只能军检现场判定的项目（心电图、胸片、听力、体表疾病…）。
                    # 缺数据不等于风险，逐条报警会把每个单元都刷成 warn，
                    # 所以汇总成「待核清单」，由用户决定是否补填。
                    pending.append(r["rule_id"])
                else:
                    missing.append(f"{r['condition_cn']}未提供数据（{r['rule_id']}），无法判定")

        warns.extend(missing)
        decision = "block" if blocks else ("warn" if warns else "pass")
        results.append({
            "program_id": t["program_id"], "school_name": t.get("school_name"),
            "enroll_name": t.get("enroll_name"), "year": t.get("year"),
            "scope": sc, "special_type": t.get("special_type"),
            "post_scopes": ",".join(sorted(post_scopes)),
            "decision": decision, "blocks": blocks, "warns": warns, "hits": hits,
            "pending_checks": sorted(set(pending)),
            "pending_count": len(set(pending)),
            "fitness_items_passed": vals.get("fitness_items_passed"),
        })
        cache.append((profile_id, t["program_id"], sc, decision,
                      hits[0]["rule_id"] if hits else None,
                      "; ".join(blocks + warns)[:500], now))

    con.execute("DELETE FROM cached_special_gate WHERE profile_id=?", (profile_id,))
    con.executemany(
        """INSERT INTO cached_special_gate
           (profile_id,program_id,scope,decision,rule_id,reason,computed_at)
           VALUES (?,?,?,?,?,?,?)""", cache)
    con.commit()

    if not include_na:
        return results
    # 未纳入专门范围的单元显式标为 not_applicable，避免「没判定=放行」
    seen = {x["program_id"] for x in results}
    if program_ids:
        allp = program_ids
    else:
        allp = [r[0] for r in con.execute("SELECT program_id FROM core_program")]
    for pid in allp:
        if pid not in seen:
            results.append({"program_id": pid, "scope": None, "decision": "not_applicable",
                            "blocks": [], "warns": [], "hits": []})
    return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--import-rules", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--scope", help="虚拟目标：police_public_security / military_active")
    ap.add_argument("--school")
    ap.add_argument("--major")
    ap.add_argument("--profile", default="DEMO")
    ap.add_argument("--condition", action="append", default=[], help="key:value，如 gender:男")
    ap.add_argument("--program", action="append", default=[])
    ap.add_argument("--include-na", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=10)
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    if args.import_rules:
        print(f"导入专门规则 {import_rules(con)} 条")
        con.close()
        return 0

    if not con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='ref_special_rule'").fetchone()[0]:
        print("规则表不存在，先运行 --import-rules", file=sys.stderr)
        con.close()
        return 2

    if args.stats:
        print("规则数：", con.execute("SELECT COUNT(*) FROM ref_special_rule").fetchone()[0])
        print("按范围：")
        for r in con.execute("SELECT scope,special_type,severity,COUNT(*) FROM ref_special_rule GROUP BY 1,2,3"):
            print("  ", r)
        print("按判定方式：")
        for r in con.execute("SELECT eval_mode,COUNT(*) FROM ref_special_rule GROUP BY 1"):
            print("  ", r)
        if con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='ref_special_post'").fetchone()[0]:
            print("岗位字典（补充标准按岗位挂载）：")
            for r in con.execute(
                    """SELECT p.post_code, p.post_cn, p.category, COUNT(r.rule_id)
                         FROM ref_special_post p
                         LEFT JOIN ref_special_rule r ON ','||r.post_scope||',' LIKE '%,'||p.post_code||',%'
                        GROUP BY 1 ORDER BY 4 DESC, 1"""):
                print(f"   {r[0]:<14}{r[1]:<12}{r[2]:<8}{r[3]:>3} 条")
            print("招生单元岗位分布：")
            for r in con.execute(
                    """SELECT post_scopes, COUNT(*) FROM program_post_scope
                        GROUP BY 1 ORDER BY 2 DESC LIMIT 12"""):
                print(f"   {r[0] or '(仅通用)':<28}{r[1]:>4}")
        print("当前命中专门范围的招生单元：")
        for r in con.execute("SELECT scope,special_type,COUNT(*),COUNT(DISTINCT school_name) FROM v_special_gate_scope GROUP BY 1,2"):
            print("  ", r)
        con.close()
        return 0

    conditions: list[tuple[str, object]] = []
    if args.demo:
        conditions = [
            ("gender", "男"), ("height_cm", 168), ("bmi", 29.5),
            ("naked_vision", 4.7), ("color_vision", "color_weak"),
            ("fitness_50m_s", 9.0), ("fitness_lj_cm", 200),
            ("fitness_endurance_s", 270), ("fitness_strength_n", 10),
            ("political_check", "pass"), ("interview", "pass"), ("psych_test", "pass"),
        ]
        scope = args.scope or "police_public_security"
    else:
        for c in args.condition:
            if ":" in c:
                k, v = c.split(":", 1)
                conditions.append((k, v))
            else:
                conditions.append((c, True))
        scope = args.scope

    out = judge(con, args.profile, conditions, args.program or None, scope,
                args.school, args.major, args.include_na)
    stat: dict = {}
    for x in out:
        stat[x["decision"]] = stat.get(x["decision"], 0) + 1

    if args.json:
        print(json.dumps({"profile": args.profile, "stat": stat, "results": out[:args.limit]},
                         ensure_ascii=False, indent=2))
    else:
        print(f"考生 {args.profile}：{len(out):,} 个招生单元 → {stat}")
        for x in out:
            if x["decision"] == "not_applicable":
                continue
            tag = {"block": "拦截", "warn": "提醒", "pass": "通过"}[x["decision"]]
            post = f" 岗位={x['post_scopes']}" if x.get("post_scopes") else ""
            pend = f" 待核{x['pending_count']}项" if x.get("pending_count") else ""
            print(f"[{tag}] {x['school_name']} / {x['enroll_name']} "
                  f"({x['year']}, {x['scope']}){post}{pend}")
            for b in x["blocks"][:4]:
                print("   ⛔", b)
            for w in x["warns"][:3]:
                print("   ⚠ ", w)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
