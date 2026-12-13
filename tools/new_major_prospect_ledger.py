"""新增本科专业「权威原件可核验性」台账。

背景：`major_catalog_2026_import.json` 里 224 个 `status='inserted'` 的专业，
在 `core_program` 里**一个招生单元都没有挂上**（2026-12-12 实测 0 行）。
没有招生单元，就没有投档线、位次、计划、章程、就业，前端任何「前景」说法都会变成
凭空描述。本工具只做**可核验性判定**，不写任何描述性文字：

  1. 该专业是否在教育部「本科专业备案和审批结果」原件里出现（含哪些校）；
  2. 若该行在原件里被标注「新专业」，则它的**首批布点高校**可由原件直接证明；
  3. 本省（浙江）是否有高校布点 —— 这是家长最关心、且能离线判定的一层；
  4. 招生单元挂接情况 —— 目前全为 0，明确写入台账，禁止在无招生单元时谈录取。

禁止事项（与 G-19 同源）：
  · 不从第三方转载、百科、聚合站补「培养目标/就业方向」；
  · 不因专业名含某关键词就推断课程或职业去向；
  · 「新专业」标记只认原件 `备注` 列，不认专业代码的 T/K 后缀（T=特设、K=国控，
    与「新专业」是两个不同口径）。

用法：
    python tools/new_major_prospect_ledger.py            # 只读生成台账
    python tools/new_major_prospect_ledger.py --check    # 校验台账与当前证据一致
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import re
import sqlite3
from pathlib import Path

import fitz  # PyMuPDF

ROOT = Path(__file__).resolve().parents[1]
CATALOG_IMPORT = ROOT / "data" / "registry" / "major_catalog_2026_import.json"
APPROVAL_PDF = ROOT / "data" / "raw" / "catalogs" / "moe_ug_2024_approval_results.pdf"
DB = ROOT / "data" / "gaokao.db"
OUT_JSON = ROOT / "data" / "registry" / "new_major_prospect_ledger.json"
OUT_CSV = ROOT / "data" / "registry" / "new_major_prospect_ledger.csv"

CODE_RE = re.compile(r"\d{6,7}[TK]{0,2}")
SEQ_PREFIX = re.compile(r"^\s*\d+\s+")

# 浙江省内高校（用于「本省是否布点」判定；与在浙招生名单同源，仅作匹配字典）
ZJ_SCHOOLS = (
    "浙江大学", "浙江工业大学", "浙江师范大学", "宁波大学", "杭州电子科技大学",
    "浙江理工大学", "浙江农林大学", "温州医科大学", "浙江海洋大学", "浙江财经大学",
    "浙江工商大学", "中国计量大学", "浙江科技大学", "嘉兴大学", "湖州师范学院",
    "绍兴文理学院", "台州学院", "丽水学院", "衢州学院", "宁波工程学院",
    "浙江万里学院", "浙大城市学院", "浙大宁波理工学院", "杭州师范大学",
    "温州大学", "浙江中医药大学", "浙江传媒学院", "浙江树人学院", "宁波诺丁汉大学",
    "温州肯恩大学", "浙江外国语学院", "浙江水利水电学院", "浙江警察学院",
    "中国美术学院", "浙江音乐学院", "浙江越秀外国语学院", "宁波财经学院",
    "浙江广厦建设职业技术大学", "杭州医学院", "湖州学院", "绍兴文理学院元培学院",
)


def parse_approval_rows(pdf: Path) -> list[dict]:
    """从备案和审批结果 PDF 按「代码行」解析：学校/专业名在代码行前两行。

    版面事实（42 页、1995 个代码行）：`序号` 有时与前一行挤在一起
    （如 `120 浙江大学`），所以学校名要去掉行首序号；`备注` 有时粘在
    学位门类后面（如 `四年新专业`），所以备注要按关键词扫描而不是按列取。
    """
    doc = fitz.open(pdf)
    rows: list[dict] = []
    for pno, page in enumerate(doc, start=1):
        lines = [x.strip() for x in page.get_text().split("\n")]
        for i, line in enumerate(lines):
            if not CODE_RE.fullmatch(line):
                continue
            school = SEQ_PREFIX.sub("", lines[i - 2]) if i >= 2 else ""
            major = lines[i - 1] if i >= 1 else ""
            tail = lines[i + 1] if i + 1 < len(lines) else ""
            note = ""
            if "新专业" in tail:
                note = "新专业"
            elif "调整" in tail:
                note = "调整"
            elif "二学位" in tail:
                note = "二学位"
            rows.append({"page": pno, "school": school, "major": major,
                         "code": line, "tail": tail, "note": note})
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只校验台账是否与当前证据一致")
    args = ap.parse_args()

    catalog = json.loads(CATALOG_IMPORT.read_text(encoding="utf-8"))
    all_rows = catalog["rows"]
    code2name = {r["code"]: r["name"] for r in all_rows}
    new_majors = [r for r in all_rows if r["status"] == "inserted"]

    approval = parse_approval_rows(APPROVAL_PDF)
    by_name: dict[str, list[dict]] = collections.defaultdict(list)
    by_code: dict[str, list[dict]] = collections.defaultdict(list)
    for a in approval:
        by_name[a["major"]].append(a)
        by_code[a["code"]].append(a)

    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    try:
        ids = [r["major_id"] for r in new_majors]
        q = ",".join("?" * len(ids))
        attached = {mid: n for mid, n in con.execute(
            f"SELECT major_id, COUNT(*) FROM core_program WHERE major_id IN ({q}) "
            f"GROUP BY major_id", ids)}
    finally:
        con.close()

    entries: list[dict] = []
    for r in new_majors:
        name, code = r["name"], r["code"]
        code_rows = by_code.get(code, [])
        name_rows = by_name.get(name, [])
        # 代码是硬口径：代码对得上才算同一专业；名称命中但代码不同的单独记
        exact = [a for a in code_rows if a["major"] == name]
        same_code_other_name = [a for a in code_rows if a["major"] != name]
        code_in_catalog_as_other = (code2name.get(code) not in (None, name)
                                    and not same_code_other_name)
        tagged = [a for a in exact if a["note"] == "新专业"]
        schools = sorted({a["school"] for a in exact})
        zj = sorted({s for s in schools if s in ZJ_SCHOOLS})

        if tagged:
            tier = "A_first_batch"          # 原件明确标注新专业，首批布点可证
        elif exact:
            tier = "B_listed"               # 原件列有布点，但未标新专业
        elif same_code_other_name:
            tier = "C_code_conflict"        # 代码相同名称不同，口径待核
        elif code_in_catalog_as_other:
            tier = "C_code_conflict"
        elif name_rows:
            tier = "D_name_only"            # 名称命中但代码不符，不作证明
        else:
            tier = "E_absent"               # 2024 年度备案审批原件中完全没有

        # 名称与代码不一致是口径冲突，必须能看见，不能只体现在 tier 上
        conflict = bool(code_in_catalog_as_other or
                        (name_rows and not exact and not same_code_other_name))
        entries.append({
            "code": code, "name": name, "category": r["category"],
            "major_class": r["major_class"], "degree": r["degree"],
            "evidence_tier": tier,
            "approval_rows": len(exact),
            "schools": schools,
            "zj_schools": zj,
            "tagged_new": len(tagged),
            "same_code_other_name": sorted({a["major"] for a in same_code_other_name}),
            "name_only_matches": len(name_rows),
            "name_only_codes": sorted({a["code"] for a in name_rows}),
            "code_conflict": conflict,
            "program_units": attached.get(r["major_id"], 0),
            "note": {
                "A_first_batch": "教育部原件备注「新专业」，首批布点高校可证；仍无招生单元",
                "B_listed": "教育部原件列有布点高校，但未标注新专业",
                "C_code_conflict": "代码与目录名称不一致，须先核对代码口径",
                "D_name_only": "仅名称命中且代码不符，不足以证明布点",
                "E_absent": "2024 年度备案审批原件中无对应行（可能为后续年度新增或未布点）",
            }[tier],
        })

    tiers = collections.Counter(e["evidence_tier"] for e in entries)
    with_units = [e for e in entries if e["program_units"] > 0]
    payload = {
        "generated_at": "2026-12-12T22:50:00+08:00",
        "object": "major_catalog_2026_import.json 中 status='inserted' 的 224 个专业",
        "sources": {
            "catalog": str(CATALOG_IMPORT.relative_to(ROOT)),
            "approval_pdf": str(APPROVAL_PDF.relative_to(ROOT)),
            "approval_pdf_sha256": hashlib.sha256(APPROVAL_PDF.read_bytes()).hexdigest(),
            "approval_source_page": "https://www.moe.gov.cn/srcsite/A08/moe_1034/s4930/202504/t20250422_1188239.html",
            "approval_attachment": "附件1 2024年度普通高等学校本科专业备案和审批结果",
        },
        "approval_rows_parsed": len(approval),
        "total_new_majors": len(entries),
        "tier_counts": dict(tiers.most_common()),
        "with_program_units": len(with_units),
        "zj_covered": sum(1 for e in entries if e["zj_schools"]),
        "code_conflicts": [
            {"code": e["code"], "name": e["name"],
             "name_only_codes": e["name_only_codes"],
             "same_code_other_name": e["same_code_other_name"]}
            for e in entries if e["code_conflict"]
        ],
        "policy": ("只做可核验性判定，不写培养目标/就业方向描述。"
                   "「新专业」标记只认原件备注列，不认代码 T/K 后缀。"
                   "无招生单元时禁止在报告里谈录取线或把握度。"),
        "entries": entries,
    }

    if args.check:
        old = json.loads(OUT_JSON.read_text(encoding="utf-8"))
        if old.get("tier_counts") != payload["tier_counts"] or \
                old.get("total_new_majors") != payload["total_new_majors"]:
            raise SystemExit("台账与当前证据不一致，请重新生成")
        print(f"台账校验通过：{payload['total_new_majors']} 个专业 / {payload['tier_counts']}")
        return 0

    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    with OUT_CSV.open("w", encoding="utf-8-sig", newline="") as f:
        f.write("code,name,category,major_class,evidence_tier,approval_rows,"
                "tagged_new,zj_schools,schools,program_units,note\n")
        for e in entries:
            f.write(",".join([
                e["code"], e["name"], e["category"] or "", e["major_class"] or "",
                e["evidence_tier"], str(e["approval_rows"]), str(e["tagged_new"]),
                json.dumps(e["zj_schools"], ensure_ascii=False),
                json.dumps(e["schools"], ensure_ascii=False),
                str(e["program_units"]), e["note"]]) + "\n")
    print(f"台账已写入 {OUT_JSON.relative_to(ROOT)} / {OUT_CSV.relative_to(ROOT)}")
    print(f"共 {len(entries)} 个专业；分层 {dict(tiers.most_common())}")
    print(f"浙江布点可证 {payload['zj_covered']} 个；有招生单元 {len(with_units)} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
