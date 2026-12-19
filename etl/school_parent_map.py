"""母体院校映射（校区 / 医学部 / 分校 → 主校）：G-11a 残差收口。

背景
----
浙江招生的「院校」实际有两类：

  1. **独立招生单位** —— 有自己的招生计划、投档线、专业列表。
     例：东北大学秦皇岛分校（2026 一段 20 个招生单元）。
  2. **章程主体**   —— 招生章程由谁制定。

这两者对校区/医学部来说**不是同一个东西**：
华北电力大学(北京) 与 华北电力大学(保定) 是同一所大学的两个校区，
招生章程由「华北电力大学」统一制定，**但它们各自独立投档**。

所以：
  · 招生单元**绝不合并**（合并会把两条投档线搅在一起，见踩坑 #14/#24）；
  · 章程**应当继承**母校的。

不建立这层映射的后果（实测 2026 一段）：
  · 27 所校区/医学部共 **233 个招生单元**的体检条款、语种限制、性别限制
    全部为 NULL —— 家长看不到任何退档风险提示。

为什么必须显式建表、不能靠字符串剥后缀推断
--------------------------------------------
「中国石油大学(北京)克拉玛依校区」的母体是「中国石油大学(北京)」，
而「中国石油大学(华东)」是**另一所大学** —— 括号里的是校名的一部分，不是校区后缀。
同理「上海财经大学浙江学院」不是「上海财经大学」的校区，是独立民办本科。
靠剥后缀猜会把两所不同的大学混在一起，**静默丢掉上万个招生单元**。

判定母体的规则（按优先级，只在前一条不命中时才看下一条）
----------------------------------------------------------
  1. 显式映射表（本模块 MANIFEST）—— 人工确认，最可靠。
  2. 章程标题里的**括号地名**：「东北大学秦皇岛分校」→ 去掉「分校」后缀得母体名。
  3. 「医学部/医学院」后缀：「浙江大学医学院」→ 浙江大学。
  4. 都没有 → 不映射（如「香港珠海学院」「海南警察学院」，
     它们不是任何内地高校的校区）。

用法
----
    python etl/school_parent_map.py --show     # 看当前映射与覆盖情况
    python etl/school_parent_map.py --apply    # 写入 core_school_parent
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
sys.path.insert(0, str(ROOT / "etl"))

# --------------------------------------------------------------------------
# 人工确认的母体映射。
#
# 只列**确实由主校统一制定招生章程**的校区/医学部/分校。
# 每条都写了理由，避免以后被误当成「更名」而合并招生单元。
#
# 关系类型：
#   campus   —— 同一所大学的校区（章程统一）
#   medical  —— 医学部/医学院（章程多与主校不同，需单独抓，见下）
#   branch   —— 分校
#   overseas —— 境外校区（章程通常不同，**不要**继承）
MANIFEST: list[tuple[str, str, str, str]] = [
    # (child_name, parent_name, relation, note)
    ("华北电力大学(北京)", "华北电力大学", "campus",
     "华北电力大学北京校区，章程由主校制定"),
    ("华北电力大学(保定)", "华北电力大学", "campus",
     "华北电力大学保定校区，章程由主校制定"),
    ("东北大学秦皇岛分校", "东北大学", "branch",
     "东北大学秦皇岛分校，章程由主校制定"),
    ("山东大学威海分校", "山东大学", "branch",
     "山东大学威海分校，章程由主校制定"),
    ("中国石油大学(北京)克拉玛依校区", "中国石油大学(北京)", "campus",
     "中国石油大学北京校区克拉玛依，章程由主校制定"),
    ("大连理工大学(盘锦校区)", "大连理工大学", "campus",
     "大连理工大学盘锦校区，章程由主校制定"),
    ("合肥工业大学(宣城校区)", "合肥工业大学", "campus",
     "合肥工业大学宣城校区，章程由主校制定"),
    ("中国人民大学(苏州校区)", "中国人民大学", "campus",
     "中国人民大学苏州校区，章程由主校制定"),
    ("电子科技大学(沙河校区)", "电子科技大学", "campus",
     "电子科技大学沙河校区，章程由主校制定"),
    ("北京交通大学(威海校区)", "北京交通大学", "campus",
     "北京交通大学威海校区，章程由主校制定"),
    ("哈尔滨工业大学(威海)", "哈尔滨工业大学", "campus",
     "哈工大威海校区，章程由主校制定"),
    ("哈尔滨工业大学(深圳)", "哈尔滨工业大学", "campus",
     "哈工大深圳校区，章程由主校制定"),
    ("北京航空航天大学(杭州国际校园)", "北京航空航天大学", "campus",
     "北航杭州国际校园，章程由主校制定"),
    ("厦门大学(马来西亚分校招生专业)", "厦门大学", "overseas",
     "厦大马来西亚分校招生专业，**章程与内地不同，不继承**"),
    ("内蒙古科技大学包头师范学院", "内蒙古科技大学", "campus",
     "内蒙古科技大学包头师范学院，章程由主校制定"),
    ("浙江大学医学院", "浙江大学", "medical",
     "浙大医学院，章程与主校不同 —— 需单独抓，见 REMARKS"),
    ("北京大学医学部", "北京大学", "medical",
     "北大医学部，章程与主校不同 —— 需单独抓，见 REMARKS"),
    ("上海交通大学医学院", "上海交通大学", "medical",
     "上海交大医学院，章程与主校不同 —— 需单独抓，见 REMARKS"),
    ("复旦大学医学院", "复旦大学", "medical",
     "复旦医学院，章程与主校不同 —— 需单独抓，见 REMARKS"),
]

# 医学部类**不自动继承**母校章程 ——
# 医学部通常单列招生章程，且体检标准更严（临床医学、口腔医学等）。
# 继承主校章程会把「主校无限制」错误地套到医学部上，属于**漏报转为误报**，
# 方向上不安全。因此 relation='medical' 的映射只作为**人工抓取线索**，
# 不进入章程继承链路。
NON_INHERITING_RELATIONS = {"medical", "overseas"}


def normalize(s: str) -> str:
    """全角转半角 + 去空格，用于校名比较。"""
    return re.sub(r"\s+", "", (s or "").replace("（", "(").replace("）", ")")).strip()


# 校名后缀 → 母体候选。按优先级排序，第一个命中的才用。
_SUFFIX_RULES: list[tuple[str, str]] = [
    (r"^(.*?)\(.*?\)校区$", "campus"),     # 华北电力大学(保定) → 华北电力大学
    (r"^(.*?)校区$", "campus"),            # 东北大学秦皇岛分校 → 需再剥「分校」
    (r"^(.*?)分校$", "branch"),
    (r"^(.*?)分校区$", "branch"),
    (r"^(.*?)\(.*?\)分校$", "branch"),
]


def infer_parent(name: str, known_names: set[str]) -> tuple[str | None, str]:
    """从校名推断母体校名（只给校名，不给 school_id）。

    返回 (母体校名, relation)；推断不出返回 (None, '')。
    """
    n = normalize(name)
    # 先剥括号：括号里是地名/校区名，不是校名的一部分
    for rx, rel in _SUFFIX_RULES:
        m = re.match(rx, n)
        if m:
            cand = m.group(1).strip()
            # 剥完可能还剩「分校」（如「东北大学秦皇岛分校」→ 「东北大学秦皇岛」）
            cand = re.sub(r"分校$", "", cand).strip()
            if cand in known_names:
                return cand, rel
    # 医学部/医学院：先剥后缀再查
    m = re.match(r"^(.*?)(医学部|医学院)$", n)
    if m:
        cand = m.group(1).strip()
        if cand in known_names:
            return cand, "medical"
    return None, ""


def build_mapping(con: sqlite3.Connection) -> list[dict]:
    """算出 child_id → (parent_id, relation, note) 的完整映射。"""
    schools = {sid: nm for sid, nm in con.execute("SELECT school_id, name FROM core_school")}
    by_name = {normalize(nm): sid for sid, nm in schools.items()}
    known = set(by_name)

    out: list[dict] = []
    used: set[str] = set()

    # 1) 人工确认优先
    for child_name, parent_name, rel, note in MANIFEST:
        cid = by_name.get(normalize(child_name))
        pid = by_name.get(normalize(parent_name))
        if not cid or not pid:
            continue
        if cid == pid:
            continue
        out.append({"child_id": cid, "parent_id": pid, "relation": rel,
                    "note": note, "source": "manifest"})
        used.add(cid)

    # 2) 其余按规则推断
    for sid, nm in schools.items():
        if sid in used:
            continue
        cand, rel = infer_parent(nm, known)
        if not cand:
            continue
        pid = by_name[normalize(cand)]
        if not pid or pid == sid:
            continue
        out.append({"child_id": sid, "parent_id": pid, "relation": rel,
                    "note": f"按校名后缀推断：{nm} → {cand}",
                    "source": "inferred"})
    return out


def apply(con: sqlite3.Connection, rows: list[dict]) -> int:
    """写入 core_school_parent。

    ★ 2026-12-18：DDL 不再自带副本，改为从 `data/schema.sql` 切出。

      事故记录：本函数此前内嵌一份 `CREATE TABLE core_school_parent` 副本，
      **丢掉了真源里的两条外键**（child_id / parent_id → core_school.school_id）。
      于是活库的 core_school_parent 一直没有 FK 约束 —— 与
      `etl/subject_req.py` 自带 `core_program_subject` 副本、
      `etl/rebuild_employment_view.py` 自带 `v_school_employment` 副本
      是**同一类缺陷**：副本迟早漂移，且漂移会静默固化到活库。

      现状（2026-12-18 核对）：19 行全部命中 core_school，无孤儿；
      但这属于「碰巧没出事」，不是「有约束保证」。
    """
    from schema_guard import (assert_scoped, segment, split_sql_statements,
                              strip_sql_comments)

    ddl = segment("G-11")

    # 只重建这一张表，别碰章程表本身：从 G-11 段里精确挑出
    # core_school_parent 的 DROP / CREATE / 索引三条，别整块执行。
    #
    # ★ 必须先剥注释再判定语句类型：这些语句前面都带着大段 `--` 说明
    #   （「为什么必须显式建表而不能靠字符串推断」那一整段），
    #   不剥的话 startswith('DROP TABLE ...') 一条都匹配不上。
    wanted = []
    for stmt in split_sql_statements(ddl):
        t = strip_sql_comments(stmt).strip()
        if not t:
            continue
        u = t.upper()
        if u.startswith("DROP TABLE IF EXISTS CORE_SCHOOL_PARENT"):
            wanted.append(t)
        elif u.startswith("CREATE TABLE CORE_SCHOOL_PARENT"):
            wanted.append(t)
        elif u.startswith("CREATE INDEX") and "CORE_SCHOOL_PARENT" in u:
            wanted.append(t)
    if not wanted:
        raise RuntimeError(
            "G-11 段里切不出 core_school_parent 的 DDL —— "
            "真源结构变了，拒绝用本地副本兜底（宁可报错，不要漂移）")

    # 作用域校验只针对**真正要执行的这几条**，而不是整个 G-11 段。
    # （旧写法对整段 assert_scoped，白名单漏了 G-11 后来新增的
    #  charter_scoped_clause / v_program_scoped_gate → 直接抛错，
    #   这个脚本的 --apply 其实一直跑不通。）
    assert_scoped(";\n".join(wanted), {"core_school_parent"})

    con.executescript(";\n".join(wanted) + ";")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    con.executemany(
        "INSERT OR REPLACE INTO core_school_parent"
        "(child_id,parent_id,relation,note,created_at) VALUES (?,?,?,?,?)",
        [(r["child_id"], r["parent_id"], r["relation"], r["note"], now) for r in rows],
    )
    con.commit()
    return len(rows)


def inheritable(rows: list[dict]) -> list[dict]:
    """筛出**可以继承**母校章程的映射（排除 medical / overseas）。"""
    return [r for r in rows if r["relation"] not in NON_INHERITING_RELATIONS]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写入 core_school_parent")
    ap.add_argument("--show", action="store_true", help="显示映射明细")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    rows = build_mapping(con)

    print(f"映射条数: {len(rows)}（其中可继承章程的 {len(inheritable(rows))}）")
    print()
    if args.show:
        for r in sorted(rows, key=lambda x: x["relation"]):
            ch = con.execute("SELECT name FROM core_school WHERE school_id=?", (r["child_id"],)).fetchone()[0]
            pa = con.execute("SELECT name FROM core_school WHERE school_id=?", (r["parent_id"],)).fetchone()[0]
            n = con.execute("SELECT COUNT(*) FROM v_program_gate_all WHERE year=2026 AND batch='一段' AND school_id=?",
                            (r["child_id"],)).fetchone()[0]
            hasp = con.execute("SELECT COUNT(*) FROM school_charter WHERE school_id=?", (r["parent_id"],)).fetchone()[0]
            inherit = "可继承" if r["relation"] not in NON_INHERITING_RELATIONS else "需单独抓"
            print(f"  [{r['relation']:8s}] {ch:28s} ({n:3d}单元) → {pa:16s} "
                  f"母校章程 {hasp} 篇 · {inherit}")

    if args.apply:
        n = apply(con, rows)
        print(f"\n已写入 core_school_parent: {n} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
