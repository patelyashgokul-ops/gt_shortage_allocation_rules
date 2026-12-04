# Copyright 2026 Golok Technology
from odoo.tests.common import tagged
from . import test_stock_execution


@tagged('post_install', '-at_install')
class TestOperations(test_stock_execution.TestStockExecution):
    """Operations tests are selected explicitly while integration is developed."""

    def apply(self, batch):
        return self.wizard(batch, 'apply').action_confirm()

    def test_operations_apply_real_stock(self):
        batch = self.approved()
        self.apply(batch)
        self.assertEqual(batch.state, 'applied')
        self.assertEqual(batch.actual_reserved_quantity, 60)
        self.assertEqual(sum(batch.line_ids.stock_move_id.mapped('quantity')), 60)
        self.assertEqual(sum(batch.entitlement_ids.mapped('applied_qty')), 60)
        self.assertEqual(batch.current_managed_reserved, 60)
        self.apply(batch) if batch.state == 'approved' else batch.action_apply()
        self.assertEqual(sum(batch.line_ids.stock_move_id.mapped('quantity')), 60)
