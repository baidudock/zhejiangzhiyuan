#!/usr/bin/env python3
"""P4 自检：数字回查、跨层比较负向测试与模型不可用降级。"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT / "tools"))

from fastapi.testclient import TestClient  # noqa: E402

import info_ai  # noqa: E402
import main  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL", name)


class BadModel:
    def __init__(self, text: str):
        self.text = text

    def generate(self, question: str, facts: list[dict[str, Any]], draft: str) -> str:
        return self.text


class DeadModel:
    def generate(self, question: str, facts: list[dict[str, Any]], draft: str) -> str:
        raise info_ai.ModelUnavailable("no provider")


# 1. 确定性链路：主题概览数字都能回查
r = info_ai.answer_question("院校认知有哪些权威信息？", limit=5)
ok(r["validation"]["ok"], "主题概览通过后置校验")
ok(len(r["evidence"]) > 0, "主题概览带证据")
ok("我们不知道" in r["text"], "C 层在文本中明写我们不知道")
ok(r["degraded"] is False, "默认不降级")
ok("未接入外部模型" in r["model_note"], "默认不调用外部模型")

# 2. 学校就业率：数字来自库内指标行
r = info_ai.answer_question("浙江药科职业大学2024届就业率是多少？", limit=5)
ok(r["validation"]["ok"], "校级就业指标回答通过校验")
ok("98.41" in r["text"], "命中库内可回查值 98.41")
ok(any(e["id"] == "metric:210" for e in r["evidence"]), "证据含 metric:210")
ok("毕业去向落实率" in r["text"], "指标名按字典口径，不混就业率")
ok(all(n in r["validation"]["allowed_numbers"] for n in r["validation"]["numbers"]),
   "回答中每个数字都在允许集合")

# 3. 概念澄清：专业热度是代理，不是就业率
r = info_ai.answer_question("专业热度是就业率吗？", limit=5)
ok(r["intent"]["topic"] == "major_heat", "专业热度问题不被就业率关键词带偏")
ok("不是就业率" in r["text"] and "代理" in r["text"], "代理指标被明确说明")
ok(r["validation"]["ok"], "概念澄清通过校验")

# 4. 第三方薪资：不能跨层比较
r = info_ai.answer_question("第三方薪资能和官方值比较吗？", limit=5)
ok(r["intent"]["tier"] == "B", "第三方问题落 B 层")
ok("不可与权威值比较" in r["text"], "明确不可与权威值比较")
ok(r["validation"]["ok"], "第三方问题确定性回答通过校验")

# 5. 负向：模型跨层比较被拒，最终文本降级且无禁用句
bad = info_ai.answer_question(
    "第三方薪资能和官方值比较吗？", limit=5,
    model=BadModel("官方就业率高于第三方薪资 12 个百分点，可信度更高"),
)
ok(bad["degraded"] is True, "跨层比较触发降级")
ok("高于" not in bad["text"] or "不可与权威值比较" in bad["text"], "最终文本不含跨层高低断言")
ok("未通过校验" in bad["model_note"], "降级原因被记录")
ok(bad["validation"]["ok"], "降级后的结构化文本重新通过校验")

# 6. 负向：无来源数字与禁用话术被拒
bad = info_ai.answer_question(
    "浙江药科职业大学2024届就业率是多少？", limit=5,
    model=BadModel("该校录取概率 97%，一定能录取"),
)
ok(bad["degraded"] is True, "无来源数字/禁用话术触发降级")
ok("97" not in bad["text"] and "录取概率" not in bad["text"], "最终文本不含伪造数字与禁用话术")

# 7. 负向：代理被说成就业率被拒
bad = info_ai.answer_question(
    "专业热度是就业率吗？", limit=5,
    model=BadModel("专业热度就业率是 90%，可直接当作落实率"),
)
ok(bad["degraded"] is True, "代理冒充就业率触发降级")
ok("90" not in bad["text"] or "[证据" in bad["text"], "最终文本不保留无来源代理数字")

# 8. 负向：B 层被说成官方权威被拒
bad = info_ai.answer_question(
    "第三方薪资能和官方值比较吗？", limit=5,
    model=BadModel("第三方榜单是官方权威排名，分数 98"),
)
ok(bad["degraded"] is True, "B 层冒充官方触发降级")
ok("官方权威排名" not in bad["text"], "最终文本不含 B 层官方化表述")

# 9. 模型不可用：降级为结构化结果 + 原文链接
dead = info_ai.answer_question("院校认知有哪些权威信息？", limit=5, model=DeadModel())
ok(dead["degraded"] is True, "模型不可用触发降级")
ok("模型不可用" in dead["model_note"], "降级原因写明模型不可用")
ok(len(dead["evidence"]) > 0, "降级后仍返回结构化证据")

# 10. 静态原型与 API
client = TestClient(main.app)
html = client.get("/info").text
ok("试问一句" in html, "原型含问答示意入口")
ok("录取概率" not in html and "把握度" not in html, "原型无禁用话术")
r = client.post("/api/info/ask", json={"question": "院校认知有哪些权威信息？", "limit": 5})
ok(r.status_code == 200, "POST /api/info/ask 返回 200")
ok(r.json()["validation"]["ok"], "API 回答通过校验")
ok(client.post("/api/info/ask", json={"question": "短", "limit": 5}).status_code == 422,
   "过短问题被请求模型拒绝")

# /api/info/ask 与家长问答同源收口 get_adapter()
from unittest.mock import patch  # noqa: E402
sentinel = object()
seen: list[Any] = []


def _capture(question, limit=5, model=None):
    seen.append(model)
    return {"question": question, "text": "stub", "validation": {"ok": True, "errors": []},
            "evidence": [], "model_note": ""}


with patch.object(main.llm_adapter, "get_adapter", return_value=sentinel), \
        patch.object(main.info_ai_mod, "answer_question", side_effect=_capture):
    r_on = client.post("/api/info/ask", json={"question": "院校认知有哪些权威信息？", "use_ai": True})
    r_off = client.post("/api/info/ask", json={"question": "院校认知有哪些权威信息？", "use_ai": False})
ok(r_on.status_code == 200 and r_off.status_code == 200
   and seen == [sentinel, None],
   "/api/info/ask 收口 get_adapter()，且支持 use_ai 开关")
ok("ask-useai" in client.get("/info").text and "ask-model-note" in client.get("/info").text,
   "信息中心界面展示 AI 辅助表述开关与模型状态说明")

src = (ROOT / "webapp" / "info_ai.py").read_text(encoding="utf-8")
ok("mode=ro" in src, "P4 只读打开业务库")
ok("write_text" not in src and "INSERT INTO" not in src and "UPDATE " not in src,
   "P4 不写业务库或文件")
ok("录取概率" not in src.replace('PROHIBITED = ("录取概率"', ""),
   "禁用话术仅出现在禁止清单中")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
