"""预测结果领域服务：低置信度自动标记需要人工复核，关联模型版本和分类树。

确认预测时只允许「适用类别」与预测类别匹配的已生效置信度规则参与判分，
并把判定瞬间的规则快照固化成分类阈值适用回执，随预测留存，
供办件人核对判分、供人工复核详情页回查原判分结果。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services import threshold_eval
from app.store import store


class PredictionService(BaseModuleService):
    MODULE = "prediction"
    ENTITY = "预测结果"
    OPERATION_TERM = "确认预测"
    LIST_FIELDS = ["案例编号", "预测类别", "置信度", "门槛来源", "模型版本", "登记编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["案例编号", "预测类别", "置信度"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认预测": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    @staticmethod
    def _to_float(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _evaluate(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        """按预测类别取适用的已生效规则判定，类别外规则一律不参与。"""
        confidence = self._to_float(entry.get("置信度"))
        if confidence is None:
            return None
        return threshold_eval.evaluate(str(entry.get("预测类别", "")), confidence)

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 复核队列是独立模块，跨模块写入须在预测事务提交后单独落库，
        # 否则 store.edit 的快照事务不会保存其它模块的改动。
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action)
            entry, message = result
            dispatch_receipt = entry.get("阈值回执") if entry is not None else None
            dispatch_hit = bool(entry and entry.get("abnormal") and entry.get("status") == "已确认")
        if entry is None:
            return result
        if action == "确认预测" and dispatch_hit:
            self._dispatch_review(entry_id, dispatch_receipt)
        elif action == "撤回记录":
            self._cancel_dispatched_reviews(entry_id)
        return result

    def _cancel_dispatched_reviews(self, prediction_id: int) -> None:
        """预测撤单时撤下由它分流产生的待办，避免无效通知残留在可办队列。"""
        with store.edit("review"):
            for row in store.rows("review"):
                if row.get("预测编号") != prediction_id or not row.get("pending"):
                    continue
                if row.get("阈值回执") is None:
                    continue
                row["status"] = "已撤回"
                row["pending"] = False
                row["abnormal"] = False
                row["失效原因"] = "关联预测已撤单，分流通知失效"

    def _dispatch_review(self, prediction_id: int, receipt: dict[str, Any] | None) -> None:
        """低置信度命中后向人工复核队列分流，通知自带回执快照。"""
        with store.edit("review"):
            rows = store.rows("review")
            for row in rows:
                if row.get("预测编号") == prediction_id and row.get("pending"):
                    # 同一预测已有待办时不重复分流，沿用原回执。
                    return
            new_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
            rows.append({
                "id": new_id,
                "status": "待确认",
                "pending": True,
                "abnormal": False,
                "预测编号": prediction_id,
                "复核人员": "待分派",
                "复核意见": "",
                "最终类别": "",
                "门槛来源": self._receipt_summary(receipt),
                "阈值回执": receipt,
                "失效原因": "",
                "登记编号": f"REVI-{new_id:04d}",
                "负责人": "待分派",
                "附注": "预测确认低置信度自动分流",
            })

    @staticmethod
    def _receipt_summary(receipt: dict[str, Any] | None) -> str:
        if not receipt:
            return "无适用规则"
        if receipt.get("门槛来源") == "无适用规则":
            return "无适用规则"
        return f"{receipt.get('门槛来源')}｜阈值{receipt.get('最低阈值')}｜{receipt.get('规则编号')}"

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        if target == "已确认":
            receipt = self._evaluate(entry)
            if receipt is not None:
                # 固化本次确认实际采用的判定依据；历史回执保留在回执历史中，
                # 规则后续被更正或撤下也不影响旧预测的回查。
                history = list(entry.get("回执历史") or [])
                if entry.get("阈值回执"):
                    history.append(entry["阈值回执"])
                entry["回执历史"] = history
                entry["阈值回执"] = receipt
                entry["门槛来源"] = self._receipt_summary(receipt)
                entry["abnormal"] = bool(receipt.get("命中"))
            else:
                entry["abnormal"] = False
        else:
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        return entry, f"{self.ENTITY}已{action}"
