"""从考试院文章页抓取第一个附件并下载。用法: python fetch_art.py <文章URL> <输出文件名>"""
import re, subprocess, sys, urllib.request

url, out = sys.argv[1], sys.argv[2]
req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
h = urllib.request.urlopen(req, timeout=40).read().decode("utf-8", "ignore")
links = re.findall(r'href="([^"]*(?:\.(?:xls|xlsx|pdf|rar|zip)|downfile\.jsp)[^"]*)"', h, re.I)
if not links:
    print("NO FILE", url)
    sys.exit(1)
for l in links:
    print("cand:", l[:150])
u = links[0] if links[0].startswith("http") else "https://www.zjzs.net" + links[0]
subprocess.run(["curl", "-sSL", "--max-time", "300", "-A", "Mozilla/5.0", "-o", out, u], check=True)
print("saved", out)
