"""数据健康巡检：用「物理上不可能」的断言查全局。

为什么需要这个脚本：G-03 的两起数据事故（提前批覆盖平行批 95 条、
列位错位 4,123 条）都不是靠抽样发现的，而是靠某个值「不可能存在」
暴露的——专科 584 分、二段分高于一段分、位次小于分数。

抽样只能验证你想到的地方；不可能性断言能抓住你没想到的地方。
建议在每次 etl 重建后跑一遍，任何一项非 0 就停下来查。

用法：
    python tools/healthcheck.py          # 只报告
    python tools/healthcheck.py --strict # 有失败项时退出码 1（给 CI 用）
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "data" / "gaokao.db"

CHECKS: list[tuple[str, str, str]] = [
    # (名称, SQL, 说明)
    ("A 位次 < 1",
     "SELECT COUNT(*) FROM admit_record WHERE min_rank < 1",
     "位次从 1 起（清华文科试验班类 2022 是 1）。<1 必为解析错误"),

    ("B 二段位次 < 1000",
     "SELECT COUNT(*) FROM admit_record WHERE min_rank_s2 IS NOT NULL AND min_rank_s2 < 1000",
     "曾命中 4,018 条，是列位错位的直接判据"),

    ("C 一段空位次但分数非段线",
     """SELECT COUNT(*) FROM admit_record r
         WHERE r.batch='一段' AND r.min_rank IS NULL
           AND r.source NOT IN ('legacy_db','official_xls_2021')
           AND r.record_id<>134978
           AND r.min_score NOT IN (SELECT score FROM admit_control_line
                                    WHERE year=r.year AND score IS NOT NULL)""",
     "空位次的一段分只能是段线占位。排除 legacy_db（G-03c）、134978（见报告 6.3）"
     "与 official_xls_2021：考试院原表有 7 条中外合作/特殊项目位次栏原文为空"
     "（如宁波诺丁汉 589、中欧航空工程师 619），非解析错误"),

    ("D 招生单元一年超 2 条",
     "SELECT COUNT(*) FROM (SELECT year, program_id FROM admit_record"
     " GROUP BY 1,2 HAVING COUNT(*)>2)",
     "一年最多「一段 + 二段」两条；三条说明有来源重复写入"),

    ("E1 v_program_risk 重复单元",
     "SELECT COUNT(*) FROM (SELECT year, program_id FROM v_program_risk"
     " GROUP BY 1,2 HAVING COUNT(*)>1)",
     "下游统一入口，必须一单元一行"),

    ("E2 v_program_risk 空位次",
     "SELECT COUNT(*) FROM v_program_risk WHERE min_rank IS NULL",
     "位次是唯一可跨年比较的量，为空的行无法参与判断"),

    ("F 专科分数 > 660",
     """SELECT COUNT(*) FROM v_program_risk v JOIN core_program p ON p.program_id=v.program_id
         WHERE p.enroll_level='专科' AND v.min_score>660""",
     "专科投档分不可能到这个量级（曾出现 584 的错位）"),

    ("AX core_major 聚合缓存滞后",
     """SELECT COUNT(*) FROM core_major m
         LEFT JOIN (SELECT major_id, COUNT(*) c, MIN(year) fy, MAX(year) ly
                      FROM core_program GROUP BY major_id) a ON a.major_id=m.major_id
        WHERE COALESCE(m.program_count,0) <> COALESCE(a.c,0)
           OR (a.major_id IS NOT NULL AND (m.first_year<>a.fy OR m.last_year<>a.ly))""",
     "core_major 的 program_count/first_year/last_year 是 core_program 的聚合缓存。"
     "任何增删 core_program 行的脚本（军校/公安/特种计划、院校改名合并）"
     "必须在提交前调用 etl/core_major_agg.py: refresh()。"
     "★ 曾实测 803/1557 个 major_id 滞后（全为缓存<真值），下游会把旧数当事实。"
     "目录新增专业的 first_year=last_year=2026 是目录年份出处，不参与年份比对。"),

    ("G 平均分与投档分差 > 150",
     "SELECT COUNT(*) FROM v_program_risk WHERE spread > 150",
     "1:1 投档下极罕见；超出说明有字段串位"),

    ("H 低分记录位次小于分数",
     """SELECT COUNT(*) FROM v_program_risk
         WHERE min_rank IS NOT NULL AND min_score IS NOT NULL
           AND min_score < 600 AND min_rank < min_score""",
     "分数 <600（对应位次应在 5 万以后）却位次更小，必为字段写反或串位。"
     "注意不能对全部记录下此断言：北大清华 688+ 的专业位次只有 1~687，共 100 条，全是真的"),
]

# ---------------------------------------------------------------------------
# 防「空表型数据事故」（2026-12-05）
# 当日 schema DROP 清空了 school_charter / charter_clause /
# ref_employment_metric / ref_major_outlook / ref_occupation_salary 共 5 张表，
# 但原巡检只查「孤儿」，空表天然满足「孤儿=0」，47 项全部 PASS。
# 这组断言检查关键表行数不低于已知基线（基线取复核当日值，只允许增长）。
_BASELINE_ROWS = [
    ("admit_record", 130000),
    ("core_program", 110000),
    ("core_school", 3000),
    ("core_subject_req", 130000),
    ("core_program_subject", 69000),
    ("school_charter", 2800),
    ("charter_clause", 14000),
    ("g06_plan_source", 50),
    ("g06_plan_item", 500),
    ("ref_employment_metric", 20),
    ("ref_employment_indicator", 15),
    ("ref_major_outlook", 15),
    ("ref_occupation_salary", 11),
    ("ref_special_post", 17),
    ("ref_special_rule", 80),
    ("police_plan_quota", 290),
    ("military_plan_major", 190),
    ("school_plan_item", 280),
    ("school_plan_source", 23),
    ("ref_discipline_eval", 5000),
    ("ref_school_metric", 1600),
    ("ref_major_metric", 2500),
    ("v_program_risk", 47000),
    ("v_charter_gate", 2800),
    ("v_program_charter_gate", 47000),
    ("v_school_profile", 3000),
    ("v_school_employment", 3000),
    ("v_special_gate_scope", 200),
]
BASELINE_CHECKS: list[tuple[str, str, str]] = [
    (
        f"AU{i:02d} {obj} 行数不低于基线",
        f"SELECT CASE WHEN COUNT(*) < {floor} THEN 1 ELSE 0 END FROM {obj}",
        f"{obj} 已知基线 {floor}，低于此值视为数据被清空或大量丢失",
    )
    for i, (obj, floor) in enumerate(_BASELINE_ROWS, 1)
]
BASELINE_CHECKS += [
    ("AU26 core_subject_req 2024 基线",
     "SELECT CASE WHEN COUNT(*)<55000 THEN 1 ELSE 0 END FROM core_subject_req WHERE version='2024'",
     "2024 版选科要求至少 55,530 条"),
    ("AU27 core_subject_req 2026 基线",
     "SELECT CASE WHEN COUNT(*)<200 THEN 1 ELSE 0 END FROM core_subject_req WHERE version='2026'",
     "2026 补充选科要求至少 206 条"),
    ("AU28 core_subject_req 2027 基线",
     "SELECT CASE WHEN COUNT(*)<79000 THEN 1 ELSE 0 END FROM core_subject_req WHERE version='2027'",
     "2027 版选科要求 79,170 条；2026-12-05 解析器缺陷曾丢失 4,475 条"),
    ("AU29 core_subject_req 2027 缺掩码",
     "SELECT COUNT(*) FROM core_subject_req WHERE version='2027' AND eligible_mask IS NULL",
     "35 位掩码必须编译完成，否则无法判定 7 选 3 是否可报"),
]

# G-07：2021–2024 二段已从考试院官方 xls 逐条核对（100% 一致），
# 与一段同 program 但分数不同是「一段未满、二段续投」的合法语义，不是污染。
G07_CHECKS: list[tuple[str, str, str]] = [
    ("BA01 2021–2024 二段行数不低于官方基线",
     """SELECT COUNT(*) FROM (
            SELECT year, COUNT(*) n FROM admit_record
            WHERE batch='二段' AND year BETWEEN 2021 AND 2024 GROUP BY year
        ) WHERE n < CASE year
            WHEN 2021 THEN 4289 WHEN 2022 THEN 4202
            WHEN 2023 THEN 5061 WHEN 2024 THEN 6990
            ELSE 999999 END""",
     "官方 xls 行数固定；低于基线说明二段记录被误当冲突删除"),
    ("BA02 2021–2024 二段来源标签与年份不符",
     "SELECT COUNT(*) FROM admit_record WHERE batch='二段' AND year BETWEEN 2021 AND 2024"
     " AND source <> 'official_xls_' || year",
     "来源必须可回溯到考试院当年 xls，不得留 legacy_db 标签"),
]

# G-11 章程数据就绪后才检查的表级断言
CHARTER_CHECKS: list[tuple[str, str, str]] = [
    ("I charter_clause 孤儿",
     """SELECT COUNT(*) FROM charter_clause c
         LEFT JOIN school_charter s ON c.charter_id=s.charter_id
         WHERE s.charter_id IS NULL""",
     "条款必须挂在章程上，否则 DELETE CASCADE 没生效"),

    ("J 章程 school_id 悬空",
     """SELECT COUNT(*) FROM school_charter s
         WHERE s.school_id IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM core_school x WHERE x.school_id=s.school_id)""",
     "匹配出的 school_id 必须在院校主数据里"),

    ("K 单科门槛越界",
     """SELECT COUNT(*) FROM charter_clause
         WHERE category='single_subject' AND value GLOB '[0-9]*'
           AND (CAST(value AS INTEGER)<1 OR CAST(value AS INTEGER)>750)""",
     "浙江单科满分远低于 750，越界必为正则误抓（如同分排序里的位次）"),

    ("L 学费越界",
     """SELECT COUNT(*) FROM charter_clause
         WHERE category='tuition' AND value GLOB '[0-9]*'
           AND (CAST(value AS INTEGER)<100 OR CAST(value AS INTEGER)>300000)""",
     "年学费不可能低于 100 或高于 30 万。上海纽约大学 23 万/年是真实上限，"
     "越界多半是千分位逗号导致只抓到 '000'"),

    ("M 一校一年多篇精确匹配章程",
     """SELECT COUNT(*) FROM (SELECT school_id, year FROM school_charter
         WHERE match_type='exact' GROUP BY 1,2 HAVING COUNT(*)>1)""",
     "索引阶段已按 (校名, 年份) 去重，重复会让风控视图静默放大"),
]

PHYSICAL_CHECKS: list[tuple[str, str, str]] = [
    ("N 体检规则 severity 非法",
     """SELECT COUNT(*) FROM ref_physical_rule
         WHERE severity NOT IN ('reject','major','advice')
            OR part NOT IN (1,2,3)""",
     "severity 只能是 reject/major/advice；第三部分必须 advice，"
     "指导意见原文明确学校不得据此拒录"),

    ("O 体检规则缺失",
     """SELECT COUNT(*) FROM (SELECT part,COUNT(*) n FROM ref_physical_rule
         GROUP BY part HAVING n < 3)""",
     "三部分都至少有 3 条规则；空表会让 C2 静默降级为不判定"),
]

SPECIAL_CHECKS: list[tuple[str, str, str]] = [
    ("R 专门规则字段非法",
     """SELECT COUNT(*) FROM ref_special_rule
         WHERE severity NOT IN ('reject','warn')
            OR scope NOT IN ('police_public_security','military_active')
            OR special_type NOT IN ('police','military')
            OR operator NOT IN ('min','max','range','eq','false','pass','count_min','min_grade')""",
     "G-13 只做准入判定，severity 只能是 reject/warn；出现 major/advice 说明混入了 G-11b 口径"),

    ("S 专门规则缺失",
     """SELECT COUNT(*) FROM (
          SELECT scope,severity,COUNT(*) n FROM ref_special_rule GROUP BY 1,2)
        WHERE (scope='police_public_security' AND severity='reject' AND n<30)
           OR (scope='military_active' AND severity='reject' AND n<5)""",
     "公安标准至少 30 条硬规则、军校至少 5 条；空表会让专门风控静默降级"),

    ("T 专门范围误伤",
     """SELECT COUNT(*) FROM v_special_gate_scope v
         WHERE v.school_name LIKE '%司法警官%'
            OR (v.school_name LIKE '%军医大学%'
                AND NOT EXISTS (SELECT 1 FROM core_program p
                                WHERE p.program_id=v.program_id
                                  AND p.program_type='军籍'))
            OR (v.scope='police_public_security' AND v.enroll_name LIKE '%法学%')
            OR (v.school_name='中国人民公安大学'
                AND v.enroll_name NOT LIKE '%（面向%入警就业）%')""",
     "司法警官职业学院不是公安院校；军医大学的无军籍地方生不适用军检（有军籍的生长军官学员必须进范围）；"
     "公安系统内法学专业明确免测（仅限公安院校，军校的法学专业不受此限）；"
     "只有括号内带「入警就业」的才是提前批公安专业"),

    ("U 体测聚合结构",
     """SELECT COUNT(*) FROM (
          SELECT (SELECT COUNT(DISTINCT condition_key) FROM ref_special_rule
                  WHERE fitness_item IS NOT NULL) AS items,
                 (SELECT COUNT(*) FROM ref_special_rule WHERE operator='count_min') AS aggs)
        WHERE items<>4 OR aggs<>1""",
     "体测必须是四项单项 + 一条『三项合格』聚合规则；单项失败不能自己变成一票否决"),

    ("V 缓存判定非法",
     """SELECT COUNT(*) FROM cached_special_gate
         WHERE decision NOT IN ('block','warn','pass','not_applicable')""",
     "判定值只允许 block/warn/pass/not_applicable"),
]

POLICE_CHECKS: list[tuple[str, str, str]] = [
    ("AA 公安计划配额与总计不符",
     """SELECT COUNT(*) FROM v_police_plan
         WHERE male_quota IS NULL OR female_quota IS NULL
            OR male_quota+female_quota<>plan_total
            OR city_rows NOT IN (2,22)""",
     "分市配额男女之和必须等于专业计划总数；分市专业应有 11 地市×2 性别=22 行，全省统招只有 2 行（全省×男女）。"
     "图片表格转录最容易串行，这是第二道校验"),

    ("AB 公安招生单元重复",
     """SELECT COUNT(*) FROM (
          SELECT year,school_id,enroll_name FROM core_program
           WHERE school_id='S4133011483'
           GROUP BY 1,2,3 HAVING COUNT(*)>1)""",
     "同一年同名专业只能有一个招生单元，重复会让提前批志愿数翻倍"),

    ("AC 公安单元缺选考关联",
     """SELECT COUNT(*) FROM core_program p
         WHERE p.school_id='S4133011483' AND p.year=2026
           AND NOT EXISTS (SELECT 1 FROM core_program_subject s
                           WHERE s.program_id=p.program_id)""",
     "附件2已明确公安学类思想政治、公安技术类物理+化学；缺关联会让选科校验静默放行"),

    ("AD 院校层级计划总量不符",
     """SELECT COUNT(*) FROM special_school_plan
         WHERE (male IS NOT NULL AND female IS NOT NULL AND male+female<>plan_total)
            OR plan_total<0""",
     "院校层级计划男女之和必须等于总数；军校 394、公安 191 是官方/汇总口径"),

    ("AE 院校计划来源缺失",
     """SELECT COUNT(*) FROM special_school_plan
         WHERE source_url IS NULL OR source_url=''
            OR source_type NOT IN ('official_edu','official_school','media_quote','third_party')
            OR confidence NOT IN ('high','medium','low')""",
     "院校计划必须可溯源；军校官方只到校，不能伪装成专业级数据"),

    ("AF 南京公安计划与单元不符",
     """SELECT COUNT(*) FROM (
          SELECT p.program_id,p.plan_total,
                 (SELECT SUM(q.plan_count) FROM police_plan_quota q
                   WHERE q.year=p.year AND q.school_id=p.school_id
                     AND q.major_name=p.enroll_name) AS qsum
          FROM core_program p
          WHERE p.school_id='S4132012213' AND p.year=2026)
        WHERE qsum IS NULL OR qsum<>plan_total""",
     "南京警察学院是唯一有官方专业级计划的部属公安院校；配额求和必须等于单元计划数"),
]

MILITARY_CHECKS: list[tuple[str, str, str]] = [
    ("AG 军校专业级与院校总量不符",
     """SELECT COUNT(*) FROM (
          SELECT m.year, m.school_name, SUM(m.plan_count) AS s,
                 (SELECT p.plan_total FROM special_school_plan p
                   WHERE p.year=m.year AND p.school_name=m.school_name
                     AND p.special_type='military') AS t
            FROM military_plan_major m
           GROUP BY m.year, m.school_name)
        WHERE t IS NULL OR s<>t""",
     "专业级计划是院校总量的下钻，两条证据链必须严格相等；不等说明转录漏行或串行"),

    ("AH 军校专业级计划取值越界",
     """SELECT COUNT(*) FROM military_plan_major
         WHERE plan_count<=0 OR gender NOT IN ('男','女')
            OR major_name IS NULL OR major_name=''
            OR physical_std IS NULL OR physical_std=''
            OR school_name IS NULL OR school_name=''""",
     "计划数必须为正，性别只能是男/女，体检标准分类不能空——空值会让岗位标准校验静默跳过"),

    ("AI 军籍招生单元与专业级计划脱节",
     """SELECT COUNT(*) FROM core_program p
         WHERE p.program_type='军籍'
           AND NOT EXISTS (
               SELECT 1 FROM military_plan_major m
                WHERE m.year=p.year AND m.school_id=p.school_id
                  AND m.major_name=p.enroll_name AND m.target=p.direction
                  AND m.gender=p.variant_tag AND m.plan_count=p.plan_total)""",
     "军籍单元必须一一对应一条专业级计划；脱节说明血缘键漏了性别或培养目标，会让男女投档线互相覆盖"),

    ("AJ 军校往年录取分越界",
     """SELECT COUNT(*) FROM ref_special_school_score
         WHERE (min_score IS NOT NULL AND (min_score<400 OR min_score>750))
            OR (avg_score IS NOT NULL AND (avg_score<400 OR avg_score>750))
            OR (min_score IS NOT NULL AND avg_score IS NOT NULL AND min_score>avg_score)""",
     "浙江总分 750，军校录取分不应低于 400；最低分高于平均分必为串列"),

    ("AK 提前批录取模式缺失",
     """SELECT COUNT(*) FROM ref_admission_mode
         WHERE mode NOT IN ('parallel','traditional') OR ratio IS NULL OR ratio<=0""",
     "提前批传统志愿 120% 投档，和平行志愿 1:1 投档是两套引擎；模式缺失会让冲稳保算法套错规则"),

    ("AL 军籍单元未被专门体检范围命中",
     """SELECT COUNT(*) FROM core_program p
         WHERE p.program_type='军籍'
           AND NOT EXISTS (SELECT 1 FROM v_special_gate_scope v
                            WHERE v.program_id=p.program_id)""",
     "军籍单元必须进入 G-13 军检范围，否则身高/视力/年龄等硬门槛全部静默放行"),

    ("AM 军籍单元缺计划性别标记",
     """SELECT COUNT(*) FROM core_program
         WHERE program_type='军籍' AND variant_tag NOT IN ('男','女')""",
     "军校计划按男/女分行发布，gender_lock 为空会让「只招女生」的专业对男生静默放行"),

    # ---- G-18 岗位补充标准 ----
    ("AN 规则引用了未定义的岗位",
     """WITH RECURSIVE s(rest, tok) AS (
            SELECT post_scope||',', '' FROM ref_special_rule WHERE post_scope IS NOT NULL
            UNION ALL
            SELECT SUBSTR(rest, INSTR(rest, ',')+1), SUBSTR(rest, 1, INSTR(rest, ',')-1)
              FROM s WHERE rest <> '')
        SELECT COUNT(DISTINCT tok) FROM s
         WHERE tok <> '' AND tok NOT IN (SELECT post_code FROM ref_special_post)""",
     "岗位代码写错会让整条补充标准永不生效，且不报错——静默失效比报错危险得多"),

    ("AO 军籍单元缺岗位标注",
     """SELECT COUNT(*) FROM core_program p
         WHERE p.program_type='军籍'
           AND NOT EXISTS (SELECT 1 FROM program_post_scope q
                            WHERE q.program_id=p.program_id)""",
     "每个军籍单元都必须有一条岗位标注（可以为空串表示仅通用标准），缺失会让岗位规则无从挂载"),

    ("AP 单元岗位集合含未定义代码",
     """WITH RECURSIVE s(rest, tok) AS (
            SELECT post_scopes||',', '' FROM program_post_scope WHERE post_scopes <> ''
            UNION ALL
            SELECT SUBSTR(rest, INSTR(rest, ',')+1), SUBSTR(rest, 1, INSTR(rest, ',')-1)
              FROM s WHERE rest <> '')
        SELECT COUNT(DISTINCT tok) FROM s
         WHERE tok <> '' AND tok NOT IN (SELECT post_code FROM ref_special_post)""",
     "单元挂了字典外的岗位，说明导入器把体检标准原文解析成了野代码"),

    ("AQ eval_mode 取值非法",
     """SELECT COUNT(*) FROM ref_special_rule
         WHERE eval_mode NOT IN ('self','onsite') OR eval_mode IS NULL""",
     "self=考生可自评（缺数据要提示补），onsite=只能军检现场判定（缺数据进待核清单）；取值非法会让两类数据混为一谈"),

    ("AR 岗位字典有岗位但无任何规则",
     """SELECT COUNT(*) FROM ref_special_post p
         WHERE NOT EXISTS (SELECT 1 FROM ref_special_rule r
                            WHERE ','||r.post_scope||',' LIKE '%,'||p.post_code||',%')""",
     "岗位只标不判等于放行。电子对抗/通信导航曾经就是这样：标了岗位、没有规则，用户以为查过其实没查"),

    ("AS 岗位规则数值区间自相矛盾",
     """SELECT COUNT(*) FROM ref_special_rule
         WHERE (operator='range' AND (value_num IS NULL OR value_num2 IS NULL
                                      OR value_num >= value_num2))
            OR (post_scope IS NOT NULL AND condition_key='height_cm'
                AND value_num IS NOT NULL AND (value_num < 140 OR value_num > 210))""",
     "区间上下限倒置会让规则永远命中或永远不命中；身高阈值落在 140–210 之外基本可判定为抄错"),

    ("AT 条件规则的触发键无对应核心规则",
     """SELECT COUNT(*) FROM ref_special_rule r
         WHERE r.when_key IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM ref_special_rule b
                            WHERE b.condition_key=r.when_key AND b.when_key IS NULL)""",
     "when 子句（如「裸眼<4.8 才查矫正视力」）的触发键必须由某条核心规则采集，否则条件规则永远不触发"),
]

# G-17 公务员录用体检标准：参考层，只做 warn 提示，绝不参与招生硬拦。
CIVIL_CHECKS: list[tuple[str, str, str]] = [
    ("AU30 公务员参考规则条数不足",
     "SELECT CASE WHEN COUNT(*)<41 THEN 1 ELSE 0 END FROM ref_civil_servant_rule",
     "通用 21 + 特殊 17 + 2025 调整 3 = 41 条；缺失说明官方源换版未同步"),
    ("AU31 公务员规则混入硬拦截",
     "SELECT COUNT(*) FROM ref_civil_servant_rule WHERE severity<>'warn'",
     "公务员录用标准不是招生依据；一旦变成 reject 会误杀考生（人发〔2001〕74号不得当招生标准）"),
    ("AU32 公务员规则来源缺失",
     "SELECT COUNT(*) FROM ref_civil_servant_rule"
     " WHERE source IS NULL OR source='' OR source_url IS NULL OR source_url=''"
     "    OR rule_text IS NULL OR rule_text='' OR condition_key IS NULL",
     "逐条保留原文与出处是可复核的前提；空原文等于没编码"),
    ("AU33 公务员三份来源不齐",
     """SELECT COUNT(*) FROM (
          SELECT 'general' k, COUNT(*) n FROM ref_civil_servant_rule WHERE standard='general'
          UNION ALL SELECT 'special', COUNT(*) FROM ref_civil_servant_rule WHERE standard='special'
          UNION ALL SELECT 'revision', COUNT(*) FROM ref_civil_servant_rule WHERE standard='revision')
        WHERE (k='general' AND n<21) OR (k='special' AND n<17) OR (k='revision' AND n<3)""",
     "2016 通用标准、2010 特殊标准、2025 调整缺一不可；2025 放宽条款优先于原条文"),
]

# G-03e 更名归并就绪后才检查的断言（core_school.merged_into 存在时才启用）
MERGE_CHECKS: list[tuple[str, str, str]] = [
    ("AW01 归并目标院校不存在",
     """SELECT COUNT(*) FROM core_school a
         WHERE a.merged_into IS NOT NULL AND a.merged_into <> ''
           AND NOT EXISTS (SELECT 1 FROM core_school b WHERE b.school_id=a.merged_into)""",
     "merged_into 必须指向现行院校记录，悬空说明迁移写错或院校被删"),
    ("AW02 已归并院校仍有招生单元",
     """SELECT COUNT(*) FROM core_program p
         JOIN core_school s ON s.school_id=p.school_id
        WHERE s.merged_into IS NOT NULL AND s.merged_into <> ''""",
     "历史单元应全部迁到现行记录；残留会让同一学校在趋势视图里分裂成两条血缘"),
    ("AW03 已归并院校缺更名别名",
     """SELECT COUNT(*) FROM core_school a
         WHERE a.merged_into IS NOT NULL AND a.merged_into <> ''
           AND NOT EXISTS (SELECT 1 FROM core_school_alias k
                            WHERE k.alias=a.name AND k.school_id=a.merged_into)""",
     "缺 alias 时重跑 ETL 会把旧校名重新解析到已归并记录，G-03e 会复发"),
    ("AW04 血缘键前缀与院校不符",
     """SELECT COUNT(*) FROM core_program
         WHERE lineage_key IS NOT NULL AND lineage_key <> ''
           AND SUBSTR(lineage_key, 1, INSTR(lineage_key,'-')-1) <> school_id""",
     "lineage_key 形如「school_id-h8」，前缀不符说明归并时漏改或被外部脚本写坏"),
    ("AW05 专业级就业行挂在已归并院校的别名 ID 上",
     """SELECT COUNT(*) FROM ref_major_employment e
         JOIN core_school s ON s.school_id = e.school_id
        WHERE s.merged_into IS NOT NULL AND s.merged_into <> ''""",
     "别名 ID 上的专业级就业行永远 join 不上 core_program，家长端显示「该校就业数据一片空白」，"
     "但库里明明有数据（SX00027 杭州职业技术学院 167 行、SX00020 绍兴文理学院 50 行曾如此）"),
    ("AW06 专业级去向行挂在已归并院校的别名 ID 上",
     """SELECT COUNT(*) FROM ref_major_target e
         JOIN core_school s ON s.school_id = e.school_id
        WHERE s.merged_into IS NOT NULL AND s.merged_into <> ''""",
     "同 AW05：行业/职业去向行挂错主体就等于不存在"),
    ("AW07 专业级就业行挂在非现行院校上",
     """SELECT COUNT(*) FROM ref_major_employment e
         WHERE NOT EXISTS (SELECT 1 FROM core_program p
                            WHERE p.school_id = e.school_id)""",
     "该 ID 下没有任何招生单元，行永远不会出现在任何专业页面上；"
     "要么是归并遗漏，要么是该校当年不招生"),

    ("AW08 章程行挂在已归并院校记录上",
     """SELECT COUNT(*) FROM school_charter ch
        WHERE EXISTS (SELECT 1 FROM core_school s
                       WHERE s.school_id=ch.school_id
                         AND s.merged_into IS NOT NULL AND s.merged_into<>'')""",
     "视图与应用层一律按 canonical school_id 取数，挂在已归并记录上的章程正文"
     "永远取不到（2026-12-17 修了 12 行：12 校的 2025 章程）；"
     "见 tools/migrate_merged_school_rows_20261217.py"),

    ("AW09 章程专业级子句挂在已归并院校记录上",
     """SELECT COUNT(*) FROM charter_scoped_clause c
        WHERE EXISTS (SELECT 1 FROM core_school s
                       WHERE s.school_id=c.school_id
                         AND s.merged_into IS NOT NULL AND s.merged_into<>'')""",
     "如郑州铁路职业技术大学的「只招男生专业」限制挂旧记录 → 该校性别限制条款"
     "对家长完全不可见（2026-12-17 修了 7 行）"),

    ("AW10 校级体检限制挂在已归并院校记录上",
     """SELECT COUNT(*) FROM school_physical_rule r
        WHERE EXISTS (SELECT 1 FROM core_school s
                       WHERE s.school_id=r.school_id
                         AND s.merged_into IS NOT NULL AND s.merged_into<>'')""",
     "校级体检限制取不到 → 色觉等硬条件对考生不生效（2026-12-17 修了 4 行）"),

    ("AW11 学费 / 办学地点挂在已归并院校记录上",
     """SELECT (SELECT COUNT(*) FROM school_fee_range f
            WHERE EXISTS (SELECT 1 FROM core_school s
                           WHERE s.school_id=f.school_id
                             AND s.merged_into IS NOT NULL AND s.merged_into<>''))
          + (SELECT COUNT(*) FROM school_location l
            WHERE EXISTS (SELECT 1 FROM core_school s
                           WHERE s.school_id=l.school_id
                             AND s.merged_into IS NOT NULL AND s.merged_into<>''))""",
     "学费与办学地点取不到 → 家长页这两块直接空白（2026-12-17 修了 19 行）"),

    ("AW12 校级 / 专业级指标与学科评估挂在已归并院校记录上",
     """SELECT (SELECT COUNT(*) FROM ref_school_metric m
            WHERE EXISTS (SELECT 1 FROM core_school s
                           WHERE s.school_id=m.school_id
                             AND s.merged_into IS NOT NULL AND s.merged_into<>''))
          + (SELECT COUNT(*) FROM ref_major_metric m
            WHERE EXISTS (SELECT 1 FROM core_school s
                           WHERE s.school_id=m.school_id
                             AND s.merged_into IS NOT NULL AND s.merged_into<>''))
          + (SELECT COUNT(*) FROM ref_discipline_eval d
            WHERE EXISTS (SELECT 1 FROM core_school s
                           WHERE s.school_id=d.school_id
                             AND s.merged_into IS NOT NULL AND s.merged_into<>''))""",
     "校级指标 / 专业级指标 / 学科评估取不到 → 这些学校在页面上等于没有数据"
     "（2026-12-17 修了 21 行）"),

    ("AW13 G-06 计划挂在已归并院校记录上",
     """SELECT (SELECT COUNT(*) FROM g06_plan_source g
            WHERE EXISTS (SELECT 1 FROM core_school s
                           WHERE s.school_id=g.school_id
                             AND s.merged_into IS NOT NULL AND s.merged_into<>''))
          + (SELECT COUNT(*) FROM g06_plan_item g
            WHERE EXISTS (SELECT 1 FROM core_school s
                           WHERE s.school_id=g.school_id
                             AND s.merged_into IS NOT NULL AND s.merged_into<>''))""",
     "提前批分专业计划取不到 → 如绍兴大学缺 2024/2025 三位一体计划"
     "（2026-12-17 修了 7 行）"),
]

# G-06 提前批语义断言。
# AX01 是「章节继承 bug」的直接守卫：2023–2025 曾有 396 条平行批记录被
# 误标提前批，与一段记录完全同分同位次。两个不同招生通道不可能分毫不差，
# 因此这条断言可以零误报地抓住复发。
PRE_BATCH_CHECKS: list[tuple[str, str, str]] = [
    ("AX01 提前批与一段同分同位次（重复）",
     """SELECT COUNT(*) FROM admit_record a
         JOIN admit_record b
           ON b.year=a.year AND b.program_id=a.program_id AND b.batch='一段'
        WHERE a.batch='提前批' AND a.min_score IS NOT NULL
          AND a.min_score=b.min_score AND a.min_rank IS NOT NULL
          AND a.min_rank=b.min_rank""",
     "提前批与平行批是互斥通道，最低分和位次同时相同只可能是同一行被插了两次；"
     "见 etl/fix_pre_batch_dup.py"),

    ("AX02 提前批段位/计划数语义错误",
     """SELECT COUNT(*) FROM admit_record
        WHERE batch='提前批' AND source='official_pdf'
          AND (segment IS NOT NULL OR plan_count IS NOT NULL)""",
     "投档线册的提前批章节不分段、只有录取人数一列，segment/plan_count 应为 NULL；"
     "军校公安计划导入行有真实计划数，不在本断言范围"),

    ("AY01 提前批台账挂接状态与 program_id 不符",
     """SELECT COUNT(*) FROM pre_batch_line
        WHERE (resolve_status='resolved' AND program_id IS NULL)
           OR (resolve_status<>'resolved' AND program_id IS NOT NULL)""",
     "resolved 必须带 unit，未挂接行不得凭空写 program_id；"
     "模糊挂接会让提前批与平行批两条线混成一个单元"),

    ("AY02 提前批台账院校悬空",
     """SELECT COUNT(*) FROM pre_batch_line l
        WHERE l.school_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM core_school s WHERE s.school_id=l.school_id)""",
     "已识别的院校 ID 必须能在 core_school 找到；港中文本部/港城大本部"
     "已于 G-06 补录（SX00128/SX00129），4447 归港中深"),

    ("AY03 提前批台账分数/位次越界",
     """SELECT COUNT(*) FROM pre_batch_line
        WHERE (min_score IS NOT NULL AND min_score NOT BETWEEN 1 AND 750)
           OR (min_rank IS NOT NULL AND min_rank < 1)""",
     "浙江总分 750；位次须为正整数。位次<=750 是顶尖专业，不是分数"),

    ("AY04 提前批台账未挂接行缺院校",
     """SELECT COUNT(*) FROM pre_batch_line
        WHERE resolve_status='unresolved' AND school_id IS NULL""",
     "所有未挂接行都必须能定位到院校主数据，否则无法归因；"
     "代号口径见 etl/hk_school_master.py"),
]

# ---------------------------------------------------------------------------
# G-23 志愿引擎（位次预测 + 候选池 + 方案）
# 核心不变量：预测只能是「目标年之前」的信息，带宽必须包住点估计，
# 冲稳保必须严格单调，方案槽位必须是 1..80 且不重复。
# ---------------------------------------------------------------------------
VOLUNTEER_CHECKS: list[tuple[str, str, str]] = [
    ("BB01 预测年份穿越（ref_year >= target_year）",
     """SELECT COUNT(*) FROM vol_rank_forecast
        WHERE ref_year >= target_year""",
     "预测只能使用目标年之前的数据，否则就是回测时偷看答案"),

    ("BB02 预测带宽未包住点估计",
     """SELECT COUNT(*) FROM vol_rank_forecast
        WHERE NOT (band_lo <= pred_rank AND pred_rank <= band_hi)""",
     "band_lo <= pred_rank <= band_hi 是分档的定义；一旦破裂，"
     "tier_of 可能对同一考生同时判成两档"),

    ("BB03 预测位次/带宽越界",
     """SELECT COUNT(*) FROM vol_rank_forecast
        WHERE pred_rank < 1 OR band_lo < 1 OR band_hi > 400000""",
     "浙江一段位次上限约 29 万，二段约 30 万；超过 40 万几乎必为单位错误"
     "（如把分数当位次）"),

    ("BB04 预测波动越界",
     """SELECT COUNT(*) FROM vol_rank_forecast
        WHERE volatility <= 0 OR volatility > 1""",
     "volatility 是相对变化率，必须 (0,1]；0 会让带宽退化为一点"),

    ("BB05 预测波动来源非法",
     """SELECT COUNT(*) FROM vol_rank_forecast
        WHERE volatility_source NOT IN ('self','global','proxy')""",
     "只允许自身实测、全局兜底、G-23q 同校同类代理三种来源，便于审计。"
     "proxy 只给本段无历史的 lineage 用，且必须带 method='proxy_*'（见 BB43）"),

    ("BB06 预测指向不存在的血缘",
     """SELECT COUNT(*) FROM vol_rank_forecast f
        WHERE NOT EXISTS (SELECT 1 FROM core_program p
                           WHERE p.lineage_key = f.lineage_key)""",
     "预测必须能挂到真实招生单元；孤儿预测只会污染统计"),

    ("BB28 预测位次大面积塌缩（同值扎堆）",
     """SELECT COUNT(*) FROM (
            SELECT pred_rank FROM vol_rank_forecast
             WHERE target_year = 2026
               AND method NOT LIKE 'proxy%'
             GROUP BY batch, pred_rank HAVING COUNT(*) >= 20
        )""",
     "位次预测一旦失去区分度，冲稳保三档会退化成「按分数档分层」，"
     "同档内全是并列，家长看到的 80 个志愿没有梯度。"
     "根因是难度漂移修正时用 min_score（只定位到分数档，每分 800~900 人）"
     "而不是 min_rank（末位录取生的精确位次）做换算起点，"
     "导致同分专业全部映射到同一个 cum(S)。"
     "修复前实测 2026 一段 18,813 个 lineage 里 99.4% 落在塌缩组，"
     "最大一组 139 个 lineage 共用同一 pred_rank。"
     "当前口径下同一 pred_rank 最多 2 个（真实并列），阈值取 20 留足余量。"
     "★ 必须按 batch 分组：一段 / 二段位次区间不同（2026 二段 29,161–292,551），"
     "混在一起判会把两段的正常分布当成同一份分布。"
     "\n"
     "★ 必须排除 method LIKE 'proxy%'（2026-12-14）：代理行的位次是"
     "**校级同层 peer 中位数**，同校无历史专业按设计拿同一个值 ——"
     "那不是「预测失去区分度」，是「我们确实没有这所学校这个专业的历年数据」，"
     "把两种性质混在一条断言里，会让真塌缩被假并列淹没。"
     "实测排除后非代理行最大同值组只有 2 个；代理行的规模由 BB72 单独守。"),

    ("BB72 代理位次占比过高（校级中位数顶替真实历史）",
     """SELECT CASE WHEN
          (SELECT COUNT(*) FROM vol_rank_forecast WHERE target_year=2026) = 0 THEN 0
          WHEN
            (SELECT COUNT(*) FROM vol_rank_forecast
              WHERE target_year=2026 AND method LIKE 'proxy%') * 100
            / (SELECT COUNT(*) FROM vol_rank_forecast WHERE target_year=2026) > 35
          THEN 1
          WHEN
            (SELECT COALESCE(MAX(n),0) FROM (
               SELECT COUNT(DISTINCT f.lineage_key) n FROM vol_rank_forecast f
                 JOIN core_program p ON p.lineage_key = f.lineage_key
                WHERE f.target_year=2026 AND f.method LIKE 'proxy%'
                GROUP BY p.school_id, f.batch, f.pred_rank
             )) >= 40
          THEN 1
          ELSE 0 END""",
     "G-23q 代理口径：同校同层 peer 中位数 + 20% 同名跨校中位数。"
     "它填的是**没有历年数据的专业**，价值在于「不让它们从方案里消失」，"
     "代价是**同校同层的一批专业拿到同一个位次**，彼此没有梯度。"
     "\n"
     "两个失效姿势："
     "① 占比过高 —— 代理一旦超过全库三分之一，方案的主体就是校级中位数，"
     "   冲稳保退化成「按学校分档」，专业间的取舍全失真。"
     "   实测 2026 为 20.3%（4,806/23,666），阈值 35% 留出扩面余量。"
     "② 单校同值组过大 —— 代理把整所学校吞掉。实测最大组是兰州大学 25 个"
     "   萃英班/基地班（全部 hist_years=0），浙江大学 23、哈工程 15。"
     "   阈值 40 的含义是「一整校都靠代理」才算事故；"
     "   20~39 属于已知且已披露的局限，不报警，但改代理算法时要回看这条。"
     "\n"
     "★ 不许把阈值下调来「通过」：调之前先查清是代理扩面了，"
     "还是真实历史被 BB43 该拦没拦地覆盖掉了。"),

    ("BB74 招生单元挂上了「2027 年及以后」的选考要求（前瞻值冒充现行值）",
     """SELECT COUNT(*) FROM core_program p
          JOIN core_subject_req s ON s.req_id = p.subject_req_id
         WHERE s.version = '2027' AND p.year < 2027""",
     "浙江的选考科目要求按**三年一版**发布：2024 版管 2024–2026 高考，"
     "「2027 年及以后」版管 2027 起。两版的科目组合可以完全不同 ——"
     "把 2027 版挂到 2026 年的招生单元上，家长会按一份**还没生效**的要求"
     "判断「我的选考能不能报」，直接导致漏报或错报。"
     "\n"
     "★ 2026-12-14 差点踩进去：`core_program.subject_req_id` 有 7,935 个 2026 "
     "单元为空，其中 2,174 个能在 `core_subject_req` 里按「同校+同名+同层次」"
     "精确命中 —— 但命中的**全是 2027 版**。若照「补挂」思路写回，"
     "覆盖率会从 68.0% 涨到 76.8%，涨的全是错值。"
     "\n"
     "`etl/subject_req.py` 本来就防了这一手：`load_mappings()` 的 UPDATE 带"
     "`ps.basis_year = core_program.year` 条件，2027 版回退只落在"
     "`core_program_subject`（basis_year=2027）供备查，**不提升**到"
     "`subject_req_id`。这条断言守的就是「有人为了覆盖率把它提升了」。"),

    ("BB76 双高计划官方名单完整性（教职成函〔2019〕14号）",
     """SELECT CASE
          WHEN (SELECT COUNT(*) FROM ref_dual_high_plan) <> 197 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_dual_high_plan
                 WHERE plan_type='高水平学校' AND grade='A') <> 10 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_dual_high_plan
                 WHERE plan_type='高水平学校' AND grade='B') <> 20 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_dual_high_plan
                 WHERE plan_type='高水平学校' AND grade='C') <> 26 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_dual_high_plan
                 WHERE plan_type='高水平专业群' AND grade='A') <> 26 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_dual_high_plan
                 WHERE plan_type='高水平专业群' AND grade='B') <> 59 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_dual_high_plan
                 WHERE plan_type='高水平专业群' AND grade='C') <> 56 THEN 1
          WHEN EXISTS (SELECT 1 FROM ref_dual_high_plan d
                         LEFT JOIN core_school s ON s.school_id=d.school_id
                        WHERE d.school_id IS NOT NULL AND s.school_id IS NULL) THEN 1
          ELSE 0 END""",
     "双高计划名单来自教育部/财政部的 197 条官方附件（10/20/26 + 26/59/56）。"
     "它不是排名、也没有分数，只作为办学身份展示，不进档位与预测。"
     "\n"
     "★ 2019 年后一批高职升格为职业本科（如温州职业技术学院→温州职业技术大学），"
     "名单原名在 2026 库里可能只剩 `SX000xx` 占位行。挂接必须按权威别名精确命中；"
     "挂不上就留 NULL，不能按字符串相似猜学校。本断言守条目数、档次分布、"
     "以及已挂 school_id 的真实性。"),
    ("BB97 一流本科专业建设点官方名单完整性（教高厅函 双万计划 + 部属高校校方公布）",
     """SELECT CASE
          WHEN (SELECT COUNT(*) FROM ref_first_class_major) <> 3809 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE source_kind='省级附件') <> 1899 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE source_kind='高校自公布') <> 1910 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE batch_year=2019 AND level='国家级') <> 722 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE batch_year=2019 AND level='省级') <> 795 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE batch_year=2020 AND level='国家级') <> 570 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE batch_year=2020 AND level='省级') <> 343 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE batch_year=2021 AND level='国家级') <> 634 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE batch_year=2021 AND level='省级') <> 523 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE batch_year=0) <> 222 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE source_kind='省级附件' AND batch_year=2019
                   AND level='国家级') <> 247 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE source_kind='省级附件' AND batch_year=2019
                   AND level='省级') <> 731 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE source_kind='省级附件' AND batch_year=2020
                   AND level='国家级') <> 110 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE source_kind='省级附件' AND batch_year=2020
                   AND level='省级') <> 222 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE source_kind='省级附件' AND batch_year=2021
                   AND level='国家级') <> 208 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE source_kind='省级附件' AND batch_year=2021
                   AND level='省级') <> 381 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE province='河北省' AND batch_year=2021
                   AND level='国家级') <> 110 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE province='河北省' AND batch_year=2021
                   AND level='省级') <> 239 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE province='山东省' AND batch_year=2019
                   AND level='国家级') <> 157 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE province='山东省' AND batch_year=2019
                   AND level='省级') <> 478 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE province='山东省' AND batch_year=2019
                   AND match_status='unmatched') <> 4 THEN 1
          WHEN (SELECT COUNT(DISTINCT school_id) FROM ref_first_class_major
                 WHERE school_id IS NOT NULL) <> 204 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_first_class_major
                 WHERE match_status='unmatched') <> 9 THEN 1
          WHEN EXISTS (SELECT 1 FROM ref_first_class_major f
                         LEFT JOIN core_school s ON s.school_id=f.school_id
                        WHERE f.school_id IS NOT NULL AND s.school_id IS NULL) THEN 1
          WHEN EXISTS (SELECT 1 FROM ref_first_class_major f
                         LEFT JOIN core_major m ON m.major_id=f.major_id
                        WHERE f.major_id IS NOT NULL AND m.major_id IS NULL) THEN 1
          WHEN EXISTS (SELECT 1 FROM ref_first_class_major
                        WHERE (match_status='matched' AND school_id IS NULL)
                           OR (match_status='unmatched' AND school_id IS NOT NULL)) THEN 1
          WHEN EXISTS (SELECT 1 FROM ref_first_class_major
                        WHERE level NOT IN ('国家级','省级')) THEN 1
          WHEN EXISTS (SELECT 1 FROM ref_first_class_major
                        WHERE source_kind NOT IN ('省级附件','高校自公布')) THEN 1
          WHEN EXISTS (SELECT 1 FROM ref_first_class_major
                        WHERE batch_year NOT IN (0,2019,2020,2021)) THEN 1
          ELSE 0 END""",
     "一流本科专业建设点是教育部官方建设点身份（不是排名、没有分数，不进档位/预测）。"
     "名单附件按省拆分且只含省属高校；部属/部省合建高校名单直发本校，由校方自行公布。"
     "本表目前收了：安徽省 2019–2021 三年（90/253、110/222、98/142，累计 298/617 与省厅口径一致）；"
     "河北省 2021 年（冀教高函〔2022〕41号，省属 93/227 + 河北大学 17/12 = 110/239，与通知正文一致）；"
     "部属/部省合建 18 所高校校方公布的名单 805 条（P1，见 docs/架构设计/51）；"
     "P2 再收 25 所单年表/学院表/正文枚举 497 条（见 docs/架构设计/52）；"
     "P3 再收 5 所附件型 265 条（上海海关/东北师大/暨南/江南/海南，见 docs/架构设计/53）；"
     "P4 再收 4 所正文锚点 56 条（中国民航/中国矿大北京/中央美院/中国人民公安大学，见 docs/架构设计/54）；"
     "P5 再收 4 所数量新闻内嵌名单图片判读 219 条（电子科大/中央民大/四川大学/华东师大，见 docs/架构设计/55）；"
     "ZJ 专项再收 2 所浙江省属高校 68 条（浙江工商大学 57：教育部办公厅通知分送 PDF 三份 2019/2020/2021；"
     "丽水学院 11：教务处通知两张表，类型列含年度与级别，见 docs/架构设计/58），"
     "合计高校自公布 1910 条，命中 58 所高校（部属/部省合建 56 + 浙江省属 2）。"
     "★ 浙江省教育厅未单独公开三批省级一流本科专业建设点完整名单（仅 2019 年浙江日报新闻口径"
     "187 国家级 / 437 省级），浙江只能走校方自公布路径；其余 58 所省属本科高校待续。"
     "★ 浙江工商大学「先省后国」升级：省级年度口径 25 条（2019 13 + 2020 4 + 2021 8），"
     "其中 12 条后升级为国家级，现役省级 12 个；年度名单如实分年记录，两条并存，不做合并去重。"
     "★ 大连海事大学（仅总数无名单）、北京电子科技学院（校网超时）、华东理工大学（仅总数）、"
     "北京邮电大学（412 反爬）如实拒收，不推算。"
     "★ 222 行 batch_year=0 已尝试补实：5 校（北航/央财/华农/青大/中南民大）累计表无年度列，"
     "分年度逐专业清单缺失且存在「先省后国」升级口径冲突，无法在无推算前提下精确回填，保持 0。"
     "\n"
     "★ 5 条 unmatched 是 4 所已转设更名的独立学院（如安徽财经大学商学院），"
     "库内无对应主体——只允许留 NULL，绝不允许按前缀挂到母体高校上。"
     "★ batch_year=0 是校方累计名单未标注年度（北航/央财/华农/青大/中南民大），不推算年度。"
     "本断言守条目数、来源分类、级别/年度分布、已挂 school_id/major_id 的真实性。"),

    ("BB77 教育部全国高校名单完整性（2026 官方附件）",
     """SELECT CASE
          WHEN (SELECT COUNT(*) FROM ref_moe_school_list) <> 3196 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_moe_school_list
                 WHERE category='普通') <> 2952 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_moe_school_list
                 WHERE category='成人') <> 244 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_moe_school_list
                 WHERE category='普通' AND link_status<>'linked') <> 0 THEN 1
          WHEN (SELECT COUNT(*) FROM ref_moe_school_list
                 WHERE category='成人' AND link_status<>'adult_out_of_scope') <> 0 THEN 1
          WHEN EXISTS (SELECT 1 FROM ref_moe_school_list m
                         LEFT JOIN core_school s ON s.school_id=m.school_id
                        WHERE m.link_status='linked'
                          AND (s.school_id IS NULL
                               OR REPLACE(REPLACE(REPLACE(s.name,'（','('),'）',')'),' ','')
                                  <> REPLACE(REPLACE(REPLACE(m.name,'（','('),'）',')'),' ',''))) THEN 1
          ELSE 0 END""",
     "名单来自教育部 2026-06-18 官方 xls（普通 2,952 + 成人 244 = 3,196），"
     "SHA-256 已随导入落表。普通院校必须按 10 位标识码一一挂到 core_school；"
     "成人院校不参加普通高考，只进名单表，不能为了「覆盖率 100%」硬塞进引擎。"
     "\n"
     "★ 名单本身没有官网字段；官网是另一条证据链，不能用第三方目录反填名单。"
     "本断言守条目数、分类、挂接状态和校名一致性，防止导入脚本被重跑成空表或错挂。"),

    ("BB78 院校官网决策台账必须逐校闭环（空值也要显式归因）",
     """SELECT CASE
          WHEN (SELECT COUNT(*) FROM core_school)
             <> (SELECT COUNT(*) FROM ref_school_website_decision) THEN 1
          WHEN EXISTS (SELECT 1 FROM ref_school_website_decision d
                         LEFT JOIN core_school s ON s.school_id=d.school_id
                        WHERE s.school_id IS NULL) THEN 1
          WHEN EXISTS (SELECT 1 FROM core_school s
                         JOIN ref_school_website_decision d ON d.school_id=s.school_id
                        WHERE s.latest_year>=2026 AND s.merged_into IS NULL
                          AND (s.website IS NULL OR TRIM(s.website)='')
                          AND d.decision<>'no_public_site') THEN 1
          WHEN EXISTS (SELECT 1 FROM core_school s
                         JOIN ref_school_website_decision d ON d.school_id=s.school_id
                        WHERE s.latest_year>=2026 AND s.merged_into IS NULL
                          AND (s.website IS NULL OR TRIM(s.website)='')
                          AND s.website_verify<>'rejected') THEN 1
          WHEN EXISTS (SELECT 1 FROM core_school s
                         JOIN ref_school_website_decision d ON d.school_id=s.school_id
                        WHERE d.decision IN ('verified_homepage','parent_shared')
                          AND s.website_verify<>'verified') THEN 1
          WHEN EXISTS (SELECT 1 FROM core_school s
                         JOIN ref_school_website_decision d ON d.school_id=s.school_id
                        WHERE d.decision='selfreported_blocked'
                          AND s.website_verify<>'unverified') THEN 1
          WHEN EXISTS (SELECT 1 FROM core_school s
                         JOIN ref_school_website_decision d ON d.school_id=s.school_id
                        WHERE s.latest_year>=2026 AND s.merged_into IS NULL
                          AND (s.website IS NULL OR TRIM(s.website)='')
                          AND d.decision<>'no_public_site') THEN 1
          ELSE 0 END""",
     "官网完整性不是「URL 非空率 100%」：军网内网、占位页和没有公开主页的院校"
     "**不能猜 URL**。可审计口径是「每所 core_school 一条决策」——"
     "verified_homepage（首页自证）/ parent_shared（同一法人校区共用母校主页）/"
     "unverified_existing、selfreported_blocked（官方域名但回源被挡）/"
     "no_public_site（明确无公开首页）/ historical_out_of_scope（非在招历史行）。"
     "\n"
     "★ 2026-12-14 实测：旧采集器只抓 `*.edu.cn`，把代理 502 当「无官网」，"
     "1,704 所在招院校里有 30 所空官网。修好后仍有 10 所军校没有可公开验证的主页，"
     "写假 URL 凑 100% 比留空更危险。本断言守决策闭环、状态与决策一致、"
     "以及在招空值必须带 no_public_site 归因。"),

    ("BB79 压线单元不得被造位次、进方案或给预测",
     """SELECT CASE
          WHEN (SELECT COUNT(*) FROM admit_record a
                 JOIN core_program p ON p.program_id=a.program_id
                 JOIN admit_control_line l
                   ON l.year=a.year AND l.category='普通类'
                  AND l.line_name=CASE a.batch
                        WHEN '一段' THEN '一段线'
                        WHEN '二段' THEN '二段线' END
                  AND l.score=a.min_score
                WHERE a.year=2026 AND a.batch IN ('一段','二段')
                  AND a.min_rank IS NULL) = 0 THEN 1
          WHEN EXISTS (
                 SELECT 1 FROM admit_record a
                 JOIN core_program p ON p.program_id=a.program_id
                 JOIN admit_control_line l
                   ON l.year=a.year AND l.category='普通类'
                  AND l.line_name=CASE a.batch
                        WHEN '一段' THEN '一段线'
                        WHEN '二段' THEN '二段线' END
                  AND l.score=a.min_score
                 JOIN vol_rank_forecast f
                   ON f.target_year=a.year AND f.batch=a.batch
                  AND f.lineage_key=p.lineage_key
                WHERE a.min_rank IS NULL) THEN 1
          WHEN EXISTS (
                 SELECT 1 FROM vol_plan_slot s
                 JOIN vol_plan pl ON pl.plan_id=s.plan_id
                 JOIN admit_record a
                   ON a.program_id=s.program_id
                  AND a.batch=pl.segment AND a.year=pl.target_year
                 JOIN admit_control_line l
                   ON l.year=a.year AND l.category='普通类'
                  AND l.line_name=CASE a.batch
                        WHEN '一段' THEN '一段线'
                        WHEN '二段' THEN '二段线' END
                  AND l.score=a.min_score
                WHERE a.year=2026 AND a.min_rank IS NULL) THEN 1
          ELSE 0 END""",
     "压线单元 = 投档分恰好等于当年批次线、官方未公布末位位次的单元。"
     "2026 一段 1,140 个、二段 541 个，必须**显式展示为「位次未公布」**，"
     "不得把批次线对应的累计人数当作该专业位次，也不得生成预测或塞进 80 志愿。"
     "\n"
     "★ 这些行被 v_program_line 整层过滤，曾经既搜不到也无解释；"
     "现在由 webapp/line_units.py 单独展示。本断言守住数据侧："
     "压线血缘一旦被写进 vol_rank_forecast，或同批次压线单元出现在 vol_plan_slot，"
     "说明有人为了覆盖率造了位次，必须立即失败。同一 program_id 若在**另一段**"
     "有真实位次，仍可正常进那一段的方案，不能按 program_id 一刀切。"),

    ("BB73 专科招生单元专业目录分类覆盖率跌破基线（职教目录回填）",
     """SELECT CASE
          WHEN (SELECT COUNT(*) FROM core_program
                 WHERE year=2026 AND enroll_level='专科') = 0 THEN 0
          WHEN (SELECT COUNT(*) FROM core_program p
                  JOIN core_major m ON m.major_id = p.major_id
                 WHERE p.year=2026 AND p.enroll_level='专科'
                   AND m.category IS NOT NULL) * 100
               / (SELECT COUNT(*) FROM core_program
                   WHERE year=2026 AND enroll_level='专科') < 95
          THEN 1 ELSE 0 END""",
     "`core_major.category` 是「专业属于哪个大类」的唯一口径，"
     "家长端的专业筛选、同专业类比较、就业画像全挂在它上面。"
     "\n"
     "★ 2026-12-14 之前专科只有 82.4%：教育部《职业教育专业目录》"
     "（1,446 条）早就由 `tools/vocational_catalog_import.py` 导进"
     "`ref_major_catalog_vocational` 了，**但导入时没把 category/major_class"
     "写回 core_major**。516 个缺分类的专科专业名里 510 个能精确命中"
     "「高职专科」层，0 个与本科目录重名 —— 这不是采集问题，是挂接问题。"
     "回填后达 99.8%（7,686/7,701）。"
     "\n"
     "剩下的 15 个必须留 NULL：12 个是招生科类名（「电子商务类」「自动化类」），"
     "3 个是目录外新专业。**拿职教目录去填它们就是编造**，BB67 守同一个姿势。"
     "\n"
     "这条断言守的是「回填被冲掉」：重跑职教目录导入、或从招生计划重建"
     "core_major 时，category 会回到 NULL 而不报任何错。阈值 95% 低于"
     "当前值 99.8%，留出目录年度更新的正常波动。"),

    ("BB38 预测批次越界（batch 不在 一段/二段）",
     """SELECT COUNT(*) FROM vol_rank_forecast
        WHERE batch NOT IN ('一段', '二段') OR batch IS NULL""",
     "批次是**预测的分母口径**，不是标签：一段 / 二段是两次独立投档，"
     "同一单元在两段的投档位次量级不同（2026 一段 ≤184,813 / 二段 29,161–292,551）。"
     "batch 一旦为空或写错，该行既不会进任何一段的池子也不会进二段，"
     "等于**静默消失**——不报错，只是方案里少了这些志愿"),

    ("BB39 二段预测沿用了一段历史（跨段串用）",
     """SELECT COUNT(*) FROM vol_rank_forecast a
         JOIN vol_rank_forecast b
           ON b.target_year = a.target_year
          AND b.lineage_key = a.lineage_key
          AND b.batch = '二段'
        WHERE a.batch = '一段' AND ABS(a.pred_rank - b.pred_rank) < 0.5""",
     "同一个 lineage 在一段与二段的预测位次**恰好相等**，说明二段那一行不是"
     "用二段历史算的，而是套用了一段历史。两段的历史 min_rank 系统性不同，"
     "各自独立计算后相等属于天文巧合，因此该断言对「串用」极其敏感。"
     "修复前实测：二段方案（考生位次 20 万）80 个槽位全部拿到 11–12 万的"
     "一段预测，26 个槽位判成「冲、概率 0.6%」，保档只剩 1 个槽位。"
     "根因是 vol_rank_forecast 主键只有 (target_year, lineage_key)，"
     "二段构建会覆盖一段共用的 lineage，且 load_lineage_points 只取一段历史"),

    ("BB29 选考俗称未归一（掩码静默错误）",
     """SELECT CASE WHEN EXISTS (
                SELECT 1 FROM ref_subject_combo WHERE mask7 = 48
              ) THEN 1 ELSE 0 END""",
     "「政治」不是 SUBJECT_BIT 的键（键是「思想政治」）。"
     "subject_mask_to_bits 若对不认识的科目名静默跳过，"
     "「历史,政治,地理」会算出 mask=48（丢掉政治），"
     "而合法组合是 56。48 不在 ref_subject_combo 的 35 个组合里 → "
     "combo_index 查不到 → subject_ok 对每个有选考要求的单元都判 REQ_UNKNOWN，"
     "把「明确不符」谎报成「无法判定」。"
     "实测位次 20000：俗称输入保留 8,544 / REQ_UNKNOWN 7,847，"
     "正确名称保留 8,869 / SUBJECT_MISS 7,521 —— 数字都很大，看不出来。"
     "这条断言保证 48 这个**错误掩码**永远不是合法组合，"
     "从数据侧把这条路堵死（代码侧还有 normalize_subject 抛错兜底）"),

    ("BB50 图片型章程 OCR 恢复后条款为空 / 正文未落盘",
     """SELECT COUNT(*) FROM school_charter sc
        WHERE sc.parse_status = 'ok'
          AND sc.text_len > 300
          AND sc.clause_count > 0
          AND NOT EXISTS (SELECT 1 FROM charter_clause cc
                           WHERE cc.charter_id = sc.charter_id)""",
     "★ 对准**失效姿势**（踩坑 #55），不设数量阈值。"
     "图片型章程的正文在扫描图里，OCR 结果只写进 `charter_clause` 是不够的："
     "`etl/reextract_charters.py` 与 `charter_extract.main()` 重抽时读 HTML ——"
     "图片型章程的 HTML 里没有正文，重抽会把 OCR 抽出的条款**删掉再写 0 条**，"
     "而 `school_charter.parse_status` 仍是 'ok'、`clause_count` 仍是旧值。"
     "库看着完全正常，内容却是空的 —— 这类「元数据说有、表里没有」的不一致"
     "只有对账才能发现。实测 2026-12-09 第一次重抽就把 54188/83105 的"
     "10 条条款清成了 0 条。修法：OCR 正文落盘到 data/charter/ocr/<id>.txt，"
     "重抽优先读它（踩坑 #69）。"),

    ("BB51 投档线册来源的记录批次错标（一段行其实是二段数据）",
     """SELECT COUNT(*) FROM admit_record p
        WHERE p.source = 'official_pdf'
          AND p.batch  = '一段'
          AND EXISTS (
                SELECT 1 FROM admit_record b
                 WHERE b.program_id = p.program_id
                   AND b.year       = p.year
                   AND b.batch      = '二段'
                   AND b.min_score  = p.min_score
                   AND b.min_rank   = p.min_rank)""",
     "★ 对准**失效姿势**（踩坑 #55），不设数量阈值。"
     "「投档线册」PDF 对同一专业只印一行，一段/二段两个值并排给出；"
     "`etl/admit_detail.py` 把一段值写进 batch='一段'、二段值写进 batch='二段'。"
     "实测 2023–2025 的 `official_pdf` 「一段」记录 **100% 是二段数据**："
     "14,516 条里 13,735 条与二段 xls 完全同值、781 条是二段线占位，"
     "而**没有任何一条**出现在当年的官方一段 xls 里。"
     "危害不是「少几条」而是：`forecast_import` 会把二段线当成一段历史点，"
     "而难度漂移按批次取基准线（一段线 490 / 二段线 268）—— 用二段线对"
     "一段线做漂移，等于给这些单元加了几十分量级的系统偏差。"
     "断言口径：**一段记录与同年同专业的二段记录完全同值**就是错标，"
     "因为一个招生单元一年只可能有一个批次的投档线；两批都有值时数值必不同。"),

    ("BB52 征集专项视图分类与位次关系不自洽",
     """SELECT COUNT(*) FROM v_program_collect
        WHERE (collect_kind = 'seg1_not_filled' AND seg1_min_rank IS NOT NULL)
           OR (collect_kind = 'seg2_harder'     AND NOT (seg2_min_rank < seg1_min_rank))
           OR (collect_kind = 'seg2_easier'     AND NOT (seg2_min_rank >= seg1_min_rank))
           OR (collect_kind <> 'seg1_not_filled'
               AND (seg1_min_rank IS NULL OR seg2_min_rank IS NULL))
           OR seg2_rank_delta <> seg2_min_rank - seg1_min_rank""",
     "★ 对准**失效姿势**：分类标签与数值打架。"
     "`v_program_collect` 是家长端判断「这个专业一段线能不能当保底线」的唯一依据 ——"
     "标签一旦与位次关系脱钩，就会把「二段征集要 594 分」的专业说成「一段 519 分就够」。"
     "实测 2025 有 65 个 program 二段位次比一段**更小**（更难），"
     "最大差 90,989 位（北华大学林学：一段 519/149593，二段 594/58604）。"
     "这条断言同时守住 delta 的定义（seg2 - seg1），防止有人把方向写反 ——"
     "方向反了不会报错，只会让「更难」显示成「更容易」。"),

    ("BB53 就业指标码不在字典里（口径无主）",
     """SELECT COUNT(*) FROM (
            SELECT metric_code FROM ref_employment_metric
            UNION ALL
            SELECT metric_code FROM ref_major_employment) t
        WHERE t.metric_code NOT IN (
            SELECT metric_code FROM ref_employment_indicator)""",
     "★ 对准**失效姿势**：出现字典外的指标码。"
     "ref_employment_indicator 是就业口径的唯一权威（G-19）：单位、值域、"
     "比较方向、可比组都由它定义。一旦有人新写了一个码却忘了进字典，"
     "字段校验会静默跳过这行——不报错、不崩，只是这个数永远没人校验、"
     "也没法和别的学校比较。实测校级+专业级曾出现 5 种口径混在一个码里，"
     "字典外的码同样是「看起来有数据、其实不可比」。"),

    ("BB54 就业指标值越出字典值域（抽错列）",
     """SELECT
          (SELECT COUNT(*) FROM ref_employment_metric m
             JOIN ref_employment_indicator d ON d.metric_code=m.metric_code
            WHERE (d.valid_min IS NOT NULL AND m.value_num < d.valid_min)
               OR (d.valid_max IS NOT NULL AND m.value_num > d.valid_max))
        + (SELECT COUNT(*) FROM ref_major_employment m
             JOIN ref_employment_indicator d ON d.metric_code=m.metric_code
            WHERE ((d.valid_min IS NOT NULL AND m.value_num < d.valid_min)
                OR (d.valid_max IS NOT NULL AND m.value_num > d.valid_max))
              AND coalesce(m.note,'') NOT LIKE '%[QUARANTINED]%'
              AND coalesce(m.note,'') NOT LIKE '%[SUPERSEDED]%'
              AND NOT (
                    m.metric_code LIKE '%_rate'
                AND m.grad_count IS NOT NULL AND m.grad_count > 0
                AND m.employed_count IS NOT NULL
                AND ABS(m.employed_count * 100.0 / m.grad_count
                        - m.value_num) <= 0.05))""",
     "★ 对准**失效姿势**：值落在合理区间之外。"
     "区间不是用来判定「学校差」的，是**抽错列的探测器**："
     "落实率<50 几乎都来自「毕业去向分布」表——六个分项合计 100%，"
     "抽取器取了最后一个百分比（往往是待就业占比），方向完全反了"
     "（实测 95 条，最低 1.27%）。校级就业率<50 则来自把「灵活就业率」"
     "/「高质量就业率」/「待就业率」当成就业率（实测 6 条）。"
     "这些错误不会被抽取器报错，只会在值域边界露馅。"
     "★ 例外（人数列可自证）：率值 = employed_count/grad_count 四舍五入到"
     "两位小数时，说明该值不是抽错的分项占比，而是小样本的真实低值"
     "（四川工业科技学院 2022 酿酒工程 14 人就业 4 → 28.57%，"
     "汽车检测与维修技术 6 人就业 2 → 33.33%）。豁免**只**适用于"
     "metric_code 以 `_rate` 结尾、且两列人数都存在并算术吻合的行；"
     "缺人数列或算术不符的低值照旧报错，检测能力不降级。"
     "★ 与 v_major_employment / AV09 同口径：只测**存活行**。"
     "已隔离（[QUARANTINED]）与已覆盖（[SUPERSEDED]）的行是「已识别并"
     "处置过的坏值」，行数仍在 stats 里可查，不该让每次巡检都报同一条。"),

    ("BB55 就业率与毕业去向落实率口径串台",
     """SELECT COUNT(*) FROM ref_employment_metric
        WHERE (metric_code='graduation_rate'
               AND (note LIKE '%「就业率」%' OR note LIKE '%「初次就业率」%'))
           OR (metric_code='employment_rate'
               AND (note LIKE '%「毕业去向落实率」%' OR note LIKE '%「去向落实率」%'))""",
     "★ 对准**失效姿势**：指标码与原文标签方向相反。"
     "宽口径（毕业去向落实率：就业+升学+出国+灵活就业）与窄口径"
     "（就业率：签约就业）差 1~3 个百分点，**含义不同、不可同列比较**。"
     "2026-12-09 前 `employment_report_seed.py` 把两者都映射成 "
     "`employment_rate`，校级 115 行里 91 行其实是宽口径——"
     "修法是以原文标签反推指标码，并在这条断言里锁死二者不得串台。"
     "note 里保存了原文标签，所以这是可审计的逐行核对，不是比例阈值。"),

    ("BB56 就业指标单位与字典不一致",
     """SELECT COUNT(*) FROM ref_major_employment m
         JOIN ref_employment_indicator d ON d.metric_code=m.metric_code
        WHERE m.unit IS NOT NULL AND m.unit <> d.unit_canonical""",
     "★ 对准**失效姿势**：同一指标两种单位。"
     "专业级导入器曾把平均月收入写成 `元`、校级写 `元/月`，"
     "两边看起来都是「钱」，聚合时被当成同量纲相加。"
     "修法是单位只由 ref_employment_indicator.unit_canonical 提供"
     "（导入器的 METRIC_UNIT 只作字典缺行时的兜底），"
     "本断言守住「归一只做一次」。"),

    ("BB57 同一可比组里比较方向自相矛盾",
     """SELECT COUNT(*) FROM (
          SELECT comparable_group FROM ref_employment_indicator
           GROUP BY comparable_group HAVING COUNT(DISTINCT direction)>1)""",
     "★ 对准**失效姿势**：同组混用升/降序。"
     "comparable_group 定义了「哪些指标可以放在一起比较」，"
     "direction 定义了「数值大是好还是坏」。同一组里若一个 higher_better、"
     "一个 lower_better，按同一套排序规则展示就会自相矛盾。"
     "实测薪资四档曾出现 le_6000=lower_better / gt_10000=higher_better / "
     "中间两档 neutral —— 但四档是同一分布的构成（合计≈100%），"
     "必须全组 neutral，方向语义写进 definition 而不是 direction。"),

    ("BB58 体检非色觉硬限缺专业绑定（会误杀全校）",
     """SELECT COUNT(*) FROM school_physical_rule
        WHERE source='charter'
          AND (major_list IS NULL OR TRIM(major_list)='')""",
     "★ 对准**失效姿势**：章程里的专业级体检限制没绑到专业，却落成了校级硬限。"
     "G-11e 扩了口吃/发音/听力/嗅觉触发词后最怕这个："
     "「英语专业不招收有口吃…」若抽不到「英语」，系统会把它当成全校限制，"
     "让所有专业的口吃考生都被拦 —— 误杀比漏报更严重。"
     "正确做法见 `school_physical_rule._before_majors()`：认不出专业就不落规则。"
     "本断言要求 **source='charter' 的每条规则都必须有非空 major_list**，"
     "不设数量阈值（踩坑 #55）。"),

    ("BB59 G-06 三位一体计划缺来源或缺计划数",
     """SELECT COUNT(*) FROM g06_plan_item i
         LEFT JOIN g06_plan_source s ON s.source_id=i.source_id
        WHERE s.source_id IS NULL
           OR i.plan_count IS NULL OR i.plan_count<=0
           OR TRIM(i.major_name)=''
           OR s.charter_url IS NULL OR TRIM(s.charter_url)=''""",
     "★ 对准**失效姿势**：三位一体计划行没有来源、没有专业名或没有计划数。"
     "G-06 的计划层来自各校官方章程，不是考试院一张全量表。一旦某行丢了 charter_url，"
     "就再也无法回查原文；一旦 plan_count 为空或 0，就等同于凭投档线反推计划数的前兆。"
     "宁可少收，也不落无源/无数行。"),

    ("BB60 G-06 来源标 ok 却没落计划或没留证据",
     """SELECT COUNT(*) FROM g06_plan_source
        WHERE parse_status='ok'
          AND (item_count<=0 OR sha256 IS NULL OR local_path IS NULL)""",
     "★ 对准**失效姿势**：解析状态说成功，实际没有计划行或没有缓存证据。"
     "「抓到页面但没抽到表格」必须标 no_plan_table，不能标 ok；"
     "否则页面结构一变，旧 ok 状态会掩盖整校计划静默消失，巡检还以为是正常空表。"),

    ("BB61 G-06 校级计划行缺来源或缺可读计划",
     """SELECT COUNT(*) FROM g06_school_plan
        WHERE source_url IS NULL OR TRIM(source_url)=''
           OR topic_url IS NULL OR TRIM(topic_url)=''
           OR sha256 IS NULL OR local_path IS NULL
           OR (plan_total IS NOT NULL AND plan_total<=0)
           OR (plan_total IS NULL AND TRIM(COALESCE(group_detail,''))='')""",
     "★ 高水平大学简章常只公布总量或专业组，不公布分专业人数，"
     "这类行落 g06_school_plan 而不是 g06_plan_item。失效姿势是："
     "校级行丢了官方链接/缓存证据，或总量写成 0、总量与组明细同时为空 —— "
     "此时「有计划层」只是假象。宁可留 NULL 并注明原文，也不填 0 冒充数据。"),

    ("BB65 G-06 来源状态取值非法或与明细自相矛盾",
     """SELECT COUNT(*) FROM g06_plan_source
        WHERE parse_status NOT IN ('ok','no_plan_table','source_withdrawn')
           OR (parse_status='ok' AND item_count<=0)
           OR (parse_status='source_withdrawn' AND item_count>0)""",
     "★ 对准**失效姿势**：状态字段被写成任意字符串，或状态与行数互相打脸。"
     "`source_withdrawn`（校方原件已下架，接口明确返回「文章已下架」）"
     "必须保持 item_count=0；若它有行，说明有人拿第三方转载补了数。"
     "`ok` 必须 item_count>0；否则 BB60 会同时报错，两处口径必须一致。"),

    ("BB66 G-06 已有 ok 来源被降级为「没表」",
     """SELECT COUNT(*) FROM g06_plan_source s
        WHERE s.parse_status='no_plan_table'
          AND EXISTS (SELECT 1 FROM g06_plan_item i WHERE i.source_id=s.source_id)""",
     "★ 对准**失效姿势**：来源自称「抓到页面但没抽到表格」，却挂着计划行。"
     "真实成因是 HTML 里本来就没表（计划在图片/PDF 里，由 OCR 采集器落库），"
     "而 `g06_plan_collect` 对同一 URL 只解析 HTML，于是把已验证的 ok 源"
     "改写成 no_plan_table。2026-12-12 实测命中 9 源（杭电/浙江海洋/浙江警察/"
     "温大/杭医等），已在 write_one() 加状态闸门拦截。"
     "这条断言守住「状态是事实，不是最后一次尝试的结果」。"),

    ("BB67 G-06 计划行专业名是类别标签（rowspan 左补把科类顶进专业名列）",
     """SELECT COUNT(*) FROM g06_plan_item
        WHERE TRIM(COALESCE(major_name,'')) IN
              ('普通类','艺术类','体育类','单独考试','其他类','师范类',
               '文史类','理工类','综合类','高职类','中职类')
           OR (TRIM(COALESCE(category,''))<>''
               AND TRIM(major_name)=TRIM(category))""",
     "★ 对准**失效姿势**：rowspan 跨的是**末尾**列（科类/专业仍在行首）时，"
     "不展开的 parse_rows 会左补 None，把「普通类」顶进专业名列，"
     "而计划数碰巧还对 → 合计 = 官方总量，总量闸门**完全看不出异常**，"
     "却是静默错数（3 个专业名里 2 个是「普通类」）。"
     "2026-12-12 实测该形态可完全绕过「合计对不上才展开」的兜底，"
     "故 parse_plan() 增加第二触发条件 `_major_names_look_like_category()`；"
     "本断言守住库内不出现类别标签当专业名。"),

    ("BB20 章程结构化数据为空",
     """SELECT CASE WHEN (SELECT COUNT(*) FROM school_charter) = 0
                   OR (SELECT COUNT(*) FROM charter_clause) = 0
              THEN 1 ELSE 0 END""",
     "章程表一旦被清空，physical_limit / subject_min / language_limit 会全部变 NULL。"
     "失效姿势极其隐蔽：不报错、不崩，方案照常生成，只是**所有体检/选考/语种"
     "风控全部失效**。2026-12-07 重建 v_program_charter_gate 视图时"
     "就发生过一次（2,849 → 0），靠快照比对才发现。"
     "这条断言把「表空」变成显式失败，而不是等到用户发现方案里全是风险"),

    ("BB21 目标年体检条款覆盖率过低",
     """SELECT COUNT(*) FROM (
          SELECT year FROM v_program_gate_all
           WHERE batch = '一段'
           GROUP BY year
          HAVING COUNT(*) > 1000
             AND SUM(CASE WHEN physical_limit IS NOT NULL
                           AND physical_limit <> '' THEN 1 ELSE 0 END) * 10
                 < COUNT(*))""",
     "体检条款覆盖率低于 10% 意味着该年的退档风控形同虚设。"
     "实测 2026 一段：17,403 个单元里 13,861 个有条款（79.6%），达标。"
     "这条守住的是「方案能给出真实体检提示」这个前提"),

    ("BB30 章程正文被 div 配平截断（体检条款整段丢失）",
     """SELECT COUNT(*) FROM (
          SELECT sc.school_id
            FROM school_charter sc
           WHERE sc.parse_status = 'ok'
             AND sc.text_len > 0
             AND sc.clause_count = 0
             AND EXISTS (SELECT 1 FROM v_program_gate_all g
                          WHERE g.school_id = sc.school_id
                            AND g.year = 2026 AND g.batch = '一段')
           GROUP BY sc.school_id)""",
     "正文很长（text_len 大）却**一条条款都抽不出来**，且这所学校在 2026 一段"
     "有招生单元 —— 这是「章程正文被截断」的典型指纹。"
     "根因（踩坑 #54）：etl/charter_extract.py 用 `<div class=\"content\">(.*?)</div>` "
     "非贪婪正则抓正文，在**第一个** </div> 处收工，"
     "而章程正文里嵌着学费表/招生计划表（单元格本身是 <div>），"
     "于是「体检要求 / 身体条件 / 录取规则 / 校区地址」整段丢失。"
     "失效姿势极其隐蔽：parse_status 仍是 'ok'、text_len 也 > 300，"
     "巡检完全看不出来 —— 实测 435 篇章程因此零条款，"
     "涉及 1,003 个 2026 一段招生单元。"
     "修法：按 <div> 嵌套深度配平截取（extract_content_block）。"
     "修后：条款 14,012 → 15,970，零条款院校 65 → 0，"
     "2026 一段体检条款覆盖 13,861 → 15,265。"
     "这条断言把「正文在、条款没了」变成显式失败"),

    ("BB31 母体映射指向不存在的院校",
     """SELECT COUNT(*) FROM core_school_parent p
        WHERE p.child_id NOT IN (SELECT school_id FROM core_school)
           OR p.parent_id NOT IN (SELECT school_id FROM core_school)
           OR p.child_id = p.parent_id""",
     "母体映射表把校区/医学部挂到母公司。挂错了会导致："
     "① 挂到不存在的 school_id → 继承链断裂，章程继承静默失效；"
     "② 自己挂自己 → 视图里产生自引用行。"
     "另外医学部/境外校区**不允许**继承 —— 它们的章程与主校不同，"
     "继承会把「主校无限制」错误套到医学部上（漏报变误报，方向不安全）"),

    ("BB32 医学部/境外校区的章程被错误继承",
     """SELECT COUNT(*) FROM core_school_parent p
        WHERE p.relation IN ('medical', 'overseas')
          AND EXISTS (SELECT 1 FROM v_charter_gate g
                       WHERE g.school_id = p.child_id
                         AND g.match_type = 'parent')""",
     "医学部（浙大医学院、北大医学部、上交医学院、复旦医学院）"
     "与境外校区（厦大马来西亚）**必须单独抓章程**，不能继承母校。"
     "实测上海交大的章程里写明「医学院各专业体检标准…色盲、色弱者不予录取」，"
     "而浙大章程写的是「艺术与科技、美术学专业不招收色盲考生」——"
     "两条规则**适用范围完全不同**，互相继承必然一方误报。"
     "医学部章程通常更严（临床医学、口腔医学），"
     "继承主校会把「主校无限制」套上去 → 漏报变误报，方向不安全"),

    ("BB33 章程抽到了却关联不上（抓到=白抽）",
     """SELECT COUNT(*) FROM school_charter sc
        WHERE sc.match_type = 'none'
          AND sc.clause_count > 0
          AND sc.school_id IS NULL
          AND EXISTS (SELECT 1 FROM core_school cs
                      WHERE cs.name = sc.school_name)""",
     "★ 对准**失效姿势**而不是结果比例（踩坑 #55/#60）。"
     "抓到了、解析了、条款也抽出来了，却因为标题带年份前缀"
     "（「2025长沙科技学院」）或文书后缀（「…招生章程（无军籍）」）"
     "而**关联不上任何院校** —— 条款等于白抽："
     "charter_clause 里有，v_charter_gate 里没有，"
     "于是这所学校的所有招生单元都拿不到体检/选考/语种/性别风控。"
     "实测修这条之前有 22 篇这种孤儿章程（国防科技大学、"
     "陆军军医大学、西藏警官高等专科学校等）。"
     "根因：etl/charter_index.py 只剥 `^\\d{4}年`（不剥裸年份 `^\\d{4}`），"
     "且 charter_extract.py 的匹配器没有清洗兜底。"
     "修法：clean_title() 统一清洗 + 匹配器加 cleaned 档 + "
     "10 条教育部 2026 升格更名进 core_school_alias。"
     "修后 match_type='none' 从 22 → 1。\n"
     "★ 剩下的那 1 篇（空军军医大学 2022）是**正确的不匹配**："
     "主数据里根本没有这个实体，也没有任何招生单元 —— "
     "所以断言限定「core_school 里确实存在同名院校」。"
     "否则就成了「要求主数据必须补齐所有历史院校」的错误断言。"
     "同时要求 school_name 是**清洗后**的校名："
     "若 ETL 只在匹配时清洗、却把脏名存进库，"
     "core_school.name = sc.school_name 这个条件仍会命中，断言照样抓得到"),

    ("BB34 体检放宽条款被误判成硬限制（方向反了）",
     """SELECT COUNT(*) FROM charter_clause cc
        WHERE cc.category = 'physical'
          AND cc.operator = 'restrict'
          AND (cc.value LIKE '%均无身高%'
               OR cc.value LIKE '%无身高要求%'
               OR cc.value LIKE '%没有体检要求%'
               OR cc.value LIKE '%无特殊体检限制%'
               OR cc.value LIKE '%不设体检要求%'
               OR cc.value LIKE '%不设录取体检要求%')
          -- ★ 必须排除「**同时含真限制**」的句子：
          --   「…环境工程专业不录取色弱考生，未提及专业没有体检要求限制。」
          --   这句前半是**真限制**（环境工程不录取色弱），
          --   后半才是放宽 —— 整句必须维持 restrict，
          --   否则会把「环境工程不录取色弱考生」这条真限制直接抹掉。
          AND cc.value NOT LIKE '%不录取%'
          AND cc.value NOT LIKE '%不予录取%'
          AND cc.value NOT LIKE '%不能录取%'
          AND cc.value NOT LIKE '%不招收%'
          AND cc.value NOT LIKE '%患有%'
          AND cc.value NOT LIKE '%色盲%'
          AND cc.value NOT LIKE '%色弱%'
          AND cc.value NOT LIKE '%色觉%'
          AND cc.value NOT LIKE '%疾病%'
          AND cc.value NOT LIKE '%不能报考%'""",
     "★ 「**放宽**表述」被记成「硬限制」= 方向完全反了。"
     "「学校所有招生专业均无身高要求」说的是**没有门槛**，"
     "若记成 physical/restrict："
     "① 家长端会误以为该专业有体检门槛；"
     "② 更糟 —— volunteer_pool.physical_flags() 的关键词粗判会检查"
     "「身高|体重|BMI」是否出现在 physical_limit 里，"
     "含「身高」二字的**放宽**条款会给身高不达标的考生**误打受限标记**。"
     "实测长沙科技学院「第十七条 学校所有招生专业均无身高要求」正是这种情况。"
     "修法：新增 physical/free 算子（放宽 = 方向相反，必须单独一个字段），"
     "配 _has_hard_physical_restriction()："
     "① 剥掉否定前缀再找后果词（「均无身高」的「身高」是被否定对象，不是限制）；"
     "② 「除…外」例外作用域里的受限词仍判为限制；"
     "③ 正向量门槛（「男生净身高170CM以上」）判为加严；"
     "④ free 匹配不得跨编号条目边界、且匹配文本内必须有物理关键词"
     "（否则「无男女比例限制」会被吸进 physical/free）。"
     "修后 physical/free 172 条，含身高字样的 3 条**全部是放宽语义**。"
     "\n"
     "★ 断言本身也要区分「纯放宽」与「放宽+真限制」："
     "后者必须留在 restrict —— 抹掉它等于抹掉一条真体检限制。"
     "断言里那串 NOT LIKE 就是这条护栏。"),

    ("BB35 校级学费区间自相矛盾（G-05）",
     """SELECT COUNT(*) FROM school_fee_range
        WHERE tuition_lo IS NULL OR tuition_hi IS NULL
           OR tuition_lo <= 0
           OR tuition_lo > tuition_hi
           OR tuition_hi > 300000""",
     "区间是**展示与筛选**的唯一依据，反了就等于告诉家长「学费 5000–3000」。"
     "上界 300,000 元是中外合作境外段的天花板（实测最高 225,000），"
     "超过它说明抓到了「四年共计」或非元/年单位的数字。"),

    ("BB36 校级学费被冒充成专业学费（口径混写）",
     """SELECT
          (SELECT COUNT(*) FROM core_program WHERE tuition IS NOT NULL AND tuition < 2000)
        + (SELECT COUNT(*) FROM vol_plan_slot WHERE tuition IS NOT NULL AND tuition < 2000)""",
     "★ `core_program.tuition` / `vol_plan_slot.tuition` 的语义是「**该专业**的学费」，"
     "只能来自专业级来源（school_plan_item）。"
     "章程里是**校级多档**（一校 1~26 个金额），直接回填就是拿校级值冒充专业值。"
     "\n"
     "为什么用「<2000 元」当判据：章程 4,286 条学费条款里有 1,605 条不是学费 ——"
     "「国家奖学金 10000 元/年」「住宿费 1200 元/年」「暖气费 100 元/年」"
     "全都带「元/年」，会被学费正则一并收走。公办专科最低约 2,500 元，"
     "**2,000 元以下不可能是学费**，出现即说明混进了奖助/住宿/杂费。"
     "\n"
     "实测修复前 vol_plan_slot 有 48 行 500/700/800 元，导出成「专业学费 500 元」。"
     "修法：引擎侧只落专业级值 + 已存方案槽位置空 + 导出侧对 <2000 回落校级区间。"),

    ("BB37 办学地点提取出了行政区划词（G-05）",
     """SELECT COUNT(*) FROM school_location
        WHERE city IS NOT NULL
          AND (city = '' OR city LIKE '%省%' OR city LIKE '%治区%'
               OR city LIKE '%自治%' OR city LIKE '%示范%' OR city LIKE '%位于%'
               OR length(city) > 6)""",
     "章程的 campus 条款 3,180 条**全是通讯地址**（「湖南省衡阳市珠晖区…招生就业处…电话0734-…」），"
     "直接当「校区」导出会误导家长。清洗后提省市，但定位容易偏："
     "「河北农业大学（河北省保定市）」里第一个「河北」是校名、"
     "「河北省」后接「保定市」才是市；「大连市金普新区」不能把市名一起剥掉。"
     "市名里出现「省/治区/自治/示范/位于」或超过 6 字，说明定位偏了 ——"
     "宁可留空也不写错。"),

    ("BB69 2026 招生单元学费覆盖率跌破基线（G-05 扩面）",
     """SELECT CASE
          WHEN (SELECT COUNT(*) FROM core_program WHERE year=2026) = 0 THEN 0
          WHEN (SELECT COUNT(*) FROM core_program p WHERE p.year=2026
                  AND (p.tuition IS NOT NULL
                       OR p.school_id IN (SELECT school_id FROM school_fee_range
                                           WHERE year=2026))) * 100
               / (SELECT COUNT(*) FROM core_program WHERE year=2026) < 65
          THEN 1 ELSE 0 END""",
     "★ 2026-12-13 之前覆盖率只有 28.9%：`charter_clause` 的 tuition 正则只认"
     "「金额+元+/年」一种形态，而真实章程主流是「每学年6000元」（单位前置）、"
     "「每生每学年5100元」、「文科类专业 4700元」（裸数字）和**逐专业学费表**"
     "（单元格是裸数字「5000」）—— 1,259 个有章程有学费的院校一条都没抽到。"
     "补齐 `charter_fee_prose` / `charter_fee_table` 两个抽取器后达 72.1%。"
     "此断言守住 65% 基线：掉下来说明抽取器被改坏或章程缓存被清。"
     "★ 阈值只许上调，不许为「通过」而下调 —— 下调前先查清是哪一类写法丢了。"),

    ("BB71 预测覆盖率必须按批次统计（G-23r）",
     """SELECT CASE
          WHEN (SELECT COUNT(*) FROM admit_record
                WHERE year=2026 AND batch='一段') = 0 THEN 0
          WHEN (
              SELECT COUNT(*) FROM admit_record a
              JOIN core_program p ON p.program_id=a.program_id
              WHERE a.year=2026 AND a.batch='一段'
                AND EXISTS (SELECT 1 FROM vol_rank_forecast f
                            WHERE f.lineage_key=p.lineage_key
                              AND f.target_year=2026 AND f.batch='一段')
          ) * 100 / (SELECT COUNT(*) FROM admit_record
                     WHERE year=2026 AND batch='一段') < 85
          THEN 1 ELSE 0 END""",
     "★ 查预测时不带 batch 会把「只有二段预测」的 1,117 个一段单元也算成已覆盖，"
     "覆盖率虚高 6 个百分点（93.4%→实际 76.1%）。`attach_forecasts()` 是严格按 "
     "`target_year + batch` 查的，这些单元实际拿不到预测，在 `build_plan()` 里被 "
     "`if not f: continue` 整批跳过，从来进不了 80 志愿方案。"
     "本断言守住按批次配对的 85% 下限：掉下来说明本段代理没写、被删，"
     "或有人又用跨批次预测冒充覆盖。"
     "★ 阈值只许上调；下调前先查清是哪一个批次的缺口扩大了。"),

    ("BB40 校级体检规则失效：空表 / 孤儿 / 空清单（G-23c）",
     """SELECT
          CASE WHEN (SELECT COUNT(*) FROM school_physical_rule) = 0 THEN 1 ELSE 0 END
        + (SELECT COUNT(*) FROM school_physical_rule
            WHERE major_list IS NULL OR major_list = ''
               OR condition_key NOT IN ('color_weak','color_blind','color_recognition',
                                        'height_male','height_female',
                                        'naked_eye_48','naked_eye_50',
                                        'hepatitis_surface_antigen',
                                        -- G-11e：国标 III-7/III-8 已有这两个键，
                                        -- 校级加严（「不招收口吃考生」）也要能落库
                                        'speech_facial','hearing_loss')
               OR severity NOT IN ('major','reject','advice','warn')
               OR NOT EXISTS (SELECT 1 FROM charter_clause cc
                               WHERE cc.clause_id = school_physical_rule.clause_id))""",
     "国标 ref_physical_rule 只有 20 条；各校自己加的专业清单此前只躺在"
     "charter_clause.raw_text 里，判定器根本不读 → 全部漏报。"
     "结构化后有两种静默失效姿势：ETL 没跑成（整表为空，看着「没限制」）、"
     "或抽出来的规则 clause_id 不存在 / major_list 为空 / condition_key "
     "不在判定器认识的范围里（规则永远匹配不上，等于白抽）。G-23r 又加了"
     "身高/视力/乙肝表面抗原三类键，同样必须在白名单里。"
     "本断言同时守住「表不空」和「每条规则可用且可溯源」。"),

    ("BB41 校级体检规则抽出来了却没进判定（G-23c）",
     """SELECT CASE WHEN EXISTS (
          SELECT 1 FROM school_physical_rule
         ) AND NOT EXISTS (
          SELECT 1 FROM cached_physical_gate
           WHERE rule_id LIKE 'S-%' AND decision = 'block'
         ) THEN 1 ELSE 0 END""",
     "踩坑 #60「抓到 ≠ 用上」：规则表里有 412 条校规，但 judge() 若没读它，"
     "cached_physical_gate 的 rule_id 就全是国标（I-*/II-*/III-*），"
     "一个 S-* 都没有 —— 页面显示「无限制」，家长以为体检没问题。"
     "本断言要求至少有一条校级规则真正落到判定缓存里。"),

    ("BB42 二段边界提示常量已过期（G-23p）",
     """SELECT
          CASE WHEN (SELECT MAX(min_rank) FROM v_program_line
                      WHERE year=2026 AND batch='二段' AND enroll_level='本科')
                    > 206636 THEN 1 ELSE 0 END
        + CASE WHEN (SELECT MAX(band_lo) FROM vol_rank_forecast
                      WHERE target_year=2026 AND batch='二段')
                    > 258163 THEN 1 ELSE 0 END
        + CASE WHEN (SELECT MAX(f.band_lo) FROM v_program_line v
                       JOIN vol_rank_forecast f
                         ON f.target_year=2026 AND f.batch='二段'
                        AND f.lineage_key=v.lineage_key
                      WHERE v.year=2026 AND v.batch='二段' AND v.enroll_level='本科')
                    > 198456 THEN 1 ELSE 0 END
        + CASE WHEN (SELECT cumulative FROM admit_score_rank
                      WHERE year=2026 AND category='普通类' AND score=494)
                    <> 184816 THEN 1 ELSE 0 END""",
     "G-23p 的家长端提示写死了四个实测常量：二段波动带下沿上限 258,163、"
     "二段本科 band_lo 上限 198,455（**不是**投档位次上限 206,636 —— "
     "拿投档位次当保底阈值会漏判 19.8 万–20.7 万这一段）、一段线位次 184,816。"
     "数据一旦更新而常量没跟着改，提示就会变成**过期信息** —— "
     "比没有提示更糟，因为家长会当真。本断言把常量和数据绑在一起，"
     "漂移即报警，逼着重新测量。"),

    ("BB43 G-23q 代理预测不得冒充自身历史（跨段/覆盖防线）",
     """SELECT COUNT(*) FROM vol_rank_forecast f
        WHERE (f.method LIKE 'proxy_%') <> (f.volatility_source = 'proxy')
           OR (f.method LIKE 'proxy_%' AND (
                f.hist_years <> 0
                OR f.ref_year >= f.target_year
                OR EXISTS (
                    SELECT 1 FROM v_program_line v
                     WHERE v.lineage_key = f.lineage_key
                       AND v.batch = f.batch
                       AND v.year < f.target_year
                       AND v.min_rank IS NOT NULL
                )
           ))
           OR (f.method NOT LIKE 'proxy_%' AND f.volatility_source = 'proxy')""",
     "代理预测只能用同校同层次的**本段**peer 给本段无历史的 lineage 兜底。"
     "两种静默失效姿势必须拦住：(1) 有自身二段历史却被代理行覆盖 → "
     "把真实的本校专业差异抹平成同校平均，等于 G-23a 跨段串用的同类错误；"
     "(2) method 与 volatility_source 不一致 → 前端/导出会把代理当自身历史，"
     "家长看到「有 5 年数据」其实一个都没有。hist_years 必须为 0，"
     "ref_year 必须早于目标年（防止偷看答案）。"),

    ("BB44 G-23r 校级非色觉阈值越界（身高/视力）",
     """SELECT COUNT(*) FROM school_physical_rule
        WHERE (condition_key IN ('height_male','height_female')
               AND (threshold_min IS NULL OR threshold_min < 120 OR threshold_min > 220
                    OR (threshold_max IS NOT NULL AND threshold_max < threshold_min)))
           OR (condition_key IN ('naked_eye_48','naked_eye_50')
               AND threshold_min IS NOT NULL
               AND (threshold_min < 4.0 OR threshold_min > 5.2))
           OR (condition_key = 'hepatitis_surface_antigen'
               AND threshold_min IS NOT NULL)""",
     "身高阈值单位是厘米（1.83 米必须存成 183），视力阈值是 4.0–5.2 的"
     "小数视力。单位写错不会报错，只会让所有考生都误命中或都不命中 —— "
     "这是比规则缺失更危险的静默失效。乙肝表面抗原是布尔条件，不该带阈值。"),

    ("BB45 专业级性别/语种条款被提升成校级限制（作用域泄漏）",
     """SELECT COUNT(*) FROM charter_clause
        WHERE category IN ('language','gender')
          AND operator = 'restrict'
          AND scope <> 'all'""",
     "★ 对准**失效姿势**而不是结果比例（踩坑 #55）。"
     "章程里的性别/语种限制**几乎全是专业级的**（「英语专业限英语语种」"
     "「助产专业限招女生」），但旧实现用 MAX() 把它们提升成**校级**限制 → "
     "实测 20 校 275 个 2026 一段招生单元被误拦，其中 185 个所在学校"
     "连 language_free 都没有，等于「全校只招英语考生」。"
     "专业级条款必须落 charter_scoped_clause（每专业一行），"
     "绝不能出现在 charter_clause 里 —— 出现了就是作用域泄漏。"),

    ("BB46 校级限制条款缺校级量词（专业级限制泄漏到校级）",
     """SELECT COUNT(*) FROM charter_clause c
        WHERE c.category IN ('language','gender')
          AND c.operator = 'restrict'
          AND c.scope = 'all'
          AND c.raw_text NOT LIKE '%所有专业%'
          AND c.raw_text NOT LIKE '%各专业%'
          AND c.raw_text NOT LIKE '%各招生专业%'
          AND c.raw_text NOT LIKE '%全校%'
          AND c.raw_text NOT LIKE '%全部专业%'""",
     "★ 对准**失效姿势**而不是「闸门数量 ≤ N」——后者一遇到合法新增校级条款就误报，"
     "且阈值 5 恰好等于当前真值，属于把现状写死（踩坑 #55 的反面）。"
     "真正的失效姿势是：**专业级**条款（「英语专业限英语语种」「助产专业只招女生」）"
     "被提升成 `scope='all'`。这类原文不会带校级量词（所有专业/各专业/全校/全部专业）。"
     "在修复前快照上本断言命中 19/20 条泄漏；唯一漏掉的那条是「入校后公共外语教学语种」，"
     "由作用域判定器的教学/应试分离负责拦截。"),

    ("BB47 专业级作用域条款悬空（空/跨校/虚构专业）",
     """SELECT COUNT(*) FROM charter_scoped_clause sc
        JOIN school_charter s ON s.charter_id = sc.charter_id
        WHERE TRIM(sc.scope) IN ('', 'all')
           OR (sc.school_id IS NOT NULL AND sc.school_id <> s.school_id)
           OR NOT EXISTS (
                SELECT 1 FROM core_program p
                 WHERE p.base_name = TRIM(sc.scope)
                    OR p.enroll_name = TRIM(sc.scope)
                    -- ② 群组词：「中外合作办学」「高本贯通」「国际班」
                    --    由 v_program_scoped_gate 按「限定词出现在括号里」匹配。
                    OR instr(p.base_name, '(' || TRIM(sc.scope) || ')') > 0
                    OR instr(p.base_name, '（' || TRIM(sc.scope) || '）') > 0
                    OR instr(p.enroll_name, '(' || TRIM(sc.scope) || ')') > 0
                    OR instr(p.enroll_name, '（' || TRIM(sc.scope) || '）') > 0
                    -- ③ 学科门类词：「艺术类」「体育类」→ base_name 前缀
                    OR (   TRIM(sc.scope) LIKE '%类'
                       AND length(TRIM(sc.scope)) <= 6
                       AND substr(p.base_name, 1, length(TRIM(sc.scope)) - 1)
                           = substr(TRIM(sc.scope), 1, length(TRIM(sc.scope)) - 1) ))""",
     "★ 只查**真正危险**的三种悬空：空作用域、条款 school_id 与章程不符、"
     "指向全库都不存在的虚构专业名。这会让 v_program_scoped_gate 永远匹配不到单元，"
     "属于「抽到了但没用上」（同 BB33）。"
     "★ 绝不能断言「该校必须招这个专业」—— 章程提到「英语专业限英语语种」"
     "但该校在浙江根本不投放英语名额是**合法 no-op**，不是在库数据错误。"
     "实测这种合法 no-op 有 529 行（如北航/北工大/天津科大），"
     "按旧写法会全部误报，正是「把结果比例当失效姿势」的坑 #55。"
     "★ 2026-12-08（Task #89）：scope 有三种合法形态 —— 具体专业名、"
     "群组词（中外合作办学/高本贯通/国际班）、学科门类词（艺术类/体育类）。"
     "后两种不在 core_program 的 base_name/enroll_name 里，"
     "必须按 v_program_scoped_gate **同一个匹配口径**放行 —— "
     "否则断言和视图各说一套，要么漏报要么误报。"),

    ("BB48 单科门槛作用域泄漏到校级（专业级门槛被当成全校门槛）",
     """SELECT COUNT(*) FROM charter_clause
        WHERE category = 'single_subject'
          AND COALESCE(scope, 'all') <> 'all'""",
     "★ 对准**失效姿势**（踩坑 #55），不设任何数量阈值。"
     "单科门槛在 `volunteer_plan.HARD_RISK` 里是**硬拦截**"
     "（`SINGLE_SUBJECT_MARGIN` 不参与末位补位、不被 donor 补回），"
     "所以「英语专业英语≥110」一旦落成 scope='all'，"
     "该校**所有**专业的考生都会被拦掉 —— 失效姿势是误杀，不是漏报。"
     "旧实现实测 137/260 行 scope 不是 'all'（`6.英语、翻译`、"
     "`（四）\"高本贯通\"`、`科学与技术、软件工程…4个中外合作办学`），"
     "而 `v_charter_gate.subject_min` 又不过滤 scope，"
     "于是这些脏作用域**全部**变成了校级门槛，涉及 89 校 2672 个 2026 一段单元。"
     "专业级条款必须落 `charter_scoped_clause`（一个作用域一行），"
     "出现任何非 'all' 的 scope 就是泄漏。"),

    ("BB49 单科门槛缺科目 / 分值越界 / 单科当总分",
     """SELECT COUNT(*) FROM (
          SELECT subject, value, 'clause' AS src FROM charter_clause
           WHERE category = 'single_subject'
          UNION ALL
          SELECT subject, value, 'scoped' FROM charter_scoped_clause
           WHERE category = 'single_subject'
        ) x
        WHERE subject IS NULL OR TRIM(subject) = ''
           OR CAST(value AS INTEGER) < 1
           OR CAST(value AS INTEGER) > 150""",
     "★ 三条都是**静默**失效，不报错、只是永远不生效或永远生效："
     "① 科目为空 → `single_subject_warn()` 拿不到 key，"
     "`scores.get(subj)` 永远 None，门槛被静默跳过（漏报）；"
     "② 浙江单科满分是 **150**，不是 750。"
     "`英语>=425` 是大学英语四级转段线、`口试>=80` 是口试分，"
     "都不是高考单科门槛 —— 混进来会让所有考生都被硬拦（误杀）；"
     "③ value 存成 '' 时 `int()` 抛异常被上层吞掉，同样静默失效。"
     "阈值 1–150 是浙江单科的物理边界，不是当前分布（踩坑 #55 反面）。"),

    ("BB22 体检判定缓存缺少目标年覆盖",
     """SELECT COUNT(*) FROM (
          SELECT pg.profile_id FROM cached_physical_gate pg
           GROUP BY pg.profile_id
          HAVING COUNT(*) > 0
             AND COUNT(DISTINCT substr(pg.program_id, 1, 4)) = 0)""",
     "体检判定缓存若只覆盖历史年份，2026 方案的体检冲突就查不出来。"
     "缓存是按 profile_id 分组的，任何一个画像缺 2026 覆盖都会让"
     "该画像的体检风控静默失效"),

    ("BB26 体检判定缓存存在非指纹分区",
     """SELECT COUNT(*) FROM cached_physical_gate
        WHERE profile_id <> 'DEFAULT' AND profile_id NOT LIKE 'PHYS-%'""",
     "缓存按 profile_id 分区，只有 DEFAULT 与 PHYS-<条件> 两种形态是合法的。"
     "TEST-500 / STAT-* / demo-* 这类一次性测试分区会堆积成百来万行垃圾，"
     "实测 1,029,294 行里有 902,339 行是测试残留。"),
    ("BB27 体检判定缓存 DEFAULT 分区含非 pass 结论",
     """SELECT COUNT(*) FROM cached_physical_gate
        WHERE profile_id = 'DEFAULT' AND decision <> 'pass'""",
     "DEFAULT 是所有**无体检异常**考生共用的分区，结论必然全是 pass。"
     "实测库里 DEFAULT 只有 1 行且是 block —— 一条 2023 年的脏数据写在了"
     "共享分区里，会给完全正常的考生造出假阳性，"
     "而且因为只覆盖 1 个 program_id，绝大多数情况根本不会命中，失效姿势极其隐蔽"),

    ("BB07 方案槽位号重复",
     """SELECT COUNT(*) FROM (
          SELECT plan_id, slot_no, COUNT(*) c
            FROM vol_plan_slot GROUP BY plan_id, slot_no HAVING c > 1)""",
     "主键已保证，此处防历史遗留与手工插入"),

    ("BB08 方案槽位越界（须 1..80）",
     """SELECT COUNT(*) FROM vol_plan_slot
        WHERE slot_no < 1 OR slot_no > 80""",
     "浙江普通类平行志愿固定 80 个，超出即为伪造"),

    ("BB09 方案槽位分档非法",
     """SELECT COUNT(*) FROM vol_plan_slot
        WHERE tier NOT IN ('冲','稳','保')""",
     "提前批是传统志愿，不允许出现它的档位名；混用即算法串线"),

    ("BB10 方案槽位指向不存在的单元",
     """SELECT COUNT(*) FROM vol_plan_slot s
        WHERE NOT EXISTS (SELECT 1 FROM core_program p
                           WHERE p.program_id = s.program_id)""",
     "槽位必须挂到真实招生单元，否则导出给考生的是一张空头志愿"),

    ("BB11 方案槽位数与声明不符",
     """SELECT COUNT(*) FROM vol_plan p
        WHERE p.slots NOT BETWEEN 1 AND 80
           OR p.slots <> (SELECT COUNT(*) FROM vol_plan_slot s
                           WHERE s.plan_id = p.plan_id)""",
     "slots 是声明值，必须等于实际槽位数，否则导出时会静默丢志愿"),

    ("BB12 考生画像选考缺失",
     """SELECT COUNT(*) FROM vol_candidate_profile
        WHERE subject_mask = 0 OR subjects = ''""",
     "选考掩码为 0 会让 subject_ok 全部判 REQ_UNKNOWN，"
     "候选池会「看起来正常但全是白名单」——这是最危险的失效姿势"),

    ("BB13 考生画像段位非法",
     """SELECT COUNT(*) FROM vol_candidate_profile
        WHERE segment NOT IN ('一段','二段')""",
     "普通类只分一段/二段，提前批不得进入本表"),

    ("BB14 考生画像位次为负",
     """SELECT COUNT(*) FROM vol_candidate_profile
        WHERE rank_c IS NOT NULL AND rank_c < 1""",
     "位次为正整数；顶尖专业可小至 1，不能为 0"),

    # ---- 方案语义层断言（BB15 起）----------------------------------------
    # BB07–BB11 只看结构（号、范围、档名、外键、计数），
    # 但一个结构完美、语义错误的方案照样会误导考生。这几条钉住
    # 2026-12-07 修掉的四个真实缺陷。

    ("BB15 方案槽位位次非单调（越难必须越靠前）",
     """SELECT COUNT(*) FROM (
          SELECT plan_id FROM (
            SELECT plan_id, slot_no, predicted_rank,
                   LAG(predicted_rank) OVER (PARTITION BY plan_id ORDER BY slot_no) prev
              FROM vol_plan_slot)
           WHERE prev IS NOT NULL AND predicted_rank < prev)""",
     "1:1 投档按考生填报顺序检索，第 1 个够线的即投档。"
     "所以整表必须按预测位次升序（越难越靠前）。"
     "早期版本在末尾做「就地交换」把末位换成低风险单元，"
     "实测把序列改成 [...33221, 48151, 36890]，末两位直接逆序"),

    # ★ 2026-12-23：档位边界改用**校准档位边界**（tier_lo / tier_hi），
    #   不再用预测波动带（band_lo / band_hi）。后者是「真实线可能落在哪」，
    #   前者才是「我能不能录」（见 etl/tier_calibration.py）。
    #   旧快照的 tier_lo/tier_hi 为 NULL → 回落用 band 口径比对，
    #   这样迁移前的历史方案也不会被误判为不自洽。
    ("BB16 方案档位与档位边界不自洽",
     """SELECT COUNT(*) FROM vol_plan_slot s
        JOIN vol_candidate_profile p ON p.profile_id = s.plan_id
       WHERE p.rank_c IS NOT NULL
         AND s.tier <> CASE
               WHEN s.tier_lo IS NULL THEN CASE
                   WHEN p.rank_c < s.band_lo THEN '保'
                   WHEN p.rank_c <= s.band_hi THEN '稳'
                   ELSE '冲' END
               WHEN p.rank_c < s.tier_lo THEN '保'
               WHEN p.rank_c < s.tier_hi THEN '稳'
               ELSE '冲' END""",
     "档位必须由 tier_of 的定义推出：rank_c < tier_lo 判保，"
     "落在 [tier_lo, tier_hi) 判稳，≥ tier_hi 判冲。"
     "档位与边界不自洽说明编排时用了另一套判定标准，"
     "方案读出来的「稳」实际是「保」"),

    ("BB17 方案末 5 位存在硬风险单元",
     """SELECT COUNT(*) FROM (
          SELECT s.plan_id FROM vol_plan_slot s
           WHERE s.slot_no > (SELECT MAX(x.slot_no) - 5 FROM vol_plan_slot x
                               WHERE x.plan_id = s.plan_id)
             AND (s.risk_flags LIKE '%PHYSICAL_LIMIT%'
               OR s.risk_flags LIKE '%SINGLE_SUBJECT_MARGIN%'
               OR s.risk_flags LIKE '%CHARTER_MISSING%')
           GROUP BY s.plan_id)""",
     "末 5 位是「前面全落空」时的最后一道网。带体检不达标 / "
     "单科不达标 / 无章程这类会真退档的标记，等于把兜底押在"
     "一个可能录取不了的位置上。"
     "2026-12-07 实测：位次 20000 + 色弱时，槽位 78 = 浙江中医药大学 口腔医学"
     "（PHYSICAL_LIMIT）留在末段 —— 根因是 _harden_tail 的「就地对调」"
     "被最后按 rank 的整体重排抵消（末段完全由 rank 决定，对调不改变 rank，"
     "所以硬风险单元被原样送回末段）。"
     "现修为从候选池补位：末段取零硬风险且 rank 落在末段区间的单元，"
     "硬风险单元因 rank 变小而自动前移"),

    ("BB18 方案缺计划数",
     """SELECT COUNT(*) FROM vol_plan_slot
        WHERE plan_count IS NULL""",
     "家长最关心的就是「这个专业今年招几个人」。计划数缺失时"
     "无法判断大小年风险，也无法在末位筛选时排除小计划专业"),

    ("BB19 方案档位概率倒挂（保档概率低于稳档）",
     """SELECT COUNT(*) FROM (
          SELECT plan_id FROM (
            SELECT plan_id,
                   MIN(CASE WHEN tier='保' THEN admit_prob END) safe_lo,
                   MIN(CASE WHEN tier='保' THEN admit_prob END) safe_min,
                   MAX(CASE WHEN tier='保' THEN admit_prob END) safe_max,
                   MIN(CASE WHEN tier='稳' THEN admit_prob END) steady_min,
                   MAX(CASE WHEN tier='稳' THEN admit_prob END) steady_max
              FROM vol_plan_slot WHERE admit_prob IS NOT NULL
             GROUP BY plan_id)
           WHERE steady_min IS NOT NULL AND safe_min IS NOT NULL
             AND steady_max > safe_min)""",
     "稳档的录取概率必须整体低于保档。早先 _prob_of 的 sigmoid 零点"
     "设在 pred_rank 而非带宽中点，且稳档只取「最接近考生位次」"
     "的一端，导致稳档概率 70–73% 与保档 73–94% 几乎重叠，"
     "方案读起来像「32 个稳 = 32 个保」。"
     "注意不能靠 LAG 取上一档：tier 的排序取决于数据库 collation，"
     "拼音序是 bao/chong/wen，取不到真正的「保」"),

    # ---- 输出层断言（BB23 起）------------------------------------------
    # 这三条针对 2026-12-07 在 #60 输出层自检中发现的三个**静默**缺陷。
    # 它们的共同特征：报错、不崩、数字看着正常，只是内容是错的。

    ("BB23 输出视图行放大（一个槽位出多行）",
     """SELECT COUNT(*) FROM (
          SELECT plan_id, slot_no, COUNT(*) c
            FROM v_vol_plan_output GROUP BY plan_id, slot_no HAVING c > 1)""",
     "v_program_gate_all 的唯一键是 (program_id, batch)，不是 program_id —— "
     "同一个单元在一段/二段各有一行。输出视图只按 program_id 关联就会放大："
     "实测二段方案 80 个槽位导出成 112 行，家长会看到 32 个重复志愿。"),

    ("BB24 输出视图丢槽位（槽位数与方案不符）",
     """SELECT COUNT(*) FROM vol_plan p
        WHERE (SELECT COUNT(*) FROM vol_plan_slot s WHERE s.plan_id = p.plan_id)
           <> (SELECT COUNT(*) FROM v_vol_plan_output o WHERE o.plan_id = p.plan_id)""",
     "输出视图用 INNER JOIN 关联考生画像。画像缺失时槽位直接消失 —— "
     "save_plan 早期只写 vol_plan_slot 不写 vol_candidate_profile，"
     "于是方案「生成成功」、导出「也成功」，但内容是空的。"),

    ("BB25 体检判定与风险标记不一致",
     """SELECT COUNT(*) FROM (
          SELECT s.plan_id FROM vol_plan_slot s
            JOIN v_vol_plan_output o
              ON o.plan_id = s.plan_id AND o.slot_no = s.slot_no
           WHERE (CASE WHEN s.risk_flags LIKE '%PHYSICAL_LIMIT%' THEN 1 ELSE 0 END)
              <> (CASE WHEN o.physical_decision IN ('block','warn') THEN 1 ELSE 0 END)
           GROUP BY s.plan_id)""",
     "引擎在编排时打 PHYSICAL_LIMIT 标记，输出视图另挂一份体检结论。"
     "两者必须指向同一个缓存分区（靠 physical_profile_id 指纹对齐）。"
     "实测视图按 plan_id 关联、缓存按 PHYS-* 指纹索引，7 个方案里 6 个体检列全空 —— "
     "家长看到的体检提示是空的，而方案本身看不出任何异常。"
     "注意必须用 CASE WHEN 显式转 0/1：physical_decision 为 NULL 时 "
     "`NULL IN ('block','warn')` 求值为 NULL 而非 FALSE，"
     "整个比较变成 NULL，一行都数不出来 —— 断言会假通过（踩坑 #3）。"),
]

EMPLOYMENT_CHECKS: list[tuple[str, str, str]] = [
    ("W 就业比例越界",
     """SELECT COUNT(*) FROM ref_employment_metric
         WHERE (metric_code LIKE '%rate%' OR metric_code LIKE '%share%')
           AND (value_num IS NULL OR value_num < 0 OR value_num > 100)""",
     "比例必须落在 0–100；人数指标不能叫 rate/share，否则口径混淆会污染院校画像"),

    ("X 薪资越界",
     """SELECT COUNT(*) FROM (
          SELECT value_num AS v FROM ref_employment_metric WHERE metric_code='avg_monthly_salary'
          UNION ALL SELECT salary_month FROM ref_occupation_salary)
        WHERE v < 1000 OR v > 200000""",
     "月薪低于 1000 或高于 20 万几乎必为「年薪当月薪」或千分位误抓"),

    ("Y 就业指标来源缺失",
     """SELECT COUNT(*) FROM ref_employment_metric
         WHERE source_url IS NULL OR source_url=''
            OR source_type NOT IN ('official_school','official_edu','media_quote','third_party')
            OR confidence NOT IN ('high','medium','low')
            OR (school_id<>'' AND NOT EXISTS
                (SELECT 1 FROM core_school s WHERE s.school_id=ref_employment_metric.school_id))""",
     "就业数字最容易被自媒体二次加工，必须逐条可溯源；school_id='' 才是全国基准"),

    ("Z 专业去向映射孤儿",
     """SELECT COUNT(*) FROM ref_major_outlook o
         WHERE NOT EXISTS (SELECT 1 FROM core_program p WHERE p.base_name=o.major_name)
            OR NOT EXISTS (SELECT 1 FROM ref_occupation_salary s WHERE s.occupation=o.occupation)""",
     "专业名或职业名写错会让薪资画像静默为空；两侧都必须能在主数据里找到"),
]

MAJOR_EMPLOYMENT_CHECKS: list[tuple[str, str, str]] = [
    ("AV01 专业级比例越界",
     """SELECT COUNT(*) FROM ref_major_employment
         WHERE metric_code IN ('graduation_rate','employment_rate',
                               'further_study_rate','major_relatedness')
           AND (value_num IS NULL OR value_num < 0 OR value_num > 100)""",
     "专业级比例必须落在 0–100；越界多半是把人数列当成了比率"),

    ("AV02 专业级薪资越界",
     """SELECT COUNT(*) FROM ref_major_employment
         WHERE metric_code='avg_monthly_salary'
           AND (value_num IS NULL OR value_num < 1000 OR value_num > 200000)""",
     "专业级月薪低于 1000 或高于 20 万几乎必为「年薪当月薪」或千分位误抓"),

    ("AV03 专业级指标来源缺失",
     """SELECT COUNT(*) FROM ref_major_employment
         WHERE source_url IS NULL OR source_url=''
            OR source_type NOT IN ('official_school','official_edu','media_quote','third_party')
            OR confidence NOT IN ('high','medium','low')
            OR NOT EXISTS (SELECT 1 FROM core_school s
                            WHERE s.school_id=ref_major_employment.school_id)""",
     "专业级就业数字同样最容易被二次加工，必须逐条可溯源且院校真实存在"),

    ("AV04 专业级指标层次越界",
     """SELECT COUNT(*) FROM ref_major_employment
         WHERE level_scope NOT IN ('全体','本科生','专科生','研究生')""",
     "层次口径必须收敛到既有四类，否则与院校级 v_school_employment 对不齐"),

    ("AV05 专业级 major_id 悬空",
     """SELECT COUNT(*) FROM ref_major_employment
         WHERE major_id IS NOT NULL AND major_id<>''
           AND NOT EXISTS (SELECT 1 FROM core_major m
                            WHERE m.major_id=ref_major_employment.major_id)""",
     "挂接的专业必须真实存在于 core_major，否则招生单元侧画像会静默失效"),

    ("AV06 专业级人数与比率不自洽",
     """SELECT COUNT(*) FROM ref_major_employment
         WHERE grad_count IS NOT NULL AND employed_count IS NOT NULL
           AND (employed_count > grad_count OR grad_count <= 0 OR employed_count < 0)
           AND coalesce(note,'') NOT LIKE '%[QUARANTINED]%'
           AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'""",
     "落实人数不可能超过毕业人数；出现即说明「就业人数/毕业人数」两列被写反了。"
     "★ 只测存活行：杭州职业技术学院 2023 有 19 行把「就业人数」写进了"
     "毕业人数列（164/165 这种差 1 的形态），已隔离留痕；"
     "隔离行仍留在表里可查，不该让每次巡检重复报同一条。"),

    ("AV07 专业去向表 major_id 悬空",
     """SELECT COUNT(*) FROM ref_major_target
         WHERE major_id IS NOT NULL AND major_id<>''
           AND NOT EXISTS (SELECT 1 FROM core_major m
                            WHERE m.major_id=ref_major_target.major_id)""",
     "行业/职业去向挂接的专业必须真实存在，否则「专业→对口去向」链路断裂"),

    ("AV08 专业去向类型非法",
     """SELECT COUNT(*) FROM ref_major_target
         WHERE target_type NOT IN ('industry','occupation')
            OR target_value IS NULL OR target_value=''""",
     "去向类型只能是行业或职业，空值说明折行拼接失败"),

    ("AV09 专业级指标重复",
     """SELECT COUNT(*) FROM (
          SELECT school_id, major_name, metric_code, level_scope, grad_year,
                 value_num, COUNT(*) c
          FROM ref_major_employment
          WHERE coalesce(note,'') NOT LIKE '%[QUARANTINED]%'
            AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'
          GROUP BY 1,2,3,4,5,6 HAVING c > 1)""",
     "展示口径内同一「学校×专业×指标×层次×年份×数值」只应出现一次；"
     "已隔离/已覆盖行是留痕存档，不计入活跃重复"),
]

