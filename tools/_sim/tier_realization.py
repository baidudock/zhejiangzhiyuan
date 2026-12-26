#!/usr/bin/env python3
"""档位行级兑现率 & 把握度分桶校准核对（2026 回测，只读不写库）。

回答两个配额之外的问题：
1) 冲/稳/保各档**每一行**在 2026 实际投档中「能录」的比例是多少（按位次段分层）？
2) 推荐表给出的「相对把握度 prob_pct」分桶后，实际兑现率与名义把握度差多少？
   （用 8/34/38 现行默认配额；并把 16/32/32 的冲档也一并跑一遍，看冲配额放大到 16 后
    多出来的冲行兑现率是多少。）
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "_sim"))
import volunteer_recommend as R  # noqa: E402
import profiles100 as P  # noqa: E402


def bucket(prob_pct: int) -> str:
    if prob_pct < 50:
        return "<50%"
    if prob_pct < 75:
        return "50–75%"
    if prob_pct < 95:
        return "75–95%"
    return "≥95%"


def main() -> int:
    con = sqlite3.connect(f"file:{P.DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    actual = P.load_actual(con)
    profiles = P.make_profiles(len(P.BANDS))

    groups: dict[tuple, list[dict]] = {}
    for p in profiles:
        groups.setdefault((tuple(p["subjects"]), p["gender"]), []).append(p)

    stat: dict[tuple, list[int]] = {}          # (配额, 段, 档) -> [行数, 可录行数, prob和, 可录prob和]
    bstat: dict[str, list[int]] = {}           # 把握度桶 -> [行数, 可录行数, prob和, 可录prob和]
    bstat_c: dict[str, list[int]] = {}         # 把握度桶（仅冲行） -> 同上

    for gi, (key, profs) in enumerate(groups.items(), 1):
        for p in profs:
            for qname in ("8/34/38", "16/32/32"):
                quota = dict(dict(P.QUOTAS)[qname])
                res = R.recommend(
                    con, rank=p["rank"], subjects=p["subjects"], gender=p["gender"],
                    interests=p["interests"], provinces=p["provinces"], cities=p["cities"],
                    quota=quota)
                tpos: dict[str, int] = {}
                for r in res["rows"]:
                    tpos[r["tier"]] = tpos.get(r["tier"], 0) + 1
                    mr = actual.get(r["program_id"])
                    ok = 1 if (mr is not None and mr >= p["rank"]) else 0
                    k = (qname, p["band"], r["tier"])
                    s = stat.setdefault(k, [0, 0, 0.0, 0.0])
                    s[0] += 1
                    s[1] += ok
                    s[2] += r["prob_pct"]
                    s[3] += ok * r["prob_pct"]
                    # 冲档内部位置：第 1–8 个 vs 第 9–16 个（看配额放大后边际质量）
                    if r["tier"] == "冲":
                        pos_key = (qname, "1-8" if tpos["冲"] <= 8 else "9-16")
                        ts = stat.setdefault(pos_key, [0, 0, 0.0, 0.0])
                        ts[0] += 1
                        ts[1] += ok
                        ts[2] += r["prob_pct"]
                        ts[3] += ok * r["prob_pct"]
                    if qname == "8/34/38":
                        for table, key2 in ((bstat, bucket(r["prob_pct"])),):
                            t = table.setdefault(key2, [0, 0, 0.0, 0.0])
                            t[0] += 1
                            t[1] += ok
                            t[2] += r["prob_pct"]
                            t[3] += ok * r["prob_pct"]
                        if r["tier"] == "冲":
                            t = bstat_c.setdefault(bucket(r["prob_pct"]), [0, 0, 0.0, 0.0])
                            t[0] += 1
                            t[1] += ok
                            t[2] += r["prob_pct"]
                            t[3] += ok * r["prob_pct"]
        print(f"[{gi}/{len(groups)}] done", flush=True)

    out = {"tier_slot": [], "prob_bucket": {}, "prob_bucket_chase": {}}
    print("\n== 档位行级兑现率（可录行数 / 行数 = 兑现率） ==")
    for qname in ("8/34/38", "16/32/32"):
        print(f"-- {qname}")
        for b in range(1, len(P.BANDS) + 1):
            line = []
            for t in ("冲", "稳", "保"):
                s = stat.get((qname, b, t), [0, 0, 0, 0])
                rate = round(100 * s[1] / s[0], 1) if s[0] else None
                avg_p = round(s[2] / s[0], 1) if s[0] else None
                line.append(f"{t}:{s[1]}/{s[0]}={rate}%（均把握度{avg_p}）")
                out["tier_slot"].append({"quota": qname, "band": b, "tier": t,
                                         "rows": s[0], "ok": s[1], "rate_pct": rate,
                                         "mean_prob_pct": avg_p})
            print(f"  段{b:2d} {P.BANDS[b-1][2]:14s} " + " | ".join(line))

    print("\n== 把握度分桶兑现率（8/34/38 全部行） ==")
    for k in ("<50%", "50–75%", "75–95%", "≥95%"):
        s = bstat.get(k, [0, 0, 0, 0])
        if s[0]:
            print(f"  {k:8s} n={s[0]:5d} 兑现率={100*s[1]/s[0]:.1f}% 名义均把握度={s[2]/s[0]:.1f}%")
            out["prob_bucket"][k] = {"n": s[0], "rate_pct": round(100 * s[1] / s[0], 1),
                                     "mean_prob_pct": round(s[2] / s[0], 1)}
    print("\n== 把握度分桶兑现率（8/34/38 仅冲档行） ==")
    for k in ("<50%", "50–75%", "75–95%", "≥95%"):
        s = bstat_c.get(k, [0, 0, 0, 0])
        if s[0]:
            print(f"  {k:8s} n={s[0]:5d} 兑现率={100*s[1]/s[0]:.1f}% 名义均把握度={s[2]/s[0]:.1f}%")
            out["prob_bucket_chase"][k] = {"n": s[0], "rate_pct": round(100 * s[1] / s[0], 1),
                                          "mean_prob_pct": round(s[2] / s[0], 1)}

    print("\n== 冲档内部第 1–8 位 vs 第 9–16 位 ==")
    out["chase_pos"] = []
    for qname in ("8/34/38", "16/32/32"):
        for pk in ("1-8", "9-16"):
            s = stat.get((qname, pk), [0, 0, 0, 0])
            if s[0]:
                print(f"  {qname} 冲第{pk:4s} n={s[0]:5d} 兑现率={100*s[1]/s[0]:.1f}% 名义均把握度={s[2]/s[0]:.1f}%")
                out["chase_pos"].append({"quota": qname, "pos": pk, "n": s[0],
                                         "rate_pct": round(100 * s[1] / s[0], 1),
                                         "mean_prob_pct": round(s[2] / s[0], 1)})
    out_path = ROOT / "output" / "sim100_tier_realization.json"
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n输出：{out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
