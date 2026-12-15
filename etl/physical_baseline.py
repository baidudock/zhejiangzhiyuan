#!/usr/bin/env python3
"""国家统一体检限制（基线层）：把教学〔2003〕3号的专业限制落到每个招生单元上。

## 为什么要有这一层

`school_physical_rule` 收的是**校方章程**里逐专业写的限制，2026 年只覆盖 17.9%
的招生单元 —— 因为绝大多数学校根本不逐专业列举，只在章程里抄一句
「按教育部体检标准执行」。这 82% 的空白不是采集缺口，是**校方没写**。

真正管住绝大多数情况的是教育部《普通高等学校招生体检工作指导意见》
（教学〔2003〕3号），它把限制按**专业类**列死：色弱不能录取化学类、药学类、
医学类…，色盲再加美术学、绘画…，裸眼视力低于 5.0 不能录取飞行技术、航海技术…
这张表 20 条，已经在 `ref_physical_rule` 里（part 1/2/3）。

所以体检分两层，**绝不混在一个字段里**：

* **基线层**（本模块）：国家统一标准，按专业类/专业名匹配，覆盖全部招生单元。
* **校级层**（`school_physical_rule`）：校方章程的补充/加严，只覆盖 17.9%。

展示上必须分开说：「国家统一限制」和「该校章程另有要求」。

## 三部分不能混用

| part | 原文标题 | 效力 |
|---|---|---|
| 1 | 学校可以不予录取 | 与专业无关，全校通用（严重心脏病等 6 条） |
| 2 | 学校有关专业可不予录取 | **按专业**，这是基线层的主体（5 条） |
| 3 | 学校可不予录取 | 建议性（「不宜就读」），不是硬拒绝（9 条） |

part 1 对每个专业都成立，逐专业展示就是噪声 —— 只在报告顶部说一次。
part 3 是 advice，措辞必须与 part 2 的硬限制区分开。

## ★ 2003 年的专业类名，2026 年的目录里有一半对不上

原表按 1998 年本科目录写，我们的 `core_major.major_class` 是 2012/2024 目录。
实测 134 个 token 里 **24 个直接命中不了**：医学类、土建类、地矿类、武器类、
图书档案学类、电子信息科学类、环境科学类…全是已更名或已拆分的类。

`TOKEN_ALIAS` 逐条给出去向（附更名依据），一对多的（土建类 → 土木类 + 建筑类）
展开成多个 token。**没有对应专业的**（民航空中交通管制）落到 direction 匹配，
按招生专业名里的方向词命中 —— 不硬摊到整个专业类上，那会误伤。

★ 不许「匹配不上就跳过」：token 解析不了等于**整条限制静默失效**，
比不展示更危险。BB75 断言每个 token 都能解析到真实门类/专业类/专业名。

Usage:
    python -m etl.physical_baseline --report
    python -m etl.physical_baseline --unresolved
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

ALL = "__ALL__"

# 2003 年（1998 目录）token → 2026 年（2012/2024 目录）去向。
# 一对多直接列多个值；kind 缺省按「以类结尾 = major_class，否则 major_name」推断。
TOKEN_ALIAS: dict[str, list[tuple[str, str]]] = {
    # 门类级：原文「医学类各专业」指的是医学门类，不是某个专业类
    "医学类": [("category", "医学")],
    # 1998 专业类 → 2012 专业类（更名/拆分）
    "图书档案学类": [("major_class", "图书情报与档案管理类")],
    "电子信息科学类": [("major_class", "电子信息类")],
    "材料科学类": [("major_class", "材料类")],
    "环境科学类": [("major_class", "环境科学与工程类")],
    "环境与安全类": [("major_class", "环境科学与工程类"),
                 ("major_class", "安全科学与工程类")],
    "环境生态类": [("major_class", "环境科学与工程类"),
                ("major_class", "自然保护与环境生态类")],
    "土建类": [("major_class", "土木类"), ("major_class", "建筑类")],
    "地矿类": [("major_class", "地质类"), ("major_class", "矿业类")],
    "武器类": [("major_class", "兵器类")],
    "森林资源类": [("major_class", "林学类")],
    "草业科学类": [("major_class", "草学类")],
    "外国语言文学": [("major_class", "外国语言文学类")],
    # 专业更名
    "博物馆学": [("major_name", "文物与博物馆学")],
    "资源勘探工程": [("major_name", "资源勘查工程")],
    "特种能源工程与烟火技术": [("major_name", "特种能源技术与工程")],
    "侦察": [("major_name", "侦查学")],
    "侦察学": [("major_name", "侦查学")],
    "海洋船舶驾驶": [("major_name", "航海技术")],
    "烹饪与营养": [("major_name", "烹饪与营养教育")],
    "烹饪工艺": [("major_name", "烹饪工艺与营养")],
    # 已无独立专业，只在方向里存在 → 按招生专业名的方向词命中
    "民航空中交通管制": [("direction", "空中交通管制")],
}

INHERIT = {"色弱全部专业", "色盲全部专业"}
SAME_AS = {"同III-1": "III-1"}


def load_vocab(con: sqlite3.Connection) -> dict[str, set[str]]:
    cats = {r[0] for r in con.execute(
        "SELECT DISTINCT category FROM core_major WHERE category IS NOT NULL")}
    classes = {r[0] for r in con.execute(
        "SELECT DISTINCT major_class FROM core_major WHERE major_class IS NOT NULL")}
    names = {r[0] for r in con.execute("SELECT DISTINCT name FROM core_major")}
    names |= {r[0] for r in con.execute(
        "SELECT DISTINCT name FROM ref_major_catalog_vocational")}
    return {"category": cats, "major_class": classes, "major_name": names}


def resolve_token(token: str, vocab: dict[str, set[str]]) -> list[tuple[str, str]] | None:
    """token → [(kind, value)]；解析不了返回 None（调用方必须报错，不许静默跳过）。"""
    if token in TOKEN_ALIAS:
        return list(TOKEN_ALIAS[token])
    # ★ 门类优先：「工学/农学/医学/法学」在原表里指**门类各专业**（III-6/III-7），
    #   若按专业名解析，「法学」会退化成 030101 一个专业，把整个法学门类漏掉。
    #   反例：「心理学」不是门类，仍按专业名解析，不受影响。
    if token in vocab["category"]:
        return [("category", token)]
    if token.endswith("类") and token in vocab["major_class"]:
        return [("major_class", token)]
    if token in vocab["major_name"]:
        return [("major_name", token)]
    if token in vocab["major_class"]:
        return [("major_class", token)]
    return None


def load_rules(con: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[str]]:
    """解析 20 条规则 → (rules, unresolved_tokens)。"""
    vocab = load_vocab(con)
    rows = list(con.execute(
        "SELECT rule_id, part, severity, condition_key, condition_cn,"
        " rule_text, major_list, source FROM ref_physical_rule ORDER BY rule_id"))
    parsed: dict[str, dict[str, Any]] = {}
    unresolved: list[str] = []
    for rid, part, sev, ckey, ccn, text, mlist, src in rows:
        rule = {"rule_id": rid, "part": part, "severity": sev,
                "condition_key": ckey, "condition_cn": ccn,
                "rule_text": text, "source": src, "tokens": [], "all": False}
        parsed[rid] = rule
        if not mlist or mlist.strip() == "所有专业":
            rule["all"] = True
            continue
        for raw in mlist.split("|"):
            tok = raw.strip()
            if not tok:
                continue
            if tok in SAME_AS:
                rule.setdefault("same_as", SAME_AS[tok])
                continue
            if tok in INHERIT:
                rule.setdefault("inherit", []).append(tok)
                continue
            got = resolve_token(tok, vocab)
            if got is None:
                unresolved.append(f"{rid}:{tok}")
                continue
            rule["tokens"].extend(got)

    # 继承展开：色弱全部专业 → II-1 的 token；色盲全部专业 → II-1 + II-2
    base_color_weak = list(parsed["II-1"]["tokens"])
    base_color_blind = base_color_weak + list(parsed["II-2"]["tokens"])
    for rid, rule in parsed.items():
        for tok in rule.get("inherit", []):
            rule["tokens"].extend(
                base_color_weak if tok == "色弱全部专业" else base_color_blind)
        src = rule.get("same_as")
        if src and src in parsed:
            rule["tokens"].extend(parsed[src]["tokens"])
    return list(parsed.values()), unresolved


def match(rules: Iterable[dict[str, Any]], name: str | None,
          category: str | None, major_class: str | None,
          enroll_name: str | None) -> list[dict[str, Any]]:
    """返回该招生单元适用的基线规则（含 part 1 的通用条目）。"""
    out = []
    for rule in rules:
        if rule["all"]:
            out.append(rule)
            continue
        hit = False
        for kind, val in rule["tokens"]:
            if kind == "category" and category == val:
                hit = True
            elif kind == "major_class" and major_class == val:
                hit = True
            elif kind == "major_name" and name == val:
                hit = True
            elif kind == "direction" and enroll_name and val in enroll_name:
                hit = True
            if hit:
                break
        if hit:
            out.append(rule)
    return out


def coverage(con: sqlite3.Connection) -> dict[str, Any]:
    """2026 招生单元的基线覆盖率（按层次分开报，别用总数掩盖口径）。"""
    rules, unresolved = load_rules(con)
    rows = list(con.execute(
        """SELECT p.enroll_level, p.enroll_name, m.name, m.category, m.major_class
             FROM core_program p JOIN core_major m ON m.major_id = p.major_id
            WHERE p.year = 2026"""))
    stat: dict[str, Any] = {"total": len(rows), "part2_hit": 0, "part3_hit": 0,
                            "by_level": {}, "unresolved": unresolved,
                            "rules": len(rules)}
    for level, enroll, name, cat, cls in rows:
        hits = match(rules, name, cat, cls, enroll)
        p2 = sum(1 for h in hits if h["part"] == 2)
        p3 = sum(1 for h in hits if h["part"] == 3)
        d = stat["by_level"].setdefault(level, {"total": 0, "part2": 0, "part3": 0})
        d["total"] += 1
        d["part2"] += 1 if p2 else 0
        d["part3"] += 1 if p3 else 0
        stat["part2_hit"] += 1 if p2 else 0
        stat["part3_hit"] += 1 if p3 else 0
    return stat


def rules_for(con: sqlite3.Connection, name: str | None, category: str | None,
              major_class: str | None, enroll_name: str | None) -> dict[str, Any]:
    """单个招生单元的基线限制，按 part 分组返回。"""
    rules, unresolved = load_rules(con)
    hits = match(rules, name, category, major_class, enroll_name)
    return {
        "part1": [{"rule_id": h["rule_id"], "condition_cn": h["condition_cn"]}
                  for h in hits if h["part"] == 1],
        "part2": [{"rule_id": h["rule_id"], "condition_cn": h["condition_cn"],
                   "severity": h["severity"]} for h in hits if h["part"] == 2],
        "part3": [{"rule_id": h["rule_id"], "condition_cn": h["condition_cn"]}
                  for h in hits if h["part"] == 3],
        "source": "教育部《普通高等学校招生体检工作指导意见》（教学〔2003〕3号）",
        "unresolved": unresolved,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--unresolved", action="store_true")
    args = ap.parse_args()
    con = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
    try:
        rules, unresolved = load_rules(con)
        if args.unresolved:
            print(f"未解析 token：{len(unresolved)}")
            for u in unresolved:
                print("  ", u)
            return 1 if unresolved else 0
        st = coverage(con)
        print(f"规则 {st['rules']} 条；未解析 token {len(unresolved)}"
              + (f" {unresolved}" if unresolved else ""))
        print(f"2026 招生单元 {st['total']}："
              f"命中 part2（专业限制）{st['part2_hit']} "
              f"({st['part2_hit']/st['total']*100:.1f}%)，"
              f"命中 part3（建议）{st['part3_hit']} "
              f"({st['part3_hit']/st['total']*100:.1f}%)")
        for lv, d in sorted(st["by_level"].items()):
            print(f"  {lv}: {d['total']} → part2 {d['part2']} "
                  f"({d['part2']/d['total']*100:.1f}%) / part3 {d['part3']}")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