PLAN_CHECKS: list[tuple[str, str, str]] = [
    ("P 招生计划学费越界",
     """SELECT COUNT(*) FROM school_plan_item
         WHERE tuition IS NOT NULL AND (tuition < 100 OR tuition > 200000)""",
     "年学费不可能低于 100 或高于 20 万，越界多半把计划数/学制当成了学费"),

    ("Q 招生计划明细孤儿",
     """SELECT COUNT(*) FROM school_plan_item i
         LEFT JOIN school_plan_source s ON i.source_id=s.source_id
         WHERE s.source_id IS NULL""",
     "明细必须挂在来源页上，否则 DELETE CASCADE 没生效"),
]


def _employment_gate_checks(cur: sqlite3.Cursor) -> int:
    """G-19 两道口径闸门的常驻断言（BB62–BB64）。

    为什么放在 healthcheck 而不是只在导入脚本里：
      导入脚本的守卫只对「当次经过它的行」有效。任何绕过脚本直接写库的
      行为都会让被闸门拒收的值悄悄进 ref_employment_metric（G-19 踩坑：
      插入前守卫对已入库行无效）。这里从**库内结果**反查拒收日志与候选清单，
      并跑固定正文用例，确保闸门逻辑本身没有被改坏。

      文件不存在时跳过（兼容旧库），不把「没有证据」误判成通过。
    """
    root = DB.parent.parent
    gl = root / "data" / "employment" / "employment_discovered_gate_log.json"
    cp = root / "data" / "employment" / "employment_report_candidates.json"
    sp = root / "data" / "employment" / "employment_report_status.json"
    if not (gl.exists() and cp.exists() and sp.exists()):
        return 0
    dropped = json.loads(gl.read_text(encoding="utf-8"))
    cands = json.loads(cp.read_text(encoding="utf-8"))
    statuses = json.loads(sp.read_text(encoding="utf-8"))

    sid = {r[1]: r[0] for r in cur.execute("SELECT school_id, name FROM core_school")}
    rows = cur.execute(
        "SELECT school_id, metric_code, grad_year, value_num, source_url "
        "FROM ref_employment_metric").fetchall()

    def key_of(school: str, code: str, year, value, url: str):
        return (sid.get(school), code, year, round(float(value), 4), url)

    drop_keys = set()
    for d in dropped:
        k = key_of(d.get("school") or "", d.get("metric_code") or "",
                   d.get("grad_year"), d.get("value") or 0, d.get("source_url") or "")
        if k[0]:
            drop_keys.add(k)
    disc_urls = set()
    for s in statuses:
        if s.get("source_type") != "career_nav_discover":
            continue
        for u in (s.get("official_url"), s.get("pdf_url")):
            if u:
                disc_urls.add(u)
    # ★ 只看就业网入口来源：拒收日志同时记录了华禹索引等旧路径的候选，
    #   那些值由各自的导入器按旧口径处理，不能拿新闸门倒查（131 条误报）。
    bad = [r for r in rows if r[4] in disc_urls
           and (r[0], r[1], r[2], round(float(r[3] or 0), 4), r[4]) in drop_keys]
    _report_gate("BB62 库内出现被口径闸门拒收的值", len(bad),
                 "导入脚本之外的写入绕过了 G-19 两道闸门",
                 bad[:3])

    cand_keys = set()
    for c in cands:
        k = key_of(c.get("school") or "", c.get("metric_code") or "",
                   c.get("grad_year"), c.get("value") or 0, c.get("source_url") or "")
        if k[0]:
            cand_keys.add(k)
    bad2 = [r for r in rows
            if r[4] in disc_urls
            and (r[0], r[1], r[2], round(float(r[3] or 0), 4), r[4]) not in cand_keys]
    _report_gate("BB63 就业网入口来源无过闸候选可追溯", len(bad2),
                 "discovered 来源必须经闸门产出候选后才可入库",
                 bad2[:3])

    # BB64：固定正文用例。文件缺失只跳过该用例，不误报通过。
    return len(bad) + len(bad2) + _gate_regression(root)


