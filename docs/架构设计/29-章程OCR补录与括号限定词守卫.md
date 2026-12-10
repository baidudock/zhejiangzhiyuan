# 29 · 章程 OCR 补录与括号限定词守卫（Task #90 / G-11c）

> 两篇图片型章程补录完成，`parse_status='empty'` 归零。
> 过程中暴露并修掉一个**误杀**：`X专业（定向培养军士生）只招男生`
> 被绑到普通类单元上 —— 军士生在提前批，普通类不该锁性别。
> 同时发现「OCR 结果不落盘 → 重抽清空条款而元数据仍说 ok」这个静默失效。

## 1. 补录的两篇

| 章程 | 学校 | 年份 | 图 | 字数 | 条款 | 置信度 |
|---|---|---|---|---|---|---|
| `charter_id=1811` / dxsbb 54188 | 湖北汽车工业学院科技学院 | 2022 | 1 张 | 1,541 | 3 | 0.891 |
| `charter_id=2890` / dxsbb 83105 | 西藏职业技术学院 | 2025 | 2 张 | 1,411 | 6 | 0.841 |

补录前 `text_len` 分别是 122 / 71（只有网页导语），`clause_count=0`，
`parse_status='empty'`。后果不是「少两条记录」，而是**这两校整年的风控全部落空**：
体检、语种、性别、学费、校区一个都没有，候选池只能按「章程未提及」放行。

补录后拿到的信息：

| 学校 | 得到的条款 |
|---|---|
| 湖北汽院科技学院 2022 | `gender/free`（无男女比例限制）、`physical/ref`（按国标）、`physical/restrict`（产品设计 + 材料成型及控制工程 不招色盲色弱） |
| 西藏职院 2025 | `gender/free`、`physical/ref`、`tuition=2800`、`campus`（拉萨市）、以及被守卫丢弃的 1 条误绑性别限制 |

配套收益：`school_fee_range` 得到 `S4154014085 / 2025 → 2800–2800`，
`school_location` 得到 `拉萨市`。

## 2. 缺陷一：OCR 结果不落盘 → 重抽把条款清成 0 条

**失效姿势**：`etl/charter_ocr.py` 把 OCR 正文只写进 `charter_clause`，
不落盘。而 `etl/reextract_charters.py` 与 `charter_extract.main()` 重抽时读
`data/charter/html/<id>.html` —— 图片型章程的 HTML 里**没有正文**，
于是重抽 `DELETE FROM charter_clause WHERE charter_id=?` 之后 `INSERT` 了 0 条。

同时 `school_charter` 的元信息（`text_len` / `clause_count` / `parse_status`）
由 `charter_extract` 更新、由 `reextract_charters` **不更新**，于是库变成：

```
parse_status = 'ok', clause_count = 3, charter_clause 里 0 条
```

**库看着完全正常，内容却是空的。** 实测第一次重抽就把 54188/83105 的
10 条条款清成了 0 条 —— 只有对账（快照 diff）才能发现。

**修法（三处）**：

1. `charter_ocr.recover_charter()` 在 `status='ok'` 时把正文落盘到
   `data/charter/ocr/<source_id>.txt`。
2. `reextract_charters.charter_text()`：OCR 正文比 HTML 正文长时**优先用 OCR**。
3. `charter_extract.main()` 同样优先读 OCR 正文（否则重抓会把 `parse_status`
   打回 `'empty'`）。

**新增巡检 BB50**：`parse_status='ok'` 且 `text_len>300` 且 `clause_count>0`，
但 `charter_clause` 里一条都没有 → 失败。这条对准「元数据说有、表里没有」的
不一致，不设数量阈值。

## 3. 缺陷二：括号限定词被丢掉 → 普通类单元被误锁性别

西藏职院章程原文：

> 第十四条 录取时，往届生与应届生一视同仁，无男女比例限制。除：
> **汽车检测与维修技术专业（定向培养军士生）只招男生报考。**

抽取结果（修复前）：`scope='汽车检测与维修技术'`、`level=program`。

而 `core_program` 里 `2026-S4154014085-06ed5bcd` 是：

```
base_name = 汽车检测与维修技术
program_type = 普通
plan_total = 3
```

**军士生是提前批，普通类池里根本没有这个变体。** 于是女生报该普通类单元
会被硬拦 —— 这是**误杀**，而且是我补录章程时**新引入**的。

### 3.1 根因

`_list_ending_at()` 是在**括号被掩码**的文本上找专业名的，所以
`汽车检测与维修技术专业（定向培养军士生）` 抽出来的是**裸名**。
而 `v_program_scoped_gate` 的匹配规则里有「`base_name` 去括号主干 = scope」
这一条，于是裸名会命中**所有**派生单元（含普通类）。

### 3.2 修法：括号限定词守卫

`charter_scope_gate._apply_qual_guard()`：

