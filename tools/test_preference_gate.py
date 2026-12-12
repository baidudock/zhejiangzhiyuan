"""P0 回归断言：排除院校精确匹配、偏好真实生效、plan_id 偏好指纹、导出文件名编码。

每条断言都对应 2026-12-10 架构复审里实测到的失效姿势，
不是假想用例。改动这些行为时先看这里的注释再动手。
"""
from __future__ import annotations

import sqlite3
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "webapp"))

from volunteer_pool import (Candidate, Profile, norm_school,  # noqa: E402
                            school_avoided, school_matches)
from volunteer_plan import (PREF_PROB_DELTA, _pref_score,  # noqa: E402
                            build_plan)

DB = ROOT / "data" / "gaokao.db"
PASS = FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {msg}")
    else:
        FAIL += 1
        print(f"  FAIL  {msg}")


def cand(pid: str, school: str, major: str, rank: float,
         plan: int = 10) -> Candidate:
    return Candidate(program_id=pid, school_id="S" + school[:4], school_name=school,
                     enroll_name=major, enroll_level="本科", year=2026,
                     batch="一段", plan_count=plan, admit_count=plan,
                     min_score=None, min_rank=None, tuition=None,
                     lineage_key=None, risk_flags=[],
                     notes=[f"PRED:{rank}|2025"])


print("=== 1. 排除院校必须整名匹配（不得误伤独立学院） ===")
# 实测：旧实现 _hit 用子串，排除「浙江工业大学」时池子里少了 2 所，
# 浙江工业大学之江学院（独立学院，位次低几万）被静默丢掉。
ok(not school_avoided("浙江工业大学之江学院", ["浙江工业大学"]),
   "排除浙江工业大学 → 之江学院**不**被排除")
ok(school_avoided("浙江工业大学", ["浙江工业大学"]),
   "排除浙江工业大学 → 主校区被排除")
ok(not school_avoided("浙江大学城市学院", ["浙江大学"]),
   "排除浙江大学 → 名字相近的独立学院不被误伤")
ok(school_avoided("浙江大学", ["浙江大学"]), "排除浙江大学 → 命中本校")

print("=== 2. 校名归一：全角括号 / 教学点后缀 / 空白 ===")
ok(norm_school("浙江师范大学（金华职业技术学院教学点）") == "浙江师范大学",
   "全角括号+教学点后缀归一为校名本体")
ok(norm_school(" 浙江 大学 ") == "浙江大学", "空白被清除")
ok(school_avoided("浙江师范大学(金华职业技术大学教学点)", ["浙江师范大学"]),
   "教学点视为本校，排除时一并排除（同一所学校）")
ok(school_matches("浙江大学医学院", ["浙江大学医学院"]), "精确命中医学院")
ok(not school_matches("浙江大学医学院", ["浙江大学"]),
   "「浙江大学」不命中「浙江大学医学院」（整名相等）")

print("=== 3. 偏好分：院校 / 专业 / 两者 ===")
p_major = Profile(year=2026, segment="一段", rank_c=23000,
                  subjects=("物理", "化学", "生物"),
                  prefer_majors=("临床医学",))
p_school = Profile(year=2026, segment="一段", rank_c=23000,
                   subjects=("物理", "化学", "生物"),
                   prefer_schools=("浙江工业大学",))
p_both = Profile(year=2026, segment="一段", rank_c=23000,
                 subjects=("物理", "化学", "生物"),
                 prefer_schools=("浙江工业大学",), prefer_majors=("临床医学",))
c_hit = cand("a", "浙江工业大学", "临床医学", 23000)
c_half = cand("b", "浙江工业大学", "计算机科学与技术", 23000)
c_none = cand("c", "浙江工业大学之江学院", "临床医学", 23000)
ok(_pref_score(p_major, c_hit) == 1, "专业命中记 1 分")
ok(_pref_score(p_school, c_hit) == 1, "院校命中记 1 分")
ok(_pref_score(p_both, c_hit) == 2, "院校+专业双命中记 2 分")
ok(_pref_score(p_major, c_half) == 0, "只命中院校、专业不符 → 0 分")
ok(_pref_score(p_school, c_none) == 0,
   "之江学院不算命中「浙江工业大学」（整名相等）")

print("=== 4. 真实方案：偏好生效但不削弱保底 ===")
con = sqlite3.connect(DB)
base = dict(year=2026, segment="一段", rank_c=23000,
            subjects=("物理", "化学", "生物"), levels=("本科",))
