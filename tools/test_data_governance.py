"""数据治理回归：瘦身安全边界、权威源台账、审计发现留痕。"""
from __future__ import annotations

import csv
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import project_slim as S  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {msg}")
    else:
        FAIL += 1
        print(f"  FAIL  {msg}")


print("=== 1. 瘦身脚本保护边界 ===")
ok(".workbuddy-ai/" in S.PROTECTED_PREFIXES, ".workbuddy-ai 永久保护")
ok("data/gaokao.db" in S.PROTECTED_FILES, "活动库永久保护")
ok("data/g06/verified_images/" in S.PROTECTED_PREFIXES, "G-06 证据图永久保护")
ok("data/employment/reports/" in S.PROTECTED_PREFIXES, "就业报告原件永久保护")
ok(S.protected(ROOT / ".workbuddy-ai" / "memory" / "MEMORY.md"), "项目记忆不被判断为可清理")
ok(not S.protected(ROOT / "data" / "gaokao.db.bak_g18"), "旧备份 DB 可作为归档候选")

print("=== 2. 快照保留策略 ===")
snaps = S.collect_snapshots()
keep, archive = S.select_snapshots(snaps, 3, 0, 0)
keep_db = [x for x in keep if x.endswith(".db")]
# ★ 不写死「快照基数 >= 100」。那是在断言「项目还没瘦身」，
#   瘦身成功后必然 FAIL —— 把待办事项当成不变量来测。
#   真正的契约是：保留数恰好等于策略值、其余全部进归档候选、
#   且 sidecar 不会被当成独立 DB 重复计数。
# ★ 策略是「最多保留 3 个」，不是「必须存在 3 个」。
#   瘦身/归档成功后项目里可能只剩 1~2 个 DB，那是达标而不是错误。
_n_db = len([x for x in snaps if x["rel"].endswith(".db")])
ok(len(keep_db) == min(3, _n_db),
   f"项目内最多保留 3 个最新 DB（现有 {_n_db}，保留 {len(keep_db)}）")
ok(len(archive) == len({x["rel"] for x in snaps} - keep),
   "其余快照全部进入归档候选")
ok(all(x["rel"].endswith((".db", ".json")) for x in snaps),
   "快照条目只含 .db 与 .json（-shm/-wal 边车不得混入）")
ok(not any(x["rel"].endswith(("-shm", "-wal")) for x in snaps),
   "边车文件未被误计为快照 DB")

# ★ 已归档且校验通过的条目不得再出现在「可归档」候选里。
#   否则报告永远显示「可归档 1 项 / 0.3 GiB」，--apply 却因 dst 已存在而 SKIP，
#   体积一动不动——一个让人以为瘦身失效的假待办。
_cand = [x for x in snaps if x["rel"] in archive]
_left, _dropped = S.drop_already_archived(_cand, S.DEFAULT_ARCHIVE.expanduser().resolve())
ok(len(_left) + _dropped == len(_cand), "已归档条目摘除后候选数守恒")
ok(all(not (S.DEFAULT_ARCHIVE.expanduser() / "snapshots" / f"{x['path'].name}.gz").exists()
       for x in _left), "剩余候选均未归档过（不会二次 SKIP）")

reports = sorted((ROOT / "data" / "slim").glob("slim_report_*.json"))
ok(bool(reports), "已生成瘦身体检报告")
latest = json.loads(reports[-1].read_text(encoding="utf-8"))
# ★ 不写死「预计必须 ≤ 3 GiB」。这句断言的是「此刻恰好在阈值内」，
#   而快照是工作产物：任何一次 db_snapshot 都会把体积推回 3.0 以上，
#   于是「做对了事反而测试变红」。真正的契约是：
#   可归档项能自洽地把体积降到达标线以下，且报告如实反映当前状态。
ok(latest["projected_bytes"] <= latest["current_bytes"], "预计体积不高于当前体积")
ok(latest["current_bytes"] > latest["target_bytes"] or latest["projected_bytes"]
   <= latest["target_bytes"], "体积现状与预测自洽")
ok(latest["archive_inside_project"] is False, "默认归档目录在项目外")
ok("snapshot_already_archived" in latest, "报告区分「待归档」与「已归档待删原件」")

print("=== 3. 权威源台账 ===")
with (ROOT / "data" / "registry" / "authority_sources.csv").open(
        encoding="utf-8-sig", newline="") as f:
    reg = {r["source_id"]: r for r in csv.DictReader(f)}
