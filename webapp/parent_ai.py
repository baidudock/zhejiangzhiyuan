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

# 数字：不把网址（www.zjzs.net 等）里的点号段误当作独立数字；中文字符不算边界，否则「2026年」「39.6万人」匹配不到
_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])(\d+(?:\.\d+)?)(?![A-Za-z0-9_.])")
# 网址整体：校验数字前先剥离，避免域名里的数字（如 chsi.com）被当成编造的数据
_URL_RE = re.compile(r"https?://[^\s，。；)）]+")
_CITE_RE = re.compile(r"\[证据(\d+)\]")
# 多重证据标注：[证据1, 2, 3]，用于一段话对应多条权威来源时。
_MULTI_CITE_RE = re.compile(r"\[证据\d+(?:\s*[,，、]\s*\d+)*\]")
_CITE_ANY_RE = re.compile(r"\[证据(\d+(?:\s*[,，、]\s*\d+)*)\]")


def _cited_ids(text: str) -> list[int]:
    out: list[int] = []
    for grp in _CITE_ANY_RE.findall(text or ""):
        for part in re.split(r"\s*[,，、]\s*", grp):
            if part.isdigit():
                out.append(int(part))
    return out

# 常见学科/专业方向词：它们由 C 层记录或权威官网名称给出时，模型复述不算「编造」。
_MAJOR_TERMS = (
    "计算机", "软件工程", "人工智能", "电子信息", "大数据", "数据科学", "网络空间安全", "通信工程",
    "自动化", "电气工程", "机械工程", "土木工程", "建筑学", "材料科学", "化学工程", "生物医学",
    "临床医学", "口腔医学", "药学", "护理学", "医学技术", "师范", "教育", "数学", "物理学",
    "金融学", "经济学", "会计学", "工商管理", "法学", "汉语言文学", "新闻传播", "英语", "翻译",
    "历史学", "哲学", "心理学", "设计学", "美术学", "音乐", "体育", "农学", "园艺", "动物医学",
    "环境科学", "食品科学", "统计学", "信息管理", "电子商务", "物流管理", "公共管理",
)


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


def _flatten(text: Any) -> str:
    """把证据文本压成单句，避免正文里的句号把 [证据N] 切到下一句导致校验误判。"""
    return re.sub(r"[\r\n。]+", "；", str(text or "")).strip()


def _public_caveat(f: dict[str, Any]) -> str:
    """问题年份在库内无记录、如实回落到其他年份时，把口径提示明示给提问者。"""
    note = str(f.get("note") or "")
    if not note.startswith("库内无 "):
        return ""
    parts: list[str] = []
    for seg in re.split(r"[；;]", note):
        if any(k in seg for k in ("条款摘自", "原文以高校本科招生网", "校级区间", "第三方转载站")):
            break
        if seg.strip():
            parts.append(seg.strip())
    return f"（{'；'.join(parts)}）" if parts else ""


def render_deterministic(question: str, facts: list[dict[str, Any]], school: str) -> str:
    head = f"关于{school}，" if school else ""
    parts = [f"{head}从库内与权威来源查到 {len(facts)} 条可核验记录："]
    for i, f in enumerate(facts, 1):
        caveat = _public_caveat(f)
        if f["tier"] == "C":
            body = "库内暂无可核验记录" if caveat else _public_note(f.get("note") or "")
            parts.append(f"{_flatten(f['title'])}：{_flatten(body)}{caveat}[证据{i}]。")
            continue
        val = f.get("value")
        if val in (None, ""):
            val = f.get("note") or ""
        if f.get("unit") and f.get("value") not in (None, "") and not str(val).endswith(str(f["unit"])):
            val = f"{_fmt_num(val)}{f['unit']}"
        parts.append(f"{_flatten(f['title'])}：{_flatten(val)}{caveat}[证据{i}]。")
    parts.append("以上均来自库内记录或权威机构公开信息，具体以原始链接为准。")
    return "".join(parts)