- 括号里的限定词若是**特殊类型标记**（`_SPECIAL_QUAL`：
  中外合作办学 / 高本贯通 / 专本贯通 / 国际班 / 学术互认 / 双语班 /
  少数民族班 / 民族班 / 预科班 / 定向培养军士(生) / 军士生 / 公费师范 /
  优师专项 / 国家专项 / 地方专项 / 高校专项 / 农村专项 /
  中外高水平大学学生交流计划），它就是**另一种招生单元**，不能退回裸名：
  - `X(Q)` 在库 → 绑到 `X(Q)`（精确）
  - `X(Q)` 不在库 → **丢弃**（判不出来 → 不落硬约束）
- 描述性限定词（含师范 / 器乐 / 本科 / 某某方向）**不触发** ——
  它们不是另一种单元，裸名就是正确作用域。

### 3.3 实现上的一个坑：限定词有两种位置

`_verb_span()` 会把动词短语**向前扩到括号之前**，于是 `ms` 落在「（」上，
`left` 只到「专业」为止，括号整个落在 `ms` 与标记起点之间。

实测西藏职院那条：`ms=41` 指向「（定向培养军士生）」的「（」，
`left` 结尾是「专业」。**只看 `left` 末尾会漏判，守卫等于没写。**

所以两种位置都看：

```python
m2 = re.match(r"[（(]([^（()）]{2,24})[)）]", norm[ms:me])   # 在 ms..me 之间
if not m2:
    m3 = re.search(r"[（(]([^（()）]{2,24})[)）]\s*$", norm[:ms])  # 在 left 末尾
```

### 3.4 影响面：精确 1 条

守卫写完后先做全量测量，再动库：

| 检查 | 结果 |
|---|---|
| 现有 846 条性别/语种专业级条款里，`X专业（Q）` 且 Q ∈ 特殊类型的 | **1 条**（即西藏职院那条） |
| 其中 `X(Q)` 在库 / 裸名在库 | `qual=0` / `plain=2` → 必然误杀 |
| 重抽后 `charter_scoped_clause` 差异 | `LOST` 1 条（该条），`GAINED` 0 |

所以这是**精确打击**，不是口径大改。

### 3.5 为什么不顺手修「前缀括号」

`英语（中外合作办学）专业只招英语语种考生` 里的括号在「专业」**之前**，
同样会被掩码丢掉。实测这类只有 **3/846** 条，且方向是**漏报**（裸名
「英语」已经覆盖了 `英语(中外合作办学)` 这个派生单元，限制照样生效），
不是误杀。留作后续，不在本次范围。

## 4. 新增 `--force`

`charter_ocr.apply()` 默认只处理 `clause_count=0 OR parse_status<>'ok'` 的章程。
OCR 落盘逻辑改过、或重抽把条款清空后，这批章程 `parse_status` 已经是 `'ok'`，
默认筛选会把它们**整个跳过**，工具打印 `ok=0` 却看不出问题。

加 `--force`：不按「空章程」筛选，只按 `--only` 处理。
**必须配合 `--only`**，否则会重跑全部 2,849 篇。

## 5. 验收

```
巡检         全部通过（BB01–BB50）
空章程数      2 → 0
OCR 落盘      data/charter/ocr/54188.txt (4,307 B) / 83105.txt (3,951 B)
重抽幂等      重跑 reextract 后两篇条款仍为 9 条（此前会被清成 0）
池验收       18 组全部通过
单科方向     29/29
free 方向    128/128
学费闸门     11/11
代理验收     通过
导出         80 槽位
API 冒烟     health / list / detail 全 200
Playwright   全部通过
体检规则     461 → 463 条（新增 2 校 2 条：湖北汽院科技学院色觉、西藏职院）
台账         84 fixed / 6 open（G-11c 关闭）
```

## 6. 顺带发现、**未修**的缺口

章程里「口吃 / 发音系统疾病 / 影响听力疾病 / 嗅觉 / 言语」这类体检限制
**不在 `PHYSICAL_RE` 的关键词表里**，全库 **317/2849 篇**章程含这类表述却没被抽成
`physical` 条款。

典型：湖北汽院科技学院「英语专业不招收有口吃、发音系统疾病或有影响听力疾病的考生」
—— 这是一条会**退档**的硬限制，现在完全没进库。

方向是**漏报**（不是误杀），且影响 317 篇，属于独立口径问题，
需单独立项（建议编号 G-11e），不在 Task #90 范围内。

## 7. 复现

```bash
/c/Python314/python.exe etl/charter_ocr.py --only 54188,83105 --force --apply
python etl/reextract_charters.py --apply          # 幂等，不会再清空
python etl/school_fee_range.py --apply
python etl/school_physical_rule.py --apply
python tools/rebuild_charter_views.py --segments G-11 G23
python etl/rebuild_plans.py --apply
python tools/healthcheck.py --strict              # 含 BB50
```

快照：`data/snapshots/gaokao_20261209_073231_task90-pre-qual-guard.db`
