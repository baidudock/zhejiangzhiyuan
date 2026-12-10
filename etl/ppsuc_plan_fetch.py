#!/usr/bin/env python3
"""G-22 中国人民公安大学 招生计划采集（官方站内 ajax）。

背景：公大招生网 zszx.ppsuc.edu.cn 首页可访问，但计划数据是 JS 动态渲染。
接口 `f/ajax_zsjh` 需要三件套才不返 403：
  ① Cookie 会话（先打一次 ajax_get_csrfToken）
  ② Csrf-Token 请求头（值取 ajax_get_csrfToken 返回 data 的第一段）
  ③ Origin + X-Requested-With 头
缺 ③ 时服务端直接回 403「页面不存在」，看起来像路径错了，实际是风控。

用法：
    python etl/ppsuc_plan_fetch.py --province 浙江 --year 2026
    python etl/ppsuc_plan_fetch.py --province 浙江 --year 2026 --save
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "data" / "police" / "web"
JAR = ROOT / ".tmp" / "ppsuc_cookies.txt"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
BASE = "https://zszx.ppsuc.edu.cn/f/"
REFERER = "https://zszx.ppsuc.edu.cn/static/front/ppsuc/basic/html_web/zsjh.html"

# 公大的「类型」维度：公安专业分男女，非公安专业不分性别
CATEGORIES = [("公安专业", "男"), ("公安专业", "女"), ("非公安专业", "不限性别")]


def _post(path: str, data: dict | None = None, token: str | None = None) -> str:
    args = ["curl", "-s", "-m", "30", "-c", str(JAR), "-b", str(JAR),
            "-X", "POST", "-A", UA,
            "-H", f"Referer: {REFERER}",
            "-H", "Origin: https://zszx.ppsuc.edu.cn",
            "-H", "X-Requested-With: XMLHttpRequest",
            "-H", f"X-Requested-Time: {int(time.time() * 1000)}"]
    if token:
        args += ["-H", f"Csrf-Token: {token}"]
    for k, v in (data or {}).items():
        args += ["--data-urlencode", f"{k}={v}"]
    args.append(f"{BASE}{path}?ts={int(time.time() * 1000)}")
    r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8")
    return r.stdout


def get_token() -> str:
    raw = _post("ajax_get_csrfToken", {"n": 3})
    try:
        return json.loads(raw)["data"].split(",")[0]
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"取 Csrf-Token 失败：{raw[:200]}") from exc


def fetch_plan(province: str, year: str) -> dict:
    JAR.parent.mkdir(exist_ok=True)
    if JAR.exists():
        JAR.unlink()
    token = get_token()
    books = []
    for zslx, sex in CATEGORIES:
        raw = _post("ajax_zsjh",
                    {"ssmc": province, "zsnf": year, "klmc": "综合改革",
                     "sex": sex, "zslx": zslx, "campus": ""}, token)
        try:
            res = json.loads(raw)
        except json.JSONDecodeError:
            raise RuntimeError(f"{zslx}/{sex} 返回非 JSON：{raw[:200]}")
        if res.get("state") != 1:
            raise RuntimeError(f"{zslx}/{sex} 接口报错：{res.get('msg')}")
        data = res["data"]
        total = (data.get("zsjhTotal") or [{}])[0]
        rows = data.get("zsjhList") or []
        books.append({
            "category": zslx, "gender": sex,
            "total": total.get("zsjhs"), "rows": rows,
        })
    return {"province": province, "year": year, "books": books}


def to_major_rows(payload: dict) -> list[dict]:
    """把三类合并成统一的专业行（专业名、性别、计划、选考、学费、批次）。"""
    out = []
    for book in payload["books"]:
        for r in book["rows"]:
            out.append({
                "enroll_name": r.get("zydhmc") or r.get("zymc"),
                "major_code": r.get("zydm") or "",
                "category": book["category"],
                "gender": book["gender"],
                "subject_req": r.get("xkkm") or "",
                "batch": r.get("zycc") or "",
                "plan": r.get("zsjhs") or 0,
                "tuition": r.get("zyxf") or "",
                "years": r.get("zyxz") or "",
                "remarks": r.get("remarks") or "",
            })
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--province", default="浙江")
    ap.add_argument("--year", default="2026")
    ap.add_argument("--save", action="store_true", help="写入 data/police/web/ppsuc_<省>_<年>.json")
    args = ap.parse_args()

    payload = fetch_plan(args.province, args.year)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"ppsuc_{args.province}_{args.year}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8")

    rows = to_major_rows(payload)
    print(f"{args.province} {args.year}：{len(rows)} 个专业行")
    for b in payload["books"]:
        s = sum(x["plan"] for x in rows
                if x["category"] == b["category"] and x["gender"] == b["gender"])
        flag = "OK" if s == b["total"] else f"≠{b['total']}"
        print(f"  {b['category']:<8}{b['gender']:<6}概况 {b['total']:>4}  "
              f"专业合计 {s:>4}  {flag}  行数 {len(b['rows'])}")
    grand = sum(x["plan"] for x in rows)
    print(f"  合计 {grand}")
    for x in rows:
        print(f"    {x['enroll_name']:<34}{x['gender']:<4}{x['plan']:>3}  "
              f"{x['batch']:<8}{x['subject_req'][:24]}")
    if args.save:
        print(f"已写入 {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
