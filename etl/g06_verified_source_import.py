"""G-06 网络失败源：只收校方官方证据，机器双重校验后落库。

为什么需要它（2026-12-10）：
  2026 目录里中国计量大学 / 湖州师范大学 / 杭州医学院三源长期网络失败：
    - 中国计量大学是瑞数 JS 挑战（HTTP 412），HTTP 客户端永远拿不到正文；
      用真实浏览器执行挑战后取得校方招生网全文；
    - 另两校官网/招生网 502，但校方官方微信发布了同一份章程，
      计划表是正文图片。
  这与「用第三方转载顶替」不同：证据必须是校方自有域名或校方官方账号，
  且总量、专业名、行数、合计四道校验全过才写库。

铁律不变：
  1. 校级总量只能**校验**，不能据以分摊出分专业计划；
  2. 图片型表格：OCR 只验专业名与行序，数字来自逐格核对后的清单；
  3. 空结果绝不写 source、不删 item（踩坑 #83）。

用法：
    python etl/g06_verified_source_import.py            # 干跑
    python etl/g06_verified_source_import.py --apply    # 写回
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sqlite3
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
MANIFEST = ROOT / "data" / "g06" / "verified_recovery_2026.json"
TOPIC_CATALOG = ROOT / "data" / "g06" / "topic_sources_2026.json"
sys.path.insert(0, str(ROOT / "etl"))

import g06_plan_collect as g  # noqa: E402
from catalog_major_map import resolve as resolve_catalog_major  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://mp.weixin.qq.com/" if "weixin.qq.com" in url else url,
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def compact(text: str) -> str:
    """把微信 HTML 里的 \\xNN 转义、实体和标签压成可检索的纯文本。"""
    s = re.sub(r"\\x([0-9a-fA-F]{2})",
               lambda m: chr(int(m.group(1), 16)), text)
    s = html.unescape(s)
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", "", s)


def norm_name(s: str) -> str:
    """专业名只留汉字：OCR 常把括号、数字、英文字母读错。"""
    return re.sub(r"[^\u4e00-\u9fff]", "", s or "")


def names_in_order(ocr_text: str, rows: list[dict]) -> tuple[bool, str]:
    """按行序在 OCR 全文里找专业主干；找不到或逆序即拒收。"""
    blob = norm_name(ocr_text)
    pos = -1
    for i, row in enumerate(rows):
        key = norm_name(row["major_name"])[:6]
        if len(key) < 3:
            return False, f"第 {i+1} 行专业名太短：{row['major_name']}"
        at = blob.find(key, pos + 1)
        if at < 0:
            return False, f"第 {i+1} 行专业名未出现在 OCR 中：{row['major_name']}"
        pos = at
    return True, ""


def verify_browser_text(e: dict) -> tuple[bytes, str]:
    """浏览器挑战后的校方正文：逐格核对「专业名/计划数/选考/学费」序列。"""
    fp = ROOT / e["local_text"]
    raw = fp.read_bytes()
    text = raw.decode("utf-8", "ignore")
    flat = re.sub(r"\s+", "", text)
    for marker in (e["school"], str(e["year"]), e["total_marker"]):
        if marker not in flat:
            return raw, f"正文缺少锚点：{marker}"
    tokens = [x.strip() for x in text.splitlines() if x.strip()]
    try:
        i = tokens.index("普通类提前录取") + 1
    except ValueError:
        return raw, "找不到计划表类别行"
    for j, row in enumerate(e["rows"]):
        expected = [row["major_name"], str(row["plan_count"]),
                    row["subject_req"], str(row["tuition"])]
        for cell in expected:
            if i >= len(tokens) or tokens[i] != cell:
                got = tokens[i] if i < len(tokens) else "<EOF>"
                return raw, f"第 {j+1} 行与正文不一致：期望 {cell}，实得 {got}"
            i += 1
    return raw, ""


def verify_wechat_image(e: dict) -> tuple[bytes, str]:
    """校方微信：账号自证 + 总量锚点 + 图片在原文 + OCR 行序校验。"""
    raw_html = fetch(e["evidence_url"])
    text = compact(raw_html.decode("utf-8", "ignore"))
    for marker in (e["school"], str(e["year"]),
                   e.get("account_marker", e["account_or_site"]),
                   e["total_marker"]):
        if marker not in text:
            return raw_html, f"微信正文缺少锚点：{marker}"
    if e["image_url"] not in html.unescape(
            raw_html.decode("utf-8", "ignore")):
        return raw_html, "计划表图片不在该篇官方原文里"

    raw_img = fetch(e["image_url"])
    if not raw_img.startswith((b"\x89PNG", b"\xff\xd8\xff")):
        return raw_img, "计划表附件不是图片"
    fp = ROOT / e["local_image"]
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_bytes(raw_img)
    # 微信表格是 1-bit / 调色板 PNG；OpenCV 会把 PIL 的 bool 数组读成 bool，
    # 必须先统一成 3 通道，否则 RapidOCR 在 cvtColor 处静默崩。
    from PIL import Image
    im = Image.open(fp)
    if im.mode not in ("RGB", "RGBA"):
        im.convert("RGB").save(fp)

    from rapidocr_onnxruntime import RapidOCR
    result, _ = RapidOCR()(str(fp))
    ocr_text = " ".join(x[1] for x in (result or []))
    good, why = names_in_order(ocr_text, e["rows"])
    return raw_img, "" if good else f"OCR 行序校验失败：{why}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    catalog = json.loads(TOPIC_CATALOG.read_text(encoding="utf-8"))
    catalog_year = int(catalog["year"])
    catalog_names = {x["school_name"] for x in catalog["sources"]}
    con = sqlite3.connect(DB)
    from charter_extract import build_matcher
    matcher = build_matcher(con)

    passed = 0
    for e in manifest["entries"]:
        name, year = e["school"], int(e["year"])
        print(f"== {name} {year}")
        if year != catalog_year or name not in catalog_names:
            print("   × 不在考试院 2026 官方目录里，拒收")
            continue
        counts = [int(r["plan_count"]) for r in e["rows"]]
        if not counts or any(c <= 0 for c in counts):
            print("   × 计划数非法")
            continue
        if sum(counts) != int(e["official_total"]):
            print(f"   × 转录合计 {sum(counts)} ≠ 官方 {e['official_total']}")
            continue

        if e["evidence_type"] == "browser_text":
            raw, err = verify_browser_text(e)
        elif e["evidence_type"] == "wechat_image":
            raw, err = verify_wechat_image(e)
        else:
            raw, err = b"", f"未知证据类型：{e['evidence_type']}"
        if err:
            print(f"   × {err}")
            continue

        school_id = g.match_school(matcher, name)
        if not school_id:
            print("   × 学校主数据匹配失败，拒收")
            continue
        print(f"   ✓ {len(counts)} 行 / {sum(counts)} = 官方 {e['official_total']}"
              f"；证据 {len(raw)} 字节；{e['account_or_site']}")

        # 目录专业预置映射：G-06 只存专业名，写回前先确认能落到已入库的
        # core_major，避免未来计划导入时另造同名专业。只读，不改库。
        catalog_only = []
        for row in e["rows"]:
            hit = resolve_catalog_major(row["major_name"])
            if hit and hit.get("status") == "inserted":
                catalog_only.append(f"{row['major_name']}→{hit['major_id']}")
        if catalog_only:
            print("   · 官方目录专业（已预置 major_id）: "
                  + ", ".join(catalog_only[:5]))

        if args.apply:
            n = g.write_one(
                con, year, g.TOPICS[year],
                {"school_name": name, "charter_url": e["charter_url"]},
                e["rows"], "校方官方证据（总量 + 行序双验）", "ok",
                str((ROOT / e.get("local_image", e.get("local_text"))).relative_to(ROOT)),
                hashlib.sha256(raw).hexdigest(), school_id)
            if n != len(counts):
                raise SystemExit(f"写回行数异常：{name} {n} != {len(counts)}")
        passed += 1

    if args.apply:
        con.commit()
    print(f"\n通过校验 {passed}/{len(manifest['entries'])}"
          + ("（已写入）" if args.apply else "（干跑）"))
    con.close()
    return 0 if passed == len(manifest["entries"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