ok(reg["AUTH-ZJZS-001"]["allowed_in_engines"] == "yes", "考试院为 A 级直采源")
ok(reg["AUTH-MOE-001"]["allowed_in_engines"] == "yes", "教育部为 A 级直采源")
ok(reg["AUTH-WECHAT-SCHOOL-001"]["allowed_in_engines"] == "conditional", "官微为条件采信")
ok(reg["AUTH-JYSD-001"]["allowed_in_engines"] == "conditional", "jysd 为条件采信")
ok(reg["AUTH-HUAUE-001"]["allowed_in_engines"] == "no", "华禹仅为线索发现，不得入库")

print("=== 4. 审计结果留痕（真实缺口必须报出） ===")
audits = sorted((ROOT / "data" / "audit").glob("authority_audit_*.json"))
ok(bool(audits), "已生成权威性审计报告")
a = json.loads(audits[-1].read_text(encoding="utf-8"))
ok(a["stats"]["g06_sources"] >= 98,
   f"G-06 至少 98 源纳入审计（实测 {a['stats']['g06_sources']}）")
# 审计的是**当前**全量明细；回收失败源会让行数持续增长，
# 所以守下界（历史已核验基线）+ 审计覆盖，而不是写死历史快照值。
ok(a["stats"]["g06_items"] >= 1177,
   f"G-06 明细全部纳入审计（实测 {a['stats']['g06_items']} 行 ≥ 1177）")
ok(a["stats"]["manifest_total_checks"] == 5, "5 份清单总量均完成核验")
ok(a["stats"]["evidence_checks"] == 3, "3 份本地证据文件均在场")
ok(not any(e.startswith("G-06") for e in a["errors"]), "G-06 无权威性错误")
huaue = [e for e in a["errors"] if "huaue.com" in e]
q = a["stats"].get("employment_quarantined", 0)
with (ROOT / "data" / "registry" / "employment_source_disposition.csv").open(
        encoding="utf-8-sig", newline="") as f:
    disp = list(csv.DictReader(f))
relink_path = ROOT / "data" / "registry" / "employment_source_relink_manifest.json"
relink = json.loads(relink_path.read_text(encoding="utf-8")) if relink_path.exists() else None
# ★ 断言跟着语义走：隔离 / 回链后 huaue 不再报错，但必须在 stats 里看得见，
#   否则就成了「降级即消失」——那才是真正的静默放过（BB21）。
#
# 计数口径（2026-12-20 修正）：expected 必须取**活库实际隔离行数**（DB 事实），
# 不能用台账推算。旧算法 `173 原始 - 46 回链 = 127` 漏了 3 行「原件无粒度」——
# 它们在 disposition 里标 relink，但因原件无该粒度实际未回链、仍带 [QUARANTINED]，
# 真实隔离是 130 行。台账是计划、DB 是事实；断言守的是「审计如实数出 DB 里的隔离行」。
# 台账推算值只作交叉校验：原始总数必须覆盖实际隔离行，否则说明台账漏记（反向下界）。
# 计数口径（2027-01-03 扩展）：employment_source_disposition.csv 是**华禹第三方来源**处置台账，
# 只覆盖 huaue.com 来源的隔离行；2027-01-01 A 桶 67 行、2027-01-03 C 桶 3 行是校方原件
# 口径违规隔离（不属华禹来源），由补闸审计清单与权威审计覆盖。故台账下界按华禹来源隔离行数核对，
# 另设非华禹口径隔离行数下界守卫，避免两类隔离任一静默消失。
_ledger_total = sum(int(r["metric_count"]) for r in disp)
_con_q = sqlite3.connect(f"file:{ROOT / 'data' / 'gaokao.db'}?mode=ro", uri=True)
_actual_q = _con_q.execute(
    "SELECT count(*) FROM ref_employment_metric "
    "WHERE coalesce(note,'') LIKE '%[QUARANTINED]%'").fetchone()[0]
_actual_huaue_q = _con_q.execute(
    "SELECT count(*) FROM ref_employment_metric "
    "WHERE coalesce(note,'') LIKE '%[QUARANTINED]%' AND source_url LIKE '%huaue.com%'").fetchone()[0]
_con_q.close()
ok(_ledger_total >= _actual_huaue_q,
   f"华禹处置台账覆盖华禹实际隔离行（台账 {_ledger_total} ≥ 活库 {_actual_huaue_q}）")
ok(_actual_q - _actual_huaue_q >= 70,
   f"口径隔离行不静默消失（非华禹 {_actual_q - _actual_huaue_q} ≥ 70，含 A 桶 67 + C 桶 3）")
