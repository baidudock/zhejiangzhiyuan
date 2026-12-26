#!/usr/bin/env python3
"""落盘 100 画像 × 6 配额的全部推荐行（含每行 2026 实际位次、预测来源），供压力测试复算。

只读不写库。输出 output/sim100_all_rows.json：
  records: [{profile_id, band, rank, quota_name, quota, total, tier_pool, rows:[...]}]
  rows 元素: program_id, no, tier, tier_idx, pred, prob, score, safety, proxy_kind, ratio, actual
  proxy_kind: 'none'（非代理）/ 'fixed'（代理已用往年位次校正，pred=往年位次）/ 'peer'（纯 peer 代理，无自身往年位次）
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools/_sim"))
import volunteer_recommend as R  # noqa: E402
import profiles100 as P  # noqa: E402


def proxy_kind(src: str) -> str:
    if src.startswith("往年实际位次"):
        return "fixed"
    if src.startswith("代理预测"):
        return "peer"
    return "none"


def main() -> int:
    con = sqlite3.connect(f"file:{P.DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    actual = P.load_actual(con)
    profiles = P.make_profiles(len(P.BANDS))
    groups: dict[tuple, list[dict]] = {}
    for p in profiles:
        groups.setdefault((tuple(p["subjects"]), p["gender"]), []).append(p)

    t0 = time.time()
    out = []
    for gi, (k, ps) in enumerate(groups.items(), 1):
        for p in ps:
            for qname, quota in P.QUOTAS:
                res = R.recommend(
                    con, rank=p["rank"], subjects=p["subjects"], gender=p["gender"],
                    interests=p["interests"], provinces=p["provinces"], cities=p["cities"],
                    quota=dict(quota))
                tp = res["summary"]["shortfall"].get("tier_pool") or {}
                tpos: dict[str, int] = {}
                rows = []
                for r in res["rows"]:
                    tpos[r["tier"]] = tpos.get(r["tier"], 0) + 1
                    rows.append({
                        "program_id": r["program_id"], "no": r["no"], "tier": r["tier"],
                        "tier_idx": tpos[r["tier"]], "pred": r["pred"], "prob": r["prob_pct"],
                        "score": r["score_total"], "safety": r["safety"],
                        "pk": proxy_kind(r["forecast_src"]),
                        "ratio": round(p["rank"] / r["pred"], 4) if r["pred"] else None,
                        "actual": actual.get(r["program_id"]),
                    })
                out.append({
                    "profile_id": p["id"], "band": p["band"], "band_label": p["band_label"],
                    "rank": p["rank"], "region": p["region_label"],
                    "interest_pattern": p["interest_pattern"],
                    "quota_name": qname, "quota": dict(quota), "total": res["total"],
                    "tier_pool": {t: tp.get(t, 0) for t in ("冲", "稳", "保")},
                    "rows": rows,
                })
        print(f"group {gi}/{len(groups)} done ({time.time() - t0:.0f}s)", flush=True)

    dst = ROOT / "output" / "sim100_all_rows.json"
    dst.write_text(json.dumps({"records": out}, ensure_ascii=False), encoding="utf-8")
    print(f"输出：{dst} 记录数 {len(out)} 耗时 {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
