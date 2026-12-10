"""重建章程相关视图（不重抓、不重抽，只刷视图定义）。

为什么需要独立工具
------------------
`etl/charter_extract.py --apply` 会重跑全部 2,849 篇抽取（分钟级），
而改视图定义时只需要重建视图本身。混在一起会让人为了改一行 SQL
先跑一遍全量抽取 —— 慢，而且容易在无关的地方引入变量。

安全护栏
--------
1. 走 `etl/schema_guard.py` 的 `segment("G-11")` 取 DDL 片段，
   绝不执行整份 schema.sql（那会清空 13+ 张表，见 schema_guard 模块说明）。
2. `assert_scoped` 校验 DROP 对象在白名单内。
3. 重建前先 `emergency_snapshot()`，重建后逐表比对行数（BB20 守护）。
4. **只执行 CREATE VIEW**，一律跳过 DROP TABLE / CREATE TABLE。
   G-11 段含有 `DROP TABLE IF EXISTS charter_clause / school_charter`
   （那是为了从零重建整张表准备的），误执行会清空 2,849 篇章程
   和 15,970 条条款 —— 踩坑 #10「重建视图连带清表」的翻版。
5. **重建后逐视图比对 sqlite_master 里存的定义**，与 DDL 源文本不一致
   就报错退出（见下面「静默失效」一节）。

静默失效：为什么「重建成功」不等于「视图变了」
----------------------------------------------
第一版用 `stmt.lstrip().upper().startswith("CREATE VIEW")` 判定视图语句，
结果一次都匹配不到 —— 因为 `split_sql` 按 `;` 切分，而每条 `CREATE VIEW`
**前面都带 `--` 说明注释**（如「-- 全年份真实投档线。」），注释被算进
语句体，`lstrip()` 只去空白不去注释。于是：

    DROP VIEW 从未执行  →  视图还在
    CREATE VIEW IF NOT EXISTS 因视图已存在被静默跳过
    工具照样打印「已重建: v_program_gate_all」  ← 骗人

症状：`data/schema.sql` 里明明加了 `physical_free`，
`v_program_gate_all` / `v_vol_plan_output` 里就是没有。

修法（本版）：
  · 先把整段 SQL 的注释**剥离**，再切分、再判定 —— 顺带修掉
    「注释里的引号/分号打乱 split_sql 引用状态」的隐患。
  · 用正则搜语句内部的 `CREATE VIEW`，不依赖语句开头长什么样。
  · 重建后逐视图核对 `sqlite_master.sql`，对不上直接 exit 1。

用法
----
    python tools/rebuild_charter_views.py                       # 重建 G-11
    python tools/rebuild_charter_views.py --dry-run             # 只打印要执行的语句
    python tools/rebuild_charter_views.py --segments G-11 G23   # 连带重建下游视图
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
sys.path.insert(0, str(ROOT / "etl"))

# 默认重建 G-11（章程段）。
# 需要连带重建下游视图时用 --segments 追加，例如 --segments G-11 G23
# （G23 段含 v_program_gate_all / v_vol_plan_output，它们引用 v_charter_gate 的列）。
DEFAULT_SEGMENTS = ("G-11",)

# 需要守卫的底表：重建视图前后行数必须完全一致。
BASE_TABLES = (
    "school_charter",
    "charter_clause",
    "core_school_parent",
    "core_school_alias",
    "core_school",
    "core_program",
    "admit_record",
    "vol_rank_forecast",
    "vol_plan",
    "vol_plan_slot",
)

# 需要守卫的视图：重建后行数必须完全一致。
GUARD_VIEWS = (
    "v_charter_gate",
    "v_charter_coverage",
    "v_program_charter_gate",
    "v_program_line",
    "v_program_gate_all",
    "v_program_collect",
    "v_vol_candidate",
    "v_vol_plan_output",
    "v_vol_plan_overview",
)

_CREATE_VIEW_RE = re.compile(
    r"CREATE\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)", re.I
)
# 绝不允许在本工具里执行的语句类型（底表重建必须走 charter_extract --apply）
_FORBIDDEN_RE = re.compile(r"\b(DROP\s+TABLE|CREATE\s+TABLE|ALTER\s+TABLE|DROP\s+INDEX|CREATE\s+INDEX|INSERT|DELETE|UPDATE)\b", re.I)


def strip_sql_comments(sql: str) -> str:
    """剥掉 SQL 注释（`--` 到行尾、`/* */` 块），保留字符串字面量内容。

    ★ 必须**先剥注释再切分**：`split_sql` 靠跟踪单双引号来判断分号是不是
    字符串内的分隔符。如果注释里出现一个英文撇号（don't / school's），
    引用状态会被带偏，后面真正的语句分隔符就不切了。
    """
    out: list[str] = []
    quote: str | None = None
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"`":
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _is_create_view(stmt: str) -> bool:
    """判断一条语句是不是 CREATE VIEW。

    ★ 用正则搜语句**内部**，而不是 `lstrip().startswith(...)` ——
      注释前缀会让 startswith 一条都匹配不到（见模块 docstring 的静默失效）。
    """
    return bool(_CREATE_VIEW_RE.search(stmt))


def _view_name(stmt: str) -> str | None:
    """从 CREATE VIEW 语句里取视图名。"""
    m = _CREATE_VIEW_RE.search(stmt)
    return m.group(1) if m else None


def _normalize_sql(sql: str) -> str:
    """归一化 SQL 文本，便于比对（去空白、去大小写差异）。"""
    s = re.sub(r"\s+", " ", sql or "").strip()
    s = re.sub(r"\s*\(\s*", "(", s)
    s = re.sub(r"\s*\)\s*", ")", s)
    s = re.sub(r"\s*,\s*", ",", s)
    return s.lower()


def _view_body(sql: str, name: str) -> str:
    """取视图定义的**主体**（去掉 `CREATE VIEW [IF NOT EXISTS] <name> AS` 头部）。

    两边必须用同一个函数剥头 —— 否则一边残留视图名、一边不残留，
    比对必然不等（第一版就栽在这：want 变成 "v_charter_gate as select..."，
    got 变成 "select..."，8 个视图全被误报成"不一致"）。
    """
    head = re.compile(
        r"^\s*CREATE\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?" + re.escape(name) + r"\s+AS\s+",
        re.I,
    )
    body = head.sub("", sql or "", count=1)
    return _normalize_sql(body)


def row_counts(con: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in BASE_TABLES:
        try:
            out[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except sqlite3.OperationalError:
            out[t] = -1  # 表不存在，哨兵值
    for v in GUARD_VIEWS:
        try:
            out[v] = con.execute(f"SELECT COUNT(*) FROM {v}").fetchone()[0]
        except sqlite3.OperationalError:
            out[v] = -1
    return out


def view_defs(con: sqlite3.Connection) -> dict[str, str]:
    """取库里每个视图的定义（sqlite_master.sql）。"""
    rows = con.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='view'"
    ).fetchall()
    return {r[0]: r[1] or "" for r in rows}


def ddl_for(segments: tuple[str, ...]) -> str:
    """取各段的 DDL。G-11 走 charter_extract.g11_ddl()（含 allowlist 校验），
    其余段直接走 schema_guard.segment()。"""
    from charter_extract import g11_ddl
    from schema_guard import segment

    parts = []
    for seg in segments:
        if seg == "G-11":
            parts.append(g11_ddl())
        else:
            parts.append(segment(seg))
    return "\n".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--segments", nargs="+", default=list(DEFAULT_SEGMENTS),
                    help="要重建的 schema 段，默认 G-11")
    args = ap.parse_args()

    from charter_extract import split_sql
    from schema_guard import emergency_snapshot

    segments = tuple(args.segments)
    con = sqlite3.connect(DB)
    before = row_counts(con)
    before_defs = view_defs(con)
    print("重建前行数:")
    for k, v in before.items():
        print(f"    {k:24s} {v}")

    ddl = ddl_for(segments)
    # ★ 先剥注释，再切分 —— 见 strip_sql_comments 的说明
    stmts = [s for s in split_sql(strip_sql_comments(ddl)) if s.strip()]
    view_stmts = [s for s in stmts if _is_create_view(s)]

    if args.dry_run:
        print(f"\n共 {len(stmts)} 条语句，其中 {len(view_stmts)} 条 CREATE VIEW:")
        for s in view_stmts:
            print("  ---", _view_name(s))
        skipped = [s for s in stmts if not _is_create_view(s)]
        print(f"跳过 {len(skipped)} 条非视图语句（底表/索引，本工具一律不执行）")
        return 0

    if not view_stmts:
        print("!! DDL 片段里没有 CREATE VIEW —— 请检查 --segments")
        return 1

    # ★ 硬护栏：执行前逐条检查，确保没有任何底表操作混进来
    for s in view_stmts:
        bad = _FORBIDDEN_RE.search(s)
        if bad:
            print(f"!! 语句里出现禁止的操作 {bad.group(0)!r}，中止")
            return 1

    print("\n创建重建前快照 ...")
    snap = emergency_snapshot(DB, "pre_rebuild_charter_views")
    print("  快照:", snap)

    # 只重建视图，不动底表。
    dropped, created = [], []
    for stmt in view_stmts:
        name = _view_name(stmt)
        if not name:
            continue
        con.execute(f"DROP VIEW IF EXISTS {name}")
        dropped.append(name)
    con.commit()

    for stmt in view_stmts:
        name = _view_name(stmt)
        con.execute(stmt)
        created.append(name)
        print("  已重建:", name)
    con.commit()

    if not created:
        print("!! 没有重建任何视图 —— 请检查 DDL 片段与 _is_create_view 判定")
        return 1
    print(f"  DROP {len(dropped)} 个视图 / CREATE {len(created)} 个视图")

    # ★★ 反静默失效校验：库里的视图定义必须与 DDL 源文本一致。
    #   少了这一步，"重建成功"可能只是打印了一行日志（模块 docstring 的教训）。
    after_defs = view_defs(con)
    mismatched = []
    for stmt in view_stmts:
        name = _view_name(stmt)
        if not name:
            continue
        want_body = _view_body(stmt, name)
        got_body = _view_body(after_defs.get(name, ""), name)
        if got_body != want_body:
            mismatched.append(name)
            if len(mismatched) <= 3:
                import difflib
                d = list(difflib.unified_diff(
                    want_body.split(", "), got_body.split(", "),
                    fromfile="DDL", tofile="DB", lineterm="", n=0))
                print("    diff:", name)
                for line in d[:20]:
                    print("      ", line)
    if mismatched:
        print("!! 重建后视图定义与 DDL 不一致:", mismatched)
        print("   视图可能没真正被替换 —— 请检查是否有同名对象占位")
        return 1
    print("视图定义与 DDL 一致 ✓")

    after = row_counts(con)
    print("\n重建后行数:")
    for k, v in after.items():
        flag = "" if before.get(k) == v else "   ← 变了!"
        print(f"    {k:24s} {v}{flag}")

    bad = [f"{t}: {before[t]} → {after[t]}" for t in BASE_TABLES if before[t] != after[t]]
    if bad:
        print("!! 底表行数变了，必须停下:", bad)
        return 1
    print("底表行数未变 ✓")

    bad_v = [f"{v}: {before[v]} → {after[v]}" for v in GUARD_VIEWS if before[v] != after[v]]
    if bad_v:
        print("!! 视图行数变了，必须停下:", bad_v)
        return 1
    print("视图行数未变 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
