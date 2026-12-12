"""诊断：打印 bad_nums 的行（数字尾巴个数越界）。"""
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent.parent
year = sys.argv[1] if len(sys.argv) > 1 else "2025"

r = PdfReader(str(ROOT / "data" / "raw" / "plan" / f"rec{year}_new.pdf"))
cnt = Counter()
show = 0
for i in range(len(r.pages)):
    for line in (r.pages[i].extract_text() or "").splitlines():
        raw = line.rstrip()
        if not raw.strip() or not raw.startswith("\u3000"):
            continue
        s = unicodedata.normalize("NFKC", raw).strip()
        m = re.match(r"^(.+?)\s+((?:\d+\s+)*\d+)$", s)
        if not m:
            continue
        n = len(m.group(2).split())
        if 2 <= n <= 7:
            continue
        cnt[n] += 1
        if show < 30:
            print(f"p{i + 1} n={n} {s!r}")
            show += 1
print("分布", dict(cnt))
