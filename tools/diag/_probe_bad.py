"""诊断：打印未被解析的行，定位失败模式。"""
import sys
import unicodedata
from collections import Counter
from pathlib import Path

from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
year = sys.argv[1] if len(sys.argv) > 1 else "2025"
lo = int(sys.argv[2]) if len(sys.argv) > 2 else 0
hi = int(sys.argv[3]) if len(sys.argv) > 3 else 9999

r = PdfReader(str(ROOT / "data" / "raw" / "plan" / f"rec{year}_new.pdf"))
bad = Counter()
samples = []
for i in range(len(r.pages)):
    for line in (r.pages[i].extract_text() or "").splitlines():
        raw = line.rstrip()
        if not raw.strip():
            continue
        if not raw.startswith("\u3000"):
            continue
        s = unicodedata.normalize("NFKC", raw).strip()
        # 复刻解析器正则
        import re
        m = re.match(r"^(.+?)\s+((?:\d+\s+)*\d+)$", s)
        if not m:
            bad["no_tail"] += 1
            if len(samples) < 40:
                samples.append((i + 1, "no_tail", s))
            continue
        nums = m.group(2).split()
        if not (2 <= len(nums) <= 7):
            bad[f"n{len(nums)}"] += 1
            if len(samples) < 80:
                samples.append((i + 1, f"n{len(nums)}", s))
print("失败模式", dict(bad))
for pg, kind, s in samples[lo:hi]:
    print(f"  p{pg} [{kind}] {s!r}")
