#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DDL 真源一致性回归（只读）——BB94 守门脚本。

守的是什么
----------
`data/schema.sql` 是 README 明写的「**DDL 唯一真源**」。但真源与活库
长期漂移，且漂移会**静默固化**（`CREATE TABLE IF NOT EXISTS` 遇到已存在的
表是 no-op，新库上写错的结构改不回来）。

2026-12-18 全库审计挖出的漂移（都已修）：
  D0 致命  `core_school` 的表级 CHECK 夹在列列表中间 → **整份 schema.sql
           在空库上建不出新库**（11 条语句失败，连带 4 个索引 + 6 条 ALTER
           全不执行）。SQLite 要求表级约束必须是列列表的最后几项。
  D1       `v_school_employment` 活库比真源**新**（有 [QUARANTINED] 过滤、
           有 metric_quarantined），真源是陈旧版 → 跑 G14 段会把视图**回退**，
           `metric_count>0` 院校 92 → 0。成因：`rebuild_employment_view.py`
           自带一份 CREATE VIEW 副本。
  D2       `core_school_parent` 真源有两条 FK、活库没有 → 成因：
           `school_parent_map.py` 自带一份 CREATE TABLE 副本。
  D3       `idx_cp_2025` / `idx_cp_bn` 只在活库，从未进版本库。

断言
----
  1. **schema.sql 能在空库上建出完整库**（新库可行性）——
     漂移的根源之一就是「真源自己也建不出来」。
  2. **活库表结构与 schema.sql 一致**：列集相等、主键相等、
     列类型/NOT NULL/DEFAULT 相等、外键集合相等。
     ★ 列**顺序**不比 —— SQLite 的列序无语义意义，差异只来自
       `ALTER TABLE ADD COLUMN` 追加（活库的 core_school 就是这么长出来的）。
       顺序敏感的只有位置化 INSERT/SELECT *，已核实生产代码里为 0 处。
  3. **视图定义逐条相等**（32 个）—— 视图漂移比表更隐蔽：表错了会报错，
     视图错了只是**悄悄给出不同的答案**。
  4. **索引集合与定义相等**（55 个）—— 少一个索引 = 查询计划退化；
     多一个索引 = 真源漏记，新库建不出来。
  5. **主键硬红线**：`core_program_subject` 必须是 (program_id, basis_year)，
     `core_subject_req` 必须是 (req_id,)。
  6. **生产 .py 文件里不得再自带 schema.sql 的表/视图/索引副本**。
  7. `etl.subject_req._extract_ddl()` 能切出 schema.sql 里的表。

用法
----
    python tools/test_schema_ddl_alignment.py
    python tools/test_schema_ddl_alignment.py --db D:/tmp/xxx.db
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))

DB = ROOT / "data" / "gaokao.db"
SCHEMA = ROOT / "data" / "schema.sql"

# 硬红线：主键必须是这样（错了会静默改变数据语义）
EXPECTED_PK = {
    "core_program_subject": ("program_id", "basis_year"),
    "core_subject_req": ("req_id",),
}

# 选考模块的 4 张表：它们的 DDL 只能来自 schema.sql，且主键受硬红线保护
GUARDED_TABLES = ("ref_subject", "ref_subject_combo",
                   "core_subject_req", "core_program_subject")

PASS = 0
FAIL = 0
FAILS: list[str] = []


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(msg)


# ---------------------------------------------------------------- SQL 解析

