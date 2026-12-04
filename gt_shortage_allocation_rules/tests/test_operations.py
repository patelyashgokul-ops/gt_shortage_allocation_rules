# Copyright 2026 Golok Technology
from odoo.tests.common import tagged
from odoo.exceptions import AccessError, ValidationError
from unittest.mock import patch
from . import test_stock_execution
from .common import AllocationCase


@tagged('post_install', '-at_install')
class TestOperations(AllocationCase):
    """Operations tests are selected explicitly while integration is developed."""

    proposal = test_stock_execution.TestStockExecution.proposal
    wizard = test_stock_execution.TestStockExecution.wizard
    native = test_stock_execution.TestStockExecution.native
    approved = test_stock_execution.TestStockExecution.approved

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        prefix = 'gt_shortage_allocation_rules.'
        cls.env.user.group_ids |= cls.env.ref(prefix+'group_manager')
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        cls.warehouse.out_type_id.reservation_method = 'manual'
        cls.product = cls.make_product('Operational allocation')
        cls.customer = cls.make_customer('Operational A')
        cls.other = cls.make_customer('Operational B')
        cls.policy = cls.make_policy(cls.warehouse, cls.product)
        cls.policy.strategy = 'proportional'
        cls.policy.action_enable()
        cls.manager = cls.make_user('operations_manager', role='manager')
        cls.operator = cls.make_user('operations_user')
        cls.auditor = cls.make_user('operations_auditor', role='auditor')
        for user in (cls.manager, cls.operator, cls.auditor):
            user.group_ids |= cls.env.ref('stock.group_stock_manager') | cls.env.ref('sales_team.group_sale_manager')
        cls.env.company.allocation_reviewer_id = cls.manager

    def single(self, baseline=0):
        self.stock_fixture(self.warehouse, self.product, 60+baseline)
        order = self.make_sale(self.warehouse, self.customer, self.product, 100)
        move = self.delivery_moves(order)
        if baseline:
            move._update_reserved_quantity(baseline, move.location_id, strict=False)
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        self.wizard(batch, 'approve').action_confirm()
        return batch, move

    def deliver(self, move, quantity, cancel=False):
        move.write({'quantity': quantity})
        move.write({'picked': True})
        return move._action_done(cancel_backorder=cancel)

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
        batch.action_apply()
        self.assertEqual(sum(batch.line_ids.stock_move_id.mapped('quantity')), 60)

    def test_operations_unapplied_approval_is_not_reservation_right(self):
        batch, move = self.single()
        move._action_assign()
        self.assertEqual(move.quantity, 0)
        move.picking_id.action_assign()
        self.assertEqual(move.quantity, 0)
        self.assertEqual(move.product_uom_qty, 100)

    def test_operations_assignment_and_direct_quantity_caps(self):
        batch, move = self.single()
        self.apply(batch)
        move._action_assign(force_qty=100)
        self.assertEqual(move.quantity, 60)
        before = self.native()
        for user in (self.operator, self.manager):
            with self.assertRaises(ValidationError):
                move.with_user(user).write({'quantity': 70})
            with self.assertRaises(ValidationError):
                move.move_line_ids.with_user(user).write({'quantity': 70})
        self.assertEqual(before, self.native())

    def test_operations_line_create_import_context_cannot_bypass(self):
        batch, move = self.single()
        self.apply(batch)
        before = self.native()
        for context in ({}, {'allocation_execution': True, 'gt_internal': True, 'skip_security': True}):
            with self.assertRaises(ValidationError):
                self.env['stock.move.line'].with_user(self.operator).with_context(**context).create(dict(
                    move_id=move.id, product_id=self.product.id, uom_id=self.product.uom_id.id, quantity=10,
                    location_id=move.location_id.id, location_dest_id=move.location_dest_id.id, picking_id=move.picking_id.id))
        self.assertEqual(before, self.native())

    def test_operations_direct_quant_and_entitlement_forgery(self):
        batch, move = self.single()
        self.apply(batch)
        quant = self.env['stock.quant'].search([('product_id', '=', self.product.id), ('location_id', '=', move.location_id.id)])
        with self.assertRaises(AccessError):
            quant.with_user(self.operator).write({'reserved_quantity': 0})
        grant = batch.entitlement_ids
        for user in (self.operator, self.manager, self.auditor):
            with self.assertRaises(AccessError): grant.with_user(user).write({'applied_qty': 999})
            with self.assertRaises(AccessError): grant.with_user(user).unlink()
            with self.assertRaises(AccessError): grant.with_user(user).create({'batch_id': batch.id})

    def test_operations_partial_delivery_backorder_conservation(self):
        batch, move = self.single()
        self.apply(batch)
        self.deliver(move, 40)
        grant = batch.entitlement_ids
        child = grant.hold_id.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        self.assertEqual(move.state, 'done')
        self.assertEqual(grant.applied_qty, 60)
        self.assertEqual(grant.consumed_qty, 40)
        self.assertEqual(grant.remaining_qty, 20)
        self.assertEqual(child.product_uom_qty, 60)
        child._action_assign()
        self.assertEqual(child.quantity, 20)
        self.assertEqual(batch.actual_reserved_quantity, 60)
        self.assertEqual(batch.current_managed_reserved, 20)
        self.assertFalse(grant.hold_id.attention)

    def test_operations_protected_consumption_first(self):
        batch, move = self.single(baseline=10)
        self.apply(batch)
        self.deliver(move, 40)
        hold = batch.entitlement_ids.hold_id
        self.assertEqual(hold.protected_consumed, 10)
        self.assertEqual(batch.entitlement_ids.consumed_qty, 30)
        self.assertEqual(batch.entitlement_ids.remaining_qty, 30)

    def test_operations_backorder_cancel_retires_unused_grant(self):
        batch, move = self.single()
        self.apply(batch)
        self.deliver(move, 40, cancel=True)
        self.assertEqual(batch.entitlement_ids.consumed_qty, 40)
        self.assertEqual(batch.entitlement_ids.cancelled_qty, 20)
        self.assertEqual(batch.entitlement_ids.remaining_qty, 0)

    def test_operations_native_picking_cancel(self):
        batch, move = self.single()
        self.apply(batch)
        move.picking_id.with_user(self.operator).action_cancel()
        self.assertEqual(move.state, 'cancel')
        self.assertEqual(move.quantity, 0)
        self.assertEqual(batch.entitlement_ids.cancelled_qty, 60)
        self.assertEqual(batch.entitlement_ids.remaining_qty, 0)
        self.assertEqual(batch.actual_reserved_quantity, 60)

    def test_operations_sales_quantity_increase_no_extra_grant(self):
        batch, move = self.single()
        self.apply(batch)
        move.sale_line_id.write({'product_uom_qty': 150})
        moves = move.sale_line_id.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        moves._action_assign()
        self.assertEqual(sum(moves.mapped('product_uom_qty')), 150)
        self.assertEqual(sum(moves.mapped('quantity')), 60)
        self.assertEqual(batch.entitlement_ids.applied_qty, 60)

    def test_operations_sales_quantity_decrease(self):
        batch, move = self.single()
        self.apply(batch)
        move.sale_line_id.write({'product_uom_qty': 40})
        self.assertEqual(move.product_uom_qty, 40)
        self.assertLessEqual(batch.entitlement_ids.remaining_qty, 40)
        self.assertEqual(batch.entitlement_ids.applied_qty, 60)
        self.assertEqual(batch.entitlement_ids.applied_qty,
            batch.entitlement_ids.consumed_qty+batch.entitlement_ids.cancelled_qty+batch.entitlement_ids.released_qty+batch.entitlement_ids.remaining_qty)

    def test_operations_elective_unreserve_rejected(self):
        batch, move = self.single()
        self.apply(batch)
        before = self.native()
        with self.assertRaises(ValidationError): move.picking_id.with_user(self.operator).do_unreserve()
        self.assertEqual(before, self.native())

    def test_operations_controlled_release(self):
        batch, move = self.single()
        self.apply(batch)
        wizard = self.wizard(batch, 'controlled_release')
        wizard.write(dict(entitlement_id=batch.entitlement_ids.id, quantity=20,
                          reason='Manager releases surplus allocation coverage for this customer.'))
        wizard.action_confirm()
        self.assertEqual(move.quantity, 40)
        self.assertEqual(batch.entitlement_ids.released_qty, 20)
        move._action_assign()
        self.assertEqual(move.quantity, 40)
        self.assertEqual(batch.actual_reserved_quantity, 60)

    def test_operations_closure_preserves_hold(self):
        batch, move = self.single()
        self.apply(batch)
        self.deliver(move, 60)
        wizard = self.wizard(batch, 'close')
        wizard.reason = 'All allocation authorization was consumed through verified delivery.'
        wizard.action_confirm()
        self.assertEqual(batch.state, 'closed')
        child = batch.entitlement_ids.hold_id.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        self.stock_fixture(self.warehouse, self.product, 100)
        child._action_assign()
        self.assertEqual(child.quantity, 0)

    def test_operations_normal_stock_release(self):
        batch, move = self.single()
        self.apply(batch)
        self.stock_fixture(self.warehouse, self.product, 40)
        wizard = self.wizard(batch, 'normal_release')
        result = wizard.action_confirm()
        normal = batch.env['gt.allocation.batch'].browse(result['res_id'])
        self.assertEqual(normal.operation_kind, 'normal')
        self.assertEqual(normal.state, 'applied')
        self.assertEqual(normal.actual_reserved_quantity, 40)
        self.assertEqual(move.quantity, 100)
        self.assertEqual(batch.actual_reserved_quantity, 60)

    def test_operations_normal_release_refuses_shortage(self):
        batch, move = self.single()
        self.apply(batch)
        wizard = self.wizard(batch, 'normal_release')
        result = wizard.action_confirm()
        self.assertEqual(result['params']['type'], 'warning')
        self.assertEqual(move.quantity, 60)

    def test_operations_execution_mid_failure_is_atomic(self):
        batch = self.approved()
        before = self.native()
        move_type = type(batch.line_ids.stock_move_id)
        original = move_type._update_reserved_quantity
        calls = []
        def fail(move, *args, **kwargs):
            result = original(move, *args, **kwargs)
            calls.append(move.id)
            if len(calls) == 2:
                raise ValidationError('NATIVE_RESERVATION_FAILED: injected middle failure')
            return result
        with patch.object(move_type, '_update_reserved_quantity', fail):
            self.apply(batch)
        self.assertEqual(batch.state, 'approved')
        self.assertEqual(self.native(), before)
        self.assertFalse(batch.entitlement_ids)
        self.assertFalse(batch.actual_reserved_quantity)
        self.assertFalse(batch.event_ids.filtered(lambda e: e.event_type == 'allocation_execution'))
