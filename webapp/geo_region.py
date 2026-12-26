"""标准省级行政区映射（只读参考常量，不依赖数据库）。

为什么需要它（2026-12-26）：
  库里的 `core_school.province` / `ref_moe_school_list.province` 名不副实——
  大部分存的是城市名（如「杭州市」「拉萨市」，364 个不同取值），直接按
  `province='浙江省'` 查询结果为 0。
  本模块提供权威、可解释的省份归一规则：
    1. 标准 10 位教育部院校代码 `moe_code` 的第 3–4 位是 GB/T 2260 省级区划码
       （如 33=浙江省、54=西藏自治区、11=北京市），据此映射标准省份全名；
    2. `SX…` 特殊校区/教学点/独立学院代码（无标准 moe_code）共 33 所，逐所按
       办学地省份单列映射（修正原 city 误写本部城市的边界样本，如哈工大深圳、
       人大苏州校区、北交大威海、华北电力保定等）；
    3. 其余未识别值兜底为「未标注」，不猜测、不硬填。
"""
from __future__ import annotations

# GB/T 2260 省级行政区划代码 → 标准全称
PROVINCE_BY_CODE: dict[str, str] = {
    "11": "北京市", "12": "天津市", "13": "河北省", "14": "山西省", "15": "内蒙古自治区",
    "21": "辽宁省", "22": "吉林省", "23": "黑龙江省",
    "31": "上海市", "32": "江苏省", "33": "浙江省", "34": "安徽省", "35": "福建省",
    "36": "江西省", "37": "山东省",
    "41": "河南省", "42": "湖北省", "43": "湖南省", "44": "广东省", "45": "广西壮族自治区",
    "46": "海南省",
    "50": "重庆市", "51": "四川省", "52": "贵州省", "53": "云南省", "54": "西藏自治区",
    "61": "陕西省", "62": "甘肃省", "63": "青海省", "64": "宁夏回族自治区", "65": "新疆维吾尔自治区",
    "71": "台湾省", "81": "香港特别行政区", "82": "澳门特别行政区",
}

# 标准展示顺序（按区划代码排序的 31 个大陆省级行政区 + 港澳台）
PROVINCES: tuple[str, ...] = tuple(PROVINCE_BY_CODE[c] for c in sorted(PROVINCE_BY_CODE))
UNKNOWN_PROVINCE = "未标注"
OVERSEAS_PROVINCE = "境外"

# 短名/常用别名 → 标准全称：由标准全称程序化生成为去后缀短名（避免手写映射出错），
# 例如 浙江省→浙江、西藏自治区→西藏、广西壮族自治区→广西。
def _short_name(full: str) -> str:
    for suf in ("壮族自治区", "回族自治区", "维吾尔自治区", "特别行政区", "自治区", "省", "市"):
        if full.endswith(suf):
            return full[: -len(suf)]
    return full


PROVINCE_ALIASES: dict[str, str] = {}
for _full in PROVINCE_BY_CODE.values():
    PROVINCE_ALIASES[_full] = _full
    PROVINCE_ALIASES[_short_name(_full)] = _full
ALL_PROVINCE_SET: frozenset[str] = frozenset(PROVINCES) | {OVERSEAS_PROVINCE}

