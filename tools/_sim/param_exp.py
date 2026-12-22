import sys, json, math
sys.path.insert(0, 'etl'); sys.path.insert(0, 'tools/_sim')
import profiles10 as P
import volunteer_recommend as R

def real_rank(pid):
    a = P.con.execute("select min_rank from admit_record where program_id=? and year=2026 and batch=?", (pid, "一段")).fetchone()
    return a["min_rank"] if a and a["min_rank"] is not None else None

_cache = {}
def rr(pid):
    if pid not in _cache: _cache[pid] = real_rank(pid)
    return _cache[pid]

def simulate(rank, rows):
    hit = None; n_ok = 0; n_with = 0
    for r in rows:
        m = rr(r["program_id"])
        if m is None: continue
        n_with += 1
        if m >= rank and hit is None: hit = r
        if m >= rank: n_ok += 1
    return hit, n_ok, n_with

def run(quota=None, safe_ratio=None, chase_floor=None, tail_safe=None, per_school=None, label=""):
    out = []
    for p in P.PROFILES:
        kw = {}
        if quota: kw["quota"] = quota
        if tail_safe is not None: kw["tail_safe"] = tail_safe
        res = P.run(p, **kw)
        rows = res["rows"]
        hit, n_ok, n_with = simulate(p["rank"], rows)
        out.append(dict(id=p["id"], rank=p["rank"], total=res["total"],
                        tiers=res["summary"]["by_tier"],
                        hit_no=hit["no"] if hit else None,
                        hit_tier=hit["tier"] if hit else None,
                        hit_school=hit["school"] if hit else None,
                        hit_pred=hit["pred"] if hit else None,
                        n_ok=n_ok, n_with=n_with,
                        cand=res["summary"]["candidate_count"]))
    return out

def summ(out):
    tot = sum(x["total"] for x in out)
    ok = sum(x["n_ok"] for x in out)
    hit_t = {}
    for x in out:
        hit_t[x["hit_tier"]] = hit_t.get(x["hit_tier"], 0) + 1
    return dict(total=tot, ok=ok, hit_tiers=hit_t,
                avg_hit_no=round(sum(x["hit_no"] for x in out if x["hit_no"]) / max(1, sum(1 for x in out if x["hit_no"])), 1),
                under=sum(1 for x in out if x["total"] < 80))

if __name__ == "__main__":
    base = run()
    print("BASE", summ(base))
    print(json.dumps(base, ensure_ascii=False))
