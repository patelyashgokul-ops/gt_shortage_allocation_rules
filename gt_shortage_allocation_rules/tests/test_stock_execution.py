# Copyright 2026 Golok Technology
from copy import deepcopy
import json
import logging
import time
from unittest.mock import patch

from odoo.exceptions import AccessError, ValidationError
from odoo.service.model import call_kw
from odoo.tests.common import tagged
from odoo import sql_db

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
        # Inject below the authorization cap: asking the guarded adapter for
        # too much merely caps safely and does not emulate a faulty native API.
        original = move_class._update_reserved_quantity_vals
        for difference in (-1, 1):
            def reserve(move, need, *args, **kwargs):
                return original(move, need + difference, *args, **kwargs)
            with patch.object(move_class, '_update_reserved_quantity_vals', reserve):
                with self.assertRaisesRegex(ValidationError, 'exact approved|UNAUTHORIZED_RESERVATION'):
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

    def test_native_full_move_in_shortage_pool(self):
        self.stock_fixture(self.warehouse, self.product, 120)
        for customer in (self.customer, self.other):
            self.make_sale(self.warehouse, customer, self.product, 100)
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        wizard = self.wizard(batch, 'override')
        wizard.reason = 'Reserve the first full demand and retain the remaining grant for the second customer.'
        for index, line in enumerate(wizard.line_ids):
            line.new_qty = 100 if index == 0 else 20
        wizard.action_confirm()
        self.wizard(batch, 'approve').action_confirm()
        evidence = self.probe(batch)
        self.assertEqual(sorted(float(q) for q in evidence['actual_by_move'].values()), [20, 100])
        self.assertEqual(float(evidence['actual_total']), 120)

    def test_native_fractional_quantity(self):
        self.env['decimal.precision'].search([('name', '=', 'Product Unit')]).digits = 2
        self.stock_fixture(self.warehouse, self.product, .70)
        for customer in (self.customer, self.other):
            self.make_sale(self.warehouse, customer, self.product, 1)
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        self.wizard(batch, 'approve').action_confirm()
        evidence = self.probe(batch)
        self.assertEqual(float(evidence['actual_total']), .70)
        self.assertEqual(sorted(float(q) for q in evidence['actual_by_move'].values()), [.35, .35])

    def test_native_converted_uom(self):
        self.env['decimal.precision'].search([('name', '=', 'Product Unit')]).digits = 2
        dozen = self.env.ref('uom.product_uom_dozen')
        self.product.uom_ids |= dozen
        order = self.env['sale.order'].create({'partner_id': self.customer.id, 'warehouse_id': self.warehouse.id,
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_id': dozen.id, 'product_uom_qty': 2})]})
        order.action_confirm()
        self.delivery_moves(order).write({'uom_id': dozen.id, 'product_uom_qty': 2})
        self.stock_fixture(self.warehouse, self.product, 10.25)
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        self.wizard(batch, 'approve').action_confirm()
        evidence = self.probe(batch)
        self.assertAlmostEqual(float(evidence['actual_total']), 10.20)
        for move_id, move in evidence['after']['moves'].items():
            self.assertEqual(float(move['demand']), 2)
            self.assertAlmostEqual(float(move['quantity']), .85)

    def test_apply_unauthorized_company_context(self):
        batch = self.approved()
        other_company = self.make_company('Denied execution company')
        with self.assertRaises(AccessError):
            batch.with_context(allowed_company_ids=[other_company.id]).action_apply()
        with self.assertRaises(AccessError):
            self.probe(batch.with_context(allowed_company_ids=[other_company.id]))

    def test_native_mixed_ownership_excluded(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.warehouse.lot_stock_id, 5, owner_id=self.other)
        batch = self.approved()
        native = self.native()
        evidence = self.probe(batch)
        self.assertEqual(float(evidence['actual_total']), 60)
        self.assertTrue(all(not row['owner'] for row in evidence['after']['lines'].values()))
        self.assertEqual(native, self.native())

    def test_native_probe_is_not_rpc_callable(self):
        service = self.env['gt.allocation.native.diagnostic'].with_user(self.manager)
        with self.assertRaises((AccessError, AttributeError)):
            call_kw(service, '_probe', [], {})

    def test_apply_verified_and_idempotent(self):
        batch = self.approved()
        native = self.native()
        wizard = self.wizard(batch, 'apply')
        self.assertEqual(wizard.approval_fingerprint, batch.approval_fingerprint)
        for _ in range(2):
            response = wizard.action_confirm()
            self.assertEqual(response['params']['type'], 'success')
        self.assertEqual(batch.execution_status, 'applied')
        self.assertEqual(batch.state, 'applied')
        self.assertEqual(batch.actual_reserved_quantity, 60)
        self.assertEqual([q['quantity'] for q in native[0]], [q['quantity'] for q in self.native()[0]])
        self.assertEqual(len(batch.event_ids.filtered(lambda e: e.event_type == 'execution_requested')), 1)
        self.assertEqual(len(batch.event_ids.filtered(lambda e: e.event_type == 'allocation_execution')), 1)
        self.assertEqual(len(batch.entitlement_ids), 2)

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
        with self.assertRaises(AccessError):
            self.wizard(batch.with_user(self.operator).with_context(allocation_execution=True, skip_allocation=True,
                bypass_reservation=True, execution_verified=True), 'apply')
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

    def test_apply_audit_failure_rolls_back_execution(self):
        batch = self.approved()
        wizard = self.wizard(batch, 'apply')
        original = type(batch)._event
        def event(record, kind, *args, **kwargs):
            if kind == 'allocation_execution':
                raise ValidationError('Injected audit persistence failure')
            return original(record, kind, *args, **kwargs)
        with patch.object(type(batch), '_event', event):
            result = wizard.action_confirm()
        self.assertEqual(result['params']['type'], 'warning')
        self.assertEqual(batch.execution_status, 'blocked')
        self.assertEqual(batch.state, 'approved')
        self.assertFalse(batch.entitlement_ids)
        self.assertFalse(batch.event_ids.filtered(lambda e: e.event_type == 'execution_requested'))
        self.assertTrue(batch.exception_ids.filtered(lambda e: e.code == 'NATIVE_RESERVATION_FAILED'))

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
        for model, view in [('gt.allocation.batch', 'view_batch_form'), ('gt.allocation.apply.wizard', 'view_apply_wizard')]:
            result = batch.env[model].get_view(batch.env.ref('gt_shortage_allocation_rules.' + view).id, 'form')
            self.assertIn('execution_blocker', result['arch'])

    def test_context_defaults_cannot_forge_execution_evidence(self):
        context = dict(default_state='applied', default_actual_reserved_quantity=5,
            default_actual_reserved_qty=5, default_approved_qty=5, default_applied_by=self.manager.id,
            default_applied_at='2020-01-01 00:00:00', default_approval_fingerprint='forged',
            default_execution_status='blocked', default_source_fingerprint='forged')
        model = self.env['gt.allocation.batch'].with_user(self.manager).with_context(**context)
        draft = model.create({'company_id': self.env.company.id, 'policy_id': self.policy.id})
        self.assertEqual(draft.state, 'draft')
        self.assertEqual(draft.execution_status, 'unavailable')
        self.assertFalse(draft.actual_reserved_quantity)
        self.assertFalse(draft.applied_by)
        self.assertFalse(draft.applied_at)
        self.assertFalse(draft.approval_fingerprint)
        self.assertFalse(draft.source_fingerprint)
        batch = self.proposal().with_context(**context)
        # Re-create through the trusted simulation path with the hostile defaults.
        fresh = batch._save_simulation(batch.company_id, batch.warehouse_id, batch.product_id)
        self.assertFalse(any(fresh.line_ids.mapped('actual_reserved_qty')))
        self.assertFalse(any(fresh.line_ids.mapped('approved_qty')))
        self.assertEqual(fresh.state, 'simulated')
        self.assertFalse(fresh.applied_by)
        product = self.make_product('Protected default policy scope')
        policy = self.env['gt.allocation.policy'].with_user(self.manager).with_context(
            default_status='enabled', default_revision=99).create(dict(name='Default guard', code='DEFAULT_GUARD',
                company_id=self.env.company.id, warehouse_id=self.warehouse.id, product_id=product.id))
        self.assertEqual(policy.status, 'draft')
        self.assertEqual(policy.revision, 1)
        priority = self.make_priority(self.env.company, 'DEFAULT_ASSIGNMENT')
        with self.assertRaises(AccessError):
            self.env['res.partner'].with_user(self.operator).with_context(
                default_allocation_priority_id=priority.id).create({'name': 'Unauthorized default priority'})
        allowed = self.env['res.partner'].with_user(self.manager).with_context(
            default_allocation_priority_id=priority.id).create({'name': 'Authorized default priority'})
        self.assertEqual(allowed.allocation_priority_id, priority)

    def test_context_defaults_cannot_resolve_execution_blocker(self):
        batch = self.approved().with_context(default_resolved=True, default_resolved_by=self.manager.id,
            default_resolved_at='2020-01-01 00:00:00', default_resolution_notes='forged')
        with patch.object(type(batch), '_execute_native', side_effect=ValidationError('Native failure injected')):
            self.wizard(batch, 'apply').action_confirm()
        exception = batch.exception_ids.filtered(lambda e: e.code == 'NATIVE_RESERVATION_FAILED')
        self.assertTrue(exception)
        self.assertFalse(exception.resolved)
        self.assertFalse(exception.resolved_by)
        self.assertFalse(exception.resolved_at)
        self.assertFalse(exception.resolution_notes)

    def test_distributor_700_unit_native_diagnostic(self):
        self.product.name = 'Industrial Electrical Component'
        self.stock_fixture(self.warehouse, self.product, 700)
        expectations = {}
        for name, demand, baseline, grant in [('Dealer A', 400, 50, 250), ('Dealer B', 300, 20, 180),
                                             ('Dealer C', 200, 20, 120), ('Dealer D', 100, 10, 50)]:
            customer = self.make_customer(name)
            priority = self.make_priority(self.env.company, name.upper().replace(' ', '_'))
            self.assign_priority(customer, priority)
            order = self.make_sale(self.warehouse, customer, self.product, demand)
            move = self.delivery_moves(order)
            move._update_reserved_quantity(baseline, self.warehouse.lot_stock_id, strict=False)
            expectations[move.id] = dict(customer=name, demand=demand, baseline=baseline, grant=grant)
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        self.assertEqual(batch.outstanding_demand_snapshot, 1000)
        self.assertEqual(batch.eligible_unmet_demand_snapshot, 900)
        self.assertEqual(batch.eligible_available_quantity_snapshot, 600)
        self.assertEqual(batch.shortage_quantity, 300)
        batch.action_submit()
        override = self.wizard(batch, 'override')
        override.reason = 'Distributor manager reviewed customer commitments for this shortage.'
        for line in override.line_ids:
            line.new_qty = expectations[line.line_id.stock_move_id.id]['grant']
        override.action_confirm()
        self.wizard(batch, 'approve').action_confirm()
        before = self.native()
        evidence = self.probe(batch)
        self.assertEqual(float(evidence['actual_total']), 600)
        total = sum(float(line['quantity']) for line in evidence['after']['lines'].values())
        self.assertEqual(total, 700)
        for move_id, expectation in expectations.items():
            self.assertEqual(float(evidence['actual_by_move'][str(move_id)]), expectation['grant'])
        self.assertEqual(self.native(), before)
        self.assertEqual(batch.state, 'approved')
        self.assertEqual(batch.actual_reserved_quantity, 0)
        logging.getLogger(__name__).info('PHASE4_DISTRIBUTOR_DIAGNOSTIC %s', json.dumps(dict(
            physical=700, protected=100, unmet=900, approved=600, diagnostic_native_increment=600,
            diagnostic_total_reserved=700, diagnostic_pending=300, committed=False,
            actual_managed_applied=0, actual_reservations_after_rollback=100,
            expected_by_move=expectations, full_end_to_end='covered by TestOperations.test_operations_distributor_end_to_end')))

    def test_native_500_move_diagnostic_performance(self):
        self.policy.action_retire()
        policy = self.env['gt.allocation.policy'].browse(self.policy.action_new_revision()['res_id'])
        policy.strategy = 'priority'
        customers = self.env['res.partner'].create([{'name': 'P4 Scale '+str(i)} for i in range(100)])
        orders = self.env['sale.order'].create([{'partner_id': p.id, 'warehouse_id': self.warehouse.id,
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 10}) for _ in range(2+j)]}
            for p in customers for j in range(2)])
        orders.action_confirm()
        moves = self.delivery_moves(orders)
        self.assertEqual(len(moves), 500)
        child = self.env['stock.location'].create({'name': 'P4 Scale bin', 'location_id': self.warehouse.lot_stock_id.id,
            'company_id': self.env.company.id})
        self.stock_fixture(self.warehouse, self.product, 200)
        self.env['stock.quant']._update_available_quantity(self.product, child, 200)
        moves[:20]._action_assign(force_qty=5)
        policy.action_enable()
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        # Priority naturally selects a realistic subset. All 500 planning rows
        # remain covered by the same approval and native verification.
        self.analyze_bulk_fixture()
        approval_started, approval_queries = time.perf_counter(), sql_db.sql_counter
        self.wizard(batch, 'approve').action_confirm()
        logging.getLogger(__name__).info('PHASE6_APPROVAL_PERFORMANCE %s', json.dumps(dict(
            customers=100, planning_moves=500, seconds=time.perf_counter()-approval_started,
            queries=sql_db.sql_counter-approval_queries)))
        start, queries = time.perf_counter(), sql_db.sql_counter
        evidence = self.probe(batch)
        elapsed, count = time.perf_counter()-start, sql_db.sql_counter-queries
        self.assertEqual(batch.product_id.uom_id.compare(
            float(evidence['actual_total']), batch.approved_allocation_quantity), 0)
        self.assertEqual(len(batch.line_ids), 500)
        logging.getLogger(__name__).info('PHASE4_DIAGNOSTIC_PERFORMANCE %s', json.dumps(dict(
            customers=100, orders=200, planning_moves=500, locations=2, protected_moves=20,
            reservation_calls=len(batch.line_ids.filtered(lambda line: line.approved_qty)),
            diagnostic_seconds=elapsed, diagnostic_queries=count,
            includes_source_revalidation_locks_reservation_verification_and_rollback=True,
            committing_execution=False, reconciliation_measurement='measured separately by the actual Apply below')))
        start, queries = time.perf_counter(), sql_db.sql_counter
        self.wizard(batch, 'apply').action_confirm()
        execution_seconds, execution_queries = time.perf_counter()-start, sql_db.sql_counter-queries
        self.assertEqual(batch.state, 'applied')
        self.assertEqual(batch.actual_reserved_quantity, 300)
        self.assertEqual(sum(moves.mapped('quantity')), 400)
        start, queries = time.perf_counter(), sql_db.sql_counter
        batch.action_reconcile()
        reconciliation_seconds, reconciliation_queries = time.perf_counter()-start, sql_db.sql_counter-queries
        logging.getLogger(__name__).info('PHASE4_EXECUTION_PERFORMANCE %s', json.dumps(dict(
            customers=100, orders=200, planning_moves=500, locations=2, protected_moves=20,
            native_reservation_calls=len(batch.entitlement_ids), actual_additional=300, actual_total_reserved=400,
            execution_seconds=execution_seconds, execution_queries=execution_queries,
            reconciliation_seconds=reconciliation_seconds, reconciliation_queries=reconciliation_queries)))
