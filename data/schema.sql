-- ============================================================================
--  浙江省高考志愿智能决策平台 · 核心数据模型 (P0)
--  方言: SQLite（本地开发 / 分析）。生产环境 PostgreSQL 16 迁移说明见文件末尾。
--  版本: v1.0   日期: 2026-12-04
--  设计原则:
--    1. 志愿填报的原子是「招生单元 program」，不是院校、不是专业
--    2. 一切跨年比较以 lineage_key 归并，不以 program_id 归并
--    3. 年度数据只追加不覆盖，靠 year 分区；任何导入必须有 ops_import_batch 留痕
--    4. 每条事实数据必须带 source + confidence，前端据此区分「官方」与「推算」
-- ============================================================================

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------------------
-- 1. 主数据：院校
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core_school (
    school_id       TEXT PRIMARY KEY,          -- 'S'+学校标识码 / 'SX'+序号（未匹配）
    moe_code        TEXT,                      -- 教育部学校标识码（10 位，跨年稳定）
    name            TEXT NOT NULL,             -- 规范名称
    name_raw        TEXT,                      -- 首次入库时的原始名称
    short_name      TEXT,                      -- 简称/别名（用于检索）
    province        TEXT,                      -- 历史兼容列（多数存城市名；标准省全称见 province_std）
    city            TEXT,
    level           TEXT CHECK (level IN ('本科','专科','其他')),
    authority       TEXT,                      -- 主管部门
    school_type     TEXT,                      -- 综合/理工/师范/医药/财经/政法/艺术/农林/语言/体育/民族
    ownership       TEXT,                      -- 公办/民办/中外合作/独立学院
    is_985          INTEGER DEFAULT 0,
    is_211          INTEGER DEFAULT 0,
    is_dfc          INTEGER DEFAULT 0,         -- 双一流
    dfc_type        TEXT,                      -- 一流大学A类/B类/一流学科
    zj_code         TEXT,                      -- 浙江省内招生代号（年度可变，仅作对照）
    in_zj           INTEGER DEFAULT 0,         -- 是否在浙招生
    first_year      INTEGER,
    latest_year     INTEGER,
    match_status    TEXT DEFAULT 'matched'     -- matched / provisional / manual
        CHECK (match_status IN ('matched','provisional','manual')),
    -- 更名/转设归并：本记录的历史招生单元已迁到哪条现行记录（G-03e）。
    -- 用独立列而不是扩 match_status 的 CHECK —— SQLite 改 CHECK 要重建整表，
    -- 而 core_school 被 14 张表引用，重建风险远大于收益。
    merged_into     TEXT,
    -- G-WEB 院校官网三入口（线索来自校方招生章程正文，回校方站点自证后采信）。
    -- 主页 / 招生网 / 就业网分开存，禁止把第三方导航站当成校方主页。
    website         TEXT,
    admission_url   TEXT,
    career_url      TEXT,
    website_source  TEXT,                      -- charter:<charter_id> / official_urls:<n>
    -- ★ 这里必须用**列级** CHECK，不能用表级 CHECK。
    --   SQLite 语法规定：表级约束（CHECK / UNIQUE / PRIMARY KEY / FOREIGN KEY）
    --   必须排在列列表的**最后**；夹在中间 → 整份 schema.sql 在空库上
    --   executescript 直接 syntax error（2026-12-18 实测：core_school 建不出来，
    --   连带后面 4 个 core_school 索引 + 6 条 ALTER TABLE 全部不执行）。
    --   列级 CHECK 与表级语义等价（NULL 都放行），且能跟着 ALTER TABLE ADD COLUMN 走。
    website_verify  TEXT DEFAULT 'unverified'  -- verified / unverified / rejected
        CHECK (website_verify IN ('verified','unverified','rejected')),
    website_checked_at TEXT,
    -- 方案 B 干净省份/大区列（2026-12-26）：与 webapp/geo_region.py 同口径。
    -- province_std 存标准全称（如 浙江省、西藏自治区；境外办学存「境外」），无法归省存 NULL 不硬填；
    -- region_std 存七大地理大区（华北/东北/华东/华中/华南/西南/西北/境外）。
    -- 旧库升级走 tools/migrate_school_province_std.py（从本文件推导列定义），不在本文件放非幂等 ALTER。
    province_std    TEXT,
    region_std      TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_school_merged ON core_school(merged_into);
CREATE INDEX IF NOT EXISTS idx_school_name  ON core_school(name);
CREATE INDEX IF NOT EXISTS idx_school_moe   ON core_school(moe_code);
CREATE INDEX IF NOT EXISTS idx_school_prov  ON core_school(province, level);

-- 院校别名：解决「浙江大学(一流大学建设高校)」这类带后缀的历史名称
CREATE TABLE IF NOT EXISTS core_school_alias (
    alias        TEXT PRIMARY KEY,
    school_id    TEXT NOT NULL REFERENCES core_school(school_id),
    alias_type   TEXT,                          -- raw / former / short / suffix_stripped
    source       TEXT,
    created_at   TEXT DEFAULT (datetime('now'))
);

-- ---------------------------------------------------------------------------
-- 2. 主数据：专业目录
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core_major (
    major_id        TEXT PRIMARY KEY,          -- 'M'+hash8（对规范名取哈希，稳定）
    name            TEXT NOT NULL,             -- 规范专业名（已剥离方向括号）
    name_raw        TEXT,
    category        TEXT,                      -- 门类（工学/理学/文学…）
    major_class     TEXT,                      -- 专业类
    degree          TEXT,                      -- 授予学位
    duration        INTEGER,                   -- 学制（年）
    first_year      INTEGER,
    last_year       INTEGER,
    program_count   INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_major_name ON core_major(name);

-- ---------------------------------------------------------------------------
-- 3. 核心：招生单元（志愿填报的原子）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core_program (
    program_id      TEXT PRIMARY KEY,          -- {year}-{school_id}-{lk}
    lineage_key     TEXT NOT NULL,             -- {school_id}-{lk}  跨年稳定，趋势分析用这个
    year            INTEGER NOT NULL,
    school_id       TEXT NOT NULL REFERENCES core_school(school_id),
    major_id        TEXT REFERENCES core_major(major_id),
    enroll_name     TEXT NOT NULL,             -- 官方招生专业名称（含方向）
    base_name       TEXT,                      -- 剥离方向后的基础专业名
    direction       TEXT,                      -- 方向 / 实验班 / 校区说明
    campus          TEXT,
    program_type    TEXT DEFAULT '普通',        -- 普通/中外合作/定向/地方专项/三位一体/预科
    enroll_level    TEXT,                      -- 本科 / 专科（同一院校可能同时招两者，必须区分）
    variant_tag     TEXT,                      -- 同名多代号时的变体标记（通常对应不同选考科目要求）
    duration        INTEGER,
    tuition         INTEGER,
    subject_req_id  TEXT,                      -- 本年度适用的选考要求 → core_subject_req.req_id
    plan_total      INTEGER,
    is_active       INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_prog_year_school ON core_program(year, school_id);
CREATE INDEX IF NOT EXISTS idx_prog_school      ON core_program(school_id);
CREATE INDEX IF NOT EXISTS idx_prog_lineage     ON core_program(lineage_key);
CREATE INDEX IF NOT EXISTS idx_prog_major       ON core_program(major_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_prog ON core_program(program_id);
-- ★ 2026-12-18 补录：这两个索引**一直只存在于活库**，从未进过版本库
--   （git log -S 无命中）—— 真源与活库因此长期不一致。
--   查询计划实测两者都在被使用（SEARCH core_program USING COVERING INDEX）：
--     idx_cp_2025 → 按 enroll_name 过滤招生单元
--     idx_cp_bn   → 按 base_name 过滤招生单元
--   base_name 是「剥离方向后的基础专业名」，跨年趋势比对靠它，
--   enroll_name 是官方招生专业名（含方向），出方案时按它定位。
CREATE INDEX IF NOT EXISTS idx_cp_2025 ON core_program(year, school_id, enroll_name);
CREATE INDEX IF NOT EXISTS idx_cp_bn   ON core_program(year, school_id, base_name);

-- ---------------------------------------------------------------------------
-- 4. 招生计划
--    注：当前仅从投档线表反推「投档计划数」，非官方招生计划（见缺口报告 G-02）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS admit_plan (
    plan_id         TEXT PRIMARY KEY,          -- {program_id}-{batch}-{segment}
    year            INTEGER NOT NULL,
    program_id      TEXT NOT NULL REFERENCES core_program(program_id),
    batch           TEXT NOT NULL,             -- 一段/二段/提前批/征求
    segment         INTEGER,                   -- 1 / 2
    plan_count      INTEGER,
    tuition         INTEGER,
    remark          TEXT,
    source          TEXT,
    confidence      REAL DEFAULT 1.0
);
CREATE INDEX IF NOT EXISTS idx_plan_year ON admit_plan(year, batch);
CREATE INDEX IF NOT EXISTS idx_plan_prog ON admit_plan(program_id);

-- ---------------------------------------------------------------------------
-- 5. 投档记录（事实表）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS admit_record (
    record_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    year            INTEGER NOT NULL,
    program_id      TEXT NOT NULL REFERENCES core_program(program_id),
    batch           TEXT NOT NULL,
    segment         INTEGER,
    min_score       INTEGER,                   -- 投档最低分
    min_rank        INTEGER,                   -- 投档最低位次（核心特征）
    plan_count      INTEGER,
    admit_count     INTEGER,                   -- 「录取人数」栏。口径见 05 报告：= 执行计划数
    is_full         INTEGER DEFAULT 1,         -- 是否投满（位次为空 = 未投满）
    avg_score       INTEGER,                   -- 该专业全部录取考生总分均值（G-03 新增）
    min_score_s2    INTEGER,                   -- 二段投档最低分（一段投完有缺额续投时才有）
    min_rank_s2     INTEGER,                   -- 二段投档最低位次
    source          TEXT NOT NULL,             -- official_xls / legacy_db / official_pdf
    confidence      REAL DEFAULT 1.0,
    verified        INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_record ON admit_record(year, program_id, batch);
CREATE INDEX IF NOT EXISTS idx_record_year_rank ON admit_record(year, segment, min_rank);
CREATE INDEX IF NOT EXISTS idx_record_prog      ON admit_record(program_id, year DESC);

-- ---------------------------------------------------------------------------
-- 6. 一分一段（决策的标尺）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS admit_score_rank (
    year            INTEGER NOT NULL,
    category        TEXT NOT NULL DEFAULT '普通类',
    score           INTEGER NOT NULL,
    count_at_score  INTEGER,                   -- 本段人数（最高分段可能为空）
    cumulative      INTEGER NOT NULL,          -- 累计人数 = 位次上界
    source          TEXT,
    confidence      REAL DEFAULT 1.0,
    PRIMARY KEY (year, category, score)
);
CREATE INDEX IF NOT EXISTS idx_rank_cum ON admit_score_rank(year, cumulative);

-- ---------------------------------------------------------------------------
-- 7. 控制线
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS admit_control_line (
    year        INTEGER NOT NULL,
    category    TEXT NOT NULL DEFAULT '普通类',
    line_name   TEXT NOT NULL,                 -- 一段线/二段线/特控线
    score       INTEGER NOT NULL,
    rank_at     INTEGER,                       -- 该线对应累计位次
    source      TEXT,
    PRIMARY KEY (year, category, line_name)
);

-- ---------------------------------------------------------------------------
-- 8. 参考数据：学科评估
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ref_discipline_eval (
    eval_round      INTEGER NOT NULL,          -- 4 / 5
    discipline_code TEXT,
    discipline_name TEXT NOT NULL,
    school_id       TEXT REFERENCES core_school(school_id),
    school_name_raw TEXT,
    grade           TEXT NOT NULL,             -- A+/A/A-/B+/...
    source          TEXT,
    confidence      REAL DEFAULT 0.6,          -- 第五轮未官方公开，默认为第三方汇总
    PRIMARY KEY (eval_round, discipline_name, school_name_raw)
);

-- ---------------------------------------------------------------------------
-- 9. 院校/专业画像（后期扩展域：档次、校友影响力、领域影响力、就业率…）
--    采用 EAV 以便指标可持续扩充，不因新增维度改表结构
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ref_school_metric (
    metric_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id   TEXT NOT NULL REFERENCES core_school(school_id),
    metric_key  TEXT NOT NULL,                 -- 见下方枚举
    metric_name TEXT NOT NULL,
    value_num   REAL,
    value_text  TEXT,
    unit        TEXT,
    year        INTEGER,
    source      TEXT,
    confidence  REAL DEFAULT 0.8,
    UNIQUE (school_id, metric_key, year)
);
CREATE INDEX IF NOT EXISTS idx_sm_key ON ref_school_metric(metric_key);

-- metric_key 约定（后期采集）：
--   tier              办学档次（C9/985/211/双一流/省重点/普通本科/高职）
--   alumni_influence  校友影响力（政商学界校友数、院士校友数）
--   field_influence   领域影响力（行业认可度、头部企业校招名单命中数）
--   discipline_a_cnt  学科评估 A 类学科数
--   employment_rate   毕业去向落实率
--   further_study_rate 升学率（国内+出境）
--   avg_salary        毕业起薪中位数
--   postgrad_rate     保研率
--   faculty_phd       专任教师博士占比
--   research_fund     科研经费总额
--   satisfaction      用人单位满意度

CREATE TABLE IF NOT EXISTS ref_major_metric (
    metric_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    major_id    TEXT NOT NULL REFERENCES core_major(major_id),
    school_id   TEXT,                          -- 可空；空表示专业大类层面
    metric_key  TEXT NOT NULL,                 -- employment_rate / salary / industry_mix / postgraduate_ratio
    metric_name TEXT NOT NULL,
    value_num   REAL,
    value_text  TEXT,
    unit        TEXT,
    year        INTEGER,
    source      TEXT,
    confidence  REAL DEFAULT 0.8
);
CREATE INDEX IF NOT EXISTS idx_mm_major ON ref_major_metric(major_id, metric_key);

-- ---------------------------------------------------------------------------
-- 9.5 选考科目域（G-01）
--
--     浙江 7 选 3，合法组合 C(7,3)=35 种。把「要求」编译成一个 35 位掩码，
--     考生的选科组合就是其中一个位号，资格判定退化为一次位与运算：
--         (eligible_mask >> combo_index) & 1
--     好处：① 判定 O(1) 且无字符串解析；② 可整列预计算并建索引；
--           ③ 35 位 < 64 位，SQLite/PG 整数都能装下，无需数组类型。
--     注意：浙江的「2 科/3 科」语义是【均须选考】(AND)，不是「任选其一」。
--     这一点与山东等省不同，写错会把不合格考生放进可报池，属必然退档事故。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ref_subject (
    subject_bit   INTEGER PRIMARY KEY,         -- 0..6
    name          TEXT NOT NULL UNIQUE         -- 物理/化学/生物/思想政治/历史/地理/技术
);

CREATE TABLE IF NOT EXISTS ref_subject_combo (
    combo_index   INTEGER PRIMARY KEY,         -- 0..34
    mask7         INTEGER NOT NULL UNIQUE,     -- 7 位科目掩码
    subjects      TEXT NOT NULL,               -- '物理,化学,生物'
    is_valid      INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS core_subject_req (
    req_id          TEXT PRIMARY KEY,          -- XK{version}-{school_code}-{hash8}
    version         TEXT NOT NULL,             -- '2024' | '2027'（考试院文件版本）
    effective_from  INTEGER NOT NULL,          -- 适用起始年份（2024 / 2027）
    effective_to    INTEGER,                   -- 适用终止年份（NULL=长期）
    school_code     TEXT,                      -- 院校国标码（5 位）
    school_id       TEXT,                      -- 解析后的 core_school.school_id，NULL=未匹配
    school_name_raw TEXT,
    level           TEXT,                      -- 本科 / 高职（专科）
    major_name      TEXT NOT NULL,             -- 专业（类）名称
    major_key       TEXT NOT NULL,             -- 归一化键（去括号、去空格、去方向）
    contained_majors TEXT,                     -- 类中所含专业（2024 版专有，用于大类展开匹配）
    req_text        TEXT NOT NULL,             -- 官方原文
    req_type        TEXT,                      -- NONE / ONE / TWO / THREE
    req_mode        TEXT,                      -- ALL（均须）/ ANY（其一即可）
    subjects        TEXT,                      -- '物理,化学'
    subject_bits    INTEGER,                   -- 7 位科目掩码
    eligible_mask   INTEGER,                   -- 35 位组合掩码（位图核心）
    eligible_count  INTEGER,                   -- popcount(eligible_mask)，0..35
    raw_page        INTEGER
);
CREATE INDEX IF NOT EXISTS idx_xk_school ON core_subject_req(school_id, version);
CREATE INDEX IF NOT EXISTS idx_xk_key    ON core_subject_req(school_code, major_key, version);
CREATE INDEX IF NOT EXISTS idx_xk_mask   ON core_subject_req(eligible_mask);

-- 招生单元 × 选考要求。同一 program 可有多条：basis_year 区分「按当年要求」与「按 2027 版要求」
CREATE TABLE IF NOT EXISTS core_program_subject (
    program_id   TEXT NOT NULL REFERENCES core_program(program_id),
    req_id       TEXT NOT NULL REFERENCES core_subject_req(req_id),
    basis_year   INTEGER NOT NULL,             -- 该要求适用的考生年份
    match_method TEXT NOT NULL,                -- exact / contained / fuzzy / manual
    confidence   REAL DEFAULT 1.0,
    PRIMARY KEY (program_id, basis_year)
);
CREATE INDEX IF NOT EXISTS idx_ps_req ON core_program_subject(req_id);

-- ---------------------------------------------------------------------------
-- 10. 运维：导入留痕 / 质量问题 / 隔离区
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ops_import_batch (
    batch_id     TEXT PRIMARY KEY,
    source_file  TEXT,
    source_url   TEXT,
    file_sha256  TEXT,
    dataset      TEXT,                         -- school / program / record / score_rank / ref
    year         INTEGER,
    rows_total   INTEGER,
    rows_ok      INTEGER,
    rows_rejected INTEGER,
    imported_at  TEXT DEFAULT (datetime('now')),
    note         TEXT
);

CREATE TABLE IF NOT EXISTS ops_data_issue (
    issue_id    TEXT PRIMARY KEY,
    severity    TEXT CHECK (severity IN ('blocker','high','medium','low')),
    domain      TEXT,
    entity      TEXT,
    year        INTEGER,
    rule_code   TEXT,
    description TEXT,
    impact      TEXT,
    suggestion  TEXT,
    status      TEXT DEFAULT 'open' CHECK (status IN ('open','fixed','accepted','wontfix'))
);

-- 隔离区：校验不通过的行不丢弃，留档待复核
CREATE TABLE IF NOT EXISTS qc_quarantine (
    qid         INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    TEXT,
    rule_code   TEXT,
    year        INTEGER,
    payload     TEXT,                           -- 原始行 JSON
    reason      TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);

-- ---------------------------------------------------------------------------
-- 11. 视图
-- ---------------------------------------------------------------------------
DROP VIEW IF EXISTS v_program_detail;
CREATE VIEW v_program_detail AS
SELECT
    p.program_id, p.lineage_key, p.year, p.enroll_name, p.direction,
    p.program_type, p.enroll_level, p.duration, p.tuition,
    s.school_id, s.name AS school_name, s.province, s.city, s.level,
    s.is_985, s.is_211, s.is_dfc, s.dfc_type, s.ownership,
    m.major_id, m.name AS major_name, m.category, m.major_class,
    r.batch, r.segment, r.min_score, r.min_rank, r.plan_count, r.is_full,
    r.source AS record_source, r.confidence
FROM core_program p
JOIN core_school s ON s.school_id = p.school_id
LEFT JOIN core_major m ON m.major_id = p.major_id
LEFT JOIN admit_record r ON r.program_id = p.program_id;

DROP VIEW IF EXISTS v_program_subject;
CREATE VIEW v_program_subject AS
SELECT p.program_id, p.year, p.school_id, s.name AS school_name, p.enroll_name,
       p.enroll_level, ps.basis_year, r.version, r.req_text, r.req_type, r.req_mode,
       r.subjects, r.eligible_mask, r.eligible_count, ps.match_method, ps.confidence
FROM core_program p
JOIN core_program_subject ps ON ps.program_id = p.program_id
JOIN core_subject_req r      ON r.req_id = ps.req_id
JOIN core_school s           ON s.school_id = p.school_id;

DROP VIEW IF EXISTS v_year_coverage;
CREATE VIEW v_year_coverage AS
SELECT
    p.year,
    r.batch,
    COUNT(*)                                   AS program_cnt,
    COUNT(DISTINCT p.school_id)                AS school_cnt,
    SUM(CASE WHEN r.min_rank IS NULL THEN 1 ELSE 0 END) AS rank_missing,
    SUM(CASE WHEN r.min_score IS NULL OR r.min_score = 0 THEN 1 ELSE 0 END) AS score_missing,
    SUM(r.plan_count)                          AS plan_sum,
    MIN(r.min_score) AS score_min, MAX(r.min_score) AS score_max
FROM core_program p
JOIN admit_record r ON r.program_id = p.program_id
GROUP BY p.year, r.batch;

DROP VIEW IF EXISTS v_school_trend;
CREATE VIEW v_school_trend AS
SELECT
    p.lineage_key, p.school_id, s.name AS school_name,
    p.enroll_name, p.direction,
    GROUP_CONCAT(r.year || ':' || COALESCE(r.min_rank,'-'), '|') AS rank_by_year,
    COUNT(DISTINCT r.year) AS year_cnt
FROM core_program p
JOIN core_school s ON s.school_id = p.school_id
LEFT JOIN admit_record r ON r.program_id = p.program_id
GROUP BY p.lineage_key;

-- 一段「占位记录」视图（G-03a）。
--
-- 语义：某专业在某段未投档时，官方表不填投档线，而是把该段的控制线当 min_score 填进去，
-- 同时 min_rank 留空。占位值有两种，实测分布已核实：
--   · 一段行填「一段线」（2022=883、2023=919、2024=1848、2025=1320、2026=1140 条）
--   · 一段行填「二段线」（2023=64、2024=192、2025=527 条）—— 一段完全没投出去，
--     直接落到二段，官方把这个结果记在一段行里，值取二段线
--   · 二段行填「二段线」（2022..2026 各 8/66/198/530/541 条）
-- 判定条件统一为「min_score 等于本段或更低的段线 且 min_rank IS NULL」，
-- 因为只要位次缺失，这条记录就无法参与任何跨年比较，没有分数信息量。
DROP VIEW IF EXISTS v_admit_one_placeholder;
CREATE VIEW v_admit_one_placeholder AS
SELECT r.record_id, r.year, r.program_id, r.batch
FROM admit_record r
WHERE r.min_rank IS NULL
  AND r.min_score IN (
        SELECT score FROM admit_control_line
         WHERE year = r.year
           AND line_name IN ('一段线', '二段线'));

-- 压线风险视图（G-03）。spread = 平均分 - 投档最低分，反映录取分数的内部离散度。
--
-- 必须排除 min_score <= 一段线 的记录：xls 对「一段未投档」的专科专业
-- 用一段线占位，此时 avg_score（如 290）远低于 min_score（490），
-- 直接相减会得到 -200 这种荒谬的 spread（全库 2,960 条）。
-- 这个过滤条件写进视图，不要让调用方自己记得。
--
-- 还必须排除「一段占位记录」（见 v_admit_one_placeholder）：同一 program 一段占位 488/空
-- + 二段 491/171700，不剔除会让一个招生单元出现两行，下游按 program_id 聚合时静默重复计数。
--
-- 最后按 (year, program_id) 只保留一行：一个招生单元一年只有一个录取结果，多行必然是
-- 两种来源打架（legacy_db 二段 vs official 一段，2,290 条；2025 一段 vs 征集二段，114 条）。
-- 保留优先级：位次非空 > 分数高 > 一段。原因是位次才是浙江唯一可直接比较的量（分数逐年
-- 不可比），位次为空的记录无法参与任何跨年判断。该去重不掩盖冲突——冲突记录全部登记在
-- ops_data_issue（G-03e），视图只负责给下游一张"一个招生单元一行"的干净表。
DROP VIEW IF EXISTS v_program_risk;
CREATE VIEW v_program_risk AS
SELECT
    year, batch, program_id, school_id, school_name, enroll_name, enroll_level,
    min_score, min_rank, avg_score, spread, plan_count, admit_count, admit_ratio
FROM (
    SELECT
        p.year,
        r.batch,
        p.program_id,
        p.school_id,
        s.name                                          AS school_name,
        p.enroll_name,
        p.enroll_level,
        r.min_score,
        r.min_rank,
        r.avg_score,
        r.avg_score - r.min_score                       AS spread,
        r.plan_count,
        r.admit_count,
        CASE WHEN r.plan_count > 0
             THEN ROUND(r.admit_count * 1.0 / r.plan_count, 3) END AS admit_ratio,
        ROW_NUMBER() OVER (
            PARTITION BY p.year, p.program_id
            ORDER BY (r.min_rank IS NULL),         -- 位次非空优先
                     r.min_score DESC,             -- 其次分数高（真实投档线 > 占位线）
                     r.batch ASC                   -- 再其次一段
        ) AS rn
    FROM admit_record r
    JOIN core_program p ON p.program_id = r.program_id
    JOIN core_school  s ON s.school_id  = p.school_id
    WHERE r.avg_score IS NOT NULL
      AND r.min_score IS NOT NULL
      AND r.batch IN ('一段', '二段')
      AND r.record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder)
      AND r.min_score > COALESCE(
            (SELECT score FROM admit_control_line
              WHERE year = r.year AND line_name = '一段线'), 0)
) WHERE rn = 1;

-- ============================================================================
-- [[G-11 START]] 招生章程结构化
--
-- 浙江专业平行志愿 1:1 投档，投档即录取。真正的退档只来自硬约束：
-- 单科不达标 / 体检受限 / 外语语种 / 性别身高 / 不服从调剂。这些只在章程里。
--
-- 设计原则：
--   1. 不整篇转载章程（著作权归高校）。只登记来源 URL + 命中条款原句，
--      展示侧给引用摘句，不给全文。原件本地留存仅用于抽取与审计。
--   2. 必须区分「章程明确无限制」(operator='free') 与「章程未提及」(无记录)。
--      校验器只拦截 operator='restrict' 且考生条件不满足的情况；
--      「未提及」绝不能当成无限制，那是待人工核的缺口。
--   3. 同分排序规则里的「依次按语文、数学、外语单科成绩排序」不是报考门槛，
--      提取时必须排除，否则会误杀绝大多数考生。
-- ============================================================================
DROP TABLE IF EXISTS charter_clause;
DROP TABLE IF EXISTS school_charter;

-- 母体院校映射（校区 / 医学部 / 分校 → 主校）。
--
-- 用途：这些校区/学部是**独立招生单元**（有各自的招生计划与投档线），
--   但**招生章程由主校制定**。没有这张表，它们的体检/语种/性别风控会全部落空。
--
-- 与 core_school_alias 的区别（**不可混用**）：
--   core_school_alias = 更名映射。「绍兴文理学院」改名后仍指向同一所大学，
--     两者的招生单元应当合并，章程共用是**同一件事**。
--   本表 = 母子关系。「东北大学秦皇岛分校」是东北大学的一部分但**独立招生**，
--     招生单元绝不合并，只是**章程继承**母校的。
--
-- 为什么必须显式建表而不能靠字符串推断：
--   「中国石油大学(北京)克拉玛依校区」的母体是「中国石油大学(北京)」，
--   而「中国石油大学(华东)」是另一所大学 —— 括号里的是**校名的一部分**，
--   不是校区后缀。靠剥后缀猜会把它们混在一起（见踩坑 #14/#24）。
DROP TABLE IF EXISTS core_school_parent;
CREATE TABLE core_school_parent (
    child_id     TEXT PRIMARY KEY,   -- core_school.school_id（校区/医学部/分校）
    parent_id    TEXT NOT NULL,      -- 母校的 core_school.school_id
    relation     TEXT NOT NULL,      -- campus / medical / branch / overseas
    note         TEXT,
    created_at   TEXT,
    FOREIGN KEY (child_id)  REFERENCES core_school(school_id),
    FOREIGN KEY (parent_id) REFERENCES core_school(school_id)
);
CREATE INDEX idx_school_parent ON core_school_parent(parent_id);

CREATE TABLE school_charter (
    charter_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id    TEXT,             -- core_school.school_id；未匹配为 NULL
    school_name  TEXT NOT NULL,    -- 章程标题里的校名
    match_type   TEXT DEFAULT 'none',  -- exact / alias / normalized / parent / none
    year         INTEGER NOT NULL,
    source       TEXT NOT NULL,    -- dxsbb / chsi / zjzs / school_site
    source_url   TEXT NOT NULL,
    source_id    TEXT,             -- 源站文章 ID，保证幂等
    local_path   TEXT,             -- 原件本地路径（审计用，不对外）
    content_sha1 TEXT,
    text_len     INTEGER,
    clause_count INTEGER DEFAULT 0,
    parse_status TEXT DEFAULT 'pending',  -- ok / failed / empty
    fetched_at   TEXT,
    UNIQUE(source, source_id)
);
CREATE INDEX idx_charter_school ON school_charter(school_id, year);
CREATE INDEX idx_charter_name   ON school_charter(school_name);

CREATE TABLE charter_clause (
    clause_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    charter_id INTEGER NOT NULL REFERENCES school_charter(charter_id) ON DELETE CASCADE,
    category   TEXT NOT NULL,      -- single_subject/language/physical/gender/tuition/ownership/transfer/campus
    subject    TEXT,               -- 单科科目
    operator   TEXT,               -- >= / = / restrict / free / ref
    value      TEXT,
    unit       TEXT,
    scope      TEXT DEFAULT 'all', -- all 或具体专业
    raw_text   TEXT NOT NULL,      -- 命中原句，可追溯
    section    TEXT,               -- 所在章节
    confidence REAL DEFAULT 0.8,
    -- 同一句里可能出现多个学费金额，value 必须进唯一键，否则互相挤掉
    UNIQUE(charter_id, category, subject, value, raw_text)
);
CREATE INDEX idx_clause_charter ON charter_clause(charter_id);
CREATE INDEX idx_clause_cat     ON charter_clause(category);

-- G-11c：正文是**图片**的章程，处理痕迹留痕。
--
-- 为什么必须单独一张表：
--   正文是图片的章程，HTML 里只有一段导语。若 OCR 失败，系统不能留下
--   「和文本章程一模一样的痕迹」—— 那样下次巡检看到 parse_status='empty'
--   会以为没人查过，而真相是「查过，但图不对 / 工具不可用」。
--   这里记下：用的是哪张图、OCR 状态、置信度、失败原因。
--   有了它，「空章程」才能被分成两类：**该修的**（工具没跑）
--   与**修不了的**（源根本没有正文）。
CREATE TABLE IF NOT EXISTS charter_media (
    charter_id   INTEGER NOT NULL REFERENCES school_charter(charter_id) ON DELETE CASCADE,
    source_id    TEXT NOT NULL,
    image_path   TEXT,
    ocr_status   TEXT NOT NULL,      -- ok / no_doc_image / low_confidence / too_short / rejected / ocr_failed
    text_len     INTEGER DEFAULT 0,
    mean_score   REAL,
    note         TEXT,
    PRIMARY KEY (charter_id, image_path)
);
CREATE INDEX IF NOT EXISTS idx_charter_media_status ON charter_media(ocr_status);

-- ★ 专业级（作用域受限）的章程条款（G-11c 修复，2026-12-08）
--
-- 为什么必须单独一张表：
--   「助产专业限招女生」「英语专业限英语语种」这类条款是**专业级**的，
--   但旧实现把它们写进 charter_clause 且 scope='all'，
--   再由 v_charter_gate 用 MAX() 提升成**校级**限制 →
--     · 20 校被套上「全校只招男生/女生」的锁（实际只锁 1~2 个专业）
--     · 20 校被套上「全校外语限英语」（实际只锁英语/翻译等专业）
--   后果是**误伤 275 个 2026 一段招生单元**，把能报的专业挡在门外。
--
-- 语义分工：
--   charter_clause.scope = 'all'  → 校级硬约束 → v_charter_gate（现有逻辑不变）
--   charter_clause.scope = 专业名 → 专业级硬约束 → 本表 → v_program_scoped_gate
--
-- ★ 本表**只放专业级**条款；校级条款仍留在 charter_clause。
--   两边语义相反，绝不能混表 —— 混了就会把专业级限制又变成校级。
CREATE TABLE IF NOT EXISTS charter_scoped_clause (
    clause_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    charter_id INTEGER NOT NULL REFERENCES school_charter(charter_id) ON DELETE CASCADE,
    -- ★ school_id 冗余存一份：作用域匹配**必须**限定在同一所学校内。
    --   「英语专业限英语语种」是**某校**的英语专业，不是全国的英语专业。
    --   只靠 charter_id → school_charter 反查也能拿到 school_id，
    --   但那样每次匹配都要多一次 JOIN；冗余一份 + 建索引更快，
    --   也让「作用域必须同校」这条不变量在表层面就能断言。
    school_id  TEXT,
    category   TEXT NOT NULL,      -- language / gender / single_subject
    operator   TEXT NOT NULL,      -- restrict / free / >=
    -- ★ 单科门槛（category='single_subject'）的科目只能放这里：
    --   value 已被「分数线」占用（`英语>=110` 的 110）。
    --   塞进 value 会和 v_program_scoped_gate 的 value 语义冲突。
    subject    TEXT,               -- 单科科目（'外语' / '数学' …），其余类别为 NULL
    value      TEXT,               -- '英语' / '男' / '女' / '110'
    scope      TEXT NOT NULL,      -- 专业名 / 群组词 / 学科门类词（**一个**作用域一行）
    raw_text   TEXT NOT NULL,
    section    TEXT,
    confidence REAL DEFAULT 0.8,
    -- ★ subject 必须进唯一键：同一句里「英语≥110，数学≥110」两条，
    --   value/scope/raw_text 全同，只有 subject 不同 —— 不进键就互相挤掉一条。
    UNIQUE(charter_id, category, subject, operator, value, scope, raw_text)
);
CREATE INDEX IF NOT EXISTS idx_scoped_clause_scope ON charter_scoped_clause(category, scope);
CREATE INDEX IF NOT EXISTS idx_scoped_clause_school ON charter_scoped_clause(school_id, category);

-- 一校一年的硬约束汇总，供校验器 C2–C5 使用。
-- 只输出「明确写出」的约束；NULL 表示章程未提及，调用方必须按未知处理。
-- ★ language_limit / gender_limit 现在**只收 scope='all'** 的条款。
DROP VIEW IF EXISTS v_charter_gate;
CREATE VIEW v_charter_gate AS
SELECT
    sc.school_id,
    sc.year,
    sc.school_name,
    sc.match_type,
    sc.source_url,
    s.ownership AS ownership,          -- 办学性质用主数据，不从章程猜（章程里常有解释性文字）
    -- ★ single_subject 也**只收校级**条款（scope='all'）—— 2026-12-08 修。
    --   旧实现**没有** scope 过滤，`GROUP_CONCAT` 把**所有**作用域的条款
    --   都拼进 `subject_min`，于是「英语专业英语≥110」被当成**全校**门槛执行。
    --   而 `SINGLE_SUBJECT_MARGIN` 在 `volunteer_plan.HARD_RISK` 里（硬拦截），
    --   失效姿势是**误杀**：该校所有专业的考生都被这条门槛拦掉。
    --   实测 137/260 行的 scope 不是 'all'，涉及 89 校、2026 一段 2672 个单元。
    --   专业级条款在 `charter_scoped_clause`，由 `v_program_scoped_gate` 按专业匹配。
    GROUP_CONCAT(CASE WHEN cc.category = 'single_subject' AND cc.operator = '>='
                      AND cc.scope = 'all'
                      THEN cc.scope || ':' || cc.subject || '>=' || cc.value
                           || COALESCE(cc.unit, '分') END, '; ') AS subject_min,
    -- ★ 校级单科门槛的**原句**（2026-12-08 新增）。
    --   闸门层必须能看到原句才能识别「分档限定」：
    --     「艺术类和体育类专业，浙江省考生要求外语≥60分，外省考生…≥50分」
    --   这类条款抽取侧认不出作用域，只能降级成校级；但降级**不能连
    --   适用条件一起丢** —— 只留「≥60」会拦住报该校数学专业、
    --   外语 55 分的浙江考生（温州大学实测）。
    --   所以原句要一路传到 `volunteer_pool.single_subject_warn()`，
    --   由它判「带分档限定 → 只提示不硬拦」。
    GROUP_CONCAT(CASE WHEN cc.category = 'single_subject' AND cc.operator = '>='
                      AND cc.scope = 'all'
                      THEN cc.raw_text END, ' ') AS subject_min_text,
    -- ★ language / gender 只收**校级**条款（scope='all'）。
    --   专业级条款（「英语专业限英语语种」「助产专业限招女生」）在
    --   charter_scoped_clause 里，由 v_program_scoped_gate 按专业匹配。
    --   若这里不限制 scope，就会把专业级限制提升成全校限制（实测 20 校
    --   275 个 2026 一段单元被误拦）。
    MAX(CASE WHEN cc.category = 'language' AND cc.operator = 'restrict'
              AND cc.scope = 'all' THEN cc.value END) AS language_limit,
    MAX(CASE WHEN cc.category = 'language' AND cc.operator = 'free'
              AND cc.scope = 'all' THEN '不限' END) AS language_free,
    MAX(CASE WHEN cc.category = 'gender'   AND cc.operator = 'restrict'
              AND cc.scope = 'all' THEN cc.value END) AS gender_limit,
    MAX(CASE WHEN cc.category = 'gender'   AND cc.operator = 'free'
              AND cc.scope = 'all' THEN '不限' END) AS gender_free,
    MAX(CASE WHEN cc.category = 'physical' AND cc.operator = 'restrict' THEN cc.value END) AS physical_limit,
    MAX(CASE WHEN cc.category = 'physical' AND cc.operator = 'ref'      THEN '见指导意见' END) AS physical_ref,
    GROUP_CONCAT(CASE WHEN cc.category = 'physical' AND cc.operator = 'advice' THEN cc.value END, '; ') AS physical_advice,
    -- ★ physical/free（2026-12-07 新增）：学校**明确声明没有门槛**的条款。
    --   如「学校所有招生专业均无身高要求」「其他专业无特殊体检限制」。
    --   语义 = 放宽，方向与 physical_limit 相反。
    --   必须单独成一个字段，不能塞进 limit：
    --     volunteer_pool.physical_flags() 的关键词粗判会检查
    --     「身高/体重/BMI」是否出现在 physical_limit 里 —— 含「身高」二字的
    --     **放宽**条款若进了 limit，会给身高不达标的考生误打体检受限标记。
    --   同时它也不进 advice（advice 会进同一段 blob，同样触发粗判）。
    --   只进 free，闸门层完全不参与匹配，家长端作为「该校明确无此门槛」展示。
    MAX(CASE WHEN cc.category = 'physical' AND cc.operator = 'free'     THEN cc.value END) AS physical_free,
    GROUP_CONCAT(CASE WHEN cc.category = 'tuition'
                      THEN cc.value || COALESCE(cc.unit, '') END, '; ') AS tuition,
    MAX(CASE WHEN cc.category = 'campus' THEN cc.value END) AS campus
FROM (
    -- 一个 school_id 一年只能有一篇有效章程。不同校名（含别名/规范化）可能
    -- 指向同一 school_id，不去重会让下游招生单元静默翻倍。
    SELECT c.school_id, c.year, c.school_name, c.match_type, c.source_url, c.charter_id
    FROM (
        SELECT sc2.*,
               ROW_NUMBER() OVER (
                 PARTITION BY sc2.school_id, sc2.year
                 ORDER BY (sc2.match_type='exact') DESC, sc2.text_len DESC
               ) AS rn
        FROM school_charter sc2
        WHERE sc2.school_id IS NOT NULL
    ) c
    WHERE c.rn = 1

    UNION ALL

    -- ★ 母体继承（2026-12-07 新增，G-11a 收口）：
    --   校区/分部（如 华北电力大学(保定)、东北大学秦皇岛分校）**独立招生**，
    --   但招生章程由主校制定。缺了这一层，它们的体检/语种/性别风控全部落空
    --   （实测 2026 一段 233 个招生单元）。
    --
    --   实现要点：继承来的章程**挂在子校的 school_id 下**，
    --   但 match_type 标记为 'parent'、source_url 仍是母校的 ——
    --   家长看到的是「母校的章程」，而不是「这所学校没章程」。
    --
    --   优先级：子校自己有章程 → 用自己的（上面的分支）；
    --           没有才继承母公司。医学部/境外校区**不继承**
    --           （它们的章程与主校不同，继承会把「主校无限制」
    --             错误套到医学部上 —— 方向上从漏报变成误报，不安全）。
    SELECT p.child_id, pc.year, pc.school_name, 'parent', pc.source_url, pc.charter_id
    FROM core_school_parent p
    JOIN (
        SELECT sc2.*,
               ROW_NUMBER() OVER (
                 PARTITION BY sc2.school_id, sc2.year
                 ORDER BY (sc2.match_type='exact') DESC, sc2.text_len DESC
               ) AS rn
        FROM school_charter sc2
        WHERE sc2.school_id IS NOT NULL
    ) pc ON pc.school_id = p.parent_id AND pc.rn = 1
    WHERE p.relation NOT IN ('medical', 'overseas')
      AND NOT EXISTS (SELECT 1 FROM school_charter sc3 WHERE sc3.school_id = p.child_id)
) sc
LEFT JOIN core_school s ON s.school_id = sc.school_id
LEFT JOIN charter_clause cc ON cc.charter_id = sc.charter_id
GROUP BY sc.school_id, sc.year, sc.school_name, sc.match_type, sc.source_url, s.ownership;

-- ★ 专业级作用域闸门（G-11c 修复，2026-12-08）
--
-- 把 charter_scoped_clause 里的**专业级**条款落到具体招生单元上。
--
-- 为什么需要这张视图：
--   「英语专业限英语语种」「助产专业限招女生」这类条款只约束**部分专业**，
--   但旧实现用 MAX() 提升成**校级**限制 → 20 校 275 个 2026 一段单元被误拦。
--   拆成两张表后，校级条款留在 charter_clause，专业级条款必须**按专业匹配**
--   才能落到单元上 —— 这张视图就是那个匹配点。
--
-- ★ 匹配键是 base_name（专业名去括号后的主体），不是 enroll_name：
--   「英语(师范)」的 base_name 是「英语」，章程里写「英语专业」指的是同一个专业。
--   用 base_name 才能覆盖所有带方向的招生单元。
--
-- ★ 匹配必须**双向**：
--   正向：章程说的专业名在库里存在 → 该专业的所有单元都被约束；
--   反向：库里某个单元的专业名出现在章程条款里 → 同样被约束。
--   单向匹配会漏掉「章程写『外国语言文学类』但库里拆成『英语』『翻译』」这类。
--
-- ★★ 作用域只能在**同一所学校内**匹配（2026-12-08 修正）。
--   「英语专业限英语语种」是**某校**的英语专业，不是全国的英语专业。
--   所以必须先解析出「该校当前生效的那一篇章程」，再用 school_id 限定 core_program。
--   旧草稿在 CTE 里引用了不存在的 ssc.program_id，且没做学校限定 —— 无法执行。
--
-- ★ 章程版本口径必须与 v_charter_gate **完全一致**，否则两套闸门会打架：
--     · 一校一年只取一篇有效章程（exact 优先，其次正文长的）；
--     · 子校（校区/分部）可继承母校的章程，医学部/境外校区**不继承**；
--     · 最终取该校**最新**的一版（与 v_program_gate_all 的 MAX(year) 口径一致）。
--   口径不同 → 校级闸门按 2026 章程判、专业级闸门按 2025 章程判 → 自相矛盾。
DROP VIEW IF EXISTS v_program_scoped_gate;
CREATE VIEW v_program_scoped_gate AS
WITH charter_pick AS (
    -- 一校一年只留一篇有效章程
    SELECT sc2.school_id, sc2.year, sc2.charter_id,
           ROW_NUMBER() OVER (
             PARTITION BY sc2.school_id, sc2.year
             ORDER BY (sc2.match_type='exact') DESC, sc2.text_len DESC
           ) AS rn
    FROM school_charter sc2
    WHERE sc2.school_id IS NOT NULL
),
eff AS (
    -- 本校自己的章程
    SELECT school_id, year, charter_id FROM charter_pick WHERE rn = 1
    UNION ALL
    -- 母体继承（校区/分部）：医学部/境外校区**不继承**
    SELECT p.child_id, pc.year, pc.charter_id
    FROM core_school_parent p
    JOIN charter_pick pc ON pc.school_id = p.parent_id AND pc.rn = 1
    WHERE p.relation NOT IN ('medical', 'overseas')
      AND NOT EXISTS (SELECT 1 FROM school_charter sc3 WHERE sc3.school_id = p.child_id)
),
latest AS (
    -- 每校**最新**一版生效章程
    SELECT school_id, charter_id
    FROM (
        SELECT eff.school_id, eff.charter_id,
               ROW_NUMBER() OVER (
                 PARTITION BY eff.school_id
                 ORDER BY eff.year DESC, eff.charter_id DESC
               ) AS r
        FROM eff
    )
    WHERE r = 1
),
scope_rows AS (
    -- 只取生效章程下的专业级条款。
    -- ★ scope 已经是**一个**专业名（抽取器按专业拆行），这里绝不能再按顿号拆 ——
    --   库里存在「政治学、经济学与哲学」这种**本身含顿号**的专业名，
    --   拆开就永远匹配不上。
    --
    -- ★ school_id 取自 charter_scoped_clause（抽取时写入），
    --   再用生效章程的 school_id 校验一次 —— 防止子校继承的条款
    --   被算到母体自己的专业头上。
    SELECT lt.school_id, sc.category, sc.operator, sc.value,
           TRIM(sc.scope) AS major, sc.subject, sc.raw_text
    FROM charter_scoped_clause sc
    JOIN latest lt ON lt.charter_id = sc.charter_id
    WHERE TRIM(sc.scope) NOT IN ('', 'all')
      AND (sc.school_id IS NULL OR sc.school_id = lt.school_id)
),
major_hit AS (
    -- ★ 匹配键是 base_name（专业名去括号后的主体）：
    --     「英语(师范)」的 base_name 是「英语」，章程写「英语专业」指的是同一个专业。
    --   enroll_name 也参与匹配，覆盖 base_name 为空的单元。
    --
    -- ★ 还要匹配 **base_name 去掉括号后的主干**：
    --     库里 176 个 base_name 带括号（「英语(祖楠班)」「翻译(法律英语方向)」…），
    --     章程写「英语专业」时，这些**派生单元**同样受约束。
    --     只按精确 base_name 匹配会漏掉它们。
    --     精确比对主干（而非 LIKE '英语%'）——「英语教育」「小学英语教育」不受「英语专业」约束。
    --
    -- ★★ 三种 scope 形态（2026-12-08 新增 ② ③）：
    --   ① 具体专业名（`英语`、`环境科学(中外合作办学)`）→ 全等匹配（上面三条）
    --   ② 群组词（`中外合作办学`、`高本贯通`、`国际班`）→ 限定词出现在
    --      base_name / enroll_name 的**括号里**
    --      「中外合作办学专业要求外语≥90分」= 所有中外合作办学专业
    --      实测 %中外合作办学% 覆盖 4709 个单元、%高本贯通% 136、%国际班% 39
    --   ③ 学科门类词（`艺术类`、`体育类`）→ base_name **前缀**匹配
    --      实测 艺术 26 / 体育 10 / 美术 3 / 音乐 5 / 舞蹈 2 / 表演 7
    --   ★ ②③ 必须**精确到括号内/前缀**，不能裸 LIKE '%X%' ——
    --     否则「艺术」会命中「艺术史论」，与「艺术类专业」不是一回事。
    SELECT DISTINCT
           p.program_id,
           sr.category,
           sr.operator,
           sr.value,
           sr.subject,
           sr.major AS scope,
           sr.raw_text
    FROM scope_rows sr
    JOIN core_program p
      ON p.school_id = sr.school_id
     AND (  p.base_name = sr.major
         OR p.enroll_name = sr.major
         OR (CASE
               WHEN instr(p.base_name, '(') > 0
                 THEN substr(p.base_name, 1, instr(p.base_name, '(') - 1)
               WHEN instr(p.base_name, '（') > 0
                 THEN substr(p.base_name, 1, instr(p.base_name, '（') - 1)
               ELSE p.base_name
             END) = sr.major
         -- ② 群组词：限定词出现在括号里
         OR (   instr(p.base_name, '(') > 0
            AND instr(p.base_name, '(' || sr.major || ')') > 0 )
         OR (   instr(p.base_name, '（') > 0
            AND instr(p.base_name, '（' || sr.major || '）') > 0 )
         OR (   instr(p.enroll_name, '(') > 0
            AND instr(p.enroll_name, '(' || sr.major || ')') > 0 )
         OR (   instr(p.enroll_name, '（') > 0
            AND instr(p.enroll_name, '（' || sr.major || '）') > 0 )
         -- ③ 学科门类词：「艺术类」→ base_name 以「艺术」开头
         OR (   sr.major LIKE '%类'
            AND length(sr.major) <= 6
            AND substr(p.base_name, 1, length(sr.major) - 1)
                = substr(sr.major, 1, length(sr.major) - 1) )
         )
)
SELECT
    m.program_id,
    -- 语种限制：该单元上所有 language/restrict 条款的语种并集
    GROUP_CONCAT(DISTINCT CASE WHEN m.category='language' AND m.operator='restrict'
                               THEN m.value END) AS program_language_limit,
    -- 性别锁定：只招男生 / 只招女生
    --
    -- ★ 「男」「女」两个都出现 → '男女'（不锁）。
    --   同一专业同时出现男女两种限制，说明条款本身是比例表述而非硬锁，
    --   按硬锁处理会误杀一半考生 —— 宁可不锁。
    CASE
      WHEN SUM(CASE WHEN m.category='gender' AND m.operator='restrict'
                      AND m.value LIKE '%男%' THEN 1 ELSE 0 END) > 0
        AND SUM(CASE WHEN m.category='gender' AND m.operator='restrict'
                      AND m.value LIKE '%女%' THEN 1 ELSE 0 END) > 0
        THEN '男女'
      WHEN SUM(CASE WHEN m.category='gender' AND m.operator='restrict'
                      AND m.value LIKE '%男%' THEN 1 ELSE 0 END) > 0 THEN '男'
      WHEN SUM(CASE WHEN m.category='gender' AND m.operator='restrict'
                      AND m.value LIKE '%女%' THEN 1 ELSE 0 END) > 0 THEN '女'
    END AS program_gender_lock,
    -- ★ 单科门槛（2026-12-08 新增）：该单元上所有 single_subject 条款。
    --   格式与 v_charter_gate.subject_min 一致：`scope:subject>=value分`，
    --   多条用 '; ' 连接，闸门侧 `single_subject_warn()` 按作用域逐条判。
    --   ★ 科目取自 subject 列，不是 scope 列 —— scope 是**作用域**（专业名）。
    --   ★ 专业级**覆盖**校级：同一专业同时有校级和专业级门槛时，
    --     专业级那条更具体，优先用；校级那条在 v_charter_gate 里仍保留
    --     （其它专业需要它）。合并逻辑在闸门侧（volunteer_pool）。
    -- ★ SQLite 的 `GROUP_CONCAT(DISTINCT x, sep)` **不合法**
    --   （「DISTINCT aggregates must have exactly one argument」）。
    --   先去重再拼：子查询 DISTINCT，外层 GROUP_CONCAT 不再带 DISTINCT。
    (SELECT GROUP_CONCAT(t.rule, '; ') FROM (
        SELECT DISTINCT m2.scope || ':' || m2.subject || '>=' || m2.value AS rule
          FROM major_hit m2
         WHERE m2.program_id = m.program_id
           AND m2.category = 'single_subject' AND m2.operator = '>='
           AND m2.subject IS NOT NULL AND m2.subject <> ''
     ) t) AS program_subject_min,
    -- ★ 专业级单科门槛的**原句**（分档识别用，同校级 subject_min_text）。
    (SELECT GROUP_CONCAT(t.txt, ' ') FROM (
        SELECT DISTINCT m3.raw_text AS txt
          FROM major_hit m3
         WHERE m3.program_id = m.program_id
           AND m3.category = 'single_subject'
     ) t) AS program_subject_text,
    GROUP_CONCAT(DISTINCT m.raw_text) AS program_scope_text
FROM major_hit m
GROUP BY m.program_id;

-- 覆盖率视图：按年看有多少招生单元所在院校已有章程
DROP VIEW IF EXISTS v_charter_coverage;
CREATE VIEW v_charter_coverage AS
SELECT
    p.year,
    COUNT(DISTINCT p.school_id) AS target_schools,
    COUNT(DISTINCT sc.school_id) AS chartered_schools,
    ROUND(100.0 * COUNT(DISTINCT sc.school_id) / NULLIF(COUNT(DISTINCT p.school_id), 0), 1) AS coverage_pct,
    COUNT(DISTINCT p.program_id) AS target_programs,
    COUNT(DISTINCT CASE WHEN sc.school_id IS NOT NULL THEN p.program_id END) AS covered_programs
FROM core_program p
LEFT JOIN school_charter sc ON sc.school_id = p.school_id AND sc.year = p.year
                               AND sc.match_type <> 'parent'
WHERE p.year >= 2023
GROUP BY p.year;

-- 招生单元 × 章程硬约束。
-- 关键点：历史投档记录（2023–2025）用于看位次，但风控必须用「当前有效章程」
-- （2026 版），否则拿三年前的章程判断今年的退档风险是错的。
-- 所以这里取该校最新一版章程，并把 charter_year 显式输出，避免误读。
-- 体检判定器的输入视图。
--
-- 重要修正（2026-12-07）：原视图基于 v_program_risk，而 v_program_risk 要求
-- avg_score 非空，因此天然不含 2026 年（实测只有 2023/2024/2025 三年的数据）。
-- 结果是「按 2026 目标年生成的 80 志愿方案」根本没法做体检判定 ——
-- 而体检恰恰是最容易导致退档的那一类风险。
-- 这里改用 v_program_gate_all（不要求 avg_score，覆盖 2026 一年段 17,403 个单元）。
--
-- 章程仍然取该校**最新一版**（含 2026），因为用三年前的章程判断今年的
-- 退档风险是错的；charter_year 显式输出，避免误读。
DROP VIEW IF EXISTS v_program_charter_gate;
CREATE VIEW v_program_charter_gate AS
SELECT
    v.year,
    v.program_id,
    v.school_id,
    v.school_name,
    v.enroll_name,
    v.min_rank,
    v.min_score,
    g.year            AS charter_year,
    g.match_type,
    g.ownership,
    g.subject_min,
    g.language_limit,
    g.language_free,
    g.gender_limit,
    g.gender_free,
    g.physical_limit,
    g.physical_ref,
    g.physical_advice,
    g.physical_free,
    g.tuition,
    g.campus,
    g.source_url      AS charter_url
FROM v_program_gate_all v
LEFT JOIN v_charter_gate g
       ON g.school_id = v.school_id
      AND g.year = (SELECT MAX(g2.year) FROM v_charter_gate g2
                     WHERE g2.school_id = v.school_id);
-- [[G-11 END]]

-- ============================================================================
-- [[PROFILE START]] G-08~G-10 画像宽表
-- 数据源：universities.db 教育部第四轮学科评估 + school_tiers，
-- 由 etl/import_profile.py 导入。缺失指标保持 NULL，不能当 0。
-- ============================================================================
DROP VIEW IF EXISTS v_school_profile;
CREATE VIEW v_school_profile AS
SELECT
    s.school_id, s.name, s.province, s.level, s.ownership,
    s.is_985, s.is_211, s.is_dfc,
    MAX(CASE WHEN m.metric_key='discipline_a_cnt' THEN m.value_num END) AS discipline_a_cnt,
    MAX(CASE WHEN m.metric_key='discipline_b_cnt' THEN m.value_num END) AS discipline_b_cnt,
    MAX(CASE WHEN m.metric_key='discipline_top'   THEN m.value_text END) AS discipline_top,
    MAX(CASE WHEN m.metric_key='tier'             THEN m.value_text END) AS tier,
    MAX(CASE WHEN m.metric_key='tier_rank'        THEN m.value_num  END) AS tier_rank,
    MAX(CASE WHEN m.metric_key='tier_score'       THEN m.value_num  END) AS tier_score,
    (SELECT COUNT(*) FROM ref_discipline_eval e
      WHERE e.school_id=s.school_id AND e.eval_round=4) AS eval_count
FROM core_school s
LEFT JOIN ref_school_metric m ON m.school_id=s.school_id
GROUP BY s.school_id, s.name, s.province, s.level, s.ownership,
         s.is_985, s.is_211, s.is_dfc;
-- [[PROFILE END]]

-- ============================================================================
-- [[G15 START]] G-15 招生计划（高校招生网采集，浙江省内优先）
--
-- 官方招生计划在考试院登录墙后，本表是补充源：从各校招生网公开的
-- "浙江省招生计划" HTML 表格采集。学费/学制/计划数/选考科目/单科要求
-- 一次补齐。权威口径仍以考试院公布为准——表头通常也这么写。
-- ============================================================================
DROP TABLE IF EXISTS school_plan_source;
DROP TABLE IF EXISTS school_plan_item;

-- 一个来源页 = 一校一年一份浙江招生计划
CREATE TABLE school_plan_source (
    source_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id    TEXT,
    school_name  TEXT NOT NULL,
    year         INTEGER NOT NULL,
    source_url   TEXT NOT NULL,
    site_url     TEXT,
    local_path   TEXT,
    header       TEXT,                  -- 表头原文
    item_count   INTEGER DEFAULT 0,
    parse_status TEXT DEFAULT 'ok',     -- ok/no_plan_table/fetch_failed
    fetched_at   TEXT,
    UNIQUE(school_id, year, source_url)
);

-- 计划明细行
CREATE TABLE school_plan_item (
    item_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id    INTEGER NOT NULL REFERENCES school_plan_source(source_id) ON DELETE CASCADE,
    year         INTEGER NOT NULL,
    school_id    TEXT,
    category     TEXT,                  -- 普通类/地方专项/艺术类…
    major_name   TEXT NOT NULL,
    plan_count   INTEGER,
    duration     INTEGER,               -- 学制年数（中文/阿拉伯均转数字）
    tuition      INTEGER,               -- 元/学年
    subject_req  TEXT,                  -- 选考科目原文
    remark       TEXT,                  -- 备注（含单科要求）
    UNIQUE(source_id, major_name, category, plan_count)
);
CREATE INDEX idx_plan_item_school ON school_plan_item(school_id, year);

-- 一校一年的计划宽表（用于回填 core_program）
DROP VIEW IF EXISTS v_school_plan;
CREATE VIEW v_school_plan AS
SELECT
    s.school_id, s.school_name, s.year, s.source_url,
    COUNT(*) AS item_count,
    SUM(i.plan_count) AS plan_total,
    MIN(i.tuition) AS tuition_min,
    MAX(i.tuition) AS tuition_max,
    GROUP_CONCAT(i.subject_req, '; ') AS subject_reqs
FROM school_plan_source s
JOIN school_plan_item i ON i.source_id = s.source_id
GROUP BY s.school_id, s.school_name, s.year, s.source_url;
-- [[G15 END]]

-- ============================================================================
-- [[G05 START]] G-05 学费 / 学制 / 办学地点
--
-- ★ 为什么校级学费**不**回填 core_program.tuition：
--   章程里的学费是「校级多档」——一校 1~26 个金额，分别对应不同专业类别
--   （普通类/艺术类/中外合作），没有专业归属。core_program.tuition 的语义是
--   「**该专业**的学费」，把校级值写进去会让家长看到「宁波大学计算机 5000 元」，
--   而该校计算机实际 6900 元。所以：
--     · core_program.tuition / duration 只接受**专业级**来源（school_plan_item）；
--     · 校级区间单独落 school_fee_range，导出时明确标「校级区间」。
--   两条口径绝不能混在一个列里（坑 #63 同源：数字看着变好，语义已经错了）。
--
-- ★ 金额清洗是必须的，不是可选的：
--   原始 tuition 条款 4,286 条里有 1,605 条（37%）不是学费 ——
--   「国家奖学金 10000 元/年」「住宿费 1200 元/年」「助学贷款最高 20000 元/年」
--   都带「元/年」，会被学费正则一并收走。不清洗的后果是区间变成「300–5000」，
--   家长会以为学费 300 元。
-- ============================================================================
DROP TABLE IF EXISTS school_fee_range;
DROP TABLE IF EXISTS school_location;
DROP VIEW IF EXISTS v_program_fee;

-- 一校一年的**校级**学费区间（清洗后）
CREATE TABLE school_fee_range (
    school_id   TEXT NOT NULL,
    year        INTEGER NOT NULL,
    tuition_lo  INTEGER,             -- 清洗后最低学费（元/学年）
    tuition_hi  INTEGER,             -- 清洗后最高学费（元/学年，含中外合作境外段）
    n_amounts   INTEGER,             -- 保留的金额档数
    n_dropped   INTEGER,             -- 判为奖助/住宿/杂费而剔除的条数
    source      TEXT,                -- charter / plan_item
    PRIMARY KEY (school_id, year)
);
CREATE INDEX idx_fee_range_year ON school_fee_range(year);

-- 一校一年的办学地点（从章程「学校地址」条款提取，已剥电话/邮编）
CREATE TABLE school_location (
    school_id   TEXT NOT NULL,
    year        INTEGER NOT NULL,
    province    TEXT,
    city        TEXT,
    campus_name TEXT,                -- 章程显式写出的「XX校区」，没有则 NULL
    raw         TEXT,                -- 清洗后的原文，备查
    PRIMARY KEY (school_id, year)
);

-- 招生单元级视图：专业级优先，缺失时降级为校级区间（口径由 tuition_scope 标明）
CREATE VIEW v_program_fee AS
SELECT
    p.program_id, p.year, p.school_id, p.enroll_name, p.program_type,
    p.tuition  AS tuition_major,
    p.duration AS duration_major,
    f.tuition_lo, f.tuition_hi,
    l.province, l.city, l.campus_name,
    CASE WHEN p.tuition IS NOT NULL        THEN 'major'
         WHEN f.tuition_lo IS NOT NULL     THEN 'school'
         ELSE 'none' END AS tuition_scope
FROM core_program p
LEFT JOIN school_fee_range f ON f.school_id = p.school_id AND f.year = p.year
LEFT JOIN school_location  l ON l.school_id = p.school_id AND l.year = p.year;
-- [[G05 END]]

-- ============================================================================
-- [[G11B START]] G-11b 体检结论结构化
--
-- 教育部《普通高等学校招生体检工作指导意见》（教学〔2003〕3号）分三部分：
--   一、学校可以不予录取        → severity='reject'  一票否决
--   二、学校有关专业可不予录取  → severity='major'   专业级否决
--   三、不宜就读的专业          → severity='advice'  仅提示，不得据此拒录（原文明确）
--
-- 关键：第三部分「不宜就读」学校不得据此拒绝录取，绝不能做成 block。
-- 这是最容易做错的地方——把它和一、二类混为一谈会造成误杀。
-- ============================================================================
DROP TABLE IF EXISTS ref_physical_rule;
DROP TABLE IF EXISTS student_physical;

-- 国家标准规则。一条 = 一个体检条件 → 一组限制专业。
CREATE TABLE ref_physical_rule (
    rule_id       TEXT PRIMARY KEY,          -- 如 'II-1' 第二部分第1条
    part          INTEGER NOT NULL,          -- 1/2/3 对应指导意见三部分
    severity      TEXT NOT NULL,             -- reject / major / advice
    condition_key TEXT NOT NULL,             -- 机器键：color_weak / color_blind / myopia_400 ...
    condition_cn  TEXT NOT NULL,             -- 中文条件名
    rule_text     TEXT NOT NULL,             -- 官方原文
    major_list    TEXT,                      -- 限制专业清单（原文）
    source        TEXT DEFAULT '教学〔2003〕3号',
    UNIQUE(part, condition_key)
);

-- 考生体检档案（用户数据，一条 = 一名考生的一项结论）。
-- 不在本库存储个人信息，只存体检标志位与数值，供校验器使用。
CREATE TABLE student_physical (
    profile_id    TEXT NOT NULL,             -- 考生档案标识（外部传入）
    condition_key TEXT NOT NULL,             -- 对应 ref_physical_rule.condition_key
    value_num     REAL,                      -- 如矫正度数 450、裸眼视力 4.7
    value_text    TEXT,
    created_at    TEXT,
    PRIMARY KEY (profile_id, condition_key)
);

-- 考生体检结论 × 招生单元 的判定结果。
-- 物化视图语义：由 tools/physical_gate.py 重算，不保证实时。
DROP TABLE IF EXISTS cached_physical_gate;
CREATE TABLE cached_physical_gate (
    profile_id    TEXT NOT NULL,
    program_id    TEXT NOT NULL,
    decision      TEXT NOT NULL,             -- block / warn / pass
    rule_id       TEXT,
    condition_cn  TEXT,
    reason        TEXT,
    computed_at   TEXT,
    PRIMARY KEY (profile_id, program_id)
);

-- 判定展开视图：某考生的体检标志命中哪些标准规则
DROP VIEW IF EXISTS v_physical_match;
CREATE VIEW v_physical_match AS
SELECT
    sp.profile_id,
    r.rule_id,
    r.part,
    r.severity,
    r.condition_key,
    r.condition_cn,
    r.rule_text,
    r.major_list,
    sp.value_num,
    sp.value_text
FROM student_physical sp
JOIN ref_physical_rule r ON r.condition_key = sp.condition_key
                        AND (r.severity <> 'advice' OR r.part = 3);
-- [[G11B END]]

-- [[G23C START]] G-23c 校级专业体检限制（章程原文 → 结构化）
--
-- 国标 ref_physical_rule 只覆盖教学〔2003〕3号的 20 条；各校自己加的专业清单
-- （如「色弱不予录取服装工程技术、城市轨道交通运营管理…」）此前只躺在
-- charter_clause.raw_text 里，判定器 tools/physical_gate.py 根本不读它 ——
-- 结果是这类校级限制全部漏报（不是误报，但仍是错的）。
--
-- 独立成段而不是塞进 G11B：physical_gate.import_rules() 对 G11B 段用了
-- assert_scoped 白名单（只允许 DROP 那 4 个对象），加新表会挡住它。
-- 本段只有 CREATE，不放任何 DROP。
CREATE TABLE IF NOT EXISTS school_physical_rule (
    rule_id       TEXT    NOT NULL,          -- S-{school_id}-{condition_key}-{clause_id}
    school_id     TEXT    NOT NULL,
    charter_year  INTEGER NOT NULL,          -- 章程年份；单元按 charter_year 匹配
    condition_key TEXT    NOT NULL,          -- 与国标共用同一套 condition_key
    severity      TEXT    NOT NULL DEFAULT 'major',  -- major/reject=block；advice/warn=warn
    major_list    TEXT    NOT NULL,          -- '|' 分隔，已用真实专业名校验
    threshold_min REAL,                      -- G-23r：身高下限（厘米）/视力阈值等
    threshold_max REAL,                      -- G-23r：身高上限（厘米），仅区间条款填
    clause_id     INTEGER NOT NULL,          -- 溯源：charter_clause.clause_id
    raw_text      TEXT    NOT NULL,          -- 溯源：抽取源文，便于抽查误抽
    source        TEXT    NOT NULL DEFAULT 'charter',
    PRIMARY KEY (rule_id)
);
CREATE INDEX IF NOT EXISTS idx_school_phys ON school_physical_rule(school_id, charter_year, condition_key);
-- [[G23C END]]

-- ============================================================================
-- [[G13 START]] 军警类院校专门体检/体能标准
--
-- 与 G-11b 并行但不可混用：
--   G-11b = 教学〔2003〕3号，管全国所有普通专业（reject/major/advice）
--   G-13  = 公安院校公安专业 / 军校有军籍学员的专门准入标准
--
-- 三条铁律：
--   1. 司法警官职业学院不是公安院校，禁止套用公安标准。
--   2. 海军军医大学当前库内均为无军籍地方生（program_type='普通'），禁止套用军检标准。
--   3. 体测是「四项中三项合格」的整体判定；单项不合格不等于一票否决。
-- ============================================================================
DROP TABLE IF EXISTS ref_special_rule;
DROP TABLE IF EXISTS cached_special_gate;

CREATE TABLE ref_special_rule (
    rule_id       TEXT PRIMARY KEY,
    scope         TEXT NOT NULL,             -- special_rules.json 的 scope key
    special_type  TEXT NOT NULL,             -- police / military
    severity      TEXT NOT NULL,             -- reject / warn
    condition_key TEXT NOT NULL,
    condition_cn  TEXT NOT NULL,
    operator      TEXT NOT NULL,             -- min/max/range/eq/false/pass/count_min/min_grade
    value_num     REAL,
    value_num2    REAL,
    value_text    TEXT,
    applies_to    TEXT,                      -- 男 / 女 / NULL=不限
    unit          TEXT,
    fitness_item  TEXT,                      -- 50m/lj/endurance/strength
    major_scope   TEXT,                      -- 仅限某专业，如涉外警务
    school_scope  TEXT,                      -- 仅限某院校，如浙江警察学院
    rule_text     TEXT NOT NULL,
    source        TEXT NOT NULL,
    source_url    TEXT,
    note          TEXT,
    -- G-18：岗位补充标准
    post_scope    TEXT,                      -- 逗号分隔岗位代码；NULL=该 scope 全部岗位
    eval_mode     TEXT NOT NULL DEFAULT 'self',  -- self=考生可自评 / onsite=须军检现场判定
    when_key      TEXT,                      -- 条件触发：仅当 when_key 满足 when_op/when_value 才适用
    when_op       TEXT,                      -- lt / le / gt / ge / eq
    when_value    REAL
);

-- ----------------------------------------------------------------------------
-- 岗位字典（G-18）
--
-- 《军队选拔军官和文职人员体检标准》第三章「选拔军官补充标准」按岗位类别
-- 追加要求。岗位不是专业：同一专业在不同军种可能对应不同岗位标准，
-- 所以岗位必须独立成表，由招生计划的「体格检查标准」列决定，不能靠专业名猜。
-- ----------------------------------------------------------------------------
DROP TABLE IF EXISTS ref_special_post;
CREATE TABLE ref_special_post (
    post_code    TEXT PRIMARY KEY,           -- armor / surface_ship / submarine / diving ...
    post_cn      TEXT NOT NULL,              -- 装甲类
    category     TEXT NOT NULL,              -- 外科 / 内科 / 眼科 / 耳鼻咽喉科 / 口腔科 / 医学影像
    std_name     TEXT NOT NULL,              -- 官方原文岗位名，如「装甲类岗位」
    match_std    TEXT,                       -- physical_std 关键字（逗号分隔），如「装甲」
    match_target TEXT,                       -- 培养目标关键字（逗号分隔），如「中央警卫团」
    rule_text    TEXT,
    note         TEXT,
    source       TEXT,
    source_url   TEXT
);

-- 招生单元 → 岗位集合。一个单元可能同时属于多个岗位（如「地理空间信息、电子对抗」）。
-- 刻意用 IF NOT EXISTS：本表由导入器派生，重导规则（--import-rules）不应把它清空。
CREATE TABLE IF NOT EXISTS program_post_scope (
    program_id   TEXT PRIMARY KEY,
    post_scopes  TEXT NOT NULL,              -- 逗号分隔；'' = 仅通用标准
    basis        TEXT,                       -- 依据原文（physical_std 或培养目标）
    note         TEXT
);

DROP VIEW IF EXISTS v_special_gate_scope;
CREATE VIEW v_special_gate_scope AS
-- 公安院校公安专业：库内院校名命中 + 专业名命中 include，且未被 exclude 明确排除。
-- 注意：提前批公安专业目前未进入 core_program（见 G-06），本视图当前为空属预期。
SELECT DISTINCT
    p.program_id, p.year, p.enroll_name, s.name AS school_name,
    'police' AS special_type, 'police_public_security' AS scope,
    NULL AS gender_lock, NULL AS post_scopes
FROM core_program p
JOIN core_school s ON s.school_id = p.school_id
WHERE s.name IN (
    '浙江警察学院','中国人民公安大学','中国人民警察大学','中国刑事警察学院',
    '郑州警察学院','南京警察学院','云南警官学院','四川警察学院',
    '天津警察学院','天津公安警官职业学院','海南警察学院',
    '北京警察学院','上海公安学院','重庆警察学院','辽宁警察学院',
    '吉林警察学院','黑龙江公安警官职业学院','内蒙古警察职业学院',
    '山西警察学院','江苏警官学院','福建警察学院','山东警察学院',
    '河南警察学院','湖北警官学院','湖南警察学院','江西警察学院',
    '广西警察学院','贵州警察学院','宁夏警官职业学院','青海警官职业学院',
    '新疆警察学院','西藏警官高等专科学校','广东警官学院')
  AND (p.enroll_name LIKE '%侦查学%' OR p.enroll_name LIKE '%治安学%'
       OR p.enroll_name LIKE '%公安管理%' OR p.enroll_name LIKE '%警务指挥与战术%'
       OR p.enroll_name LIKE '%刑事科学技术%' OR p.enroll_name LIKE '%网络安全与执法%'
       OR p.enroll_name LIKE '%交通管理工程%' OR p.enroll_name LIKE '%安全防范工程%'
       OR p.enroll_name LIKE '%公安视听技术%' OR p.enroll_name LIKE '%犯罪学%'
       OR p.enroll_name LIKE '%经济犯罪侦查%' OR p.enroll_name LIKE '%禁毒学%'
       OR p.enroll_name LIKE '%涉外警务%' OR p.enroll_name LIKE '%警犬技术%'
       OR p.enroll_name LIKE '%数据警务技术%' OR p.enroll_name LIKE '%消防指挥%'
       OR p.enroll_name LIKE '%火灾勘查%' OR p.enroll_name LIKE '%抢险救援指挥与技术%'
       OR p.enroll_name LIKE '%核生化消防%' OR p.enroll_name LIKE '%刑事侦查技术%'
       OR p.enroll_name LIKE '%信息网络安全监察%' OR p.enroll_name LIKE '%公安情报学%'
       OR p.enroll_name LIKE '%食品药品环境犯罪侦查技术%')
  AND p.enroll_name NOT LIKE '%法学%'
  AND p.enroll_name NOT LIKE '%海外安全管理%'

UNION ALL

-- 军校有军籍学员：必须显式带「军籍」标记。
-- 海军军医大学无军籍地方生 program_type='普通' 不会命中，这是刻意设计。
-- 2026 起国防科技大学等军校招生单元以 program_type='军籍' 落地（G-20），
-- 官方计划原文不写「军籍」二字，故不能只靠专业名匹配。
SELECT DISTINCT
    p.program_id, p.year, p.enroll_name, s.name AS school_name,
    'military' AS special_type, 'military_active' AS scope,
    -- 军校招生计划按男/女分行发布，两条线各有独立计划数和投档线，
    -- 性别因此是硬门槛，不是「按性别取阈值」那么简单。
    CASE WHEN p.variant_tag IN ('男', '女') THEN p.variant_tag END AS gender_lock,
    -- G-18：岗位集合来自招生计划「体格检查标准」列，是官方声明，不是按专业名猜的。
    COALESCE(ps.post_scopes, '') AS post_scopes
FROM core_program p
JOIN core_school s ON s.school_id = p.school_id
LEFT JOIN program_post_scope ps ON ps.program_id = p.program_id
WHERE (s.authority = '中央军委' OR s.school_type = '军事'
       OR s.name LIKE '%军医大学%' OR s.name LIKE '%工程大学%' OR s.name LIKE '%警察学院%'
       OR s.name LIKE '%舰艇学院%' OR s.name LIKE '%航空大学%'
       OR s.name LIKE '%国防科技大学%' OR s.name LIKE '%武警%'
       OR s.name LIKE '%步兵学院%' OR s.name LIKE '%潜艇学院%'
       OR s.name LIKE '%信息工程大学%' OR s.name LIKE '%兵种大学%'
       OR s.name LIKE '%预警学院%')
  AND (p.enroll_name LIKE '%军籍%' OR p.program_type IN ('定向', '军籍'));

CREATE TABLE cached_special_gate (
    profile_id    TEXT NOT NULL,
    program_id    TEXT NOT NULL,
    scope         TEXT NOT NULL,
    decision      TEXT NOT NULL,             -- block / warn / pass / not_applicable
    rule_id       TEXT,
    reason        TEXT,
    computed_at   TEXT,
    PRIMARY KEY (profile_id, program_id)
);
-- [[G13 END]]

-- ============================================================================
-- [[G14 START]] 就业率与薪资画像（G-09/G-10 补充）
--
-- 口径铁律：
--   1. 就业率口径必须写进 metric_code（毕业去向落实率 / 直接就业率 / 升学率不能混）。
--   2. 全国基准 school_id 用空串 ''，不用 NULL——SQLite UNIQUE 对 NULL 不生效。
--   3. 薪资必须标 source_type：学校官方报告 ≠ 商业薪酬榜，后者不得当成官方数据。
--   4. 缺数据保持 NULL，不填 0。
-- ============================================================================
DROP TABLE IF EXISTS ref_employment_metric;
DROP TABLE IF EXISTS ref_occupation_salary;
DROP TABLE IF EXISTS ref_major_outlook;
DROP TABLE IF EXISTS ref_employment_indicator;

-- 就业指标字典（G-19，2026-12-09）。
--
-- 为什么必须有这张表
-- -----------------
-- 在此之前 `metric_code` 只是一个**字符串**，没有任何地方声明它是什么意思。
-- 后果不是「少几个字段」，而是**口径混淆无人拦**：
--
--   · 校级抽取器把 `毕业去向落实率` 与 `就业率` 合成一条正则，
--     统一记成 `employment_rate`（115 行里 91 行其实是宽口径）；
--   · 专业级抽取器却是分开的（`graduation_rate` / `employment_rate`）；
--   · 两边口径不一致，`v_school_employment.employment_rate` 里同时装着
--     宽窄两种数，院校之间不可比，而宽口径普遍更高 → 系统性低估窄口径院校。
--
-- 两个概念的真实差别：
--   毕业去向落实率 = 就业 + 升学 + 出国 + 灵活就业 + 自主创业 …（宽）
--   就业率         = 签约就业（窄，不含升学出国）
--
-- 所以字典的核心字段不是「中文名」，而是 `comparable_group`：
-- **只有同一组内的指标才可以互相比较、求平均、画同一条趋势线。**
-- 跨组比较必须显式禁止 —— 这是把「口径不能混」这条铁律变成可执行约束。
CREATE TABLE ref_employment_indicator (
    metric_code      TEXT PRIMARY KEY,
    name_cn          TEXT NOT NULL,       -- 中文名（展示用）
    official_term    TEXT,                -- 报告/教育部原文术语
    value_kind       TEXT NOT NULL,       -- rate / money / count
    unit_canonical   TEXT NOT NULL,       -- % / 元/月 / 人
    direction        TEXT NOT NULL,       -- higher_better / lower_better / neutral
    -- ★ 同组才可比。跨组数值不可比、不可平均、不可放同一根坐标轴。
    comparable_group TEXT NOT NULL,
    valid_min        REAL,                -- 合理下界；越界 = 抽取错列，不是「学校差」
    valid_max        REAL,
    definition       TEXT NOT NULL,
    note             TEXT
);

INSERT INTO ref_employment_indicator
 (metric_code, name_cn, official_term, value_kind, unit_canonical, direction,
  comparable_group, valid_min, valid_max, definition, note) VALUES
 ('graduation_rate', '毕业去向落实率', '毕业去向落实率', 'rate', '%', 'higher_better',
  'dest_fulfillment', 50, 100,
  '毕业去向落实人数 / 毕业生总数。含签约就业、升学、出国出境、灵活就业、自主创业、应征入伍等全部去向。',
  '代码名沿用了历史命名（看着像「毕业率」，实际是落实率）。专业级与校级共用此码。'
  || '下界 50 是合理性质疑线：低于此基本可断定抽到了「毕业去向分布」表的错列，而非学校真的这么低。'),
 ('employment_rate', '就业率', '就业率 / 初次就业率 / 总体就业率', 'rate', '%', 'higher_better',
  'employment', 50, 100,
  '签约就业人数 / 毕业生总数。**不含**升学、出国出境 —— 这是与「毕业去向落实率」的唯一区别。',
  '与 graduation_rate 分属不同 comparable_group，数值不可直接比较或平均。'),
 ('direct_employment_rate', '直接就业率', '直接就业率', 'rate', '%', 'higher_better',
  'employment', 0, 100,
  '未升学、未出国、直接进入劳动力市场的毕业生占比。',
  '与 employment_rate 同组（都属窄口径就业），可比较。'),
 ('further_study_rate', '升学率', '升学率 / 深造率 / 境内升学率', 'rate', '%', 'higher_better',
  'further_study', 0, 100,
  '境内升学（含推免、考研）人数 / 毕业生总数。不含出国出境。',
  '出国率单独成码（overseas_study_rate），两者相加才是「继续深造」。'),
 ('further_study_yoy', '升学率同比变化', '较去年提高/下降', 'rate', '%', 'neutral',
  'further_study_yoy', -100, 100,
  '升学率相对上一届的变化量（百分点）。',
  '★ 这是**变化量**不是水平值，绝不能与 further_study_rate 放同一列比较。'),
 ('overseas_study_rate', '出国出境率', '出国出境率 / 境外升学率', 'rate', '%', 'higher_better',
  'overseas', 0, 100,
  '出国出境留学人数 / 毕业生总数。',
  ''),
 ('overseas_study_count', '出国出境人数', '出国出境人数', 'count', '人', 'neutral',
  'count', 0, NULL,
  '出国出境留学的绝对人数。',
  '★ 单位是「人」不是「%」，与 overseas_study_rate 是同一现象的不同量纲。'),
 ('avg_monthly_salary', '平均月收入', '平均月收入 / 月均收入 / 平均月起薪', 'money', '元/月', 'higher_better',
  'salary', 1500, 30000,
  '毕业生转正后月收入的算术平均。',
  '★ 单位统一为「元/月」。历史数据里专业级存成「元」，已在本轮归一。'),
 ('major_relatedness', '专业相关度', '专业相关度 / 工作与专业相关度', 'rate', '%', 'higher_better',
  'relatedness', 0, 100,
  '工作与所学专业相关的毕业生占比。',
  ''),
 ('region_zhejiang_share', '留浙就业占比', '省内就业比例 / 留浙就业比例', 'rate', '%', 'neutral',
  'region', 0, 100,
  '在浙江省内就业的毕业生占已就业毕业生的比例。',
  '★ 分母是「已就业」不是「毕业生总数」，与其它 rate 的分母不同 —— 不能相加减。'),
 ('industry_manufacturing_share', '制造业就业占比', '制造业就业比例', 'rate', '%', 'neutral',
  'industry', 0, 100,
  '进入制造业的毕业生占已就业毕业生的比例。',
  ''),
 ('salary_le_6000_share', '月收入≤6000 占比', '月收入 6000 元及以下占比', 'rate', '%', 'neutral',
  'salary_band', 0, 100,
  '月收入不超过 6000 元的毕业生占比。',
  '★ 四档是同一分布的构成（合计≈100%），direction 必须全组一致为 neutral，否则同一列里混着升/降序，排序方向自相矛盾；「高档更有利」写在 definition 里。'),
 ('salary_6000_8000_share', '月收入6000–8000 占比', '月收入 6000–8000 元占比', 'rate', '%', 'neutral',
  'salary_band', 0, 100,
  '月收入 6000–8000 元的毕业生占比。', ''),
 ('salary_8000_10000_share', '月收入8000–10000 占比', '月收入 8000–10000 元占比', 'rate', '%', 'neutral',
  'salary_band', 0, 100,
  '月收入 8000–10000 元的毕业生占比。', ''),
 ('salary_gt_10000_share', '月收入>10000 占比', '月收入 10000 元以上占比', 'rate', '%', 'neutral',
  'salary_band', 0, 100,
  '月收入超过 10000 元的毕业生占比；占比越高通常越有利（组方向仍须 neutral）。', '');

CREATE TABLE ref_employment_metric (
    metric_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id     TEXT NOT NULL DEFAULT '',       -- '' = 全国/全省基准，非 NULL
    metric_code   TEXT NOT NULL,
    grad_year     INTEGER NOT NULL,
    level_scope   TEXT NOT NULL DEFAULT '全体',   -- 本科生 / 硕士生 / 博士生 / 全体
    value_num     REAL,
    unit          TEXT,
    source_type   TEXT NOT NULL,                  -- official_school / official_edu / media_quote / third_party
    source_title  TEXT,
    source_url    TEXT,
    confidence    TEXT NOT NULL DEFAULT 'medium', -- high / medium / low
    note          TEXT,
    UNIQUE(school_id, metric_code, grad_year, level_scope, source_url)
);

-- 职业级薪酬基准（麦可思等）。专业画像通过 ref_major_outlook 关联。
CREATE TABLE ref_occupation_salary (
    occupation    TEXT PRIMARY KEY,
    salary_month  REAL NOT NULL,
    grad_year     INTEGER NOT NULL,
    source_type   TEXT NOT NULL,
    source_url    TEXT,
    note          TEXT
);

-- 专业 → 主要对口职业。一条 = 一个专业的一种去向。
CREATE TABLE ref_major_outlook (
    major_name    TEXT NOT NULL,
    occupation    TEXT NOT NULL,
    relation      TEXT NOT NULL DEFAULT 'primary', -- primary / secondary
    note          TEXT,
    PRIMARY KEY (major_name, occupation)
);

DROP VIEW IF EXISTS v_school_employment;
CREATE VIEW v_school_employment AS
SELECT s.school_id, s.name AS school_name,
    -- ★ 宽口径（毕业去向落实率）与窄口径（就业率）分列，绝不同列。
    --   两者差 1~3 个百分点，混在一列会让学校之间不可比（G-19）。
    -- ★ 只取可用行：已隔离（[QUARANTINED]）的数据不参与展示，但仍在表里待回采。
    --   2026-12-18 修：真源此前是**陈旧版**（无隔离过滤、无 metric_quarantined），
    --   而活库用的是 etl/rebuild_employment_view.py 里的新版 —— 活库比真源新。
    --   后果已实测：跑 G14 段（employment_import.py --apply）会用陈旧定义
    --   DROP + 重建视图 → 隔离过滤消失、metric_quarantined 列消失，
    --   `metric_count>0` 的院校从 92 掉到 0（隔离行 127 条全被算进「有数据」，
    --   而展示字段全是 NULL → 前端显示「有 N 条」却一片空白）。
    (SELECT e.value_num FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND e.metric_code='graduation_rate' AND coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'
      ORDER BY e.grad_year DESC, (e.level_scope='本科生') DESC,
               CASE e.confidence WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END DESC
      LIMIT 1) AS graduation_rate,
    (SELECT e.value_num FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND e.metric_code='employment_rate' AND coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'
      ORDER BY e.grad_year DESC, (e.level_scope='本科生') DESC,
               CASE e.confidence WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END DESC
      LIMIT 1) AS employment_rate,
    (SELECT e.value_num FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND e.metric_code='direct_employment_rate' AND coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'
      ORDER BY e.grad_year DESC, (e.level_scope='本科生') DESC LIMIT 1) AS direct_employment_rate,
    (SELECT e.value_num FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND e.metric_code='further_study_rate' AND coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'
      ORDER BY e.grad_year DESC, (e.level_scope='本科生') DESC LIMIT 1) AS further_study_rate,
    (SELECT e.value_num FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND e.metric_code='overseas_study_rate' AND coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'
      ORDER BY e.grad_year DESC, (e.level_scope='本科生') DESC LIMIT 1) AS overseas_study_rate,
    (SELECT e.grad_year FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'
      ORDER BY e.grad_year DESC LIMIT 1) AS latest_grad_year,
    (SELECT COUNT(*) FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%') AS metric_count,
    -- 隔离行数：>0 表示该校有数据但来源待回采，前端应显示「待核验」而非「无数据」。
    (SELECT COUNT(*) FROM ref_employment_metric e
      WHERE e.school_id=s.school_id
        AND coalesce(e.note,'') LIKE '%[QUARANTINED]%') AS metric_quarantined
FROM core_school s;

DROP VIEW IF EXISTS v_major_outlook;
CREATE VIEW v_major_outlook AS
SELECT o.major_name, o.relation, o.note,
       s.occupation, s.salary_month, s.grad_year, s.source_type, s.source_url
FROM ref_major_outlook o
JOIN ref_occupation_salary s ON s.occupation=o.occupation;
-- [[G14 END]]

-- ============================================================================
-- [[G16 START]] 公安院校提前批分市招生计划
--
-- 附件1是图片表格，人工逐格转录后落库；每行 男+女 合计必须等于该专业总计，
-- 否则说明读图错位。本表只存分市配额，招生单元本体仍在 core_program。
-- ============================================================================
DROP TABLE IF EXISTS police_plan_quota;
CREATE TABLE police_plan_quota (
    year        INTEGER NOT NULL,
    school_id   TEXT NOT NULL,
    major_name  TEXT NOT NULL,             -- 与 core_program.enroll_name 一致
    city        TEXT NOT NULL,             -- 杭州…丽水；'全省' 表示统招不分市
    gender      TEXT NOT NULL,             -- 男 / 女
    plan_count  INTEGER NOT NULL,
    PRIMARY KEY (year, school_id, major_name, city, gender)
);

DROP VIEW IF EXISTS v_police_plan;
CREATE VIEW v_police_plan AS
SELECT p.year, p.program_id, p.enroll_name, p.base_name, p.direction, p.plan_total,
       (SELECT SUM(q.plan_count) FROM police_plan_quota q
         WHERE q.year=p.year AND q.school_id=p.school_id
           AND q.major_name=p.enroll_name AND q.gender='男') AS male_quota,
       (SELECT SUM(q.plan_count) FROM police_plan_quota q
         WHERE q.year=p.year AND q.school_id=p.school_id
           AND q.major_name=p.enroll_name AND q.gender='女') AS female_quota,
       (SELECT COUNT(*) FROM police_plan_quota q
         WHERE q.year=p.year AND q.school_id=p.school_id
           AND q.major_name=p.enroll_name) AS city_rows
FROM core_program p
JOIN core_school s ON s.school_id=p.school_id
WHERE s.name='浙江警察学院';

-- [[G16B START]] 院校层级计划（与分市配额分开建表，避免互相 DROP）
-- 军校官方只公布到校，不公布到专业；部属公安院校多数也只拿到总量。
-- 这张表只做总量核对与缺口跟踪，绝不据此伪造 core_program 专业单元。
DROP TABLE IF EXISTS special_school_plan;
CREATE TABLE special_school_plan (
    year         INTEGER NOT NULL,
    school_name  TEXT NOT NULL,
    school_id    TEXT,                      -- NULL = 主数据尚未收录（军校普遍如此）
    special_type TEXT NOT NULL,             -- police / military
    plan_total   INTEGER NOT NULL,
    male         INTEGER,
    female       INTEGER,
    source_type  TEXT NOT NULL,
    source_url   TEXT,
    confidence   TEXT NOT NULL DEFAULT 'medium',
    note         TEXT,
    PRIMARY KEY (year, school_name, special_type)
);

DROP VIEW IF EXISTS v_special_school_plan;
CREATE VIEW v_special_school_plan AS
SELECT p.*, s.school_id AS matched_school_id, s.name AS matched_name
FROM special_school_plan p
LEFT JOIN core_school s ON s.name = p.school_name;
-- [[G16B END]]
-- [[G16 END]]

-- ============================================================================
-- [[G20 START]] 军校专业级招生计划 + 提前批录取模式（G-20）
--
-- 背景：军校专业级计划只在《2026年普通高校招生计划》（纸质/内部导出）中公布，
--       公开渠道仅国防科技大学招生网按省发布图片。故本块分三层：
--         1. military_plan_major —— 专业级计划（当前仅国防科技大学 39 行）
--         2. ref_special_school_score —— 院校层级 2025 录取分（18 校全）
--         3. ref_admission_mode —— 提前批是传统志愿，不是专业平行志愿
--
-- 铁律：
--   1. 不得用院校总量反推专业计划。总量与专业级是两条独立证据链。
--   2. 提前批投档比例 120%，与平行志愿 1:1「投档即录取」完全不同，
--      任何用平行志愿逻辑做的「冲稳保」推算都不得套到提前批上。
--   3. 岗位合格标准（电子对抗/通信导航/装甲/舰艇…）未入库时只能 warn，
--      不得默认「通用标准合格」= 全部通过。
-- ============================================================================
DROP TABLE IF EXISTS military_plan_major;
CREATE TABLE military_plan_major (
    plan_id      TEXT PRIMARY KEY,           -- 由 year|school_id|专业|性别|目标|体检标准 派生
    year         INTEGER NOT NULL,
    school_id    TEXT NOT NULL,
    school_name  TEXT NOT NULL,
    major_name   TEXT NOT NULL,              -- 官方招生专业名（含方向）
    base_name    TEXT,                       -- 剥离方向后的规范专业名
    target       TEXT,                       -- 培养目标 / 岗位指向（军官任职方向）
    gender       TEXT NOT NULL,              -- 男 / 女
    subject_req  TEXT,                       -- 选考科目要求原文
    physical_std TEXT,                       -- 体格检查标准分类
    plan_count   INTEGER NOT NULL,
    source_url   TEXT,
    confidence   TEXT NOT NULL DEFAULT 'high',
    note         TEXT
);
CREATE INDEX idx_mpm_school ON military_plan_major(year, school_id);

DROP VIEW IF EXISTS v_military_plan;
CREATE VIEW v_military_plan AS
SELECT m.*,
       (SELECT SUM(x.plan_count) FROM military_plan_major x
         WHERE x.year = m.year AND x.school_id = m.school_id) AS school_plan_total,
       (SELECT p.plan_total FROM special_school_plan p
         WHERE p.year = m.year AND p.school_name = m.school_name
           AND p.special_type = 'military') AS school_plan_official,
       CASE WHEN m.physical_std = '通用标准合格' THEN 'general'
            ELSE 'post_specific' END AS physical_scope
FROM military_plan_major m;

-- 院校层级往年录取分：军校官方指南逐校公布，是「冲稳保」唯一可用的分档依据
DROP TABLE IF EXISTS ref_special_school_score;
CREATE TABLE ref_special_school_score (
    score_year   INTEGER NOT NULL,
    school_name  TEXT NOT NULL,
    special_type TEXT NOT NULL,              -- military / police
    min_score    INTEGER,
    avg_score    INTEGER,
    source_url   TEXT,
    confidence   TEXT NOT NULL DEFAULT 'high',
    note         TEXT,
    PRIMARY KEY (score_year, school_name, special_type)
);

-- 提前批 vs 平行志愿：两套录取引擎，必须在数据层显式区分，禁止代码里靠 if 硬编码
DROP TABLE IF EXISTS ref_admission_mode;
CREATE TABLE ref_admission_mode (
    batch       TEXT PRIMARY KEY,
    mode        TEXT NOT NULL,               -- parallel / traditional
    school_vol  INTEGER,                     -- 院校志愿数
    major_vol   INTEGER,                     -- 每校专业志愿数
    ratio       REAL,                        -- 投档比例
    adjust      TEXT,                        -- 调剂规则
    note        TEXT,
    source      TEXT
);
-- [[G20 END]]

-- [[G17 START]] 公务员录用体检标准（参考层，不作招生硬约束）
--
-- 口径铁律（2026-12-05）：
--   公务员录用体检标准 ≠ 高校招生体检标准。2026 浙江公安招生通知要求「参照执行」，
--   但人发〔2001〕74号不能当招生依据；浙江通知列明的数值（P-ZJ-* 规则）优先。
--   因此本表所有规则 severity 恒为 warn，只用于提示「需线下体检结论确认」，
--   绝不参与招生硬拦截，也不与 G-11b（教学〔2003〕3号）或 G-13 准入表混用。
--   逐条保留原文，供展示与人工复核。
CREATE TABLE IF NOT EXISTS ref_civil_servant_rule (
    rule_id       TEXT PRIMARY KEY,
    standard      TEXT NOT NULL,     -- general / special
    part          TEXT,              -- 通用标准 / 第一部分 人民警察职位 / 第二部分 其他职位
    article       TEXT NOT NULL,     -- 第一条 ...
    condition_key TEXT NOT NULL,
    condition_cn  TEXT,
    operator      TEXT,              -- false / min / max / range / note
    value_num     REAL,
    value_num2    REAL,
    applies_to    TEXT,              -- 适用职位类别（原文摘句）
    rule_text     TEXT NOT NULL,     -- 条款原文
    severity      TEXT NOT NULL DEFAULT 'warn',
    source        TEXT NOT NULL,
    source_url    TEXT NOT NULL,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS idx_civil_std ON ref_civil_servant_rule(standard, article);
-- [[G17 END]]

-- [[G06 START]] 提前批投档线台账
-- 浙江提前批是 5 院校 × 6 专业的传统志愿，不占 80 个专业平行志愿位，
-- 因此不进 core_program / v_program_risk。这里按投档线册原样保存：
--   · program_id 可空 —— 没有提前批招生单元时不做模糊挂接，宁缺勿错
--   · resolve_status=unresolved 的行就是 G-06 的未挂接缺口
--   · 已在 admit_record 里正确挂接的（公费师范生/定向培养）标记为 resolved
CREATE TABLE IF NOT EXISTS pre_batch_line (
    line_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    year           INTEGER NOT NULL,
    school_code    TEXT NOT NULL,
    school_name    TEXT NOT NULL,
    school_place   TEXT,
    major_name     TEXT NOT NULL,
    subject_raw    TEXT,
    duration       INTEGER,
    admit_count    INTEGER,
    avg_score      INTEGER,
    min_score      INTEGER,
    min_rank       INTEGER,
    min_score_s2   INTEGER,
    min_rank_s2    INTEGER,
    page           INTEGER,
    school_id      TEXT REFERENCES core_school(school_id),
    program_id     TEXT REFERENCES core_program(program_id),
    resolve_status TEXT NOT NULL DEFAULT 'unresolved'
                   CHECK (resolve_status IN ('unresolved','resolved','out_of_scope')),
    source         TEXT NOT NULL DEFAULT 'official_pdf',
    created_at     TEXT DEFAULT (datetime('now')),
    UNIQUE(year, school_code, major_name)
);
CREATE INDEX IF NOT EXISTS idx_prebatch_school ON pre_batch_line(school_id, year);
CREATE INDEX IF NOT EXISTS idx_prebatch_status ON pre_batch_line(resolve_status, year);

-- G-06 无账号计划层（2026-12-09）：考试院三位一体专题只汇章程，不汇全省计划表。
-- 本块存「从各校官方章程/招生网逐校抓到」的专业级计划，绝不由投档线反推。
-- 与 G15 的 school_plan_item 分开：G15 是普通批补充源；这里明确是提前批/三位一体，
-- 且每条都带 topic_url / charter_url / sha256，可回溯到考试院专题的官方链接。
CREATE TABLE IF NOT EXISTS g06_plan_source (
    source_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    year         INTEGER NOT NULL,
    school_name  TEXT NOT NULL,
    school_id    TEXT,
    charter_url  TEXT NOT NULL,
    topic_url    TEXT NOT NULL,
    plan_type    TEXT NOT NULL DEFAULT '三位一体',
    local_path   TEXT,
    sha256       TEXT,
    header       TEXT,
    item_count   INTEGER DEFAULT 0,
    parse_status TEXT NOT NULL DEFAULT 'ok',  -- ok/no_plan_table/fetch_failed
    fetched_at   TEXT,
    UNIQUE(year, charter_url)
);
CREATE TABLE IF NOT EXISTS g06_plan_item (
    item_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id    INTEGER NOT NULL REFERENCES g06_plan_source(source_id) ON DELETE CASCADE,
    year         INTEGER NOT NULL,
    school_id    TEXT,
    school_name  TEXT NOT NULL,
    batch        TEXT NOT NULL DEFAULT '提前批',
    plan_type    TEXT NOT NULL,
    category     TEXT,
    major_name   TEXT NOT NULL,
    plan_count   INTEGER NOT NULL CHECK (plan_count > 0),
    duration     INTEGER,
    tuition      INTEGER,
    subject_req  TEXT,
    remark       TEXT,
    raw_snippet  TEXT,
    UNIQUE(source_id, major_name, category, plan_type)
);
CREATE INDEX IF NOT EXISTS idx_g06_plan_school ON g06_plan_item(school_id, year);
DROP VIEW IF EXISTS v_g06_plan;
CREATE VIEW v_g06_plan AS
SELECT i.year, i.school_id, i.school_name, i.batch, i.plan_type, i.category,
       i.major_name, i.plan_count, i.duration, i.tuition, i.subject_req,
       i.remark, s.charter_url, s.topic_url, s.sha256
FROM g06_plan_item i
JOIN g06_plan_source s ON s.source_id=i.source_id;

-- 高水平大学常只公布总量/专业组，不在简章里给分专业计划数。
-- 这类信息落校级表，不得伪造专业级行；plan_total 允许 NULL，但必须标 parse_status。
CREATE TABLE IF NOT EXISTS g06_school_plan (
    row_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    year         INTEGER NOT NULL,
    school_name  TEXT NOT NULL,
    school_id    TEXT,
    plan_type    TEXT NOT NULL,
    plan_total   INTEGER,
    group_detail TEXT,
    rule_text    TEXT,
    source_url   TEXT NOT NULL,
    topic_url    TEXT NOT NULL,
    local_path   TEXT,
    sha256       TEXT,
    parse_status TEXT NOT NULL DEFAULT 'ok',
    fetched_at   TEXT,
    UNIQUE(year, school_name, plan_type, source_url)
);
DROP VIEW IF EXISTS v_g06_school_plan;
CREATE VIEW v_g06_school_plan AS
SELECT year, school_id, school_name, plan_type, plan_total, group_detail,
       rule_text, source_url, topic_url, sha256, parse_status
FROM g06_school_plan;
-- [[G06 END]]

-- ============================================================================
--  PostgreSQL 迁移要点
--   1. core_* → schema core；admit_* → schema admit；ref_* → schema ref；ops_* → schema ops
--   2. TEXT → VARCHAR(n)，REAL → NUMERIC(6,2)
--   3. admit_record 按 RANGE(year) 分区，每年一个分区
--   4. 时间戳 TEXT → TIMESTAMPTZ，默认 now()
--   5. qc_quarantine.payload TEXT → JSONB
--   6. v_school_trend 的 GROUP_CONCAT → STRING_AGG(... , '|' ORDER BY year)
--   7. 索引 idx_school_name 建议改 GIN(pg_trgm) 以支持模糊搜索
-- ============================================================================

-- [[G10 START]] G-10 专业级就业与画像指标（高校毕业生就业质量年度报告）
--
-- 口径铁律：
--   1. 一条 = 一个「学校 × 专业 × 指标 × 层次」的一次原始观测。
--      同一组合可能有多条（不同学院/中外合作项目/不同报告年份），
--      由 v_major_employment 按毕业人数加权聚合，绝不在原始层覆盖。
--   2. 指标口径写进 metric_code：毕业去向落实率 / 就业率 / 深造率 /
--      专业相关度 / 月收入不可混用（对齐 G-14 院校级口径）。
--   3. major_id 允许为空：报告里的专业名可能是研究生学位点，或该校
--      该专业在浙江普通类未招生，强行挂接只会造出错误画像。
--   4. 保留 source_line / source_caption 原文片段，任何数值可回溯核对。
--   5. 层次用 level_scope：本科生 / 专科生 / 研究生 / 全体。
-- ============================================================================
DROP TABLE IF EXISTS ref_major_employment;
DROP TABLE IF EXISTS ref_major_target;

CREATE TABLE ref_major_employment (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id      TEXT NOT NULL,
    major_id       TEXT,                    -- 可空：学位点/未招生专业
    major_name     TEXT NOT NULL,           -- 报告原文专业名
    metric_code    TEXT NOT NULL,
    value_num      REAL NOT NULL,
    unit           TEXT,                    -- % / 元
    level_scope    TEXT NOT NULL DEFAULT '全体',
    grad_count     INTEGER,                 -- 毕业生人数（加权聚合用）
    employed_count INTEGER,                 -- 就业/落实人数
    college        TEXT,
    grad_year      INTEGER,
    source_type    TEXT NOT NULL,           -- official_school / official_edu / media_quote / third_party
    source_title   TEXT,
    source_url     TEXT,
    source_caption TEXT,
    source_line    TEXT,
    confidence     TEXT NOT NULL DEFAULT 'medium',
    note           TEXT,
    UNIQUE(school_id, major_name, metric_code, level_scope, grad_year, value_num, source_url)
);

CREATE TABLE ref_major_target (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id      TEXT NOT NULL,
    major_id       TEXT,
    major_name     TEXT NOT NULL,
    target_type    TEXT NOT NULL,           -- industry / occupation
    target_value   TEXT NOT NULL,
    level_scope    TEXT NOT NULL DEFAULT '全体',
    college        TEXT,
    grad_year      INTEGER,
    source_type    TEXT NOT NULL,
    source_title   TEXT,
    source_url     TEXT,
    source_caption TEXT,
    source_line    TEXT,
    confidence     TEXT NOT NULL DEFAULT 'medium',
    note           TEXT,
    UNIQUE(school_id, major_name, target_type, target_value, grad_year, source_url)
);

CREATE INDEX idx_major_emp_major ON ref_major_employment(major_id);
CREATE INDEX idx_major_emp_school ON ref_major_employment(school_id, metric_code);
CREATE INDEX idx_major_tgt_major ON ref_major_target(major_id);

-- 一（学校 × 专业 × 指标 × 层次）一行：
-- 先取该校该专业该指标的最新届次，再按毕业人数加权聚合；
-- 无毕业人数时退化为算术平均。has_conflict 标记子单元口径不一致。
--
-- ★ live 只含「仍在用」的原始观测：`[SUPERSEDED]`（同表冗余 / 已被官方原件
--   覆盖）与 `[QUARANTINED]`（权威性不足待回采）都不得参与聚合。
--   否则被覆盖的旧行会把 MIN(confidence) 拉到 low —— 明明已有校方原件，
--   画像却显示「低可信」；值也会被旧行稀释。展示口径必须与
--   webapp/service.py 的 program_detail() 完全一致。
DROP VIEW IF EXISTS v_major_employment;
CREATE VIEW v_major_employment AS
WITH live AS (
    SELECT * FROM ref_major_employment
    WHERE coalesce(note, '') NOT LIKE '%[QUARANTINED]%'
      AND coalesce(note, '') NOT LIKE '%[SUPERSEDED]%'
),
latest AS (
    SELECT school_id, major_id, major_name, metric_code, level_scope, unit,
           MAX(grad_year) AS grad_year
    FROM live
    GROUP BY school_id, major_id, major_name, metric_code, level_scope, unit
),
cur AS (
    SELECT e.* FROM live e
    JOIN latest l
      ON e.school_id = l.school_id
     AND e.major_id IS l.major_id
     AND e.major_name = l.major_name
     AND e.metric_code = l.metric_code
     AND e.level_scope = l.level_scope
     AND e.grad_year = l.grad_year
)
SELECT c.school_id, c.major_id, c.major_name, c.metric_code, c.level_scope,
       c.unit,
       COUNT(*) AS obs_count,
       SUM(c.grad_count) AS total_grad_count,
       CASE WHEN SUM(c.grad_count) > 0 THEN
               SUM(c.value_num * c.grad_count) / SUM(c.grad_count)
           ELSE AVG(c.value_num) END AS value_num,
       MIN(c.value_num) AS value_min,
       MAX(c.value_num) AS value_max,
       MAX(c.grad_year) AS grad_year,
       MIN(c.confidence) AS confidence,
       ((MAX(c.value_num) - MIN(c.value_num)) > 0.5) AS has_conflict,
       s.name AS school_name
FROM cur c
LEFT JOIN core_school s ON s.school_id = c.school_id
GROUP BY c.school_id, c.major_id, c.major_name, c.metric_code,
         c.level_scope, c.unit;

-- 一（学校 × 专业 × 去向类型）一行，去向值用「；」连接去重。
DROP VIEW IF EXISTS v_major_target;
CREATE VIEW v_major_target AS
SELECT t.school_id, t.major_id, t.major_name, t.target_type,
       GROUP_CONCAT(DISTINCT t.target_value) AS targets,
       COUNT(DISTINCT t.target_value) AS target_count,
       MAX(t.grad_year) AS grad_year,
       s.name AS school_name
FROM ref_major_target t
LEFT JOIN core_school s ON s.school_id = t.school_id
GROUP BY t.school_id, t.major_id, t.major_name, t.target_type;

-- 专业画像总览：一（学校 × 专业）一行，含主要职业/行业与全部专业级指标。
-- 键来自「数值指标」与「去向」的并集：只出版本去向表的学校也要能查到。
DROP VIEW IF EXISTS v_major_profile;
CREATE VIEW v_major_profile AS
WITH keys AS (
    SELECT school_id, major_id, major_name, level_scope FROM v_major_employment
    UNION
    SELECT school_id, major_id, major_name, level_scope FROM ref_major_target
)
SELECT k.school_id, s.name AS school_name, k.major_id, k.major_name, k.level_scope,
       GROUP_CONCAT(DISTINCT CASE WHEN t.target_type = 'occupation'
                                  THEN t.target_value END) AS occupations,
       GROUP_CONCAT(DISTINCT CASE WHEN t.target_type = 'industry'
                                  THEN t.target_value END) AS industries,
       MAX(CASE WHEN e.metric_code = 'graduation_rate'
                THEN e.value_num END) AS graduation_rate,
       MAX(CASE WHEN e.metric_code = 'employment_rate'
                THEN e.value_num END) AS employment_rate,
       MAX(CASE WHEN e.metric_code = 'further_study_rate'
                THEN e.value_num END) AS further_study_rate,
       MAX(CASE WHEN e.metric_code = 'major_relatedness'
                THEN e.value_num END) AS major_relatedness,
       MAX(CASE WHEN e.metric_code = 'avg_monthly_salary'
                THEN e.value_num END) AS avg_monthly_salary,
       MAX(COALESCE(e.grad_year, t.grad_year)) AS grad_year
FROM keys k
LEFT JOIN core_school s ON s.school_id = k.school_id
LEFT JOIN v_major_employment e
       ON e.school_id = k.school_id
      AND e.major_name = k.major_name
      AND e.level_scope = k.level_scope
LEFT JOIN ref_major_target t
       ON t.school_id = k.school_id
      AND t.major_name = k.major_name
      AND t.level_scope = k.level_scope
GROUP BY k.school_id, k.major_id, k.major_name, k.level_scope;

-- 招生单元视角：把专业级指标挂到当年招生专业上（专业名可匹配时）。
-- ★ 与 v_major_employment 同口径：已覆盖/已隔离的原始行不得出现在这里，
--   否则同一招生专业会同时挂着「旧第三方转载值」和「新校方原件值」。
DROP VIEW IF EXISTS v_program_employment;
CREATE VIEW v_program_employment AS
SELECT p.program_id, p.year, p.school_id, s.name AS school_name,
       p.major_id, p.enroll_name, p.base_name,
       e.metric_code, e.value_num, e.unit, e.level_scope,
       e.grad_count, e.employed_count, e.grad_year, e.source_url
FROM core_program p
JOIN core_school s ON s.school_id = p.school_id
JOIN ref_major_employment e
  ON e.school_id = p.school_id
 AND e.major_id = p.major_id
 AND e.level_scope IN ('全体', '本科生', '专科生')
WHERE p.year = (SELECT MAX(year) FROM core_program WHERE school_id = p.school_id)
  AND coalesce(e.note, '') NOT LIKE '%[QUARANTINED]%'
  AND coalesce(e.note, '') NOT LIKE '%[SUPERSEDED]%';
-- [[G10 END]]

-- [[G23 START]] G-23 志愿填报引擎（普通类专业平行志愿 · 80 槽位）
-- 规则前提（不可违背）：
--   * 1 校 1 专业 = 1 个招生单元 = 1 个志愿，普通类共 80 个志愿槽位。
--   * 1:1 投档、投档即录取；真实退档只有不服从调剂 / 单科不达标 / 体检不合格三类。
--   * 分一段 / 二段分段投档，两段各自独立的 80 个志愿。
--   * 提前批是传统志愿（5 院校 × 6 专业、120% 投档），本块完全不覆盖。

-- 考生档案
CREATE TABLE IF NOT EXISTS vol_candidate_profile (
    profile_id     TEXT PRIMARY KEY,
    year           INTEGER NOT NULL,
    segment        TEXT NOT NULL DEFAULT '一段',
    score          REAL,
    rank_c         INTEGER,
    subjects       TEXT NOT NULL DEFAULT '',
    subject_mask   INTEGER NOT NULL DEFAULT 0,
    combo_index    INTEGER,
    conditions     TEXT NOT NULL DEFAULT '[]',
    prefer_majors  TEXT NOT NULL DEFAULT '',
    avoid_majors   TEXT NOT NULL DEFAULT '',
    prefer_schools TEXT NOT NULL DEFAULT '',
    avoid_schools  TEXT NOT NULL DEFAULT '',
    -- 报考的办学层次（逗号分隔：本科 / 高职（专科） / 本科预科）。
    -- ★ 必须落库，否则**方案不可复现**：Profile.from_row 会读这一列，
    --   缺列时退化成默认「本科」，重跑出来的方案与原来不是同一个。
    --   二段尤其致命 —— 二段 6,696 个单元里 6,154 个是专科（91.9%），
    --   按本科筛只剩 542 个，且本科在二段的最高投档位次只到 206,636，
    --   位次 20 万的考生按本科筛**客观上不可能有保档**。
    levels         TEXT NOT NULL DEFAULT '本科',
    note           TEXT,
    created_at     TEXT NOT NULL,
    -- 体检条件指纹（规范化）。
    -- 存下来而不是每次现算，是因为判定缓存 cached_physical_gate 是按
    -- profile_id 分区的：输出视图要按**同一口径**关联缓存，
    -- 否则体检结论挂不上（实测 7 个方案里 6 个体检列全空）。
    -- 口径见 etl/physical_fingerprint.py，两侧必须共用同一实现。
    physical_profile_id TEXT
);

-- 录取位次预测（按目标年 + **批次** + 血缘预计算一次，供所有考生复用）
--
-- ★ 为什么必须有 batch 维度（G-23a 修正）
--   一段与二段是**两次独立的投档**，同一个招生单元在两段的投档位次量级完全不同：
--   2026 一段 min_rank 落在 [15, 184,813]，二段落在 [29,161, 292,551]，
--   97% 的二段单元位次高于一段线位次（184,816）。若预测表只有
--   (target_year, lineage_key)，二段单元会继承**一段历史**算出来的预测：
--   实测二段方案（考生位次 20 万）里 80 个槽位全部拿到 11–12 万的预测，
--   于是 26 个槽位判成「冲、概率 0.6%」，保档只剩 1 个槽位。
--   同理 `v_vol_candidate` 只按 year+lineage 关联，二段考生会看到一段单元。
--   批次不是「附加标签」，它是预测的分母口径。
CREATE TABLE IF NOT EXISTS vol_rank_forecast (
    target_year      INTEGER NOT NULL,
    batch            TEXT    NOT NULL,        -- 一段 / 二段（两段各自独立预测）
    lineage_key      TEXT NOT NULL,
    ref_year         INTEGER NOT NULL,
    pred_rank        REAL NOT NULL,
    band_lo          REAL NOT NULL,
    band_hi          REAL NOT NULL,
    hist_years       INTEGER NOT NULL,
    volatility       REAL NOT NULL,
    volatility_source TEXT NOT NULL,
    method           TEXT NOT NULL,
    computed_at      TEXT NOT NULL,
    PRIMARY KEY (target_year, batch, lineage_key)
);

-- 志愿方案头
CREATE TABLE IF NOT EXISTS vol_plan (
    plan_id      TEXT PRIMARY KEY,
    profile_id   TEXT NOT NULL,
    target_year  INTEGER NOT NULL,
    segment      TEXT NOT NULL,
    pool_year    INTEGER NOT NULL,
    ref_year     INTEGER NOT NULL,
    slots        INTEGER NOT NULL,
    rule_json    TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
);

-- 80 个志愿槽位
CREATE TABLE IF NOT EXISTS vol_plan_slot (
    plan_id        TEXT NOT NULL,
    slot_no        INTEGER NOT NULL,
    tier           TEXT NOT NULL,
    program_id     TEXT NOT NULL,
    school_id      TEXT NOT NULL,
    school_name    TEXT NOT NULL,
    enroll_name    TEXT NOT NULL,
    enroll_level   TEXT,
    plan_count     INTEGER,
    tuition        REAL,
    predicted_rank REAL NOT NULL,
    band_lo        REAL NOT NULL,
    band_hi        REAL NOT NULL,
    admit_prob     REAL,
    rank_gap       REAL,
    hist_years     INTEGER,
    risk_flags     TEXT NOT NULL DEFAULT '',
    note           TEXT,
    -- ★ 档位边界（2026-12-23）：保/稳分界、稳/冲分界。
    --   与 band_lo/band_hi（**预测波动带** = 真实投档线可能落在哪）
    --   不是一回事：档位边界是**录取信心区间**（我能不能录），
    --   按历史预测误差分布校准得到，见 etl/tier_calibration.py。
    --   NULL = 该槽位生成时尚未引入校准口径（旧快照）。
    tier_lo        REAL,
    tier_hi        REAL,
    PRIMARY KEY (plan_id, slot_no)
);

-- ★ 档位校准工件（2026-12-23）
--   把「预测误差分布」这份**唯一的真相来源**落库，供生产运行时零成本读取。
--   一行 = 一个 (目标年, 批次)：
--     q_safe / q_steady   两条档位边界系数（保/稳分界、稳/冲分界）
--     n_errors            误差样本数（目标年之前的历史年份滚动回测）
--     error_grid          误差分布分位数网格 JSON [[q, value], ...]
--   档位与「相对把握度」都从这一行推导，二者因此自洽：
--     保 → 把握度 ≥ 95%   稳 → 75%–95%   冲 → < 75%
--   ★ 无泄漏：算给目标年 Y 用时，样本只取 Y **之前**年份的预测误差。
CREATE TABLE IF NOT EXISTS vol_tier_calibration (
    target_year  INTEGER NOT NULL,
    batch        TEXT    NOT NULL,
    q_safe       REAL    NOT NULL,
    q_steady     REAL    NOT NULL,
    n_errors     INTEGER NOT NULL,
    error_grid   TEXT    NOT NULL,
    computed_at  TEXT    NOT NULL,
    PRIMARY KEY (target_year, batch)
);

CREATE INDEX IF NOT EXISTS idx_vol_slot_plan   ON vol_plan_slot(plan_id, slot_no);
CREATE INDEX IF NOT EXISTS idx_vol_slot_prog   ON vol_plan_slot(program_id);
CREATE INDEX IF NOT EXISTS idx_vol_forecast_lk ON vol_rank_forecast(lineage_key);
CREATE INDEX IF NOT EXISTS idx_vol_forecast_batch ON vol_rank_forecast(target_year, batch);

-- 全年份真实投档线。
-- 与 v_program_risk 的差别：**不要求 avg_score**。2021/2022/2026 的平均分整年缺失
-- （官方源如此，G-03b），用 avg_score 过滤会把 2026 的全部 24,823 个招生单元
-- 以及 2021/2022 一起挡在门外，引擎就没有候选池了。
-- 也不按「min_rank > 750」过滤：那只是解析源文本时判断数字落哪一列的判据，
-- 不是数据不变式（人大 PPE 2025 的 min_score=687 / min_rank=746 是正确数据）。
CREATE VIEW IF NOT EXISTS v_program_line AS
SELECT p.year                AS year,
       p.program_id          AS program_id,
       p.school_id           AS school_id,
       s.name                AS school_name,
       p.enroll_name         AS enroll_name,
       p.enroll_level        AS enroll_level,
       p.program_type        AS program_type,
       p.duration            AS duration,
       p.tuition             AS tuition,
       p.campus              AS campus,
       p.plan_total          AS plan_total,
       p.subject_req_id      AS subject_req_id,
       p.lineage_key         AS lineage_key,
       p.variant_tag         AS variant_tag,
       r.batch               AS batch,
       r.min_score           AS min_score,
       r.min_rank            AS min_rank,
       r.avg_score           AS avg_score,
       r.plan_count          AS plan_count,
       r.admit_count         AS admit_count
FROM core_program p
JOIN core_school  s ON s.school_id  = p.school_id
JOIN admit_record r ON r.program_id = p.program_id
WHERE r.batch IN ('一段', '二段')
  AND r.min_score IS NOT NULL
  AND r.min_rank  IS NOT NULL
  AND r.min_rank  >= 1
  AND r.record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder);

-- 全年份招生单元 × 风险门（章程 + 选考 + 军警）。
-- 体检判定不进视图：profile_id 是运行期参数，由引擎按考生档案动态关联。
CREATE VIEW IF NOT EXISTS v_program_gate_all AS
SELECT v.*,
       g.year        AS charter_year,
       g.match_type  AS charter_match,
       g.subject_min,
       g.subject_min_text,
       -- ★ 单科门槛（2026-12-08 新增）：与语种/性别同构 ——
       --   **专业级优先**，校级兜底。
       --   校级 `subject_min` 只含 scope='all' 的条款（视图侧已过滤），
       --   专业级在 `ps.program_subject_min`。
       --   同一个单元两级都有时，两条都要保留（专业级更严则更严生效，
       --   校级更严也不能被专业级豁免）—— 合并逻辑在 volunteer_pool，
       --   这里两个字段都输出，不在 SQL 里取舍。
       ps.program_subject_min,
       ps.program_subject_text,
       -- ★ 语种限制：**专业级优先**，校级兜底。
       --   同一个单元可能同时命中校级 free（「其它专业不限语种」）和
       --   专业级 restrict（「英语专业只招英语考生」）。
       --   两者的关系是**包含**，不是矛盾 —— 校级 free 不能取消专业级 restrict，
       --   否则「英语专业只招英语考生，其它专业不限」会被判成全校不限语种，
       --   英语专业照样能报 —— 漏报，且方向与「误杀」相反但同样有害。
       --
       --   同时保留**原始的专业级字段**（program_language_limit），
       --   因为闸门层需要区分「这个限制是专业级来的还是校级来的」：
       --   校级 free 只能豁免**校级**限制，不能豁免专业级限制。
       COALESCE(ps.program_language_limit, g.language_limit) AS language_limit,
       ps.program_language_limit,
       g.language_free,
       -- ★ 性别限制：**专业级优先**，校级兜底。
       COALESCE(ps.program_gender_lock, g.gender_limit) AS gender_limit,
       ps.program_gender_lock,
       g.gender_free,
       ps.program_scope_text,
       g.physical_limit,
       g.physical_ref,
       g.physical_advice,
       g.physical_free,
       -- ★ 校级学费有两个口径，绝不能混：
       --   school_tuition      = 章程原文串（GROUP_CONCAT），**只作展示**；
       --                          里面混着奖助/住宿/暖气费（实测 186 校年与清洗值不一致）。
       --   school_tuition_lo/hi = school_fee_range 清洗后校级区间，**闸门只读这两个**。
       g.tuition      AS school_tuition,
       f.tuition_lo   AS school_tuition_lo,
       f.tuition_hi   AS school_tuition_hi,
       f.n_amounts    AS school_tuition_n,
       g.campus       AS school_campus,
       g.source_url   AS charter_url,
       sr.req_text,
       sr.req_type,
       sr.req_mode,
       sr.subjects    AS req_subjects,
       sr.eligible_mask,
       sr.eligible_count,
       sp.special_type,
       sp.scope       AS special_scope,
       sp.gender_lock,
       sp.post_scopes
FROM v_program_line v
LEFT JOIN v_charter_gate g
       ON g.school_id = v.school_id
      AND g.year = (SELECT MAX(g2.year) FROM v_charter_gate g2
                     WHERE g2.school_id = v.school_id)
LEFT JOIN v_program_scoped_gate ps ON ps.program_id = v.program_id
LEFT JOIN school_fee_range f
       ON f.school_id = v.school_id AND f.year = v.year
LEFT JOIN core_subject_req sr ON sr.req_id = v.subject_req_id
LEFT JOIN v_special_gate_scope sp ON sp.program_id = v.program_id;

-- 候选池视图：目标年 × 段位，带预测位次与风险标签
-- ★ 关联必须带 batch：只按 year+lineage 关联会让二段单元拿到一段的预测，
--   也会让二段考生的候选池里混进一段单元（两者是两次独立投档）。
CREATE VIEW IF NOT EXISTS v_vol_candidate AS
SELECT c.*,
       f.pred_rank, f.band_lo, f.band_hi, f.hist_years, f.volatility
FROM v_program_gate_all c
JOIN vol_rank_forecast f
  ON f.target_year = c.year AND f.batch = c.batch AND f.lineage_key = c.lineage_key;

-- 方案输出视图：一个槽位 = 一个「院校 + 专业」志愿，带全部家长关心的信息。
-- 设计要点：
--   · 录取概率从槽位快照取（admit_prob），不从视图现场重算 ——
--     重算会用当次运行时的参数，导出的表与生成时的表就不一致了。
--   · 章程 / 选考 / 体检 / 军警的风控字段从 v_program_gate_all 取，
--     让「这个志愿有没有坑」在一张表里就能看全，不必来回 join。
--   · 历史投档位次来自 v_admit_one_placeholder 之外的真实投档记录，
--     用 lineage_key 关联，供考生对比「去年到多少名」。
CREATE VIEW IF NOT EXISTS v_vol_plan_output AS
SELECT s.plan_id,
       s.slot_no,
       s.tier,
       s.program_id,
       s.school_id,
       s.school_name,
       s.enroll_name,
       s.enroll_level,
       s.plan_count,
       s.tuition,
       s.predicted_rank,
       s.band_lo,
       s.band_hi,
       s.tier_lo,
       s.tier_hi,
       s.admit_prob,
       s.rank_gap,
       s.risk_flags,
       s.note                       AS slot_note,
       g.req_text                   AS subject_req,
       g.req_mode,
       g.language_limit,
       g.gender_limit,
       g.physical_limit,
       g.physical_advice,
       g.school_tuition,
       g.school_campus,
       g.charter_match,
       g.charter_url,
       sp.special_type,
       sp.gender_lock,
       pg.decision                  AS physical_decision,
       pg.condition_cn              AS physical_condition,
       pg.reason                    AS physical_reason,
       p.rank_c                     AS candidate_rank,
       p.segment,
       p.subjects                   AS candidate_subjects
FROM vol_plan_slot s
JOIN vol_candidate_profile p ON p.profile_id = s.plan_id
LEFT JOIN v_program_gate_all g
       ON g.program_id = s.program_id
      AND g.year  = (SELECT pl.target_year FROM vol_plan pl WHERE pl.plan_id = s.plan_id)
      AND g.batch = (SELECT pl.segment    FROM vol_plan pl WHERE pl.plan_id = s.plan_id)
LEFT JOIN v_special_gate_scope sp ON sp.program_id = s.program_id
LEFT JOIN cached_physical_gate pg
       ON pg.program_id = s.program_id
      AND pg.profile_id = COALESCE(p.physical_profile_id, 'DEFAULT');

-- 方案概览视图：一眼看清每个方案的档位结构与缺口
CREATE VIEW IF NOT EXISTS v_vol_plan_overview AS
SELECT p.plan_id,
       p.target_year,
       p.segment,
       p.pool_year,
       p.slots                                     AS declared_slots,
       (SELECT COUNT(*) FROM vol_plan_slot s
         WHERE s.plan_id = p.plan_id)              AS actual_slots,
       (SELECT COUNT(*) FROM vol_plan_slot s
         WHERE s.plan_id = p.plan_id AND s.tier = '冲')  AS n_chase,
       (SELECT COUNT(*) FROM vol_plan_slot s
         WHERE s.plan_id = p.plan_id AND s.tier = '稳')  AS n_steady,
       (SELECT COUNT(*) FROM vol_plan_slot s
         WHERE s.plan_id = p.plan_id AND s.tier = '保')  AS n_safe,
       (SELECT COUNT(DISTINCT s.school_id) FROM vol_plan_slot s
         WHERE s.plan_id = p.plan_id)              AS n_schools,
       (SELECT ROUND(MIN(s.admit_prob), 4) FROM vol_plan_slot s
         WHERE s.plan_id = p.plan_id)              AS prob_min,
       (SELECT ROUND(MAX(s.admit_prob), 4) FROM vol_plan_slot s
         WHERE s.plan_id = p.plan_id)              AS prob_max,
       (SELECT MIN(s.predicted_rank) FROM vol_plan_slot s
         WHERE s.plan_id = p.plan_id)              AS pred_min,
       (SELECT MAX(s.predicted_rank) FROM vol_plan_slot s
         WHERE s.plan_id = p.plan_id)              AS pred_max,
       p.rule_json,
       p.created_at
FROM vol_plan p;

-- 征集专项视图（G-03d，2026-12-09）。
--
-- 为什么需要单独一张表
-- -------------------
-- 「一段投档线 = 该专业最低录取分」这个直觉在**征集**场景下不成立。
-- 浙江普通类是一段、二段两轮投档：一段没招满的专业，剩余计划进二段，
-- 考生池换成了「一段没被录取的人」。两轮的投档线可以：
--   · 二段更容易（位次更大）—— 常见
--   · 二段更难（位次更小）  —— 征集名额极少时，抢的人多，竞争反弹
--   · 一段根本没投档（占位记录，位次为空）—— 只有二段线是真的
--
-- 若填报建议只看一段线，会**低估**征集专业的竞争度 → 保档判断过于乐观。
-- 实测 2025 有 1,453 个 program 同时有一段与二段记录，其中二段位次
-- 比一段**更小**（更难）的约 65 个 —— 数量不多但方向致命。
--
-- 口径说明
-- --------
-- · `seg1_*` 取 batch='一段' 的真实投档线；一段未投档时为 NULL（占位记录已排除）
-- · `seg2_*` 取 batch='二段' 的真实投档线
-- · `seg2_rank_delta = seg2_min_rank - seg1_min_rank`
--      > 0 → 二段位次更大 → 二段**更容易**
--      < 0 → 二段位次更小 → 二段**更难**（征集竞争反弹）
-- · `collect_kind` 三档：
--      'seg1_not_filled' 一段未投档，只有二段线（最容易被误读）
--      'seg2_harder'     两轮都有线，二段更难
--      'seg2_easier'     两轮都有线，二段更容易
--
-- ★ 本视图**只读**、不参与闸门与分档 —— 它给填报策略和前端提示用。
--   闸门用的是 `v_program_risk`（已按 program 去重），两者互不影响。
DROP VIEW IF EXISTS v_program_collect;
CREATE VIEW v_program_collect AS
WITH seg AS (
    SELECT r.year, r.program_id,
           MAX(CASE WHEN r.batch = '一段' THEN r.min_score END) AS seg1_min_score,
           MAX(CASE WHEN r.batch = '一段' THEN r.min_rank  END) AS seg1_min_rank,
           MAX(CASE WHEN r.batch = '二段' THEN r.min_score END) AS seg2_min_score,
           MAX(CASE WHEN r.batch = '二段' THEN r.min_rank  END) AS seg2_min_rank,
           MAX(CASE WHEN r.batch = '二段' THEN r.plan_count END) AS seg2_plan_count
      FROM admit_record r
     WHERE r.batch IN ('一段', '二段')
       AND r.min_score IS NOT NULL
       AND r.record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder)
     GROUP BY r.year, r.program_id
    HAVING MAX(CASE WHEN r.batch = '二段' THEN 1 ELSE 0 END) = 1
)
SELECT seg.year,
       seg.program_id,
       p.school_id,
       s.name                                       AS school_name,
       p.enroll_name,
       p.enroll_level,
       p.lineage_key,
       seg.seg1_min_score,
       seg.seg1_min_rank,
       seg.seg2_min_score,
       seg.seg2_min_rank,
       seg.seg2_plan_count,
       -- 正数 = 二段位次更大 = 二段更容易；负数 = 二段更难
       CASE WHEN seg.seg1_min_rank IS NOT NULL AND seg.seg2_min_rank IS NOT NULL
            THEN seg.seg2_min_rank - seg.seg1_min_rank END AS seg2_rank_delta,
       CASE WHEN seg.seg1_min_rank IS NULL THEN 'seg1_not_filled'
            WHEN seg.seg2_min_rank < seg.seg1_min_rank THEN 'seg2_harder'
            ELSE 'seg2_easier' END                   AS collect_kind
  FROM seg
  JOIN core_program p ON p.program_id = seg.program_id
  JOIN core_school  s ON s.school_id  = p.school_id;
-- [[G23 END]]

-- ★ 2026-12-18：原先这里有一整段 `ALTER TABLE core_school ADD COLUMN
--   website / admission_url / career_url / website_source / website_verify /
--   website_checked_at`（G-WEB 六列）。它已**删除**，原因有二：
--     1. 六列早已并进上面 core_school 的 CREATE TABLE，这段 ALTER 是重复的；
--        而 SQLite 的 ALTER TABLE ADD COLUMN **不幂等** —— 在新库上执行必然
--        `duplicate column name`，整份 schema.sql 就在这里**建不出新库**。
--     2. 它还解释了活库与真源的列序差异：这六列是 ALTER 追加到末尾的，
--        活库 core_school 的列序因此与真源不同（ALTER TABLE ADD COLUMN 的痕迹）。
--   旧库（还没这六列）的升级路径走 `tools/migrate_school_web_columns.py`，
--   它从本文件推导列定义，不自带副本。

-- [[DREP START]] D级社会评价标签（软科/校友会排名与口碑；非官方，禁止进入引擎）
-- ★ 与官方指标物理分表；CHECK 约束把「官方化」和「参与排序/预测」从结构上堵死。
CREATE TABLE IF NOT EXISTS ref_school_reputation (
    label_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id       TEXT NOT NULL REFERENCES core_school(school_id),
    label_type      TEXT NOT NULL CHECK (label_type IN ('ranking','reputation','recognition')),
    provider        TEXT NOT NULL,              -- 软科 / 校友会 / 口碑采集源
    rank_no         INTEGER,
    score           REAL,
    year            INTEGER,
    source_url      TEXT NOT NULL,
    authority_level TEXT NOT NULL DEFAULT 'D' CHECK (authority_level = 'D'),
    is_official     INTEGER NOT NULL DEFAULT 0 CHECK (is_official = 0),
    use_in_engine   INTEGER NOT NULL DEFAULT 0 CHECK (use_in_engine = 0),
    note            TEXT,
    UNIQUE (school_id, label_type, provider, year)
);
CREATE INDEX IF NOT EXISTS idx_reputation_school ON ref_school_reputation(school_id, year);
-- [[DREP END]]

-- [[DMJR START]] 学科/专业级 D 级社会评价（软科中国最好学科排名）
-- ★ 与 ref_school_reputation（校级）物理分表：一行 = 一校 × 一学科 × 一年。
--   CHECK 约束把「官方化」和「参与排序/预测」从结构上堵死；不进任何引擎。
--   discipline_code 为软科的一级学科代码（如 0101 哲学）；学科→本科专业不作
--   自动映射（学科评估口径是研究生一级学科，与 core_major 不是一一对应）。
CREATE TABLE IF NOT EXISTS ref_discipline_reputation (
    label_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id       TEXT NOT NULL REFERENCES core_school(school_id),
    discipline_code TEXT NOT NULL,                -- 一级学科代码（4 位）
    discipline_name TEXT NOT NULL,                -- 榜单发布的学科名
    provider        TEXT NOT NULL,                -- 软科中国最好学科排名
    rank_no         INTEGER,
    score           REAL,
    year            INTEGER NOT NULL,
    source_url      TEXT NOT NULL,                -- 该学科详情页，可回查
    authority_level TEXT NOT NULL DEFAULT 'D' CHECK (authority_level = 'D'),
    is_official     INTEGER NOT NULL DEFAULT 0 CHECK (is_official = 0),
    use_in_engine   INTEGER NOT NULL DEFAULT 0 CHECK (use_in_engine = 0),
    note            TEXT,
    UNIQUE (school_id, discipline_code, provider, year)
);
CREATE INDEX IF NOT EXISTS idx_drep_school ON ref_discipline_reputation(school_id, year);
CREATE INDEX IF NOT EXISTS idx_drep_disc   ON ref_discipline_reputation(discipline_code, year, rank_no);
-- [[DMJR END]]

-- [[VOCAT START]] 教育部职业教育专业目录（2021 基线 + 2024/2025 官方增补）
-- ★ 只存官方目录中的代码/名称/层次/分类；招生系统中的目录外名称仍留在注册表，禁据此造专业。
CREATE TABLE IF NOT EXISTS ref_major_catalog_vocational (
    catalog_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL,
    name        TEXT NOT NULL,
    level       TEXT NOT NULL CHECK (level IN ('中职','高职专科','职业本科')),
    category    TEXT,
    major_class TEXT,
    source_year INTEGER NOT NULL,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('base','addendum')),
    source_url  TEXT NOT NULL,
    UNIQUE (code, level, source_year)
);
CREATE INDEX IF NOT EXISTS idx_vocat_name_level ON ref_major_catalog_vocational(name, level);
CREATE INDEX IF NOT EXISTS idx_vocat_class ON ref_major_catalog_vocational(category, major_class);
-- [[VOCAT END]]

-- [[DUALHIGH START]] 双高计划建设单位（教育部/财政部 教职成函〔2019〕14号 官方名单）
-- ★ 这是「建设计划身份」，不是排名，也没有分数：不得折算成排名、不得进预测与档位。
-- ★ 2019 名单里的校名可能与 2026 库内名不同；只在精确命中 name/alias 时挂 school_id，
--   挂不上就留 NULL 并标 unmatched，绝不按相似度猜学校。
CREATE TABLE IF NOT EXISTS ref_dual_high_plan (
    entry_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    official_name TEXT NOT NULL,
    school_id     TEXT,
    plan_type     TEXT NOT NULL CHECK (plan_type IN ('高水平学校', '高水平专业群')),
    grade         TEXT NOT NULL CHECK (grade IN ('A', 'B', 'C')),
    major_groups  TEXT,
    match_status  TEXT NOT NULL CHECK (match_status IN ('matched', 'unmatched')),
    doc_no        TEXT NOT NULL,
    source_url    TEXT NOT NULL,
    source_year   INTEGER NOT NULL,
    UNIQUE (official_name, plan_type, grade)
);
CREATE INDEX IF NOT EXISTS idx_dualhigh_school ON ref_dual_high_plan(school_id);
-- [[DUALHIGH END]]

-- [[FCM START]] 一流本科专业建设点（教育部「双万计划」官方名单，分省公开 + 部属高校自公布）
-- ★ 这是「官方建设点身份」，不是排名、没有分数：不折算、不进档位/预测/把握度排序。
-- ★ 公开口径的结构性事实（2026-12-20 核实，见 docs/架构设计/48；2026-12-22 部属高校补录，见 50/51）：
--   · 教育部通知（教高厅函〔2019〕46号 / 〔2021〕7号 / 〔2022〕14号）为部内发送，
--     教育部公开网站不挂名单；
--   · 名单附件按省拆分，且只含省（区、市）属高校——部属高校名单直接下发至本校；
--   · 各省公开程度不一，本表只收「有官方附件可回溯」的省，缺省就是缺，不推算；
--   · 部属/部省合建高校名单直发本校，由校方教务处/本科招生网/新闻网自行公布，
--     本表另收校方自公布的全校名单（source_kind='高校自公布'），与省级附件同一语义口径。
-- ★ 校名/专业名两级匹配都只做**精确命中**：挂不上就留 NULL，绝不按相似度猜。
CREATE TABLE IF NOT EXISTS ref_first_class_major (
    entry_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    official_school_name TEXT NOT NULL,          -- 名单原校名
    school_id            TEXT,                   -- 精确命中 core_school/alias 才有，否则 NULL
    major_name           TEXT NOT NULL,          -- 名单原专业名（本科专业目录口径）
    major_id             TEXT,                   -- 精确命中 core_major.name 才有，否则 NULL
    level                TEXT NOT NULL CHECK (level IN ('国家级', '省级')),
    batch_year           INTEGER NOT NULL,       -- 年度批次：2019/2020/2021；0 = 校方累计名单未标注年度
    province             TEXT NOT NULL,          -- 省级附件=附件所属省；高校自公布='部属高校'
    match_status         TEXT NOT NULL CHECK (match_status IN ('matched', 'unmatched')),
    doc_no               TEXT NOT NULL,          -- 省级附件=教高厅函文号；高校自公布='校级公布'
    source_url           TEXT NOT NULL,          -- 可回溯页（省教育厅转发页 / 校方名单页）
    source_kind          TEXT NOT NULL DEFAULT '省级附件', -- '省级附件' | '高校自公布'
    UNIQUE (official_school_name, major_name, level, batch_year)
);
CREATE INDEX IF NOT EXISTS idx_fcm_school ON ref_first_class_major(school_id);
CREATE INDEX IF NOT EXISTS idx_fcm_major ON ref_first_class_major(major_id);
-- [[FCM END]]

-- [[MOELIST START]] 教育部《全国高等学校名单》官方全量（普通+成人）
-- ★ 名单身份数据：普通 2952 所按学校标识码与 core_school 一一挂接；
--   成人 244 所不参加普通高考录取，只进名单表，不进志愿引擎/档位。
-- ★ 名单不含港澳台高校；港澳台在浙招生院校仍走 core_school 的 provisional 行。
CREATE TABLE IF NOT EXISTS ref_moe_school_list (
    moe_code     TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    category     TEXT NOT NULL CHECK (category IN ('普通','成人')),
    level        TEXT NOT NULL,
    authority    TEXT,
    province     TEXT,
    note         TEXT,
    school_id    TEXT,
    link_status  TEXT NOT NULL CHECK (link_status IN ('linked','adult_out_of_scope','unlinked')),
    source_url   TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    as_of        TEXT NOT NULL,
    loaded_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_moelist_school ON ref_moe_school_list(school_id);
CREATE INDEX IF NOT EXISTS idx_moelist_cat ON ref_moe_school_list(category, level);
-- [[MOELIST END]]

-- [[WEBDECISION START]] 院校官网完整性决策台账（每个 core_school 一行；空值也必须显式归因）
-- ★ 官网字段不是「有 URL 就算完整」：verified=首页自证；unverified=官方域名但代理/风控挡住回源；
--   rejected=确认找不到可公开验证的官网（军网内网、占位页、无官网），**禁止猜 URL**。
--   历史行（latest_year<2026 或已合并）单列 historical_out_of_scope，不混进当年覆盖率。
-- ★ 本表只加不 DROP，绝不重建 core_school（被 14+ 张表引用）。
CREATE TABLE IF NOT EXISTS ref_school_website_decision (
    school_id    TEXT PRIMARY KEY REFERENCES core_school(school_id),
    scope        TEXT NOT NULL CHECK (scope IN ('active2026','historical')),
    decision     TEXT NOT NULL CHECK (decision IN (
                     'verified_homepage','parent_shared','unverified_existing',
                     'selfreported_blocked','no_public_site','historical_out_of_scope')),
    url          TEXT,
    evidence     TEXT NOT NULL,
    source       TEXT,
    decided_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_webdecision_scope ON ref_school_website_decision(scope, decision);
CREATE INDEX IF NOT EXISTS idx_webdecision_url ON ref_school_website_decision(url);
-- [[WEBDECISION END]]
