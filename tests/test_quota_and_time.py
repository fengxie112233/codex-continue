from __future__ import annotations

import unittest

from codex_continue.engine import WeeklyStopTracker, classify_turn_error, evaluate_gate
from codex_continue.quota import (
    QuotaSnapshot,
    RateWindow,
    quota_from_account_response,
    quota_from_jsonl_rate_limits,
    quota_from_notification,
)
from codex_continue.timeutil import (
    BJT,
    default_stop_at,
    fmt_duration,
    parse_bjt_fields,
    stop_fields,
)


def make_quota(five=50, weekly=20, *, reset5=1_800_003_600, resetw=1_800_500_000):
    return QuotaSnapshot(
        five_hour=RateWindow(five, 300, reset5),
        weekly=RateWindow(weekly, 10080, resetw),
        ordinary_usage_allowed=True,
        spend_control_reached=False,
        plan_type="plus",
    )


class QuotaParsingTests(unittest.TestCase):
    def test_account_response_real_shape(self):
        raw = {
            "ordinaryUsageAllowed": True,
            "rateLimits": {
                "limitId": "codex",
                "primary": {"usedPercent": 46, "windowDurationMins": 300, "resetsAt": 1798291986},
                "secondary": {"usedPercent": 7, "windowDurationMins": 10080, "resetsAt": 1798878786},
                "planType": "plus",
            },
            "rateLimitsByLimitId": {
                "other": {"primary": {"usedPercent": 99, "windowDurationMins": 300}},
                "codex": {
                    "primary": {"usedPercent": 46, "windowDurationMins": 300, "resetsAt": 1798291986},
                    "secondary": {"usedPercent": 7, "windowDurationMins": 10080, "resetsAt": 1798878786},
                    "planType": "plus",
                },
            },
        }
        quota = quota_from_account_response(raw, 1798200000.0)
        self.assertEqual(quota.five_hour.used_percent, 46)
        self.assertEqual(quota.five_hour.remaining_percent, 54)
        self.assertEqual(quota.weekly.used_percent, 7)
        self.assertEqual(quota.weekly.remaining_percent, 93)
        self.assertTrue(quota.ordinary_usage_allowed)
        self.assertEqual(quota.plan_type, "plus")

    def test_rollout_snake_case(self):
        raw = {
            "limit_id": "codex",
            "primary": {"used_percent": 100.0, "window_minutes": 300, "resets_at": 1798181306},
            "secondary": {"used_percent": 65.0, "window_minutes": 10080, "resets_at": 1798343478},
            "plan_type": "plus",
        }
        quota = quota_from_jsonl_rate_limits(raw, 100.0)
        self.assertEqual(quota.five_hour.remaining_percent, 0)
        self.assertEqual(quota.weekly.used_percent, 65)

    def test_swapped_windows_are_still_identified_by_duration(self):
        raw = {
            "rateLimits": {
                "primary": {"usedPercent": 30, "windowDurationMins": 10080, "resetsAt": 10},
                "secondary": {"usedPercent": 80, "windowDurationMins": 300, "resetsAt": 20},
            }
        }
        quota = quota_from_account_response(raw, 0)
        self.assertEqual(quota.five_hour.used_percent, 80)
        self.assertEqual(quota.weekly.used_percent, 30)

    def test_notification_preserves_account_permission_fields(self):
        previous = QuotaSnapshot(
            five_hour=RateWindow(50, 300, 20),
            weekly=RateWindow(20, 10080, 100),
            ordinary_usage_allowed=True,
            spend_control_reached=False,
            plan_type="plus",
        )
        quota = quota_from_notification(
            {
                "rateLimits": {
                    "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 20},
                    "secondary": {"usedPercent": 21, "windowDurationMins": 10080, "resetsAt": 100},
                }
            },
            previous,
            1,
        )
        self.assertEqual(quota.five_hour.used_percent, 100)
        self.assertTrue(quota.ordinary_usage_allowed)
        self.assertEqual(quota.plan_type, "plus")

    def test_sparse_notification_does_not_clear_blocking_flags_or_other_window(self):
        previous = QuotaSnapshot(
            five_hour=RateWindow(50, 300, 20),
            weekly=RateWindow(20, 10080, 100),
            ordinary_usage_allowed=False,
            spend_control_reached=True,
            rate_limit_reached_type="rate_limit_reached",
            plan_type="plus",
        )
        # 只给 primary，并且把账号级字段显式写成 null。
        quota = quota_from_notification(
            {
                "rateLimits": {
                    "primary": {"usedPercent": 60, "windowDurationMins": 300, "resetsAt": 30},
                    "ordinaryUsageAllowed": None,
                    "spendControlReached": None,
                    "rateLimitReachedType": None,
                }
            },
            previous,
            2,
        )
        self.assertEqual(quota.five_hour.used_percent, 60)
        self.assertEqual(quota.weekly.used_percent, 20)  # 没有给 secondary，沿用旧窗口
        self.assertIs(quota.ordinary_usage_allowed, False)
        self.assertIs(quota.spend_control_reached, True)
        self.assertEqual(quota.rate_limit_reached_type, "rate_limit_reached")
        self.assertFalse(evaluate_gate(quota, True).allowed)

    def test_explicit_null_does_not_clear_already_unknown_prior_true(self):
        previous = QuotaSnapshot(
            five_hour=RateWindow(20, 300, 20),
            weekly=RateWindow(20, 10080, 100),
            ordinary_usage_allowed=True,
            spend_control_reached=False,
            plan_type="plus",
        )
        quota = quota_from_notification(
            {
                "rateLimits": {
                    "primary": {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": 20},
                    "ordinaryUsageAllowed": None,
                    "spendControlReached": None,
                }
            },
            previous,
            3,
        )
        self.assertIsNone(quota.ordinary_usage_allowed)
        self.assertIsNone(quota.spend_control_reached)
        self.assertEqual(quota.weekly.used_percent, 20)
        self.assertFalse(evaluate_gate(quota, True).allowed)

    def test_notification_missing_account_fields_keeps_previous_allowance(self):
        previous = QuotaSnapshot(
            five_hour=RateWindow(50, 300, 20),
            weekly=RateWindow(20, 10080, 100),
            ordinary_usage_allowed=True,
            spend_control_reached=False,
            plan_type="plus",
        )
        quota = quota_from_notification(
            {
                "rateLimits": {
                    "secondary": {"usedPercent": 21, "windowDurationMins": 10080, "resetsAt": 100},
                }
            },
            previous,
            4,
        )
        self.assertEqual(quota.five_hour.used_percent, 50)
        self.assertEqual(quota.weekly.used_percent, 21)
        self.assertTrue(evaluate_gate(quota, True).allowed)

    def test_full_read_with_null_permissions_blocks(self):
        raw = {
            "ordinaryUsageAllowed": None,
            "rateLimits": {
                "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 100},
                "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": 1000},
                "spendControlReached": None,
            },
        }
        quota = quota_from_account_response(raw, 0)
        self.assertEqual(evaluate_gate(quota, True).code, "usage_unavailable")
        raw["ordinaryUsageAllowed"] = True
        quota = quota_from_account_response(raw, 0)
        self.assertEqual(evaluate_gate(quota, True).code, "spend_control_unknown")