def _report_gate(name: str, n: int, why: str, sample=()) -> None:
    status = "PASS" if n == 0 else "FAIL"
    print(f"  {status}  {name}: {n}")
    if n:
        print(f"         {why}")
        for x in sample:
            print(f"         {x}")


def _gate_regression(root: Path) -> int:
    """对已缓存的报告正文跑两道闸门，守住易误判的 5 个真实案例。"""
    etl = root / "etl"
    if str(etl) not in sys.path:
        sys.path.insert(0, str(etl))
    try:
        import re
        import employment_discovered_extract as ex
        from employment_report_import import extract_candidates
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB64 闸门回归（无法加载模块）: {e}")
        return 1
    # (文件, 数值, 指标码, 期望: keep/drop, 说明)
    fixtures = [
        ("伊犁师范大学_2025.txt", 91.51, "graduation_rate", "keep", "年终总体落实率"),
        ("伊犁师范大学_2025.txt", 8.41, "further_study_rate", "keep", "总体国内升学率"),
        # 82.99 实为「男性毕业生…落实率」，旧版本误收；现行闸门必须拒。
        ("西安明德理工学院_2023.txt", 82.99, "graduation_rate", "drop", "男性毕业生分项"),
        ("四川大学_2021.txt", 27.29, "further_study_rate", "drop",
         "表格乱码不能抢走叙述句定位"),
        ("四川大学_2021.txt", 99.27, "graduation_rate", "drop", "建档立卡帮扶分项"),
        ("湖南农业大学_2023.txt", 87.07, "graduation_rate", "drop", "统计截止 8月31日"),
        ("淮北师范大学_2024.txt", 17.19, "overseas_study_rate", "drop", "升学合计非出国率"),
    ]
    cache: dict[str, tuple[str, str]] = {}
    bad = []
    checked = 0
    for fn, value, code, expect, why in fixtures:
        p = root / "data" / "employment" / "reports" / fn
        if not p.exists():
            continue
        if fn not in cache:
            text = p.read_text(encoding="utf-8")
            cache[fn] = (text, re.sub(r"\s+", "", text))
        text, flat = cache[fn]
        school, year = fn.rsplit(".", 1)[0].rsplit("_", 1)
        rec = {"school": school, "grad_year": int(year)}
        cs = []
        extract_candidates(text, rec, int(year), "http://regression", "", cs)
        hit = [c for c in cs if c["metric_code"] == code and float(c["value"]) == value]
        if not hit:
            continue  # 报告改版后该数值消失，不算回归失败
        checked += 1
        k1, d1 = ex.apply_gate(hit, flat)
        k2, d2 = ex.apply_strict_gate(k1, flat)
        got = "keep" if k2 else "drop"
        if got != expect:
            bad.append(f"{school} {value} {why}: 期望 {expect}，实际 {got}")
    if checked < len(fixtures):
        print(f"  说明  BB64 回归用例命中 {checked}/{len(fixtures)}（其余正文缓存缺失或数值改版）")
    _report_gate("BB64 G-19 口径闸门回归", len(bad), "闸门逻辑被改坏，历史口径会失效", bad)
    bad += _gate_synthetic(root)
    bad += _pdf_link_synthetic(root)
    bad += _major_incremental_synthetic(root)
    bad += _ncss_discovery_synthetic(root)
    bad += _level_guard_synthetic(root)
    bad += _major_extract_synthetic(root)
    bad += _xxgk_discovery_synthetic(root)
    bad += _xxgk_second_hop_synthetic(root)
    bad += _conflict_audit_synthetic(root)
    bad += _school_employment_display_synthetic(root)
    bad += _blocked_refresh_synthetic(root)
    bad += _blocked_relink_synthetic(root)
    bad += _blocked_relink_deep_synthetic(root)
    bad += _school_alias_synthetic(root)
    bad += _subject_req_resolution_synthetic(root)
    bad += _schema_ddl_alignment_synthetic(root)
    bad += _db_inventory_doc_alignment_synthetic(root)
    bad += _model_doc_alignment_synthetic(root)
    return len(bad)


