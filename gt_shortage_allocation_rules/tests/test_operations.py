# Copyright 2026 Golok Technology
from odoo.tests.common import tagged, new_test_user
from odoo import sql_db
from odoo.exceptions import AccessError, ValidationError
from unittest.mock import patch
import json
import logging
import time
from contextlib import closing
from . import test_stock_execution
from .common import AllocationCase


@tagged('post_install', '-at_install')
class TestOperations(AllocationCase):
    """Operations tests are selected explicitly while integration is developed."""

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
        cls.manager = cls.make_user('operations_manager', role='manager')
        cls.operator = cls.make_user('operations_user')
        cls.auditor = cls.make_user('operations_auditor', role='auditor')
        for user in (cls.manager, cls.operator, cls.auditor):
            user.group_ids |= cls.env.ref('stock.group_stock_manager') | cls.env.ref('sales_team.group_sale_manager')
        cls.env.company.allocation_reviewer_id = cls.manager

    def proposal(self, user=None):
        self.stock_fixture(self.warehouse, self.product, 60)
        self.make_sale(self.warehouse, self.customer, self.product, 100)
        self.make_sale(self.warehouse, self.other, self.product, 100)
        self.policy.action_enable()
        return self.env['gt.allocation.batch'].with_user(user or self.manager)._save_simulation(self.env.company, self.warehouse, self.product)

    def single(self, baseline=0):
        self.stock_fixture(self.warehouse, self.product, 60+baseline)
        order = self.make_sale(self.warehouse, self.customer, self.product, 100)
        move = self.delivery_moves(order)
        if baseline:
            move._update_reserved_quantity(baseline, move.location_id, strict=False)
        self.policy.action_enable()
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

    def test_operations_activation_confirmation_scheduler_and_safe_configuration(self):
        self.stock_fixture(self.warehouse, self.product, 200)
        self.policy.with_user(self.manager).action_enable()
        order = self.make_sale(self.warehouse, self.customer, self.product, 100)
        move = self.delivery_moves(order)
        self.assertTrue(move.gt_allocation_hold_id)
        self.assertEqual(move.gt_allocation_hold_id.protected_qty, 0)
        move.picking_id.action_assign()
        self.assertEqual(move.quantity, 0)
        # The installed scheduler calls _action_assign with sudo. Run its real
        # task body without its separate-cursor/commit mode.
        self.env['stock.rule']._run_scheduler_tasks(company_id=self.env.company.id)
        self.assertEqual(move.quantity, 0)
        self.warehouse.out_type_id.reservation_method = 'at_confirm'
        other_product = self.make_product('Unmanaged scheduler product')
        self.stock_fixture(self.warehouse, other_product, 20)
        normal = self.make_sale(self.warehouse, self.other, other_product, 20)
        (move | self.delivery_moves(normal))._action_assign()
        self.assertEqual(move.quantity, 0)
        self.assertEqual(self.delivery_moves(normal).quantity, 20)
        self.assertTrue(move.gt_allocation_hold_id.attention)
        self.warehouse.out_type_id.reservation_method = 'manual'
        move.gt_allocation_hold_id.scope_id.with_user(self.manager).action_reconcile()
        self.assertFalse(move.gt_allocation_hold_id.attention)
        precision = self.env['decimal.precision'].search([('name', '=', 'Product Unit')])
        original_digits = precision.digits
        precision.digits = original_digits+1
        move._action_assign()
        self.assertTrue(move.gt_allocation_hold_id.attention)
        self.assertEqual(move.quantity, 0)
        precision.digits = original_digits
        move.gt_allocation_hold_id.scope_id.with_user(self.manager).action_reconcile()
        self.assertFalse(move.gt_allocation_hold_id.attention)

    def test_operations_protected_only_manager_release(self):
        self.stock_fixture(self.warehouse, self.product, 50)
        move = self.delivery_moves(self.make_sale(self.warehouse, self.customer, self.product, 100))
        move._update_reserved_quantity(30, move.location_id)
        self.policy.with_user(self.manager).action_enable()
        hold = move.gt_allocation_hold_id.with_user(self.manager)
        with self.assertRaises(AccessError): hold.with_user(self.operator).action_release_protected()
        action = hold.action_release_protected()
        wizard = hold.env[action['res_model']].browse(action['res_id'])
        wizard.write({'quantity': 0.333, 'reason': 'Reject a nonrepresentable protected reservation release quantity.'})
        with self.assertRaises(ValidationError): wizard.action_confirm()
        self.assertEqual(move.quantity, 30)
        wizard.write({'quantity': 10, 'reason': 'Manager authorizes partial release of the original protected reservation.'})
        wizard.action_confirm()
        self.assertEqual(move.quantity, 20)
        self.assertEqual(hold.protected_qty, 30)
        self.assertEqual(hold.protected_released, 10)
        move._action_assign()
        self.assertEqual(move.quantity, 20)

    def test_operations_failures_first_middle_last_and_postconditions(self):
        for position in (1, 2, 3):
            with self.subTest(position=position), closing(self.env.cr.savepoint()):
                self.stock_fixture(self.warehouse, self.product, 90)
                for customer in (self.customer, self.other, self.make_customer('Third fault customer')):
                    self.make_sale(self.warehouse, customer, self.product, 100)
                self.policy.action_enable()
                batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
                batch.action_submit()
                self.wizard(batch, 'approve').action_confirm()
                before = self.native()
                original, calls = type(batch.line_ids.stock_move_id)._update_reserved_quantity, []
                def fail(record, *args, **kwargs):
                    result = original(record, *args, **kwargs)
                    calls.append(record.id)
                    if len(calls) == position:
                        raise ValidationError('Injected native reservation failure at line %s' % position)
                    return result
                with patch.object(type(batch.line_ids.stock_move_id), '_update_reserved_quantity', fail): self.apply(batch)
                self.assertEqual(len(calls), position)
                self.assertEqual(self.native(), before)
                self.assertEqual(batch.state, 'approved')
                self.assertFalse(batch.entitlement_ids)
                self.assertFalse(batch.event_ids.filtered(lambda e: e.event_type == 'allocation_execution'))
                with patch.object(type(batch.env['gt.allocation.native.diagnostic']), '_verify_postconditions', side_effect=ValidationError('Injected native postcondition failure')):
                    self.apply(batch)
                self.assertEqual(self.native(), before)
                self.assertEqual(batch.state, 'approved')
                self.apply(batch)
                self.assertEqual(batch.actual_reserved_quantity, 90)

    def test_operations_fractional_native_application(self):
        self.product.uom_id = self.env.ref('uom.product_uom_kgm')
        self.stock_fixture(self.warehouse, self.product, 3.75)
        move = self.delivery_moves(self.make_sale(self.warehouse, self.customer, self.product, 10))
        self.policy.action_enable()
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        self.wizard(batch, 'approve').action_confirm()
        self.apply(batch)
        self.assertEqual(batch.actual_reserved_quantity, 3.75)
        self.assertEqual(sum(move.move_line_ids.mapped('quantity_product_uom')), 3.75)

    def test_operations_converted_native_application(self):
        dozen = self.env.ref('uom.product_uom_dozen')
        self.product.uom_ids |= dozen
        self.stock_fixture(self.warehouse, self.product, 12)
        order = self.env['sale.order'].create({'partner_id': self.customer.id, 'warehouse_id': self.warehouse.id,
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_id': dozen.id, 'product_uom_qty': 2})]})
        order.action_confirm()
        move = self.delivery_moves(order)
        move.write({'uom_id': dozen.id, 'product_uom_qty': 2})
        self.policy.action_enable()
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        self.wizard(batch, 'approve').action_confirm()
        self.apply(batch)
        self.assertEqual(move.quantity, 1)
        self.assertEqual(move.product_uom_qty, 2)
        self.assertEqual(batch.actual_reserved_quantity, 12)
        release = self.wizard(batch, 'controlled_release')
        release.write(dict(entitlement_id=batch.entitlement_ids.id, quantity=1,
            reason='Reject release that cannot be exactly represented by the reservation UoM.'))
        with self.assertRaises(ValidationError): release.action_confirm()
        self.assertEqual(move.quantity, 1)
        release.quantity = 1.2
        release.action_confirm()
        self.assertAlmostEqual(move.quantity, .9)
        self.assertAlmostEqual(batch.entitlement_ids.released_qty, 1.2)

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
        self.env['stock.quant']._update_available_quantity(self.product, move.location_id, 40)
        before = self.native()
        for demand in (100, 90):
            with self.assertRaises(ValidationError):
                move.with_user(self.operator).write({'product_uom_qty': demand,
                    'move_line_ids': [(1, move.move_line_ids.id, {'quantity': 70})]})
            self.assertEqual(before, self.native())
        with self.assertRaises(AccessError):
            move.with_user(self.operator).write({'product_qty': 200})
        with self.assertRaises(AccessError):
            move.move_line_ids.with_user(self.operator).write({'quantity_product_uom': 70})
        move.with_user(self.operator).write({'quantity': 40})
        move.with_user(self.operator).write({'product_uom_qty': 100})
        self.assertEqual(batch.entitlement_ids.hold_id._authorization(), 60)
        self.assertEqual(batch.entitlement_ids.cancelled_qty, 0)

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
        before = self.native()
        precision = self.env['decimal.precision'].search([('name', '=', 'Product Unit')])
        original_digits = precision.digits
        precision.digits = original_digits+1
        with self.assertRaises(ValidationError): move.picking_id.with_user(self.operator).action_cancel()
        self.assertEqual(self.native(), before)
        precision.digits = original_digits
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
        self.stock_fixture(self.warehouse, self.product, 20)
        unrelated = self.env['stock.move'].create(dict(product_id=self.product.id, product_uom_qty=20,
            uom_id=self.product.uom_id.id, company_id=self.env.company.id,
            location_id=self.warehouse.lot_stock_id.id, location_dest_id=self.warehouse.wh_output_stock_loc_id.id))
        unrelated._action_confirm()
        unrelated._action_assign()
        self.assertEqual(unrelated.quantity, 20)

        batch, move = self.single()
        self.apply(batch)
        wizard = self.wizard(batch, 'controlled_release')
        wizard.write(dict(entitlement_id=batch.entitlement_ids.id, quantity=.333,
            reason='Reject a manager quantity outside native product precision.'))
        with self.assertRaises(ValidationError): wizard.action_confirm()
        self.assertEqual(move.quantity, 60)
        wizard.write(dict(entitlement_id=batch.entitlement_ids.id, quantity=20,
                          reason='Manager releases surplus allocation coverage for this customer.'))
        wizard.action_confirm()
        self.assertEqual(move.quantity, 40)
        self.assertEqual(batch.entitlement_ids.released_qty, 20)
        move._action_assign()
        self.assertEqual(move.quantity, 40)
        self.assertEqual(batch.actual_reserved_quantity, 60)
        self.assertEqual(unrelated.quantity, 20)

        final_release = self.wizard(batch, 'controlled_release')
        final_release.write(dict(entitlement_id=batch.entitlement_ids.id, quantity=40,
            reason='Manager releases the remaining grant while preserving immutable native execution identity.'))
        final_release.action_confirm()
        self.assertEqual(move.quantity, 0)
        self.assertEqual(batch.entitlement_ids.remaining_qty, 0)
        with self.assertRaises(ValidationError): move.write({'procure_method': 'make_to_order'})
        with self.assertRaises(ValidationError): move.picking_id.write({'partner_id': self.other.id})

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

    def test_operations_normal_release_unauthorized_and_conflicting_approval(self):
        batch, move = self.single()
        scope = batch.managed_scope_id
        with self.assertRaises(AccessError): scope.with_user(self.operator).action_normal_release()
        with self.assertRaises(AccessError): scope.with_user(self.auditor).action_normal_release()
        self.stock_fixture(self.warehouse, self.product, 40)
        action = scope.with_user(self.manager).action_normal_release()
        wizard = batch.env[action['res_model']].browse(action['res_id'])
        with self.assertRaises(ValidationError): wizard.action_confirm()
        self.assertEqual(move.quantity, 0)
        self.assertFalse(batch.entitlement_ids)
        # A replaced/stale *unapplied* shortage approval is historical, not an
        # unresolved native execution. It must not permanently hold fully
        # coverable demand after the shortage ends.
        frozen = (batch.approval_fingerprint, batch.approved_at, batch.approved_allocation_quantity)
        batch.action_check_freshness()
        self.assertEqual(batch.state, 'stale')
        action = scope.with_user(self.manager).action_normal_release()
        result = batch.env[action['res_model']].browse(action['res_id']).action_confirm()
        normal = batch.env['gt.allocation.batch'].browse(result['res_id'])
        self.assertEqual(normal.actual_reserved_quantity, 100)
        self.assertEqual(move.quantity, 100)
        self.assertEqual(batch.actual_reserved_quantity, 0)
        self.assertEqual(frozen, (batch.approval_fingerprint, batch.approved_at, batch.approved_allocation_quantity))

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

    def test_operations_warehouse_only_user_partial_delivery(self):
        batch, move = self.single()
        self.apply(batch)
        warehouse_user = new_test_user(self.env, login='warehouse_only_allocation', groups='stock.group_stock_user')
        self.assertFalse(warehouse_user.has_group('gt_shortage_allocation_rules.group_user'))
        self.deliver(move.with_user(warehouse_user), 40)
        child = batch.entitlement_ids.hold_id.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        child.with_user(warehouse_user)._action_assign()
        self.assertEqual(child.quantity, 20)
        event = batch.event_ids.filtered(lambda e: e.event_type == 'entitlement_consumption')
        self.assertEqual(event.actor_id, warehouse_user)

    def test_operations_auditor_cannot_mutate_managed_stock(self):
        batch, move = self.single()
        self.apply(batch)
        for action in (lambda: batch.with_user(self.auditor).action_reconcile(),
                       lambda: batch.with_user(self.auditor).action_close(),
                       lambda: batch.with_user(self.auditor).action_controlled_release(),
                       lambda: batch.with_user(self.auditor).action_normal_release(),
                       lambda: move.with_user(self.auditor)._action_assign()):
            with self.assertRaises(AccessError): action()

    def test_operations_completed_line_create_and_rewrite_denied(self):
        batch, move = self.single()
        self.apply(batch)
        self.deliver(move, 60)
        before = self.native()
        with self.assertRaises(ValidationError):
            self.env['stock.move.line'].create(dict(move_id=move.id, product_id=self.product.id, uom_id=self.product.uom_id.id,
                quantity=10, location_id=move.location_id.id, location_dest_id=move.location_dest_id.id, picking_id=move.picking_id.id))
        with self.assertRaises(ValidationError): move.move_line_ids.write({'quantity': 10})
        with self.assertRaises((AccessError, ValidationError)): move.write({'state': 'draft'})
        self.assertEqual(before, self.native())

    def test_operations_unattributed_picking_line_denied(self):
        batch, move = self.single()
        self.apply(batch)
        before = self.native()
        # A client-supplied native return flag or alternate operation must not
        # detach existing managed sale demand from its persistent hold.
        values = dict(product_id=self.product.id, uom_id=self.product.uom_id.id, product_uom_qty=100,
            company_id=self.env.company.id, sale_line_id=move.sale_line_id.id,
            location_id=move.location_id.id, location_dest_id=move.location_dest_id.id,
            picking_type_id=move.picking_type_id.id, procure_method='make_to_stock')
        for extra in ({'origin_returned_move_id': move.id}, {'procure_method': 'make_to_order'},
                      {'picking_type_id': self.warehouse.int_type_id.id},
                      {'location_id': self.warehouse.wh_output_stock_loc_id.id}):
            with self.assertRaises(ValidationError):
                self.env['stock.move'].with_user(self.operator).create(dict(values, **extra))
        self.assertEqual(before, self.native())
        before = self.native()
        with self.assertRaises(ValidationError):
            self.env['stock.move.line'].create(dict(picking_id=move.picking_id.id, product_id=self.product.id,
                uom_id=self.product.uom_id.id, quantity=10, location_id=move.location_id.id, location_dest_id=move.location_dest_id.id))
        self.assertEqual(before, self.native())

    def test_operations_move_line_reassignment_denied(self):
        batch, move = self.single()
        self.apply(batch)
        self.stock_fixture(self.warehouse, self.product, 10)
        internal = self.env['stock.move'].create(dict(product_id=self.product.id, product_uom_qty=10, uom_id=self.product.uom_id.id,
            company_id=self.env.company.id, location_id=move.location_id.id, location_dest_id=self.warehouse.wh_output_stock_loc_id.id))
        internal._action_confirm()
        internal._action_assign()
        self.assertEqual(internal.quantity, 10)
        with self.assertRaises(AccessError): internal.move_line_ids.write({'move_id': move.id})
        self.assertEqual(internal.quantity, 10)
        self.assertEqual(move.quantity, 60)

    def test_operations_native_return_does_not_refund_grant(self):
        batch, move = self.single()
        self.apply(batch)
        self.deliver(move, 60)
        result = move.picking_id.action_return()
        returned = self.env['stock.picking'].browse(result['res_id'])
        returned.action_return_all()
        returned.move_ids.write({'quantity': 60, 'picked': True})
        returned.with_context(skip_backorder=True).button_validate()
        self.assertEqual(returned.state, 'done')
        self.assertEqual(batch.entitlement_ids.consumed_qty, 60)
        self.assertEqual(batch.entitlement_ids.remaining_qty, 0)
        child = batch.entitlement_ids.hold_id.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        child._action_assign()
        self.assertEqual(child.quantity, 0)

    def test_operations_repeated_partial_deliveries(self):
        batch, move = self.single()
        self.apply(batch)
        self.deliver(move, 40)
        hold = batch.entitlement_ids.hold_id
        child = hold.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        child._action_assign()
        self.deliver(child, 10)
        remaining = hold.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        remaining._action_assign()
        self.assertEqual(remaining.quantity, 10)
        self.assertEqual(remaining.product_uom_qty, 50)
        self.assertEqual(batch.entitlement_ids.consumed_qty, 50)
        self.assertEqual(batch.entitlement_ids.remaining_qty, 10)
        self.assertEqual(len(batch.entitlement_ids), 1)
        self.stock_fixture(self.warehouse, self.product, -1)
        self.assertTrue(hold.attention)
        release = self.wizard(batch, 'controlled_release')
        release.write(dict(entitlement_id=batch.entitlement_ids.id, quantity=1,
            reason='Release excess native reservation after count correction on a repeated backorder lineage.'))
        release.action_confirm()
        self.assertFalse(hold.attention)
        self.assertEqual(remaining.quantity, 9)
        self.assertEqual(batch.actual_reserved_quantity, 60)
        self.assertEqual(batch.entitlement_ids.consumed_qty, 50)
        self.assertEqual(batch.entitlement_ids.released_qty, 1)

    def test_operations_repeated_allocation_cycles(self):
        self.stock_fixture(self.warehouse, self.product, 40)
        order = self.make_sale(self.warehouse, self.customer, self.product, 100)
        move = self.delivery_moves(order)
        def cycle():
            if self.policy.status == 'draft': self.policy.action_enable()
            batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
            batch.action_submit()
            self.wizard(batch, 'approve').action_confirm()
            self.apply(batch)
            return batch
        first = cycle()
        self.stock_fixture(self.warehouse, self.product, 30)
        second = cycle()
        self.assertEqual(first.actual_reserved_quantity, 40)
        self.assertEqual(second.actual_reserved_quantity, 30)
        self.assertEqual(second.line_ids.existing_reservation_snapshot, 40)
        self.assertEqual(move.quantity, 70)
        self.assertEqual(move.gt_allocation_hold_id.protected_qty, 0)
        self.assertEqual(len(move.gt_allocation_hold_id.entitlement_ids), 2)
        # A deficit can span several historical grants. Retire each selected
        # portion without falsely clearing the unresolved remainder.
        self.env.flush_all()
        self.assertEqual(len(move.move_line_ids), 1)
        self.env.cr.execute('UPDATE stock_move_line SET quantity=20,quantity_product_uom=20 WHERE id=%s', [move.move_line_ids.id])
        self.env.cr.execute('UPDATE stock_move SET quantity=20 WHERE id=%s', [move.id])
        self.env.cr.execute('UPDATE stock_quant SET reserved_quantity=20 WHERE product_id=%s AND location_id=%s', [self.product.id, move.location_id.id])
        self.env.invalidate_all()
        first.action_reconcile()
        for allocation, quantity in ((second, 30), (first, 20)):
            release = self.wizard(allocation, 'controlled_release')
            release.write(dict(entitlement_id=allocation.entitlement_ids.id, quantity=quantity, retire_missing=True,
                reason='Manager retires measured missing coverage across successive allocation cycles.'))
            release.action_confirm()
            self.assertEqual(move.quantity, 20)
            self.assertEqual(bool(move.gt_allocation_hold_id.attention), allocation == second)
        self.assertEqual(first.actual_reserved_quantity+second.actual_reserved_quantity, 70)
        self.assertEqual(first.entitlement_ids.remaining_qty+second.entitlement_ids.remaining_qty, 20)

    def test_operations_existing_authorization_not_double_granted(self):
        first, move = self.single()
        self.apply(first)
        move.write({'quantity': 40})
        second = first._save_simulation(first.company_id, first.warehouse_id, first.product_id)
        second.action_submit()
        self.wizard(second, 'approve').action_confirm()
        self.apply(second)
        self.assertEqual(second.state, 'approved')
        self.assertEqual(second.actual_reserved_quantity, 0)
        self.assertFalse(second.entitlement_ids)
        self.assertEqual(move.quantity, 40)
        self.assertEqual(first.entitlement_ids.remaining_qty, 60)
        release = self.wizard(first, 'controlled_release')
        release.write(dict(entitlement_id=first.entitlement_ids.id, quantity=20, retire_missing=True,
            reason='Manager explicitly retires unreserved coverage from the unfinished native preparation before a new allocation.'))
        release.action_confirm()
        self.assertEqual(move.quantity, 40)
        self.assertEqual(first.entitlement_ids.released_qty, 20)
        self.apply(second)
        self.assertEqual(second.state, 'applied')
        self.assertEqual(second.actual_reserved_quantity, 20)
        self.assertEqual(move.quantity, 60)
        self.assertEqual(first.current_managed_reserved, 40)
        self.assertEqual(second.current_managed_reserved, 20)
        self.assertEqual(move.gt_allocation_hold_id._authorization(), 60)
        self.deliver(move, 40)
        backorder = move.gt_allocation_hold_id.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        backorder.write({'quantity': 0, 'picked': False})
        third = first._save_simulation(first.company_id, first.warehouse_id, first.product_id)
        third.action_submit()
        self.wizard(third, 'approve').action_confirm()
        self.apply(third)
        self.assertEqual(third.state, 'approved')
        self.assertFalse(third.entitlement_ids)
        self.assertEqual(backorder.quantity, 0)
        release = self.wizard(second, 'controlled_release')
        release.write(dict(entitlement_id=second.entitlement_ids.id, quantity=20, retire_missing=True,
            reason='Retire remaining unreserved coverage on a native backorder before its next allocation cycle.'))
        release.action_confirm()
        self.apply(third)
        self.assertEqual(third.state, 'applied')
        self.assertEqual(backorder.quantity, 20)
        self.assertEqual(third.current_managed_reserved, 20)

    def test_operations_unsupported_manual_split_merge(self):
        batch, move = self.single()
        self.apply(batch)
        with self.assertRaises(ValidationError): move._split(20)
        with self.assertRaises(ValidationError): move._merge_moves()
        self.assertEqual(move.quantity, 60)

    def test_operations_drift_detection_and_retirement(self):
        batch, move = self.single()
        self.apply(batch)
        line = move.move_line_ids
        self.env.flush_all()
        # Emulate an external maintenance discrepancy, not an allowed RPC path.
        self.env.cr.execute('UPDATE stock_move_line SET quantity=40, quantity_product_uom=40 WHERE id=%s', [line.id])
        self.env.cr.execute('UPDATE stock_move SET quantity=40 WHERE id=%s', [move.id])
        self.env.cr.execute('UPDATE stock_quant SET reserved_quantity=40 WHERE product_id=%s AND location_id=%s', [self.product.id, move.location_id.id])
        self.env.invalidate_all()
        batch.action_reconcile()
        self.assertTrue(batch.entitlement_ids.hold_id.attention)
        discrepancy = batch.exception_ids.filtered(lambda e: e.code == 'RESERVATION_DRIFT' and not e.resolved)
        self.assertEqual(discrepancy.expected_quantity, 60)
        self.assertEqual(discrepancy.actual_quantity, 40)
        batch.action_reconcile()
        self.assertTrue(batch.entitlement_ids.hold_id.attention)
        self.assertFalse(discrepancy.resolved)
        for demand in (100, 99):
            with self.assertRaises(ValidationError):
                move.with_user(self.operator).write({'product_uom_qty': demand})
        self.assertEqual(batch.entitlement_ids.hold_id._authorization(), 60)
        self.assertEqual(batch.current_managed_reserved, 40)
        self.assertEqual(batch.actual_reserved_quantity, 60)
        move._action_assign()
        self.assertEqual(move.quantity, 40)
        release = self.wizard(batch, 'controlled_release')
        release.write(dict(entitlement_id=batch.entitlement_ids.id, quantity=20, retire_missing=True,
                           reason='Manager retires missing reservation authority after native maintenance review.'))
        release.action_confirm()
        self.assertEqual(move.quantity, 40)
        self.assertEqual(batch.entitlement_ids.released_qty, 20)
        self.assertFalse(batch.entitlement_ids.hold_id.attention)

    def test_operations_native_physical_drift_release_resolution(self):
        batch, move = self.single()
        self.apply(batch)
        self.stock_fixture(self.warehouse, self.product, -5)
        self.assertEqual(batch.execution_status, 'attention')
        with self.assertRaises(ValidationError): self.deliver(move, 60)
        release = self.wizard(batch, 'controlled_release')
        release.write(dict(entitlement_id=batch.entitlement_ids.id, quantity=5,
            reason='Release excess reservation after verified inventory correction.'))
        release.action_confirm()
        self.assertEqual(move.quantity, 55)
        self.assertEqual(batch.actual_reserved_quantity, 60)
        batch.action_reconcile()
        self.assertFalse(batch.entitlement_ids.hold_id.attention)

    def test_operations_policy_retirement_and_expiration_keep_hold(self):
        batch, move = self.single()
        self.apply(batch)
        self.policy.action_retire()
        self.stock_fixture(self.warehouse, self.product, 50)
        move._action_assign()
        self.assertEqual(move.quantity, 60)
        self.assertEqual(move.gt_allocation_hold_id.scope_id.state, 'active')
        with self.assertRaises(ValidationError):
            batch.managed_scope_id.action_retire('Review unresolved managed demand before retiring the scope.')

    def test_operations_closure_unresolved_and_remaining_rights_blocked(self):
        batch, move = self.single()
        self.apply(batch)
        wizard = self.wizard(batch, 'close')
        wizard.reason = 'Attempt closure before the remaining allocation has been resolved.'
        result = wizard.action_confirm()
        self.assertEqual(result['params']['type'], 'warning')
        self.assertEqual(batch.state, 'applied')
        self.assertEqual(move.quantity, 60)

    def test_operations_normal_stock_stale_and_failure_rollback(self):
        batch, move = self.single()
        self.apply(batch)
        self.stock_fixture(self.warehouse, self.product, 40)
        wizard = self.wizard(batch, 'normal_release')
        self.stock_fixture(self.warehouse, self.product, -5)
        result = wizard.action_confirm()
        self.assertEqual(result['params']['type'], 'warning')
        self.assertEqual(move.quantity, 60)
        self.stock_fixture(self.warehouse, self.product, 5)
        wizard = self.wizard(batch, 'normal_release')
        with patch.object(type(move), '_update_reserved_quantity', side_effect=ValidationError('Native reservation failure')):
            result = wizard.action_confirm()
        self.assertEqual(result['params']['type'], 'warning')
        self.assertEqual(move.quantity, 60)
        self.assertFalse(batch.search([('operation_kind', '=', 'normal'), ('product_id', '=', self.product.id)]))

    def test_operations_grant_and_audit_failure_atomic(self):
        batch = self.approved()
        before = self.native()
        grant_type = type(batch.env['gt.allocation.entitlement'])
        with patch.object(grant_type, '_grant', side_effect=ValidationError('Injected grant persistence failure')):
            self.apply(batch)
        self.assertEqual(self.native(), before)
        self.assertEqual(batch.state, 'approved')
        original = type(batch)._event
        def event(record, kind, *args, **kwargs):
            if kind == 'allocation_execution': raise ValidationError('Injected successful audit failure')
            return original(record, kind, *args, **kwargs)
        with patch.object(type(batch), '_event', event):
            self.apply(batch)
        self.assertEqual(self.native(), before)
        self.assertFalse(batch.entitlement_ids)
        self.assertFalse(batch.execution_reference)
        self.assertFalse(batch.applied_by)
        self.assertFalse(batch.applied_at)
        self.apply(batch)
        self.assertEqual(batch.state, 'applied')
        self.assertEqual(len(batch.entitlement_ids), 2)

    def test_operations_actual_shortfall_excess_and_false_return(self):
        batch = self.approved()
        move = batch.line_ids.stock_move_id
        before = self.native()
        original = type(move)._update_reserved_quantity
        native_values = type(move)._update_reserved_quantity_vals
        for mode in ('short', 'excess', 'false', 'native_excess'):
            def reserve(record, need, *args, **kwargs):
                if mode == 'native_excess': return native_values(record, need+1, *args, **kwargs)
                if mode == 'false': return need
                if mode == 'short': return original(record, need-1, *args, **kwargs)
                return original(record, need, *args, **kwargs)+1
            method = '_update_reserved_quantity_vals' if mode == 'native_excess' else '_update_reserved_quantity'
            with patch.object(type(move), method, reserve): self.apply(batch)
            self.assertEqual(self.native(), before)
            current = batch.env['gt.allocation.engine']._collect(batch.company_id, batch.warehouse_id, batch.product_id)['source']
            self.assertEqual(current, batch.source_snapshot,
                {key: (batch.source_snapshot.get(key), current.get(key)) for key in current if current[key] != batch.source_snapshot.get(key)})
            self.assertEqual(batch.state, 'approved', (mode, batch.event_ids.mapped('reason')))
            self.assertFalse(batch.entitlement_ids)

    def test_operations_company_and_identity_transfer_denied(self):
        batch, move = self.single()
        self.apply(batch)
        other = self.make_company('Operational foreign company')
        with self.assertRaises(AccessError): batch.with_context(allowed_company_ids=[other.id]).action_reconcile()
        with self.assertRaises(ValidationError): move.write({'company_id': other.id})
        with self.assertRaises(ValidationError): move.sale_line_id.order_id.write({'partner_id': self.other.id})
        with self.assertRaises(ValidationError): move.sale_line_id.write({'product_id': self.make_product('Unrelated identity').id})
        with self.assertRaises(ValidationError): self.product.product_tmpl_id.write({'uom_id': self.env.ref('uom.product_uom_dozen').id})

    def test_operations_two_company_execution_and_backorder_visibility(self):
        batch, move = self.single()
        self.apply(batch)
        company = self.make_company('Operational company isolated execution')
        self.manager.company_ids |= company
        company.allocation_reviewer_id = self.manager
        warehouse = self.env['stock.warehouse'].search([('company_id', '=', company.id)], limit=1)
        warehouse.out_type_id.reservation_method = 'manual'
        policy = self.make_policy(warehouse, self.product, code='FOREIGN')
        self.stock_fixture(warehouse, self.product, 40)
        foreign_order = self.make_sale(warehouse, self.other, self.product, 100)
        policy.with_user(self.manager).with_company(company).action_enable()
        foreign = batch.with_company(company)._save_simulation(company, warehouse, self.product)
        foreign.action_submit()
        self.wizard(foreign, 'approve').action_confirm()
        self.apply(foreign)
        self.assertEqual(foreign.actual_reserved_quantity, 40)
        self.assertEqual(self.delivery_moves(foreign_order).quantity, 40)
        self.assertEqual(move.quantity, 60)
        self.assertEqual(foreign.entitlement_ids.company_id, company)
        self.assertEqual(batch.entitlement_ids.company_id, batch.company_id)
        with self.assertRaises(AccessError): foreign.with_user(self.operator).read(['execution_evidence'])
        with self.assertRaises(AccessError): foreign.entitlement_ids.with_user(self.operator).read(['applied_qty'])
        self.deliver(move, 40)
        child = move.gt_allocation_hold_id.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        grants, events = batch.entitlement_ids, batch.event_ids
        scope = batch.managed_scope_id
        restriction = self.env['ir.access'].create(dict(name='Hide native backorder execution evidence',
            model_id=self.env['ir.model']._get_id('stock.picking'), operation='r', domain=repr([('id', '!=', child.picking_id.id)])))
        for record, names in ((batch, ['execution_evidence']), (grants, ['applied_qty']), (events, ['reason'])):
            with self.assertRaises(AccessError): record.read(names)
        with self.assertRaises(AccessError): scope.action_reconcile()
        own_info = move.with_user(self.operator).read(['gt_allocation_authorized', 'gt_allocation_pending'])[0]
        self.assertEqual(own_info['gt_allocation_authorized'], 0)
        self.assertEqual(own_info['gt_allocation_pending'], 0)
        restriction.unlink()

    def test_operations_mixed_owned_stock_excluded(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.warehouse.lot_stock_id, 100, owner_id=self.other)
        batch, move = self.single()
        self.apply(batch)
        owned = self.env['stock.quant'].search([('product_id', '=', self.product.id), ('owner_id', '=', self.other.id)])
        self.assertEqual(sum(owned.mapped('reserved_quantity')), 0)
        self.assertEqual(move.quantity, 60)

    def test_operations_removal_strategy_lifo(self):
        category = self.env['product.category'].create({'name': 'Verified LIFO category'})
        removal = self.env[category._fields['removal_strategy_id'].comodel_name].search([('method', '=', 'lifo')], limit=1)
        self.assertTrue(removal)
        category.write({'removal_strategy_id': removal.id})
        self.env.flush_all()
        self.env.cr.execute('SELECT removal_strategy_id FROM product_category WHERE id=%s', [category.id])
        self.assertEqual(self.env.cr.fetchone()[0], removal.id, 'Category removal strategy must actually persist natively.')
        self.product.product_tmpl_id.write({'categ_id': category.id})
        self.env.flush_all()
        self.product.invalidate_recordset(['categ_id'])
        self.assertEqual(self.product.categ_id, category)
        self.assertEqual(category.removal_strategy_id, removal)
        self.assertEqual(removal.method, 'lifo')
        child = self.env['stock.location'].create(dict(name='LIFO bin', location_id=self.warehouse.lot_stock_id.id, company_id=self.env.company.id))
        self.stock_fixture(self.warehouse, self.product, 40)
        self.env['stock.quant']._update_available_quantity(self.product, child, 40)
        self.env['stock.quant'].search([('product_id', '=', self.product.id), ('location_id', '=', self.warehouse.lot_stock_id.id)]).in_date = '2026-01-01 00:00:00'
        self.env['stock.quant'].search([('product_id', '=', self.product.id), ('location_id', '=', child.id)]).in_date = '2026-02-01 00:00:00'
        self.assertEqual(self.env['stock.quant']._get_removal_strategy(self.product, self.warehouse.lot_stock_id), 'lifo')
        self.assertEqual(self.env['stock.quant']._gather(self.product, self.warehouse.lot_stock_id)[:1].location_id, child)
        self.make_sale(self.warehouse, self.customer, self.product, 100)
        self.policy.action_enable()
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        review = self.wizard(batch, 'override')
        review.reason = 'Use a smaller exact allocation to verify the native removal order.'
        review.line_ids.new_qty = 40
        review.action_confirm()
        approval = self.wizard(batch, 'approve')
        approval.acknowledge_unused = True
        approval.action_confirm()
        self.apply(batch)
        self.assertEqual(batch.line_ids.stock_move_id.move_line_ids.location_id, child)

    def test_operations_distributor_end_to_end(self):
        self.product.name = 'Industrial Electrical Component'
        self.stock_fixture(self.warehouse, self.product, 700)
        desired = {}
        moves = self.env['stock.move']
        for name, demand, baseline, grant in [('Dealer A',400,50,250), ('Dealer B',300,20,180), ('Dealer C',200,20,120), ('Dealer D',100,10,50)]:
            customer = self.make_customer(name)
            priority = self.make_priority(self.env.company, name.upper().replace(' ', '_'))
            self.assign_priority(customer, priority)
            move = self.delivery_moves(self.make_sale(self.warehouse, customer, self.product, demand))
            move._update_reserved_quantity(baseline, move.location_id, strict=False)
            desired[move.id] = grant
            moves |= move
        self.policy.action_enable()
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        self.assertEqual((batch.outstanding_demand_snapshot, batch.eligible_unmet_demand_snapshot,
                          batch.eligible_available_quantity_snapshot, batch.shortage_quantity), (1000,900,600,300))
        batch.action_submit()
        review = self.wizard(batch, 'override')
        review.reason = 'Distributor manager confirms customer commitments for this physical shortage.'
        for line in review.line_ids: line.new_qty = desired[line.line_id.stock_move_id.id]
        review.action_confirm()
        self.wizard(batch, 'approve').action_confirm()
        self.apply(batch)
        self.assertEqual(batch.actual_reserved_quantity, 600)
        self.assertEqual(sum(moves.mapped('quantity')), 700)
        moves._action_assign()
        self.assertEqual(sum(moves.mapped('quantity')), 700)
        first = moves.sorted('id')[0]
        with self.assertRaises(ValidationError): first.write({'quantity': 350})
        self.deliver(first, 150)
        child = first.gt_allocation_hold_id.move_ids.filtered(lambda m: m.state not in ('done','cancel'))
        self.assertEqual(child.product_uom_qty, 250)
        child._action_assign()
        self.assertEqual(child.quantity, 150)
        vendor = self.env.ref('stock.stock_location_suppliers')
        receipt = self.env['stock.picking'].create(dict(company_id=self.env.company.id, picking_type_id=self.warehouse.in_type_id.id,
            location_id=vendor.id, location_dest_id=self.warehouse.lot_stock_id.id))
        incoming = self.env['stock.move'].create(dict(company_id=self.env.company.id, picking_id=receipt.id,
            product_id=self.product.id, uom_id=self.product.uom_id.id, product_uom_qty=300,
            location_id=vendor.id, location_dest_id=self.warehouse.lot_stock_id.id))
        incoming._action_confirm()
        incoming.write({'quantity': 300, 'picked': True})
        receipt.with_context(skip_backorder=True).button_validate()
        self.assertEqual(receipt.state, 'done')
        normal_action = self.wizard(batch, 'normal_release').action_confirm()
        normal = batch.env['gt.allocation.batch'].browse(normal_action['res_id'])
        self.assertEqual(normal.actual_reserved_quantity, 300)
        self.assertEqual(normal.operation_kind, 'normal')
        batch.action_reconcile()
        self.assertEqual(batch.actual_reserved_quantity, 600)
        self.assertEqual(batch.delivered_quantity, 100)
        self.assertEqual(batch.remaining_authorized_quantity, 500)
        for move in batch.entitlement_ids.hold_id.move_ids.filtered(lambda m: m.state not in ('done','cancel')):
            self.deliver(move, move.product_uom_qty)
        close = self.wizard(batch, 'close')
        close.reason = 'The distributor allocation is fully consumed and native delivery evidence reconciles.'
        close.action_confirm()
        self.assertEqual(batch.state, 'closed')
        self.assertEqual(batch.delivered_quantity, 600)
        self.assertTrue(batch.event_ids.filtered(lambda e: e.event_type == 'backorder_transfer'))
        foreign = self.make_company('Distributor isolated company')
        with self.assertRaises(AccessError): batch.with_context(allowed_company_ids=[foreign.id]).read(['execution_evidence'])
        logging.getLogger(__name__).info('PHASE4_END_TO_END %s', json.dumps(dict(steps=20, status='passed', physical_initial=700,
            protected_initial=100, unmet_initial=900, shortage=300, actual_applied=600,
            initial_total_native_reserved=700, partial_delivery=150, remaining_original_grant=150,
            received_native=300, normal_release_native=300, delivered_attributed_original=600,
            historical_applied_immutable=True, original_batch_closed=True, company_isolation=True)))