class GateTests(unittest.TestCase):
    def test_five_hour_full_blocks(self):
        decision = evaluate_gate(make_quota(five=100), True)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.code, "five_hour_exhausted")
        self.assertEqual(decision.reset_at, 1_800_003_600)

    def test_weekly_full_blocks_even_if_five_hour_available(self):
        decision = evaluate_gate(make_quota(five=10, weekly=100), True)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.code, "weekly_exhausted")

    def test_ordinary_not_allowed_blocks(self):
        quota = make_quota()
        quota = QuotaSnapshot(quota.five_hour, quota.weekly, ordinary_usage_allowed=False)
        self.assertEqual(evaluate_gate(quota, True).code, "usage_not_allowed")

    def test_unknown_safety_fields_fail_closed(self):
        quota = make_quota()
        unknown_ordinary = QuotaSnapshot(
            quota.five_hour, quota.weekly, ordinary_usage_allowed=None, spend_control_reached=False
        )
        self.assertEqual(evaluate_gate(unknown_ordinary, True).code, "usage_unavailable")
        unknown_spend = QuotaSnapshot(
            quota.five_hour, quota.weekly, ordinary_usage_allowed=True, spend_control_reached=None
        )
        self.assertEqual(evaluate_gate(unknown_spend, True).code, "spend_control_unknown")

    def test_missing_weekly_blocks_only_when_required(self):
        quota = QuotaSnapshot(
            RateWindow(10, 300, 50), None, ordinary_usage_allowed=True, spend_control_reached=False
        )
        self.assertEqual(evaluate_gate(quota, True).code, "missing_weekly")
        self.assertTrue(evaluate_gate(quota, False).allowed)

    def test_hold_only_until_expiry(self):
        quota = make_quota(five=10)
        self.assertEqual(evaluate_gate(quota, True, hold_until=200.0, now=100.0).code, "rate_error_hold")
        self.assertTrue(evaluate_gate(quota, True, hold_until=200.0, now=200.0).allowed)

    def test_missing_quota_is_fail_closed(self):
        self.assertEqual(evaluate_gate(None, True).code, "missing")