def _level_guard_synthetic(root: Path) -> list[str]:
    """BB83：专业级就业数据的层次必须与招生层次对齐。

    2026-12-15 两个真实事故：
    1. 硕士专业名与在浙本科招生专业同名（计算机科学与技术/法学/学前教育…），
       展示层不筛层次 → 50 个本科专业页面把研究生数据当成自己的数据，
       其中 7 个专业**只有**研究生数据；
    2. 早期导入不跟随 `core_school.merged_into`，217 行挂到别名 ID 上，
       永远 join 不上 core_program，家长端显示「该校就业数据一片空白」。
    """
    import subprocess
    script = root / "tools" / "test_employment_level_guard.py"
    if not script.exists():
        print("  说明  BB83 层次/别名守卫回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=180, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB83 层次/别名守卫回归无法执行: {e}")
        return [f"BB83 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB83 专业级就业层次对齐与别名归并", len(fails),
                 "研究生画像冒充本科、或数据挂在别名 ID 上不可见", fails[:5])
    return fails


def _major_extract_synthetic(root: Path) -> list[str]:
    """BB84：专业级抽取的两个真实事故不能复发。

    1. 纵排分布表（一格一行）取到**第一个**分项百分比而不是末列落实率：
       郑州财经学院「酒店管理 4.11%」实为升学率，落实率是 100.00%，
       方向完全反了（全省最好记成全省最差），影响 95 行；
    2. 层次在 flush 时统一取，最后一个标记覆盖全表：
       河南工业大学 2023 表3-2 先硕士段后本科段，硕士段 7 行全被标成
       「本科生」，等于把研究生就业画像挂到本科招生专业上。
    """
    import subprocess
    script = root / "tools" / "test_major_employment_extract.py"
    if not script.exists():
        print("  说明  BB84 专业级抽取回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=180, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB84 专业级抽取回归无法执行: {e}")
        return [f"BB84 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB84 专业级抽取（分布表取列 + 层次判定）", len(fails),
                 "取错列或错挂层次会把正确就业数据变成错值", fails[:5])
    return fails


