# Copyright 2026 Golok Technology
from odoo.exceptions import ValidationError
from .test_operations import TestOperations


class TestReleaseRemoval(TestOperations):
    # Do not run inherited business tests a second time under this class.
    pass


def test_release_removal_blocks_active_authorization(self):
    from ..hooks import assert_safe_removal
    batch, move = self.single()
    self.apply(batch)
    before = self.native()
    with self.assertRaises(ValidationError):
        assert_safe_removal(self.env)
    module = self.env['ir.module.module'].search([('name', '=', 'gt_shortage_allocation_rules')])
    with self.assertRaises(ValidationError):
        module.button_uninstall()
    self.assertEqual(module.state, 'installed')
    self.assertEqual(before, self.native())
    self.assertEqual(batch.state, 'applied')


# Use a single dedicated case with the same meaningful integration fixture.
for _name in dir(TestOperations):
    if _name.startswith('test_'):
        setattr(TestReleaseRemoval, _name, None)
TestReleaseRemoval.test_release_removal_blocks_active_authorization = test_release_removal_blocks_active_authorization
