# Copyright 2026 Golok Technology
from unittest.mock import patch
from odoo import fields
from odoo.tests.common import tagged
from odoo.exceptions import AccessError, ValidationError
from .common import AllocationCase

P = 'gt_shortage_allocation_rules.'


@tagged('post_install', '-at_install')
class TestWorkflow(AllocationCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.user.group_ids |= cls.env.ref(P + 'group_manager')
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        cls.warehouse.out_type_id.reservation_method = 'manual'
        cls.product = cls.make_product('Phase 3 workflow')
        cls.customer = cls.make_customer('Workflow A')
        cls.other = cls.make_customer('Workflow B')
        cls.policy = cls.make_policy(cls.warehouse, cls.product)
        cls.policy.strategy = 'proportional'
        cls.policy.action_enable()
        cls.manager = cls.make_user('workflow_manager', role='manager')
        cls.operator = cls.make_user('workflow_operator')
        cls.auditor = cls.make_user('workflow_auditor', role='auditor')
        cls.stranger = cls.make_user('workflow_stranger')
        cls.stranger.group_ids -= cls.env.ref(P + 'group_user')
        for user in (cls.manager, cls.operator, cls.auditor, cls.stranger):
            user.group_ids |= cls.env.ref('stock.group_stock_manager') | cls.env.ref('sales_team.group_sale_manager')
        cls.env.company.allocation_reviewer_id = cls.manager

    def proposal(self, user=None):
        self.stock_fixture(self.warehouse, self.product, 60)
        self.make_sale(self.warehouse, self.customer, self.product, 100)
        self.make_sale(self.warehouse, self.other, self.product, 100)
        return self.env['gt.allocation.batch'].with_user(user or self.manager)._save_simulation(self.env.company, self.warehouse, self.product)

    def wizard(self, batch, action):
        result = getattr(batch, 'action_' + action)()
        return batch.env[result['res_model']].browse(result['res_id'])

    def override(self, batch, values, reason='Commercial exception approved for current customer needs.'):
        wizard = self.wizard(batch, 'override')
        for line, value in zip(wizard.line_ids, values):
            line.new_qty = value
        wizard.reason = reason
        return wizard.action_confirm()

    def native(self):
        moves = self.env['stock.move'].search([('product_id', '=', self.product.id)])
        return (self.env['stock.quant'].search([('product_id', '=', self.product.id)]).read(['quantity', 'reserved_quantity']),
            moves.read(['product_uom_qty', 'quantity', 'state', 'reference_ids']),
            moves.move_line_ids.read(['quantity', 'quantity_product_uom', 'state']),
            moves.picking_id.read(['state']), moves.sale_line_id.read(['product_uom_qty']),
            self.env['stock.reference'].search([]).ids)

    def test_submit_duplicate_and_activity(self):
        batch = self.proposal(self.operator)
        self.assertEqual(batch.state, 'simulated')
        batch.action_submit()
        self.assertEqual(batch.state, 'submitted')
        self.assertEqual(batch.submitted_by, self.operator)
        self.assertTrue(batch.submitted_at)
        self.assertEqual(len(batch.activity_ids), 1)
        self.assertEqual(batch.activity_ids.user_id, self.manager)
        batch.action_submit()
        self.assertEqual(len(batch.activity_ids), 1)
        self.assertEqual(len(batch.event_ids.filtered(lambda e: e.event_type == 'submission')), 1)

    def test_submit_invalid_state_and_zero_pool(self):
        draft = self.make_batch(self.policy).with_user(self.manager)
        with self.assertRaises(ValidationError): draft.action_submit()
        self.make_sale(self.warehouse, self.customer, self.product, 100)
        zero = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        with self.assertRaises(ValidationError): zero.action_submit()
        self.assertEqual(zero.state, 'simulated')
        self.assertFalse(zero.event_ids.filtered(lambda e: e.event_type == 'submission'))

    def test_submit_unauthorized_and_other_requester(self):
        batch = self.proposal()
        for user in (self.auditor, self.stranger, self.operator):
            with self.assertRaises(AccessError): batch.with_user(user).action_submit()

    def test_blocking_exception_not_dismissible(self):
        batch = self.proposal()
        batch._exception('INVALID_RESERVATION_DATA', 'Reconcile unsafe reservation data.')
        batch._exception('INVALID_RESERVATION_DATA', 'Reconcile unsafe reservation data.')
        self.assertEqual(len(batch.exception_ids), 1)
        with self.assertRaises(ValidationError): batch.action_submit()
        for user in (self.operator, self.manager, self.auditor):
            with self.assertRaises(AccessError): batch.exception_ids.with_user(user).write({'resolved': True})
            with self.assertRaises(AccessError): batch.exception_ids.with_user(user).unlink()
        submitted = batch._save_simulation(batch.company_id, batch.warehouse_id, batch.product_id)
        submitted.action_submit()
        submitted._exception('INVALID_RESERVATION_DATA', 'Reconcile the business condition before approval.')
        with self.assertRaises(ValidationError): self.wizard(submitted, 'approve').action_confirm()
        self.assertEqual(submitted.state, 'submitted')
        self.assertFalse(submitted.event_ids.filtered(lambda e: e.event_type == 'approval'))

    def test_approve_freezes_and_digest(self):
        batch = self.proposal()
        batch.action_submit()
        wizard = self.wizard(batch, 'approve')
        wizard.action_confirm()
        self.assertEqual(batch.state, 'approved')
        self.assertEqual(batch.approved_by, self.manager)
        self.assertTrue(batch.approved_at)
        self.assertEqual(batch.approved_allocation_quantity, 60)
        self.assertEqual(batch.line_ids.mapped('approved_qty'), batch.line_ids.mapped('reviewed_qty'))
        self.assertEqual(batch.approval_fingerprint, batch._approval_digest())
        self.assertTrue(batch._verify_approval())
        with self.assertRaises(ValidationError): wizard.action_confirm()
        self.assertEqual(len(batch.event_ids.filtered(lambda e: e.event_type == 'approval')), 1)
        self.assertFalse(batch.activity_ids)
        # Trusted test-only corruption proves the digest binds quantities.
        line = batch.line_ids[0]
        original = line.approved_qty
        line.sudo()._review_write({'approved_qty': original - 1})
        self.assertNotEqual(batch.approval_fingerprint, batch._approval_digest())
        with self.assertRaises(ValidationError): batch._verify_approval()
        line.sudo()._review_write({'approved_qty': original})
        self.assertTrue(batch._verify_approval())

    def test_approval_state_matrix(self):
        batch = self.proposal()
        with self.assertRaises(ValidationError): batch.action_approve()
        batch.action_submit()
        approve = self.wizard(batch, 'approve')
        reject = self.wizard(batch, 'reject')
        reject.reason = 'The allocation proposal is no longer appropriate.'
        reject.action_confirm()
        self.assertEqual(batch.state, 'rejected')
        with self.assertRaises(ValidationError): approve.action_confirm()
        for action in ('submit', 'approve', 'override', 'cancel'):
            with self.assertRaises(ValidationError): getattr(batch, 'action_' + action)()

    def test_atomic_transfer_preserves_original_and_audit(self):
        batch = self.proposal()
        batch.action_submit()
        self.override(batch, [40, 20])
        self.assertEqual(batch.line_ids.mapped('proposed_qty'), [30, 30])
        self.assertEqual(batch.line_ids.mapped('reviewed_qty'), [40, 20])
        event = batch.event_ids.filtered(lambda e: e.event_type == 'manual_override')
        self.assertEqual(event.actor_id, self.manager)
        self.assertEqual(event.review_revision, 1)
        first = str(batch.line_ids[0].id)
        self.assertEqual(event.old_values[first]['reviewed'], 30)
        self.assertEqual(event.new_values[first]['reviewed'], 40)
        self.assertEqual(event.new_values[first]['proposed'], 30)
        self.wizard(batch, 'approve').action_confirm()
        self.assertEqual(batch.line_ids.mapped('approved_qty'), [40, 20])
        self.assertEqual(batch.actual_reserved_quantity, 0)
        self.assertFalse(any(batch.line_ids.mapped('actual_reserved_qty')))

    def test_override_invalid_quantity_matrix_atomicity(self):
        batch = self.proposal()
        batch.action_submit()
        digits = self.env['decimal.precision'].precision_get('Product Unit')
        for values in ([40, -1], [40, float('nan')], [40, float('inf')], [40, 10 ** (-digits-1)], [101, 0], [40, 30]):
            with self.assertRaises(ValidationError), self.cr.savepoint(): self.override(batch, values)
            self.assertEqual(batch.line_ids.mapped('reviewed_qty'), [30, 30])
            self.assertEqual(batch.review_revision, 0)
            self.assertFalse(batch.event_ids.filtered(lambda e: e.event_type == 'manual_override'))

    def test_override_reason_and_revision(self):
        batch = self.proposal()
        batch.action_submit()
        for reason in ('', '   ', 'xxxxxxxxxxxx'):
            with self.assertRaises(ValidationError): self.override(batch, [40, 20], reason)
        older = self.wizard(batch, 'override')
        self.override(batch, [40, 20])
        older.reason = 'Earlier review should not overwrite a current decision.'
        with self.assertRaises(ValidationError): older.action_confirm()
        self.assertEqual(batch.line_ids.mapped('reviewed_qty'), [40, 20])

    def test_override_unused_and_zero_approval(self):
        batch = self.proposal()
        batch.action_submit()
        self.override(batch, [20, 20])
        self.assertEqual(batch.unused_capacity, 20)
        approve = self.wizard(batch, 'approve')
        with self.assertRaises(ValidationError): approve.action_confirm()
        approve.acknowledge_unused = True
        approve.action_confirm()
        self.assertEqual(batch.approved_allocation_quantity, 40)

    def test_zero_approval_rejected(self):
        batch = self.proposal()
        batch.action_submit()
        self.override(batch, [0, 0])
        wizard = self.wizard(batch, 'approve')
        wizard.acknowledge_unused = True
        with self.assertRaises(ValidationError): wizard.action_confirm()
        self.assertEqual(batch.state, 'submitted')

    def test_approval_revision_mismatch(self):
        batch = self.proposal()
        batch.action_submit()
        old = self.wizard(batch, 'approve')
        self.override(batch, [40, 20])
        with self.assertRaises(ValidationError): old.action_confirm()
        self.assertEqual(batch.state, 'submitted')

    def test_reject_requires_reason(self):
        batch = self.proposal()
        batch.action_submit()
        wizard = self.wizard(batch, 'reject')
        with self.assertRaises(ValidationError): wizard.action_confirm()
        wizard.reason = 'Customer requirements need a revised allocation proposal.'
        wizard.action_confirm()
        self.assertEqual(batch.state, 'rejected')
        self.assertEqual(batch.rejected_by, self.manager)
        self.assertTrue(batch.rejected_at)
        self.assertFalse(batch.activity_ids)
        self.assertTrue(batch.event_ids.filtered(lambda e: e.event_type == 'rejection'))

    def test_cancel_permissions_and_duplicate(self):
        batch = self.proposal(self.operator)
        with self.assertRaises(AccessError): batch.with_user(self.stranger).action_cancel()
        with self.assertRaises(AccessError): batch.with_user(self.auditor).action_cancel()
        wizard = self.wizard(batch, 'cancel')
        with self.assertRaises(ValidationError): wizard.action_confirm()
        wizard.reason = 'Planning scope intentionally terminated by requester.'
        wizard.action_confirm(); wizard.action_confirm()
        self.assertEqual(batch.state, 'cancelled')
        self.assertEqual(batch.cancelled_from, 'simulated')
        self.assertEqual(batch.cancelled_by, self.operator)
        self.assertEqual(len(batch.event_ids.filtered(lambda e: e.event_type == 'cancellation')), 1)
        with self.assertRaises(AccessError): batch.unlink()

    def test_operator_cannot_cancel_submitted_or_approved(self):
        batch = self.proposal(self.operator)
        batch.action_submit()
        with self.assertRaises(AccessError): batch.action_cancel()
        batch = batch.with_user(self.manager)
        self.wizard(batch, 'approve').action_confirm()
        with self.assertRaises(AccessError): batch.with_user(self.operator).action_cancel()
        wizard = self.wizard(batch, 'cancel')
        wizard.reason = 'Authorized approval withdrawn before stock execution.'
        wizard.action_confirm()
        self.assertEqual(batch.state, 'cancelled')
        self.assertEqual(batch.approved_allocation_quantity, 60)
        with self.assertRaises(ValidationError): batch.action_approve()

    def test_replacement_history_and_current_data(self):
        batch = self.proposal()
        batch.action_submit()
        self.override(batch, [40, 20])
        self.stock_fixture(self.warehouse, self.product, -10)
        response = batch.action_check_freshness()
        self.assertEqual(response['tag'], 'display_notification')
        self.assertEqual(batch.state, 'stale')
        new = batch.env[batch._name].browse(batch.action_new_simulation()['res_id'])
        self.assertEqual(new.previous_batch_id, batch)
        self.assertEqual(batch.replacement_batch_ids, new)
        self.assertEqual(new.state, 'simulated')
        self.assertEqual(new.proposed_allocation_quantity, 50)
        self.assertEqual(new.line_ids.mapped('reviewed_qty'), [25, 25])
        self.assertFalse(new.approved_by)
        self.assertFalse(new.approval_fingerprint)
        self.assertEqual(batch.line_ids.mapped('reviewed_qty'), [40, 20])
        with self.assertRaises(ValidationError): new.action_approve()
        self.assertTrue(batch.event_ids.filtered(lambda e: e.event_type == 'replacement'))

    def test_replacement_no_shortage(self):
        batch = self.proposal()
        self.stock_fixture(self.warehouse, self.product, 500)
        batch.action_check_freshness()
        self.assertEqual(batch.state, 'stale')
        response = batch.action_new_simulation()
        self.assertEqual(response['tag'], 'display_notification')
        self.assertFalse(batch.replacement_batch_ids)

    def test_stale_persists_notification_no_duplicate(self):
        batch = self.proposal()
        batch.action_submit()
        approval = self.wizard(batch, 'approve')
        original = (batch.source_snapshot, batch.source_fingerprint, batch.line_ids.mapped('proposed_qty'))
        self.stock_fixture(self.warehouse, self.product, -5)
        response = approval.action_confirm()
        self.assertEqual(response['tag'], 'display_notification')
        self.assertEqual(batch.state, 'stale')
        self.assertEqual(batch.freshness, 'stale')
        self.assertTrue(batch.stale_at)
        self.assertEqual(batch.stale_by, self.manager)
        self.assertEqual(original, (batch.source_snapshot, batch.source_fingerprint, batch.line_ids.mapped('proposed_qty')))
        self.assertFalse(batch.activity_ids)
        batch.action_check_freshness()
        self.assertEqual(len(batch.event_ids.filtered(lambda e: e.event_type == 'stale_detection')), 1)
        with self.assertRaises(ValidationError): approval.action_confirm()
        replacement = batch.env[batch._name].browse(batch.action_new_simulation()['res_id'])
        replacement.action_submit()
        self.wizard(replacement, 'approve').action_confirm()
        frozen = (replacement.approval_fingerprint, replacement.approved_at, replacement.line_ids.mapped('approved_qty'))
        self.stock_fixture(self.warehouse, self.product, -5)
        replacement.action_check_freshness()
        self.assertEqual(replacement.state, 'stale')
        self.assertEqual(frozen, (replacement.approval_fingerprint, replacement.approved_at, replacement.line_ids.mapped('approved_qty')))

    def test_stale_material_change_matrix(self):
        # Native source mutations are test fixtures only, rolled back per case.
        batch = self.proposal()
        batch.action_submit()
        move = batch.line_ids[0].stock_move_id.sudo()
        actions = [lambda: move.write({'product_uom_qty': 110}),
            lambda: move.sale_line_id.write({'product_uom_qty': 110}),
            lambda: move.sale_line_id.order_id.action_cancel(), lambda: move._action_cancel(),
            lambda: move.picking_id.write({'scheduled_date': '2027-01-01 00:00:00'}),
            lambda: move._action_assign(force_qty=5),
            lambda: move.write({'procure_method': 'make_to_order'}),
            lambda: self.policy.action_retire(),
            lambda: self.warehouse.out_type_id.write({'reservation_method': 'at_confirm'}),
            lambda: self.warehouse.write({'delivery_steps': 'pick_ship'}),
            lambda: self.product.write({'tracking': 'lot'}),
            lambda: self.env['decimal.precision'].search([('name', '=', 'Product Unit')]).write({'digits': self.env['decimal.precision'].precision_get('Product Unit') + 1}),
            lambda: self.assign_priority(self.customer, self.make_priority(self.env.company, 'CHANGED')),
            lambda: self.customer.write({'parent_id': self.other.id})]
        class RollbackCase(Exception): pass
        for index, action in enumerate(actions):
            try:
                with self.cr.savepoint():
                    action()
                    batch.action_check_freshness()
                    self.assertEqual(batch.state, 'stale', 'source mutation index %s' % index)
                    self.assertFalse(batch.activity_ids)
                    raise RollbackCase()
            except RollbackCase:
                self.env.invalidate_all()

    def test_technical_error_not_valid_and_recovery(self):
        batch = self.proposal()
        engine = batch.env['gt.allocation.engine']
        with patch.object(type(engine), '_calculate', side_effect=RuntimeError('injected temporary outage')):
            response = batch.action_check_freshness()
        self.assertEqual(response['tag'], 'display_notification')
        self.assertEqual(batch.freshness, 'error')
        self.assertEqual(batch.state, 'simulated')
        self.assertFalse(batch.last_revalidation_success)
        batch.action_check_freshness()
        self.assertEqual(batch.freshness, 'valid')
        self.assertTrue(batch.exception_ids.resolved)

    def test_overlap_and_independent_pools(self):
        a = self.proposal()
        b = a._save_simulation(a.company_id, a.warehouse_id, a.product_id)
        a.action_submit(); b.action_submit()
        self.wizard(a, 'approve').action_confirm()
        self.wizard(b, 'approve').action_confirm()
        self.assertEqual(b.state, 'submitted')
        self.assertFalse(b.event_ids.filtered(lambda e: e.event_type == 'approval'))
        other_wh = self.make_warehouse(self.env.company, 'P3I')
        other_wh.out_type_id.reservation_method = 'manual'
        policy = self.make_policy(other_wh, self.product, code='INDEPENDENT')
        policy.action_enable()
        self.make_sale(other_wh, self.customer, self.product, 100)
        self.stock_fixture(other_wh, self.product, 10)
        c = a._save_simulation(a.company_id, other_wh, self.product)
        c.action_submit(); self.wizard(c, 'approve').action_confirm()
        self.assertEqual(c.state, 'approved')

    def test_direct_field_and_context_forgery_matrix(self):
        batch = self.proposal()
        for user in (self.operator, self.manager, self.auditor, self.stranger):
            b = batch.with_user(user).with_context(allocation_workflow=True, trusted=True, skip_security=True)
            for vals in ({'state': 'approved'}, {'approved_by': user.id}, {'approved_at': fields.Datetime.now()},
                         {'approval_fingerprint': 'forged'}, {'review_revision': 99}, {'company_id': self.env.company.id}, {'previous_batch_id': batch.id}):
                with self.assertRaises(AccessError): b.write(vals)
            for field in ('proposed_qty', 'reviewed_qty', 'approved_qty', 'actual_reserved_qty'):
                with self.assertRaises(AccessError): b.line_ids.write({field: 999})
            with self.assertRaises(AccessError): b.line_ids.unlink()
            with self.assertRaises(AccessError): b.event_ids.write({'reason': 'forged'})
            with self.assertRaises(AccessError): b.event_ids.unlink()
            with self.assertRaises(AccessError): b.env['gt.allocation.event'].create({'batch_id': b.id})
            with self.assertRaises(AccessError): b.env['gt.allocation.line'].create({'batch_id': b.id})
        batch.action_submit()
        for user in (self.operator, self.auditor, self.stranger):
            for action in ('override', 'approve', 'reject', 'review'):
                with self.assertRaises(AccessError): getattr(batch.with_user(user), 'action_' + action)()
            for model in ('override', 'approve', 'reject'):
                with self.assertRaises(AccessError): self.env[f'gt.allocation.{model}.wizard'].with_user(user).create({'batch_id': batch.id})

    def test_approved_evidence_immutable(self):
        batch = self.proposal()
        batch.action_submit()
        self.wizard(batch, 'approve').action_confirm()
        for field in ('policy_id', 'product_id', 'warehouse_id', 'source_fingerprint', 'policy_revision_snapshot', 'approval_fingerprint'):
            with self.assertRaises(AccessError): batch.write({field: False})
        with self.assertRaises(AccessError): batch.line_ids.write({'reviewed_qty': 1})
        with self.assertRaises(ValidationError): batch.action_override()
        with self.assertRaises(ValidationError): batch.action_submit()

    def test_notification_and_reviewer_security(self):
        with self.assertRaises(ValidationError), self.cr.savepoint(): self.env.company.allocation_reviewer_id = self.operator
        outsider = self.make_company('Review outsider')
        foreign = self.make_user('foreign_reviewer', role='manager', company_id=outsider.id, company_ids=[outsider.id])
        with self.assertRaises(ValidationError), self.cr.savepoint(): self.env.company.allocation_reviewer_id = foreign
        batch = self.proposal()
        self.assertFalse(batch._eligible_recipient(foreign))
        self.assertFalse(batch._eligible_recipient(self.stranger))
        self.env.company.allocation_reviewer_id = False
        response = batch.action_submit()
        self.assertEqual(batch.state, 'submitted')
        self.assertFalse(batch.activity_ids)
        self.assertIn('Configure', response['params']['message'])
        customer = self.make_customer('External recipient', email='external@example.test')
        message = batch.message_post(body='Private allocation review', partner_ids=[customer.id, foreign.partner_id.id], notify_skip_followers=True)
        self.assertFalse(message.notification_ids)
        self.assertFalse(message.sudo().mail_ids)
        self.assertFalse(message.partner_ids)
        self.assertFalse(batch.message_notify(partner_ids=[customer.id, foreign.partner_id.id], body='Private allocation review'))
        with self.assertRaises(AccessError): batch.message_subscribe(partner_ids=[customer.id])

    def test_company_and_source_access_isolation(self):
        batch = self.proposal()
        company = self.make_company('Workflow Company B')
        foreign = self.make_user('workflow_foreign', role='manager', company_id=company.id, company_ids=[company.id])
        with self.assertRaises(AccessError): batch.with_user(foreign).action_submit()
        with self.assertRaises(AccessError): batch.with_user(foreign).read(['source_snapshot'])
        for model, record in [('sale.order', batch.source_order_ids[:1]), ('stock.move', batch.source_move_ids[:1]), ('res.partner', batch.source_partner_ids[:1])]:
            source_lines, events = batch.line_ids, batch.event_ids
            restriction = self.env['ir.access'].create({'name': 'Workflow source restriction', 'model_id': self.env['ir.model']._get_id(model),
                'operation': 'r', 'domain': repr([('id', '!=', record.id)])})
            for records, cols in [(batch, ['customer_summary']), (source_lines, ['reviewed_qty']), (events, ['reason'])]:
                with self.assertRaises(AccessError): records.read(cols)
            restriction.unlink()

    def test_native_stock_nonmutation_all_workflows(self):
        batch = self.proposal()
        batch.line_ids[0].stock_move_id._action_assign(force_qty=5)
        unrelated = self.env['stock.move'].create({'product_id': self.product.id, 'product_uom_qty': 5, 'uom_id': self.product.uom_id.id,
            'location_id': self.warehouse.lot_stock_id.id, 'location_dest_id': self.env.ref('stock.stock_location_customers').id})
        unrelated._action_confirm(); unrelated._action_assign()
        batch = batch._save_simulation(batch.company_id, batch.warehouse_id, batch.product_id)
        self.assertEqual(batch.protected_reserved_quantity_snapshot, 10)
        before = self.native()
        batch.action_submit(); self.assertEqual(before, self.native())
        self.override(batch, [30, 20]); self.assertEqual(before, self.native())
        self.wizard(batch, 'approve').action_confirm(); self.assertEqual(before, self.native())
        batch.action_check_freshness(); self.assertEqual(before, self.native())
        cancel = self.wizard(batch, 'cancel'); cancel.reason = 'Terminate planning without touching native inventory.'
        cancel.action_confirm(); self.assertEqual(before, self.native())
        replacement = batch.env[batch._name].browse(batch.action_new_simulation()['res_id']); self.assertEqual(before, self.native())
        replacement.action_submit()
        reject = self.wizard(replacement, 'reject'); reject.reason = 'Reject planning without changing customer demand.'
        reject.action_confirm(); self.assertEqual(before, self.native())
        self.assertFalse(any(batch.line_ids.mapped('actual_reserved_qty')))
        current = replacement.env[replacement._name].browse(replacement.action_new_simulation()['res_id'])
        current.line_ids[0].stock_move_id.product_uom_qty += 10
        changed_native = self.native()
        current.action_check_freshness()
        self.assertEqual(current.state, 'stale')
        self.assertEqual(changed_native, self.native())

    def test_override_terminal_state_matrix(self):
        batch = self.proposal()
        batch.action_submit()
        wizard = self.wizard(batch, 'override')
        wizard.reason = 'This older override must never change terminal evidence.'
        wizard.line_ids[0].new_qty = 20
        class RollbackCase(Exception): pass
        for terminal in ('approved', 'rejected', 'cancelled', 'stale'):
            try:
                with self.cr.savepoint():
                    if terminal == 'approved': self.wizard(batch, 'approve').action_confirm()
                    elif terminal == 'stale':
                        self.stock_fixture(self.warehouse, self.product, -1)
                        batch.action_check_freshness()
                    else:
                        action = self.wizard(batch, 'reject' if terminal == 'rejected' else 'cancel')
                        action.reason = 'End the current proposal while preserving all evidence.'
                        action.action_confirm()
                    with self.assertRaises(ValidationError): wizard.action_confirm()
                    self.assertEqual(batch.state, terminal)
                    self.assertEqual(batch.line_ids.mapped('reviewed_qty'), [30, 30])
                    raise RollbackCase()
            except RollbackCase: self.env.invalidate_all()

    def test_override_move_level_precision(self):
        dozen = self.env.ref('uom.product_uom_dozen')
        self.product.uom_ids |= dozen
        for customer in (self.customer, self.other):
            order = self.make_sale(self.warehouse, customer, self.product, 120)
            self.delivery_moves(order).write({'uom_id': dozen.id, 'product_uom_qty': 10})
        self.stock_fixture(self.warehouse, self.product, 60)
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        # 0.01 base units is valid base precision, but not a complete move quantum.
        with self.assertRaises(ValidationError): self.override(batch, [30.01, 29.99])
        self.assertEqual(batch.line_ids.mapped('reviewed_qty'), [30, 30])

    def test_override_quota_deviation_does_not_change_configuration(self):
        self.policy.action_retire()
        revision = self.env['gt.allocation.policy'].browse(self.policy.action_new_revision()['res_id'])
        revision.strategy = 'quota'
        self.make_quota(revision, self.customer, 50)
        self.make_quota(revision, self.other, 50)
        revision.action_enable()
        batch = self.proposal()
        batch.action_submit()
        self.override(batch, [40, 20])
        self.assertEqual(revision.quota_ids.mapped('percentage'), [50, 50])
        self.assertFalse(self.customer.allocation_priority_id)
        self.wizard(batch, 'approve').action_confirm()
        self.assertEqual(batch.line_ids.mapped('approved_qty'), [40, 20])

    def test_atomic_rollback_after_partial_write(self):
        batch = self.proposal()
        batch.action_submit()
        cls = type(batch.line_ids)
        original = cls._review_write
        calls = []
        def fail_second(lines, vals):
            calls.append(lines.id)
            if len(calls) == 2: raise ValidationError('Injected second-line persistence failure')
            return original(lines, vals)
        with patch.object(cls, '_review_write', fail_second):
            with self.assertRaises(ValidationError): self.override(batch, [40, 20])
        self.assertEqual(len(calls), 2)
        self.assertEqual(batch.line_ids.mapped('reviewed_qty'), [30, 30])
        self.assertEqual(batch.review_revision, 0)
        self.assertFalse(batch.event_ids.filtered(lambda e: e.event_type == 'manual_override'))

    def test_customer_aggregation_and_drilldown_permissions(self):
        batch = self.proposal()
        self.env.flush_all()
        self.assertEqual(len(batch.customer_ids), 2)
        self.assertEqual(sum(batch.customer_ids.mapped('proposed')), 60)
        self.assertEqual(batch.customer_ids.mapped('order_count'), [1, 1])
        customer = batch.customer_ids[:1]
        self.assertEqual(customer.action_orders()['res_model'], 'sale.order')
        records = batch.customer_ids
        restriction = self.env['ir.access'].create({'name': 'Hide customer summary sources', 'model_id': self.env['ir.model']._get_id('sale.order'),
            'operation': 'r', 'domain': repr([('id', 'not in', batch.source_order_ids.ids)])})
        with self.assertRaises(AccessError): records.read(['reviewed'])
        with self.assertRaises(AccessError): customer.action_orders()
        restriction.unlink()

    def test_cross_company_override_and_replacement_references(self):
        batch = self.proposal()
        batch.action_submit()
        wizard = self.wizard(batch, 'override')
        company = self.make_company('Override Company B')
        wh = self.env['stock.warehouse'].search([('company_id', '=', company.id)], limit=1)
        wh.out_type_id.reservation_method = 'manual'
        policy = self.make_policy(wh, self.product, code='OVERRIDE_B')
        policy.action_enable()
        self.make_sale(wh, self.customer, self.product, 100)
        self.stock_fixture(wh, self.product, 10)
        foreign = self.env['gt.allocation.batch'].with_company(company)._save_simulation(company, wh, self.product)
        self.manager.company_ids |= company
        both = self.manager.with_context(allowed_company_ids=[self.env.company.id, company.id])
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.env['gt.allocation.override.line'].with_user(both).with_context(allowed_company_ids=[self.env.company.id, company.id]).create({
                'wizard_id': wizard.id, 'line_id': foreign.line_ids.id, 'new_qty': 1})
        with self.assertRaises(AccessError): batch.write({'previous_batch_id': foreign.id})
        outsider = self.make_user('replacement_outsider')
        with self.assertRaises(AccessError): batch.with_user(outsider).action_new_simulation()

    def test_untrusted_activity_recipient(self):
        batch = self.proposal()
        with self.assertRaises(ValidationError), self.cr.savepoint():
            batch.activity_schedule(P+'activity_review', user_id=self.stranger.id)

    def test_wizard_scope_and_revision_forgery(self):
        batch = self.proposal()
        batch.action_submit()
        for action in ('approve', 'override', 'reject', 'cancel'):
            wizard = self.wizard(batch, action)
            with self.assertRaises(AccessError): wizard.write({'review_revision': 100})
            with self.assertRaises(AccessError): wizard.write({'batch_id': batch.id})
        with self.assertRaises(AccessError):
            self.env['gt.allocation.override.wizard'].with_user(self.manager).create({'batch_id': batch.id, 'line_ids': []})

    def test_stale_policy_revision_quota_and_dates(self):
        batch = self.proposal()
        batch.action_submit()
        self.policy.action_retire()
        revision = self.env['gt.allocation.policy'].browse(self.policy.action_new_revision()['res_id'])
        revision.strategy = 'quota'
        self.make_quota(revision, self.customer, 80)
        revision.action_enable()
        batch.action_check_freshness()
        self.assertEqual(batch.state, 'stale')
        replacement = batch.env[batch._name].browse(batch.action_new_simulation()['res_id'])
        self.assertEqual(replacement.policy_id, revision)
        self.assertEqual(replacement.policy_revision_snapshot, 2)
        self.assertEqual(batch.policy_revision_snapshot, 1)
        self.assertFalse(replacement.approved_at)

    def test_view_and_wizard_loading(self):
        for xmlid in ('view_batch_form', 'view_batch_list', 'view_batch_search', 'view_override_wizard', 'view_approve_wizard', 'view_reject_wizard', 'view_cancel_wizard'):
            view = self.env.ref(P+xmlid)
            architecture = view.arch_db
            self.assertNotIn('action_apply', architecture)
            self.env[view.model].with_user(self.manager).get_view(view.id, view.type)

    def test_forged_review_quantity_blocks_approval(self):
        batch = self.proposal()
        batch.action_submit()
        # Trusted test-only corruption of the protected review value.
        batch.line_ids[0].sudo()._review_write({'reviewed_qty': 101, 'override_reason': 'Corrupt fixture for approval boundary verification.'})
        with self.assertRaises(ValidationError): self.wizard(batch, 'approve').action_confirm()
        self.assertEqual(batch.state, 'submitted')
        self.assertFalse(batch.approved_at)
        self.assertFalse(batch.event_ids.filtered(lambda e: e.event_type == 'approval'))

    def test_new_inaccessible_demand_never_reports_valid(self):
        batch = self.proposal()
        order = self.make_sale(self.warehouse, self.other, self.product, 25)
        restriction = self.env['ir.access'].create({'name': 'Hide newly added demand', 'model_id': self.env['ir.model']._get_id('sale.order'),
            'operation': 'r', 'domain': repr([('id', '!=', order.id)])})
        response = batch.action_check_freshness()
        self.assertEqual(response['tag'], 'display_notification')
        self.assertEqual(batch.freshness, 'error')
        self.assertFalse(batch.last_revalidation_success)
        self.assertEqual(batch.exception_ids.code, 'ACCESS_RESTRICTED')
        restriction.unlink()
        batch.action_check_freshness()
        self.assertEqual(batch.state, 'stale')

    def test_multicompany_approvals_with_same_product(self):
        a = self.proposal()
        company = self.make_company('Approved Company B')
        wh = self.env['stock.warehouse'].search([('company_id', '=', company.id)], limit=1)
        wh.out_type_id.reservation_method = 'manual'
        policy = self.make_policy(wh, self.product, code='APPROVE_B')
        policy.action_enable()
        self.make_sale(wh, self.customer, self.product, 100)
        self.stock_fixture(wh, self.product, 10)
        self.manager.company_ids |= company
        batches = self.env['gt.allocation.batch'].with_user(self.manager).with_context(allowed_company_ids=[self.env.company.id, company.id])
        b = batches._save_simulation(company, wh, self.product)
        a.action_submit(); b.action_submit()
        self.wizard(a, 'approve').action_confirm(); self.wizard(b, 'approve').action_confirm()
        self.assertEqual((a.state, b.state), ('approved', 'approved'))
        self.assertEqual((a.approved_allocation_quantity, b.approved_allocation_quantity), (60, 10))
        self.assertEqual(b.event_ids.company_id, company)
        self.assertEqual(b.exception_ids.company_id, company)
        restricted = b.with_context(allowed_company_ids=[self.env.company.id])
        with self.assertRaises(AccessError): restricted.action_check_freshness()

    def test_phase_two_review_initialization_migration(self):
        import runpy
        from pathlib import Path
        batch = self.proposal()
        original = batch.line_ids.mapped('proposed_qty')
        batch.line_ids.sudo()._review_write({'reviewed_qty': 0})
        migrate = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'migrations/20.0.3.0.0/post-migration.py'))['migrate']
        self.env.flush_all()
        migrate(self.cr, '20.0.2.0.0')
        self.env.invalidate_all()
        self.assertEqual(batch.line_ids.mapped('reviewed_qty'), original)
        self.assertEqual(batch.line_ids.mapped('proposed_qty'), original)
        self.assertFalse(batch.approved_at)
