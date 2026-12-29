"""家长问答的 AI 表述层：证据检索 → 确定性草稿 → 模型改写 → 后置校验 → 降级。

铁律（与 info_ai 同源，但证据范围更严）：
  - 证据只来自 `parent_evidence`（活库 + 权威机构），第三方/媒体/榜单不进证据。
  - 模型只组织语言，不产生数字、不新增院校/专业/结论；每个含数字的句子必须带
    [证据N]，且 N 必须存在。
  - 后置校验不过 → 降级为结构化证据列表（仍带出处），绝不放行未校验文本。
  - 未配置模型（model=None）时走确定性模板，同样带出处。
"""
from __future__ import annotations

import re
from typing import Any

import info_ai
import parent_evidence
from info_ai import ModelUnavailable

PROHIBITED = ("录取概率", "保证录取", "一定能", "必然", "100%", "包录取", "稳录")

_NUM_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w.])")
_CITE_RE = re.compile(r"\[证据(\d+)\]")


def _fmt_num(v: Any) -> str:
    if isinstance(v, bool) or v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _school_names() -> tuple[dict[str, str], list[str]]:
    names, _ids = info_ai.school_index()
    ordered = sorted((n for n in names if len(n) >= 4), key=len, reverse=True)
    return names, ordered


def _mentioned_schools(text: str) -> list[str]:
    """找出文本中提到的院校名（长名优先，避免「浙江大学城市学院」再被算成「浙江大学」）。"""
    _names, ordered = _school_names()
    consumed: list[tuple[int, int]] = []
    found: list[str] = []

    def _overlap(a: int, b: int) -> bool:
        return any(not (b <= x or a >= y) for x, y in consumed)

    for name in ordered:
        start = 0
        while True:
            i = text.find(name, start)
            if i < 0:
                break
            j = i + len(name)
            if not _overlap(i, j):
                consumed.append((i, j))
                found.append(name)
            start = j
    return found


def render_deterministic(question: str, facts: list[dict[str, Any]], school: str) -> str:
    head = f"关于{school}，" if school else ""
    parts = [f"{head}从库内与权威来源查到 {len(facts)} 条可核验记录："]
    for i, f in enumerate(facts, 1):
        if f["tier"] == "C":
            parts.append(f"{f['title']}：{f['note']}（我们不知道，不引用第三方数据）[证据{i}]。")
            continue
        val = f.get("value")
        if val in (None, ""):
            val = f.get("note") or ""
        if f.get("unit") and f.get("value") not in (None, "") and not str(val).endswith(str(f["unit"])):
            val = f"{_fmt_num(val)}{f['unit']}"
        parts.append(f"{f['title']}：{val}[证据{i}]。")
    parts.append("以上均来自库内记录或权威机构公开信息，具体以原始链接为准。")
    return "".join(parts)


def allowed_numbers(facts: list[dict[str, Any]], question: str) -> set[str]:
    out: set[str] = {str(len(facts))}
    for f in facts:
        for key in ("value", "year", "unit"):
            s = _fmt_num(f.get(key))
            if s:
                out.add(s)
        for key in ("title", "note", "org", "value"):
            out.update(_NUM_RE.findall(str(f.get(key) or "")))
    out.update(_NUM_RE.findall(question or ""))
    return out