def allowed_numbers(facts: list[dict[str, Any]], question: str) -> set[str]:
    out: set[str] = {str(len(facts))}
    for f in facts:
        for key in ("value", "year", "unit"):
            s = _fmt_num(f.get(key))
            if s:
                out.add(s)
        for key in ("title", "note", "org", "value", "source_url"):
            out.update(_NUM_RE.findall(_URL_RE.sub(" ", str(f.get(key) or ""))))
    out.update(_NUM_RE.findall(_URL_RE.sub(" ", question or "")))
    # 模型常会写「1. 」「2. 」这类列表序号，不是数据，放行
    out.update(str(i) for i in range(1, 13))
    return out


def _bigrams(text: str) -> set[str]:
    """汉字二元组，用来宽泛核对『专业名/机构名』是否可回查到事实或问题（只做来源约束，不做措辞约束）。"""
    cjk = "".join(ch for ch in (text or "") if "\u4e00" <= ch <= "\u9fff")
    return {cjk[i:i + 2] for i in range(len(cjk) - 1)}


def _known_terms(facts: list[dict[str, Any]], question: str, school: str) -> set[str]:
    """允许在回答中出现的院校/学科/专业词：来自问题、证据字段、C 层说明与常见学科词表。"""
    out: set[str] = {school} if school else set()
    for f in facts:
        for key in ("title", "value", "note", "org"):
            out.add(str(f.get(key) or ""))
    blob = " ".join(out) + " " + (question or "")
    for u in re.findall(r"https?://[^\s，。；)）]+", blob):
        out.add(u)
        host = re.sub(r"^https?://", "", u).split("/")[0]
        out.add(host)
        out.update(host.split("."))
    # 问题里「计算机专业」「师范专业」这类词：去掉泛化后缀后，只要二元组能在证据里找到就放行
    for term in _MAJOR_TERMS:
        if term in blob:
            out.add(term)
    # C 层记录（如专业层面的就业指标「不知道」）标题里的关键词也允许复述
    for f in facts:
        if f.get("tier") == "C":
            for m in re.findall(r"「([^」]{2,10})」", str(f.get("title") or "")):
                out.add(m)
    return out


def _allows_phrase(phrase: str, known_bg: set[str], known_terms: set[str]) -> bool:
    """短语是否可回查：命中所知词条，或其汉字二元组都出现在已知信息里。"""
    if not phrase:
        return True
    if any(t and t in phrase for t in known_terms if t):
        return True
    bg = _bigrams(phrase)
    return bool(bg) and bg <= known_bg


def _public_note(text: str) -> str:
    """C 层说明对外展示时去掉内部取舍语（「第三方/媒体数据不作为依据」等），与界面「未知（我们不知道）」一致。"""
    out = re.split(r"[；;。]", str(text or ""))[0].strip()
    return out or "库内暂无可核验记录"


def general_draft(question: str, facts: list[dict[str, Any]]) -> str:
    """通用参考草稿：库内可核验要点 + 权威机构官网入口，每句带 [证据N]。"""
    parts: list[str] = []
    for i, f in enumerate(facts, 1):
        if "authority_sources" in (f.get("table") or ""):
            continue
        tier = f.get("tier") or "A"
        caveat = _public_caveat(f)
        if tier == "C" or f.get("value") in (None, ""):
            note = "库内暂无可核验记录" if caveat else _public_note(f.get("note") or "")
            parts.append(f"{_flatten(f['title'])}：{_flatten(note)}{caveat}[证据{i}]。")
        else:
            val = str(_fmt_num(f.get("value")))
            if f.get("unit") and not val.endswith(str(f["unit"])):
                val = f"{val}{f['unit']}"
            parts.append(f"{_flatten(f['title'])}：{_flatten(val)}{caveat}[证据{i}]。")
    auth = [f for f in facts if "authority_sources" in (f.get("table") or "")]
    if auth:
        links = "、".join(
            f"{f['title']}（{(f.get('source_url') or '').rstrip('/')}）" for f in auth[:3])
        idx = ", ".join(str(facts.index(f) + 1) for f in auth[:3])
        parts.append(f"权威机构官网入口：{links}[证据{idx}]。")
    if not parts:
        parts.append("库内暂无与这个问题直接对应的可核验记录。")
    parts.append("以上来自库内记录与权威机构公开信息，具体请点开出处原文核对。")
    return "".join(parts)


