import unittest
from workbench.copy_policy import is_protected_copy_name, require_editable_copy


class CopyPolicyTests(unittest.TestCase):
    def test_names_are_display_metadata_not_locks(self):
        for name in ('TRLR', '交付留档', '未锁定', 'Protected portrait', 'read-only style', ''):
            self.assertFalse(is_protected_copy_name(name))
            self.assertEqual(require_editable_copy({'copy_name': name, 'edit_protected': False}), name)

    def test_explicit_protection_is_respected_despite_rename(self):
        for name in ('TRLR', 'Renamed'):
            with self.assertRaisesRegex(ValueError, 'protected'):
                require_editable_copy({'copy_name': name, 'edit_protected': True})

    def test_invalid_metadata_requires_another_read(self):
        with self.assertRaisesRegex(ValueError, 'Invalid'):
            require_editable_copy({'copy_name': None})
