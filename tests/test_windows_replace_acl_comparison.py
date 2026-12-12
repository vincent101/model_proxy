"""Only a post-ReplaceFileW comparison may tolerate the observed control bit."""
import unittest

from core import discovery, windows_acl, windows_paths


class ReplaceACLComparisonTests(unittest.TestCase):
    def test_only_addition_of_auto_inherited_is_allowed(self):
        equivalent = windows_acl.replacefile_control_equivalent
        self.assertTrue(equivalent(0x9004, 0x9004))
        self.assertTrue(equivalent(0x9004, 0x9404))
        self.assertFalse(equivalent(0x9404, 0x9004))
        self.assertFalse(equivalent(0x9004, 0x8404))  # PROTECTED changed too
        self.assertFalse(equivalent(True, 0x401))

    def test_guarded_file_comparison_checks_remaining_fields(self):
        before = (b"owner", b"group", 0x9004, 1, True, False, b"header", (b"ace",))
        after = (*before[:2], 0x9404, *before[3:])
        self.assertTrue(discovery._windows_replaced_record_protection_matches(before, after))
        for changed in [
            (b"other", *after[1:]),
            (*after[:1], b"other", *after[2:]),
            (*after[:2], 0x8404, *after[3:]),
            (*after[:7], (b"other ace",)),
        ]:
            self.assertFalse(discovery._windows_replaced_record_protection_matches(before, changed))

    def test_path_evidence_comparison_checks_remaining_fields_and_rejects_unknown(self):
        values = (b"owner", b"group", b"user", "token", b"stats", 0x9004,
                  1, True, False, b"header", ((1, 0, 1, b"sid", b"ace"),), True, 0)
        before = repr(values).encode()
        after = repr((*values[:5], 0x9404, *values[6:])).encode()
        self.assertTrue(windows_paths.same_replaced_file_protection(before, after))
        changed_ace = repr((*values[:5], 0x9404, *values[6:10], (), *values[11:])).encode()
        self.assertFalse(windows_paths.same_replaced_file_protection(before, changed_ace))
        self.assertFalse(windows_paths.same_replaced_file_protection(before, b"bad"))


if __name__ == "__main__":
    unittest.main()
