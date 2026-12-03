"""人工复核领域服务：复核确认后最终类别回写关联预测，纠错触发标注更新。

复核队列是独立于预测库的待办队列：分流通知在入队时固化分类阈值适用回执，
即使复核端暂时读不到预测库，也能凭回执与当前已生效规则核对通知是否仍然有效。
规则被撤下或更正后，失效通知会自动退出可办队列，不残留在办件人眼前。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services import threshold_eval
from app.store import store


class ReviewService(BaseModuleService):
    MODULE = "review"
    ENTITY = "人工复核"
    OPERATION_TERM = "确认复核"
    LIST_FIELDS = ["预测编号", "复核人员", "复核意见", "最终类别", "门槛来源", "登记编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["预测编号", "复核人员", "复核意见"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认复核": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def find_prediction(self, pred_id: Any) -> dict[str, Any] | None:
        """按预测主键或案例编号查找关联预测记录。"""
        for row in store.rows("prediction"):
            if row.get("id") == pred_id or str(row.get("案例编号", "")) == str(pred_id):
                return row
        return None

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        # 用回执核验真实待办：失效的分流通知退出可办队列。
        # 全程只读 confidence 规则与队列自身快照，不依赖预测库，
        # 复核端与预测库断开时依然可以完成核验。
        with store.edit(self.MODULE):
            for row in store.rows(self.MODULE):
                if not row.get("pending") or row.get("status") != "待确认":
                    continue
                receipt = row.get("阈值回执")
                # 只有带回执的自动分流通知才参与回执核验；
                # 人工登记的复核单没有分流回执，保持原有流转。
                if receipt is None:
                    continue
                if threshold_eval.is_receipt_current(receipt):
                    continue
                row["status"] = "已撤回"
                row["pending"] = False
                row["abnormal"] = False
                row["失效原因"] = "分流依据的阈值规则已撤下或更正，通知失效"
        return super().list_entries(
            filters=filters, keyword=keyword, status=status, page=page, size=size)

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 预测回写属于跨模块改动，须在复核事务提交后单独落库。
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action)
        entry, _ = result
        if entry is not None and action == "确认复核":
            self._writeback_prediction(entry)
        return result

    def _writeback_prediction(self, entry: dict[str, Any]) -> None:
        with store.edit("prediction"):
            pred = self.find_prediction(entry.get("预测编号"))
            if pred is not None:
                pred["status"] = "已确认"
                pred["pending"] = False

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        if target == "已确认":
            # 办件前再次核验：已失效的分流通知不得改变案例，
            # 必须按当前生效规则重新分流后才能办理。
            receipt = entry.get("阈值回执")
            if receipt is not None and not threshold_eval.is_receipt_current(receipt):
                entry["status"] = "已撤回"
                entry["pending"] = False
                entry["失效原因"] = "分流依据的阈值规则已撤下或更正，通知失效"
                return None, "分流通知已失效：所依据的阈值规则不再生效，请按当前规则重新分流"
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"