def strip_comments(sql: str) -> str:
    """剥掉 SQL 注释，保留字符串字面量内容。

    必须剥，否则：
      · 注释里的引号/分号会把切分器带进错误状态；
      · 比对视图定义时，注释差异会淹没真实差异（裸比会 32/32 全假阳性）。
    """
    out, i, n = [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            out.append(sql[i:j + 1])
            i = j + 1
            continue
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
            out.append(" ")
            continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            continue
        out.append(c)
        i += 1
    return "".join(out)


def split_statements(sql: str) -> list[str]:
    """按分号切语句，但字符串字面量里的分号不算。"""
    out, buf, i, n = [], [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            buf.append(sql[i:j + 1])
            i = j + 1
            continue
        if c == ";":
            out.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    if "".join(buf).strip():
        out.append("".join(buf))
    return out


def split_body(body: str) -> list[str]:
    """按**顶层**逗号切列定义（括号内的逗号不算）。"""
    parts, buf, depth, i, n = [], [], 0, 0, len(body)
    while i < n:
        c = body[i]
        if c == "'":
            j = i + 1
            while j < n:
                if body[j] == "'":
                    if j + 1 < n and body[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            buf.append(body[i:j + 1])
            i = j + 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if c == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    if "".join(buf).strip():
        parts.append("".join(buf))
    return parts


def norm(sql: str) -> str:
    """规范化 SQL 文本：去注释、压空白、去尾分号、去 IF NOT EXISTS。"""
    t = strip_comments(sql or "")
    t = re.sub(r"\s+", " ", t).strip().rstrip(";").strip()
    t = re.sub(r"\bIF\s+NOT\s+EXISTS\b", "", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip()
    # SQLite 把 CREATE TABLE 的 `ON` 关键字按原样存进 sqlite_master，
    # 真源写大写、活库是小写 → 大小写归一，避免假阳性。
    t = re.sub(r"\b(on)\b", lambda m: m.group(1).upper(), t)
    return t


def _norm_default(val: str | None) -> str | None:
    """归一 DEFAULT 文本：剥掉外层括号、压空白。

    SQLite 的行为：
      · 真源写 `DEFAULT (datetime('now'))` → 活库 dflt_value 存 `datetime('now')`
        （**括号被剥掉**了）；
      · 真源写 `DEFAULT 'primary'` → 活库存 `'primary'`（引号保留）。
    所以两侧都要归一后再比，否则 7 张表永远报假阳性。
    """
    if val is None:
        return None
    v = re.sub(r"\s+", " ", val).strip()
    if v.upper() == "NULL":
        return None
    # 剥外层括号（可能多层）
    while v.startswith("(") and v.endswith(")"):
        inner = v[1:-1].strip()
        # 只有括号整体被平衡地包住才剥
        if inner.count("(") != inner.count(")"):
            break
        v = inner
    return v


def _is_real_ddl(code: str, m: re.Match) -> bool:
    """判断这处 CREATE 是不是**真的在定义 DDL**（而不是引用/正则/锚点）。

    必须排除的假阳性（否则守门脚本被噪音淹没 —— 而被当成噪音的守门脚本
    比没有更糟）：
      · 正则：  re.search(r"CREATE TABLE IF NOT EXISTS core_school \\((.*?)\\n\\);", ...)
      · 锚点：  tail = "CREATE TABLE cached_special_gate"（从真源切视图用）
      · docstring 里的一段说明文字

    判据：
      1. CREATE 之后紧跟**列定义的开括号**（`CREATE ... <name> (`）；
      2. 括号里不是正则形态（`.*?` 之类）；
      3. 括号里至少有一项长得像「列名 + 类型」（TEXT/INTEGER/REAL/...）——
         真 DDL 一定有类型，正则形态没有。
    """
    tail = code[m.end():m.end() + 400]
    t = tail.lstrip()
    if t.upper().startswith("IF NOT EXISTS"):
        t = t[len("IF NOT EXISTS"):].lstrip()
    if not t.startswith("("):
        return False
    # 找配对的右括号（括号内可以有嵌套）
    depth, j = 0, 0
    while j < len(t):
        if t[j] == "(":
            depth += 1
        elif t[j] == ")":
            depth -= 1
            if depth == 0:
                break
        j += 1
    inner = t[1:j]
    # 正则形态排除
    if re.search(r"\.\*", inner):
        return False
    # 真 DDL 的列定义里一定有类型关键字
    if not re.search(r"\b(TEXT|INTEGER|REAL|BLOB|NUMERIC|BOOLEAN|VARCHAR|DOUBLE|FLOAT)\b",
                     inner, re.I):
        return False
    return True


def _strip_py_comments_and_docstrings(code: str) -> str:
    """去掉 Python 的 `#` 注释与三引号 docstring，保留行结构（便于报行号）。

    ★ 为什么必须去 docstring：
      `tools/migrate_school_web_columns.py` 的文件头文档里写着
      「从 `data/schema.sql` 里取出 core_school 的列定义」——
      那是**说明**不是 DDL 副本。不去掉就会一直报假阳性，
      而假阳性会让守门脚本被人当成噪音忽略 —— 那比没有守卫更糟。
    """
    out = []
    i, n = 0, len(code)
    while i < n:
        c = code[i]
        # 三引号 docstring
        if code.startswith('"""', i) or code.startswith("'''", i):
            q = code[i:i + 3]
            j = code.find(q, i + 3)
            j = n if j < 0 else j + 3
            out.append(" " * 0 + "\n" * code.count("\n", i, j))
            i = j
            continue
        # # 注释（不在字符串里）
        if c == "#":
            j = code.find("\n", i)
            j = n if j < 0 else j
            i = j
            continue
        # 普通字符串，跳过内容（避免里面的 # 被当注释）
        if c in "\"'":
            j = i + 1
            while j < n:
                if code[j] == "\\":
                    j += 2
                    continue
                if code[j] == c:
                    j += 1
                    break
                j += 1
            out.append(code[i:j])
            i = j
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _extract_default(rest: str) -> str | None:
    """从列定义尾部取出 DEFAULT 的值。

    值有三种形态：
      · 带引号的字面量   DEFAULT 'primary'
      · 括号表达式       DEFAULT (datetime('now'))
      · 裸标识符/数字    DEFAULT 0
    必须引号感知 + 括号感知 —— 朴素正则会在 `DEFAULT 'primary'` 的引号处截断。
    """
    m = re.search(r"\bDEFAULT\b", rest, re.I)
    if not m:
        return None
    tail = rest[m.end():].lstrip()

    if tail.startswith("'"):
        j = 1
        while j < len(tail):
            if tail[j] == "'":
                if j + 1 < len(tail) and tail[j + 1] == "'":
                    j += 2
                    continue
                break
            j += 1
        return tail[:j + 1]

    if tail.startswith("("):
        depth, j = 0, 0
        while j < len(tail):
            if tail[j] == "(":
                depth += 1
            elif tail[j] == ")":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        return _norm_default(tail[:j])

    # 裸值：取到下一个列级约束关键字或行尾
    bm = re.match(r"(.+?)(?=\s+(?:NOT\s+NULL|NULL|COLLATE|CHECK|REFERENCES"
                   r"|UNIQUE|PRIMARY)\b|\Z)", tail, re.I | re.S)
    val = bm.group(1).strip() if bm else tail.strip()
    return _norm_default(val)


def parse_ddl_table(body: str) -> tuple[dict, tuple, set]:
    """解析 CREATE TABLE 体 → (列属性, 主键, 外键集合)。

    列属性: name -> (type, notnull, default)
    两种主键写法都要认：
      - 表级 `PRIMARY KEY (a, b)`
      - 列级内联 `col TEXT PRIMARY KEY`
    两种外键写法都要认：
      - 表级 `FOREIGN KEY (a) REFERENCES t(b)`
      - 列级内联 `col TEXT REFERENCES t(b)`
    """
    cols: dict[str, tuple[str, bool, str | None]] = {}
    pk: list[str] = []
    fks: set[tuple[str, str, str]] = set()

    for part in split_body(body):
        p = part.strip()
        if not p:
            continue

        m = re.match(r"PRIMARY\s+KEY\s*\(([^)]*)\)", p, re.I)
        if m:
            pk = [x.strip().strip('"`[]') for x in m.group(1).split(",") if x.strip()]
            continue

        m = re.match(r"FOREIGN\s+KEY\s*\(([^)]*)\)\s*REFERENCES\s+(\w+)\s*\(([^)]*)\)",
                     p, re.I | re.S)
        if m:
            for col in m.group(1).split(","):
                fks.add((col.strip().lower(), m.group(2).lower(),
                          m.group(3).strip().lower()))
            continue

        if re.match(r"(UNIQUE|CHECK|CONSTRAINT)\b", p, re.I):
            continue

        m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s+(.*)$", p, re.S)
        if not m:
            continue
        name, rest = m.group(1), m.group(2).strip()

        tm = re.match(r"([A-Za-z][A-Za-z0-9() ]*?)\s*(?:NOT\s+NULL|NULL|DEFAULT"
                      r"|COLLATE|CHECK|REFERENCES|UNIQUE|PRIMARY|\Z)", rest, re.I)
        typ = (tm.group(1).strip() if tm else rest.split()[0]).upper()
        notnull = bool(re.search(r"\bNOT\s+NULL\b", rest, re.I))

        # DEFAULT：SQLite 把 `(datetime('now'))` 的括号**原样**存进 dflt_value，
        # 真源写 `(datetime('now'))`、活库存 `datetime('now')` → 必须剥括号比，
        # 否则 7 张表会永远报假阳性。
        #
        # ★ 取值可能是**带引号的字面量**（DEFAULT 'primary'）或括号表达式
        #   （DEFAULT (datetime('now'))）—— 不能用「非空白字符」去切，
        #   否则会在 'primary 的第一个引号处截断成 "'"。
        dflt = _extract_default(rest)

        if re.search(r"\bPRIMARY\s+KEY\b", rest, re.I) and not pk:
            pk = [name]

        fkm = re.search(r"\bREFERENCES\s+(\w+)\s*\(([^)]*)\)", rest, re.I)
        if fkm:
            fks.add((name.lower(), fkm.group(1).lower(), fkm.group(2).strip().lower()))

        cols[name] = (typ, notnull, dflt)

    return cols, tuple(pk), fks


def _parse_pk(body: str) -> tuple[str, ...]:
    """主键列序（兼容表级与列级两种写法）。"""
    cols, pk, _ = parse_ddl_table(body)
    return pk


def _live_pk(con: sqlite3.Connection, table: str) -> tuple[str, ...]:
    """从活库读主键列序。

    用 `PRAGMA table_info` 的 pk 字段（index 5），不用 index_list：
      - `INTEGER PRIMARY KEY` 是 rowid 别名，**没有**对应的自动索引；
      - index_list 的 origin 在 index 3，不是 index 4。
    """
    rows = list(con.execute(f"PRAGMA table_info({table})"))
    pk_rows = [(r[5], r[1]) for r in rows if r[5]]
    pk_rows.sort()
    return tuple(name for _, name in pk_rows)


def _live_cols(con: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


# ---------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser(description="BB94 DDL 真源一致性回归")
    ap.add_argument("--db", default=str(DB), help="数据库路径（测试用）")
    args = ap.parse_args()

    sql = SCHEMA.read_text(encoding="utf-8")
    clean = strip_comments(sql)
    stmts = split_statements(clean)

    # ---- 解析 schema.sql 的全部对象 ----
    s_tables: dict[str, str] = {}
    s_indexes: dict[str, str] = {}
    s_views: dict[str, str] = {}
    for st in stmts:
        t = st.strip()
        if not t:
            continue
        m = re.match(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?(\w+)",
                     t, re.I)
        if m:
            s_tables[m.group(1)] = t
            continue
        m = re.match(r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?"
                     r"[\"`\[]?(\w+)", t, re.I)
        if m:
            s_indexes[m.group(2)] = t
            continue
        m = re.match(r"CREATE\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?(\w+)",
                     t, re.I)
        if m:
            s_views[m.group(1)] = t

    con = sqlite3.connect(args.db)
    try:
        l_tables = {r[0]: r[1] for r in con.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='table'"
            " AND name NOT LIKE 'sqlite_%'")}
        l_indexes = {r[0]: r[1] for r in con.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='index'"
            " AND name NOT LIKE 'sqlite_%'")}
        l_views = {r[0]: r[1] for r in con.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='view'")}

        # ==== 断言 1：schema.sql 能在空库上建出完整库 ====
        # 真源自己都建不出来，就没有资格当真源。
        fresh = sqlite3.connect(":memory:")
        try:
            fresh.executescript(sql)
            build_err = None
        except sqlite3.Error as e:
            build_err = str(e)
        finally:
            fresh.close()
        ok(build_err is None,
           f"schema.sql 在空库上 executescript 失败：{build_err} —— "
           "真源自己建不出新库（常见原因：表级约束夹在列列表中间；"
           "SQLite 要求表级 CHECK/UNIQUE/PK/FK 必须是列列表的最后几项）")

        # ==== 断言 2：对象集合相等 ====
        ok(set(s_tables) == set(l_tables),
           f"表集合不一致：真源有活库无 {sorted(set(s_tables) - set(l_tables))}；"
           f"活库有真源无 {sorted(set(l_tables) - set(s_tables))}")
        ok(set(s_views) == set(l_views),
           f"视图集合不一致：真源有活库无 {sorted(set(s_views) - set(l_views))}；"
           f"活库有真源无 {sorted(set(l_views) - set(s_views))}")
        ok(set(s_indexes) == set(l_indexes),
           f"索引集合不一致：真源有活库无 {sorted(set(s_indexes) - set(l_indexes))}；"
           f"活库有真源无 {sorted(set(l_indexes) - set(s_indexes))} —— "
           "少一个索引=查询计划退化，多一个=新库建不出来")

        # ==== 断言 3：视图定义逐条相等 ====
        # 视图漂移比表更隐蔽：表错了会报错，视图错了只是悄悄给出不同的答案。
        vdiff = []
        for v in sorted(set(s_views) & set(l_views)):
            if norm(s_views[v]) != norm(l_views[v]):
                vdiff.append(v)
        ok(not vdiff,
           f"视图定义与 schema.sql 不一致（{len(vdiff)} 个）：{vdiff[:6]} —— "
           "视图错了不会报错，只会悄悄给出不同的答案")

        # ==== 断言 4：索引定义逐条相等 ====
        idiff = []
        for ix in sorted(set(s_indexes) & set(l_indexes)):
            if norm(s_indexes[ix]) != norm(l_indexes[ix]):
                idiff.append(ix)
        ok(not idiff,
           f"索引定义与 schema.sql 不一致（{len(idiff)} 个）：{idiff[:6]}")

        # ==== 断言 5：表结构逐表比对 ====
        for t in sorted(set(s_tables) & set(l_tables)):
            m = re.match(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?"
                          + re.escape(t) + r"\s*\((.*)\)\s*;?\s*$", s_tables[t], re.S)
            if not m:
                ok(False, f"真源里解析不出表 {t} 的列定义")
                continue
            s_cols, s_pk, s_fks = parse_ddl_table(m.group(1))

            l_rows = list(con.execute(f"PRAGMA table_info({t})"))
            l_cols = {r[1]: (str(r[2] or "").upper(), bool(r[3]),
                             _norm_default(str(r[4]) if r[4] is not None else None))
                      for r in l_rows}
            l_pk = _live_pk(con, t)
            l_fks = {(r[3].lower(), r[2].lower(), r[4].lower())
                     for r in con.execute(f"PRAGMA foreign_key_list({t})")}

            # 列**集合**相等（顺序不比：SQLite 列序无语义意义，
            # 差异只来自 ALTER TABLE ADD COLUMN 追加）
            ok(set(l_cols) == set(s_cols),
               f"{t} 列集与 schema.sql 不一致："
               f"仅真源={sorted(set(s_cols) - set(l_cols))} "
               f"仅活库={sorted(set(l_cols) - set(s_cols))}")
            for cn in sorted(set(s_cols) & set(l_cols)):
                st_, sn, sd = s_cols[cn]
                lt_, ln, ld = l_cols[cn]
                ok(st_ == lt_, f"{t}.{cn} 类型：真源={st_} 活库={lt_}")
                ok(sn == ln, f"{t}.{cn} NOT NULL：真源={sn} 活库={ln}")
                ok((sd or "").upper() == (ld or "").upper(),
                   f"{t}.{cn} DEFAULT：真源={sd!r} 活库={ld!r}")

            ok(l_pk == s_pk,
               f"{t} 主键与 schema.sql 不一致：真源={s_pk} 活库={l_pk} —— "
               "副本已固化，新库上改不回来")
            ok(l_fks == s_fks,
               f"{t} 外键与 schema.sql 不一致：真源={sorted(s_fks)} "
               f"活库={sorted(l_fks)} —— 自带 DDL 副本的典型后果")

            # ==== 断言 6：主键硬红线 ====
            if t in EXPECTED_PK:
                ok(l_pk == EXPECTED_PK[t],
                   f"{t} 主键是 {l_pk}，必须是 {EXPECTED_PK[t]} —— "
                   "主键错成 (program_id, req_id) 会让自动匹配顶掉 manual 链接")
    finally:
        con.close()

    # ==== 断言 7：生产 .py 不得自带 schema.sql 的表/视图/索引副本 ====
    # 全量扫描：schema.sql 定义的每一个对象，任何**生产** .py 都不得再
    # CREATE 一次 —— 副本迟早漂移，且漂移会变成静默的结构性缺陷。
    # 测试脚本（test_*.py）建合成夹具是合法的，跳过。
    #
    # ★ 必须剥注释后再扫，否则两类假阳性：
    #   · 文档字符串里写「本函数此前内嵌一份 CREATE TABLE core_school_parent 副本」
    #     —— 那是事故记录，不是副本；
    #   · `military_plan_import.py:scope_view_sql()` 里写
    #     `tail = "CREATE TABLE cached_special_gate"` —— 那是**从真源切**视图用的
    #     锚点字符串，不是自带定义。
    sql_objs = set(s_tables) | set(s_views) | set(s_indexes)
    dupes = []
    pat = re.compile(r"CREATE\s+(?:UNIQUE\s+)?(?:TABLE|VIEW|INDEX)\s+"
                     r"(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?(\w+)", re.I)
    for py in sorted(ROOT.rglob("*.py")):
        if "__pycache__" in py.parts or ".git" in py.parts:
            continue
        if py.name.startswith("test_") or py.name == "test_schema_ddl_alignment.py":
            continue  # 测试脚本建合成夹具是合法的
        text = py.read_text(encoding="utf-8", errors="ignore")
        # ★ 在**原文**上扫，而不是剥完注释/docstring 的版本：
        #   DDL 副本常就藏在字符串字面量里
        #   （如 `return '''CREATE TABLE ... '''`），
        #   剥字符串会把它一起剥掉 → 守卫反而看不见副本。
        #   判「是不是真副本」交给 _is_real_ddl 负责。
        for m in pat.finditer(text):
            ob = m.group(1)
            if ob not in sql_objs:
                continue
            if not _is_real_ddl(text, m):
                continue
            line_no = text[:m.start()].count("\n") + 1
            dupes.append(f"{py.relative_to(ROOT)}:{line_no} ({ob})")
    ok(not dupes,
       f"生产 .py 文件里仍有 schema.sql 对象的 DDL 副本（必须从真源取）：{dupes[:5]}")

    # ==== 断言 8：_extract_ddl 能切出 schema.sql 里的表 ====
    try:
        from subject_req import _extract_ddl
        for t in GUARDED_TABLES:
            got = _extract_ddl(sql, t)
            ok("CREATE TABLE" in got and t in got, f"_extract_ddl 切不出 {t}")
            # 只取 CREATE TABLE 那一条来判主键 —— _extract_ddl 的输出还带着
            # CREATE INDEX 语句，整段拿去解析主键会误判。
            mm = re.match(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?"
                          + re.escape(t) + r"\s*\((.*)\)\s*;?\s*$",
                          got.strip(), re.S)
            got_pk = parse_ddl_table(mm.group(1))[1] if mm else ()
            ok(got_pk == EXPECTED_PK.get(t, got_pk),
               f"_extract_ddl 切出的 {t} 主键不是 {EXPECTED_PK.get(t)}（切出的是 {got_pk}）")
    except Exception as e:  # noqa: BLE001
        ok(False, f"_extract_ddl 不可用：{e}")

    print(f"DDL 真源一致性回归：{PASS} 通过 / {FAIL} 失败")
    for f in FAILS:
        print("FAIL:", f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
