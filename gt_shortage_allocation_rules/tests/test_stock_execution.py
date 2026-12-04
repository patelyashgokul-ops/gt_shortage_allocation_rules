# Copyright 2026 Golok Technology
from copy import deepcopy
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.service.model import call_kw
from odoo.tests.common import tagged

from . import test_workflow
from .common import AllocationCase


@tagged('post_install', '-at_install')
class TestStockExecution(AllocationCase):
    """Real native reservations inside an unconditional rollback diagnostic.

    Helpers are reused without inheriting earlier test methods.
    """

    proposal = test_workflow.TestWorkflow.proposal
    wizard = test_workflow.TestWorkflow.wizard
    native = test_workflow.TestWorkflow.native

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        prefix = 'gt_shortage_allocation_rules.'
        cls.env.user.group_ids |= cls.env.ref(prefix + 'group_manager')
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        cls.warehouse.out_type_id.reservation_method = 'manual'
        cls.product = cls.make_product('Phase 4 rollback diagnostic')
        cls.customer = cls.make_customer('Native A')
        cls.other = cls.make_customer('Native B')
        cls.policy = cls.make_policy(cls.warehouse, cls.product)
        cls.policy.strategy = 'proportional'
        cls.policy.action_enable()
        cls.manager = cls.make_user('native_manager', role='manager')
        cls.operator = cls.make_user('native_operator')
        cls.auditor = cls.make_user('native_auditor', role='auditor')
        cls.stranger = cls.make_user('native_stranger')
        cls.stranger.group_ids -= cls.env.ref(prefix + 'group_user')
        for user in (cls.manager, cls.operator, cls.auditor, cls.stranger):
            user.group_ids |= cls.env.ref('stock.group_stock_manager') | cls.env.ref('sales_team.group_sale_manager')
        cls.env.company.allocation_reviewer_id = cls.manager

    def approved(self):
        batch = self.proposal()
        batch.action_submit()
        self.wizard(batch, 'approve').action_confirm()
        return batch

    def probe(self, batch):
        return batch.env['gt.allocation.native.diagnostic']._probe(batch)

    def test_native_exact_partial_probe_and_rollback(self):
        batch = self.approved()
        native = self.native()
        evidence = self.probe(batch)
        self.assertEqual(float(evidence['actual_total']), 60)
        self.assertEqual(sorted(float(q) for q in evidence['actual_by_move'].values()), [30, 30])
        self.assertFalse(evidence['committed'])
        self.assertEqual(native, self.native())
        self.assertEqual(batch.state, 'approved')
        self.assertFalse(batch.actual_reserved_quantity)
        self.assertFalse(batch.event_ids.filtered(lambda e: e.event_type == 'allocation_execution'))

    def test_native_existing_target_and_unrelated_reservations(self):
        self.stock_fixture(self.warehouse, self.product, 100)
        a = self.make_sale(self.warehouse, self.customer, self.product, 100)
        b = self.make_sale(self.warehouse, self.other, self.product, 10)
        self.delivery_moves(a)._update_reserved_quantity(20, self.warehouse.lot_stock_id, strict=False)
        self.delivery_moves(b)._action_assign()
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        self.wizard(batch, 'approve').action_confirm()
        native = self.native()
        evidence = self.probe(batch)
        self.assertEqual(float(evidence['actual_total']), 70)
        move = str(self.delivery_moves(a).id)
        self.assertEqual(float(evidence['after']['moves'][move]['quantity']), 90)
        self.assertEqual(evidence['before']['sales'], evidence['after']['sales'])
        self.assertEqual(native, self.native())

    def test_native_multiple_locations(self):
        bin_location = self.env['stock.location'].create({'name': 'Second bin', 'location_id': self.warehouse.lot_stock_id.id,
            'usage': 'internal', 'company_id': self.env.company.id})
        self.env['stock.quant']._update_available_quantity(self.product, bin_location, 15)
        batch = self.approved()
        evidence = self.probe(batch)
        self.assertEqual(float(evidence['actual_total']), 75)
        self.assertEqual(len({v['location'] for v in evidence['after']['lines'].values()}), 2)
        self.assertFalse(self.env['stock.move.line'].search([('product_id', '=', self.product.id)]))

    def test_native_first_middle_last_failure_rollback(self):
        batch = self.approved()
        # Add a third demand source before approving a replacement proposal.
        batch.action_cancel()
        cancel = batch.env['gt.allocation.cancel.wizard'].search([('batch_id', '=', batch.id)], order='id desc', limit=1)
        cancel.reason = 'Replace approval to exercise three native reservation calls.'
        cancel.action_confirm()
        self.make_sale(self.warehouse, self.make_customer('Third native customer'), self.product, 100)
        batch = batch._save_simulation(batch.company_id, batch.warehouse_id, batch.product_id)
        batch.action_submit()
        self.wizard(batch, 'approve').action_confirm()
        native = self.native()
        move_class = type(batch.line_ids.stock_move_id)
        original = move_class._update_reserved_quantity
        for failure in (1, 2, 3):
            calls = []
            def reserve(move, *args, **kwargs):
                calls.append(move.id)
                result = original(move, *args, **kwargs)
                if len(calls) == failure:
                    raise ValidationError('Injected native reservation failure')
                return result
            with patch.object(move_class, '_update_reserved_quantity', reserve):
                with self.assertRaisesRegex(ValidationError, 'Injected native'):
                    self.probe(batch)
            self.assertEqual(native, self.native())
            self.assertEqual(batch.state, 'approved')

    def test_native_short_and_excess_return_rollback(self):
        batch = self.approved()
        native = self.native()
        move_class = type(batch.line_ids.stock_move_id)
        original = move_class._update_reserved_quantity
        for difference in (-1, 1):
            def reserve(move, need, *args, **kwargs):
                return original(move, need + difference, *args, **kwargs)
            with patch.object(move_class, '_update_reserved_quantity', reserve):
                with self.assertRaisesRegex(ValidationError, 'exact approved'):
                    self.probe(batch)
            self.assertEqual(native, self.native())

    def test_native_false_return_independently_detected(self):
        batch = self.approved()
        native = self.native()
        move_class = type(batch.line_ids.stock_move_id)
        with patch.object(move_class, '_update_reserved_quantity', lambda move, need, *args, **kwargs: need):
            with self.assertRaisesRegex(ValidationError, 'Actual native reservation'):
                self.probe(batch)
        self.assertEqual(native, self.native())

    def test_native_postcondition_failure_rollback(self):
        batch = self.approved()
        native = self.native()
        service = batch.env['gt.allocation.native.diagnostic']
        with patch.object(type(service), '_verify_postconditions', side_effect=ValidationError('Injected verification failure')):
            with self.assertRaisesRegex(ValidationError, 'Injected verification'):
                self.probe(batch)
        self.assertEqual(native, self.native())

    def test_native_changed_source_refused(self):
        batch = self.approved()
        self.stock_fixture(self.warehouse, self.product, -5)
        native = self.native()
        with self.assertRaisesRegex(ValidationError, 'source changed'):
            self.probe(batch)
        self.assertEqual(native, self.native())

    def test_native_mixed_ownership_refused(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.warehouse.lot_stock_id, 5, owner_id=self.other)
        batch = self.approved()
        native = self.native()
        with self.assertRaisesRegex(ValidationError, 'Mixed ownership'):
            self.probe(batch)
        self.assertEqual(native, self.native())

    def test_native_probe_is_not_rpc_callable(self):
        service = self.env['gt.allocation.native.diagnostic'].with_user(self.manager)
        with self.assertRaises((AccessError, AttributeError)):
            call_kw(service, '_probe', [], {})

    def test_apply_blocker_durable_and_idempotent(self):
        batch = self.approved()
        native = self.native()
        wizard = self.wizard(batch, 'apply')
        self.assertEqual(wizard.approval_fingerprint, batch.approval_fingerprint)
        for _ in range(2):
            response = wizard.action_confirm()
            self.assertEqual(response['params']['type'], 'warning')
        self.assertEqual(batch.execution_status, 'blocked')
        self.assertEqual(batch.state, 'approved')
        self.assertEqual(native, self.native())
        self.assertEqual(len(batch.event_ids.filtered(lambda e: e.event_type == 'execution_requested')), 1)
        self.assertEqual(len(batch.event_ids.filtered(lambda e: e.event_type == 'execution_blocked')), 1)
        self.assertEqual(len(batch.exception_ids.filtered(lambda e: e.code == 'PHASE4_RELEASE_BLOCKED')), 1)

    def test_apply_unauthorized_manager_actions(self):
        batch = self.approved()
        for user in (self.operator, self.auditor, self.stranger):
            with self.assertRaises(AccessError):
                batch.with_user(user).action_apply()
            with self.assertRaises(AccessError):
                batch.with_user(user)._request_execution(batch.approval_review_revision, batch.approval_fingerprint)
        self.assertFalse(batch.applied_by)

    def test_apply_confirmation_metadata_immutable(self):
        batch = self.approved()
        wizard = self.wizard(batch, 'apply')
        for field, value in [('batch_id', batch.id), ('approval_fingerprint', 'forged'), ('approval_revision', 999)]:
            with self.assertRaises(AccessError):
                wizard.write({field: value})
            if field != 'batch_id':
                with self.assertRaises(AccessError):
                    batch.env[wizard._name].create({'batch_id': batch.id, field: value})
        with self.assertRaises(AccessError):
            batch.env[wizard._name].create({'batch_id': batch.id, 'approved_total': 999})

    def test_apply_forged_context_cannot_enable_execution(self):
        batch = self.approved()
        native = self.native()
        wizard = self.wizard(batch.with_context(allocation_execution=True, skip_allocation=True,
            bypass_reservation=True, execution_verified=True), 'apply')
        wizard.action_confirm()
        self.assertEqual(batch.state, 'approved')
        self.assertEqual(native, self.native())

    def test_apply_source_change_stale_persists(self):
        batch = self.approved()
        wizard = self.wizard(batch, 'apply')
        digest = batch.approval_fingerprint
        self.stock_fixture(self.warehouse, self.product, -5)
        native = self.native()
        wizard.action_confirm()
        self.assertEqual(batch.state, 'stale')
        self.assertEqual(batch.approval_fingerprint, digest)
        self.assertEqual(native, self.native())
        self.assertFalse(batch.event_ids.filtered(lambda e: e.event_type == 'allocation_execution'))

    def test_apply_audit_failure_rolls_back_blocker(self):
        batch = self.approved()
        wizard = self.wizard(batch, 'apply')
        original = type(batch)._event
        def event(record, kind, *args, **kwargs):
            if kind == 'execution_blocked':
                raise ValidationError('Injected audit persistence failure')
            return original(record, kind, *args, **kwargs)
        with patch.object(type(batch), '_event', event):
            with self.assertRaisesRegex(ValidationError, 'audit persistence'):
                wizard.action_confirm()
        self.assertEqual(batch.execution_status, 'unavailable')
        self.assertFalse(batch.event_ids.filtered(lambda e: e.event_type == 'execution_requested'))
        self.assertFalse(batch.exception_ids.filtered(lambda e: e.code == 'PHASE4_RELEASE_BLOCKED'))

    def test_native_verifier_detects_protected_corruption(self):
        batch = self.approved()
        service = batch.env['gt.allocation.native.diagnostic']
        evidence = self.probe(batch)
        # Fresh diagnostic output uses canonical string keys and quantities;
        # verification itself operates on raw native snapshots.
        before = service._snapshot(batch)
        after = deepcopy(before)
        move_id = batch.line_ids[0].stock_move_id.id
        after['moves'][move_id]['demand'] += 1
        with self.assertRaisesRegex(ValidationError, 'Original move demand'):
            service._verify_postconditions(batch, before, after)
        self.assertEqual(float(evidence['actual_total']), 60)

    def test_apply_view_loads(self):
        batch = self.approved()
        for model, view in [('gt.allocation.batch', 'view_batch_execution'), ('gt.allocation.apply.wizard', 'view_apply_wizard')]:
            result = batch.env[model].get_view(batch.env.ref('gt_shortage_allocation_rules.' + view).id, 'form')
            self.assertIn('execution_blocker', result['arch'])
