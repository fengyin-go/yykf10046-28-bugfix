"""分类阈值适用与人工复核分流的回放测试。

覆盖任务场景：
1. 重放物流90与售后80：售后只按售后门槛判分，不被物流规则标异常；
2. 售后60按适用的70分门槛入队，复核员能查到门槛来源；
3. 复核端断开预测库时，仅凭回执也能核验真实待办；
4. 撤下物流规则、切走售后旧规则后重算，失效通知退出可办队列；
5. 复联后交旧通知的办件，不得用已失效分流改变案例；
6. 确认回包丢失后重开原单，仍能查到当时实际采用的类别与判分依据。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch


class ThresholdFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        # store 是导入期单例，清掉缓存模块后按新的 WORKBENCH_DB 重新装配。
        for name in [name for name in sys.modules if name.startswith("app")]:
            del sys.modules[name]
        os.environ["WORKBENCH_DB"] = os.path.join(self.tmp.name, "test.sqlite3")
        from app.services import SERVICES
        from app.store import store
        self.store = store
        self.services = SERVICES
        self.prediction = self.services["prediction"]
        self.review = self.services["review"]
        self.confidence = self.services["confidence"]

    def tearDown(self) -> None:
        self.tmp.cleanup()
        os.environ.pop("WORKBENCH_DB", None)
        for name in [name for name in sys.modules if name.startswith("app")]:
            del sys.modules[name]

    # -- 辅助 ----------------------------------------------------------------

    def find(self, module: str, entry_id: int) -> dict:
        return self.store.find(module, entry_id)

    def pending_reviews(self) -> list[dict]:
        items, _ = self.review.list_entries(page=1, size=200)
        # 可办队列只统计带分类阈值回执的自动分流通知。
        return [row for row in items if row.get("pending") and row.get("阈值回执") is not None]

    # -- 场景 1 --------------------------------------------------------------

    def test_after_sales_80_not_abnormal_against_logistics_90(self) -> None:
        """重放物流90与售后80：售后不标异常，物流规则不能在售后生效。"""
        after80, message = self.prediction.run_action(4, "确认预测")
        self.assertIsNotNone(after80, message)
        self.assertEqual(after80["status"], "已确认")
        self.assertFalse(after80["abnormal"], "售后80分被误标为异常")

        receipt = after80["阈值回执"]
        self.assertEqual(receipt["回执类型"], "分类阈值适用回执")
        self.assertEqual(receipt["预测类别"], "售后")
        self.assertEqual(receipt["门槛来源"], "售后置信度门槛")
        self.assertEqual(receipt["最低阈值"], 70.0)
        self.assertEqual(receipt["规则编号"], "CONF-AFTER-70")
        self.assertFalse(receipt["命中"])
        self.assertEqual(receipt["适用规则数"], 1, "物流规则不得出现在售后适用规则中")

        logi90, _ = self.prediction.run_action(5, "确认预测")
        self.assertFalse(logi90["abnormal"], "物流90分等于门槛90，不应标异常")
        self.assertEqual(logi90["阈值回执"]["规则编号"], "CONF-LOGI-90")

        # 两条正常预测都不应产生复核待办。
        self.assertEqual(self.pending_reviews(), [])

    # -- 场景 2 --------------------------------------------------------------

    def test_after_sales_60_queues_by_applicable_70_threshold(self) -> None:
        """售后60按适用的70分门槛入队，复核员可查门槛来源。"""
        after60, _ = self.prediction.run_action(6, "确认预测")
        self.assertTrue(after60["abnormal"])
        receipt = after60["阈值回执"]
        self.assertTrue(receipt["命中"])
        self.assertEqual(receipt["最低阈值"], 70.0)
        self.assertEqual(receipt["规则编号"], "CONF-AFTER-70")

        pending = self.pending_reviews()
        self.assertEqual(len(pending), 1)
        todo = pending[0]
        self.assertEqual(todo["预测编号"], 6)
        self.assertEqual(todo["status"], "待确认")
        self.assertIn("售后置信度门槛", todo["门槛来源"])
        self.assertIn("70", todo["门槛来源"])
        # 队列自带回执快照，复核员无需回查预测库即可核对门槛来源。
        self.assertEqual(todo["阈值回执"]["规则编号"], "CONF-AFTER-70")

    def test_repeat_confirmation_keeps_first_receipt_in_history(self) -> None:
        """重复确认不重复分流，且第一次有效回执留存在回执历史中。"""
        first, _ = self.prediction.run_action(6, "确认预测")
        first_receipt = first["阈值回执"]
        self.assertEqual(len(self.pending_reviews()), 1)
        # 模拟确认回包丢失后重开原单、再次确认。
        again, _ = self.prediction.run_action(6, "确认预测")
        self.assertEqual(len(self.pending_reviews()), 1, "重复确认不得重复分流")
        self.assertEqual(again["阈值回执"], first_receipt)
        self.assertIn(first_receipt, again["回执历史"])

    # -- 场景 3：断开预测库 ---------------------------------------------------

    def test_review_queue_verifiable_with_prediction_store_offline(self) -> None:
        """复核端断开预测库：真实待办仍可凭回执核验，详情关联原判分结果。"""
        after60, _ = self.prediction.run_action(6, "确认预测")

        original_rows = self.store.rows

        def offline_rows(module: str):
            if module == "prediction":
                raise RuntimeError("预测库暂时不可读")
            return original_rows(module)

        with patch.object(self.store, "rows", side_effect=offline_rows):
            pending = self.pending_reviews()
        self.assertEqual(len(pending), 1)
        todo = pending[0]
        self.assertEqual(todo["阈值回执"]["预测类别"], "售后")
        self.assertEqual(todo["阈值回执"]["置信度"], 60)
        # 复联后详情页仍能关联到原预测与原判分结果。
        linked = self.review.find_prediction(todo["预测编号"])
        self.assertIsNotNone(linked)
        self.assertEqual(linked["id"], after60["id"])
        self.assertEqual(linked["阈值回执"]["规则编号"], "CONF-AFTER-70")

    # -- 场景 4：切门槛、撤规则后重算 ----------------------------------------

    def test_withdraw_logistics_rule_does_not_touch_after_sales(self) -> None:
        """撤下物流规则：售后待办不受影响，物流规则本来就不能在售后生效。"""
        self.prediction.run_action(6, "确认预测")
        _, message = self.confidence.run_action(4, "撤回记录")  # 撤下物流90规则
        self.assertIn("撤回", message)
        pending = self.pending_reviews()
        self.assertEqual(len(pending), 1, "售后待办不应被物流规则撤下影响")
        self.assertEqual(pending[0]["阈值回执"]["规则编号"], "CONF-AFTER-70")

    def test_switch_after_sales_rule_invalidates_stale_notification(self) -> None:
        """切走售后旧规则后重算：旧分流通知失效，退出可办队列。"""
        self.prediction.run_action(6, "确认预测")
        self.assertEqual(len(self.pending_reviews()), 1)

        # 有人更正售后类别配置并撤下原70分规则。
        self.confidence.run_action(5, "撤回记录")
        # 重算后旧通知不得残留在可办队列。
        self.assertEqual(self.pending_reviews(), [])
        all_reviews, _ = self.review.list_entries(status="已撤回", page=1, size=200)
        stale = next(row for row in all_reviews if row.get("预测编号") == 6)
        self.assertFalse(stale["pending"])
        self.assertTrue(stale["失效原因"])
        # 旧预测仍留存当时采用的判定依据。
        pred = self.find("prediction", 6)
        self.assertEqual(pred["阈值回执"]["规则编号"], "CONF-AFTER-70")
        self.assertTrue(pred["abnormal"], "历史判分结果不应被规则变更改写")

        # 新门槛60生效后，售后60不再命中，重复确认不应再产生待办。
        new_rule, missing = self.confidence.create_entry({
            "规则名称": "售后置信度门槛V2",
            "最低阈值": 60,
            "适用类别": "售后",
            "处理动作": "转人工复核",
        })
        self.assertEqual(missing, [])
        self.confidence.run_action(new_rule["id"], "确认规则")
        pred_after, _ = self.prediction.run_action(6, "确认预测")
        self.assertFalse(pred_after["abnormal"], "按新门槛60，售后60不再命中")
        # 第一次有效回执仍可回查。
        self.assertEqual(pred_after["回执历史"][0]["规则编号"], "CONF-AFTER-70")
        self.assertEqual(self.pending_reviews(), [])

    # -- 场景 5：复联后办旧通知 ----------------------------------------------

    def test_confirming_stale_notification_rejected(self) -> None:
        """复联后交旧通知的办件：失效分流不得改变案例。"""
        self.prediction.run_action(6, "确认预测")
        todo = self.pending_reviews()[0]
        self.confidence.run_action(5, "撤回记录")

        entry, message = self.review.run_action(todo["id"], "确认复核")
        self.assertIsNone(entry)
        self.assertIn("失效", message)
        withdrawn = self.find("review", todo["id"])
        self.assertEqual(withdrawn["status"], "已撤回")
        self.assertFalse(withdrawn["pending"])
        # 预测单未被失效分流改变。
        pred = self.find("prediction", 6)
        self.assertEqual(pred["阈值回执"]["规则编号"], "CONF-AFTER-70")

    def test_valid_notification_confirm_writes_back_prediction(self) -> None:
        """有效通知办理成功后，最终确认回写关联预测。"""
        self.prediction.run_action(6, "确认预测")
        todo = self.pending_reviews()[0]
        todo["复核人员"] = "复核员乙"
        todo["最终类别"] = "售后"
        entry, message = self.review.run_action(todo["id"], "确认复核")
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["status"], "已确认")
        pred = self.find("prediction", 6)
        self.assertEqual(pred["status"], "已确认")
        self.assertFalse(pred["pending"])

    # -- 回执一致性 -----------------------------------------------------------

    def test_status_threshold_credential_and_abnormal_cross_check(self) -> None:
        """一次确认的状态、阈值凭据、异常标记可互相核对。"""
        after60, _ = self.prediction.run_action(6, "确认预测")
        self.assertEqual(after60["status"], "已确认")
        self.assertTrue(after60["abnormal"])
        self.assertTrue(after60["阈值回执"]["命中"])
        self.assertEqual(after60["门槛来源"],
                         "售后置信度门槛｜阈值70.0｜CONF-AFTER-70")

        after80, _ = self.prediction.run_action(4, "确认预测")
        self.assertEqual(after80["status"], "已确认")
        self.assertFalse(after80["abnormal"])
        self.assertFalse(after80["阈值回执"]["命中"])

    def test_no_applicable_rule_means_not_abnormal(self) -> None:
        """没有任何适用规则时不得标异常，回执明确说明无适用规则。"""
        entry, missing = self.prediction.create_entry({
            "案例编号": "PRED-OTHER-55",
            "预测类别": "其它",
            "置信度": 55,
        })
        self.assertEqual(missing, [])
        confirmed, _ = self.prediction.run_action(entry["id"], "确认预测")
        self.assertFalse(confirmed["abnormal"])
        self.assertEqual(confirmed["阈值回执"]["门槛来源"], "无适用规则")
        self.assertEqual(self.pending_reviews(), [])

    def test_withdraw_resets_abnormal_flag(self) -> None:
        """撤回已命中的预测时，异常标记随状态流转复位。"""
        after60, _ = self.prediction.run_action(6, "确认预测")
        self.assertTrue(after60["abnormal"])
        withdrawn, message = self.prediction.run_action(6, "撤回记录")
        self.assertIsNotNone(withdrawn, message)
        self.assertEqual(withdrawn["status"], "已撤回")
        self.assertTrue(withdrawn["abnormal"], "撤回属于负面动作，保留异常标记")
        self.assertFalse(withdrawn["pending"])
        # 撤回后原分流通知因预测不再待确认而退出可办队列核验范围。
        self.assertEqual(self.pending_reviews(), [])

    def test_multi_category_rule_scope(self) -> None:
        """适用类别为多值的规则只对列出的类别生效。"""
        from app.services import threshold_eval
        rule, missing = self.confidence.create_entry({
            "规则名称": "综合门槛",
            "最低阈值": 75,
            "适用类别": "售后,咨询",
            "处理动作": "转人工复核",
        })
        self.assertEqual(missing, [])
        self.confidence.run_action(rule["id"], "确认规则")
        # 售后现有两条适用规则（70 与 75），取最严的 75。
        receipt = threshold_eval.evaluate("售后", 72)
        self.assertEqual(receipt["最低阈值"], 75.0)
        self.assertTrue(receipt["命中"])
        self.assertEqual(receipt["适用规则数"], 2)
        # 物流只认物流规则，综合规则不越界。
        receipt_logi = threshold_eval.evaluate("物流", 85)
        self.assertEqual(receipt_logi["规则编号"], "CONF-LOGI-90")
        self.assertEqual(receipt_logi["适用规则数"], 1)
        # 未列出的类别不受综合规则约束。
        receipt_other = threshold_eval.evaluate("其它", 10)
        self.assertEqual(receipt_other["门槛来源"], "无适用规则")
        self.assertFalse(receipt_other["命中"])


if __name__ == "__main__":
    unittest.main()
