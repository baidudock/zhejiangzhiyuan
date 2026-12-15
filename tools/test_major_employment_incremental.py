"""BB81：专业级就业导入器的按校增量模式回归（不碰活库）。

守三件事：
1. `--incremental` 绝不执行 G10 DDL（那段自带 DROP TABLE），既有行必须保留；
2. 默认排除研究生层，避免硕士专业名与在浙本科招生专业共用 major_id 串层；
3. 裸 `--apply` 必须被拒绝，不能无意整表重灌。

全部在临时库 + 临时候选文件上跑，不读写 data/gaokao.db。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "etl" / "major_employment_import.py"

FAILS: list[str] = []


def ok(cond: bool, msg: str) -> None:
    if not cond:
        FAILS.append(msg)
        print("FAIL", msg)


def run(db: Path, num: Path, txt: Path, *extra: str) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(SCRIPT), "--db", str(db),
           "--num-file", str(num), "--txt-file", str(txt), *extra]
    return subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT),
                          timeout=120)


def count(con: sqlite3.Connection, school: str) -> int:
    return con.execute("SELECT COUNT(*) FROM ref_major_employment WHERE school_id=?",
                       (school,)).fetchone()[0]


def main() -> int:
    sys.path.insert(0, str(ROOT / "etl"))
    from schema_guard import segment

    with tempfile.TemporaryDirectory(prefix="major_emp_inc_") as td:
        tmp = Path(td)
        db = tmp / "test.db"
        con = sqlite3.connect(db)
        con.executescript(segment("G10"))
        con.executescript("""
            CREATE TABLE core_school (school_id TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE core_school_alias (alias TEXT PRIMARY KEY, school_id TEXT);
            INSERT INTO core_school VALUES ('S-TEST','测试大学');
        """)
        con.execute(
            """INSERT INTO ref_major_employment
               (school_id,major_name,metric_code,value_num,unit,level_scope,
                grad_year,source_type,confidence)
               VALUES ('S-OTHER','保留专业','major_relatedness',11.11,'%',
                       '本科生',2024,'official_school','high')""")
        con.commit()
        con.close()

        base = {"school": "测试大学", "metric": "major_relatedness",
                "value": 88.88, "grad_year": 2023, "level_scope": "本科生",
                "major_id": "M-TEST", "caption": "表3-2", "line": "原文",
                "source_type": "official_school",
                "source_url": "https://zs.test.edu.cn/report.pdf"}
        num = tmp / "num.json"
        num.write_text(json.dumps([
            dict(base, major="本科专业甲"),
            dict(base, major="本科专业乙", value=77.77),
            dict(base, major="硕士专业丙", level_scope="研究生"),
        ], ensure_ascii=False), encoding="utf-8")
        txt = tmp / "txt.json"
        txt.write_text("[]", encoding="utf-8")

        # 干跑不写库
        p = run(db, num, txt, "--incremental", "--school-id", "S-TEST")
        ok(p.returncode == 0, f"增量干跑失败：{p.stderr[-300:]}")
        con = sqlite3.connect(db)
        ok(count(con, "S-TEST") == 0, "干跑不得写库")
        ok("研究生层 1 条" in p.stdout, "干跑应报告研究生层被过滤")
        con.close()

        # 增量 apply：只写本科 2 条，别的学校 1 条保留
        p = run(db, num, txt, "--incremental", "--school-id", "S-TEST", "--apply")
        ok(p.returncode == 0, f"增量 apply 失败：{p.stderr[-300:]}")
        con = sqlite3.connect(db)
        ok(count(con, "S-TEST") == 2, "增量只应写入 2 条本科候选")
        ok(count(con, "S-OTHER") == 1, "增量不得清空其他学校既有行")
        levels = {r[0] for r in con.execute(
            "SELECT level_scope FROM ref_major_employment WHERE school_id='S-TEST'")}
        ok(levels == {"本科生"}, f"研究生层混入：{levels}")
        con.close()

        # 幂等：重跑不新增重复行
        p = run(db, num, txt, "--incremental", "--school-id", "S-TEST", "--apply")
        con = sqlite3.connect(db)
        ok(p.returncode == 0 and count(con, "S-TEST") == 2, "增量重跑应幂等")
        con.close()

        # 危险姿势：裸 --apply 必须拒绝且不改库
        p = run(db, num, txt, "--apply")
        ok(p.returncode == 2, "裸 --apply 未被拒绝（会整表重灌）")
        ok("allow-full-reload" in p.stdout, "拒绝信息应给出安全替代方案")
        con = sqlite3.connect(db)
        ok(count(con, "S-OTHER") == 1 and count(con, "S-TEST") == 2,
           "被拒绝的 --apply 不得改库")
        con.close()

        # 危险姿势：没有指定学校范围的增量必须拒绝
        p = run(db, num, txt, "--incremental", "--apply")
        ok(p.returncode == 2, "无学校范围的 --incremental 未被拒绝")

        # --only-school 走真实校名解析需要 core_school；这里只确认范围过滤生效
        p = run(db, num, txt, "--incremental", "--only-school", "不存在大学")
        ok(p.returncode == 0 and "非目标学校 3 条" in p.stdout,
           "--only-school 应过滤非目标学校")

    print(f"\n合计 {6 + 10} 项，失败 {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
