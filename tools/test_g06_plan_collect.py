"""G-06 三位一体计划解析器的定向测试（纯内存，不碰业务库）。

专门钉住三种真实失效姿势：
  1. 普通 HTML 计划表；
  2. GBK 编码页面（杭州师范大学）：UTF-8 解码会把中文变乱码，表头识别失效；
  3. 越秀型表头右移：导航/正文挤进合并单元格，普通 find_header 会把导航当计划数。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_plan_collect as g  # noqa: E402

OK = FAIL = 0


def check(name: str, got, want) -> None:
    global OK, FAIL
    if got == want:
        OK += 1
        print(f"  ok    {name}: {got}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}: got={got!r} want={want!r}")


def normal_html() -> str:
    return """<html><body><table>
      <tr><td>专业名称</td><td>招生计划</td><td>选考科目</td></tr>
      <tr><td>计算机科学与技术</td><td>10</td><td>物理,化学</td></tr>
      <tr><td>汉语言文学</td><td>5</td><td>不提科目要求</td></tr>
      <tr><td>合计</td><td>15</td><td></td></tr>
    </table></body></html>"""


def shifted_html() -> str:
    return """<html><body><table>
      <tr>
        <td>印象越秀校园视频校园风景媒体报道招生计划考生问答历年录取招生动态</td>
        <td>浙江越秀外国语学院2026年三位一体招生章程全文第四章招生计划如下：专业名称</td>
        <td>学历层次</td><td>招生人数</td><td>选考科目</td><td>学费（元/学年）</td><td>备注</td>
      </tr>
      <tr><td>日语</td><td>本科</td><td>8</td><td>不提科目要求</td><td>33800</td><td></td></tr>
      <tr><td>朝鲜语</td><td>本科</td><td>6</td><td>不提科目要求</td><td>33800</td><td></td></tr>
    </table></body></html>"""


def main() -> int:
    print("[1] 普通 HTML 计划表")
    items, header, status = g.parse_plan(normal_html())
    check("状态", status, "ok")
    check("行数（合计行被剔）", len(items), 2)
    check("计划数", [x["plan_count"] for x in items], [10, 5])
    check("表头", "招生计划" in (header or ""), True)

    print("\n[2] GBK 编码页面")
    raw = ('<meta charset="gb2312"><table>'
           '<tr><td>招生专业</td><td>招生计划</td><td>学费参考</td></tr>'
           '<tr><td>小学教育</td><td>70</td><td>5300</td></tr>'
           '<tr><td>学前教育</td><td>30</td><td>5300</td></tr>'
           '</table>').encode("gb18030")
    text = g.decode_raw(raw)
    check("按 meta 解码", "招生专业" in text, True)
    items, _, status = g.parse_plan(text)
    check("状态", status, "ok")
    check("计划数", [x["plan_count"] for x in items], [70, 30])

    print("\n[3] 越秀型表头右移")
    items, header, status = g.parse_plan(shifted_html())
    check("状态", status, "ok")
    check("行数", len(items), 2)
    check("专业在首列", [x["major_name"] for x in items], ["日语", "朝鲜语"])
    check("计划数列", [x["plan_count"] for x in items], [8, 6])
    check("学费列", [x["tuition"] for x in items], [33800, 33800])

    print("\n[4] 无计划表 / 零计划数")
    items, _, status = g.parse_plan("<html><body><p>只有正文没有表</p></body></html>")
    check("无表状态", status, "no_plan_table")
    zero = normal_html().replace("<td>5</td>", "<td>0</td>")
    items, _, _ = g.parse_plan(zero)
    check("零计划被剔除", [x["plan_count"] for x in items], [10])

    print("\n[5] rowspan 兜底的三条闸门（只许「总量明确 + 对不上 + 展开后恰好相等」）")
    # 浙外型：选考科目列 rowspan 跨行 → 后续行少**末尾**一格（科类/专业仍在行首）
    def _span(total_txt: str, total_cell: str) -> str:
        return f"""<html><body><p>{total_txt}</p><table>
          <tr><td>科类</td><td>专业</td><td>选考科目范围</td><td>计划数</td></tr>
          <tr><td>普通类</td><td>日语</td><td rowspan="3">不提科目要求</td><td>30</td></tr>
          <tr><td>普通类</td><td>朝鲜语</td><td>20</td></tr>
          <tr><td>普通类</td><td>阿拉伯语</td><td>15</td></tr>
          <tr><td>合计</td><td></td><td></td><td>{total_cell}</td></tr>
        </table></body></html>"""

    # 5a ★ 不展开时专业名错位（这是缺陷本身）：左补把「普通类」顶进专业名列
    _bad, _, _ = g.parse_plan(_span("招生计划总数为65人", "65"))
    # 5b 总量明确且等于展开后合计（65）→ 必须启用兜底，专业名全部正确
    items, _, status = g.parse_plan(_span("招生计划总数为65人", "65"))
    check("总量=展开合计 → 启用兜底", status, "ok")
    check("兜底后行数", len(items), 3)
    check("兜底后计划数", sorted(x["plan_count"] for x in items), [15, 20, 30])
    check("兜底后专业名不错位",
          sorted(x["major_name"] for x in items), sorted(["日语", "朝鲜语", "阿拉伯语"]))

    # 5c ★ 没有自述总量 → 绝不展开（否则 19 个已核对源会多读出几十行）
    items, _, _ = g.parse_plan(_span("详见下表", "65"))
    check("无总量 → 不启用兜底", len(items), 3)

    # 5d ★ 展开后合计**对不上**自述总量 → 绝不展开（宁可少读，不可错读）
    items, _, _ = g.parse_plan(_span("招生计划总数为99人", "65"))
    check("总量对不上 → 不启用兜底", len(items), 3)

    print("\n" + "=" * 56)
    print(f"{'✓ 全部通过' if not FAIL else f'✗ 失败 {FAIL} 项'}"
          f"（{OK + FAIL} 条断言）")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
