"""把已回采的校方官方报告，替换掉对应的 huaue 专业级指标行（不删行）。

背景
----
P0 回采了 6 份校方原件（温大/计量/树人/农林/水电×2）。索引层已官方化，
但 `ref_major_employment.source_url` 仍挂 huaue，审计继续报错。
本工具把「从校方原件重新抽出的指标」写进同一张表，并把**能一一对应**的
旧 huaue 行标记为 `[SUPERSEDED]`，不删行、不改原 URL，可回滚。

铁律
----
1. **只替换能对上的行**：key = (学校, 专业名, 指标, 层次, 届别)。
   对不上的旧行保持原样（继续被审计报出），绝不为了好看而批量洗白。
2. **不删行**：旧行 confidence→low + note 打标记；行数只增不减。
3. **不重复导入**：已存在同 key + 同 source_url + 同 source_line 的官方行
   则跳过，重复执行结果不变。
4. **同表冗余先去重**：新候选里同 key 多行时保留样本量最大的一条，
   与 `employment_major_dedup.py` 同口径，避免把刚清理掉的噪音带回来。
5. 默认 dry-run；`--apply` 才写库，写前由调用方先做 db_snapshot。

用法
----
    python tools/employment_major_official_replace.py            # dry-run
    python tools/employment_major_official_replace.py --apply
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gaokao.db"
CAND = ROOT / "data" / "major_employment_candidates.json"
sys.path.insert(0, str(ROOT / "tools"))

from employment_major_dedup import headcount  # noqa: E402

MARK = "[SUPERSEDED]"
OFFICIAL_MARK = "[OFFICIAL_RECOVERED]"

# ★ 校名改名：报告原文的校名与 core_school 现行校名不一致时，必须并到同一
#   school_id，否则官方行永远「对不上」库里那批 huaue 行，审计继续报错。
#   宁波职业技术学院 2024 年升格为「宁波职业技术大学」（S4133010863），
#   2023/2024 两届报告标题仍是旧名；温州职业技术学院同理（S4133010864）。
#   这不是「猜」，是教育部批复的校名变更，`merged_into` 同源。
SCHOOL_ALIAS = {
    "宁波职业技术学院": "宁波职业技术大学",
    "温州职业技术学院": "温州职业技术大学",
    "湖州师范学院": "湖州师范大学",
    "嘉兴学院": "嘉兴大学",
}


def key_of(sid, major, metric, level, year):
    return (sid, major, metric, level or "全体", year)


def canon_school(name: str | None) -> str:
    """把报告里的旧校名映射到 core_school 现行校名。

    以 `core_school.merged_into` 为准（现库即权威），映射表只是同一事实的
    显式副本，供无 DB 连接的单元测试使用。
    """
    return SCHOOL_ALIAS.get(name or "", name or "")


def _counts_unreliable(header: str) -> bool:
    """表头只有一个「人数」列时，那一列是毕业人数，不能当落实人数用。

    嘉兴南湖 2023 表1-1「院系 / 专业 / 毕业人数 / 各专业比例」就是这种表：
    抽取器把 `151` 读成 employed_count、把占比读成率，
    于是「落实人数 > 毕业人数」遍地都是。
    """
    h = re.sub(r"\s+", "", header or "")
    if "就业人数" in h or "落实人数" in h or "就业毕业生" in h:
        return False
    return "毕业人数" in h or "毕业生人数" in h


def quarantine_stale(con, names, canon_of_id, id_to_name, cand_rows,
                     apply: bool) -> int:
    """隔离「值已不被当前候选支持」的官方回采行。

    场景：抽取口径修正后（例如识别出「毕业去向分布」是 6 列构成表、
    首个百分比不是落实率），同一 (校,专业,指标,层次,届) 的正确值变了。
    旧行不会被新行覆盖（键相同、值不同 → 唯一键不同 → 两行并存），
    留在表里就是**错值**。

    处置原则同全库：不删行，`confidence→low` + `[QUARANTINED]` 前缀，
    行数不变、可回滚；审计与视图都不再把它当存活数据。

    ★ 匹配键一律用 canonical school_id，不做 sid→名→sid 的往返：
      「杭州职业技术学院」与「杭州职业技术大学」是两个 core_school.name，
      往返会把候选行和库内行错配成两个键，误判成「值已失效」。
    """
    vals: dict[tuple, set[float]] = defaultdict(set)
    for r in cand_rows:
        sid = names.get(canon_school(r.get("school")))
        if not sid:
            continue
        vals[(sid, r["major"], r["metric"],
              r.get("level_scope") or "全体", r.get("grad_year"))].add(
            round(float(r["value"]), 4))
    stale = []
    dupes: list[tuple[sqlite3.Row, str]] = []
    first_seen: dict[tuple, int] = {}
    for r in con.execute(
            """SELECT * FROM ref_major_employment
                WHERE note LIKE '%[OFFICIAL_RECOVERED]%'
                ORDER BY id"""):
        note = r["note"] or ""
        live = "[QUARANTINED]" not in note and MARK not in note
        # 库内行可能挂在别名 ID 上（SX00027 之类），先归并到 canonical。
        sid = canon_of_id.get(r["school_id"], r["school_id"])
        k = (sid, r["major_name"], r["metric_code"],
             r["level_scope"], r["grad_year"])
        if round(float(r["value_num"]), 4) not in vals.get(k, set()):
            stale.append(r)
            continue
        # ★ 同一指标同值存活两份：换源后 source_url 变了，表上唯一键
        #   （…, value_num, source_url）就认不出它们是同一条数据，
        #   旧 URL 那行既不在 matched 里、也不在 stale 里，于是两行并存。
        #   保留 id 最小的一行，其余按「重复回采」隔离。
        if not live:
            continue
        vk = (r["school_id"], r["major_name"], r["metric_code"],
              r["level_scope"], r["grad_year"], r["value_num"])
        if vk in first_seen:
            dupes.append((r, f"与 id={first_seen[vk]} 同指标同值重复回采"
                             f"（换源后旧 URL 行未参与覆盖）"))
        else:
            first_seen[vk] = r["id"]
    print(f"值已不被候选支持的官方行 {len(stale)} 行；"
          f"重复回采 {len(dupes)} 行")
    for r in stale[:10]:
        print(f"   {id_to_name.get(r['school_id'])} {r['major_name'][:16]} "
              f"{r['metric_code']}={r['value_num']} ({r['grad_year']})")
    if len(stale) > 10:
        print(f"   … 另有 {len(stale)-10} 行")
    for r, why in dupes[:5]:
        print(f"   DUP {id_to_name.get(r['school_id'])} {r['major_name'][:16]} "
              f"{r['metric_code']}={r['value_num']} id={r['id']} | {why}")
    if len(dupes) > 5:
        print(f"   … 另有 {len(dupes)-5} 行重复")
    if not apply:
        print("\n[DRY-RUN] 未写库。加 --apply 执行。")
        con.close()
        return 0
    for r in stale:
        note = (f"[QUARANTINED] 原confidence={r['confidence']}；"
                f"抽取口径修正后该值不再被报告支持（疑「毕业去向分布」"
                f"构成表被误读为落实率）；原值={r['value_num']}；"
                f"{r['note'] or ''}")
        con.execute(
            "UPDATE ref_major_employment SET confidence='low', note=? WHERE id=?",
            (note, r["id"]))
    for r, why in dupes:
        note = (f"[QUARANTINED] 原confidence={r['confidence']}；{why}；"
                f"原URL={r['source_url']}；{r['note'] or ''}")
        con.execute(
            "UPDATE ref_major_employment SET confidence='low', note=? WHERE id=?",
            (note, r["id"]))
    con.commit()
    print(f"已隔离 {len(stale)} 行（失效值）+ {len(dupes)} 行（重复回采），"
          f"行数不变、可回滚")
    con.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--school", default="",
                    help="只处理指定学校（逗号分隔）；默认处理所有已落地的官方行")
    ap.add_argument("--quarantine-stale", action="store_true",
                    help="隔离「值已不被当前候选支持」的官方行（抽取口径修正后的残留）")
    ap.add_argument("--include-graduate", action="store_true",
                    help="也导入「研究生」层（默认排除，与 BB81 增量导入同口径）")
    args = ap.parse_args()

    rows = json.loads(CAND.read_text(encoding="utf-8"))
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    # ★ 校名 → canonical school_id。`core_school.merged_into` 是权威：
    #   更名/升格的旧记录（SX00027 杭州职业技术学院 → S4133012872
    #   杭州职业技术大学、SX00020 绍兴文理学院 → S4133010349 绍兴大学）
    #   必须落到现行院校，否则专业级行永远 join 不上 core_program，
    #   在家长端表现为「该校就业数据一片空白」。
    school_rows = con.execute(
        "SELECT school_id, name, merged_into FROM core_school").fetchall()
    names = {r["name"]: (r["merged_into"] or r["school_id"])
             for r in school_rows}
    # school_id → canonical school_id（多跳解析到终点）。
    canon_of_id: dict[str, str] = {}
    for r in school_rows:
        sid, seen = r["school_id"], set()
        while sid not in seen:
            seen.add(sid)
            nxt = next((x["merged_into"] for x in school_rows
                        if x["school_id"] == sid), None)
            if not nxt:
                break
            sid = nxt
        canon_of_id[r["school_id"]] = sid
    id_to_name = {r["school_id"]: r["name"] for r in school_rows}
    unit = {r["metric_code"]: r["unit_canonical"]
            for r in con.execute(
                "SELECT metric_code, unit_canonical FROM ref_employment_indicator")}

    if args.quarantine_stale:
        return quarantine_stale(con, names, canon_of_id, id_to_name,
                                rows, args.apply)

    # ★ 不再写死校名清单：凡是已从校方官方报告抽出的候选都应落库。
    # 写死清单会让「后来才回采成功的学校」永远进不来（浙江工商大学 2024、
    # 嘉兴南湖学院 2025 就是这样被漏掉的）。
    only = {s.strip() for s in args.school.split(",") if s.strip()}
    fresh = [r for r in rows
             if r.get("source_type") in ("official_school", "official_edu")
             and (not only or canon_school(r.get("school")) in only
                  or r.get("school") in only)]
    n_grad = 0
    if not args.include_graduate:
        # ★ 与 BB81 同口径：默认排除研究生层。
        #   硕士专业名常与在浙本科招生专业同名且共用 major_id，
        #   混进来会把硕士就业画像挂到本科志愿上。
        n_grad = sum(1 for r in fresh if r.get("level_scope") == "研究生")
        fresh = [r for r in fresh if r.get("level_scope") != "研究生"]
        print(f"研究生层 {n_grad} 行已排除（--include-graduate 可导入）")
    print(f"候选：官方行 {len(fresh)}（候选总 {len(rows)}，"
          f"涉及学校 {len({r.get('school') for r in fresh})}）")

    # 同表冗余：同 caption 内保留样本量最大者；不同 caption（本科/研究生）
    # 是合法的不同切片，不能合并。
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in fresh:
        sid = names.get(canon_school(r["school"]))
        if not sid:
            continue
        groups[(sid, r["major"], r["metric"], r.get("level_scope") or "全体",
                r.get("caption"), r.get("grad_year"))].append(r)
    chosen: list[dict] = []
    dropped = 0
    for g in groups.values():
        g.sort(key=lambda r: (headcount(r.get("line") or "", r.get("major")),
                              -(r.get("value") or 0)))
        chosen.append(g[-1])
        dropped += len(g) - 1
    print(f"同表冗余丢弃 {dropped} 行；待插入 {len(chosen)} 行")

    # ★ 表上有 UNIQUE(school_id, major_name, metric_code, level_scope,
    #   grad_year, value_num, source_url) —— 不含 source_line。
    # 同一份表里同一个值出现两次（合并单元格/跨页续表）会撞唯一键，
    # 那不是「两条数据」而是「同一条被 PDF 抽取了两次」，按唯一键再收一次。
    seen_uniq: dict[tuple, dict] = {}
    for r in chosen:
        k = (names.get(canon_school(r["school"])), r["major"], r["metric"],
             r.get("level_scope") or "全体", r.get("grad_year"),
             r.get("value"), r.get("source_url"))
        prev = seen_uniq.get(k)
        if prev is None or headcount(r.get("line") or "", r.get("major")) > headcount(
                prev.get("line") or "", prev.get("major")):
            seen_uniq[k] = r
    uniq_dropped = len(chosen) - len(seen_uniq)
    chosen = list(seen_uniq.values())
    print(f"唯一键重复丢弃 {uniq_dropped} 行；实际待插入 {len(chosen)} 行")

    # 已存在的官方行（幂等）—— 必须用表上真实唯一键判断，不能用 source_line：
    # 同一行数据重新抽取时 source_line 可能差一个空格，但唯一键相同，
    # 用 source_line 判断会误判成「新行」然后撞唯一约束。
    # ★ 库内行的 school_id 一律归并到 canonical，别名 ID 上的历史行
    #   否则会被当成「另一个学校的新行」重复插入。
    exist = set()
    for r in con.execute("""SELECT school_id, major_name, metric_code, level_scope,
                                   grad_year, value_num, source_url
                              FROM ref_major_employment"""):
        exist.add((canon_of_id.get(r["school_id"], r["school_id"]),
                   r["major_name"], r["metric_code"],
                   r["level_scope"], r["grad_year"], r["value_num"],
                   r["source_url"]))
    todo = [r for r in chosen if not (
        names[canon_school(r["school"])], r["major"], r["metric"],
        r.get("level_scope") or "全体", r.get("grad_year"),
        r.get("value"), r.get("source_url")) in exist]
    print(f"尚未落库 {len(todo)} 行（已落库跳过 {len(chosen)-len(todo)}）")

    # 旧行：仍存活 + 来源是 huaue；按 key 索引
    old_by_key: dict[tuple, list[sqlite3.Row]] = defaultdict(list)
    for r in con.execute("""SELECT * FROM ref_major_employment
                             WHERE source_url LIKE '%huaue%'"""):
        note = r["note"] or ""
        if MARK in note or "[QUARANTINED]" in note:
            continue
        old_by_key[key_of(canon_of_id.get(r["school_id"], r["school_id"]),
                          r["major_name"], r["metric_code"],
                          r["level_scope"], r["grad_year"])].append(r)

    # ★ 已在库的官方行也要参与「能否对上」的判断。
    #   只看 todo 是错的：第二次运行时 todo 为空，可覆盖的旧行就再也认不出来。
    official_id_by_key: dict[tuple, list[int]] = defaultdict(list)
    for r in con.execute(
            """SELECT id, school_id, major_name, metric_code, level_scope, grad_year
                 FROM ref_major_employment
                WHERE note LIKE '%[OFFICIAL_RECOVERED]%'"""):
        official_id_by_key[key_of(canon_of_id.get(r["school_id"], r["school_id"]),
                                  r["major_name"], r["metric_code"],
                                  r["level_scope"], r["grad_year"])].append(r["id"])

    new_keys = set(official_id_by_key) | {
        key_of(names[canon_school(r["school"])], r["major"], r["metric"],
               r.get("level_scope") or "全体", r.get("grad_year"))
        for r in todo}
    # (旧行, 目标 key) —— 目标 key 一起带着走，覆盖说明里的「由 id=N 覆盖」
    # 才能指向真正覆盖它的那一行。
    matched: list[tuple[sqlite3.Row, tuple]] = [
        (r, k) for k in new_keys for r in old_by_key.get(k, [])]
    unmatched_old = sum(1 for v in old_by_key.values() for r in v
                        if r["id"] not in {x["id"] for x, _ in matched})
    print(f"可被官方行覆盖的 huaue 行 {len(matched)}；"
          f"无对应官方行、保持原样 {unmatched_old}")

    by_school = Counter(names[canon_school(r["school"])] for r in todo)
    for name, sid in names.items():
        if sid in by_school:
            print(f"  {name}: 新增 {by_school[sid]} 行")

    # ★ 只报「毕业人数」的表（院系专业分布表）不能挂人数：
    #   嘉兴南湖 2023 表1-1「院系/专业/毕业人数/各专业比例」被当成率表抽取，
    #   nums[0]=毕业人数 被写进 employed_count，于是每行都「落实人数 > 毕业人数」。
    #   判据：表头只有一个数字列 + 一个百分比列，且该百分比是「占比」不是「率」。
    #   这类行仍可保留率值（口径要人工确认），但绝不能带人数。
    drop_counts = [r for r in todo
                   if _counts_unreliable(r.get("header") or "")]
    if drop_counts:
        for r in drop_counts:
            r.pop("grad_count", None)
            r.pop("employed_count", None)
        print(f"表头只有一个「人数」列（实为毕业人数/占比表）→ 丢弃人数 {len(drop_counts)} 行")

    if not args.apply:
        print("\n[DRY-RUN] 未写库。加 --apply 执行。")
        con.close()
        return 0

    stamp = time.strftime("%Y%m%d_%H%M")
    # 备份表内当前状态（不是整库快照，整库请用 tools/db_snapshot.py）
    backup = ROOT / "data" / f"ref_major_employment.bak_{stamp}.json"
    backup.write_text(json.dumps(
        [dict(r) for r in con.execute("SELECT * FROM ref_major_employment")],
        ensure_ascii=False), encoding="utf-8")
    print(f"表备份 → {backup.name}")

    # 先装入库中已有的官方行 id，再叠加本次新插入的
    new_id_by_key: dict[tuple, list[int]] = defaultdict(list, 
                        {k: list(v) for k, v in official_id_by_key.items()})
    for r in todo:
        sid = names[canon_school(r["school"])]
        cur = con.execute(
            """INSERT INTO ref_major_employment
               (school_id,major_id,major_name,metric_code,value_num,unit,
                level_scope,grad_count,employed_count,college,grad_year,
                source_type,source_title,source_url,source_caption,
                source_line,confidence,note)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, r.get("major_id") or None, r["major"], r["metric"],
             r["value"], unit.get(r["metric"], "%"),
             r.get("level_scope") or "全体", r.get("grad_count"),
             r.get("employed_count"), r.get("college") or None,
             r.get("grad_year"), r["source_type"], r.get("source_title"),
             r.get("source_url"), r.get("caption"), r.get("line"),
             "high", f"{OFFICIAL_MARK} 校方官方报告回采；"
                     f"host={re.match(r'https?://([^/]+)', r.get('source_url') or '').group(1) if re.match(r'https?://([^/]+)', r.get('source_url') or '') else '未知'}"))
        new_id_by_key[key_of(sid, r["major"], r["metric"],
                             r.get("level_scope") or "全体",
                             r.get("grad_year"))].append(cur.lastrowid)

    n_sup = 0
    for r, k in matched:
        ids = ",".join(str(i) for i in new_id_by_key.get(k, [])[:3])
        note = (f"{MARK} 校方官方报告已回采，由 id={ids or '新行'} 覆盖；"
                f"原confidence={r['confidence']}；原URL={r['source_url']}；"
                f"{r['note'] or ''}")
        con.execute("UPDATE ref_major_employment SET confidence='low', note=? WHERE id=?",
                    (note, r["id"]))
        n_sup += 1
    con.commit()
    print(f"写入：新增 {len(todo)} 行；覆盖旧 huaue 行 {n_sup} 行；"
          f"表内总行数 {con.execute('SELECT COUNT(*) FROM ref_major_employment').fetchone()[0]}")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
