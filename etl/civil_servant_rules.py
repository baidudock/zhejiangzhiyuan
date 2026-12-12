"""G-17：公务员录用体检标准逐条编码（参考层，不作招生硬约束）。

三份官方源：
  1. 人社部发〔2016〕140号《公务员录用体检通用标准（试行）》21 条
     raw/civil/general_2016.txt（政府站转载的官方 doc 转文本）
  2. 人社部发〔2010〕82号《公务员录用体检特殊标准（试行）》17 条
     raw/civil/special_2010.txt（人社部 job.mohrss.gov.cn 官方 doc 转文本）
  3. 组厅字〔2025〕28号 2025-11-11 调整 3 条（地贫 / 多囊肾 / 桥本甲状腺炎）

口径铁律：
  公务员录用体检标准 ≠ 高校招生体检标准。2026 浙江公安招生通知要求「参照执行」，
  但人发〔2001〕74号不能当招生依据；浙江通知列明的数值（P-ZJ-*）优先。
  本表 severity 恒为 warn，只提示「需线下体检结论确认」，绝不参与招生 block，
  也不与 G-11b（教学〔2003〕3号）或 G-13 准入表混用。

用法：
    python etl/civil_servant_rules.py            # 干跑，只生成 JSON
    python etl/civil_servant_rules.py --apply    # 写 JSON 并入库
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
GENERAL_TXT = ROOT / "data" / "raw" / "civil" / "general_2016.txt"
SPECIAL_TXT = ROOT / "data" / "raw" / "civil" / "special_2010.txt"
OUT = ROOT / "data" / "civil_servant_rules.json"

URL_GENERAL = "https://www.chaozhou.gov.cn/attachment/0/500/500929/3716728.doc"
URL_SPECIAL = "http://job.mohrss.gov.cn/u/cms/www/202006/23170009tqro.doc"
URL_2025 = "https://www.12371.cn/2025/11/14/ARTI1763103456803256.shtml"
SRC_GENERAL = "人社部发〔2016〕140号《公务员录用体检通用标准（试行）》"
SRC_SPECIAL = "人社部发〔2010〕82号《公务员录用体检特殊标准（试行）》"
SRC_2025 = "组厅字〔2025〕28号《关于调整公务员录用体检有关项目检查标准的通知》"

sys.path.insert(0, str(ROOT))
from etl.schema_guard import assert_scoped, segment  # noqa: E402

_ART = re.compile(
    r"^[ \t]*第([一二三四五六七八九十]+)条[ \t]+(.*?)"
    r"(?=^[ \t]*第[一二三四五六七八九十]+条|\Z)", re.M | re.S)

# (condition_key, condition_cn, operator, value, value2, note) —— 与条款顺序一一对应
GENERAL_META = [
    ("organic_heart_disease", "器质性心脏病", "false", None, None, None),
    ("bp_range", "血压范围", "range", 140, 90, "2016 修订：收缩压<140 且舒张压<90mmHg"),
    ("blood_disease", "血液系统疾病", "false", None, None, "2025 地贫放宽另见 CS-R-01"),
    ("tb_active", "结核病", "false", None, None, None),
    ("chronic_respiratory", "慢性呼吸系统疾病", "false", None, None, None),
    ("severe_digestive", "严重慢性消化系统疾病", "false", None, None, None),
    ("hepatitis_cirrhosis", "急慢性肝炎/肝硬化", "false", None, None, None),
    ("malignancy", "恶性肿瘤", "false", None, None, None),
    ("kidney_disease", "肾脏疾病", "false", None, None, "2025 多囊肾放宽另见 CS-R-02"),
    ("endocrine_disease", "内分泌系统疾病", "false", None, None, "2025 桥本甲状腺炎放宽另见 CS-R-03"),
    ("mental_disorder", "精神/神经病史", "false", None, None, None),
    ("connective_tissue", "弥漫性结缔组织病", "false", None, None, None),
    ("parasitic_disease", "晚期血吸虫/丝虫病", "false", None, None, None),
    ("cranial_disorder", "颅脑疾病及损伤", "false", None, None, None),
    ("chronic_osteomyelitis", "严重慢性骨髓炎", "false", None, None, None),
    ("goiter_grade3", "三度单纯性甲状腺肿", "false", None, None, None),
    ("obstructive_stones", "梗阻性胆/泌尿系结石", "false", None, None, None),
    ("std_aids", "性传播疾病及艾滋病", "false", None, None, None),
    ("corrected_vision", "双眼矫正视力", "min", 4.8, None, "一眼失明另一眼矫正视力<4.9 亦不合格"),
    ("hearing_both_3m", "双耳听力障碍", "false", None, None, None),
    ("other_severe_disease", "其他严重疾病", "false", None, None, None),
]

# (condition_key, condition_cn, operator, value, value2, applies_to, note)
SPECIAL_META = [
    ("naked_vision_48", "单侧裸眼视力", "min", 4.8, None, "人民警察职位（国家安全机关专业技术职位除外）",
     "法医/物证/信息通信等职位单侧矫正视力<5.0 不合格"),
    ("color_vision_special", "色盲/色弱", "false", None, None, "人民警察职位",
     "色弱限法医、物证检验及鉴定职位"),
    ("face_skin_disease", "影响面容皮肤病/外观疾病特征", "false", None, None, "人民警察职位", None),
    ("tattoo", "文身", "false", None, None, "人民警察职位", None),
    ("limb_dysfunction", "肢体功能障碍", "false", None, None, "人民警察职位", None),
    ("whisper_hearing", "单侧耳语听力", "min", 5, None, "人民警察职位", None),
    ("smell_dull", "嗅觉迟钝", "false", None, None, "人民警察职位", None),
    ("hbsag_carrier", "乙肝病原携带者", "false", None, None, "特警职位", None),
    ("height_cm", "身高", "range", 170, 185, "中国民航空中警察职位", None),
    ("crew_health", "船员健康检查标准", "false", None, None, "海关海上缉私/边防检查船舶驾驶等职位", None),
    ("color_vision_other", "色弱/色盲", "false", None, None, "口岸查验/测绘/医学检验/外交等职位", None),
    ("limb_other", "肢体功能障碍", "false", None, None, "煤矿安全监察/登轮检疫/现场查验/海关货物查验", None),
    ("hearing_other", "双侧耳语听力", "min", 5, None, "机电/化工/化矿检验监管/动物检疫/煤矿安全监察", None),
    ("smell_other", "嗅觉迟钝", "false", None, None, "食品/化妆品/动植物检疫/医学检验/卫生检疫等", None),
    ("skin_other", "传染性/化脓性/渗出性皮肤病", "false", None, None, "医学检验/卫生检疫/食品检验监管等", None),
    ("flight_inspector", "民航 I 级/II 级体检合格证医学标准", "false", None, None, "中国民航飞行技术监管职位", None),
    ("water_worker", "船员健康检查国家标准", "false", None, None, "水上作业人员职位", None),
]

REVISED_2025 = [
    ("CS-R-01", "一", "地中海贫血放宽", "thalassemia_ok",
     "地中海贫血（携带者/静止型/轻型）且血红蛋白>90g/L", "note", 90, None,
     "一、地中海贫血（地贫基因携带者、静止型、轻型）且血红蛋白高于90g/L，合格。"),
    ("CS-R-02", "二", "多囊肾放宽", "polycystic_kidney_ok",
     "多囊肾未伴尿蛋白阳性或肾功能不全", "note", None, None,
     "二、有多囊肾表现，未伴有尿蛋白阳性或肾功能不全的，合格。"),
    ("CS-R-03", "三", "桥本甲状腺炎放宽", "hashimoto_ok",
     "单纯慢性淋巴细胞性甲状腺炎（桥本甲状腺炎）", "note", None, None,
     "三、单纯慢性淋巴细胞性甲状腺炎（又称为桥本甲状腺炎），合格。"),
]


def _articles(body: str) -> list[tuple[str, str]]:
    out = []
    for m in _ART.finditer(body):
        # 特殊标准 doc 末页有独立页码行（如 "2"），不能混进条款原文
        lines = [l.strip() for l in m.group(2).splitlines()
                 if l.strip() and not l.strip().isdigit()]
        out.append((m.group(1), " ".join(lines)))
    return out


def build_rules() -> list[dict]:
    g = GENERAL_TXT.read_text(encoding="utf-8-sig", errors="ignore")
    start = g.find("第一条  风湿性心脏病")
    end = g.find("公务员录用体检操作手册", start)
    if start < 0 or end < 0:
        raise RuntimeError("通用标准正文定位失败，源文件可能已换版")
    gs = _articles(g[start:end])
    ss = _articles(SPECIAL_TXT.read_text(encoding="utf-8-sig", errors="ignore"))
    if len(gs) != 21 or len(ss) != 17:
        raise RuntimeError(f"条款数异常: general={len(gs)}, special={len(ss)}")

    out = []
    for i, ((art, text), meta) in enumerate(zip(gs, GENERAL_META), 1):
        key, cn, op, v, v2, note = meta
        out.append(dict(rule_id=f"CS-G-{i:02d}", standard="general", part="通用标准",
                        article=f"第{art}条", condition_key=key, condition_cn=cn,
                        operator=op, value_num=v, value_num2=v2, applies_to="所有职位",
                        rule_text=text, severity="warn", source=SRC_GENERAL,
                        source_url=URL_GENERAL, note=note))
    for i, ((art, text), meta) in enumerate(zip(ss, SPECIAL_META), 1):
        key, cn, op, v, v2, to, note = meta
        part = "第一部分 人民警察职位" if i <= 10 else "第二部分 其他职位"
        out.append(dict(rule_id=f"CS-S-{i:02d}", standard="special", part=part,
                        article=f"第{art}条", condition_key=key, condition_cn=cn,
                        operator=op, value_num=v, value_num2=v2, applies_to=to,
                        rule_text=text, severity="warn", source=SRC_SPECIAL,
                        source_url=URL_SPECIAL, note=note))
    for rid, art, cn, key, cdesc, op, v, v2, text in REVISED_2025:
        out.append(dict(rule_id=rid, standard="revision", part="2025 调整",
                        article=art,
                        condition_key=key, condition_cn=cn, operator=op,
                        value_num=v, value_num2=v2, applies_to=cdesc,
                        rule_text=text, severity="warn", source=SRC_2025,
                        source_url=URL_2025,
                        note="2025-11-11 起放宽；优先于通用标准原条文"))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    rules = build_rules()
    print(f"解析规则 {len(rules)} 条：通用 21 / 特殊 17 / 2025 调整 3")
    if any(r["severity"] != "warn" for r in rules):
        print("严重错误：存在非 warn 规则，招生不得硬拦")
        return 1

    OUT.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"种子写入 {OUT.relative_to(ROOT)}")
    if not args.apply:
        print("DRY-RUN")
        return 0

    con = sqlite3.connect(DB)
    ddl = segment("G17")
    assert_scoped(ddl)  # 参考层不得含任何 DROP
    con.executescript(ddl)
    con.executemany(
        "INSERT OR REPLACE INTO ref_civil_servant_rule"
        "(rule_id,standard,part,article,condition_key,condition_cn,operator,"
        " value_num,value_num2,applies_to,rule_text,severity,source,source_url,note)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(r["rule_id"], r["standard"], r["part"], r["article"], r["condition_key"],
          r["condition_cn"], r["operator"], r["value_num"], r["value_num2"],
          r["applies_to"], r["rule_text"], r["severity"], r["source"],
          r["source_url"], r["note"]) for r in rules])
    con.commit()
    n = con.execute("SELECT COUNT(*) FROM ref_civil_servant_rule").fetchone()[0]
    con.close()
    print(f"入库 {n} 条到 ref_civil_servant_rule")
    return 0


if __name__ == "__main__":
    sys.exit(main())