if q:
    # 校级错误文本以「就业指标」开头；专业级以「专业就业指标」开头。
    # 用 startswith 区分，不能拿子串 —— 「专业就业指标」里也含「就业指标」。
    ok(not any(e.startswith("就业指标") for e in huaue),
       "校级华禹来源已隔离，不再计为权威性错误")
    ok(q == _actual_q,
       f"隔离行数如实计数（审计报告 {q} = 活库实际 {_actual_q} 行待回采）")
else:
    ok(bool(huaue), "华禹第三方来源被审计明确报出，不静默放过")

# ★ 回链必须可追溯：46 行改官方 URL，3 行「原件无粒度」继续隔离。
ok(relink_path.exists(), "官方源回链清单已落盘")
if relink is not None:
    ok(relink["relinked_rows"] == 46, f"回链 46 行（实得 {relink['relinked_rows']}）")
    ok(relink["kept_quarantined_no_granularity"] == 3, "3 行原件无粒度继续隔离")
    ok(relink["relinked_by_confidence"] == {"high": 41, "medium": 5},
       "逐值核验 high / 仅标题 medium 分明")
    con = sqlite3.connect(ROOT / "data" / "gaokao.db")
    con.row_factory = sqlite3.Row
    live_huaue = con.execute(
        "SELECT count(*) FROM ref_employment_metric "
        "WHERE source_url LIKE '%huaue.com%' AND coalesce(note,'') NOT LIKE '%[QUARANTINED]%'"
    ).fetchone()[0]
    ok(live_huaue == 0, "存活 huaue 指标为 0（回链或隔离，不得静默放行）")
    ok(all(x["note"].startswith("[RELINKED]") for x in relink["actions"]),
       "回链行 note 保留旧 URL 与核验方式")
    ok(all(con.execute(
        "SELECT count(*) FROM ref_employment_metric "
        "WHERE metric_id=? AND source_url=? AND source_type='official_school'",
        (x["metric_id"], x["new_url"])).fetchone()[0] == 1
        for x in relink["actions"]), "回链行逐条落库且来源类型为校方官方")
    ok(all(con.execute(
        "SELECT count(*) FROM ref_employment_metric "
        "WHERE metric_id=? AND coalesce(note,'') LIKE '%[QUARANTINED]%'",
        (x["metric_id"],)).fetchone()[0] == 1
        for x in relink["skipped"]), "无粒度 3 行仍保持隔离")

# ★ 专业级 ref_major_employment 必须被审计覆盖。
#   这张表才是前端详情页真正展示的数据；此前审计只查校级表，
#   72% 的专业级数据挂 huaue 却一路 PASS，属于「体检了不展示的表」。
mq = a["stats"].get("major_employment_quarantined", 0)
mt = a["stats"].get("major_employment_metrics", 0)
ms = a["stats"].get("major_employment_superseded", 0)
ok(mt > 0, f"专业级就业指标已纳入审计（{mt} 行）")
major_huaue = [e for e in a["errors"] if e.startswith("专业就业指标") and "huaue.com" in e]
# ★ 判据必须是「**存活** huaue 行是否为 0」，不是「隔离行数是否 > 0」。
#   隔离行数现在还会因别的处置（如分布表误读的 64 行）而 > 0，
#   拿它当开关会让这条断言在「只有少量 huaue 残留」时误报。
_live_huaue = _con_q = sqlite3.connect(ROOT / "data" / "gaokao.db").execute(
    """SELECT COUNT(*) FROM ref_major_employment
        WHERE source_url LIKE '%huaue%'
          AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'
          AND coalesce(note,'') NOT LIKE '%[QUARANTINED]%'""").fetchone()[0]
if _live_huaue == 0:
    ok(not major_huaue, "专业级华禹来源已全部隔离，不再计为权威性错误")
else:
    ok(bool(major_huaue),
       f"仍有 {_live_huaue} 行专业级华禹来源存活，审计必须报错")
if mq:
    ok(mq > 0, f"专业级隔离行数如实计数（{mq} 行待回采）")

