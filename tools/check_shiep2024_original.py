"""上海电力大学 2024 就业报告原件核对（只读，不写库）。

三件事：
1) 校方附件 PDF 与本地缓存副本的 sha256 是否一致（证明缓存即原件）；
2) 上海电力 2024 与浙财 2024（8/31 快照、25.21 已采信）口径句的位置关系对比；
3) 上海电力 2023 届报告的口径惯例（文本层完整，可作同校对照）。
"""
import hashlib
import re
import sqlite3
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "data" / "employment" / "reports"
ATTACH = ("https://xxgk.shiep.edu.cn/_upload/article/files/75/4a/"
          "24684898472c8756be555c5dd39f/2fe91318-b673-4997-9d2c-8835b8f81953.pdf")


def flat(p: Path) -> str:
    return re.sub(r"\s+", "", p.read_text(encoding="utf-8"))


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


print("=" * 78)
print("1) 附件原件 vs 本地缓存 sha256")
local = (REPORTS / "上海电力大学_2024.pdf").read_bytes()
print("  local  sha256:", sha(local), len(local), "bytes")
try:
    req = urllib.request.Request(ATTACH, headers={"User-Agent": "Mozilla/5.0"})
    remote = urllib.request.urlopen(req, timeout=90).read()
    print("  remote sha256:", sha(remote), len(remote), "bytes")
    print("  IDENTICAL:", sha(local) == sha(remote))
except Exception as exc:  # noqa: BLE001
    print("  remote fetch failed:", exc)

print()
print("=" * 78)
print("2) 口径句 vs 目标值 的位置关系")
CUT = re.compile(r"(?:截至|截止到|数据统计截止日期|数据期|统计截止)[^。；]{0,40}")
for name, val, scope in [
    ("上海电力大学_2024.txt", "3.86", "研究生境内升学率"),
    ("浙江财经大学_2024_34dbb861.txt", "25.21", "本科生国内升学率"),
]:
    p = REPORTS / name
    if not p.exists():
        print(f"  {name}: MISSING")
        continue
    s = flat(p)
    pos = s.find(val)
    print(f"\n  --- {name}  值 {val}（{scope}）@ {pos}")
    print("      报告含年终/12月31日/年底:", bool(re.search(r"年终|12月31日|年底", s)))
    for m in CUT.finditer(s):
        tag = "值前" if m.end() <= pos else ("值后" if m.start() >= pos else "跨值")
        dist = pos - m.end() if m.end() <= pos else m.start() - pos
        print(f"      [{tag} {dist:+6d}字] {s[m.start():m.end()][:80]}")
    # 章节标题（值所属的最近一级标题）
    heads = re.findall(r"[一二三四五六七八九十]、[^\d。；]{2,20}", s[: pos + 1])
    print("      值前最近章节:", heads[-1] if heads else "—")
    # 值所在句
    sst = max([s.rfind(x, 0, pos) for x in "。；;"]) + 1
    sen_end = min([e for e in [s.find(x, pos) for x in "。；;"] if e >= 0] or [len(s)])
    print("      值所在句:", s[sst:sen_end][:140])
    # 层次词 / 境内标签
    para = s[max(0, pos - 260): pos + 60]
    print("      层次词:", re.findall(r"本科毕业生|毕业研究生|研究生|专科生", para)[:4])
    print("      境内标签:", re.findall(r"国内升学率|境内升学率|国内深造率|境内升学", s[max(0, pos - 120): pos + 60]))

print()
print("=" * 78)
print("3) 上海电力 2023 届报告口径（文本层完整，同校对照）")
p = REPORTS / "上海电力大学_2023.txt"
if p.exists():
    s = flat(p)
    print("  chars:", len(s))
    print("  含年终/12月31日/年底:", bool(re.search(r"年终|12月31日|年底", s)))
    for m in list(CUT.finditer(s))[:10]:
        print("   DATE:", s[m.start():m.end()][:90])
    print("  境内升学率句:", re.findall(r"[^。；]{0,60}境内升学率[^。；]{0,50}", s)[:4])
    print("  落实率句:", re.findall(r"[^。；]{0,40}毕业去向落实率[^。；]{0,40}", s)[:5])
else:
    print("  MISSING")

print()
print("=" * 78)
print("4) DB 中上海电力相关行")
con = sqlite3.connect(ROOT / "data" / "gaokao.db")
con.row_factory = sqlite3.Row
rows = con.execute(
    "select s.name, m.grad_year, m.metric_code, m.level_scope, m.value_num, m.source_url"
    " from ref_employment_metric m join core_school s on s.school_id=m.school_id"
    " where s.name like '%电力%' order by s.name, m.grad_year").fetchall()
for r in rows:
    print("  ", dict(r))
print("  合计:", len(rows))
