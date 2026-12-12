"""HITL_ATTR_PREFIX=NONE sends the store's bare attribute names (mrn, hitl_status, ...)."""
import importlib
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def reva_with(prefix):
    env = {} if prefix is None else {"HITL_ATTR_PREFIX": prefix}
    with mock.patch.dict(os.environ, env, clear=False):
        if prefix is None:
            os.environ.pop("HITL_ATTR_PREFIX", None)
        import common.reva as reva
        return importlib.reload(reva)


class HitlPrefix(unittest.TestCase):
    def tearDown(self):
        reva_with(None)

    def test_none_means_the_bare_names(self):
        r = reva_with("NONE")
        self.assertEqual(r.HITL_ATTR_PREFIX, "")
        self.assertEqual(r._hitl_context({"status": "approved", "approver": "sub1", "approval_id": "a1"}),
                         {"hitl_status": "approved", "hitl_approver": "sub1", "hitl_approval_id": "a1"})

    def test_none_is_not_case_sensitive(self):
        self.assertEqual(reva_with(" none ").HITL_ATTR_PREFIX, "")

    def test_a_prefix_is_still_applied(self):
        r = reva_with("MyStore_")
        self.assertEqual(r._hitl_context({"status": "rejected"}), {"MyStore_hitl_status": "rejected"})

    def test_unset_keeps_the_old_default(self):
        self.assertEqual(reva_with(None).HITL_ATTR_PREFIX, "HealthsphereClinicalApp_")


if __name__ == "__main__":
    unittest.main()
