"""诊断：把计划图还原成「行带 × 列」网格（**中心归列**，不按重叠）。

为什么必须按中心归列：
  合并表头（城市名横跨若干子列）的文字框会横跨多条列线，
  按「相交」归列会把同一个值塞进好几列，看不出真实结构。

另外支持 ASCII 渲染，把版面直接打成字符画——
  判定「哪一列是计划列」「表头怎么合并」时，比看坐标更快。

用法：
  python tools/diag_g06_table.py <source_id> [attach_idx]
  python tools/diag_g06_table.py <source_id> [attach_idx] --ascii X0 X1 Y0 Y1
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_ocr_collect as g      # noqa: E402
import g06_plan_collect as gp    # noqa: E402
import plan_ocr as po            # noqa: E402
import plan_digit_reader as pdr  # noqa: E402

DB = ROOT / "data" / "gaokao.db"


def _ascii(im_path: Path, x0: int, x1: int, y0: int, y1: int) -> None:
    import numpy as np
    from PIL import Image
    im = Image.open(im_path).convert("L").crop((x0, y0, x1, y1))
    a = np.array(im)
    h, w = a.shape
    sx = max(1, w // 150)
    sy = max(1, h // 60)
    print(f"    ASCII art x[{x0},{x1}) y[{y0},{y1}) 缩放 {sx}x{sy}")
    for y in range(0, h, sy):
        line = []
        for x in range(0, w, sx):
            blk = a[y:y + sy, x:x + sx]
            line.append("#" if blk.min() < 160 else ("." if blk.min() < 220 else " "))
        print("    |" + "".join(line))


def main(sid: int, want_idx: int) -> None:
    con = sqlite3.connect(DB)
    row = con.execute("""SELECT year,school_name,charter_url,local_path
                          FROM g06_plan_source WHERE source_id=?""",
                       (sid,)).fetchone()
    con.close()
    year, name, url, local = row
    print(f"#{sid} {year} {name}")
    page = Path(local).read_bytes() if local else g.g.fetch(url)
    html = gp.decode_raw(page)
    js = "weixin.qq.com" in (url or "") or "mp.weixin" in (url or "")
    atts = g.discover_attachments(html, url or "", js)

    from rapidocr_onnxruntime import RapidOCR
    import numpy as np
    from PIL import Image
    ocr = RapidOCR()

    idx = 0
    for k, (au, kind) in enumerate(atts[:8]):
        try:
            fp, raw = g.cached_download(au, year, f"{sid}_{k}", False)
            if not g._is_plan_image(fp, raw, kind):
                continue
            paths = [fp]
            if kind == "pdf":
                if g.parse_pdf_text_plan(fp):
                    continue
                paths = po.pdf_to_images(fp, ROOT / "data" / "g06" / "attachments",
                                         f"{sid}_{k}")
            for p in paths:
                if not po.usable_image(p, min_w=420) and kind != "pdf":
                    continue
                if idx != want_idx:
                    idx += 1
                    continue
                idx += 1
                im = Image.open(p).convert("L")
                dark = np.array(im) < 160
                cols = pdr.find_columns(im, dark)
                rows = pdr.find_rows(im, dark)
                print(f"\n--- {p.name} size={im.size}")
                print(f"    列线 {cols}")
                boxes = ocr(str(p))[0] or []
                # 中心归列 / 中心归行
                grid: dict[int, dict[int, list[str]]] = {}
                for box, txt, sc in boxes:
                    xs = [q[0] for q in box]
                    ys = [q[1] for q in box]
                    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
                    ci = next((i for i, (a0, a1) in enumerate(cols) if a0 <= cx <= a1), -1)
                    ri = next((i for i, (b0, b1) in enumerate(rows) if b0 <= cy <= b1), -1)
                    if ci < 0 or ri < 0:
                        continue
                    grid.setdefault(ri, {}).setdefault(ci, []).append(txt)
                for ri in sorted(grid):
                    cells = {ci: "".join(v) for ci, v in grid[ri].items()}
                    print(f"    band{ri:2d} y={rows[ri]} | " +
                          " | ".join(f"c{ci}={v}" for ci, v in sorted(cells.items())))
        except Exception as e:
            print(f"    att{k} ERR {type(e).__name__}: {str(e)[:70]}")


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--ascii" in argv:
        i = argv.index("--ascii")
        main(int(argv[0]), int(argv[1]))
    else:
        main(int(argv[0]), int(argv[1]) if len(argv) > 1 else 0)