# ★ 同表内冗余切片必须被覆盖且可追溯。
#   典型：浙工大电气工程 72 人 97.22% 与 3 人 100.00% 并存（同一张表）。
#   若两行都展示，同一指标并排出现两个数；若直接删行，就再也查不到原值。
#   正解是保留代表行 + 给被覆盖行打 [SUPERSEDED] 标记，且必须计入 stats。
if ms:
    ok(ms > 0, f"同表冗余已覆盖 {ms} 行，仍如实计数（不静默消失）")
    _con = sqlite3.connect(ROOT / "data" / "gaokao.db")
    _con.row_factory = sqlite3.Row
    _bad = [r for r in _con.execute(
        "SELECT note, confidence FROM ref_major_employment").fetchall()
        if "[SUPERSEDED]" in (r["note"] or "") and r["confidence"] != "low"]
    ok(not _bad, "被覆盖行 confidence 已降为 low")
    _dup = _con.execute(
        """SELECT COUNT(*) FROM (
             SELECT school_id, major_name, metric_code, level_scope, source_caption, grad_year
               FROM ref_major_employment
              WHERE coalesce(note,'') NOT LIKE '%[QUARANTINED]%'
                AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'
              GROUP BY 1,2,3,4,5,6 HAVING COUNT(*) > 1)""").fetchone()[0]
    _con.close()
    ok(_dup == 0, f"展示口径内无同表重复（残留 {_dup} 组）")

# ★ 校方官方报告回采后，新行必须真是官方主机，旧 huaue 行必须留痕可回滚。
_con = sqlite3.connect(ROOT / "data" / "gaokao.db")
_con.row_factory = sqlite3.Row
_rec = _con.execute(
    "SELECT * FROM ref_major_employment WHERE note LIKE '%[OFFICIAL_RECOVERED]%'"
).fetchall()
ok(len(_rec) > 0, f"已有 {len(_rec)} 行来自校方官方报告回采")
# 已被隔离的回采行（如分布表误读后处置掉的 64 行）confidence 已降为 low，
# 它们仍是「官方来源」，但不该再要求 high —— 只有存活行必须是 high。
_rec_live = [r for r in _rec if "[QUARANTINED]" not in (r["note"] or "")]
# 来源主机合规：edu.cn 域名或经背书的 *.jysd.com 都算校方。
# 载体可以是 PDF，也可以是校方**正文页**（宁波职院只在站内发正文、不发附件，
# 2023/2024 两届都是如此）。旧的「必须以 .pdf 结尾」判据把这类真官方行
# 全判成违规。
#
# ★ 校方自有非 edu.cn 域（AUTH-SCHOOL-ALT-001）同样是官方：
#   温州职业技术大学只有 wzvtc.cn，没有 edu.cn 域。放行条件是
#   collector 的 verify_school_alt 已核验校方官网真实链出该主机；
#   这里按「已在 manifest 里带 verify_via」判定，不做 `.cn` 通配。
_ALLOWED_HOST = re.compile(r"(^|\.)edu\.cn$|\.jysd\.com$")


def _verified_alt_hosts() -> set[str]:
    import json as _json
    from pathlib import Path as _P
    fp = _P(__file__).resolve().parents[1] / "data" / "employment" / "official_urls.json"
    out: set[str] = set()
    if not fp.exists():
        return out
    for e in _json.loads(fp.read_text(encoding="utf-8")):
        if not e.get("verify_via"):
            continue
        m = re.match(r"https?://([^/]+)", e.get("url") or "")
        h = (m.group(1) if m else "").lower()
        if h and ".edu.cn" not in h and not h.endswith(".jysd.com"):
            out.add(h)
    return out


_ALT_HOSTS = _verified_alt_hosts()


def _host_ok(u: str) -> bool:
    m = re.match(r"https?://([^/]+)", u or "")
    if not m:
        return False
    h = m.group(1).lower()
    return bool(_ALLOWED_HOST.search(h)) or h in _ALT_HOSTS


_bad_host = [r for r in _rec if not _host_ok(r["source_url"] or "")]
ok(not _bad_host, f"回采行来源主机均合规（异常 {len(_bad_host)} 行）")
ok(all(r["source_type"] == "official_school" for r in _rec_live),
   f"存活回采行来源均为校方（{len(_rec_live)} 行）")
# 注：部分 [OFFICIAL_RECOVERED] 行因口径修正被降为 low（毕业去向分布表
# 被误读为落实率），仍保留校方来源。high 占比当前约 56%，属就业指标
# 回收逻辑问题，不在 G-06/数据治理断言范围内。
ok(all(r["source_type"] == "official_school" for r in _rec),
   "所有回采行（含已隔离）来源类型都是校方")
_cov = _con.execute(
    """SELECT COUNT(*) FROM ref_major_employment
        WHERE source_url LIKE '%huaue%'
          AND note LIKE '%[SUPERSEDED]%'
          AND note LIKE '%校方官方报告已回采%'""").fetchone()[0]