def _xxgk_discovery_synthetic(root: Path) -> list[str]:
    """BB85：信息公开网（xxgk）就业报告专栏发现不能把栏目页当报告。

    三峡大学 xxgk 的「毕业生就业质量年度报告」锚文本指向**无年份栏目页**；
    旧逻辑把它当报告，导致 `len(reports)==0` 的下钻条件不成立，
    栏目内 2020–2024 各届真实报告全部漏掉。同时必须只认同主域入口。
    """
    import subprocess
    script = root / "tools" / "test_xxgk_discovery.py"
    if not script.exists():
        print("  说明  BB85 xxgk 发现回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=120, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB85 xxgk 发现回归无法执行: {e}")
        return [f"BB85 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB85 xxgk 就业报告专栏发现（栏目页/同主域）", len(fails),
                 "把栏目页当报告会漏掉整校历年报告，跨站链接会引入第三方", fails[:5])
    return fails


def _xxgk_second_hop_synthetic(root: Path) -> list[str]:
    """BB86：xxgk 二级栏目下钻不能把无年份栏目页当报告、不能跨站、不能吞失败。

    首轮只下钻 xxgk 页前 4 个栏目，「就业质量年度报告」这类无年份锚文本
    被记成栏目页；二级下钻若不按年份/主域判定，就会把第三方链接或无年份
    栏目页当校方报告写进候选。
    """
    import subprocess
    script = root / "tools" / "test_xxgk_second_hop.py"
    if not script.exists():
        print("  说明  BB86 xxgk 二级下钻回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=120, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB86 xxgk 二级下钻回归无法执行: {e}")
        return [f"BB86 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB86 xxgk 二级栏目下钻（无年份栏目/同主域/失败留证）",
                 len(fails),
                 "把栏目页当报告或混入第三方链接会污染可回采候选", fails[:5])
    return fails