def validate_general(text: str, facts: list[dict[str, Any]], question: str = "",
                     school: str = "") -> dict[str, Any]:
    """通用回答的后置校验：数字必须可回查、禁用话术、须有出处、不得编造校名/专业名。"""
    errors: list[str] = []
    raw = (text or "").strip()
    if not raw:
        return {"ok": False, "errors": ["回答为空"], "numbers": [], "checked_numbers": 0, "citations": []}
    cites = _cited_ids(raw)
    for n in cites:
        if n < 1 or n > len(facts):
            errors.append(f"引用了不存在的证据编号 [证据{n}]")
    clean = _MULTI_CITE_RE.sub("", raw)
    allowed = allowed_numbers(facts, question)
    numbers = _NUM_RE.findall(_URL_RE.sub(" ", clean))
    for n in numbers:
        if n not in allowed:
            errors.append(f"数字 {n} 无法回查到证据")
    for phrase in PROHIBITED:
        if phrase in clean:
            errors.append(f"命中禁用话术：{phrase}")
    if facts and not cites:
        errors.append("回答未标注任何出处")
    urls = re.findall(r"https?://[^\s，。；)）]+", clean)
    allowed_urls = {u for f in facts for u in re.findall(r"https?://[^\s，。；)）]+", str(f.get("source_url") or ""))}
    for u in urls:
        if u not in allowed_urls:
            errors.append(f"回答中出现证据之外的链接：{u}")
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
    # 专业/学科词必须能从参考信息或问题里回查到（防止模型凭空编专业）
    known_terms = _known_terms(facts, question, school)
    for term in _MAJOR_TERMS:
        if term in clean and not _allows_phrase(term, set(), known_terms):
            errors.append(f"提到参考信息之外的专业/学科：{term}")
    for m in re.findall(r"「([^」]{2,12})」", clean):
        if not _allows_phrase(m, set(), known_terms):
            errors.append(f"提到参考信息之外的概念：{m}")
    if len(raw) > 1500:
        errors.append("回答过长（超过 1500 字）")
    return {"ok": not errors, "errors": errors, "numbers": numbers,
            "checked_numbers": len(numbers), "citations": cites}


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
    numbers = _NUM_RE.findall(_URL_RE.sub(" ", clean))
    for n in numbers:
        if n not in allowed:
            errors.append(f"数字 {n} 无法回查到证据")
    for phrase in PROHIBITED:
        if phrase in clean:
            errors.append(f"命中禁用话术：{phrase}")
    # 每个含数字的句子必须带证据标记（不能只在文末统一挂一个出处）；
    # 一句里若有多条证据（如分段线 + 院校参考），证据标记可用逗号/顿号并列。
    # 同一句内的分号（如「一段线 494 分；二段线 266 分…[证据1]」）不拆开判定。
    for seg in re.split(r"[。\n]", raw):
        seg_clean = _URL_RE.sub(" ", _MULTI_CITE_RE.sub("", seg))
        if _NUM_RE.search(seg_clean) and not _MULTI_CITE_RE.search(seg):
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
        lines.append(f"[证据{i}] {_flatten(f['title'])}：{_flatten(val)}{_public_caveat(f)}")
    return "\n".join(lines)


