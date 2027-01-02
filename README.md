# 浙江高考志愿智能决策平台

> 浙江高考志愿填报与院校专业数据平台：以位次为唯一可比口径生成 **80 个平行志愿** 的冲稳保方案，也供你查询院校、专业目录与已采集院校的就业质量。每条结论可解释、可复核、可回测。

[![Python](https://img.shields.io/badge/Python-3.13%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-1.x-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![SQLite](https://img.shields.io/badge/SQLite-single--file-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![Docs](https://img.shields.io/badge/设计文档-71%20篇-blue)](#文档索引)
[![Free](https://img.shields.io/badge/收费-核心功能永久免费-brightgreen)](#关于收费)
[![License](https://img.shields.io/badge/License-AGPL--3.0-blue)](LICENSE)

---

## 写在前面：为谁而做

可怜天下父母心。

做这个项目，最直接的原因是见过太多为孩子操碎心的父母——白天忙生计、忙家务，晚上还要盯着孩子的分数和排名；手里攥着几本厚厚的招生计划，翻到半夜，还是不确定这 80 个格子该怎么填。

他们不是不肯花心思，是没人把规则讲给他们听。

尤其是经济不宽裕、信息又相对闭塞的家庭：请不起动辄数千上万的咨询，身边也找不到懂行的人。我能做的不多，但至少可以把规则讲清楚，把数据摆出来，让这些父母少一点茫然，少走一点弯路。

市面上已经有不少成熟的商业志愿填报系统。我相信市场——付费的服务理应更专业、更贴身，这没什么可指摘的。本来就打算买服务、预算也在承受范围内的家庭，请继续走商业化的路，那是对的选择。常见的几家我整理在[《商业服务参考》](#商业服务参考非广告)一节，供你按需挑选，那里面没有广告。

至于做这行的机构：不必来找我麻烦。我没有抢生意的意思，也抢不过——专业的咨询卖的是人的判断和陪伴，这些代码给不了。我只是想帮那些手头紧、又实在不知从哪儿下手的父母，卸下一点负担，少受一点压力。

就这样。

---

## 它解决什么问题

浙江普通类是「**1 所院校的 1 个专业（类）= 1 个志愿**」，每段最多 80 个，**1:1 投档**——按位次投进去，不会因为分数竞争力不够被刷掉。但投进去不等于万事大吉：招生章程里的硬条件——体检、单科成绩、外语语种、英语口试、学考等级、综合素质评价等——任一不符就会退档，而且**一轮一次的机会用完，不能补投到后面的志愿**。

这里也**没有「专业服从调剂」**一说。浙江直接投档到「某校某专业（类）」，不会把你调到别的专业；「服从调剂」属于以院校为志愿单位的传统投档模式，不能和浙江普通类的专业平行志愿混用。依据见[浙江省教育考试院志愿填报热点问答](https://www.zjzs.net/art/2026/7/27/art_45_12576.html)。

这意味着两件事，也是整个项目的出发点：

1. **风险不在投档线，在招生章程。** 分数够不等于能上，选考科目、单科门槛、体检限制、性别锁才是真正的墙。所以硬约束必须结构化解析，不能靠文本模糊匹配。
2. **分数跨年不可比。** 2025 年一段线 490、2024 年 492，但同分位次能差数千。一切换算以**位次**为基准，通过一分一段表做等效映射。

于是系统的目标不是「算准录取线」——投档线本质是全体考生博弈的结果，不可能被精确预测——而是：**可靠排序 + 给出风险区间 + 每条结论可追溯**。

---

## 五个关键设计判断

| # | 判断 | 含义 |
|---|---|---|
| D1 | 模块化单体，不上微服务 | 结构化数据不足百万行，业务复杂度远高于技术复杂度，流量是「一年只尖峰 6 天」的脉冲型 |
| D2 | 以「招生单元」为原子 | 原子 = 年 × 院校 × 招生专业名称（含方向/校区/办学类型），跨年用 `lineage_key` 关联 |
| D3 | 位次是唯一货币 | 概率只输出区间与档位，不输出点值；对外统一表述为「**相对把握度**」 |
| D4 | 数字不上模型 | 所有分数、位次、计划数、概率来自确定性服务，大模型只做意图理解与表达 |
| D5 | 预计算扛峰值 | 把高频查询压成一次命中，而不是靠扩容 |

---

## 主要能力

- **80 志愿方案生成** —— 冲 / 稳 / 保分档，每个槽位落库可回查，前端展示的每个数字都能在 `vol_plan_slot` 里找到对应行
- **五道闸门候选池**（`etl/volunteer_pool.py`）—— 选考科目 → 章程硬约束 → 体检受限 → 军警专门准入 → 考生偏好；**排除（exclude）与降级（warn）严格分开**，每条排除都带可解释的原因码
- **位次预测** —— 历史投档线 + 漂移带宽；缺历史数据的专业用同校同层 peer 中位数做代理预测（`method='proxy_*'` 显式标记，不与真实历史混淆）
- **家长一页纸报告** —— 风险卡片 + 24 问清单，只讲「相对把握度」，不裸写「录取概率」
- **数据分析页** —— 位次偏差扫描（按 `lineage_key × batch` 配对）、校级就业汇总、专业趋势
- **家长问答** —— 100 条标准问题 / 6 类 / 599 个常见别问法（别名归一化精确映射，权威数据源 `docs/家长问答-题库草案.json`）+ 口语简称校名识别（浙工大/杭电/浙师大等，只映射活库真实院校，支持多校对比）+ 规则化回答 + 库内/权威证据回答 + AI 通用参考：先结论后依据、每条附可点开原文出处（区分「原文 / 官网入口（非原文页）/ 库内记录」）；可选 AI 只做表述层（仅用库内与权威机构证据，数字与出处后置校验，不通过自动降级）；题库之外的问句在 AI 接入时给出「库内信息 + 权威机构官网入口」的通用参考（标注「AI 通用参考」，不冒充标准答案）；确无任何可核验资料时如实说未收录，不编造；未收录问句自动埋点并在界面按周沉淀候选台账（「问题 → 数据字段 → 来源 → 回答模板」留空待人工核定）
- **导出** —— 方案导出为可打印文件

### 统一模型接口（模型设置，填 API Key 即用）
家长问答默认不调用外部模型：仍会从活库/权威来源检索证据并逐条给出处。
如需让模型只做「语言组织」，打开界面右上角「模型设置」（`/settings/model`）：
选厂商 → 粘贴 API Key → 保存（可点「保存并测试连接」），立即生效、无需重启。

- **主流厂商预设**：DeepSeek、通义千问（百炼）、智谱 GLM、Kimi、硅基流动、火山方舟（豆包）、
  腾讯混元、百度千帆、OpenAI、Anthropic Claude、Google Gemini、OpenRouter、Ollama（本机离线）、
  自定义 OpenAI 兼容。地址与默认模型已内置，只填 Key 即可；模型名可改，也可点
  「自动获取全部模型」从厂商 `/models` 接口拉取全部可用模型后下拉选择。
- **协议统一**：OpenAI 兼容（`/chat/completions`）与 Anthropic 原生（`/messages`）由
  `webapp/llm_gateway.py` 统一封装，业务侧只调 `get_adapter()` / `chat()` / `generate()`。
- **VPN / 代理自动识别**：优先读取电脑的 Windows 系统代理（VPN 客户端开启「系统代理」时），
  其次探测本机常见代理端口（Clash 7890/7897、v2rayN 10809、Surge 6152、sing-box 2080 等），
  最后才兜底环境变量代理；自动模式下代理不可用会自动回退直连一次；本机地址（Ollama / 127.0.0.1）
  始终直连。界面可切「自动 / 直连 / 手动」，也可用 `GAOKAO_LLM_PROXY=direct` 或
  `http://127.0.0.1:7890` 强制指定。
- **配置与安全**：配置保存在本机 `data/local/llm_config.json`（`data/*` 已忽略，不入库）；
  接口与状态只返回掩码，不回传明文、不写日志。仍兼容旧环境变量
  `GAOKAO_LLM_BASE_URL` / `GAOKAO_LLM_API_KEY` / `GAOKAO_LLM_MODEL`（优先级：界面配置 > 环境变量）。
- **接入路径**：`POST /api/parent/qa` → 证据检索（活库+权威机构）→ 统一模型接口改写 → 后置校验
  （数字可回查、必带 `[证据N]`、不得提证据外院校或禁用话术）→ 不通过自动降级为结构化证据列表。

---

## 技术栈

| 层 | 选型 |
|---|---|
| 语言 | Python 3.13+ |
| 存储 | SQLite 单文件（`data/gaokao.db`），DDL 唯一真源 `data/schema.sql` |
| 服务 | FastAPI（同步 `def` 路由 + 线程池，见 `webapp/main.py` 顶部说明） |
| 前端 | 单页 `webapp/static/index.html`，原生 JS，无构建步骤 |
| 抽取 | RapidOCR + Pillow + NumPy（扫描件、长图、1-bit PNG） |
| PDF | PyMuPDF（文本层优先，失败回退 OCR） |

---

## 目录结构

```
etl/                    数据地基与决策引擎（91 个模块）
├── build.py              多源原始数据 → data/gaokao.db
├── schema_guard.py       DDL 变更守卫（快照 + 单事务）
├── volunteer_engine.py   位次归一 / 位次预测 / 冲稳保分档
├── volunteer_pool.py     五道闸门候选池
├── volunteer_plan.py     80 槽位编排
├── rebuild_plans.py      口径变更后全量重建
└── physical_fingerprint.py  体检结论结构化（唯一实现）

webapp/                 FastAPI 服务 + 单页前端
├── main.py               /api/plan/*  /api/reference/*  /api/meta/*
├── service.py            唯一与引擎对话的层（API 只读落库结果，绝不重算）
├── parent_report.py      一页纸报告
├── parent_qa.py          家长问答（规则库 + 动态查表 + 通用参考路由）
├── parent_evidence.py    家长问答证据检索（仅活库/权威来源，逐条带出处；含地区/专业/位次/多校对比/权威入口）
├── school_aliases.py     口语简称校名识别（浙工大/杭电/浙师大；只映射活库真实院校）
├── parent_cite.py        出处三分类判定与库内参考原文取数（原文/官网入口/库内记录）
├── parent_telemetry.py   未收录问句频次埋点与每周候选台账（只存问句，不动活库）
├── parent_ai.py          AI 表述层（证据 → 模型改写 → 后置校验 → 降级；含通用参考回答与校验）
├── llm_gateway.py        统一模型接口（主流厂商预设 / 双协议 / 本机配置 / 密钥脱敏）
├── llm_adapter.py        兼容门面（转出 llm_gateway，保留旧导入名）
├── analysis.py           数据分析
└── static/               前端页面（index.html / model_settings.html 等）

tools/                  巡检、验收与修复（121 个脚本）
├── healthcheck.py        数据「物理不可能」断言，--strict 进 CI
├── pool_acceptance.py    候选池分档验收（--all-years --both）
├── volunteer_backtest.py 历史回测
├── test_parent_perspective.py  家长视角表述诚实性回归
└── README.md             各脚本用途与幂等性说明

docs/架构设计/          71 篇架构决策 / 落地报告 / 踩坑清单（另有 1 份 HTML 总览）
data/                   本地数据（不入库，见下节）
```

---

## 快速开始

```bash
git clone https://github.com/baidudock/zhejiangzhiyuan.git
cd zhejiangzhiyuan

python -m venv .venv
.venv\Scripts\activate            # Windows
# source .venv/bin/activate       # macOS / Linux

pip install fastapi uvicorn pydantic pillow numpy rapidocr-onnxruntime pymupdf openpyxl

python -m etl.build               # 建库，产出 data/gaokao.db
uvicorn webapp.main:app --port 8848
```

打开 <http://127.0.0.1:8848> 。

> **注意**：仓库不含数据。首次运行前必须按 `data/registry/DATA_LAYOUT.md` 的目录约定自备原始数据，否则服务能启动但查询为空。

---

## 数据说明

**不随仓库分发**：`data/` 全量约 2.2 GB（原始 PDF / 扫描件 / 快照）加 300 MB SQLite。原因有两个——体积远超平台限制，且原始招生简章、就业质量报告的版权归各发布机构。

**入库的只有三类**（共 13 个文件，全部是结构、台账与规则，不含原始件）：

| 文件 | 作用 |
|---|---|
| `data/schema.sql` | DDL 唯一真源，约 128 KB，完整数据模型 |
| `data/registry/DATA_LAYOUT.md`<br>`data/registry/authority_sources.csv` | 目录约定；权威源台账，每条数据源标注等级与核验方式 |
| `data/*.json`（7 个）<br>`data/employment/official_urls.json` | 章程 / 体检 / 军警 / 公务员等规则字典，以及就业种子与改名校名表；代码运行依赖，体积都在 200 KB 以内 |

**来源分级**：考试院 / 教育部 / 高校 `edu.cn` 为 A 级；校方官微、`jysd` 类为条件级（须能验证官网实际链到该子域）；第三方转载（eol、huaue 等）**只用于发现线索，不入库**。

**两条铁律**：

- **年度版本化**：招生计划、专业名称、选科要求、学费每年都可能变，禁止跨年覆盖写。
- **缺失即留空**：取不到就置 `NULL`，不用估算值填充，不凭投档线反推分专业计划。

**考生画像数据边界（ADR-008，2026-12-19 拍板）**：本项目**不面向公网收集敏感信息**，也没有账号体系。`vol_candidate_profile` 表中的分数/位次/选科等画像行仅用于本地复现方案，当前约 25 行，需**定期手工清理**。该字段**未加密、不声称已加密**，也没有用户删除接口——因此不要把含真实考生隐私的数据放进公开演示或对外服务。若将来决定面向公网服务（ADR-008 选项 b），必须先实现最小化采集（只存位次区间/掩码）、到期清除与删除入口，并同步立项等保三级与审计留痕；在此之前不启动相关代码。

---

## 质量与验收

数据正确性不靠肉眼，靠断言。改任何数据前后都跑：

```bash
python tools/healthcheck.py --strict                  # 物理不可能断言，退出码非 0 即事故
python tools/pool_acceptance.py --all-years --both    # 候选池分档比例
python tools/volunteer_backtest.py                    # 历史年份回测
python tools/test_parent_perspective.py               # 表述诚实性（与数据正确性分工不同）
```

`tools/healthcheck.py` 目前有 181 项断言，覆盖录取、章程、体检、计划、军警准入、就业薪资等各面；`tools/README.md` 记录了主要脚本的用途与幂等性。

---

## 文档索引

设计文档在 `docs/架构设计/`，共 71 篇。建议按这个顺序读：

| 文档 | 内容 |
|---|---|
| `01-总体架构设计.md` | **目标态参考架构**（非当前施工图）：业务约束、领域规则 R1–R7、数据/算法/AI 设计 |
| `02-数据模型落地与缺口报告.md` | 三级 ID 体系与落地差异（BB96 守表规模数字） |
| `42-数据库信息清单.md` | 当前态权威：表结构/行数/覆盖率（BB95 守卫） |
| `44-架构评审报告.md` | 43 篇文档 + 实库/实码核对的评审发现 |
| `45-架构决策记录.md` | 10 条 ADR，全部已采纳 |
| `46-架构差距收口设计.md` | 目标态→当前态的差距收口路线 |
| `48-只读延迟基线压测报告.md` | 当前性能基线与 ADR-005 触发门 |
| `49-一流本科专业建设点官方名单落地.md` | 双万计划官方名单（A 级官方身份，非排名） |
| `50-部属高校一流本科专业名单可得性评估.md` | 128 所部属/部省合建高校逐校探测：54 所可机器采集，三批推进建议 |
| `51-部属高校一流本科专业名单入库（P1）.md` | 18 所校方表格解析入库 805 行（source_kind 区分两类来源） |
| `52-部属高校一流本科专业名单入库（P2）.md` | 25 所单年表/学院表/正文枚举入库 497 行（正文锚点 + 最长优先扫描） |
| `53-部属高校一流本科专业名单入库（P3：5 所附件型）.md` | 5 所附件型入库 265 行（PDF/docx/zip/xlsx 解析 + 跨附件交叉校验） |
| `54-部属高校一流本科专业名单入库（P4：4 所边界校与 2 所拒收）.md` | 4 所正文锚点入库 56 行 + 2 所（仅总数/校网超时）如实拒收 |
| `55-部属高校一流本科专业名单入库（P5：R1 数量新闻试点）与 batch_year=0 补实评估.md` | 4 所新闻内嵌名单图片判读入库 219 行 + 222 行年度补实可行性结论 |
| `56-多会话统筹与数据功能检测策略.md` | 各并行工作线未完成事项与协作关系 + 统一检测门禁 `tools/verify_all.py`（退出码/输出双判定、四类结果、逻辑摘要只读保证、/verify 界面、双层护栏 CI `--tier ci` + 每日定时 `--tier core`） |
| `57-G19未决三项拍板结论（2026-12-24）.md` | 3 组同源冲突 + 2 条需回原件 + 8/31 口径逐项证据与采纳/暂缓裁决（采纳 6 / 暂缓 0；方案 B 消除 8/31 双标，K1 2 动作 + 6 采纳值全链入库 510→516；§3.7 陈旧拒收 #3 南京大学 55.42 标注入库 516→517；§3.9 陈旧拒收 #4 广西大学 19.22（8/31 标注）+ #7 北京科技大学 97.41（年终）入库 518→520；带 `caliber_tag` 标注；台账 `/g19`） |
| `63-就业指标P1跟进（近两届补过闸·待拍板13条处置·库内口径审计）.md` | 近两届 60 份年报补过闸（191→18，upsert 0 新增）；待拍板 13 条处置（入库 1 条月收入 5048，重试 1 校成功，7 拒收 4 验证码受阻）；库内 148 行审计 A 67/B 24/C 18，隔离与放行待拍板 |
| `64-受阻就业年报近届重探（验证码闸8·暂不公布3·失效链6）.md` | 近届 26 行受阻年报重探：8 行实为博达 CMS 验证码闸（新识别 5 行）、3 行官网明示暂不公开（终态）、6 行链接失效/下架、其余技术性受阻；零写库 |
| `65-第五轮学科评估高校自公布试点（20校·4行入库·闸门拦4条转述失真）.md` | 第五轮学科评估试点：官网原文核验 20 校线索，入库 4 行（同济 3+南信大 1），闸门拦下华水/南艺/华南师大/东南 4 条媒体转述失真；台账含 16 校 pending |
| `66-第五轮第二批核验+就业五条放行订正+旧届受阻重探.md` | 第五轮+5行（地大武汉3/上交/川大，round5共9行）；就业5条年终值放行/订正（521→524，metric 549-551）；旧届30行重探定谳（曲阜师大5行验证码闸），受阻清单全部收口 |
| `67-第五轮学科评估收尾轮（第三批+3行入库·官网版与官微版差异实锤）.md` | 第五轮收尾：+3 行入库（景德镇陶瓷大学设计学A-/江南大学设计学A+/北服设计学A，round5 共12行8校）；+6 条拒收（武大法学、北大经院「双A+」等官网原文无等级）；pending 剩 12 校 |
| `68-第五轮公众号通道核验（公众号不可达定谳·官网现役文本+3行）.md` | 公众号通道三条入口实测不可用（搜狗微信 PC 空响应 / 移动垂类只覆近一年 / mp 需验证码）；转官网现役文本 +3 行（北大工商管理 A+、南开公共管理 A-、长春理工光学工程 A，round5 共15行11校）；+8 条拒收/维持（定性表述或「A类」非九档）；pending 剩 11 校，转季度低频维护 |
| `69-采集总台账复扫（P0-P1-P2全景盘点·2027-01-03）.md` | 采集总台账只读复扫（间隔 7 天）：16 维基线零漂移；P0 一流专业 3,106→3,174（浙江 1→3 校，2026 本科院校覆盖 11.2%）、校级就业 520→524（2025 届 41 校）、专业级就业活跃 1,987 行/命中率仍 2.5%；P1 六项原地（2026 章程缺 62 校、提前批 2026 投档线 0 行、学费 72.1%、G-06 33 源、原文台账 48/26 条）；新 P0/P1/P2 清单 + 基线缺「一流专业」维度建议 |
| `70-覆盖率基线补维度（一流本科专业建设点纳入BB95守卫）.md` | 69 号复扫发现的基线盲区收口：`COVERAGE_SQL` 增 `first_class`（2,245/17,122=13.1%，本科单元）与 `first_class_school`（118/1,055=11.2%）双口径；JSON 增维度、42 号 §10 增行、BB95 合成漂移补 2 例；dry-run 17 维需更新 0，BB95 17 通过，healthcheck 全过 |
| `71-一流专业省级附件扩面（山东2019入库+635行·其余5省探查）.md` | 省级附件扩面：山东 2019 教育部附件 1/2（国家级 157 / 省级 478）入库 +635 行，3,174→3,809；哈工大威海 5 行按备注挂校区；3 所转设独立学院旧名留 unmatched；2026 本科单元覆盖 13.1%→16.7%、院校 11.2%→15.3%；其余 5 省（苏/鄂/辽/陕/粤）无含级别官方附件，逐省写缺 |
| `62-浙江省属本科高校一流本科专业建设点名单落地（ZJ专项·首批2所）.md` | 浙江省属本科高校走校方自公布路径：首批 2 所 68 行（浙江工商大学分送 PDF 57 + 丽水学院教务处表 11），含「先省后国」升级口径与剩余 58 所定位难点 |
| `17-80志愿引擎落地报告.md` | 冲稳保分档与槽位编排 |
| `23`–`28` | 批次维度、体检结构化、二段边界、单科门槛作用域 |
| `19-踩坑清单.md` | 80+ 条踩坑记录，改代码前值得先翻 |
| `36-家长学生需求与技能框架.md` | 产品视角与对外表述规范 |

---

## 关于收费

**核心功能永久免费，结论不会藏在付费墙后面。** 冲稳保方案、风险提示、数据查询，谁都可以免费用；经济困难的家庭申请之后，连托管服务也一并免费。

**需要花钱的只有托管。** 服务器、数据更新、填报季的带宽，这些是真金白银。愿意为这部分付费的家庭，你们的钱会拿去补贴那些付不起的家庭。这不是生意，是分摊。

**不接广告，不卖推荐位。** 不会因为谁付了钱，就把某个专业排到前面；也不会把关键结论锁起来，只给付费用户看。

**代码按 [AGPL-3.0](LICENSE) 开源。** 自部署、修改、再分发都随你；但如果你把它作为网络服务对外提供，请公开你的改动。商业机构如不愿遵守 AGPL，可以联系我另行授权。

哪天规则有变，我会在这一节里明说，而不是悄悄挂上一个价格标签。

---

## 商业服务参考（非广告）

先把话说明白：

- **这不是广告。** 没有任何合作、返佣、推广链接，也没有人付钱让我把谁排在前面。以下信息是我按公开资料自己整理的，谁给钱都不会改顺序。
- **不构成推荐。** 我只说它们大致是什么类型、适合什么场景。好不好用、值不值那个价，请你自己判断，最好先试用免费功能再决定。
- **价格和功能随时在变。** 所以我不标价格，也不保证信息最新，请以各平台官方页面为准。
- **官方渠道优先。** 浙江省教育考试院每年都会发布志愿填报辅助系统和招生计划（纸质与电子版），那才是第一手依据。商业平台能让你省事，但不能让你省掉核对这一步。

| 类型 | 代表平台 | 大致特点 |
|---|---|---|
| 官方免费（非商业） | 浙江省教育考试院志愿填报辅助系统 | 数据第一手、口径最权威，功能朴素，没有推荐算法 |
| 综合门户型 | 掌上高考（中国教育在线旗下，`gaokao.cn`） | 院校与专业库、历年分数线、模拟填报，基础功能免费 |
| 大厂内置型 | 夸克 App 的「高考」模块 | 依附搜索与浏览器入口，查询和冲稳保推荐为主，多数免费 |
| 专业工具型 | 优志愿、蝶变志愿、圆梦志愿、完美志愿、高考直通车 | 录取概率测算与智能推荐为核心，深度功能多为付费 |
| 人工咨询型 | 各地线下机构、持证升学规划师 | 卖的是人的判断和陪伴，价格差异极大，务必自行核验资质与口碑 |

这些列出来，只是因为有些家庭确实需要更贴身、更省事的服务，而我不做这个。买不买、买谁家，都与我无关，也不必告诉我。

---

## 数据来源与免责声明

**数据从哪来。** 本项目的全部数据收集自公开的互联网信息，绝大部分来自权威渠道：浙江省教育考试院（`zjzs.net`）、教育部及省级教育主管部门、各高校官网（`edu.cn`）。每条数据源的等级与核验方式都记录在 `data/registry/authority_sources.csv` 里，可逐条复核。

**难免有错。** 从公开页面到结构化字段，中间要过采集、OCR、人工转录、口径归一好几道工序。页面改版、扫描件模糊、表头错位、跨年口径变化，任何一处都可能留下疏漏、滞后或偏差。我尽力核验，也写了 181 项断言守着，但**不敢保证没有错**——数据规模摆在这里，疏漏在所难免。

**请以官方文件为准。** 招生计划、招生章程、选科要求、体检标准、学费，这几项**务必以浙江省教育考试院和各高校当年正式发布的文件为准**。本系统只帮你理解规则、缩小范围，不能替代官方文件，也不能替代你和孩子、和老师的判断。

**责任边界。** 本人不对任何人依据本项目信息作出的填报决策及其结果承担责任。志愿填报关系孩子的前程，请多方核对，谨慎落笔。

**另外几点：**

- 本项目为个人作品，与浙江省教育考试院及任何招生机构无关，不代表任何官方立场。
- 系统输出的「相对把握度」是考生位次相对历年投档线波动带的位置，不是频率意义上的录取概率，也不构成填报建议。
- 投档线由全体考生填报行为共同决定，任何模型都无法精确预测；本系统给的是排序与风险区间，不是承诺。
- 数据版权归原发布机构，仓库内仅保留结构与台账，不含原始文件。
- 代码以 [AGPL-3.0](LICENSE) 发布。自部署、修改、再分发均无需授权；若作为网络服务对外提供，须公开你的改动。不愿遵守 AGPL 的商业使用，请联系作者获取商业授权。

---

## English

A decision-support platform for Zhejiang's `gaokao` (college entrance exam) volunteer application. Zhejiang treats *one school × one major* as a single volunteer slot, 80 per segment, with 1:1 admission — once filed, you're in. So the real risk lives in admission charters (physical-examination rules, single-subject thresholds, foreign-language requirements, and more), not in score lines. Unlike school-based systems, Zhejiang's ordinary batch has no "major adjustment" option, and an applicant rejected after filing cannot be re-submitted to later choices.

The system models rank (`位次`) as the only cross-year comparable currency, applies five hard-constraint gates to build an explainable candidate pool, predicts admission ranks, and assembles an 80-slot plan with chase/steady/safe tiers. Every number shown in the UI traces back to a database row; nothing is recomputed in the API layer.

Data is **not** included in this repository (≈2.2 GB of source documents, copyright held by the original publishers). Only the DDL, the directory conventions, and the source-authority ledger are tracked.

**Pricing.** Core features stay free — the chase/steady/safe plan, risk flags and data queries are never paywalled, and hosting is waived for families who cannot afford it. Paid hosting exists only to cover servers, data updates and peak-season bandwidth, and that revenue subsidises the families who pay nothing. No ads, no paid placement. If the rules ever change, this section will say so plainly instead of quietly growing a price tag.

**License.** AGPL-3.0 — see [`LICENSE`](LICENSE). Self-host, modify and redistribute freely; if you run it as a network service, publish your changes. Commercial use that cannot comply with AGPL requires a separate licence from the author.

**Disclaimer.** All data is collected from public web sources, predominantly official ones (Zhejiang Education Examination Authority, the Ministry of Education, university `edu.cn` sites). Even so, extraction, OCR, and manual transcription can leave gaps, delays, or misalignments. Always verify admission plans, charters, subject requirements, and physical-examination standards against the official documents published for the current year. This project is an unofficial aid, not advice; the author accepts no liability for any application decision or outcome based on it.

---

**关键词 / Keywords**

浙江高考 · 志愿填报 · 志愿填报系统 · 位次换算 · 一分一段表 · 冲稳保 · 平行志愿 · 80 志愿 · 录取位次预测 · 招生章程 · 选考科目 · 体检受限 · 单科门槛 · 退档风险 · 院校专业组 · 高考数据 · 数据治理

gaokao · zhejiang · college-admission · university-admission · admission-prediction · college-application · major-selection · rank-conversion · chinese-education · education · data-engineering · etl · sqlite · fastapi · python · ocr · decision-support · web-scraping
