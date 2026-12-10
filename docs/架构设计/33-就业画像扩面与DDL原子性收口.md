# G-09 就业画像扩面与 DDL 原子性收口（2026-12-09）

## 1. 本轮目标

这是用户「1,2 顺序做」里的第 2 项：在不新增考生账号、不依赖登录墙数据的前提下，
尽量扩大院校就业画像覆盖。同时，本轮暴露并修复了一次**数据库被半截重建**的事故。

## 2. 扩面结果

### 2.1 报告采集

`etl/employment_report_import.py` 做了 4 处针对性修改：

1. `decode_html()` + `pdf_links()`：先反转义 HTML 实体再拼 URL。
   例：`&#24180;` 还原成「年」，否则链接 404。
2. **二跳发现**：部分 huaue 页面只链到学校新闻页，PDF 在下一跳；
   现在会跟随校方页面再找一次。
3. `--missing-only`：只补缺失报告，不覆盖已经 `ok` 的缓存文本。
   这很重要——`pdfplumber` 当时缺失，全量重跑会把已有文本冲成 `pdf_parse_error`。
4. 解析降级链 `pdfplumber → PyMuPDF(fitz) → pypdf`，并把 `MAX_PDF` 从 30 MB
   提到 60 MB（温州肯恩报告 41.6 MB）。`pdfplumber` 改为惰性导入，
   `--from-files` 不再因缺 PDF 依赖而在 import 阶段就崩。

前后对比：

| 项 | 修前 | 修后 |
|---|---|---|
| 报告索引 | 119 条 / 65 校 | 不变 |
| `ok` | 67 | **70**（51 校） |
| `no_pdf_link` | — | 38 |
| `pdf_error` | — | 10 |
| `image_pdf` | — | 1 |
| 抽取候选 | 505 | **516** |

### 2.2 入库

`etl/employment_report_seed.py` 重新生成 69 个来源、297 条报告指标；
`etl/employment_import.py` 把基础种子和报告种子合并后落库：

| 表 | 修前 | 修后 |
|---|---|---|
| `ref_employment_metric` | 308 | **317** |
| 校级指标 | — | 312 / 53 校 |
| 全国基准 | — | 5 |
| `ref_employment_indicator` | 15（后被事故清空为 0） | **15** |
| `ref_occupation_salary` | 11 | 11 |
| `ref_major_outlook` | 15 | 15 |
| 有画像院校 | 53 | 53 |

指标分布：毕业去向落实率 113、升学率 77、留浙占比 59、出国出境率 23、
窄口径就业率 19、平均月收入 16，另有薪资四档/专业相关度/人数等少量指标。
本轮新增 3 份报告集中在**已有院校**，所以院校数未变，指标条数增加 9。

## 3. 事故：DDL 执行到一半报错

### 3.1 现象

`employment_import.py --apply` 曾报：

```text
sqlite3.OperationalError: near "'否则同一列里混着升/降序，排序方向自相矛盾；...'": syntax error
```

原因：`data/schema.sql` 的字典注释里误用了 Python 风格的相邻字符串，
把一段中文写成了两条 SQL 字符串。SQL 本身已修正。

但真正严重的是**失败之后库的状态**：

```text
ref_employment_metric      MISSING
ref_employment_indicator   0
ref_occupation_salary      MISSING
ref_major_outlook          MISSING
```

G14 块开头的 4 条 `DROP TABLE` 已经生效，后面的 `INSERT` 才报错。
裸 `executescript()` 不是原子的——**「执行到一半」比「完全没执行」更危险**。

### 3.2 根因修法

- `etl/schema_guard.apply_segment()` 现在把整块 DDL 包进
  `BEGIN IMMEDIATE; … COMMIT;`，任一条语句失败就整块回滚；
  自带 `BEGIN/COMMIT` 的块会被拒绝，避免重复包裹。
- `etl/employment_import.py` 不再裸调 `executescript`，
  改走 `apply_segment(..., allow_data_loss=True)`。
  这里 `allow_data_loss=True` 是**有意**的：导入脚本本来就按 seed 全量重灌 G14。
- `tools/healthcheck.py` 基线补 `ref_employment_indicator >= 15`，
  防止字典被清空后 BB53–BB57 因「表在但空」而集体失去校验力。