# SX 占位代码院校（全量扫描 2021–2026 一段本科共 33 所）：按实际办学地省份映射
# 注意：city 字段对部分分校写的是本部城市，因此这里显式逐所核定，不盲从 city。
SPECIAL_SCHOOL_PROVINCE: dict[str, str] = {
    "SX00004": "浙江省",             # 浙江师范大学(金华职业技术学院教学点) · 金华
    "SX00005": "浙江省",             # 北航杭州国际校园 · 办学在杭州（原 city 误写北京）
    "SX00006": "浙江省",             # 浙江大学医学院 · 杭州
    "SX00007": "北京市",             # 北京大学医学部 · 北京
    "SX00008": "北京市",             # 华北电力大学(北京) · 北京
    "SX00010": "河北省",             # 东北大学秦皇岛分校 · 秦皇岛
    "SX00011": "河北省",             # 防灾科技学院 · 廊坊三河（隶属河北）
    "SX00012": "河北省",             # 华北电力大学(保定) · 办学在保定（原 city 写北京）
    "SX00014": "内蒙古自治区",       # 内蒙古科技大学包头师范学院 · 包头
    "SX00016": "辽宁省",             # 大连理工大学(盘锦校区) · 盘锦（同省辽宁）
    "SX00017": "山东省",             # 哈尔滨工业大学(威海) · 办学在威海（原 city 写哈尔滨）
    "SX00018": "上海市",             # 上海交通大学医学院 · 上海
    "SX00019": "上海市",             # 复旦大学医学院 · 上海
    "SX00023": "江苏省",             # 中国人民大学(苏州校区) · 办学在苏州（原 city 写北京）
    "SX00026": "安徽省",             # 合肥工业大学(宣城校区) · 宣城（同省安徽）
    "SX00029": "境外",               # 厦门大学(马来西亚分校) · 海外办学，单列「境外」避免误归福建
    "SX00033": "山东省",             # 山东大学威海分校 · 威海
    "SX00034": "山东省",             # 北京交通大学(威海校区) · 办学在威海（原 city 写北京）
    "SX00040": "广东省",             # 哈尔滨工业大学(深圳) · 办学在深圳（原 city 写哈尔滨）
    "SX00044": "重庆市",             # 西南大学(荣昌校区) · 重庆荣昌区
    "SX00047": "四川省",             # 电子科技大学(沙河校区) · 成都
    "SX00049": "新疆维吾尔自治区",   # 中国石油大学(北京)克拉玛依校区 · 克拉玛依
    "SX00050": "香港特别行政区",     # 香港珠海学院 · 香港
    "SX00051": "上海市",             # 海军军医大学 · 上海
    "SX00059": "浙江省",             # 浙江师范大学(金华职业技术学院教学点)
    "SX00062": "北京市",             # 北京邮电大学(宏福校区) · 北京昌平
    "SX00066": "河北省",             # 河北中医学院 · 石家庄
    "SX00081": "安徽省",             # 安徽大学江淮学院 · 合肥
    "SX00082": "福建省",             # 福建工程学院 · 福州
    "SX00097": "广东省",             # 北京理工大学珠海学院 · 办学在珠海（原 province/city 为空）
    "SX00110": "浙江省",             # 北航中法航空学院 · 杭州
    "SX00113": "浙江省",             # 浙江师范大学(金华职业技术大学教学点) · 金华
    "SX00122": "浙江省",             # 浙江树人学院 · 杭州
}


def norm_province(value: str | None) -> str:
    """把「浙江」「杭州市?」等输入归一到标准省名；未识别的短名原样返回。"""
    v = (value or "").strip()
    return PROVINCE_ALIASES.get(v, v)


def province_from_code(moe_code: str | None) -> str | None:
    """10 位院校代码第 3–4 位为省级区划码；无法解析返回 None。"""
    code = (moe_code or "").strip()
    if len(code) == 10 and code.isdigit():
        return PROVINCE_BY_CODE.get(code[2:4])
    return None


def province_for(school_id: str | None, moe_code: str | None = None) -> str:
    """返回院校的标准省份全称（特殊 SX 校区按办学地优先，其余按教育部院校代码归属）。"""
    sid = (school_id or "").strip()
    if sid in SPECIAL_SCHOOL_PROVINCE:
        return SPECIAL_SCHOOL_PROVINCE[sid]
    by_code = province_from_code(moe_code)
    if by_code:
        return by_code
    return UNKNOWN_PROVINCE


# 七大地理分区（大区）；港澳台按通行归属并入华南/华东，境外办学单列「境外」
REGION_PROVINCES: dict[str, tuple[str, ...]] = {
    "华北": ("北京市", "天津市", "河北省", "山西省", "内蒙古自治区"),
    "东北": ("辽宁省", "吉林省", "黑龙江省"),
    "华东": ("上海市", "江苏省", "浙江省", "安徽省", "福建省", "江西省", "山东省", "台湾省"),
    "华中": ("河南省", "湖北省", "湖南省"),
    "华南": ("广东省", "广西壮族自治区", "海南省", "香港特别行政区", "澳门特别行政区"),
    "西南": ("重庆市", "四川省", "贵州省", "云南省", "西藏自治区"),
    "西北": ("陕西省", "甘肃省", "青海省", "宁夏回族自治区", "新疆维吾尔自治区"),
}
REGIONS: tuple[str, ...] = tuple(REGION_PROVINCES.keys()) + ("境外",)
REGION_BY_PROVINCE: dict[str, str] = {
    p: r for r, ps in REGION_PROVINCES.items() for p in ps
}
REGION_BY_PROVINCE[OVERSEAS_PROVINCE] = "境外"


def norm_region(value: str | None) -> str:
    """支持「西南」与「西南地区」等价输入。"""
    v = (value or "").strip()
    if v.endswith("地区") and v[:-2] in REGION_BY_PROVINCE.values():
        return v[:-2]
    return v


def region_for_province(prov: str | None) -> str:
    return REGION_BY_PROVINCE.get(prov or "", "")
