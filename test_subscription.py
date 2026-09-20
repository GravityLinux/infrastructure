"""Offline subscription lifecycle tests; never calls AWS."""
import copy
import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock

spec = importlib.util.spec_from_file_location("activation", Path(__file__).with_name("activate-pro.py"))
activation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(activation)


def response(status="ACTIVE", **changes):
    sub = dict(arn="subscription", planFamily="CloudFront", planTier="PRO",
               resourceArns=["distribution", "waf", "zone"], status=status)
    sub.update(changes)
    return {"subscription": sub, "eTag": "current-etag"}


class ActivationTests(unittest.TestCase):
    def run_activation(self, call, **kwargs):
        activation.activate("subscription", "distribution", "waf", call=call,
                            sleep=lambda _: None, attempts=3, **kwargs)

    def test_active_is_idempotent(self):
        call = Mock(return_value=response())
        self.run_activation(call)
        call.assert_called_once_with("get-subscription", "--arn", "subscription")

    def test_approval_then_sync_then_active(self):
        call = Mock(side_effect=[response("PENDING_APPROVAL"), {},
                                 response("SYNC_IN_PROGRESS"), response()])
        self.run_activation(call)
        self.assertEqual(call.call_args_list[1].args,
                         ("approve-paid-subscription", "--arn", "subscription",
                          "--if-match", "current-etag"))

    def test_reject_wrong_identity_plan_resources_or_pending_change(self):
        for changes in [dict(arn="other"), dict(planFamily="other"),
                        dict(planTier="BUSINESS"), dict(currentPlanTier="PREMIUM"),
                        dict(usageLevel="CF_PREMIUM_L2"),
                        dict(resourceArns=["other", "waf"]),
                        dict(resourceArns=["distribution", "other"]),
                        dict(scheduledChange={"type": "CANCEL"})]:
            with self.subTest(changes=changes):
                call = Mock(return_value=response("PENDING_APPROVAL", **changes))
                with self.assertRaises(RuntimeError):
                    self.run_activation(call)
                self.assertEqual(call.call_count, 1)

    def test_check_only_never_approves(self):
        for status in ["ACTIVE", "PENDING_APPROVAL", "SYNC_IN_PROGRESS", "FAILED"]:
            with self.subTest(status=status):
                call = Mock(return_value=response(status))
                if status == "ACTIVE":
                    self.run_activation(call, check_only=True)
                else:
                    with self.assertRaises(RuntimeError):
                        self.run_activation(call, check_only=True)
                self.assertEqual(call.call_count, 1)

    def test_failure_and_unknown_status_stop(self):
        for status in ["FAILED", "CANCELLED", "unexpected"]:
            with self.subTest(status=status), self.assertRaises(RuntimeError):
                self.run_activation(Mock(return_value=response(status)))

    def test_sync_timeout(self):
        call = Mock(return_value=response("SYNC_IN_PROGRESS"))
        with self.assertRaisesRegex(RuntimeError, "Timed out"):
            self.run_activation(call)
        self.assertEqual(call.call_count, 3)

    def test_api_error_stops(self):
        call = Mock(side_effect=subprocess.CalledProcessError(1, "aws"))
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_activation(call)

    def test_missing_fields_stop(self):
        bad = copy.deepcopy(response())
        del bad["subscription"]["resourceArns"]
        with self.assertRaises(KeyError):
            self.run_activation(Mock(return_value=bad))


if __name__ == "__main__":
    unittest.main()