def _school_employment_display_synthetic(root: Path) -> list[str]:
    """BB88：校级就业展示必须带届次/学历层/原文链接，且不顶替专业级。"""
    import subprocess
    script = root / "tools" / "test_school_employment_display.py"
    if not script.exists():
        print("  说明  BB88 校级就业展示回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=180, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB88 校级就业展示回归无法执行: {e}")
        return [f"BB88 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB88 校级就业展示（届次/学历层/原文/不顶替专业级）",
                 len(fails),
                 "裸数字或校级顶替专业级会误导家长", fails[:5])
    return fails


def _blocked_refresh_synthetic(root: Path) -> list[str]:
    """BB89：失败报告低频刷新须精确定位，OCR 长报告须逐页缓存可续跑。"""
    import subprocess
    script = root / "tools" / "test_blocked_refresh.py"
    if not script.exists():
        print("  说明  BB89 低频刷新回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=180, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB89 低频刷新回归无法执行: {e}")
        return [f"BB89 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB89 失败报告低频刷新与 OCR 续跑（精确定位/页缓存）",
                 len(fails), "同名同年误刷或 OCR 中断整份重跑会污染证据与浪费算力",
                 fails[:5])
    return fails


def _blocked_relink_synthetic(root: Path) -> list[str]:
    """BB90：链接变更发现只认新校方原件，不重抓旧死链、不绕验证码、不写库。"""
    import subprocess
    script = root / "tools" / "test_blocked_relink.py"
    if not script.exists():
        print("  说明  BB90 链接变更发现回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=180, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB90 链接变更发现回归无法执行: {e}")
        return [f"BB90 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB90 链接变更发现（新校方原件/不重抓旧链/不绕验证码）",
                 len(fails), "把旧死链变体或第三方当新原件、或误标 ok 会污染就业证据",
                 fails[:5])
    return fails


