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

    print("\n" + "=" * 56)
    print(f"{'✓ 全部通过' if not FAIL else f'✗ 失败 {FAIL} 项'}"
          f"（{OK + FAIL} 条断言）")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
