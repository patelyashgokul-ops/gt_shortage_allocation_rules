# Copyright 2026 Golok Technology
from odoo.exceptions import ValidationError
from odoo.tests.common import tagged
from .common import AllocationCase
from .test_operations import TestOperations


@tagged('post_install', '-at_install')
class TestReleaseRemoval(AllocationCase):
    single = TestOperations.single
    apply = TestOperations.apply
    wizard = TestOperations.wizard
    native = TestOperations.native

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.user.group_ids |= cls.env.ref('gt_shortage_allocation_rules.group_manager')
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        cls.warehouse.out_type_id.reservation_method = 'manual'
        cls.product = cls.make_product('Removal authorization fixture')
        cls.customer = cls.make_customer('Removal customer')
        cls.policy = cls.make_policy(cls.warehouse, cls.product)
        cls.manager = cls.make_user('release_removal_manager', role='manager')
        cls.manager.group_ids |= cls.env.ref('stock.group_stock_manager') | cls.env.ref('sales_team.group_sale_manager')
        cls.env.company.allocation_reviewer_id = cls.manager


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


TestReleaseRemoval.test_release_removal_blocks_active_authorization = test_release_removal_blocks_active_authorization