- 新增 `tools/test_schema_guard_atomic.py`（7 条断言）：
  坏 SQL 后原表仍在、新表不残留；非空表 DROP 仍被拦；自带事务被拒。

## 4. 验证

```text
导入就业指标 317 条、职业薪酬 11 条、专业去向 15 条
院校指标数：312 / 全国基准：5 / 有画像院校：53
未匹配院校：无
```

- `tools/test_schema_guard_atomic.py`：7/7 通过。
- `tools/healthcheck.py --strict`：160 条断言全部通过。
  BB53（字典外指标码）、BB54（越界）、BB55（宽窄口径串台）、
  BB56（单位不一致）、BB57（同组方向冲突）均为 0。
- AU09 `ref_employment_indicator >= 15` 已接入并通过。

## 5. 仍在的边界

- G-09 仍未完全关闭：38 条索引无 PDF 链接、9 条下载失败（**不是解析失败**）、
  1 份图片型 PDF 已于 2026-12-10 OCR 纳入（见第 6 节）；
  这些学校继续缺就业画像。
- 校友影响力、领域影响力没有权威公开源，本轮未解决。
- G-19 继续保留 `open`——本轮只改善覆盖率与可比性，不伪造「已全覆盖」。
- 考生账号（zjzs.net）只解决**官方招生计划**问题，与就业画像无关；
  本轮不依赖任何登录墙数据。

## 6. 覆盖率修复轮（2026-12-10）

### 6.1 先把故障分类改对

台账写的「10 条解析失败」是错的。逐条复现后，这 10 条全都是**下载失败**
（404×6 / 502×2 / 403×1 / timeout×1），PDF 根本没落地，解析器从未参与。
换解析器多少次都不会有用。

| 失败类型 | 数量 | 重试结果 |
|---|---|---|
| 404（链接已死） | 6 | 中国美院、浙传、浙大、浙师大、越秀、温职院——索引页还在、href 没换，PDF 已删 |
| 502 / 隧道 502 | 2 | 宁大科院、浙水院——持续失败 |
| 403 | 1 | 温州商学院——首次探测 200，短时间反复请求后转为持续 403（限流），不再重试 |
| timeout | 1 | 宁波诺丁汉 2024——**重试即 200**，2,014,996 字节，7 页中文文本层，已恢复 |

新增 `etl/employment_pdf_retry.py`：带 Referer 重试 3 次、http/https 互换、
以及「回索引页重新发现 PDF 链接」。**不去第三方站抓同名报告顶替**——
转载不是官方源。结果 1/10。

### 6.2 图片型 PDF 的 OCR 回退

温州肯恩大学 2024 是唯一 1 份图片型报告：22 页、41.6 MB，
每页 1 张扫描图，`fitz.get_text()` 全页 0 字。
新增 `etl/employment_pdf_ocr.py`：逐页渲染（zoom 2.0）+ RapidOCR，
按中位字高 60% 聚行（不写死像素），只做 NFKC 全角→半角归一，
**不修任何数字**。得 9,714 字，落 TXT。

★ 旧 TXT 是 21 个空行（0 个非空白字符）。
  「文件存在」不等于「有文本」——只看 `exists()` 会跳过它，
  于是 image_pdf 永远停在 image_pdf。跳过条件改为「已有 ≥200 字」。

### 6.3 抽取守卫：百分比列序列被压平

温州肯恩的 OCR 文本里有这种行：

```
就业率90.94%89.00%92.70%87.65%90.61%
```

列名是四个学院 + 合计，90.94 属于**建筑与设计学院**，
抽取器却把它当成 `level_scope=全体` 的就业率。
同理「汉族、少数民族毕业去向落实率分别为92.70%、91.46%」里的 92.70
被当成专科生/本科生落实率。

→ `bad_context()` 新增：值后面紧跟 `%` + ≤3 个非数字字符 + 另一个百分数，
  判为表行/并列分组，不取单值。并补生源地/民族分组守卫。
  候选池 **516 → 442**（剔除 74 条伪值）。

### 6.4 学历作用域两处 bug