def validate_answer(text: str, facts: list[dict[str, Any]], question: str = "",
                    school: str = "") -> dict[str, Any]:
    errors: list[str] = []
    raw = (text or "").strip()
    if not raw:
        return {"ok": False, "errors": ["回答为空"], "numbers": [], "checked_numbers": 0}
    cites = [int(x) for x in _CITE_RE.findall(raw)]
    for n in cites:
        if n < 1 or n > len(facts):
            errors.append(f"引用了不存在的证据编号 [证据{n}]")
    clean = _CITE_RE.sub("", raw)
    allowed = allowed_numbers(facts, question)
    numbers = _NUM_RE.findall(clean)
    for n in numbers:
        if n not in allowed:
            errors.append(f"数字 {n} 无法回查到证据")
    for phrase in PROHIBITED:
        if phrase in clean:
            errors.append(f"命中禁用话术：{phrase}")
    # 每个含数字的句子必须带证据标记（不能只在文末统一挂一个出处）
    for seg in re.split(r"[。；;\n]", raw):
        if _NUM_RE.search(_CITE_RE.sub("", seg)) and not _CITE_RE.search(seg):
            errors.append("含数字的句子未标注证据编号")
            break
    if numbers and not cites:
        errors.append("含数字的回答必须带证据标记")
    if facts and not cites:
        errors.append("回答未标注任何出处")
    # 不得提到证据之外的院校（防模型自行补充其他学校）
    allowed_names: set[str] = set()
    if school:
        allowed_names.add(school)
    names, _ordered = _school_names()
    target_sid = names.get(school) if school else None
    for n, sid in names.items():
        if n in allowed_names or (target_sid and sid == target_sid):
            allowed_names.add(n)
    for f in facts:
        blob = " ".join(str(f.get(k) or "") for k in ("title", "value", "note", "org"))
        for n in _mentioned_schools(blob):
            allowed_names.add(n)
    for n in _mentioned_schools(clean):
        if n not in allowed_names:
            errors.append(f"提到证据之外的院校：{n}")
    if len(raw) > 1500:
        errors.append("回答过长（超过 1500 字）")
    return {"ok": not errors, "errors": errors, "numbers": numbers,
            "checked_numbers": len(numbers), "citations": cites}


def fallback_text(facts: list[dict[str, Any]]) -> str:
    lines = ["表述未通过后置校验，已降级为结构化证据（均带出处）："]
    for i, f in enumerate(facts, 1):
        val = f.get("value")
        if val in (None, ""):
            val = f.get("note") or "—"
        if f.get("unit") and f.get("value") not in (None, "") and not str(val).endswith(str(f["unit"])):
            val = f"{_fmt_num(val)}{f['unit']}"
        lines.append(f"[证据{i}] {f['title']}：{val}")
    return "\n".join(lines)


def _citations(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for i, f in enumerate(facts, 1):
        out.append({
            "index": i,
            "id": f["id"],
            "tier": f["tier"],
            "title": f["title"],
            "value": f.get("value"),
            "unit": f.get("unit"),
            "year": f.get("year"),
            "org": f.get("org") or "",
            "source_url": f.get("source_url"),
            "table": f.get("table") or "",
            "row_id": f.get("row_id") or "",
            "note": f.get("note") or "",
        })
    return out


def answer(question: str, model: Any = None,
           facts: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """有证据则返回带出处的回答；无证据返回 None（由上层给未收录兜底）。"""
    if facts is None:
        facts = parent_evidence.gather(question)
    if not facts:
        return None
    _sid, school = parent_evidence.find_school(question)
    draft = render_deterministic(question, facts, school)
    text = draft
    ai_used = False
    degraded = False
    model_note = "未配置外部模型，使用确定性模板（仅库内/官方证据）"
    if model is not None:
        try:
            candidate = model.generate(question, facts, draft)
            check = validate_answer(candidate, facts, question, school)
            if check["ok"]:
                text = candidate
                ai_used = True
                model_note = "AI 表述通过后置校验（数字与出处均可回查）"
            else:
                text = fallback_text(facts)
                degraded = True
                model_note = "AI 表述未通过校验，已降级：" + "；".join(check["errors"][:3])
        except ModelUnavailable:
            text = draft
            degraded = True
            model_note = "模型不可用，已降级为确定性模板"
        except Exception as exc:  # noqa: BLE001
            text = fallback_text(facts)
            degraded = True
            model_note = f"模型调用失败（{type(exc).__name__}），已降级"
    validation = validate_answer(text, facts, question, school)
    if not validation["ok"]:
        text = fallback_text(facts)
        degraded = True
        validation = validate_answer(text, facts, question, school)
        validation["errors"].append("确定性模板未通过校验，已强制降级")
        validation["ok"] = False
    return {
        "answer": text,
        "school": school,
        "citations": _citations(facts),
        "evidence_count": len(facts),
        "ai_used": ai_used,
        "degraded": degraded,
        "model_note": model_note,
        "validation": validation,
        "policy": ("AI 只能使用库内记录与权威机构公开信息组织语言；每个数字可回查证据，"
                   "第三方/媒体数据不作为依据；未查到就写「我们不知道」。"),
    }
