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


def test_release_quota_distributor_native_quantities(self):
    self.product.name = 'Industrial Electrical Component'
    self.policy.strategy = 'quota'
    self.stock_fixture(self.warehouse, self.product, 700)
    moves = self.env['stock.move']
    for letter, demand, protected, quota in zip('ABCD', [400, 300, 200, 100], [50, 20, 20, 10], [50, 30, 15, 5]):
        customer = self.make_customer('Dealer '+letter)
        self.env['gt.allocation.quota'].create(dict(policy_id=self.policy.id, partner_id=customer.id, percentage=quota))
        move = self.delivery_moves(self.make_sale(self.warehouse, customer, self.product, demand))
        move._update_reserved_quantity(protected, self.warehouse.lot_stock_id, strict=False)
        moves |= move
    self.policy.action_enable()
    batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
    lines = batch.line_ids.sorted(lambda line: line.stock_move_id.id)
    self.assertEqual(lines.mapped('proposed_qty'), [300, 180, 90, 30])
    self.assertEqual((batch.outstanding_demand_snapshot, batch.eligible_unmet_demand_snapshot,
        batch.eligible_available_quantity_snapshot, batch.shortage_quantity), (1000, 900, 600, 300))
    batch.action_submit()
    review = self.wizard(batch, 'override')
    review.reason = 'Final release: approved dealer commitments in the 700-unit quota scenario.'
    for line, quantity in zip(review.line_ids.sorted(lambda line: line.line_id.stock_move_id.id), [250, 180, 120, 50]):
        line.new_qty = quantity
    review.action_confirm()
    self.wizard(batch, 'approve').action_confirm()
    self.apply(batch)
    self.assertEqual(batch.state, 'applied')
    self.assertEqual(batch.actual_reserved_quantity, 600)
    self.assertEqual(moves.mapped('quantity'), [300, 200, 140, 60])
    self.assertEqual(moves.mapped('product_uom_qty'), [400, 300, 200, 100])
    self.assertEqual([m.product_uom_qty-m.quantity for m in moves], [100, 100, 60, 40])
    quants = self.env['stock.quant'].search([('product_id', '=', self.product.id), ('location_id', 'child_of', self.warehouse.lot_stock_id.id)])
    self.assertEqual(sum(quants.mapped('quantity')), 700)
    self.assertEqual(sum(quants.mapped('reserved_quantity')), 700)
    self.assertEqual(sum(moves.move_line_ids.mapped('quantity_product_uom')), 700)


TestReleaseRemoval.test_release_quota_distributor_native_quantities = test_release_quota_distributor_native_quantities


def test_release_600_approved_550_available_is_atomic(self):
    self.policy.strategy = 'proportional'
    self.stock_fixture(self.warehouse, self.product, 700)
    move = self.delivery_moves(self.make_sale(self.warehouse, self.customer, self.product, 1000))
    move._update_reserved_quantity(100, self.warehouse.lot_stock_id, strict=False)
    self.policy.action_enable()
    batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
    self.assertEqual(batch.eligible_available_quantity_snapshot, 600)
    batch.action_submit()
    self.wizard(batch, 'approve').action_confirm()
    self.assertEqual(batch.approved_allocation_quantity, 600)
    self.env['stock.quant']._update_available_quantity(self.product, self.warehouse.lot_stock_id, -50)
    self.apply(batch)
    self.assertEqual(batch.state, 'stale')
    self.assertEqual(batch.actual_reserved_quantity, 0)
    self.assertEqual(move.quantity, 100)
    self.assertEqual(move.product_uom_qty, 1000)
    quants = self.env['stock.quant'].search([('product_id', '=', self.product.id), ('location_id', 'child_of', self.warehouse.lot_stock_id.id)])
    self.assertEqual(sum(quants.mapped('quantity')), 650)
    self.assertEqual(sum(quants.mapped('reserved_quantity')), 100)
    self.assertFalse(batch.entitlement_ids)


TestReleaseRemoval.test_release_600_approved_550_available_is_atomic = test_release_600_approved_550_available_is_atomic