- `SCOPE_PATTERNS` 没有「博士生」→「博士生就业率100.00%」被判 `全体`。
  把博士一个人的口径写成全校口径，比漏采更有害。
- `level_scope()` 只要前 15 字有「总体」就返回 `全体` →
  宁波诺丁汉的「境内高考统招本科毕业生去向分析**总体**去向落实率：95.24%」
  被判全体。改为：「总体」同句前 30 字若已有学历词，则是某层次的总体；
  跨句号则不生效。

新增 `tools/test_employment_extract.py` **17 条断言**。

### 6.5 覆盖率与不重建的决定

解析成功 **70 → 72 份**（`ok=72 / no_pdf_link=38 / pdf_error=9`）。

但重生成 `employment_report_seed.json` 只有 281 条，合并手工 seed 20 条为 301 条，
库内却有 317 条：两相对比 **35 行库有 seed 无、19 行 seed 有库无**。
待删的 35 行里明显有来自其他批次/来源的合法值
（宁波诺丁汉 2025 全体就业率 100.0、温州医科大学 2023 研究生落实率 98.25、
浙江科技大学 2025 全体落实率 95.72）——当前候选池只覆盖 72 份报告，
**不能代表库内全部数据的来源**。

`employment_import.py --apply` 会先 `DELETE FROM ref_employment_metric` 再重灌，
直接应用等于静默删掉这 35 行。**本轮不改业务库**，另立 G-19b 追踪可重建性。
新报告（温州肯恩 2024、宁波诺丁汉 2024）的已核验指标只做增量补录候选，
不并入整表重建。

### 6.6 no_pdf_link 专项（2026-12-10）

38 条 `no_pdf_link` 并不是 38 个缺口：

- **9 条是重复索引**。同一学校同一届别已有正文报告入库，华禹另发了一条
  「一图了解」短文。已标 `duplicate_covered`，不再计入欠账。
- **29 条是真缺**。检索官方页后补齐 1 条：嘉兴南湖学院 2025
  （校方智慧就业平台直连 PDF，87 页 / 53,704 字）。

现状：`ok=73 / no_pdf_link=28 / pdf_error=9 / duplicate_covered=9`。

新增 `etl/employment_official_collect.py`，输入 `data/employment/official_urls.json`
（人工/检索确认的**官方 URL**），规则：

1. **默认只收 edu.cn 官方域**；唯一例外是用户裁定的 `*.jysd.com`
   校方就业平台，且必须由 `verify_via` 指定的校方官网实际链接指向
   （见 §6.7）。不拿第三方转载顶替。
2. PDF 优先；无 PDF 才考虑长图——图片必须 ≥600×600 且 OCR ≥200 字，
   二维码、logo、横幅一律排除（实测浙工商官方页 13 张图全是二维码/装饰）。
3. 扩展名可能不在 href 而在**锚文本**里（浙江特殊教育职业学院的
   `/system/_content/download.jsp?...`），必须两种都认。
4. 同一 URL 重试 3 次（实测同一 PDF 前两次 URLError、第三次成功）。

**华禹的「一图了解」文章本身是空壳**：只有标题和来源，无图无链，二跳不可达。
已探明的其他卡点写回 status：

| 源 | 卡点 |
|---|---|
| 浙江特殊教育职业学院 2024 | 官方 PDF 附件下载需图形验证码 → 人工 |
| 浙江艺术职业学院 2025 | 正文由 `uParse('.aContent')` 动态渲染，静态 HTML 无附件 → 浏览器 |
| 浙江工商大学 2024/2025 | 官方页只有二维码与装饰图 |
| 湖州学院 / 宁波职业技术大学 | 报告在 `*.jysd.com`，已按 §6.7 校方官网核验后补齐 |
| 浙江同济 2025 | 报告在 `zjtongji.jysd.com`，但校方官网实际指向 `zjtongj.zhihui.jiuyeqiao.cn` → jysd 子域**未通过官网核验，拒收** |
| 温州理工 2025 | 报告其实在 `jy.wzut.edu.cn`（edu.cn），已按 §6.8 补齐 |

### 6.7 jysd 校方就业平台：官网核验后的有条件接入