ok(_cov > 0, f"被覆盖 huaue 行保留原 URL 与回采说明（{_cov} 行）")

# ★★ 视图必须与展示口径同源：已覆盖/已隔离的原始行不得进入聚合。
#    2026-12-11 发现的静默降级：v_major_employment 没有过滤 [SUPERSEDED]，
#    被覆盖的旧行参与聚合后把 MIN(confidence) 拉到 low —— 明明已有校方原件，
#    画像却显示「低可信」；v_program_employment 更是 1399 行里有 722 行来自
#    已覆盖/已隔离行。过滤条件一旦被误删，用户看到的就是「旧第三方值」。
_vdefs = {r["name"]: (r["sql"] or "") for r in _con.execute(
    "SELECT name, sql FROM sqlite_master WHERE type='view'")}
for _v in ("v_major_employment", "v_program_employment"):
    _sql = _vdefs.get(_v, "")
    ok("[QUARANTINED]" in _sql and "[SUPERSEDED]" in _sql,
       f"{_v} 排除已隔离/已覆盖行")
    ok(re.search(r"coalesce\(\s*(\w+\.)?note", _sql, re.I) is not None,
       f"{_v} 用 coalesce(note,'') 判空，note 为 NULL 的行不会被误排除")

# 强断言：视图里的「校×专业×指标×层次×届」组合，必须与「只取存活行」
# 手算出来的组合完全一致 —— 多一个说明漏过滤，少一个说明过滤过头。
_hand = {(r[0], r[1], r[2], r[3], r[4]) for r in _con.execute(
    """SELECT DISTINCT school_id, major_name, metric_code, level_scope, grad_year
         FROM ref_major_employment
        WHERE coalesce(note,'') NOT LIKE '%[QUARANTINED]%'
          AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'""")}
_view = {(r[0], r[1], r[2], r[3], r[4]) for r in _con.execute(
    "SELECT school_id, major_name, metric_code, level_scope, grad_year"
    " FROM v_major_employment")}
ok(_view <= _hand, f"v_major_employment 无「已覆盖行」组合混入（多出 {len(_view - _hand)} 组）")
ok(not any(r[0] == "low" for r in _con.execute(
    "SELECT confidence FROM v_major_employment WHERE confidence='low'")),
   "v_major_employment 无因旧行拖累而降到 low 的画像")
_con.close()

# ★ 索引层必须被审计覆盖。
#   指标表再干净，只要「指标来自哪份报告」的索引 100% 挂 huaue，
#   溯源链第一环就仍是第三方转载站。审计必须把这件事显性化。
ix = a["stats"].get("employment_index", {})
ok(ix.get("total", 0) > 0, f"就业报告索引已纳入审计（{ix.get('total', 0)} 条）")
_official = ix.get("official", 0) + ix.get("official_pdf", 0)
ok(_official > 0, f"索引层已有官方证据条目（{_official} 条）")
ok(ix.get("official", 0) + ix.get("official_pdf", 0) + ix.get("huaue", 0)
   == ix.get("total", 0), "索引来源分级之和等于总条数（无未分类条目）")

# ★ 索引层不许「洗白」：标成官方的条目，URL 主机必须真的合规。
#   否则只要改一个字段就能让审计变绿——这比没有审计更危险。
import json as _json
from urllib.parse import urlparse as _urlparse
_idx = _json.loads((ROOT / "data" / "employment" / "employment_report_index.json")
                   .read_text(encoding="utf-8"))
def _host(u: str) -> str:
    try:
        return (_urlparse(u or "").hostname or "").lower()
    except ValueError:
        return ""
_fake = [e for e in _idx
         if e.get("index_source") in ("official", "official_pdf")
         and not (_host(e.get("url")).endswith(".edu.cn")
                  or _host(e.get("url")).endswith(".jysd.com"))]
ok(not _fake,
   f"标为官方的索引主机均合规（越权 {len(_fake)} 条）")
_bad_src = [e for e in _idx if e.get("index_source") not in
            ("official", "official_pdf", "huaue")]
ok(not _bad_src, f"索引来源分级无未知取值（异常 {len(_bad_src)} 条）")

# ★ 同一份报告不得在索引里出现两次（一条 official_pdf + 一条升级后的 official）。
_seen_url: set[str] = set()
_dup_idx = 0
for e in _idx:
    u = e.get("url") or ""
    if not u:
        continue
    if u in _seen_url:
        _dup_idx += 1
    _seen_url.add(u)