plan0 = build_plan(con, Profile(**base))
plan0b = build_plan(con, Profile(**base))
ok([s.program_id for s in plan0.slots] == [s.program_id for s in plan0b.slots],
   "无偏好：两次生成完全一致（可复现）")

plan1 = build_plan(con, Profile(**base, prefer_majors=("临床医学",)))
tiers0 = {t: sum(1 for s in plan0.slots if s.tier == t) for t in ("冲", "稳", "保")}
tiers1 = {t: sum(1 for s in plan1.slots if s.tier == t) for t in ("冲", "稳", "保")}
ok(tiers0 == tiers1 == {"冲": 16, "稳": 32, "保": 32},
   f"档位配额不因偏好改变（{tiers1}）")
ok(len(plan1.slots) == len(plan0.slots) == 80, "槽位总数不变（无缺口/无超员）")

hit0 = sum(1 for s in plan0.slots if "临床医学" in (s.enroll_name or ""))
hit1 = sum(1 for s in plan1.slots if "临床医学" in (s.enroll_name or ""))
ok(hit1 > hit0, f"偏好真的生效：临床医学槽位 {hit0} → {hit1}")

a0 = {s.program_id: s for s in plan0.slots}
a1 = {s.program_id: s for s in plan1.slots}
removed = [a0[k] for k in a0 if k not in a1]
added = [a1[k] for k in a1 if k not in a0]
ok(len(removed) == len(added), f"一对一替换（移出 {len(removed)} = 加入 {len(added)}）")
ok(all("临床医学" in (s.enroll_name or "") for s in added),
   "换进来的**全部**是偏好命中项（不夹带无关专业）")

# 安全性：任何一次替换带来的把握度让步不得超过 PREF_PROB_DELTA
worst = max((a0_old.prob - new.prob
             for a0_old, new in zip(sorted(removed, key=lambda s: s.prob),
                                    sorted(added, key=lambda s: s.prob))), default=0.0)
ok(worst <= PREF_PROB_DELTA + 1e-6,
   f"最大把握度让步 {worst:+.4f} ≤ 上限 {PREF_PROB_DELTA}")

# 跨档替换会让档位语义失效：保档槽位只能由保档候选顶上
ok(all(s.tier == t for s, t in [(a1[k], a0[k].tier) for k in a1 if k in a0]),
   "原有槽位档位归属不变")

wmax = max(s.prob for s in plan1.slots if s.tier == "稳")
smin = min(s.prob for s in plan1.slots if s.tier == "保")
ok(wmax <= smin, f"BB19 仍成立：稳档上限 {wmax:.3f} ≤ 保档下限 {smin:.3f}")

print("=== 5. 偏好不改变无偏好时的输出（恒等性） ===")
p_empty = Profile(year=2026, segment="一段", rank_c=23000,
                  subjects=("物理", "化学", "生物"), levels=("本科",))
ok(plan0.meta["pref_swapped"] == 0, "无偏好时零替换")
ok(plan0.meta["pref_hit"] == 0, "无偏好时零命中")

print("=== 6. plan_id 偏好指纹 ===")
from service import _pref_fingerprint  # noqa: E402

f_none = _pref_fingerprint(p_empty)
f_a = _pref_fingerprint(p_major)
p_major2 = Profile(year=2026, segment="一段", rank_c=23000,
                   subjects=("物理", "化学", "生物"),
                   prefer_majors=("口腔医学",))
f_b = _pref_fingerprint(p_major2)
ok(f_none == "", "无偏好 → 无后缀（旧 plan_id 完全不变）")
ok(f_a.startswith("-p") and len(f_a) == 10, f"偏好指纹形如 -p+8 位（{f_a}）")
ok(f_a == _pref_fingerprint(p_major), "同偏好 → 同指纹（可复现）")
ok(f_a != f_b, "不同偏好 → 不同指纹（不互相覆盖）")

print("=== 7. 导出文件名：filename 走 ASCII 兜底，filename* 走原始中文 ===")
from main import _attachment  # noqa: E402

h = _attachment("web-2026-一段-23000-物理化学生物", "csv")["Content-Disposition"]
plain = h.split('filename="')[1].split('"')[0]
star = h.split("filename*=UTF-8''")[1]
ok(plain.isascii(), f"filename 纯 ASCII（{plain}）")
ok("%E6%AE%B5" in star, f"filename* 含中文的百分号编码（{star[:40]}…）")
ok(urllib.parse.unquote(star) == "web-2026-一段-23000-物理化学生物.csv",
   "filename* 解码后还原完整中文名")

con.close()
print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