def _blocked_relink_deep_synthetic(root: Path) -> list[str]:
    """BB91：图鉴无链接校深度发现只认同校同年校方报告，POST 搜索不绕，不写库。"""
    import subprocess
    script = root / "tools" / "test_blocked_relink_deep.py"
    if not script.exists():
        print("  说明  BB91 深度发现回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=180, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB91 深度发现回归无法执行: {e}")
        return [f"BB91 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB91 图鉴校深度发现（同校同年/跨域拒收/POST 不绕）",
                 len(fails), "跨校或往年报告混入、绕过 POST 403 或写库会污染就业证据",
                 fails[:5])
    return fails


def _school_alias_synthetic(root: Path) -> list[str]:
    """BB92：更名旧称必须能解析到现行院校，upsert 不得漏读别名表。

    旧校名届次（上海电力学院 2014–2017）的就业报告已经抓到本地、闸门也判过了，
    却在校名匹配这一步被归入「校名未匹配」而静默丢弃 —— 证据在库外。
    """
    import subprocess
    script = root / "tools" / "test_school_alias_resolution.py"
    if not script.exists():
        print("  说明  BB92 校名别名回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=120, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB92 校名别名回归无法执行: {e}")
        return [f"BB92 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB92 校名别名解析（旧名不丢/现行名优先/无重复行）",
                 len(fails), "旧校名报告被静默丢弃或别名劫持现行院校名，会让证据在库外不可见",
                 fails[:5])
    return fails


def _subject_req_resolution_synthetic(root: Path) -> list[str]:
    """BB93：选考要求的院校解析必须落到 canonical school_id，且不覆盖 manual 口径。

    2026-12-18 三连坑，都是同一次排查挖出来的：
      1. `etl/subject_req.py` 只走考试院码桥接，从不查别名表 ——
         考试院沿用旧 5 位码表，与 core_school.moe_code 不同源，
         14,818 行（11%）选考要求 school_id 为空。
      2. `PRAGMA table_info` 取 d[0]（列序号）当列名 → 重建必崩，
         脚本此前根本跑不完，所以 1 一直没被发现。
      3. `core_program_subject` 主键是 (program_id, basis_year)，
         自动匹配的 INSERT OR REPLACE 会把军校/公安的 **manual** 链接
         整行顶掉 —— 242/278 条 manual 的掩码被改判
         （治安学 manual=思想政治1科，自动匹配结果完全不同）。
    """
    import subprocess
    script = root / "tools" / "test_subject_req_resolution.py"
    if not script.exists():
        print("  说明  BB93 选考要求解析回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=300, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB93 选考要求解析回归无法执行: {e}")
        return [f"BB93 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB93 选考要求院校解析（不留可解析空值/manual 不被顶掉/BB74 不破）",
                 len(fails), "选考要求挂不上院校或军工口径被改判，家长端会错判能否报考",
                 fails[:5])
    return fails


def _schema_ddl_alignment_synthetic(root: Path) -> list[str]:
    """BB94：DDL 只有一个真源（data/schema.sql），脚本不得自带副本。

    2026-12-18 查出：`etl/subject_req.py` 曾自带一份 DDL 副本，把
    `core_program_subject` 主键写成 (program_id, req_id)，真源是
    (program_id, basis_year)。这不是文档瑕疵 —— 新库上先跑该脚本，
    错误主键会被 `CREATE TABLE IF NOT EXISTS` **永久固化**
    （之后 schema.sql 的同名语句是 no-op，改不回来），
    而错主键正是「自动匹配顶掉 manual 链接」的结构性成因。
    """
    import subprocess
    script = root / "tools" / "test_schema_ddl_alignment.py"
    if not script.exists():
        print("  说明  BB94 DDL 真源一致性回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=300, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB94 DDL 真源一致性回归无法执行: {e}")
        return [f"BB94 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB94 DDL 真源一致（无副本/主键正确/活库未漂移）",
                 len(fails), "DDL 副本漂移会把错误主键固化成新库，manual 口径将被自动匹配顶掉",
                 fails[:5])
    return fails


def _db_inventory_doc_alignment_synthetic(root: Path) -> list[str]:
    """BB95：`42-数据库信息清单.md` 的表行数/视图数/覆盖率必须与活库一致。

    2026-12-18 核对查出 6 处已脱节（视图数 31/32、alias 94/95、
    core_program_subject 71,230/74,407、选考 68.0%/70.2%、
    学科评估 35.7%/35.8%、专业级就业 1.6%/2.5%）。根因：该页数字
    既无生成器也无守卫，ETL 扩面后没人回写 —— 家长端读到的「覆盖率」
    与实际库长期不一致。
    例外（2026-12-27）：`vol_candidate_profile` / `vol_plan` / `vol_plan_slot`
    是网页端保存方案的运行期表（只增不减），文档记快照值，守卫只要求
    「活库 ≥ 文档」；文档高报仍报错，其余表仍精确相等。
    """
    import subprocess
    script = root / "tools" / "test_db_inventory_doc_alignment.py"
    if not script.exists():
        print("  说明  BB95 DB 信息清单一致性回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=300, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB95 DB 信息清单一致性回归无法执行: {e}")
        return [f"BB95 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB95 DB 信息清单与活库一致（表行数/视图数/覆盖率）",
                 len(fails),
                 "清单数字与活库脱节，家长端/文档读到的覆盖率会是错的",
                 fails[:5])
    return fails


def _model_doc_alignment_synthetic(root: Path) -> list[str]:
    """BB96：`02-数据模型落地与缺口报告.md` 的表规模/结论/一分一段行数必须与活库一致。

    2026-12-19 架构评审 F-04 查出该页 14 行表规模中 12 行已脱节
    （ref_discipline_eval 写 0 实库 5,160；core_program 写 116,198 实库 128,727），
    且同页 G-08 叙述已修为 35.8%、表格仍写 0，自相矛盾。
    BB95 守的是 42 全量清单，本守卫守 02 这份历史 P0 报告的对外承诺数字。
    """
    import subprocess
    script = root / "tools" / "test_model_doc_alignment.py"
    if not script.exists():
        print("  说明  BB96 数据模型报告一致性回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=300, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB96 数据模型报告一致性回归无法执行: {e}")
        return [f"BB96 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB96 数据模型报告与活库一致（表规模/结论/一分一段）",
                 len(fails),
                 "02 报告数字与活库脱节，README 必读第二篇会误导决策",
                 fails[:5])
    return fails