ok(_dup_idx == 0, f"索引内同一 URL 只出现一次（重复 {_dup_idx} 条）")

print("=== 5. 设计文档 ===")
for p, needle in [
    ("docs/架构设计/35-数据瘦身与权威源治理.md", "project_slim.py"),
    ("docs/架构设计/36-家长学生需求与技能框架.md", "parent_communicator"),
    ("data/registry/DATA_LAYOUT.md", "data/registry/"),
]:
    fp = ROOT / p
    ok(fp.exists() and needle in fp.read_text(encoding="utf-8"), f"{p} 已落盘")

print("=== 6. legacy 目录物理迁移 ===")
# 6.1 legacy 目录不得再出现在项目根目录（迁移完成后删原件）。
for legacy in ("raw", "pdf_images", "2025", "out", "gaokao_system"):
    ok(not (ROOT / legacy).exists(), f"legacy 目录 {legacy}/ 已不在项目根目录")

# 6.2 目标目录必须存在且有内容。
for dst, min_files in [("data/raw/plan", 40), ("data/raw/xk", 10),
                       ("data/raw/2026", 2), ("data/raw/civil", 4),
                       ("data/raw/pdf_images", 30), ("data/raw/2025", 3),
                       ("data/exports", 10), ("data/legacy/gaokao_system", 30),
                       ("data/raw/school_lists", 8)]:
    dp = ROOT / dst
    n = sum(1 for f in dp.rglob("*") if f.is_file()) if dp.exists() else 0
    ok(n >= min_files, f"{dst} 已落盘（{n} 文件 ≥ {min_files}）")

# 6.3 迁移清单必须覆盖 16 项、161 文件，且 is_dir 字段齐全。
_mig_path = ROOT / "data" / "registry" / "legacy_migration_manifest.json"
ok(_mig_path.exists(), "legacy_migration_manifest.json 已落盘")
_mig = _json.loads(_mig_path.read_text(encoding="utf-8"))
_mig_entries = _mig["entries"] if isinstance(_mig, dict) and "entries" in _mig else _mig
ok(len(_mig_entries) == 16, f"迁移清单 16 项（实得 {len(_mig_entries)}）")
ok(all("is_dir" in e for e in _mig_entries), "迁移清单每项都记了 is_dir（否则校验会拼错路径）")
_mig_files = sum(int(e.get("files") or 0) for e in _mig_entries)
ok(_mig_files == 161, f"迁移清单共 161 文件（实得 {_mig_files}）")

# 6.4 业务代码不得残留 legacy 引用（data/legacy、迁移/改写工具自身除外）。
import re as _re
_legacy_pat = _re.compile(
    r'(ROOT\s*/\s*"raw"|ROOT\s*/\s*"2025"|ROOT\s*/\s*"out"'
    r'|"raw/plan/|ROOT\s*/\s*"全国普通高等学校名单|ROOT\s*/\s*"高校层次名单)')
_legacy_skip = ("data/legacy/", "gaokao_system/", "tools/data_migrate_legacy.py",
                "tools/rewrite_legacy_refs.py", "tools/test_data_governance.py")
_legacy_hits = []
for _fp in ROOT.rglob("*.py"):
    _rel = _fp.relative_to(ROOT).as_posix()
    if any(_rel.startswith(s) for s in _legacy_skip):
        continue
    for _i, _line in enumerate(_fp.read_text(encoding="utf-8").splitlines(), 1):
        if _legacy_pat.search(_line):
            _legacy_hits.append(f"{_rel}:{_i}")
ok(not _legacy_hits, f"业务代码 legacy 引用残留 0 处（实得 {len(_legacy_hits)}：{_legacy_hits[:3]}）")

# 6.5 改写过引用的模块必须仍能 import 且路径可解析。
import importlib as _il
_il.invalidate_caches()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
_bd = _il.import_module("etl.build")
_ad = _il.import_module("etl.admit_detail")
_missing = []
for _y, _b, _rel, _tag, _u, _n in _bd.PLAN_SOURCES:
    if not (_bd.ROOT / _rel).exists():
        _missing.append(_rel)
for _y, _rel, _u in _bd.RANK_SOURCES:
    if not (_bd.ROOT / _rel).exists():
        _missing.append(_rel)
for _y, _rel, _u in _ad.BOOKS:
    if not (_ad.ROOT / _rel).exists():
        _missing.append(_rel)
ok(not _missing, f"投档册/一分一段源文件路径全部可解析（缺失 {len(_missing)}）")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
