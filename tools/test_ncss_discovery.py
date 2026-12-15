"""BB82：NCSS 专题页发现清单的分省解析回归。

2026-12-15 首版把「省份导航锚文本」当成当前省份，导致 365 条 2023
链接全被标成最后一个省（新疆）。这里用两个合成页面钉住两种版式。
只读，不访问网络、不写 DB。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from ncss_discovery import parse_index  # noqa: E402

FAILS: list[str] = []


def ok(cond: bool, msg: str) -> None:
    if not cond:
        FAILS.append(msg)
        print("FAIL", msg)


def main() -> int:
    # 2023：所有省份导航在顶部，数据块按顺序对应省份
    nav = "".join(f'<h3><a href="#" onclick="return false">{p}</a></h3>'
                  for p in ("北京", "天津", "新疆"))
    html_2023 = nav + (
        '<div class="school clearfix">'
        '<a href="https://job.ustb.edu.cn/a.htm" target="_blank">北京科技大学</a>'
        '<a href="/relative.htm">相对链接不算</a></div>'
        '<div class="school clearfix">'
        '<a href="https://www.tju.edu.cn/b.pdf">天津大学</a></div>'
        '<div class="school clearfix">'
        '<a href="https://www.hebu.edu.cn/c.htm">河北大学</a></div>')
    rows = parse_index(html_2023, 2023)
    ok(len(rows) == 3, f"2023 应取 3 条外链，实际 {len(rows)}")
    ok([r["province"] for r in rows] == ["北京", "天津", "河北"],
       f"2023 省份错标：{[r['province'] for r in rows]}")
    ok(rows[1]["edu_cn"] and rows[0]["edu_cn"], "edu.cn 判定错误")

    # 2024：每省一个 class="province" id=...
    html_2024 = (
        '<div class="province" id="北京"><div class="province-name">北京</div>'
        '<a href="https://xxgk.bwu.edu.cn/info/1.htm">北京物资学院</a></div>'
        '<div class="province" id="天津"><div class="province-name">天津</div>'
        '<div pdfsrc="/x.pdf"><a target="_blank" '
        'href="https://mp.weixin.qq.com/s/abc">北京邮电大学</a></div></div>')
    rows2 = parse_index(html_2024, 2024)
    ok([r["province"] for r in rows2] == ["北京", "天津"],
       f"2024 省份错标：{[r['province'] for r in rows2]}")
    ok([r["school"] for r in rows2] == ["北京物资学院", "北京邮电大学"],
       "2024 校名解析错误")
    ok(not rows2[1]["edu_cn"], "微信链接不应判为 edu.cn")

    # 同一链接重复出现不能重复计数
    dup = ('<div class="province" id="浙江">'
           '<a href="https://www.zju.edu.cn/a.htm">浙江大学</a>'
           '<a href="https://www.zju.edu.cn/a.htm">浙江大学</a></div>')
    ok(len(parse_index(dup, 2024)) == 1, "重复链接应去重")

    print(f"\n合计 8 项，失败 {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
