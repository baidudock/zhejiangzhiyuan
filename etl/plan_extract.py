"""G-15 第二步：解析招生网的浙江招生计划 HTML 表格，结构化入库。

输入 data/charter/zj_plan_sources.json（plan_discover.py 产出）
输出 school_plan_source / school_plan_item 表

表头识别（各校写法不一）：
  专业/专业名称/专业（类）名称/招生专业  → major_name
  计划/计划数/招生人数/人数              → plan_count
  学制/年限/学习年限                      → duration
  学费/收费标准/学费(元/年)               → tuition
  选考科目/选考科目要求/科目要求           → subject_req
  备注/说明                               → remark
  类别/科类/批次                          → category

用法：
    python etl/plan_extract.py --limit 5        # 试跑
    python etl/plan_extract.py --apply          # 全量入库
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
SRC = ROOT / "data" / "charter" / "zj_plan_sources.json"
HTML = ROOT / "data" / "charter" / "plan_html"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"

CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
HEADER_MAP = [
    ("major_name", r"专业|招生专业|专业名称|专业类"),
    ("plan_count", r"计划数?$|招生人数|人数$|计划"),
    ("duration", r"学制|年限"),
    ("tuition", r"学费|收费"),
    ("subject_req", r"选考科目|科目要求|选考"),
    ("remark", r"备注|说明"),
    ("category", r"类别|科类|批次|类型"),
]


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore")


def cell_text(s: str) -> str:
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", "", html.unescape(s)).strip()


def parse_duration(s: str) -> int | None:
    if not s:
        return None
    m = re.search(r"([一二三四五六七八九十]|\d+)\s*年", s)
    if not m:
        return None
    v = m.group(1)
    return CN_NUM.get(v) if v in CN_NUM else (int(v) if v.isdigit() else None)


def parse_tuition(s: str) -> int | None:
    if not s:
        return None
    # 学费列常是纯数字（5300），也可能带"元/年"或"按专业收费"
    m = re.search(r"(\d[\d,，\s]{2,9})", s)
    if not m:
        return None
    v = int(re.sub(r"[^\d]", "", m.group(1)))
    return v if 100 <= v <= 200000 else None


def parse_tables(h: str, expand_merged: bool = False
                 ) -> list[list[list[str]]]:
    """返回表格行；`expand_merged=True` 时展开 rowspan / colspan。

    ★ 默认**不展开**：已入库的 19 个 ok 源是按旧口径核对过的，
      全局展开会让浙江农林大学等源凭空多读出 36 行/8600 人。
      只有调用方拿官方总量复核、确认旧口径对不上时，才显式开这个开关。

    ★ 为什么必须展开（2026-12-12 浙江外国语学院 2024/2025 三位一体）：
      旧实现只用正则取 `<td>` 的文本，**完全丢掉 rowspan**。
      浙外的「选考科目范围」是 `<td rowspan="9">不提科目要求</td>`，
      后续 8 行因此只有 3 个 td：
          ['普通类', '西班牙语…', '20']
      parse_rows 按「行首省略类别列」左补 None，变成
          [None, '普通类', '西班牙语…', '20']
      → major_name 读成「普通类」，真正的专业名被塞进 subject_req；
        计划数碰巧还对，所以对账闸门看不出异常，2024 只抽到 4 行/70 人
        （官方总量 115），专业名却全是错的——比少读更危险的静默错数。

      这里按 HTML 语义把合并单元格映射到它覆盖的每一列/每一行，
      使所有数据行与表头同宽；不改 parse_rows 的补位规则，
      因而不会影响原来靠「行首省略」正确解析的源。
    """
    out = []
    for m in re.finditer(r"<table[^>]*>(.*?)</table>", h, re.S | re.I):
        if not expand_merged:
            rows0 = []
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(1),
                                 re.S | re.I):
                cells0 = [cell_text(x) for x in re.findall(
                    r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)]
                if cells0:
                    rows0.append(cells0)
            if len(rows0) >= 3:
                out.append(rows0)
            continue
        rows: list[list[str]] = []
        pending: dict[int, list] = {}   # 列号 -> [剩余行数, 文本]
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(1), re.S | re.I):
            cells: list[tuple[str, int, int]] = []
            for a, b in re.findall(
                    r"<t[dh]([^>]*)>(.*?)</t[dh]>", tr, re.S | re.I):
                rs_m = re.search(r"rowspan\s*=\s*[\"']?(\d+)", a, re.I)
                cs_m = re.search(r"colspan\s*=\s*[\"']?(\d+)", a, re.I)
                rs = min(max(int(rs_m.group(1)), 1), 100) if rs_m else 1
                cs = min(max(int(cs_m.group(1)), 1), 100) if cs_m else 1
                cells.append((cell_text(b), rs, cs))
            if not cells and not pending:
                continue
            # ★ 行宽 = 本行新单元格数 + 本期要消费的跨行占位列数。
            #   若只取 max(len(cells), max(pending)+1)，跨行列占掉一个槽后
            #   本行的 td 会继续往外溢一格 → 末尾凭空多一列，
            #   计划数列读到电话/年份（曾出现合计 1350302 的荒唐值）。
            width = len(cells) + len(pending)
            if pending:
                width = max(width, max(pending) + 1)
            row: list[str] = []
            ci = k = 0
            while ci < width or k < len(cells):
                if ci in pending:
                    rem, txt = pending[ci]
                    row.append(txt)
                    if rem > 1:
                        pending[ci] = [rem - 1, txt]
                    else:
                        del pending[ci]
                    ci += 1
                    continue
                if k >= len(cells):
                    row.append("")
                    ci += 1
                    continue
                txt, rs, cs = cells[k]
                k += 1
                row.append(txt)
                if rs > 1:
                    pending[ci] = [rs - 1, txt]
                ci += 1
                # ★ colspan 的后续列必须是空串，不能重复文本：
                #   备注行常是 `<td colspan=4>备注：…学费35000元…</td>`，
                #   重复后末列会变成「计划数=35000」这种荒唐读数。
                #   表头也只需第一列带标签，find_header 才不会把同一列名
                #   塞进多个映射槽。
                for _ in range(1, cs):
                    row.append("")
                    ci += 1
            if any(row):
                rows.append(row)
        if len(rows) >= 3:
            out.append(rows)
    return out


def find_header(rows: list[list[str]]) -> tuple[int, dict[int, str]] | None:
    for ri, row in enumerate(rows[:6]):
        mapping = {}
        for ci, cell in enumerate(row):
            for key, pat in HEADER_MAP:
                if key not in mapping.values() and re.search(pat, cell):
                    mapping[ci] = key
                    break
        if "major_name" in mapping.values() and any(
                k in mapping.values() for k in ("plan_count", "tuition", "duration")):
            return ri, mapping
    return _find_header_merged(rows)


def _find_header_merged(rows: list[list[str]]) -> tuple[int, dict[int, str]] | None:
    """合并表头：两行表头共用列（如杭州万向「普高」跨两行，「计划数」在下一行）。

    单行扫描时「计划数」落在第 0 列（所属系的位置），会误判。这里把前两行
    横向拼接成一条「列名链」，逐列串起来再匹配，避免跨行合并导致列号错位。
    返回的表头行号取上表头行，由 parse_rows 用 header_idx 之后的数据行解析。
    """
    for ri in range(min(4, len(rows) - 1)):
        a, b = rows[ri], rows[ri + 1]
        if not a or not b:
            continue
        n = max(len(a), len(b))
        chains = []
        for ci in range(n):
            ca = a[ci] if ci < len(a) else ""
            cb = b[ci] if ci < len(b) else ""
            chains.append(re.sub(r"\s+", "", ca + cb))
        mapping: dict[int, str] = {}
        for ci, chain in enumerate(chains):
            for key, pat in HEADER_MAP:
                if key in mapping.values():
                    continue
                if key == "plan_count" and not re.search(r"计划|人数", chain):
                    continue
                if re.search(pat, chain):
                    mapping[ci] = key
                    break
        if "major_name" in mapping.values() and "plan_count" in mapping.values():
            # 数据行从下表头之后开始
            return ri + 1, mapping
    return None


def parse_rows(rows: list[list[str]], header_idx: int, mapping: dict[int, str]) -> list[dict]:
    items = []
    current_cat = ""
    ncols = max(mapping.keys()) + 1
    for row in rows[header_idx + 1:]:
        if not any(row):
            continue
        # 列数对齐。两种情况方向相反，必须分开处理：
        #  (a) 数据行比表头短：行首省略了类别列（宁大「阳明创新班(理工)」行首
        #      为空且无 td），要左补 None，否则整行左移一位。
        #  (b) 数据行比表头长：表头有 colspan 合并单元格（杭州万向「普高」跨两行、
        #      「所属系」合并），表头行本身单元格更少。此时列号是以表头为基准
        #      数的，必须右补 None 把宽度拉齐，不能左补。
        if len(row) < ncols:
            row = [None] * (ncols - len(row)) + row
        elif len(row) > ncols:
            # 注意：必须先算差值再重新赋值，否则 len(row) 取的是新列表长度，会翻倍
            row = row + [None] * (len(row) - ncols)
        rec = {k: None for k in ("category", "major_name", "plan_count", "duration",
                                 "tuition", "subject_req", "remark")}
        for ci, key in mapping.items():
            if ci < len(row):
                rec[key] = row[ci] or None
        # 类别列省略：沿用上一行的类别（如「阳明创新班(理工)」行首列为空）
        if rec.get("category"):
            current_cat = re.sub(r"^普通类", "", rec["category"]).strip()
        else:
            rec["category"] = current_cat or None
        major = rec.get("major_name")
        if not major or len(major) < 2:
            continue
        if any(k in major for k in ("合计", "小计", "总计")):
            continue
        pc = rec.get("plan_count")
        rec["plan_count"] = int(re.sub(r"\D", "", pc)) if pc and re.search(r"\d", pc) else None
        rec["duration"] = parse_duration(rec.get("duration") or "")
        rec["tuition"] = parse_tuition(rec.get("tuition") or "")
        items.append(rec)
    return items


def g15_ddl() -> str:
    import sys

    sys.path.insert(0, str(ROOT / "etl"))
    from schema_guard import assert_scoped, segment

    sql = segment("G15")
    assert_scoped(sql, {"school_plan_item", "school_plan_source", "v_school_plan"})
    return sql


def ensure_schema(con: sqlite3.Connection) -> None:
    if con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='school_plan_source'").fetchone()[0]:
        return
    con.executescript(g15_ddl())
    con.commit()


def split_sql(sql: str) -> list[str]:
    """按分号切分 SQL，忽略引号内的分号（GROUP_CONCAT 分隔符含 '; '）。"""
    out, buf, quote = [], [], None
    for ch in sql:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif ch == ";":
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out


def rebuild_views(con: sqlite3.Connection) -> None:
    for stmt in split_sql(g15_ddl()):
        if "CREATE VIEW" in stmt.upper():
            con.execute(stmt)
    con.commit()


def parse_rows_by_anchor(rows: list[list[str]], header_idx: int, mapping: dict[int, str],
                         anchor: int, known: set[str] | None = None) -> list[dict]:
    """以专业名列的位置为锚点向右取值，适用于表头有 colspan 合并单元格的表。

    杭州万向型：表头两行「普高 | 单独考试」「计划数|选考科目|计划数|类别」，
    「所属系」跨多行；数据行首列常省略（同一系多专业只写一次），或某个
    「单独考试」格用 colspan 占两列，导致行宽忽长忽短。此时列号会整体漂移。

    做法：不信任固定列号，改为定位「专业名」在行内的实际下标，再从该下标
    向右依次取 [计划数, 选考科目, (计划数), (类别), (小计)]。专业名可以用
    core_school 已收录的专业名做校验——命中即认；否则要求该格非纯数字。
    """
    items = []
    cur_dept = ""
    for row in rows[header_idx + 1:]:
        if not any(row):
            continue
        cells = [c or "" for c in row]
        if not any(c.strip() for c in cells):
            continue
        # 专业名候选：优先命中 core_program 已收录的专业名；否则取最长的中文格。
        # 不能只取最长格——「单独考试」格用 colspan 占两列时该行会少一格，
        # 类别列（「其他类（汽车类）」）反而比专业名更长，会顶掉真正的专业名。
        cand = None
        for ci, c in enumerate(cells):
            t = re.sub(r"\s+", "", c)
            if len(t) < 2:
                continue
            if any(k in t for k in ("小计", "合计", "总计", "学院总计划")):
                continue
            if re.fullmatch(r"[\d.——\-—]+", t):
                continue
            if not re.search(r"[\u4e00-\u9fa5]", t):
                continue
            hit = known is not None and t in known
            if hit:
                cand = (ci, t)
                break
            if cand is None or len(t) > len(cand[1]):
                cand = (ci, t)
        if not cand:
            continue
        ci, major = cand
        # 专业名左侧不该有 4 位以内的纯数字计划数；右侧不该再出现纯数字计划数。
        # 两个条件同时成立才认，用来挡住「其他类（汽车类）」这类被顶到专业名位的类别格。
        left_nums = [t for t in cells[:ci] if re.fullmatch(r"\d{1,4}", re.sub(r"\s+", "", t))]
        right_nums = [t for t in cells[ci + 1:] if re.fullmatch(r"\d{1,4}", re.sub(r"\s+", "", t))]
        if right_nums and not left_nums and (known is None or major not in known):
            continue
        # 专业名列左侧的短中文格是系名（「智能技术系」），用于类别延续
        if ci >= 1:
            left = re.sub(r"\s+", "", cells[0])
            if left and re.search(r"[\u4e00-\u9fa5]", left) and len(left) <= 12 \
                    and not re.fullmatch(r"[\d.——]+", left):
                cur_dept = left
        # 向右取值
        tail = [re.sub(r"\s+", "", c) for c in cells[ci + 1:]]
        nums = [t for t in tail if re.fullmatch(r"\d{1,4}", t)]
        subj = next((t for t in tail if t in ("不限", "物理", "化学", "历史", "政治",
                                              "地理", "生物", "技术") or "选考" in t), None)
        cats = [t for t in tail if re.search(r"[\u4e00-\u9fa5]", t)
                and t not in ("不限",) and "选考" not in t]
        plan = int(nums[0]) if nums else None
        # 残留的类别标签行（「工艺美术类」「财会类」）：colspan 吞掉计划数格后
        # 只剩一个类别词，既无计划数也无选考科目，必须丢弃，否则会占用志愿位。
        if plan is None and subj is None and re.search(r"类$", major):
            continue
        items.append({
            "category": cur_dept or None,
            "major_name": major,
            "plan_count": plan,
            "duration": None,
            "tuition": None,
            "subject_req": subj,
            "remark": cats[0] if cats else None,
        })
    return items


def _load_known_majors(con: sqlite3.Connection, school_id: str) -> set[str]:
    """该院校 core_program 已收录的专业名，用于校正 OCR/表格截断的专业名。"""
    out = set()
    try:
        for r in con.execute(
                "SELECT enroll_name, base_name FROM core_program WHERE school_id=?", (school_id,)):
            for v in r:
                if v:
                    out.add(v)
    except sqlite3.Error:
        pass
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--delay", type=float, default=0.2)
    args = ap.parse_args()

    sources = json.loads(SRC.read_text(encoding="utf-8"))
    sources = [x for x in sources if x.get("status") in ("found", "found_in_detail") and x.get("plan_url")]
    if args.limit:
        sources = sources[: args.limit]
    HTML.mkdir(parents=True, exist_ok=True)

    con = sqlite3.connect(DB)
    if args.apply:
        ensure_schema(con)

    stat = {"ok": 0, "no_table": 0, "failed": 0, "items": 0}
    for i, s in enumerate(sources, 1):
        fp = HTML / f"{s['school_id']}.html"
        try:
            h = fp.read_text(encoding="utf-8", errors="ignore") if fp.exists() else fetch(s["plan_url"])
            if not fp.exists():
                fp.write_text(h, encoding="utf-8")
                time.sleep(args.delay)
            tables = parse_tables(h)
            best = None
            for t in tables:
                hd = find_header(t)
                if hd:
                    best = (t, hd)
                    break
            if not best:
                stat["no_table"] += 1
                status, items, header = "no_plan_table", [], None
            else:
                rows, (hi, mp) = best
                items = parse_rows(rows, hi, mp)
                # 通用解析在「表头 colspan 合并 + 行内 colspan 省略」的表上会错位
                # （杭州万向型）。用锚点法复核：若两者条数差异大或通用解析结果
                # 里出现纯类别词，则改用锚点法。
                anchor_ci = mp.get("major_name")
                if anchor_ci is not None:
                    known = _load_known_majors(con, s["school_id"])
                    alt = parse_rows_by_anchor(rows, hi, mp, anchor_ci, known or None)
                    bad = sum(1 for x in items if re.search(r"类$", x["major_name"] or "")
                              and not x["plan_count"])
                    if alt and (bad or len(alt) != len(items)):
                        items = alt
                header = "|".join(rows[hi])
                stat["ok"] += 1
                stat["items"] += len(items)
                status = "ok"

            if args.apply:
                con.execute(
                    """INSERT INTO school_plan_source
                       (school_id,school_name,year,source_url,site_url,local_path,header,item_count,parse_status,fetched_at)
                       VALUES (?,?,?,?,?,?,?,?,?,datetime('now'))
                       ON CONFLICT(school_id,year,source_url) DO UPDATE SET
                         header=excluded.header,item_count=excluded.item_count,
                         parse_status=excluded.parse_status,fetched_at=datetime('now')""",
                    (s["school_id"], s["school_name"], 2026, s["plan_url"], s.get("site_url"),
                     str(fp.relative_to(ROOT)), header, len(items), status))
                sid = con.execute(
                    "SELECT source_id FROM school_plan_source WHERE school_id=? AND year=2026 AND source_url=?",
                    (s["school_id"], s["plan_url"])).fetchone()[0]
                con.execute("DELETE FROM school_plan_item WHERE source_id=?", (sid,))
                con.executemany(
                    """INSERT INTO school_plan_item
                       (source_id,year,school_id,category,major_name,plan_count,duration,tuition,subject_req,remark)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    [(sid, 2026, s["school_id"], x["category"], x["major_name"], x["plan_count"],
                      x["duration"], x["tuition"], x["subject_req"], x["remark"]) for x in items])
                if i % 10 == 0:
                    con.commit()
            if status == "ok" and i <= 5:
                print(f"  {s['school_name']}: {len(items)} 行, 表头 {header[:70]}")
        except Exception as e:
            stat["failed"] += 1
            print(f"[{i}/{len(sources)}] FAIL {s['school_name']}: {str(e)[:70]}", flush=True)

    if args.apply:
        con.commit()
        con.execute("DROP VIEW IF EXISTS v_school_plan")
        rebuild_views(con)
    con.close()
    print("STAT", stat, "APPLY" if args.apply else "DRY-RUN")


if __name__ == "__main__":
    main()
