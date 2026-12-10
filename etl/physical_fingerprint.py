"""体检条件指纹：引擎与判定器**共用同一份实现**。

背景（踩坑 #35）：
  `cached_physical_gate` 按 profile_id 索引，引擎查缓存用一个 id，
  判定器写缓存用另一个 id。两边各写一份就一定会漂移 ——
  结果永远是「没有结论」，体检退回关键词粗判，噪音重新出现。

  更隐蔽的是**数值格式**：
    int 1   → "color_weak=1"
    float 1.0 → "color_weak=1.0"
  同一份体检条件因为 int/float 差异分裂成两个缓存分区，
  其中一个永远是空的，而系统看起来一切正常。

所以指纹函数只能有一份，两边都从这里 import。
  · etl/volunteer_pool.py     —— 引擎侧（查缓存）
  · tools/physical_gate.py    —— 判定器侧（写缓存）

指纹只取体检相关字段 —— 选考、位次这些不影响体检结论，
不该导致判定缓存分裂。
"""
from __future__ import annotations

from typing import Iterable, Mapping

# 同一体检维度的多个阈值：考生报一次度数，要同时判定所有相关规则
# 例如矫正度数 500 → 命中 III-4(>400)，不命中 III-5(>800)
CONDITION_GROUP = {
    "corrected_400": "corrected_diopter",
    "corrected_800": "corrected_diopter",
    # one_eye_blind 虽然也含「矫正>400」，但前提是一眼失明，属于另一体检条件，
    # 不能由普通近视度数触发（否则所有高度近视考生都会被误判成一眼失明）
    "naked_eye_50": "naked_vision",
    "naked_eye_48": "naked_vision",
}

# 考生/章程里的俗称 → 标准 condition_key
ALIASES = {
    "色弱": "color_weak", "轻度色觉异常": "color_weak",
    "色盲": "color_blind", "色觉异常II度": "color_blind", "色觉异常Ⅱ度": "color_blind",
    "红绿色盲": "color_blind",
    "视力4.9": "naked_eye_50", "视力低于5.0": "naked_eye_50",
    "视力4.7": "naked_eye_48", "视力低于4.8": "naked_eye_48",
    "心脏病": "heart_disease", "乙肝": "hepatitis_abnormal_liver",
    # G-23r：乙肝表面抗原携带者与「慢性肝炎且肝功能不正常」是不同条件，
    # 后者是国家标准 I-5（所有专业），前者是部分学校的专业级硬限。
    "hbsag": "hepatitis_surface_antigen",
    "乙肝表面抗原": "hepatitis_surface_antigen",
    "乙肝表面抗原携带者": "hepatitis_surface_antigen",
    "癫痫": "epilepsy_psychosis", "结核": "tuberculosis_active",
    "高度近视": "corrected_800", "近视": "corrected_400",
    # UI 常见写法 → 国标裸眼视力键；数值仍参与指纹，4.7 与 4.9 不能共用缓存。
    "vision_na_l": "naked_eye_48", "vision_na_r": "naked_eye_48",
    "裸眼视力": "naked_eye_48",
    # 身高阈值由校规自带，考生只需报对应性别的实际身高（厘米）。
    "男生身高": "height_male", "女生身高": "height_female",
    "身高": "height_male",
    "听力": "hearing_loss", "口吃": "speech_facial", "嗅觉迟钝": "speech_facial",
    "斜视": "strabismus", "肢体残疾": "limb_disability",
}


def norm_condition(s: str) -> str:
    """把俗称归一到标准 condition_key。"""
    s = str(s).strip()
    # 支持 "corrected_800:900" 这种带数值的写法（数值由调用方传入）
    if ":" in s:
        s = s.rsplit(":", 1)[0].strip()
    return ALIASES.get(s, s)


def _fmt_value(v) -> str:
    """数值归一：整数值浮点必须写成整数。

    1 与 1.0 是同一个体检条件，不能因为 JSON 解析出 int / CLI 解析出 float
    就分成两个缓存分区。其中一个永远是空的，而且没有任何报错。
    """
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


# 这些条件的**数值**参与判定（阈值比较），数值不同 = 结论可能不同，
# 所以指纹必须带上数值。
# 其余条件（色弱 / 色盲 / 心脏病 …）只看「有没有」，数值无意义 ——
# 引擎侧画像写 {"color_weak": 1}，判定器侧 CLI 传 ("color_weak", None)，
# 语义完全相同，必须归一成同一个指纹，否则又是一次静默分裂。
VALUE_SENSITIVE = {
    "corrected_400", "corrected_800", "one_eye_blind",
    "naked_eye_50", "naked_eye_48",
    "height_male", "height_female",   # G-23r：身高是厘米数值，4 位和 5 位不同结论
}


def physical_profile_id(conditions: Mapping[str, object] | Iterable[tuple[str, object]]) -> str:
    """体检判定缓存的 profile_id。

    接受 dict（引擎的 Profile.physical）或 (key, value) 序列（判定器的入参）。
    无体检条件 → "DEFAULT"；有条件 → "PHYS-<规范条件>"。

    归一规则：
      · key 先过 norm_condition（俗称 → 标准 condition_key）
      · 数值敏感维度保留数值（corrected_800=500 与 corrected_800=900 不同）
      · 其余维度一律记成 =1（color_weak=1 覆盖 None / 1 / 2 等所有写法）
      · 整数值浮点写成整数（1.0 → 1）

    注意 "DEFAULT" 是**共享分区**：所有无体检异常的考生共用同一份判定缓存
    （结论必然全是 pass）。它是合法的，但**绝不能手工塞单条结论** ——
    实测库里的 DEFAULT 只有 1 行且是 block，正是这种误写造成的假阳性。
    """
    if isinstance(conditions, Mapping):
        items = list(conditions.items())
    else:
        items = list(conditions or [])
    if not items:
        return "DEFAULT"
    parts = []
    for k, v in sorted((norm_condition(k), v) for k, v in items):
        if k in VALUE_SENSITIVE:
            parts.append(f"{k}={_fmt_value(v) if v is not None else '1'}")
        else:
            parts.append(f"{k}=1")
    return "PHYS-" + ("_".join(parts) if parts else "DEFAULT")