def _conflict_audit_synthetic(root: Path) -> list[str]:
    """BB87：就业指标值冲突审计必须逐条给结论，且不得把可采项写成自动写库。

    112 条历史冲突里混着公式 100%、性别/民族分项、趋势下限与第三方转载；
    如果审计只按「库内优先」一刀切，会把层级错配的真实值（宁波大学研究生
    95.27）永久埋掉；如果一律「候选优先」，又会让第三方顶替校方原件。
    """
    import subprocess
    script = root / "tools" / "employment_conflict_audit.py"
    if not script.exists():
        print("  说明  BB87 冲突审计脚本缺失，跳过")
        return []
    out_path = root / "data" / "employment" / "conflict_audit_20261216.json"
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=120, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB87 冲突审计无法执行: {e}")
        return [f"BB87 执行失败: {e}"]
    fails: list[str] = []
    if p.returncode != 0:
        fails.append(f"退出码 {p.returncode}")
        out = (p.stdout or "") + (p.stderr or "")
        fails += [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
        return fails
    try:
        data = json.loads(out_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return [f"BB87 审计清单不可读: {e}"]
    rows = data.get("rows", [])
    if len(rows) < 110:
        fails.append(f"审计覆盖不足: {len(rows)} 条")
    if any(not r.get("verdict") or not r.get("reason") for r in rows):
        fails.append("存在缺结论或缺理由的条目")
    allowed = {"不可采", "需回原件", "可采待订正"}
    bad_verdict = [r for r in rows if r.get("verdict") not in allowed]
    if bad_verdict:
        fails.append(f"非法结论 {len(bad_verdict)} 条")
    # 可采项必须写明「订正」路径，且审计工具本身绝不写库
    for r in rows:
        if r.get("verdict") == "可采待订正" and "订正" not in (r.get("reason") or ""):
            fails.append(f"可采项未写订正路径: {r.get('school')} {r.get('candidate_value')}")
    src = script.read_text(encoding="utf-8")
    if "INSERT INTO" in src or "UPDATE ref_employment_metric" in src:
        fails.append("审计脚本含写库语句")
    _report_gate("BB87 就业冲突审计（逐条结论/不可自动写库）",
                 len(fails),
                 "把第三方转载或分项误当权威值会污染校级指标", fails[:5])
    return fails


def _ncss_discovery_synthetic(root: Path) -> list[str]:
    """BB82：NCSS 专题页两种版式的分省解析不能被省份导航带偏。

    2026-12-15 首版按「最近的省份锚文本」给链接标省，而 2023 版把
    31 个省份导航全部排在 31 个数据块之前，结果 365 条全标成「新疆」。
    """
    import subprocess
    script = root / "tools" / "test_ncss_discovery.py"
    if not script.exists():
        print("  说明  BB82 NCSS 发现清单回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=120, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB82 NCSS 发现清单回归无法执行: {e}")
        return [f"BB82 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB82 NCSS 发现清单分省解析（两种版式）", len(fails),
                 "省份错标会让批量回源按错误地区取源", fails[:5])
    return fails


def _major_incremental_synthetic(root: Path) -> list[str]:
    """BB81：专业级就业导入不得整表重灌，也不得把硕士层挂到本科专业。

    2026-12-15 安徽财经大学 2023 届官方 PDF 抽出 63 条 relatedness 候选：
    其中 16 条来自「表3-3 分专业硕士毕业生」，而「金融学」的 major_id
    与在浙本科招生专业相同。裸 `--apply` 还会 DELETE 两张表再重建，
    会抹掉既有 1,344 行活跃记录。这里在临时库上跑正反两面。
    """
    import subprocess
    script = root / "tools" / "test_major_employment_incremental.py"
    if not script.exists():
        print("  说明  BB81 增量导入回归脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=180, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB81 增量导入回归无法执行: {e}")
        return [f"BB81 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB81 专业级增量导入安全（不重灌/不串层）", len(fails),
                 "整表重灌或研究生层混入会污染本科就业画像", fails[:5])
    return fails


def _pdf_link_synthetic(root: Path) -> list[str]:
    """BB80：PDF 附件可能挂在播放器属性里，不能只认 <a href=...pdf>。

    2026-12-15 滁州学院 2024 届官方页（NCSS 专题页给出）正文没有 href，
    只有 `<div pdfsrc="/_upload/...pdf">`；旧解析器把它记成「无附件」，
    与「站点阻断」混为一谈。这里跑只读合成回归，正反两面都守。
    """
    import subprocess
    script = root / "tools" / "test_employment_pdf_links.py"
    if not script.exists():
        print("  说明  BB80 PDF 附件发现脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=120, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB80 PDF 附件发现回归无法执行: {e}")
        return [f"BB80 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB80 PDF 附件发现回归（pdfsrc/data-pdf）", len(fails),
                 "只认 href 会把官方 PDF 误记成取不到", fails[:5])
    return fails


def _gate_synthetic(root: Path) -> list[str]:
    """BB68：不依赖任何正文缓存的合成用例（正反两面）。

    BB64 读的是 `data/employment/reports/*.txt`，文件名带哈希后缀的样本
    （`上海财经大学浙江学院_2025_781f69b9.txt`）因无法解析「校名_届次」
    而被跳过；而且正文改版会让用例静默失效（只打印「命中 x/y」）。
    2026-12-12 修三个误杀（跨标题「生源」污染、`\\d{2,}(?!届)` 回溯、
    标题残字「率」）时确认：**修误杀和放水在结果上只差几个百分点**，
    必须有正反两面的合成断言钉住，否则下一次「顺手放宽」没人拦得住。

    用例集在 `tools/test_employment_gate_regression.py`，此处只跑它并看退出码。
    """
    import subprocess
    script = root / "tools" / "test_employment_gate_regression.py"
    if not script.exists():
        print("  说明  BB68 合成用例脚本缺失，跳过")
        return []
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True,
                           text=True, timeout=180, cwd=str(root))
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR  BB68 闸门合成回归无法执行: {e}")
        return [f"BB68 执行失败: {e}"]
    out = (p.stdout or "") + (p.stderr or "")
    fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL")]
    if p.returncode != 0 and not fails:
        fails = [f"退出码 {p.returncode}"]
    _report_gate("BB68 口径闸门合成回归（正反两面）", len(fails),
                 "闸门放宽或收紧过头，会静默改变历史判定", fails[:5])
    return fails


def _physical_baseline_checks(cur: sqlite3.Cursor) -> int:
    """BB75：国家体检基线的每个专业 token 都必须落到真实目录对象上。

    这条断言故意做成 Python 侧而不是 SQL：`ref_physical_rule.major_list`
    里的 1998 版专业类要经 `etl.physical_baseline.TOKEN_ALIAS` 映射到 2012/2024
    目录（例如「土建类」→ 土木类 + 建筑类），SQL 表达不了这套别名。
    解析不了的 token 会让整条限制**静默失效**，比不展示更危险，
    所以宁可让 `--strict` 退出码非 0，也不让家长端展示半张限制表。
    """
    if not cur.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='ref_physical_rule'"
    ).fetchone()[0]:
        return 0
    # ★ 用脚本所在目录算项目根，不能用 DB 的父目录 —— `--db` 负向测试库在
    #   data/tmp/ 下，用 DB 推根会得到 data/，etl 包根本导不进来（ERROR 而非 FAIL）。
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from etl.physical_baseline import load_rules
        _rules, unresolved = load_rules(cur.connection)
    except Exception as exc:
        print(f"  ERROR BB75 国家体检基线 token 可解析: {exc}")
        return 1
    if unresolved:
        print(f"  FAIL  BB75 国家体检基线 token 可解析: {len(unresolved)}")
        print("         未解析：" + "、".join(unresolved[:6])
              + ("……" if len(unresolved) > 6 else ""))
        print("         2003 年的类目改名后，别名表没跟上 = 该条限制对相关全部专业静默失效。")
        return 1
    print("  PASS  BB75 国家体检基线 token 可解析: 0")
    return 0


def _province_integrity_checks(cur: sqlite3.Cursor) -> int:
    """BB98：省份/大区字段完整性常驻守卫（方案 B 落库后防回退）。

    为什么需要它（2026-12-26/27 治理背景）：
      历史 `core_school.province` 存的是城市名（「杭州市」），`school_location.province`
      曾被路名误抽污染（「贺兰山西路」→山西）和城市全称混写（「北京市」）。方案 B
      新增 `core_school.province_std` / `region_std` 干净列并定向修复后，必须有常驻
      不变量，防止后续采集/回填/人工改库再次引入脏值或与查询层口径漂移。

    断言（全部只读，任一非 0 即 FAIL）：
      BB98a `core_school.province_std` 全量非空，且属于 `geo_region` 的 34 个标准省
            全称或「境外」（不允许 NULL /「未标注」/ 城市名）；
      BB98b `core_school.region_std` 全量非空，且等于 `region_for_province(province_std)`
            （七大区 + 境外）；
      BB98c `core_school.province_std` 与 `geo_region.province_for(school_id, moe_code)`
            逐行一致（映射表改了必须回填库，保证查询层与库内永远同口径）；
      BB98d `school_location.province` 非空值全部为省份短名（如「浙江」「北京」，
            不允许城市全称/城市名/路名误抽）；NULL 行（历史无省名）不算错，不阻断。
    """
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from webapp import geo_region as G
    except Exception as exc:  # noqa: BLE001
        print(f"  ERROR BB98 无法加载 webapp.geo_region: {exc}")
        return 1

    fails = 0
    has_cs = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='core_school'").fetchone()[0]
    cs_cols = ({r[1] for r in cur.execute("PRAGMA table_info(core_school)")}
               if has_cs else set())
    if has_cs and {"province_std", "region_std"} <= cs_cols:
        rows = cur.execute(
            "SELECT school_id, moe_code, province_std, region_std FROM core_school"
        ).fetchall()
        bad_p = [(s, p) for s, _, p, _ in rows
                 if p is None or p not in G.ALL_PROVINCE_SET]
        _report_gate(
            "BB98a core_school.province_std 全量非空且为合法省名", len(bad_p),
            "方案 B 口径：34 个标准省全称或「境外」，不允许 NULL /「未标注」/ 城市名",
            [f"{s}: {p!r}" for s, p in bad_p[:5]])
        fails += 1 if bad_p else 0

        bad_r = [(s, r) for s, _, _, r in rows
                 if r is None or r not in G.REGIONS]
        mis_r = [(s, p, r) for s, _, p, r in rows
                 if p in G.ALL_PROVINCE_SET and r != G.region_for_province(p)]
        _report_gate(
            "BB98b core_school.region_std 合法且与 province_std 大区映射一致",
            len(bad_r) + len(mis_r),
            "region_std 必须是七大区或「境外」，且等于 region_for_province(province_std)",
            [f"{s}: region={r!r}" for s, r in bad_r[:5]]
            + [f"{s}: {p} → {r!r}（应为 {G.region_for_province(p)!r}）"
               for s, p, r in mis_r[:5]])
        fails += 1 if (bad_r or mis_r) else 0

        drift = []
        for s, mc, p, _ in rows:
            exp = G.province_for(s, mc)
            exp = None if exp == G.UNKNOWN_PROVINCE else exp
            if exp != p:
                drift.append((s, p, exp))
        _report_gate(
            "BB98c core_school.province_std 与 geo_region.province_for 口径一致",
            len(drift),
            "映射表（moe_code 区划码 / SPECIAL_SCHOOL_PROVINCE / LEGACY_SX_PROVINCE）"
            "改了必须回填 province_std，保证库内字段与查询层同口径",
            [f"{s}: 库内 {p!r} ≠ province_for {e!r}" for s, p, e in drift[:5]])
        fails += 1 if drift else 0
    else:
        print("  说明  BB98a-c core_school 尚无 province_std/region_std 列，跳过（旧库/未迁移副本）")

    has_loc = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='school_location'").fetchone()[0]
    if has_loc:
        bad_loc = [(s, y, p) for s, y, p in cur.execute(
            "SELECT school_id, year, province FROM school_location "
            "WHERE province IS NOT NULL") if p not in G.SHORT_PROVINCES]
        _report_gate(
            "BB98d school_location.province 非空值全为省份短名", len(bad_loc),
            "只允许省份短名（如 浙江/北京/内蒙古/香港）；城市全称/城市名/路名误抽均不允许，"
            "NULL（历史无省名）不阻断",
            [f"{s}/{y}: {p!r}" for s, y, p in bad_loc[:5]])
        fails += 1 if bad_loc else 0
    else:
        print("  说明  BB98d school_location 表不存在，跳过")
    return fails


def main(strict: bool) -> int:
    if not DB.exists():
        print(f"数据库不存在：{DB}")
        return 2
    con = sqlite3.connect(DB)
    cur = con.cursor()

    print(f"数据库：{DB}")
    print(f"记录数：{cur.execute('SELECT COUNT(*) FROM admit_record').fetchone()[0]:,}")
    print()

    has_charter = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='school_charter'").fetchone()[0]
    has_physical = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='ref_physical_rule'").fetchone()[0]
    has_plan = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='school_plan_source'").fetchone()[0]
    has_special = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='ref_special_rule'").fetchone()[0]
    has_employment = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='ref_employment_metric'").fetchone()[0]
    has_police_plan = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='police_plan_quota'").fetchone()[0]
    has_military_plan = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='military_plan_major'").fetchone()[0]
    has_civil = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='ref_civil_servant_rule'").fetchone()[0]
    has_major_emp = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='ref_major_employment'").fetchone()[0]
    def _exists(name: str) -> bool:
        return cur.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name=?", (name,)).fetchone()[0] > 0

    # 基线断言只对库中实际存在的对象执行，避免旧库缺表时刷 ERROR
    checks = CHECKS + [c for c in BASELINE_CHECKS if _exists(c[0].split()[1])] + G07_CHECKS
    if has_charter:
        checks += CHARTER_CHECKS
    if has_physical:
        checks += PHYSICAL_CHECKS
    if has_plan:
        checks += PLAN_CHECKS
    if has_special:
        checks += SPECIAL_CHECKS
    if has_employment:
        checks += EMPLOYMENT_CHECKS
    if has_major_emp:
        checks += MAJOR_EMPLOYMENT_CHECKS
    if has_police_plan:
        checks += POLICE_CHECKS
    if has_military_plan:
        checks += MILITARY_CHECKS
    if has_civil:
        checks += CIVIL_CHECKS
    if _exists("core_school") and cur.execute(
            "SELECT COUNT(*) FROM pragma_table_info('core_school')"
            " WHERE name='merged_into'").fetchone()[0]:
        checks += MERGE_CHECKS
    if _exists("ref_moe_school_list"):
        checks += [c for c in VOLUNTEER_CHECKS if c[0].startswith("BB77")]
    if _exists("ref_school_website_decision"):
        checks += [c for c in VOLUNTEER_CHECKS if c[0].startswith("BB78")]
    if _exists("vol_rank_forecast") and _exists("vol_plan_slot") \
            and _exists("admit_control_line"):
        checks += [c for c in VOLUNTEER_CHECKS if c[0].startswith("BB79")]
    if _exists("admit_record"):
        checks += [c for c in PRE_BATCH_CHECKS if not c[0].startswith("AY")]
        if _exists("pre_batch_line"):
            checks += [c for c in PRE_BATCH_CHECKS if c[0].startswith("AY")]
    # G-05 学费/学制/办学地点：区间与口径
    if _exists("school_fee_range") and _exists("school_location"):
        checks += [c for c in VOLUNTEER_CHECKS
                   if c[0].startswith(("BB35", "BB36", "BB37", "BB69"))]
    # G-23c 校级体检结构化规则
    if _exists("school_physical_rule") and _exists("cached_physical_gate"):
        checks += [c for c in VOLUNTEER_CHECKS
                   if c[0].startswith(("BB40", "BB41"))]
    # G-23p 二段边界提示：数据漂移时常量必须跟着重测
    if _exists("vol_rank_forecast") and _exists("admit_score_rank"):
        checks += [c for c in VOLUNTEER_CHECKS if c[0].startswith("BB42")]
    # G-23 志愿引擎：按表存在性逐组接入，旧库缺表不刷 ERROR
    if _exists("vol_rank_forecast"):
        checks += [c for c in VOLUNTEER_CHECKS
                   if c[0].startswith(("BB01", "BB02", "BB03", "BB04", "BB05",
                                       "BB06", "BB20", "BB21", "BB22",
                                       "BB26", "BB27", "BB28", "BB29",
                                       "BB30", "BB31", "BB32",
                                       "BB33", "BB34", "BB38", "BB39",
                                       "BB43", "BB44", "BB45", "BB46", "BB47",
                                       "BB48", "BB49", "BB50",
                                       "BB51", "BB52", "BB71", "BB72"))]
    # G-19 就业指标字典：字典表在才接入，旧库缺表不刷 ERROR
    if _exists("ref_employment_indicator"):
        checks += [c for c in VOLUNTEER_CHECKS
                   if c[0].startswith(("BB53", "BB54", "BB55",
                                       "BB56", "BB57"))]
    if _exists("school_physical_rule"):
        checks += [c for c in VOLUNTEER_CHECKS
                   if c[0].startswith("BB58")]
    if _exists("g06_plan_item") and _exists("g06_plan_source"):
        checks += [c for c in VOLUNTEER_CHECKS
                   if c[0].startswith(("BB59", "BB60", "BB65", "BB66", "BB67"))]
    if _exists("core_subject_req") and _exists("core_program"):
        checks += [c for c in VOLUNTEER_CHECKS if c[0].startswith("BB74")]
    if _exists("ref_dual_high_plan"):
        checks += [c for c in VOLUNTEER_CHECKS if c[0].startswith("BB76")]
    if _exists("ref_first_class_major"):
        checks += [c for c in VOLUNTEER_CHECKS if c[0].startswith("BB97")]
    # 职教目录回填：core_major 分类覆盖率
    if _exists("core_major") and _exists("ref_major_catalog_vocational"):
        checks += [c for c in VOLUNTEER_CHECKS if c[0].startswith("BB73")]
    if _exists("g06_school_plan"):
        checks += [c for c in VOLUNTEER_CHECKS
                   if c[0].startswith("BB61")]
    if _exists("vol_plan") and _exists("vol_plan_slot"):
        checks += [c for c in VOLUNTEER_CHECKS
                   if c[0].startswith(("BB07", "BB08", "BB09", "BB10", "BB11",
                                       "BB15", "BB16", "BB17", "BB18", "BB19",
                                       "BB23", "BB24", "BB25"))]
    if _exists("vol_candidate_profile"):
        checks += [c for c in VOLUNTEER_CHECKS
                   if c[0].startswith(("BB12", "BB13", "BB14"))]

    fails = 0
    for name, sql, why in checks:
        try:
            v = cur.execute(sql).fetchone()[0]
        except sqlite3.Error as e:
            print(f"  ERROR {name}: {e}")
            fails += 1
            continue
        status = "PASS" if v == 0 else "FAIL"
        if v:
            fails += 1
        print(f"  {status}  {name}: {v}")
        if v:
            print(f"         {why}")

    # G-19 口径闸门：文件反查 + 固定正文回归（旧库无文件时自动跳过）
    fails += _employment_gate_checks(cur)
    # 国家体检基线：2003 版 token → 2026 目录别名完整性（Python 侧断言）
    fails += _physical_baseline_checks(cur)
    # 方案 B 省份/大区完整性：province_std / region_std / school_location.province 不变量
    fails += _province_integrity_checks(cur)
    con.close()
    print()
    print("全部通过" if not fails else f"{fails} 项异常，需排查")
    return 1 if (fails and strict) else 0


if __name__ == "__main__":
    # `--db <path>`：只给负向测试用（在临时副本上注入坏数据，验证断言真的会 FAIL）。
    # 生产调用一律不带该参数，仍读 ROOT/data/gaokao.db。
    _argv = list(sys.argv)
    if "--db" in _argv:
        _i = _argv.index("--db")
        DB = Path(_argv[_i + 1]).resolve()
        del _argv[_i:_i + 2]
    sys.exit(main("--strict" in _argv))