class WeeklyTrackerTests(unittest.TestCase):
    def test_start_full_does_not_immediately_stop(self):
        tracker = WeeklyStopTracker()
        self.assertFalse(tracker.observe(RateWindow(0, 10080, 1000)))
        self.assertFalse(tracker.observe(RateWindow(0, 10080, 1000)))
        self.assertFalse(tracker.restored)

    def test_consumed_then_restored(self):
        tracker = WeeklyStopTracker()
        self.assertFalse(tracker.observe(RateWindow(7, 10080, 1000)))
        self.assertTrue(tracker.seen_consumption)
        self.assertFalse(tracker.observe(RateWindow(8, 10080, 1000)))
        self.assertTrue(tracker.observe(RateWindow(0, 10080, 604900)))
        self.assertTrue(tracker.restored)

    def test_start_full_then_next_window_restored(self):
        tracker = WeeklyStopTracker()
        self.assertFalse(tracker.observe(RateWindow(0, 10080, 1000)))
        self.assertTrue(tracker.observe(RateWindow(0, 10080, 605800)))

    def test_small_resets_at_jitter_does_not_count_as_new_week(self):
        tracker = WeeklyStopTracker()
        self.assertFalse(tracker.observe(RateWindow(0, 10080, 1000)))
        self.assertFalse(tracker.observe(RateWindow(0, 10080, 1001)))
        self.assertFalse(tracker.restored)

    def test_nonzero_after_reset_does_not_stop(self):
        tracker = WeeklyStopTracker()
        self.assertFalse(tracker.observe(RateWindow(5, 10080, 1000)))
        self.assertFalse(tracker.observe(RateWindow(3, 10080, 605800)))


class TimeAndErrorTests(unittest.TestCase):
    def test_beijing_is_utc_plus_8(self):
        ts = parse_bjt_fields("2026-12-27", "08:30")
        self.assertEqual(ts, 1798331400.0)
        self.assertEqual(stop_fields(ts), ("2026-12-27", "08:30"))
        self.assertEqual(BJT.utcoffset(None).total_seconds(), 8 * 3600)

    def test_default_stop_is_future_and_whole_minute(self):
        now = parse_bjt_fields("2026-12-26", "16:55:20")
        target = default_stop_at(now, 8)
        self.assertGreater(target, now)
        self.assertEqual(stop_fields(target)[1], "00:55")
        self.assertEqual(int(target) % 60, 0)

    def test_duration_format(self):
        self.assertEqual(fmt_duration(3661), "01:01:01")
        self.assertEqual(fmt_duration(90061), "1天 01:01:01")
        self.assertEqual(fmt_duration(-5), "00:00:00")

    def test_classification(self):
        self.assertEqual(classify_turn_error({"message": "usage limit reached", "codexErrorInfo": "usageLimitExceeded"}), "quota")
        self.assertEqual(classify_turn_error({"message": "bad", "codexErrorInfo": "unauthorized"}), "auth")
        self.assertEqual(classify_turn_error({"message": "done", "codexErrorInfo": "contextWindowExceeded"}), "context")
        self.assertEqual(classify_turn_error({"message": "busy", "codexErrorInfo": "serverOverloaded"}), "transient")
        self.assertEqual(classify_turn_error({"message": "bad request", "codexErrorInfo": "badRequest"}), "fatal")
        self.assertEqual(
            classify_turn_error({"message": "HTTP 429", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}}}),
            "quota",
        )


if __name__ == "__main__":
    unittest.main()
