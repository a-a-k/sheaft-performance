import unittest

from stand_summary import check_schedule


class CapacityReferenceTest(unittest.TestCase):
    def setUp(self):
        common = dict(block=4, scenario="0.95", pilot="public-run")
        self.observation = dict(common, data=[dict(rate=47.5, duration_s=600, warm_s=15)])
        self.forecast = dict(common, levels=[[47.5, 615, 15]])
        self.ref = dict(pilot_capacity_rps=50, pilot_boot_id="vm1", target_boot_id="vm1", same_runner=True)

    def test_local_pilot_and_frozen_rate(self):
        self.observation["capacity_reference"] = self.forecast["capacity_reference"] = self.ref
        self.assertEqual(check_schedule(self.observation, self.forecast, True), self.ref)
        self.observation["data"][0]["rate"] = 50
        with self.assertRaisesRegex(ValueError, "schedule"):
            check_schedule(self.observation, self.forecast, True)

    def test_cross_vm_calibration_is_rejected_even_with_same_offered_rate(self):
        different_vm = dict(self.ref, target_boot_id="vm2", same_runner=False)
        self.observation["capacity_reference"] = self.forecast["capacity_reference"] = different_vm
        with self.assertRaisesRegex(ValueError, "VM boot"):
            check_schedule(self.observation, self.forecast, True)

    def test_legacy_data_are_readable_but_cannot_verify_local_capacity(self):
        self.assertIsNone(check_schedule(self.observation, self.forecast, False))
        with self.assertRaisesRegex(ValueError, "VM boot"):
            check_schedule(self.observation, self.forecast, True)
