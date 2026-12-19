"""schema.sql 安全访问层（2026-12-05 事故后新增）。

事故背景：
    subject_req.py 曾执行整份 data/schema.sql，其中各模块的 DROP TABLE
    清空了 G-11 章程、G-13 军警规则、G-14 就业、G-15 计划、G-16 公安、
    G-20 军校等 13+ 张表。巡检因「空表天然无孤儿」漏报，直到人工核对才发现。

本模块提供四道闸门：
    segment(name)        只取指定 [[... START/END]] 块；标记缺失/重复即报错，
                         绝不静默退化成整份 schema。
    assert_scoped(sql)   若 DDL 中的 DROP 对象超出允许集合，直接拒绝。
    apply_segment()      先快照 + 非空表保护，并把整块 DDL 包进单个事务；
                         语法错误时整块回滚，绝不留下「表已 DROP、后续未建」的半截状态。
    emergency_snapshot() 任何全量重建前自动留一份 SQLite backup API 快照。

用法：
    from schema_guard import segment, assert_scoped, emergency_snapshot

    ddl = segment("G14")
    assert_scoped(ddl, allowed={"ref_employment_metric", "ref_occupation_salary",
                                "ref_major_outlook", "v_school_employment",
                                "v_major_outlook"})
    con.executescript(ddl)
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "data" / "schema.sql"
SNAP_DIR = ROOT / "data" / "snapshots"

# 标记行末尾还有中文标题（如 "-- [[G14 START]] 就业率与薪资画像"），
# 必须把整行吃掉，否则 body 第一行是裸中文，executescript 会语法错误。
_MARK = re.compile(r"^--\s*\[\[([A-Za-z0-9\-]+)\s+(START|END)\]\][^\n]*\n?", re.M)
_DROP = re.compile(r"\bDROP\s+(TABLE|VIEW)\s+IF\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", re.I)
_TXN = re.compile(r"^\s*(BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE)\b", re.I | re.M)


def schema_text() -> str:
    return SCHEMA.read_text(encoding="utf-8")


def strip_sql_comments(sql: str) -> str:
    """剥掉 SQL 注释（行注释 `--` 与块注释 `/* */`），保留字符串字面量内容。

    为什么必须有：
      · `charter_extract.py` 的注释里带引号和分号（'；'、'--'），
        不剥就会把切分器带进错误状态；
      · 比对活库与真源的视图定义时，注释差异会淹没真实差异
        （2026-12-18 实测：裸字符串比对会把 32/32 视图全判成不一致）。
    """
    out, i, n = [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":   # 转义的单引号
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


def split_sql_statements(sql: str) -> list[str]:
    """按分号切 SQL 语句，但**字符串字面量里的分号不算**。

    `GROUP_CONCAT(x, '; ')` 这类写法会让朴素切分器把一条语句切成两半。
    """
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


def segment(name: str, sql: str | None = None) -> str:
    """精确提取一个 DDL 块，去掉标记行残留。标记异常一律抛错。"""
    text = sql if sql is not None else schema_text()
    marks = list(_MARK.finditer(text))
    starts = [m for m in marks if m.group(1) == name and m.group(2) == "START"]
    ends = [m for m in marks if m.group(1) == name and m.group(2) == "END"]
    if len(starts) != 1 or len(ends) != 1:
        raise RuntimeError(
            f"schema 块 [[{name}]] 标记异常: START={len(starts)}, END={len(ends)}；"
            "拒绝执行，防止误取整份 schema"
        )
    if starts[0].end() >= ends[0].start():
        raise RuntimeError(f"schema 块 [[{name}]] START 在 END 之后，标记顺序错误")
    body = text[starts[0].end():ends[0].start()]
    lines = body.splitlines()
    # 标记行的尾部文字（如 "-- [[G14 START]] 就业率与薪资画像"）会被一并切进来，
    # 必须以注释行整行丢弃，否则 executescript 会把中文标题当 SQL 执行。
    while lines and (not lines[0].strip() or lines[0].lstrip().startswith("--")):
        lines.pop(0)
    return "\n".join(lines).strip() + "\n"


def drops_in(sql: str) -> set[str]:
    """返回 DDL 中所有将被 DROP 的对象名（小写）。"""
    return {m.group(2).lower() for m in _DROP.finditer(sql)}


def dropped_tables(sql: str) -> set[str]:
    """只返回被 DROP 的 TABLE（视图是派生对象，DROP 后重建不丢数据）。"""
    return {m.group(2).lower() for m in _DROP.finditer(sql)
            if m.group(1).upper() == "TABLE"}


def assert_scoped(sql: str, allowed: set[str] | None = None) -> None:
    """校验 DDL 只 DROP 白名单对象。allowed=None 时禁止任何 DROP。"""
    found = drops_in(sql)
    ok = {x.lower() for x in (allowed or set())}
    bad = found - ok
    if bad:
        raise RuntimeError(
            f"DDL 越权 DROP: {sorted(bad)}；允许集合: {sorted(ok) or '空'}。"
            "若确需重建其他模块的表，请先拆分 schema 块标记。"
        )


def _table_rows(db: Path, names: set[str]) -> dict[str, int]:
    """统计待 DROP 的表里现有多少行（表不存在记 -1）。"""
    out: dict[str, int] = {}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for n in sorted(names):
            try:
                out[n] = con.execute(f"SELECT COUNT(*) FROM {n}").fetchone()[0]
            except sqlite3.Error:
                out[n] = -1
    finally:
        con.close()
    return out


def apply_segment(
    db: Path,
    name: str,
    *,
    allowed: set[str] | None = None,
    allow_data_loss: bool = False,
    sql: str | None = None,
) -> Path | None:
    """执行一个 schema 块，但先做三件 assert_scoped 不做的事。

    2026-12-09 事故：`segment("G14")` 在活库上执行，G14 块自带的
    `DROP TABLE IF EXISTS ref_employment_metric / ref_occupation_salary /
    ref_major_outlook` 把 296 + 11 + 15 行真实数据清空，而 assert_scoped
    的白名单恰好包含这三张表（它们确实属于 G14），完全拦不住。

    教训：`assert_scoped` 防的是「越模块」，不防「清空本模块」。
    所以这里补三道：
      1. 无条件先打快照（emergency_snapshot），保证可回滚；
      2. 若待 DROP 的表非空，必须显式传 allow_data_loss=True 才放行；
      3. 整块 DDL 放进一个事务，语法错也整块回滚，不留半截状态。
    """
    ddl = segment(name, sql)
    assert_scoped(ddl, allowed=allowed)
    if _TXN.search(ddl):
        raise RuntimeError(
            f"schema 块 [[{name}]] 自带事务控制语句；"
            "apply_segment 统一包裹 BEGIN/COMMIT，拒绝重复包裹"
        )

    victims = dropped_tables(ddl)
    counts = _table_rows(db, victims) if db.exists() else {}
    lossy = {k: v for k, v in counts.items() if v > 0}
    if lossy and not allow_data_loss:
        detail = "、".join(f"{k}={v}行" for k, v in sorted(lossy.items()))
        raise RuntimeError(
            f"schema 块 [[{name}]] 会清空非空表（{detail}）。"
            "确认无误请显式传 allow_data_loss=True；否则请只执行新增对象的 DDL。"
        )

    snap = emergency_snapshot(db, label=f"pre_ddl_{name.lower()}")
    con = sqlite3.connect(db)
    try:
        # ★ 整块事务：SQLite 的 DDL 也参与事务。任何一条语句语法错/约束错，
        #   前面的 DROP/CREATE/INSERT 必须一起回滚。
        #   2026-12-09 G14 事故就是 executescript 非事务执行：
        #   4 条 DROP 已生效，第 15 条 INSERT 的坏字符串才报错，
        #   库里留下「表被清空 + 字典 0 行」的半截状态。
        con.executescript("BEGIN IMMEDIATE;\n" + ddl + "\nCOMMIT;")
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return snap


def emergency_snapshot(db: Path, label: str = "pre_fresh") -> Path:
    """全量重建前的自动快照，使用 backup API 避免复制到中间状态。"""
    if not db.exists():
        return db
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = SNAP_DIR / f"gaokao_{ts}_{label}.db"
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return target
