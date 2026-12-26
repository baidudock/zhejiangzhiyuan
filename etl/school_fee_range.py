"""G-05 学费 / 学制 / 办学地点：校级区间与专业级回填（幂等）。

## 这个脚本解决什么

`core_program.tuition` 的语义是「**该专业**的学费」，但库内只有 460/24,823（1.86%）
有值。章程里确实有学费，可它是**校级多档**——一校 1~26 个金额，分别对应普通类 /
艺术类 / 中外合作，**没有专业归属**。直接回填就是把校级值冒充专业值。

因此分两条路，绝不混在一个列里：

1. **校级区间** → `school_fee_range`（本脚本产出），导出时标「校级区间」。
2. **专业级** → 只有 `school_plan_item` 有逐专业的 tuition/duration，
   回填 `core_program`（22 校 / 2026，覆盖率约 3%，如实记录）。

## ★ 金额清洗不是可选项

原始 `charter_clause` 里 category='tuition' 共 4,286 条，其中 **1,605 条（37%）
根本不是学费**：

    「国家奖学金 10000 元/年」「省政府奖学金 6000 元/年」
    「住宿费 1200 元/年」「生源地助学贷款最高 20000 元/年」
    「暖气费 100 元/年」「军训服装费 200 元/年」「澳大利亚生活费 194000 元/年」

它们全都带「元/年」，被学费正则 `(\\d{3,6})\\s*元\\s*/\\s*(?:年|学年)` 一并收走。
不清洗的后果：某校学费区间变成「300–5000」，家长会以为学费 300 元。

清洗方法（不能用「句中是否含奖学金」一刀切，会误杀混句）：
    定位金额在原文中的**真实字符位置**，再问「这个金额**属于哪一项**」。
    逐金额判断，而不是逐句判断 —— 「学费 5000 元/年，奖学金最高 10000 元/年」
    必须保留 5000、剔除 10000。判定分五级（就近标签 / 宿舍标记 / 表头列位 /
    向前继承 / 旧窗口法兜底），详见模块内「金额归属判定」注释。

## 办学地点

`charter_clause` 的 campus 条款 3,180 条**全是通讯地址**
（「湖南省衡阳市珠晖区三环东路南9号…招生就业指导处…电话0734-…」），
直接当「校区」导出会误导。本脚本剥掉电话/邮编/邮箱后提取省 + 市 + 校区名，
落 `school_location`。提取不出城市就留 NULL —— 不猜。

## ★ 第二来源：章程原文直接抽取（2026-12-13）

`charter_clause` 的 tuition 只有「金额+元+/年」一种形态，导致 1,259 个
「有章程、有学费正文」的院校一条都没有。真实写法主流是另外三种：

    「每学年6000元」（单位前置，人大/北交大/北工大）
    「每生每学年5100元」（长春师范高专）
    「文科类专业 4700元」（裸数字，盐城幼师）
    以及**逐专业学费表**（256 份章程 / 11,290 行，单元格是裸数字「5000」）

因此本脚本在 `charter_clause` 之外增加第二来源，直接读章程 HTML：

    `etl/charter_fee_table.py`  —— 逐专业学费表 → 专业级 + 校级区间
    `etl/charter_fee_prose.py`  —— 散文三种形态 → 校级区间

★ 为什么不写回 `charter_clause`：那要重跑 `etl/reextract_charters.py`，
  会重算 17,000+ 条**全部**类别（体检/性别/语种…），回归面过大。
  而 `school_fee_range` 本来就是每次**全量重建**，在消费侧扩展即可幂等生效。

口径优先级：`charter_clause`（已清洗）> 章程表格 > 章程散文。
`school_fee_range.source` 记录实际来源，便于审计追溯。

用法：
    python etl/school_fee_range.py            # 干跑，只打印统计
    python etl/school_fee_range.py --apply    # 写库
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DB = ROOT / "data" / "gaokao.db"

# 金额定位：千分位（200,000 / 149 985）与裸数字（5000）都要能抓。
# ★ 千分位分支必须带 `(?!\d)`：否则「学制 3 年 + 学费 14900 元」里的
#   「3 149」会被当成一个千分位金额，真正的 14900 反而定位不到
#   （实测海南某校「… 3 14900元/年 1800元/年」→ 14900 unlocated）。
_AMOUNT = re.compile(r"\d{1,3}(?:[,\s]\d{3})+(?!\d)|\d{3,6}(?!\d)")

# ★ 窗口内出现这些词 → 该金额不是学费。
#   「资助」「奖励」是奖学金/助学金的特征词；「住宿」「暖气」「空调」「服装」
#   「代收」「军训」「卧具」是杂费；「生活费」是境外段的生活成本（广西财经学院
#   曾把「澳大利亚生活费 194000 元/年」当学费收进来）。
_NOT_TUITION = re.compile(
    r"奖学金|助学金|奖励|资助|补助|补贴|减免|助学贷款|贷款|勤工|"
    r"住宿|书本|教材|押金|报名费|体检费|保险|军训|卧具|公寓费|"
    r"暖气|空调|服装|代收|代管|服务性收费|生活费"
)

# ---------------------------------------------------------------------------
# ★ 金额归属判定：就近标签 + 段内继承（G-11c 修复）
#
# 为什么不能用「金额前后 N 字窗口里出现关键词就剔除」
# ----------------------------------------------------------
# 窗口法的判据是「附近有没有坏词」，它回答不了「这个金额**属于哪一项**」。
# 典型反例（西藏职业技术学院 2025 第十七条，OCR 恢复出来的原文）：
#
#     不收取学费及住宿费：非免补专业，学费2800元/学年/人、住宿费800元/学年/人。
#
# 2800 的前置 28 字窗口里含「住宿费」（来自前半句「不收取学费及住宿费」），
# 于是 2800 被判成住宿费 → 丢掉；800 也被丢掉 → 这所学校**一条学费都没有**。
#
# 正确问法是「就近的**标签**是哪个」：
#   2800 前面最近的标签是「学费」 → 是学费；
#   800 前面最近的标签是「住宿费」 → 不是学费。
#
# ★ 但「就近」必须限定为**向前**就近（沿分隔符向前继承），
#   不能是「左右哪个更近用哪个」。后者在两类真实语料上会判反：
#
#   (1) 费用**表格**（表头在前面，一行多个金额）：
#       「录取批次 招生专业 学费 住宿费 … 治安学… 4100元/年 1100元/年（6人间） 1200元/年（4人间）」
#       「学费」「住宿费」两个表头挨在一起，**都在金额左边**，
#       但「住宿费」离 4100 更近 → 就近法会把学费 4100 判成住宿费。
#       正确做法：识别出这是**表头 + 数据行**的结构，按**列位**判定
#       （第 1 个金额列 = 学费列，其后是住宿费列）。
#
#   (2) **列表**式正文（「学费： 运动训练专业 3100元/年 … 住宿费：800元/年」）：
#       金额 3100 的**后面**才出现「住宿费」标签，
#       就近法选了右边的「住宿费」→ 学费被丢掉。
#       正确做法：沿分隔符**向前继承**，标签在金额左边才算数。
#
# 判定算法（**从强到弱**，先命中先返回）
# --------
# ① 紧邻左侧限定词里有明确排除信号（「8人间600元」「公寓管理费600元」）→ drop
# ② 紧邻左侧限定词里有明确学费信号（「医学类专业6000元」）→ keep
# ③ 金额**右侧**紧邻宿舍标记（「600元/学年（6人间）」）→ drop
# ④ **表头 + 数据行**结构 → 按列位判定（第 k 个金额归属第 k 个表头标签）
# ⑤ 沿分隔符**向前**继承最近标签；段内标签只认**左边**的 → keep / drop
# ⑥ 全程找不到标签 → 回退旧窗口法（保守：宁可漏）。
#
# ★ 精度优先（踩坑 #55）：本判据只影响**校级区间**（展示用），
#   不影响专业级学费，更不会把奖助金额写成学费。
# ---------------------------------------------------------------------------

# 段分隔符：顿号/逗号/分号/句号/冒号。
_AMOUNT_SEP = re.compile(r"[、，,；;。：:]")

# 学费标签。「学费」后面紧跟「减免/补偿/补助/补贴」时，它修饰的是**减免额**
# 而不是学费金额 —— 必须判成排除类。
_LABEL_TUITION = re.compile(r"学费(?![减免补偿补助补贴])")

# 排除标签：各类杂费与奖助。
_LABEL_EXCLUDE = re.compile(
    r"住宿费|书本费|教材费|公寓费|公寓管理费|暖气费|空调费|服装费|军训费|"
    r"卧具费|生活费用|押金|报名费|体检费|保险费|"
    r"奖学金|助学金|助学贷款|生源地信用助学贷款|勤工助学|"
    r"减免|补偿|补助|补贴|奖励"
)

# 「学费和住宿费」这类**并列复合标签**中间的连接词。
_COMPOUND_JOIN = re.compile(r"^[和及与或、，,]?\s*$")

# 金额**紧邻左侧**的限定词（标点之间那一小段）里的排除信号。
# ★ 不能用单字「奖/助/贷」：它们会命中**专业名**（「助产学」「奖学金」里的
#   「奖」）——实测「助产学等3个专业为5000元/学年」里的学费 5000 被误杀。
#   一律用**完整词组**。
_NEAR_EXCLUDE = re.compile(
    r"人间|宿舍|公寓|住宿|奖学金|助学金|助学贷款|助学|贷款|勤工|生活|保险|"
    r"押金|报名|体检|军训|卧具|暖气|空调|服装|书本|教材|书费|"
    r"减免|补偿|补助|补贴|奖励"
)
# 金额紧邻左侧的**学费信号**。
# ★ 不能包含「本科/专科/高职」：它们在「全日制本专科生最高20000元/年」里
#   指的是**学生层次**，不是学费的项目分类 —— 会被当成「学费限定词」
#   把助学贷款额度误收成学费（实测云南交通职业技术大学等 6 校）。
_NEAR_TUITION = re.compile(
    r"学费|专业|艺术类|普通类|中外合作|硕士|研究生|普通本科|普通专科"
)
# ★ 「最高/限额/不超过」这类词说明该金额是**上限**，不是价格本身。
#   助学金/贷款额度/补偿标准都是这个形态（「最高20000元/年」）。
#   命中时**不得**用它来判定「这是学费」，但也不能因此判死 ——
#   真正的学费也可能写成「学费最高不超过22000元/年」，那要靠左边的
#   「学费」标签来定（见 ⑤ 向前继承）。
_NEAR_CAP = re.compile(r"最高|限额|不超过|不高于|上限|封顶|最多|不超")
# ★ 「学费语境」：说明这一段在讲**收费/学费**本身。
#   用于「收费标准…最高为20000元/年/生」这种**学费上限**的判定 ——
#   它与「助学贷款最高20000元/年」的区别就在这里。
_TUITION_CONTEXT = re.compile(r"学费|收费标准|学费标准|培养费|学杂费")
# ★ 明确的**学费**二字（「收费标准」是泛称，不能盖过「住宿条件」）。
_TUITION_EXPLICIT = re.compile(r"学费|学杂费")
# ★ **资助语境**：金额是奖助/资助的额度，不是学费。
#   与「上限词」组合时用来区分「学费上限」与「资助上限」：
#     「按实际应缴纳学费金额进行资助，最高不超过6000元/学年」→ 资助上限（drop）
#     「学费：最高不超过6000元/年」→ 学费上限（keep）
_AID_CONTEXT = re.compile(r"资助|补助|奖励|助学金|奖学金|减免|补偿|代偿|贷款|全免|半免")
# ★ **住宿语境**：说明金额是住宿相关（住宿费按条件分档的上限）。
_DORM_CONTEXT = re.compile(r"住宿|公寓|宿舍")
# ★ 金额**右侧**的奖助标签：「…1000元/年的专业奖学金」——
#   与右侧「住宿费」不同，奖助标签是**对前面这个金额的注解**，
#   不是下一个项目的表头 → 该金额是奖助金额（drop）。
_AWARD_RIGHT = re.compile(r"奖学金|助学金|励志\s*奖学金|补助|奖励金")
# 金额**紧邻右侧**（到下一个分隔符为止）的宿舍信号。
_POST_DORM = re.compile(r"人间|宿舍|公寓")

# ★ 表头识别：费用表格的表头行。
#   贵州警察学院：「录取批次 招生专业 学费 住宿费 提前录取本科…」
#   三亚学院：「序号 专业名称 学制 学费 住宿费 1 酒店管理与数字化运营 3 14900元/年 1800元/年」
#   两个标签**相邻且中间无金额** → 这是一组**列头**，后面的金额按**列位**归属。
_HEADER_LABEL = re.compile(r"学费|住宿费|书本费|教材费|公寓费")

# 学费合理区间。下限 2000 元：公办专科最低约 2500，2000 以下基本是杂费漏网。
# 上限 300000 元：中外合作境外段（如 212000、225000）已接近天花板。
FEE_MIN, FEE_MAX = 2000, 300000

# 联系方式噪声：地址条款里混着电话/邮编/邮箱/网址，必须剥掉再提省市。
_CONTACT = [
    re.compile(r"(?:邮政)?编\s*码\s*[:：]?\s*\d{6}"),
    re.compile(r"(?:咨询|联系|招生|监督|举报)?\s*(?:电话|传真)\s*[:：]?\s*[\d\-－—、，,/\s()（）]{5,}"),
    re.compile(r"E-?mail\s*[:：]?\s*\S+", re.I),
    re.compile(r"https?://\S+|www\.\S+", re.I),
    re.compile(r"(?:招生|就业)(?:就业)?(?:指导)?(?:处|办|办公室|科)"),
    re.compile(r"QQ\s*[:：]?\s*\d+", re.I),
    re.compile(r"微信公众号\s*[:：]?\s*\S*"),
]

PROVINCES = (
    "北京", "天津", "河北", "山西", "内蒙古", "辽宁", "吉林", "黑龙江", "上海",
    "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南",
    "广东", "广西", "海南", "重庆", "四川", "贵州", "云南", "西藏", "陕西",
    "甘肃", "青海", "宁夏", "新疆", "香港", "澳门", "台湾",
)
_MUNICIPALITY = {"北京", "天津", "上海", "重庆"}
_PROV_FULL_RX_SUFFIX = (
    r"(?:壮族自治区|回族自治区|维吾尔自治区|特别行政区|自治区|省|市)"
)
# 裸省名前的合法边界（开头、地址标签、序号点或标点/介词），防止从路名/校名中段起切省份
_PROV_BARE_PREFIX = re.compile(
    r"(?:校址|地址|办学地点|办学地址|学校地址|通讯地址|联系地址|注册地址|所在省|"
    r"[:：，,．.（(「【、;；－—]|位于|坐落于|地处|本部|校区|中国)$"
)
# 直辖市裸省必须后接本市区县名（排除「北京航空航天大学」这类校名前缀里的「北京」）
_MUNI_DISTRICTS = {
    "北京": ("东城", "西城", "朝阳", "丰台", "石景山", "海淀", "门头沟", "房山",
             "通州", "顺义", "昌平", "大兴", "怀柔", "平谷", "密云", "延庆"),
    "天津": ("和平", "河东", "河西", "南开", "红桥", "滨海", "东丽", "西青",
             "津南", "北辰", "武清", "宝坻", "宁河", "静海", "蓟州"),
    "上海": ("黄浦", "徐汇", "长宁", "静安", "普陀", "虹口", "杨浦", "闵行",
             "宝山", "嘉定", "浦东", "金山", "松江", "青浦", "奉贤", "崇明"),
    "重庆": ("渝中", "江北", "南岸", "九龙坡", "沙坪坝", "大渡口", "渝北",
             "巴南", "北碚", "涪陵", "万州", "长寿", "江津", "合川"),
}
# 港澳台裸省后紧跟这些字，多为路名（如「香港路」「澳门路」），不当省份
_PROV_ROAD_NEXT = frozenset("路街道巷桥弄")


def _match_province(compact: str) -> tuple[str | None, int]:
    """在已去空格/联系方式的文本里定位省份，返回 (省份短名, 省份片段结束位置)。

    规则（2026-12-26 修复路名/校名前缀误抽）：
      1. 强候选：省短名 + 行政区后缀（如「河北省」「北京市」「宁夏回族自治区」）；
      2. 弱候选：无后缀裸省名，但必须位于地址开头/标签/分隔符之后，且
         - 普通省：紧跟该省下辖城市名（如「宁夏银川」「校址浙江杭州」），或
         - 直辖市/港澳台：下一字不是路名用字（排除「北京路」「上海路」）；
      3. 全部候选统一按「出现位置最靠前」优先，同位置带后缀全称优先、匹配更长者优先。
         原实现按省份字符串长度循环 find()，既会把「贺兰山西路」里的「山西」当省，
         也会把「北京航空航天大学…校址浙江杭州」里的校名「北京」当省。
    """
    from etl import city_province  # 延迟导入避免顶层循环依赖；纯静态表无副作用

    candidates: list[tuple[int, int, str, bool]] = []
    for p in PROVINCES:
        for m in re.finditer(re.escape(p) + _PROV_FULL_RX_SUFFIX, compact):
            candidates.append((m.start(), m.end(), p, True))
        for m in re.finditer(re.escape(p), compact):
            i, e = m.start(), m.end()
            rest = compact[e:]
            if i > 60:
                continue
            if i > 0 and not _PROV_BARE_PREFIX.search(compact[max(0, i - 16):i]):
                continue
            if p in _MUNICIPALITY:
                if not any(rest.startswith(d) for d in _MUNI_DISTRICTS[p]):
                    continue
                candidates.append((i, e, p, False))
            elif p in ("香港", "澳门", "台湾"):
                if rest and rest[0] in _PROV_ROAD_NEXT:
                    continue
                candidates.append((i, e, p, False))
            elif city_province.starts_with_city_of(p, rest):
                candidates.append((i, e, p, False))

    if not candidates:
        return None, 0
    candidates.sort(key=lambda t: (t[0], not t[3], -(t[1] - t[0])))
    _, end, prov, _ = candidates[0]
    return prov, end

_CITY = re.compile(r"([\u4e00-\u9fa5]{2,6}?市)")
_CAMPUS = re.compile(r"([\u4e00-\u9fa5]{2,10}?校区)")
# 省份后面紧跟的行政区后缀，定位城市时要先切掉，
# 否则「安徽省芜湖市」会被 `[\u4e00-\u9fa5]{2,6}市` 整段吃成市名。
_PROV_SUFFIX = re.compile(r"^(?:省|市|自治区|特别行政区|壮族自治区|回族自治区|维吾尔自治区)")
# 省份与市之间还可能夹着自治州/示范区：「吉林省延边朝鲜族自治州延吉市」
# 「山西省综合改革示范区太原市」——不剥掉，市名会带上前缀。
_BETWEEN = re.compile(r"^[\u4e00-\u9fa5]{2,10}?(?:自治州|自治县|地区|示范区|新区|开发区)")
# 市名首字若为这些介词/趋向字且余下是已知城市（如「由上海市对口帮扶」），属正文叙述而非办学地址
_CITY_PARTICLES = frozenset("由在自于从赴至到往离距")
# `_BETWEEN` 切掉自治州/地区后，下一段开头可能残留「州」「地区」（如「州库尔勒市」「地区漠河市」）
_CITY_ADMIN_LEAD = re.compile(r"^(?:地区|自治州|州|盟|旗)")
_KNOWN_MUNI_CITY = frozenset(p + "市" for p in _MUNICIPALITY)


def _looks_like_city(name: str) -> bool:
    """判断字符串是否像合法城市名（只查静态表，不做模糊猜测）。"""
    if not name or len(name) < 2:
        return False
    if name in _KNOWN_MUNI_CITY:
        return True
    from etl import city_province
    return bool(city_province.to_province(name))


def _clean_city(city: str | None) -> str | None:
    """清理城市名夹带的省份前缀（「新疆伊宁市」→「伊宁市」）与行政区残留（「州库尔勒市」→「库尔勒市」）。"""
    if not city:
        return city
    for p in sorted(PROVINCES, key=len, reverse=True):
        if city.startswith(p) and len(city) - len(p) >= 3 and not (p in _MUNICIPALITY and city == p + "市"):
            city = city[len(p):]
            break
    m = _CITY_ADMIN_LEAD.match(city)
    if m and len(city) - m.end() >= 3:
        city = city[m.end():]
    return city


def _search_city(text: str) -> str | None:
    for m in _CITY.finditer(text):
        g = m.group(1)
        # 「由上海市全方位对口帮扶」这类正文：首字为介词且余下是已知城市 → 放弃，不把正文当办学城市
        if len(g) >= 3 and g[0] in _CITY_PARTICLES and _looks_like_city(g[1:]):
            return None
        return _clean_city(g)
    return None


# ---------------------------------------------------------------------------
# 金额清洗
# ---------------------------------------------------------------------------
def locate_amount(raw: str, value: str) -> tuple[int, int] | None:
    """找出 `value` 在 `raw` 中的真实位置。

    必须按数字逐个比对，不能用 `raw.find(value)` —— 千分位写法（200,000）
    与规范化后的 value（200000）字面不同，且 `find` 会命中「3000」里的「300」。

    ★ 但也不能只靠 `_AMOUNT` 扫一遍：该正则的千分位分支是
      `\\d{1,3}(?:[,\\s]\\d{3})+`，遇到「… 3 14900元/年」（学制 3 年 + 学费 14900）
      会把「3 149」当成一个金额，于是真正的 14900 **定位不到**。
      所以这里改成：**以 value 的字面为锚**（允许千分位/空格写法），
      再校验两侧不是数字，避免命中「14900」里的「4900」。
    """
    txt = raw or ""
    if not value:
        return None
    # 字面量（可能带千分位）逐个比对。
    for m in _AMOUNT.finditer(txt):
        if m.group(0).replace(",", "").replace(" ", "") != value:
            continue
        # 校验：金额前后不能再接数字（避免「14900」被切成「4900」）。
        if m.start() > 0 and txt[m.start() - 1].isdigit():
            continue
        if m.end() < len(txt) and txt[m.end()].isdigit():
            continue
        return m.start(), m.end()
    return None


def _labels_in(seg: str) -> list[tuple[int, int, str]]:
    """返回段内所有标签 [(start, end, kind)]，按位置排序。

    「学费和住宿费」是**复合标签**（并列），它统领后面整串金额 ——
    后面跟着的金额既可能是学费也可能是住宿费（「1.学费和住宿费收取标准…
    按专业不同分别为5000、9500、9800元/年/生」三个都是学费）。
    因此复合标签记为 **'tuition'**（含学费语义），不能记成 'exclude'。
    """
    out: list[tuple[int, int, str]] = []
    for m in _LABEL_TUITION.finditer(seg):
        out.append((m.start(), m.end(), "tuition"))
    for m in _LABEL_EXCLUDE.finditer(seg):
        out.append((m.start(), m.end(), "exclude"))
    out.sort()
    # 复合标签（「学费和住宿费」）：把排除标签**提升**为学费语义。
    for i, (a, b, kind) in enumerate(out):
        if kind != "exclude":
            continue
        for a2, b2, k2 in out:
            if k2 != "tuition":
                continue
            # 两个标签**相邻**（学费在前、排除在后），中间只隔着连接词。
            if not (a2 < a):
                continue
            between = seg[b2:a]
            if not re.fullmatch(r"[和及与或、，,／/\s]*", between):
                continue
            out[i] = (a, b, "tuition")
            break
    return sorted(out)


def _near_qualifier(txt: str, s: int) -> str:
    """取金额**紧邻左侧**的限定词：到上一个分隔符为止的那一小段。"""
    i = s
    while i > 0:
        ch = txt[i - 1]
        if _AMOUNT_SEP.match(ch) or ch.isspace() or ch in "（）()【】[]《》":
            break
        i -= 1
    return txt[i:s]


def _compound_label(q: str) -> bool:
    """判断一段话里是不是「学费和住宿费」这种**并列复合标签**。

    「学费和住宿费」同时含学费标签和排除标签，但它**统领**后面整串金额 ——
    不能因为含「住宿费」就把整段判成排除（实测沈阳职业技术学院：
    「1.学费和住宿费收取标准…按专业不同分别为5000、9500、9800元/年/生」，
    三个金额都是学费）。

    判据：学费标签与排除标签**相邻**，中间只隔连接词/标点
    （「和」「及」「与」「或」「、」「，」…），没有别的实词。
    """
    t = _LABEL_TUITION.search(q)
    if not t:
        return False
    e = _LABEL_EXCLUDE.search(q)
    if not e:
        return False
    if t.end() <= e.start():
        between = q[t.end():e.start()]
    else:
        between = q[e.end():t.start()]
    # 中间只允许连接词与标点（可为空 → 直接相邻）。
    return not re.search(r"[\u4e00-\u9fa5A-Za-z0-9]", between) or bool(
        re.fullmatch(r"[和及与或、，,／/\s]*", between)
    )


def _cap_verdict(txt: str, s: int) -> str:
    """判定「上限型金额」是不是学费。

    「最高/限额/不超过」类金额必须区分它**上限的是什么**：
      · 学费上限   → keep
        「标准按所学专业的收费标准执行，最高为20000元/年/生」
        「学费：最高不超过6000元/年」
      · 资助上限   → drop
        「按实际应缴纳学费金额进行资助，最高不超过6000元/学年」
        「全日制本专科生最高20000元/年」（助学贷款额度）
        「全免金额不超过8000元/学年」（学费减免）
      · 住宿上限   → drop
        「根据住宿条件不同收费标准不等，最高不超过1500元/学年」

    判据（**从强到弱**）：
      ① 奖助/资助语境 → drop（资助语境压过一切）
      ② 出现**明确的「学费」** → keep（它就是学费上限）
      ③ 出现**住宿**语境 → drop
         （「根据住宿条件不同**收费标准**不等」——「收费标准」是泛称，
           不能盖过前面的「住宿条件」）
      ④ 只有泛称「收费标准/学费标准」→ keep
      ⑤ 什么都没有 → drop（宁可漏）
    """
    head = txt[:s]
    if _AID_CONTEXT.search(head):
        return "drop"
    if _TUITION_EXPLICIT.search(head):
        return "keep"
    if _DORM_CONTEXT.search(head):
        return "drop"
    return "keep" if _TUITION_CONTEXT.search(head) else "drop"


def _run_qualifier(txt: str, s: int) -> str:
    """取**紧邻上一金额**共享的限定词（同一串金额的统领语）。

    有些清单是「一个统领语 + 一串金额」的形态：
        「按专业不同分别为5000元/年/生、9500元/年/生、9800元/年/生；」
        三个金额共享统领语「按专业不同分别为」，但**中间隔着逗号**，
        逐金额取「紧邻左侧」只能拿到空串 → 全部落到旧窗口法。

    ★ 范围必须**极窄**：只看「上一个金额结束」到「本金额开始」这一段，
      并且要求这一段里**不含任何费用标签**（住宿费/书费…）——
      否则「学费：…18000元 2.住宿费：1100元」里的 1100 会继承到前面的
      「学费」语境被误判（实测贵州水利水电职业技术学院）。

    ★ 统领语还必须**自带学费语境**（含「学费」/「收费标准」…），
      且**不含**奖助/住宿等排除词 —— 宁可漏，不可把奖助金额收成学费。
    """
    ams = [(m.start(), m.end()) for m in _AMOUNT.finditer(txt)]
    idx = next((i for i, (a, b) in enumerate(ams) if a <= s < b), None)
    if idx is None or idx == 0:
        return ""
    prev_end = ams[idx - 1][1]
    gap = txt[prev_end:s]
    if not gap.strip():
        return ""
    # 间隔里出现费用标签 → 已换类别，不继承。
    if _LABEL_EXCLUDE.search(gap) or _LABEL_TUITION.search(gap):
        return ""
    # 间隔必须短（统领语一般 ≤ 30 字），否则不是统领语。
    if len(gap) > 30:
        return ""
    # 统领语要在**上一个金额之前**才有意义 → 再往前找一小段。
    # ★ 遇到**排除标签**就停：标签左边的内容才是统领语。
    #   但「学费和住宿费」这种**复合标签**不能一刀切 —— 它同时含学费与排除，
    #   且统领整串金额（见 _compound_label）。
    head_start = prev_end
    for m in reversed(list(_LABEL_EXCLUDE.finditer(txt[:prev_end]))):
        if head_start - m.end() <= 60:
            # 若这是一个「学费X排除」的复合标签，就把 head_start 退到**学费**之前，
            # 让「学费」语境保留下来。
            ctx = txt[max(0, m.start() - 12):m.end()]
            if _LABEL_TUITION.search(ctx) and _compound_label(ctx):
                t0 = _LABEL_TUITION.search(ctx)
                head_start = max(0, m.start() - 12) + t0.start()
            else:
                head_start = m.end()
            break
    head = txt[head_start:prev_end]
    q = head + gap
    # ★ 「学费和住宿费」是**并列复合标签**，后面的金额仍可能都是学费
    #   （「1.学费和住宿费收取标准…按专业不同分别为5000、9500、9800元/年/生」）。
    if _LABEL_EXCLUDE.search(q) and not _compound_label(q):
        return ""
    if _TUITION_CONTEXT.search(q) and re.search(r"专业|本科|专科|层次|类别|分别|各", q):
        return q
    return ""


def _label_context(txt: str, s: int) -> tuple[str | None, list[tuple[int, int, str]], tuple[int, int]]:
    """算出金额 `s` 的**标签语境**。

    返回 (carry, left_labels, seg_bounds)：
      · carry      —— 沿分隔符**向前继承**的最近标签 kind（'tuition'/'exclude'/None）
      · left_labels—— 金额**所在段内**、位于它**左边**的标签（全局坐标）
      · seg_bounds —— 金额所在段的 (start, end)

    ★ 坐标必须**全局**：`_labels_in` 返回的是段内坐标，直接拿去和全局的
      金额位置比较会把「住宿费」误当成在金额左边（实测贵州水利水电
      职业技术学院的学费 18000 被判成住宿费）。
    """
    carry: str | None = None
    for a, b in _segments(txt):
        seg = txt[a:b]
        labs = [(a + L[0], a + L[1], L[2]) for L in _labels_in(seg)]
        if a <= s < b:
            left = [L for L in labs if L[1] <= s]
            return carry, left, (a, b)
        if labs:
            carry = labs[-1][2]
    return carry, [], (0, len(txt))


def _segments(txt: str) -> list[tuple[int, int]]:
    """按分隔符把原文切成段，返回 [(start, end)]。"""
    bounds: list[tuple[int, int]] = []
    pos = 0
    for m in _AMOUNT_SEP.finditer(txt):
        bounds.append((pos, m.start()))
        pos = m.end()
    bounds.append((pos, len(txt)))
    return bounds


def _table_header(txt: str) -> list[tuple[int, str]]:
    """识别费用**表格的表头**，返回 [(表头标签位置, kind)]，按位置排序。

    表头的特征：**两个（或多个）费用标签相邻，且中间没有任何金额**。
    例：
        「录取批次 招生专业 学费 住宿费 提前录取本科…」→ 学费 / 住宿费
        「序号 专业名称 学制 学费 住宿费 1 酒店管理… 14900元/年 1800元/年」→ 同上

    这种结构里标签在**左边**且挤在一起，「就近法」必然把学费误判成
    紧邻的住宿费 —— 必须改用**列位**判定（见 `_table_column_kind`）。

    同一 kind 只保留**第一次**出现：「十、 学费 、住宿费 学费：…」里
    后面的「学费」是**数值清单的引导词**（后面全是金额），不是第三列表头。
    """
    labs = [
        (m.start(), "tuition" if _LABEL_TUITION.fullmatch(m.group(0)) else "exclude")
        for m in _HEADER_LABEL.finditer(txt)
    ]
    if len(labs) < 2:
        return []
    ams = [(m.start(), m.end()) for m in _AMOUNT.finditer(txt)]
    run: list[tuple[int, str]] = [labs[0]]
    for prev, cur in zip(labs, labs[1:]):
        gap = txt[prev[0]:cur[0]]
        has_amount = any(prev[0] <= a[0] and a[1] <= cur[0] for a in ams)
        # 中间只允许是空白/列名（专业名、序号、学制、录取批次…），不能有金额。
        if has_amount:
            break
        if len(gap) > 24:
            break
        run.append(cur)
    if len(run) < 2:
        return []
    # 同 kind 去重（保留首次出现的顺序）→ 列模板。
    seen: set[str] = set()
    cols: list[tuple[int, str]] = []
    for pos, kind in run:
        if kind in seen:
            continue
        seen.add(kind)
        cols.append((pos, kind))
    # ★ 必须有**两种以上不同**的列才是表格。
    #   「实行学费补偿或国家助学贷款代偿和学费减免，每生最高20000元/年」
    #   里出现两次「学费」，但那是**散文**里的两个短语，不是两列表头 ——
    #   若不要求种类不同，它会被当成「单列表格」把贷款额度判成学费。
    if len(cols) < 2:
        return []
    return cols


# 两个金额之间若只有「单位/宿舍标记」这类**无实质内容**的文本，
# 说明第二个金额是**同一行的下一列**（如「4100元/年 1100元/年（6人间）」）；
# 若夹着**专业名等实质文本**，说明是新的一行（新的学费）。
#
# ★ 「、」必须**保留为实质分隔**：费用表格的行内多个金额是用**空格**分隔的
#   （「4100元/年 1100元/年（6人间）」），而「、」是**清单项**的分隔
#   （「5000元/年/生、9500元/年/生、9800元/年/生」是三项，不是三列）。
#   若把「、」当噪声，三个金额会被并成一行 → 「学费和住宿费」被误判成两列表头
#   （实测沈阳职业技术学院 9500/9800 被当成住宿费）。
_UNIT_NOISE = re.compile(
    r"[0-9元/学年月人世间宿舍公寓级，,。；;：:（）()\[\]【】《》\s]|"
    r"每生|每人|每年|生|人间|宿舍|公寓|六人间|四人间|八人间|两人间"
)


def _row_groups(txt: str, amounts: list[tuple[int, int]]) -> list[list[int]]:
    """把金额按「表格行」分组，返回每行内金额在 `amounts` 中的下标。

    分行判据：两个金额之间若夹着**实质文本**（专业名/录取批次…）→ 换行；
    若只夹着单位或宿舍标记（「元/年」「（6人间）」）→ **同一行**。
    """
    groups: list[list[int]] = []
    cur: list[int] = []
    for i, (a, b) in enumerate(amounts):
        if cur:
            prev_end = amounts[cur[-1]][1]
            between = txt[prev_end:a]
            if _UNIT_NOISE.sub("", between):
                groups.append(cur)
                cur = []
        cur.append(i)
    if cur:
        groups.append(cur)
    return groups


def _table_column_kind(txt: str, s: int) -> str | None:
    """在表头 + 数据行的结构里，按**行内列位**判定金额属于哪一列。

    返回 'tuition' / 'exclude' / None（不是表格结构）。

    判据：表头给出**列模板**（如 [学费, 住宿费]），数据按**行**分组，
    行内第 k 个金额归属第 k 列；列数不足时归**最后一列**（保守：住宿费列）。

    ★ 必须存在**至少一行含 2 个金额**才算表格：
      散文里的「1.学费和住宿费收取标准…按专业不同分别为5000、9500、9800元/年/生」
      也是「学费+住宿费」两个标签相邻，但它**没有一行两个金额** ——
      三个金额之间隔着逗号，被 `_row_groups` 判成三行。
      若不校验这一点，它会被误判成表格，9500/9800 落到「住宿费」列
      （实测沈阳职业技术学院）。
    """
    header = _table_header(txt)
    if not header:
        return None
    h_end = header[-1][0]
    ams = [(m.start(), m.end()) for m in _AMOUNT.finditer(txt)]
    # 表头之前不应有金额（否则不是「表头在前」的表格）
    if any(b <= header[0][0] for _, b in ams):
        return None
    after = [(a, b) for a, b in ams if a >= h_end]
    if not after:
        return None
    groups = _row_groups(txt, after)
    # ★ 真表格特征：至少一行有两个以上金额（列位才有意义）。
    if not any(len(g) >= 2 for g in groups):
        return None
    for grp in groups:
        for k, idx in enumerate(grp):
            a, b = after[idx]
            if a <= s < b:
                col = min(k, len(header) - 1)
                return header[col][1]
    return None


def classify_amount(raw: str, value: str) -> str:
    """返回 'keep' / 'drop' / 'unlocated'。

    逐**金额**判断而不是逐句判断：「学费 5000 元/年，奖学金 10000 元/年」
    必须保留 5000、剔除 10000。

    ★ G-11c 修复：判据从「窗口里有坏词吗」改成「这个金额属于哪一项」。
      详见模块上方「金额归属判定」注释。

    判定顺序（**从强到弱**，先命中先返回）：
      ① 金额紧邻的**排除**限定词（「8人间600元」「公寓管理费600元」）→ drop
      ② 金额紧邻的**学费**限定词（「医学类专业6000元」）→ keep
      ③ 金额右侧紧邻宿舍标记（「600元/学年（6人间）」）→ drop
      ④ **表头 + 数据行**结构 → 按行内列位判定
      ⑤ 沿分隔符**向前**继承最近标签（标签只认**左边**的）→ keep / drop
      ⑥ 仍无标签 → 回退旧窗口法（保守）
    """
    loc = locate_amount(raw, value)
    if loc is None:
        return "unlocated"
    s, e = loc
    txt = raw or ""

    # ① / ② 紧邻限定词优先（最可靠：它就在金额眼皮底下）
    near = _near_qualifier(txt, s)

    # ①' 金额**右侧**的奖助标签优先于左侧限定词 ——
    #    「特设每生1000元/年的专业奖学金」：左边有「专业」会判 keep，
    #    但右边的「奖学金」才是这个金额的真实身份。
    nxt_amt0 = re.search(_AMOUNT.pattern, txt[e:])
    lim0 = len(txt)
    if nxt_amt0 is not None:
        lim0 = min(lim0, e + nxt_amt0.start())
    nxt_sep0 = _AMOUNT_SEP.search(txt, e)
    if nxt_sep0 is not None:
        lim0 = min(lim0, nxt_sep0.start())
    if _AWARD_RIGHT.search(txt[e:lim0]):
        return "drop"

    if near:
        if _NEAR_EXCLUDE.search(near):
            return "drop"
        # ★ 「最高/限额」= 上限，不是价格。带上限词且**没有**明确学费标签时
        #   不能判 keep（「全日制本专科生最高20000元/年」是助学贷款额度）。
        #   但若左边明确写着「学费」（「学费最高不超过22000元/年」），
        #   交给 ⑤ 的向前继承去定 —— 所以这里**不返回**，继续往下走。
        if _NEAR_TUITION.search(near) and not _NEAR_CAP.search(near):
            # ★ 但**段内的标签**优先于这条弱信号：
            #   「不收取学费及住宿费：非免补专业，学费2800元…」
            #     紧邻词是「学费」→ keep（段内也有「学费」标签）
            #   「（5）大连工业大学综合奖学金：艺术类专业一等3000元…」
            #     紧邻词是「艺术类专业」（弱信号），但段内统领标签是「奖学金」
            #     → 段内标签优先 → drop
            carry0, left0, _ = _label_context(txt, s)
            if left0:
                return "keep" if left0[-1][2] == "tuition" else "drop"
            if carry0 == "exclude":
                return "drop"
            return "keep"

    # ②' 整组金额**共享**的限定词（「按专业不同分别为5000、9500、9800元/年」）
    #    ★ 必须排在 ④（表格列位）**之后**：
    #      费用表格的表头本身也是「学费 住宿费」这种复合形态，
    #      若先跑统领语判断，表格里的住宿费列会被判成学费
    #      （实测贵州警察学院 4200 被误杀）。
    run_q = ""

    # ③ 金额右侧的宿舍信号（「600元/学年（6人间）」）。
    #    ★ 右窗必须止于**下一个金额或下一个分隔符**：
    #      只止于金额 → 「18000元/学年/生 2.住宿费（公寓）：…」的住宿费
    #      会倒灌进来，把学费 18000 误杀（实测贵州水利水电职业技术学院）；
    #      只止于分隔符 → 同一行的第二个金额「（6人间）」看不到
    #      （实测贵州警察学院 4100 被误杀）。
    #    两个条件取**先到者**。
    nxt_amt = re.search(_AMOUNT.pattern, txt[e:])
    limit = len(txt)
    if nxt_amt is not None:
        limit = min(limit, e + nxt_amt.start())
    nxt_sep = _AMOUNT_SEP.search(txt, e)
    if nxt_sep is not None:
        limit = min(limit, nxt_sep.start())
    tail = txt[e:limit]
    # ★ 右窗里出现**奖助标签** → 这个金额是奖助额度
    #   （「每生1000元/年的专业奖学金」→ 1000 是奖学金，不是学费）。
    #   注意住宿费标签不算：它是**下一个项目**的表头，不是本金额的注解。
    if _AWARD_RIGHT.search(tail):
        return "drop"
    # ★ 宿舍词与费用标签**比位置**：右窗里若先出现「住宿费」这类标签，
    #   那么后面的「（公寓）」是**那个标签的注脚**，与本金额无关；
    #   只有宿舍词**先**出现才是本金额的后缀（「600元/学年（6人间）」）。
    m_dorm = _POST_DORM.search(tail)
    m_label = _LABEL_EXCLUDE.search(tail)
    if m_dorm and (not m_label or m_dorm.start() < m_label.start()):
        return "drop"

    # ④ 费用表格：按行内列位判定（「学费 住宿费」两个表头 + 一行多个金额）
    col = _table_column_kind(txt, s)
    if col:
        return "keep" if col == "tuition" else "drop"

    # ⑤' 整组金额共享的统领语（表格结构已排除，这里才安全）
    run_q = _run_qualifier(txt, s)
    if run_q:
        # ★ 先看**学费信号**：统领语含「学费」时它统领的就是学费金额。
        #   含排除词但**同时**是「学费X排除」复合标签（「学费和住宿费」）时，
        #   不能因此判 drop（实测沈阳职业技术学院）。
        if _NEAR_TUITION.search(run_q):
            return "keep"
        if _NEAR_EXCLUDE.search(run_q):
            return "drop"

    # ⑤ 沿分隔符**向前**继承最近标签。
    #    ★ 只认**左边**的标签：右边出现的标签管不到左边的金额
    #      （「学费：运动训练专业 3100元/年 … 住宿费：800元/年」里
    #        800 在「住宿费」右边 → drop；3100 继承左边「学费」→ keep）。
    carry, left, _seg = _label_context(txt, s)
    if left:
        return "keep" if left[-1][2] == "tuition" else "drop"
    if carry:
        if carry != "tuition":
            return "drop"
        # 「学费」语境下的**上限**：还要看是学费上限还是资助/住宿上限。
        if _NEAR_CAP.search(near or ""):
            return _cap_verdict(txt, s)
        return "keep"
    # 段内与左边都没有标签。
    if _NEAR_CAP.search(near or ""):
        return _cap_verdict(txt, s)

    # ⑥ 回退旧窗口法（保守：宁可漏）
    window = txt[max(0, s - 28):s] + txt[e:e + 10]
    if _NOT_TUITION.search(window):
        return "drop"
    return "keep"


def build_fee_ranges(con: sqlite3.Connection) -> dict[tuple[str, int], dict]:
    """按 (school_id, year) 聚合清洗后的校级学费区间。"""
    rows = con.execute(
        """
        SELECT sc.school_id, sc.year, cc.value, cc.raw_text
          FROM charter_clause cc
          JOIN school_charter sc ON sc.charter_id = cc.charter_id
         WHERE cc.category = 'tuition'
           AND sc.school_id IS NOT NULL
           AND cc.value GLOB '[0-9]*'
        """
    ).fetchall()

    agg: dict[tuple[str, int], dict] = {}
    for sid, year, value, raw in rows:
        slot = agg.setdefault(
            (sid, year), {"lo": None, "hi": None, "kept": 0, "dropped": 0, "unlocated": 0}
        )
        verdict = classify_amount(raw, value or "")
        if verdict == "unlocated":
            slot["unlocated"] += 1
            continue
        if verdict == "drop":
            slot["dropped"] += 1
            continue
        try:
            n = int(value)
        except (TypeError, ValueError):
            slot["unlocated"] += 1
            continue
        if not (FEE_MIN <= n <= FEE_MAX):
            # 清洗后仍在区间外 → 记一次剔除，不静默丢
            slot["dropped"] += 1
            continue
        slot["kept"] += 1
        slot["lo"] = n if slot["lo"] is None else min(slot["lo"], n)
        slot["hi"] = n if slot["hi"] is None else max(slot["hi"], n)

    return {k: v for k, v in agg.items() if v["kept"] > 0}


# ---------------------------------------------------------------------------
# 办学地点
# ---------------------------------------------------------------------------
def strip_contact(raw: str) -> str:
    txt = raw or ""
    for rx in _CONTACT:
        txt = rx.sub(" ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def extract_location(raw: str) -> tuple[str | None, str | None, str | None, str]:
    """从「学校地址」条款提取 (省, 市, 校区名, 清洗后原文)。提不出就返回 None，不猜。"""
    txt = strip_contact(raw)
    if not txt:
        return None, None, None, ""
    # ★ 必须去掉**所有**空格：HTML 抽出来的地址常是「河北 省石家庄市」
    #   （标签边界处插了空格）。留一个空格，`^省` 就切不掉，
    #   市名会变成「省石家庄市」——实测 205 条这样污染。
    compact = re.sub(r"\s+", "", txt)

    # ★ 省份定位统一交给 _match_province：带后缀全称与「位置+城市校验」裸省同台按位置竞争，
    #   杜绝路名（贺兰山西路→山西）与校名前缀（北京航空航天大学…校址浙江→北京）误抽。
    province, prov_end = _match_province(compact)

    city = None
    if province in _MUNICIPALITY or province in ("香港", "澳门"):
        # 直辖市/港澳：市即省（「北京市海淀区…」→ 北京/北京）
        city = province
    elif province:
        # ★ 只在**省份之后**找市，并先切掉「省/自治区」后缀。
        #   直接在全文搜会把「安徽省芜湖市」整段当成市名。
        tail = _PROV_SUFFIX.sub("", compact[prov_end:])
        # ★ 只在匹配段**不含「市」**时才剥：否则「大连市金普新区」会把
        #   市名连同新区一起剥掉，城市直接丢失（实测 2,115 → 1,953）。
        between_city = None
        mb = _BETWEEN.match(tail)
        if mb and "市" not in mb.group(0):
            tail = tail[mb.end():]
            if mb.group(0).endswith(("地区", "自治州")):
                between_city = mb.group(0)
        city = _search_city(tail) or between_city
    else:
        city = _search_city(compact)

    # 市名里不该出现行政区划词 —— 出现说明定位还是偏了（「省石家庄市」），
    # 宁可留空也不写错。
    if city and ("省" in city or "治区" in city):
        city = None
    # 「学校位于大庆市」「校区坐落于苏州市」这类前缀冗余，截到动词之后。
    if city:
        for kw in ("坐落于", "位于", "地处"):
            if kw in city:
                city = city.split(kw)[-1]
                break
        if len(city) > 6:
            m = re.search(r"([\u4e00-\u9fa5]{2,4}市)$", city)
            city = m.group(1) if m else None

    campus = None
    m = _CAMPUS.search(compact)
    if m:
        campus = m.group(1)

    return province, city, campus, txt[:200]


def build_locations(con: sqlite3.Connection) -> dict[tuple[str, int], dict]:
    """按 (school_id, year) 聚合办学地点。

    同一校可能有多条 campus 条款（多校区分别写地址）。挑选顺序：
    ① 含「校区」字样的 → ② 能提出城市的 → ③ 原文最长的。
    这样多校区校至少能拿到一个真实城市，而不是随机一条。
    """
    rows = con.execute(
        """
        SELECT sc.school_id, sc.year, cc.value
          FROM charter_clause cc
          JOIN school_charter sc ON sc.charter_id = cc.charter_id
         WHERE cc.category = 'campus'
           AND sc.school_id IS NOT NULL
        """
    ).fetchall()

    best: dict[tuple[str, int], tuple[int, dict]] = {}
    for sid, year, raw in rows:
        prov, city, campus, cleaned = extract_location(raw or "")
        if not cleaned:
            continue
        score = (2 if campus else 0) + (1 if city else 0)
        item = {
            "province": prov, "city": city, "campus_name": campus, "raw": cleaned,
        }
        key = (sid, year)
        prev = best.get(key)
        # 分数更高，或同分但原文更长 → 替换
        if prev is None or score > prev[0] or (score == prev[0] and len(cleaned) > len(prev[1]["raw"])):
            best[key] = (score, item)

    return {k: v[1] for k, v in best.items()}


# ---------------------------------------------------------------------------
# 专业级回填（只有 school_plan_item 有逐专业的学费/学制）
# ---------------------------------------------------------------------------
def _norm(name: str) -> str:
    """去括号内容与空白，用于「同专业不同写法」的保守比对。"""
    return re.sub(r"[\s（）()·・]", "", name or "")


def backfill_major_level(con: sqlite3.Connection, apply: bool) -> dict:
    """把 school_plan_item 的 tuition/duration 回填 core_program（仅同年同校）。

    匹配**必须保守**：只用 enroll_name / base_name 的精确相等或「去括号后相等」。
    子串包含（「计算机」⊂「计算机科学与技术」）会张冠李戴，明确不用。
    """
    items = con.execute(
        "SELECT school_id, year, major_name, tuition, duration FROM school_plan_item"
    ).fetchall()
    idx: dict[tuple[str, int], list[tuple[str, int | None, int | None]]] = {}
    for sid, year, major, tuition, duration in items:
        if tuition is None and duration is None:
            continue
        idx.setdefault((sid, year), []).append((_norm(major), tuition, duration))

    progs = con.execute(
        "SELECT program_id, school_id, year, enroll_name, base_name, tuition, duration "
        "FROM core_program"
    ).fetchall()

    updates: list[tuple[int | None, int | None, str]] = []
    matched = 0
    for pid, sid, year, enroll, base, cur_t, cur_d in progs:
        cands = idx.get((sid, year))
        if not cands:
            continue
        keys = {_norm(enroll), _norm(base)} - {""}
        for nm, tuition, duration in cands:
            if nm in keys:
                new_t = cur_t if cur_t is not None else tuition
                new_d = cur_d if cur_d is not None else duration
                if (new_t, new_d) != (cur_t, cur_d):
                    updates.append((new_t, new_d, pid))
                matched += 1
                break

    if apply and updates:
        con.executemany(
            "UPDATE core_program SET tuition = ?, duration = ? WHERE program_id = ?", updates
        )
    return {"matched": matched, "updated": len(updates)}


# ---------------------------------------------------------------------------
# 第二来源：章程原文（表格 + 散文）
# ---------------------------------------------------------------------------
def _read_charter(path: str) -> str | None:
    """读章程 HTML，多编码尝试（GBK 页面直接 utf-8 读会成乱码）。"""
    p = Path(path)
    if not p.exists():
        return None
    raw = p.read_bytes()
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def build_charter_fee_ranges(
    con: sqlite3.Connection,
) -> tuple[dict[tuple[str, int], dict], dict[tuple[str, int], list[dict]]]:
    """直接读章程原文，产出 (校级区间, 逐专业学费行)。

    ★ 只处理 `school_charter` 里有 `local_path` 的章程，不联网。
    ★ 校级区间取该校全部专业行的 min/max，与散文金额取并集 —— 两者都是
      「这所学校的学费有哪些档」，并集才是完整区间。
    """
    from charter_fee_prose import extract_amounts
    from charter_fee_table import extract_fee_rows, school_fee_range

    rows = con.execute(
        """SELECT school_id, year, local_path
             FROM school_charter
            WHERE school_id IS NOT NULL AND local_path IS NOT NULL"""
    ).fetchall()

    ranges: dict[tuple[str, int], dict] = {}
    major_rows: dict[tuple[str, int], list[dict]] = {}
    for sid, year, path in rows:
        html_text = _read_charter(path)
        if not html_text:
            continue
        fee_rows = extract_fee_rows(html_text)
        amounts = extract_amounts(html_text)
        t_lo, t_hi = school_fee_range(fee_rows)
        vals = list(amounts)
        if t_lo is not None:
            vals += [t_lo, t_hi]
        if not vals:
            continue
        lo, hi = min(vals), max(vals)
        src = "charter_table" if t_lo is not None else "charter_prose"
        ranges[(sid, year)] = {
            "lo": lo, "hi": hi, "kept": len(vals), "dropped": 0, "source": src,
        }
        if fee_rows:
            major_rows[(sid, year)] = fee_rows
    return ranges, major_rows


def backfill_from_charter_table(
    con: sqlite3.Connection,
    major_rows: dict[tuple[str, int], list[dict]],
    apply: bool,
) -> dict:
    """把章程逐专业学费表回填 `core_program.tuition`（仅同年同校、仅 NULL）。

    ★ 只回填 `fee_lo == fee_hi` 的行：`tuition` 是标量列，
      「4000（师范）4500（非师范）」这种一格里两个价写进去就是造数。
    ★ 匹配阶梯（从严到宽）：
        ① 原名归一（去空白与括号符号）精确相等
        ② 去掉括号内容后相等，但**仅当**章程名里的括号不含
           「中外合作/合作办学/校企/定向/订单」—— 那类括号直接改变学费
      `core_program.tuition` 已有值的一律不覆盖。
    """
    def _norm(n: str) -> str:
        return re.sub(r"[\s（）()·・]", "", n or "")

    def _strip_par(n: str) -> str:
        return re.sub(r"[（(][^）)]*[）)]", "", n or "")

    bad_par = re.compile(r"中外合作|合作办学|校企|定向|订单|高职本科|专升本")

    stats = {"schools": 0, "matched": 0, "updated": 0, "multi_price_skipped": 0}
    updates: list[tuple[int, int]] = []

    for (sid, year), fee_rows in major_rows.items():
        progs = con.execute(
            "SELECT program_id, enroll_name, base_name, tuition FROM core_program "
            "WHERE school_id=? AND year=?",
            (sid, year),
        ).fetchall()
        if not progs:
            continue
        stats["schools"] += 1
        idx: dict[str, int] = {}
        idx_loose: dict[str, int] = {}
        for pid, enr, base, _t in progs:
            for k in {_norm(enr), _norm(base)} - {""}:
                idx.setdefault(k, pid)
            for k in {_norm(_strip_par(enr)), _norm(_strip_par(base))} - {""}:
                idx_loose.setdefault(k, pid)

        for r in fee_rows:
            if r["fee_lo"] != r["fee_hi"]:
                stats["multi_price_skipped"] += 1
                continue
            name = r["major_name"]
            pid = idx.get(_norm(name))
            if pid is None and not bad_par.search(name):
                pid = idx_loose.get(_norm(_strip_par(name)))
            if pid is None:
                continue
            stats["matched"] += 1
            updates.append((r["fee_lo"], pid))

    if apply and updates:
        # ★ 不能用 `SELECT changes()` 统计：它只反映**最后一条**语句的影响行数，
        #   executemany 之后拿到的永远是 1（实测报「更新 1 单元」而实际 3000+）。
        #   用游标的 rowcount。
        cur = con.executemany(
            "UPDATE core_program SET tuition=? WHERE program_id=? AND tuition IS NULL",
            updates,
        )
        stats["updated"] = cur.rowcount if cur.rowcount is not None else 0
    return stats


# ---------------------------------------------------------------------------
# 写库
# ---------------------------------------------------------------------------
def ddl() -> str:
    from schema_guard import assert_scoped, segment

    sql = segment("G05")
    assert_scoped(sql, {"school_fee_range", "school_location", "v_program_fee"})
    return sql


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写库（默认干跑）")
    ap.add_argument("--skip-ddl", action="store_true", help="不重建表结构")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    fees = build_fee_ranges(con)
    for v in fees.values():
        v["source"] = "charter"
    extra, major_rows = build_charter_fee_ranges(con)
    added = 0
    for k, v in extra.items():
        if k in fees:
            continue           # charter_clause 已清洗，优先
        fees[k] = v
        added += 1
    locs = build_locations(con)
    print(f"学费区间: {len(fees)} 个 (school,year) 组合"
          f"（charter_clause {len(fees) - added} + 章程原文新增 {added}）")
    print(f"  章程逐专业学费表: {len(major_rows)} 校 / "
          f"{sum(len(v) for v in major_rows.values())} 行")
    print(f"办学地点: {len(locs)} 个 (school,year) 组合")
    print(f"  可提出城市: {sum(1 for v in locs.values() if v['city'])}")
    print(f"  可提出校区名: {sum(1 for v in locs.values() if v['campus_name'])}")

    if not args.apply:
        sample = list(fees.items())[:5]
        print("\n[干跑] 学费区间样例:")
        for (sid, year), v in sample:
            nm = con.execute("SELECT name FROM core_school WHERE school_id=?", (sid,)).fetchone()
            print(f"  {nm['name'] if nm else sid} {year}: "
                  f"{v['lo']}–{v['hi']} (保留{v['kept']}/剔除{v['dropped']})")
        print("\n[干跑] 办学地点样例:")
        for (sid, year), v in list(locs.items())[:5]:
            nm = con.execute("SELECT name FROM core_school WHERE school_id=?", (sid,)).fetchone()
            print(f"  {nm['name'] if nm else sid} {year}: "
                  f"{v['province'] or '-'}/{v['city'] or '-'} 校区={v['campus_name'] or '-'}")
        print("\n未写库。加 --apply 生效。")
        con.close()
        return 0

    from schema_guard import emergency_snapshot

    if not args.skip_ddl:
        emergency_snapshot(DB, "pre_g05")
        con.executescript(ddl())

    con.execute("DELETE FROM school_fee_range")
    con.executemany(
        "INSERT INTO school_fee_range"
        "(school_id, year, tuition_lo, tuition_hi, n_amounts, n_dropped, source) "
        "VALUES (?,?,?,?,?,?,?)",
        [(sid, y, v["lo"], v["hi"], v["kept"], v["dropped"], v["source"])
         for (sid, y), v in fees.items()],
    )
    con.execute("DELETE FROM school_location")
    con.executemany(
        "INSERT INTO school_location"
        "(school_id, year, province, city, campus_name, raw) VALUES (?,?,?,?,?,?)",
        [(sid, y, v["province"], v["city"], v["campus_name"], v["raw"])
         for (sid, y), v in locs.items()],
    )

    bf = backfill_major_level(con, apply=True)
    bf2 = backfill_from_charter_table(con, major_rows, apply=True)

    # 历史方案槽位里存着 <2000 元的「学费」——那是奖学金/住宿费被当成学费
    # （引擎旧逻辑会把章程校级串解析出的第一个数字写进槽位）。已存方案不会
    # 重算，所以在这里做一次幂等修复：置空，让导出回落到校级区间。
    bad_slots = con.execute(
        "SELECT COUNT(*) FROM vol_plan_slot WHERE tuition IS NOT NULL AND tuition < ?",
        (FEE_MIN,)).fetchone()[0]
    if bad_slots:
        con.execute(
            "UPDATE vol_plan_slot SET tuition = NULL WHERE tuition IS NOT NULL AND tuition < ?",
            (FEE_MIN,))

    con.commit()

    n_fee = con.execute("SELECT COUNT(*) FROM school_fee_range").fetchone()[0]
    n_loc = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
    n_t = con.execute("SELECT COUNT(*) FROM core_program WHERE tuition IS NOT NULL").fetchone()[0]
    n_d = con.execute("SELECT COUNT(*) FROM core_program WHERE duration IS NOT NULL").fetchone()[0]
    print(f"\n[APPLY] school_fee_range={n_fee}  school_location={n_loc}")
    print(f"        专业级回填: 匹配 {bf['matched']} 单元 / 更新 {bf['updated']} 行")
    print(f"        章程表格回填: {bf2['schools']} 校 / 匹配 {bf2['matched']} 行"
          f" / 更新 {bf2['updated']} 单元"
          f"（多价跳过 {bf2['multi_price_skipped']} 行）")
    print(f"        方案槽位学费置空（<{FEE_MIN} 元，奖助/住宿费残留）: {bad_slots} 行")
    print(f"        core_program tuition 非空={n_t}  duration 非空={n_d}")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
