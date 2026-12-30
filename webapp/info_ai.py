"""P4：信息中心 AI 编排与后置校验。

铁律：模型只组织语言，不产生数字。
链路：问题 → 意图 → 确定性工具 → 结构化事实 → 语言组织 → 后置校验 → 降级。
本模块默认不调用任何外部模型；即使注入模型，输出也必须通过数字回查与禁止项校验。
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Protocol

import info_center
import school_aliases

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

TOPIC_HINTS: list[tuple[str, tuple[str, ...]]] = [
    ("employment_salary", ("就业", "薪资", "薪酬", "落实率", "升学率", "毕业去向", "工资")),
    ("fit_gate", ("选考", "体检", "单科", "语种", "口试", "门槛", "适合", "限制")),
    ("major_heat", ("专业热度", "热门专业", "冷门专业", "计划数变化", "新增专业")),
    ("school", ("院校", "学校", "大学", "学院", "排名", "认可度", "社会评价", "双高", "学科评估")),
    ("other", ("投档", "位次", "一分一段", "批次", "分数线", "政策")),
]
B_HINTS = ("第三方", "问卷", "榜单", "薪资", "参考", "非官方", "调研")
C_HINTS = ("缺口", "不知道", "未采集", "未采集到", "待核实", "没有数据")
PROHIBITED = ("录取概率", "把握度", "保证录取", "一定能", "必然")


class ModelUnavailable(Exception):
    """模型不可用或无需外部模型。"""


class ModelAdapter(Protocol):
    def generate(self, question: str, facts: list[dict[str, Any]], draft: str) -> str: ...


_SCHOOL_CACHE: dict[str, Any] = {"sig": None, "names": {}, "ids": {}, "canonical": {}}


def _db_sig() -> tuple[int, int] | None:
    if not DB.exists():
        return None
    st = DB.stat()
    return st.st_mtime_ns, st.st_size


def school_index() -> tuple[dict[str, str], set[str]]:
    """名称 → 规范 school_id；只读，按 mtime 失效。

    ★ 2026-12-17：并入 `core_school_alias`（更名旧称 → 现行院校）。
      此前只读 core_school，家长问「上海电力学院」这类旧校名识别不出来。
    """
    sig = _db_sig()
    if _SCHOOL_CACHE["sig"] == sig and _SCHOOL_CACHE["names"]:
        return _SCHOOL_CACHE["names"], _SCHOOL_CACHE["ids"]
    con = sqlite3.connect(f"file:{DB.resolve()}?mode=ro", uri=True)
    names: dict[str, str] = {}
    ids: set[str] = set()
    canonical: dict[str, str] = {}
    try:
        for sid, name, raw, short, merged in con.execute(
                "SELECT school_id, name, name_raw, short_name, merged_into FROM core_school"):
            canonical_id = merged or sid
            ids.add(canonical_id)
            if name:
                canonical.setdefault(canonical_id, str(name).strip())
            for key in (name, raw, short):
                if key:
                    names[str(key).strip()] = canonical_id
        # 更名旧称 → 现行院校（core_school_alias）；现行名优先，别名不覆盖
        merged_map = {r[0]: r[1] for r in con.execute(
            "SELECT school_id, merged_into FROM core_school"
            " WHERE merged_into IS NOT NULL AND merged_into <> ''")}
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table'"
                       " AND name='core_school_alias'").fetchone():
            for alias, sid in con.execute("SELECT alias, school_id FROM core_school_alias"):
                a = (alias or "").strip()
                if not a or not sid:
                    continue
                canon = merged_map.get(sid) or sid
                names.setdefault(a, canon)
                ids.add(canon)
    finally:
        con.close()
    # 口语化简称（浙工大 / 杭电 / 浙师大 …）：只并入活库中确实存在的院校
    for alias, sid in school_aliases.build_alias_index(names).items():
        names.setdefault(alias, sid)
    _SCHOOL_CACHE.update(sig=sig, names=names, ids=ids, canonical=canonical)
    return names, ids


def school_canonicals() -> dict[str, str]:
    """规范 school_id → 活库院校全称（按 mtime 失效）。"""
    school_index()
    return dict(_SCHOOL_CACHE["canonical"])


def detect_intent(question: str) -> dict[str, Any]:
    q = question or ""
    topic = "school"
    for code, hints in TOPIC_HINTS:
        if any(h in q for h in hints):
            topic = code
            break
    # 「专业热度是就业率吗」是概念澄清，不是查就业指标。
    if "专业热度" in q and "就业率" in q:
        topic = "major_heat"
    tier = "A"
    if any(h in q for h in C_HINTS):
        tier = "C"
    elif any(h in q for h in B_HINTS):
        tier = "B"
    elif "权威" in q or "官方" in q or "过闸" in q:
        tier = "A"
    names, _ids = school_index()
    hits = school_aliases.resolve_in_question(q, names, _SCHOOL_CACHE["canonical"])
    matched = hits[0]["canonical"] if hits else ""
    intent: dict[str, Any] = {"topic": topic, "tier": tier, "school": matched,
                              "kind": "school" if matched else "topic"}
    ym = re.search(r"(20\d{2})", q)
    if ym and 2000 <= int(ym.group(1)) <= 2035:
        intent["year"] = int(ym.group(1))
    if topic == "employment_salary" and matched:
        intent["kind"] = "school_employment"
    return intent


def _fmt_num(v: Any) -> str:
    if isinstance(v, bool) or v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _fact(**kwargs: Any) -> dict[str, Any]:
    return kwargs


def _add_fact(facts: list[dict[str, Any]], *, tier: str, topic: str,
              evidence_id: str, title: str, value: Any = None, unit: str | None = None,
              grad_year: Any = None, level_scope: str | None = None,
              source_url: str | None = None, source_type: str | None = None,
              sample_n: Any = None, note: str = "") -> None:
    facts.append(_fact(
        id=evidence_id, tier=tier, topic=topic, title=title, value=value, unit=unit,
        grad_year=grad_year, level_scope=level_scope, source_url=source_url,
        source_type=source_type, sample_n=sample_n, note=note,
    ))


def call_topic_summary(intent: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    summary = info_center.topics_summary()
    row = next((t for t in summary["topics"] if t["code"] == intent["topic"]), None)
    if not row:
        return []
    facts: list[dict[str, Any]] = []
    for tier in ("A", "B", "C"):
        n = row["counts"][tier]
        _add_fact(facts, tier=tier, topic=intent["topic"],
                  evidence_id=f"topic:{intent['topic']}:{tier}:count",
                  title=f"{row['label']} · {tier}层条目数", value=n, unit="条",
                  note=summary["policy"])
    # 取少量代表条目，给语言组织与原文链接用。
    tiers = [intent["tier"]] if intent["tier"] in ("A", "B", "C") else ["A", "B", "C"]
    for tier in tiers:
        block = info_center.entries(intent["topic"], tier, limit=min(limit, 3))
        for item in block["items"]:
            _add_fact(facts, tier=tier, topic=intent["topic"],
                      evidence_id=str(item.get("cluster_key") or f"{tier}:{item.get('title')}"),
                      title=item.get("title") or "", value=item.get("value"),
                      unit=item.get("unit"), grad_year=item.get("grad_year"),
                      level_scope=item.get("level_scope"), source_url=item.get("source_url"),
                      source_type=item.get("source_type"), sample_n=item.get("sample_n"),
                      note=item.get("note") or item.get("value_note") or "")
    return facts


def call_school_entries(intent: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    names, _ids = school_index()
    school = intent.get("school") or ""
    sid = names.get(school)
    if not sid:
        return []
    p1, p2 = info_center.load_indexes()
    tiers = [intent["tier"]] if intent["tier"] in ("A", "B", "C") else ["A", "B", "C"]
    facts: list[dict[str, Any]] = []
    added = 0
    for tier in tiers:
        source = p2 if tier == "B" else p1
        for row in source.get("entries", []):
            if row.get("source_tier") != tier or row.get("topic") != intent["topic"]:
                continue
            blob = f"{row.get('cluster_key') or ''} {row.get('source_title') or ''} {row.get('note') or ''}"
            if sid not in blob and school not in blob:
                continue
            item = info_center.sanitize(row, tier)
            _add_fact(facts, tier=tier, topic=intent["topic"],
                      evidence_id=str(item.get("cluster_key") or f"{tier}:{item.get('title')}"),
                      title=item.get("title") or "", value=item.get("value"), unit=item.get("unit"),
                      grad_year=item.get("grad_year"), level_scope=item.get("level_scope"),
                      source_url=item.get("source_url"), source_type=item.get("source_type"),
                      sample_n=item.get("sample_n"), note=item.get("note") or "")
            added += 1
            if added >= limit:
                return facts
    return facts


def call_school_employment(intent: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    names, _ids = school_index()
    school = intent.get("school") or ""
    sid = names.get(school)
    if not sid:
        return []
    con = sqlite3.connect(f"file:{DB.resolve()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    facts: list[dict[str, Any]] = []
    year = intent.get("year")
    where = " WHERE (s.school_id=? OR s.merged_into=?)"
    params: list[Any] = [sid, sid]
    if year:
        where += " AND m.grad_year=?"
        params.append(year)
    params.append(limit)
    try:
        rows = con.execute(
            "SELECT m.metric_id, m.metric_code, COALESCE(d.name_cn,m.metric_code) AS metric_name,"
            " m.grad_year, m.level_scope, m.value_num, m.unit, m.source_type,"
            " m.source_title, m.source_url, m.note"
            " FROM ref_employment_metric m"
            " JOIN core_school s ON s.school_id=m.school_id"
            " LEFT JOIN ref_employment_indicator d ON d.metric_code=m.metric_code"
            + where +
            " ORDER BY CASE WHEN m.metric_code IN ('graduation_rate','employment_rate') THEN 0 ELSE 1 END,"
            " m.grad_year DESC, m.metric_id DESC LIMIT ?",
            tuple(params),
        ).fetchall()
    finally:
        con.close()
    for r in rows:
        note = r["note"] or ""
        if any(k in note for k in ("QUARANTINED", "SUPERSEDED", "待核实")):
            continue
        source_type = r["source_type"] or ""
        tier = "A" if source_type.startswith("official") else "B"
        _add_fact(facts, tier=tier, topic="employment_salary",
                  evidence_id=f"metric:{r['metric_id']}", title=r["metric_name"],
                  value=r["value_num"], unit=r["unit"], grad_year=r["grad_year"],
                  level_scope=r["level_scope"], source_url=r["source_url"],
                  source_type=source_type, sample_n=None, note=note)
    return facts


def gather_facts(intent: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    if intent["kind"] == "school_employment":
        facts = call_school_employment(intent, limit)
        if facts:
            return facts
    if intent["kind"] == "school":
        return call_school_entries(intent, limit)
    return call_topic_summary(intent, limit)


def _idx(facts: list[dict[str, Any]], target: dict[str, Any]) -> int:
    for i, f in enumerate(facts, 1):
        if f["id"] == target["id"]:
            return i
    return 1


def render_deterministic(question: str, intent: dict[str, Any],
                         facts: list[dict[str, Any]]) -> str:
    topic_label = next((t["label"] for t in info_center.TOPICS
                        if t["code"] == intent["topic"]), intent["topic"])
    counts = [f for f in facts if f["id"].startswith(f"topic:{intent['topic']}:")
              and f["id"].endswith(":count")]
    if not facts:
        return (f"关于「{question}」，我们不知道：当前没有可核验的结构化记录，"
                "不用相似学校、第三方转载或专业热度代理顶替。")
    if intent["kind"] == "school_employment":
        school = intent["school"]
        parts = [f"关于{school}，查到 {len(facts)} 条可回查的就业指标记录。"]
        for f in facts[:5]:
            i = _idx(facts, f)
            tier_label = "官方口径" if f["tier"] == "A" else "参考值（非权威，不与官方值比较）"
            year = f"{f['grad_year']}届" if f["grad_year"] else ""
            level = f["level_scope"] or ""
            value = _fmt_num(f["value"])
            unit = f["unit"] or ""
            parts.append(f"{year}{level}{f['title']}为 {value}{unit}（{tier_label}）[证据{i}]。")
        parts.append("以上数字都能回查到库内指标行或原文链接；未查到的项目按「我们不知道」处理。")
        return "".join(parts)

    if intent["kind"] == "school":
        parts = [f"关于{intent['school']}，在「{topic_label}」主题查到 {len(facts)} 条可回查记录。"]
        for f in facts[:5]:
            i = _idx(facts, f)
            tier_label = {"A": "权威层", "B": "参考层（非权威）", "C": "未知层"}[f["tier"]]
            if f["tier"] == "C":
                parts.append(f"未知层：我们不知道。原因：{f['note'] or '未核验'}[证据{i}]。")
            else:
                parts.append(f"{tier_label}：{f['title']}；样本量 {f['sample_n'] or '未披露'}[证据{i}]。")
        return "".join(parts)

    parts: list[str] = []
    if len(counts) == 3:
        ids = {f["id"].rsplit(":", 2)[-2]: _idx(facts, f) for f in counts}
        parts.append(
            f"「{topic_label}」主题：权威层 {_fmt_num(next(f['value'] for f in counts if f['id'].endswith(':A:count')))} 条"
            f"[证据{ids['A']}]，参考层 "
            f"{_fmt_num(next(f['value'] for f in counts if f['id'].endswith(':B:count')))} 条"
            f"[证据{ids['B']}]，未知层 "
            f"{_fmt_num(next(f['value'] for f in counts if f['id'].endswith(':C:count')))} 条"
            f"[证据{ids['C']}]。三层不混算，未知层即「我们不知道」；参考层不可与权威值比较。"
        )
    else:
        parts.append(f"「{topic_label}」主题查到 {len(facts)} 条可回查记录。")
    samples = [f for f in facts if not f["id"].endswith(":count")]
    for f in samples[:3]:
        i = _idx(facts, f)
        if f["tier"] == "B":
            parts.append(f"参考层示例：{f['title']}（非权威，不可与权威值比较）[证据{i}]。")
        elif f["tier"] == "C":
            parts.append(f"未知层：我们不知道。原因：{f['note'] or '未核验'}[证据{i}]。")
        else:
            parts.append(f"权威层示例：{f['title']}（样本量 {f['sample_n'] or '未披露'}）[证据{i}]。")
    if intent["topic"] == "major_heat":
        parts.append("专业热度只能看计划数、目录变化、选科要求等代理指标，不是就业率。")
    return "".join(parts)


_NUM_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w.])")
_CITE_RE = re.compile(r"\[证据\d+\]")
_CROSS_RE = re.compile(
    r"(权威层|官方|权威).{0,16}(高于|低于|优于|劣于|不如|比[^。；，]{0,8}(高|低|好|差|多|少))"
    r".{0,16}(参考层|第三方|榜单|B层)"
    r"|(参考层|第三方|问卷|榜单|B层).{0,16}(高于|低于|优于|劣于|不如|比[^。；，]{0,8}(高|低|好|差|多|少))"
    r".{0,16}(权威层|官方|权威|A层)"
)
_PROXY_RE = re.compile(r"专业热度.{0,12}就业率|就业率.{0,12}专业热度")
_B_OFFICIAL_RE = re.compile(
    r"(第三方|榜单|问卷|参考层|B层).{0,12}(是官方|就是官方|官方权威|权威排名|官方数据)"
)


def allowed_numbers(facts: list[dict[str, Any]], intent: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    out.add(str(len(facts)))
    for f in facts:
        for key in ("value", "grad_year", "sample_n"):
            s = _fmt_num(f.get(key))
            if s:
                out.add(s)
        for key in ("title", "note"):
            out.update(_NUM_RE.findall(str(f.get(key) or "")))
    # 主题标签里的固定数字（无则不产生误判）。
    out.update(_NUM_RE.findall(str(intent.get("school") or "")))
    return out


def validate_answer(text: str, facts: list[dict[str, Any]],
                    intent: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    clean = _CITE_RE.sub("", text or "")
    allowed = allowed_numbers(facts, intent)
    numbers = _NUM_RE.findall(clean)
    for n in numbers:
        if n not in allowed:
            errors.append(f"数字 {n} 无法回查到事实或工具调用")
    for phrase in PROHIBITED:
        if phrase in clean:
            errors.append(f"命中禁用话术：{phrase}")
    if _CROSS_RE.search(clean):
        errors.append("禁止跨层比较（A/B 层或官方/第三方不可比高低）")
    has_heat_fact = any(f["topic"] == "major_heat" for f in facts)
    if has_heat_fact and _PROXY_RE.search(clean) and "代理" not in clean and "不是就业率" not in clean:
        errors.append("专业热度代理不得说成就业率")
    for f in facts:
        if f["tier"] != "B":
            continue
        if "官方" in clean and not any(k in clean for k in ("未过闸", "非官方", "第三方", "参考", "问卷", "榜单", "调研")):
            errors.append("B 层不得说成官方权威")
        if _B_OFFICIAL_RE.search(clean):
            errors.append("B 层不得说成官方权威")
        break
    if any(f["tier"] == "C" for f in facts) and "我们不知道" not in clean:
        errors.append("C 层必须明写「我们不知道」")
    if numbers and not _CITE_RE.search(text or ""):
        errors.append("含数字的回答必须带证据标记")
    return {
        "ok": not errors,
        "errors": errors,
        "numbers": numbers,
        "allowed_numbers": sorted(allowed, key=lambda x: (len(x), x)),
        "checked_numbers": len(numbers),
    }


def fallback_text(intent: dict[str, Any], facts: list[dict[str, Any]]) -> str:
    if not facts:
        return "我们不知道：当前没有可核验的结构化记录，不能给出数字结论。"
    lines = ["表述未通过后置校验，已降级为结构化结果与原文链接："]
    for f in facts[:5]:
        i = _idx(facts, f)
        unknown = "｜我们不知道" if f["tier"] == "C" else ""
        lines.append(
            f"[证据{i}] {f['title']}｜层次={f['tier']}｜届次={f['grad_year'] or '—'}"
            f"｜数值={_fmt_num(f['value']) or '—'}{f['unit'] or ''}{unknown}"
        )
    lines.append("原文链接见下方证据项；未列证据的数字一律不采信。")
    return "\n".join(lines)


def answer_question(question: str, limit: int = 5,
                    model: ModelAdapter | None = None) -> dict[str, Any]:
    intent = detect_intent(question)
    facts = gather_facts(intent, max(1, min(limit, 20)))
    draft = render_deterministic(question, intent, facts)
    text = draft
    degraded = False
    model_note = "未接入外部模型，使用确定性模板与结构化证据"
    if model is not None:
        try:
            candidate = model.generate(question, facts, draft)
            check = validate_answer(candidate, facts, intent)
            if check["ok"]:
                text = candidate
                model_note = "模型表述通过后置校验"
            else:
                text = fallback_text(intent, facts)
                degraded = True
                model_note = "模型表述未通过校验，已降级：" + "；".join(check["errors"][:3])
        except ModelUnavailable:
            text = draft
            degraded = True
            model_note = "模型不可用，已降级为结构化结果"
        except Exception as exc:  # noqa: BLE001
            text = fallback_text(intent, facts)
            degraded = True
            model_note = f"模型调用失败（{type(exc).__name__}），已降级"
    validation = validate_answer(text, facts, intent)
    if not validation["ok"] and not degraded:
        text = fallback_text(intent, facts)
        degraded = True
        validation = validate_answer(text, facts, intent)
        validation["errors"].append("确定性模板未通过校验，已强制降级")
        validation["ok"] = False
    return {
        "question": question,
        "intent": intent,
        "text": text,
        "model_note": model_note,
        "degraded": degraded,
        "evidence": [
            {
                "index": i,
                "id": f["id"],
                "tier": f["tier"],
                "topic": f["topic"],
                "title": f["title"],
                "value": f["value"],
                "unit": f["unit"],
                "grad_year": f["grad_year"],
                "level_scope": f["level_scope"],
                "source_url": f["source_url"],
                "source_type": f["source_type"],
            }
            for i, f in enumerate(facts, 1)
        ],
        "validation": validation,
        "policy": ("数字全部来自工具返回；模型只组织语言；禁止跨层比较、"
                   "把代理说成就业率、把 B 层说成官方、补造来源。"),
    }
