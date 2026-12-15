"""校级体检「正向要求式」抽取回归（G-23t，2026-12-13）。

守四个真实踩过的坑（均来自 2026 章程原文）：

  ① 「X专业报考条件：无色盲色弱」没有否定词 → 旧 `keys = ... if has_neg`
     直接跳过，207 条此类条款/185 校一条规则都没有。
  ② 60 字固定窗口从专业名**中间**开切：
     「增材制造技术」→「材制造技术」、「城市轨道交通运营管理」→「市轨道交通运营管理」。
     残缺名靠 `any(tok in n)` 子串兜底仍判有效 → 落成永远匹配不到的死规则。
  ③ 正则捕获上限 30 字：15 个专业连写 100+ 字时，只咬住最后 30 字，
     「生物制药技术」被截成「物制药技术」。
  ④ 全角序号「（1）智慧健康养老服务与管理专业」残留「1）」前缀。

同时守住**精度侧**：没有明确专业名的全校泛泛体检要求不得落规则
（「五官端正，无斜视，无色盲色弱」），否则色盲考生在所有专业被误降级。

跑法：python tools/test_physical_positive_color.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))

import school_physical_rule as spr  # noqa: E402

PASS = FAIL = 0
NAMES = {"城市轨道车辆应用技术", "护理", "学前教育", "增材制造技术",
         "智慧健康养老服务与管理", "生物制药技术", "临床医学", "宠物医疗技术"}
CLASSES = set()


def ok(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {msg}")
    else:
        FAIL += 1
        print(f"  FAIL {msg}")


def norm(t: str) -> str:
    import re
    return re.sub(r"\s+", "", t)


print("[1] 正向要求式：专业名在前、无色盲色弱在后")
r = spr.positive_color_rules(norm("城市轨道车辆应用技术专业报考条件：无色盲色弱；"),
                             NAMES, CLASSES)
ok({x["key"] for x in r} == {"color_blind", "color_weak"}, f"键 = {[x['key'] for x in r]}")
ok(all(x["majors"] == ["城市轨道车辆应用技术"] for x in r), "专业名完整")

print("\n[2] 「护理和学前教育专业要求体检无色盲、色弱」→ 两个专业")
r = spr.positive_color_rules(norm("护理和学前教育专业要求体检无色盲、色弱。"),
                             NAMES, CLASSES)
ok(len(r) == 2, f"规则数 = {len(r)}")
ok(all(x["majors"] == ["护理", "学前教育"] for x in r), f"专业 = {[x['majors'] for x in r]}")

print("\n[3] 明确否定词走老路径，正向分支不重复落库")
t = norm("护理专业不招收色盲考生；无色盲色弱。")
ok(spr.positive_color_rules(t, NAMES, CLASSES) == [], "有 NEG → 正向分支返回空")

print("\n[4] 无专业名 → 不落规则（精度优先，宁可漏）")
for t in ["五官端正，无斜视，无色盲色弱；",
          "按照教育部、卫生部《普通高等学校招生体检工作指导意见》执行。",
          "视力：无色盲、色弱；"]:
    ok(spr.positive_color_rules(norm(t), NAMES, CLASSES) == [],
       f"泛泛表述不落规则：{t[:22]}")

print("\n[5] 全角序号必须剥掉")
t = norm("（1）智慧健康养老服务与管理专业、护理专业：要求身心健康，无色盲、色弱；")
r = spr.positive_color_rules(t, NAMES, CLASSES)
ok(r and all("1）" not in m and "（" not in m for x in r for m in x["majors"]),
   f"专业 = {[x['majors'] for x in r]}")

print("\n[6] 超长枚举不得截头")
t = norm("临床医学、预防医学、医学检验技术、康复治疗技术、护理、助产、健康管理、"
         "医养照护服务、药学、中药学、药品生产技术、药品经营与管理、生物制药技术、"
         "现代农业技术、园林技术、畜牧兽医、宠物医疗技术等专业要求无色盲、色弱；")
r = spr.positive_color_rules(t, NAMES, CLASSES)
majors = r[0]["majors"] if r else []
ok("生物制药技术" in majors, f"长清单首段完整（{len(majors)} 个专业）")
ok(not any(m.startswith("物制药") for m in majors), "无截头残名")

print("\n[7] 60 字固定窗口截头回归（增材制造技术）")
t = norm("应用电子技术、工业机器人技术、电子信息工程技术、电气自动化技术、"
         "电机与电器技术、数控技术、制冷与空调技术、机械设计与制造、集成电路技术、"
         "人工智能技术应用、物联网应用技术、增材制造技术、智能光电制造技术等专业"
         "要求无色盲色弱。")
r = spr.positive_color_rules(t, NAMES, CLASSES)
majors = r[0]["majors"] if r else []
ok("增材制造技术" in majors, "增材制造技术未被截成「材制造技术」")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