用户裁定：`*.jysd.com` **可以用，但必须校方官网可验证**。实现为
`verify_jysd(entry)`：manifest 必须给出 `verify_via`（学校 edu.cn 官网页面），
抓到该页面并找到对应 jysd 主机名才放行；只看域名相似一律拒收。

本轮核验通过两校：

- 湖州学院：`https://www.zjhzu.edu.cn/` 首页有「就业创业 → zjhzu.jysd.com」。
- 宁波职业技术大学：`https://www.nbpt.edu.cn/main.htm` 首页有「就业网 → nbpu.jysd.com」。

补链过程又暴露三种「抓到页 ≠ 抓到正文/附件」的失效：

1. jysd 正文藏在 `Base64.decode(unzip("..."))` 里，静态 HTML 只能看到
   loading 动画。新增 `expand_embedded()` 解压 + base64 解码后才看到附件。
2. 宁波职大的附件是 pdf.js 的 iframe：`viewer.html?file=/attachment/....pdf`。
   只认 `.pdf` 扩展名会把整份报告漏掉；现在解析 `?file=` 并回到真 PDF，
   且**不允许该参数绕过域名白名单**。
3. 湖州学院 PDF 路径含中文和括号，`urllib` 不转义直接抛
   `UnicodeEncodeError`。新增 `fetchable()` 只 percent-encode 非 ASCII
   路径/查询，括号保持原样。

结果：湖州学院 2025（19 页 / 7,246 字）、宁波职业技术大学 2025
（20 页 / 10,503 字）均落库。状态变为
`ok=75 / no_pdf_link=26 / pdf_error=9 / duplicate_covered=9`。

重抽候选时又发现一类静默错配：`省内就业城市：湖州市（28.82%）`
是**市内分项**，旧抽取器把它和同报告的全省占比 82.55% 都写成
`region_zhejiang_share`。现按「标签与数值之间出现『城市』即弃」处理，
候选池 458 → 441（去掉 17 条同类伪值；全省占比保留）。
新增 `tools/test_employment_official_collect.py` 12 条断言，
`tools/test_employment_extract.py` 增至 19 条，`healthcheck --strict` 全绿。
（以上为**两校刚补齐时**的中间数，最终数见 §6.8。）
G-19b 仍保持 open：候选池可重建性尚未解决，本轮同样**不动业务库**。

### 6.8 官方页二次扩面：图片 PDF、长图与正文页（同日）

在已核验的 jysd 通道之外，又用 `official_urls.json` 补到 6 份报告：

| 学校/年份 | 载体 | 结果 |
|---|---|---|
| 温州理工学院 2025 | `jy.wzut.edu.cn` PDF | 13 页 / 4,538 字 |
| 温州肯恩大学 2025 | `career.wku.edu.cn` **图片型 PDF** | 逐页 OCR 5 页 / 5,749 字 |
| 杭州电子科技大学 2024 | 校方新闻**正文页本身** | 9,922 字 |
| 杭州电子科技大学 2025 | pdf.js 压缩内嵌的**长图** | 940×16,383 / 2,891 字 |
| 浙江越秀外国语学院 2025 | `job.zyufl.edu.cn` PDF | 7 页 / 3,320 字 |
| 杭州电子科技大学信息工程学院 2024 | `hziee.edu.cn` PDF | 13 页 / 5,307 字 |

采集器相应补了三种回退：

1. **图片型 PDF**：文本层 <200 字时调用 `employment_pdf_ocr.py`
   的逐页渲染 + OCR，保留 `ocr_pages`；不修数字。
2. **文章正文页**：没有附件时，去脚本/标签后要求 ≥200 字且含
   「就业」+「落实率/就业率/深造率」才收，避免把导航页写成报告。
3. **`ensure_ocr()`**：OCR 实例延迟创建，图片型 PDF 与页内长图共用；
   修复长图路径漏初始化导致的 `NoneType is not callable`。

浙江师范大学 2024 的 `career.zjnu.edu.cn/news/view/aid/420434/...`
实抓结果是「数据不存在或已过期」，保持 `no_pdf_link` 并写 `official_probe`。
浙江同济 2025 的 `zjtongji.jysd.com` **未通过官网核验**（官网指向的是
`zjtongj.zhihui.jiuyeqiao.cn`），按用户裁定拒收，不拿第三方转载顶替。