def _citations(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """证据 → 结构化出处。每条带 kind（原文 / 官网入口 / 库内记录）+ 来源标注。

    2026-12-30 起：第三方链接（dxsbb/huaue/eol/公众号等）不得当原文链接展示，
    `parent_cite.make_citation` 会把它降级为 db 并在 note 里说明。
    """
    import parent_cite as _cite
    out = []
    for i, f in enumerate(facts, 1):
        url = f.get("source_url")
        c = _cite.make_citation(
            title=f["title"], org=f.get("org") or "", url=url,
            tier=f["tier"], table=f.get("table") or "", row_id=f.get("row_id") or "",
            note=f.get("note") or "", index=i, year=f.get("year"),
            value=f.get("value"), unit=f.get("unit"), id=f["id"],
        )
        out.append(c)
    return out


def _public_facts(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """事实里 `note` 是给模型看的内部说明，可能含「第三方不作为依据」等措辞，对外输出时清空。"""
    return [dict(f, note="") for f in facts]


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
        except ModelUnavailable as exc:
            text = draft
            degraded = True
            reason = str(exc) or ""
            if "格式" in reason or "空内容" in reason or "返回" in reason:
                model_note = f"模型返回异常（{reason[:60]}），已降级为确定性模板"
            elif "不可达" in reason or "URLError" in reason or "Timeout" in reason or "超时" in reason:
                model_note = f"模型接口不可达或超时（{reason[:60]}），已降级为确定性模板"
            else:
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
        "citations": _citations(_public_facts(facts)),
        "evidence_count": len(facts),
        "ai_used": ai_used,
        "degraded": degraded,
        "model_note": model_note,
        "validation": validation,
        "policy": ("AI 只能使用库内记录与权威机构公开信息组织语言；每个数字可回查证据，"
                   "第三方/媒体数据不作为依据；未查到就写「我们不知道」。"),
    }


GENERAL_POLICY = ("AI 通用参考回答：结合库内记录与权威机构官网入口组织语言；数字必须可回查证据、"
                  "专业/院校不得超出参考信息；第三方/媒体数据不作为依据；未收录问题标注为通用参考，"
                  "请点开出处原文核对。")


def general_answer(question: str, model: Any = None,
                   facts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """规则库/证据检索都未命中时的通用参考回答：库内要点 + 权威机构官网入口，必带出处。

    有模型时由模型组织语言（150 字内，放宽到允许常识性说明方向，但仍校验数字/专业名/
    禁用话术/链接/出处）；模型不可用或校验不通过时降级为结构化草稿，同样带出处。
    """
    if facts is None:
        facts = parent_evidence.gather_general(question)
    if not facts:
        return {
            "answer": "这个问题我暂时没有可核验的资料。建议查阅浙江省教育考试院官网、"
                      "教育部全国高等学校名单或阳光高考平台原文。",
            "citations": [], "evidence_count": 0, "ai_used": False, "degraded": True,
            "model_note": "无可核验资料，不调用模型", "validation": {"ok": False, "errors": []},
            "policy": GENERAL_POLICY,
        }
    _sid, school = parent_evidence.find_school(question)
    draft = general_draft(question, facts)
    text = draft
    ai_used = False
    degraded = False
    model_note = "未配置外部模型，给出库内结构与权威机构官网入口作为参考"
    if model is not None:
        try:
            gen = getattr(model, "generate_general", None)
            if gen is not None:
                candidate = gen(question, facts, draft)
            else:
                candidate = model.generate(question, facts, draft)
            check = validate_general(candidate, facts, question, school)
            if check["ok"]:
                text = candidate
                ai_used = True
                model_note = "AI 通用参考回答已通过后置校验（数字、专业名与出处均可回查）"
            else:
                text = draft
                degraded = True
                model_note = "AI 表述未通过校验，已降级为库内要点与官网入口：" + "；".join(check["errors"][:3])
        except ModelUnavailable as exc:
            text = draft
            degraded = True
            reason = str(exc) or ""
            if "格式" in reason or "空内容" in reason or "返回" in reason:
                model_note = f"模型返回异常（{reason[:60]}），已降级为库内要点与官网入口"
            elif "不可达" in reason or "URLError" in reason or "Timeout" in reason or "超时" in reason:
                model_note = f"模型接口不可达或超时（{reason[:60]}），已降级为库内要点与官网入口"
            else:
                model_note = f"模型不可用（{reason[:60]}），已降级为库内要点与官网入口"
        except Exception as exc:  # noqa: BLE001
            text = draft
            degraded = True
            model_note = f"模型调用失败（{type(exc).__name__}），已降级为库内要点与官网入口"
    validation = validate_general(text, facts, question, school)
    if not validation["ok"] and text != draft:
        text = draft
        degraded = True
    if not validation["ok"]:
        validation = validate_general(draft, facts, question, school)
        if not validation["ok"]:
            validation["errors"].append("确定性草稿未通过校验")
    return {
        "answer": text,
        "citations": _citations(_public_facts(facts)),
        "evidence_count": len(facts),
        "ai_used": ai_used,
        "degraded": degraded,
        "model_note": model_note,
        "validation": validation,
        "policy": GENERAL_POLICY,
    }
