import sqlite3, sys, json
sys.path.insert(0, 'etl')
import volunteer_recommend as R
con = sqlite3.connect('data/gaokao.db'); con.row_factory = sqlite3.Row

PROFILES = [
 {"id":1,"rank":5800,"subjects":("物理","化学","技术"),"gender":"女",
  "interests":["计算机","大数据","人工智能","互联网金融","临床医学"],
  "provinces":R.NEAR_PROVINCES,"cities":R.FAR_CITIES,"tag":"5800 女 物化技 近程+四城"},
 {"id":2,"rank":12000,"subjects":("物理","化学","生物"),"gender":"男",
  "interests":["人工智能","计算机"],
  "provinces":(),"cities":("上海","南京","杭州"),"tag":"12000 男 物化生 沪宁杭"},
 {"id":3,"rank":3000,"subjects":("物理","化学","生物"),"gender":"女",
  "interests":["临床医学"],
  "provinces":(),"cities":(),"tag":"3000 女 物化生 只临床 不限地域"},
 {"id":4,"rank":45000,"subjects":("物理","化学","技术"),"gender":"男",
  "interests":["计算机","大数据"],
  "provinces":R.NEAR_PROVINCES,"cities":(),"tag":"45000 男 物化技 近程"},
 {"id":5,"rank":8000,"subjects":("物理","化学","地理"),"gender":"男",
  "interests":["大数据","人工智能"],
  "provinces":("浙江",),"cities":(),"tag":"8000 男 物化地 浙江"},
 {"id":6,"rank":25000,"subjects":("物理","技术","地理"),"gender":"女",
  "interests":["计算机","互联网金融"],
  "provinces":(),"cities":("北京","广州","深圳"),"tag":"25000 女 物技地 北上广深"},
 {"id":7,"rank":60000,"subjects":("物理","化学","生物"),"gender":"女",
  "interests":["临床医学","大数据"],
  "provinces":(),"cities":("南京","杭州","苏州"),"tag":"60000 女 物化生 江浙"},
 {"id":8,"rank":1500,"subjects":("物理","化学","技术"),"gender":"男",
  "interests":["计算机","人工智能"],
  "provinces":(),"cities":("北京","杭州","上海"),"tag":"1500 男 物化技 北杭沪"},
 {"id":9,"rank":90000,"subjects":("物理","化学","生物"),"gender":"男",
  "interests":["大数据","人工智能"],
  "provinces":(),"cities":(),"tag":"90000 男 物化生 不限"},
 {"id":10,"rank":3500,"subjects":("物理","化学","生物"),"gender":"女",
  "interests":["临床医学","计算机"],
  "provinces":R.NEAR_PROVINCES,"cities":("北京","成都"),"tag":"3500 女 物化生 近程+京蓉"},
]

def run(p, **kw):
    return R.recommend(con, rank=p["rank"], subjects=p["subjects"], gender=p["gender"],
                       interests=p["interests"], provinces=p["provinces"], cities=p["cities"], **kw)

if __name__ == "__main__":
    out = []
    for p in PROFILES:
        res = run(p)
        rows = res["rows"]
        real = {}
        for r in rows:
            a = con.execute("select min_rank, min_score from admit_record where program_id=? and year=2026 and batch='一段'", (r["program_id"],)).fetchone()
            real[r["program_id"]] = (a["min_rank"] if a else None, a["min_score"] if a else None)
        hit = None
        for r in rows:
            mr = real[r["program_id"]][0]
            if mr is not None and mr >= p["rank"]:
                hit = r; break
        rec = {"id": p["id"], "tag": p["tag"], "rank": p["rank"], "total": res["total"],
               "hit_no": hit["no"] if hit else None,
               "hit_tier": hit["tier"] if hit else None,
               "hit_school": hit["school"] if hit else None,
               "hit_major": hit["major"] if hit else None,
               "hit_real_rank": real[hit["program_id"]][0] if hit else None,
               "hit_real_score": real[hit["program_id"]][1] if hit else None,
               "hit_pred": hit["pred"] if hit else None,
               "hit_prob": hit["prob_pct"] if hit else None,
               "tiers": res["summary"]["by_tier"],
               "by_family": res["summary"]["by_family"],
               "no_2026": sum(1 for r in rows if real[r["program_id"]][0] is None),
               "n": res["total"]}
        out.append(rec)
        print(rec, flush=True)
    json.dump(out, open('output/sim10_baseline.json','w',encoding='utf-8'), ensure_ascii=False, indent=1)