抽取正确性又修五处：

- `省内就业城市` 与 `占省内就业总数` 都是省内分项，不是全省占比；
- 学院/专业排名里的「较高的学院（97.76%）」不是全校落实率；
- 「特色班成电班升学率 46.88%」不是全校/全本科升学率；
- 「普本」归入本科生口径；
- 「本科…硕士…博士45人）**总体**落实率 94.79%」是全校口径，
  不能因为前面列了学历词就判成博士生。

中间状态：`ok=81 / no_pdf_link=20 / pdf_error=9 / duplicate_covered=9`；
候选池 453 条。（最终数见 §6.9。）
回归：`test_employment_official_collect.py` **16 条**、
`test_employment_extract.py` **25 条**、`healthcheck --strict` 全绿。
快照 `data/snapshots/gaokao_20261210_134222_g19_official_recovery_round2_done.db`。
G-19b 仍 open，业务库 `ref_employment_metric` 本轮仍未改动。

### 6.9 最后 20 条收口（同日续）

**先修一个更隐蔽的错挂**：采集器按 `(school, grad_year)` 建索引字典，
同校同年多条索引时后者覆盖前者——杭电 2024/2025 的校级报告被挂到了
「会计学院报告」「圣光机学院报告」两行上，标题溯源全错。
改为 `pick_status()`：manifest 可给 `index_url` 精确命中；没给时
要求该键唯一，二义直接拒收。已把两行错挂回校级索引，原行标
`duplicate_covered`；`duplicate_covered` 因此 9 → 11。

又补 5 份：

| 学校/年份 | 载体 | 结果 |
|---|---|---|
| 杭州职业技术学院 2023 | `jy.hzvtc.edu.cn` PDF | 83 页 / 39,666 字 |
| 杭州师范大学 2023 | 校方新闻正文（非完整报告） | 1,429 字 / 4 条指标 |
| 温州医科大学 2024 | 校方校友网长图图鉴 | 686×10,000 / 2,312 字 |
| 浙江财经大学东方学院 2025 | 校方学工部通知（非完整报告） | 1,546 字 / 1 条指标 |
| 浙江艺术职业学院 2025 | pdf.js 压缩内嵌 PDF | 13 页 / 3,960 字 |

后者的旧 `official_probe` 写的是「uParse 动态渲染需浏览器」，其实正文
仍是 `Base64.decode(unzip(...))`，解压后就是 `viewer.html?file=...pdf`——
加 pdf.js 解析后**不用浏览器**也能拿到。

抽取又修两处：

- 「均保持在 98% 以上」「近三届均在 94.04% 及以上」是趋势下限，不是
  某一届的确定值。判据只看 `pre`/标签到数值的 `gap`，避免把同段里的
  正当年度值（如「其中 2023 届本科 77.54%」）一并误杀。
- 「学校 2024 届毕业生…落实率 95.67% 本科 95.09% 硕士…」是全口径总数，
  不能被前面列举人数的「博士毕业生 125 人」带偏。

最终状态：`ok=86 / no_pdf_link=13 / pdf_error=9 / duplicate_covered=11`；
候选池 459 条。剩余 13 条均已写 `official_probe`：多数是华禹
「一图了解」空壳、仅校方微信公众号/第三方转载而无 edu.cn 原文；
浙江同济 jysd 未过官网核验；浙江工商官方页只有装饰图；浙江师大原文
已过期；浙江特殊教育附件需图形验证码（人工）。
回归 **20 + 27 条**，`healthcheck --strict` 全绿。
快照 `data/snapshots/gaokao_20261210_140213_g19_last20_closure_done.db`。
G-19b 仍 open，业务库 `ref_employment_metric` 始终未改动。


## 7. 关联

- 字典归一：`docs/架构设计/31-就业指标字典归一.md`
- 踩坑 #69：DDL 半截执行（见 `19-踩坑清单.md`）
- 快照：事故前自动快照由 `apply_segment` 生成于 `data/snapshots/`；
  完成快照 `data/snapshots/gaokao_20261209_123123_g09_employment_expand_done.db`
