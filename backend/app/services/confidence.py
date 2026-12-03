"""置信度规则领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

规则被确认、更正或撤下后，人工复核队列里引用该规则的分流通知需要重算：
仍有生效规则支撑的通知保留，失去依据的通知退出可办队列。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services import threshold_eval
from app.store import store


class ConfidenceService(BaseModuleService):
    MODULE = "confidence"
    ENTITY = "置信度规则"
    OPERATION_TERM = "确认规则"
    ACTION_HOLD = None
    LIST_FIELDS = ["规则名称", "最低阈值", "适用类别", "处理动作", "登记编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["规则名称", "最低阈值", "适用类别"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认规则": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(self, entry_id: int, action: str) -> tuple:
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action)
        entry, message = result
        if entry is not None and action in ("确认规则", "撤回记录"):
            self._recalculate_review_queue()
        return result

    @staticmethod
    def _recalculate_review_queue() -> None:
        """适用阈值调整后的重算：用回执核验每条待办，失效的通知撤下。"""
        with store.edit("review"):
            for row in store.rows("review"):
                if not row.get("pending") or row.get("status") != "待确认":
                    continue
                receipt = row.get("阈值回执")
                if receipt is None:
                    continue
                if threshold_eval.is_receipt_current(receipt):
                    continue
                row["status"] = "已撤回"
                row["pending"] = False
                row["abnormal"] = False
                row["失效原因"] = "适用阈值调整后重算：原分流规则已撤下或更正"
