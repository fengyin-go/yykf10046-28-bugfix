"""分类阈值适用判定：只允许与预测类别匹配的已生效规则参与判分。

判定结果以「分类阈值适用回执」的形式返回，回执在确认瞬间固化规则快照，
后续规则被更正或撤下都不会改写旧预测留存的判定依据，供人工复核回查。
"""
from __future__ import annotations

from typing import Any

from app.store import store

RULE_STATUS_EFFECTIVE = "已确认"
RECEIPT_KIND = "分类阈值适用回执"


def rule_applies(rule: dict[str, Any], category: str) -> bool:
    """规则仅在「已确认」且适用类别覆盖预测类别时生效。

    适用类别支持单值或逗号/顿号分隔的多值；空白或缺省视为不适用，
    避免物流规则被错误套用到售后预测上。
    """
    if rule.get("status") != RULE_STATUS_EFFECTIVE:
        return False
    raw = str(rule.get("适用类别", "")).strip()
    if not raw:
        return False
    scopes = [part.strip() for part in raw.replace("、", ",").split(",")]
    return category in scopes


def applicable_rules(category: str) -> list[dict[str, Any]]:
    """返回对指定类别生效的置信度规则，按阈值从严到宽排序。"""
    matched = [
        rule for rule in store.rows("confidence")
        if rule_applies(rule, category)
    ]
    return sorted(matched, key=lambda rule: float(rule.get("最低阈值", 0) or 0), reverse=True)


def evaluate(category: str, confidence: float) -> dict[str, Any]:
    """用适用于该类别的已生效规则判定置信度，返回可核对的阈值回执。

    回执只记录确认当时实际参与判定的规则快照：
    - 没有任何适用规则时标记为「无适用规则」，预测不会被标异常；
    - 存在适用规则时取最严（阈值最高）的一条作为门槛来源；
    - confidence 低于门槛即命中，需要进入人工复核队列。
    """
    rules = applicable_rules(category)
    if not rules:
        return {
            "回执类型": RECEIPT_KIND,
            "预测类别": category,
            "置信度": confidence,
            "适用规则数": 0,
            "门槛来源": "无适用规则",
            "规则编号": None,
            "规则名称": None,
            "最低阈值": None,
            "处理动作": None,
            "规则状态": None,
            "命中": False,
        }
    gate = rules[0]
    threshold = float(gate.get("最低阈值", 0) or 0)
    hit = confidence < threshold
    return {
        "回执类型": RECEIPT_KIND,
        "预测类别": category,
        "置信度": confidence,
        "适用规则数": len(rules),
        "门槛来源": str(gate.get("规则名称", "")),
        "规则编号": gate.get("登记编号"),
        "规则名称": gate.get("规则名称"),
        "最低阈值": threshold,
        "处理动作": gate.get("处理动作"),
        "规则状态": gate.get("status"),
        "命中": hit,
    }


def is_receipt_current(receipt: dict[str, Any] | None) -> bool:
    """核对历史回执对应的规则当前是否仍然生效且门槛未变。

    复核端在断开预测库的情况下，也可以仅凭队列里固化的回执与当前
    已生效规则核对，确认旧分流通知是否仍然有效。
    """
    if not receipt or receipt.get("回执类型") != RECEIPT_KIND:
        return False
    if receipt.get("门槛来源") == "无适用规则":
        return not applicable_rules(str(receipt.get("预测类别", "")))
    rule_id = receipt.get("规则编号")
    category = str(receipt.get("预测类别", ""))
    for rule in store.rows("confidence"):
        if rule.get("登记编号") != rule_id:
            continue
        if not rule_applies(rule, category):
            return False
        try:
            if float(rule.get("最低阈值", 0) or 0) != float(receipt.get("最低阈值", 0) or 0):
                return False
        except (TypeError, ValueError):
            return False
        return True
    return False
