# Copyright 2026 Golok Technology
import csv
import io
import json
import time
from unittest.mock import patch
from pathlib import Path

from odoo.tests.common import tagged
from odoo import sql_db
from odoo.exceptions import AccessError, ValidationError
from .common import AllocationCase
from .test_operations import TestOperations
from .test_stock_execution import TestStockExecution
from ..models.reporting import csv_cell, ratio
from ..models import reporting as reporting_module


@tagged('post_install', '-at_install')
class TestReporting(AllocationCase):
    proposal = TestOperations.proposal
    approved = TestStockExecution.approved
    wizard = TestStockExecution.wizard
    apply = TestOperations.apply
    deliver = TestOperations.deliver
    native = TestStockExecution.native

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        prefix = 'gt_shortage_allocation_rules.'
        cls.env.user.group_ids |= cls.env.ref(prefix+'group_manager')
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        cls.warehouse.out_type_id.reservation_method = 'manual'
        cls.product = cls.make_product('Reporting product')
        cls.customer = cls.make_customer('Reporting 客户 A')
        cls.other = cls.make_customer('Reporting B')
        cls.policy = cls.make_policy(cls.warehouse, cls.product, strategy='proportional')
        cls.manager = cls.make_user('report_manager', role='manager')
        cls.operator = cls.make_user('report_user')
        cls.auditor = cls.make_user('report_auditor', role='auditor')
        cls.stranger = cls.make_user('report_stranger')
        cls.stranger.group_ids -= cls.env.ref(prefix+'group_user')
        for user in (cls.manager, cls.operator, cls.auditor, cls.stranger):
            user.group_ids |= cls.env.ref('stock.group_stock_manager') | cls.env.ref('sales_team.group_sale_manager')
        cls.env.company.allocation_reviewer_id = cls.manager

    def report(self, user=None, **filters):
        return self.env['gt.allocation.reporting'].with_user(user or self.manager).dashboard(dict(product_id=self.product.id, **filters))

    def test_reporting_live_native_and_approval_separation(self):
        batch = self.approved()
        before = self.report()
        self.assertEqual(before['quantities']['outstanding'], 200)
        self.assertEqual(before['quantities']['reserved'], 0)
        self.assertEqual(before['quantities']['pending'], 200)
        self.assertEqual(before['quantities']['available'], 60)
        self.assertEqual(before['quantities']['shortage'], 140)
        self.assertTrue(before['history'][0]['unapplied_approval'])
        self.assertEqual(before['historical_groups'][0]['accuracy'], None)
        self.apply(batch)
        after = self.report()
        self.assertEqual(after['quantities']['reserved'], 60)
        self.assertEqual(after['quantities']['coverage'], 30)
        self.assertEqual(after['historical_groups'][0]['accuracy'], 100)
        self.warehouse.out_type_id.reservation_method = 'at_confirm'
        native_before = self.native()
        unavailable = self.report()
        self.assertTrue(unavailable['diagnostics'])
        self.assertIsNone(unavailable['quantities'])
        self.assertTrue(all(row['status_code'] == 'review' for row in unavailable['reconciliation']))
        self.assertEqual(native_before, self.native())

    def test_reporting_auditor_reads_cannot_simulate(self):
        self.proposal()
        data = self.report(self.auditor)
        self.assertFalse(data['can_simulate'])
        self.assertEqual(data['quantities']['outstanding'], 200)
        with self.assertRaises(AccessError):
            self.env['gt.allocation.engine'].with_user(self.auditor)._calculate(self.env.company, self.warehouse, self.product)

    def test_reporting_priority_identity_survives_rename(self):
        priority = self.env['gt.allocation.priority'].create(dict(name='Original priority label', code='REPORTIDENTITY', company_id=self.env.company.id))
        self.customer.allocation_priority_id = priority
        batch = self.proposal()
        priority.name = 'Renamed priority label'
        data = self.report(priority_id=priority.id)
        self.assertEqual(len(data['history']), 1)
        self.assertEqual(data['history'][0]['id'], batch.id)
        self.assertEqual(data['history'][0]['proposed'], sum(batch.line_ids.filtered(lambda l: l.commercial_partner_id == self.customer).mapped('proposed_qty')))

    def test_reporting_dated_release_deduplicates_scope_and_batch_events(self):
        batch = self.approved()
        self.apply(batch)
        wizard = self.wizard(batch, 'controlled_release')
        wizard.write(dict(entitlement_id=batch.entitlement_ids[0].id, quantity=10,
            reason='Reporting verifies a single dated release despite duplicate batch evidence.'))
        wizard.action_confirm()
        before = self.native()
        data = self.report()
        self.assertEqual(sum(group['released'] for group in data['released_groups']), 10)
        self.assertEqual(sum(row['applied'] for row in data['history']), 60)
        self.assertEqual(sum(row['released'] for row in data['reconciliation']), 10)
        self.assertEqual(self.native(), before)
        for queue in data['queues']:
            self.assertIn('responsible', queue)
            self.assertIn('age_hours', queue)
        self.assertFalse(self.report(date_from='2000-01-01', date_to='2000-01-31')['released_groups'])

    def test_reporting_customer_performance_projection_and_audit_presentation(self):
        batch = self.approved()
        self.apply(batch)
        model = self.env['gt.allocation.line.performance'].with_user(self.auditor)
        rows = model.search([('batch_id', '=', batch.id)])
        self.assertEqual(len(rows), len(batch.line_ids))
        self.assertEqual(sum(rows.mapped('applied')), 60)
        for field in ('proposed', 'reviewed', 'approved', 'applied', 'override_difference'):
            self.assertFalse(model._fields[field].aggregator)
        for role in (self.operator, self.manager, self.auditor):
            with self.assertRaises(AccessError):
                rows.with_user(role).write({'approved': 999})
        self.assertTrue(all(event.evidence_summary for event in batch.event_ids))
        with self.assertRaises(AccessError):
            batch.event_ids[0].write({'reason': 'tampering'})

    def test_reporting_excess_native_reservation_is_not_valid_coverage(self):
        batch = self.approved()
        self.apply(batch)
        move_line = batch.line_ids[0].stock_move_id.move_line_ids[0]
        # Deliberate coherent native corruption in the rollback-only test DB.
        # Public ORM mutation is separately rejected by the unchanged stock hooks.
        self.env.flush_all()
        self.env.cr.execute('UPDATE stock_move_line SET quantity=quantity+1 WHERE id=%s', [move_line.id])
        self.env.cr.execute('UPDATE stock_quant SET reserved_quantity=reserved_quantity+1 WHERE product_id=%s AND location_id=%s',
                            [self.product.id, self.warehouse.lot_stock_id.id])
        self.env.invalidate_all()
        before = self.native()
        data = self.report()
        self.assertTrue(data['diagnostics'])
        self.assertIsNone(data['quantities'])
        self.assertTrue(any(row['status_code'] in ('drift', 'review') for row in data['reconciliation']))
        self.assertEqual(self.native(), before)

    def test_reporting_actions_have_native_views_and_exact_move_domains(self):
        batch = self.approved()
        data = self.report()
        self.assertEqual(set(data['actions']['demand']['domain'][0][2]), set(batch.line_ids.stock_move_id.ids))
        self.assertEqual(set(data['actions']['pending']['domain'][0][2]), set(batch.line_ids.stock_move_id.ids))
        self.assertEqual(data['actions']['reserved']['domain'][0][2], [])
        self.assertEqual(data['actions']['protected']['domain'][0][2], [])
        actions = list(data['actions'].values())+[queue['action'] for queue in data['queues']]
        actions += [entry['action'] for row in data['customers'] for entry in row['actions']]
        for action in actions:
            self.assertEqual(action['views'], [(False,'list'),(False,'form')])
            self.assertEqual(action['context']['allowed_company_ids'], [self.env.company.id])
        self.apply(batch)
        current = self.report()
        self.assertEqual(set(current['actions']['reserved']['domain'][0][2]), set(batch.line_ids.stock_move_id.ids))

    def test_reporting_unauthorized_rpc_and_export(self):
        for method, args in [('dashboard', [{}]), ('filter_options', []), ('search_customers', ['Dealer']), ('export_csv', ['live', {}]), ('customer_report_action', [{}])]:
            with self.subTest(method=method), self.assertRaises(AccessError):
                getattr(self.env['gt.allocation.reporting'].with_user(self.stranger), method)(*args)

    def test_reporting_rejects_forged_filters(self):
        service = self.env['gt.allocation.reporting'].with_user(self.manager)
        for invalid in ([], '', False, 0):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                service.dashboard(invalid)
        for filters in [{'domain': []}, {'model': 'stock.quant'}, {'order': 'id'}, {'company_id': True}, {'warehouse_id': '1'},
                        {'product_id': -1}, {'customer_id': 999999999}, {'strategy': 'sql'}, {'state': 'invalid'},
                        {'strategy': []}, {'state': {}}, {'state': 0},
                        {'date_from': 'yesterday'}, {'date_from': '2024-01-01', 'date_to': '2026-01-01'},
                        {'date_from': '2026-12-05', 'date_to': '2026-12-01'}]:
            with self.subTest(filters=filters), self.assertRaises((AccessError, ValidationError)):
                service.dashboard(filters)

    def test_reporting_restricted_sources_never_partial_aggregate(self):
        batch = self.proposal()
        target = batch.source_quant_ids[0]
        restriction = self.env['ir.access'].create({'name': 'Reporting completeness restriction',
            'model_id': self.env['ir.model']._get_id('stock.quant'), 'operation': 'r', 'domain': repr([('id', '!=', target.id)])})
        with self.assertRaises(AccessError):
            self.report()
        with self.assertRaises(AccessError):
            self.env['gt.allocation.reporting'].with_user(self.manager).export_csv('customers', {'product_id': self.product.id})
        with self.assertRaises(AccessError):
            self.env['report.gt_shortage_allocation_rules.allocation_summary'].with_user(self.manager)._get_report_values(batch.ids)
        restriction.unlink()
        self.env['ir.access'].create({'name': 'Historical reporting product restriction',
            'model_id': self.env['ir.model']._get_id('product.product'), 'operation': 'r',
            'domain': repr([('id', '!=', self.product.id)])})
        service = self.env['gt.allocation.reporting'].with_user(self.manager)
        with self.assertRaises(AccessError):
            service._history(service._filters({}))
        self.assertFalse(self.env['gt.allocation.performance.report'].with_user(self.manager).search([('batch_id', '=', batch.id)]))

    def test_reporting_performance_view_read_only_and_unique(self):
        batch = self.approved()
        self.env.flush_all()
        report = self.env['gt.allocation.performance.report'].with_user(self.auditor).search([('batch_id', '=', batch.id)])
        self.assertEqual(len(report), 1)
        self.assertEqual(report.approved_by, self.manager)
        self.assertGreaterEqual(report.approval_hours, 0)
        for user in (self.operator, self.manager, self.auditor):
            projection = report.with_user(user)
            with self.assertRaises(AccessError):
                projection.write({'name': 'Forged report'})
            with self.assertRaises(AccessError):
                projection.create({'name': 'Forged report'})
            with self.assertRaises(AccessError):
                projection.unlink()
        self.assertEqual(batch.name, report.name)

    def test_reporting_company_filters_and_pdf_isolation(self):
        batch = self.proposal()
        other_company = self.make_company('Foreign report company')
        foreign_warehouse = self.make_warehouse(other_company, 'RPTF')
        for filters in [{'company_id': other_company.id}, {'warehouse_id': foreign_warehouse.id}]:
            with self.assertRaises(AccessError):
                self.env['gt.allocation.reporting'].with_user(self.manager).dashboard(filters)
        with self.assertRaises(AccessError):
            self.env['report.gt_shortage_allocation_rules.allocation_summary'].with_user(self.stranger)._get_report_values(batch.ids)
        self.manager.company_ids |= other_company
        switched = self.env['gt.allocation.reporting'].with_user(self.manager).with_context(
            allowed_company_ids=[self.env.company.id, other_company.id]).dashboard({'company_id': other_company.id})
        self.assertEqual(switched['actions']['demand']['context']['allowed_company_ids'], [other_company.id])
        self.assertFalse(switched['live'])

    def test_reporting_customer_filter_never_redefines_pool(self):
        self.proposal()
        data = self.report(customer_id=self.customer.id)
        self.assertEqual(data['quantities']['outstanding'], 200)
        self.assertEqual(len(data['customers']), 1)
        self.assertEqual(data['customers'][0]['outstanding'], 100)
        self.assertEqual(len(data['pending']), 1)
        state_filtered = self.report(state='closed')
        self.assertEqual(state_filtered['quantities']['outstanding'], 200)
        self.assertEqual(next(queue['count'] for queue in state_filtered['queues'] if queue['key'] == 'new'), 0)
        found = self.env['gt.allocation.reporting'].with_user(self.manager).search_customers('Reporting')
        self.assertIn(self.customer.id, [row['id'] for row in found])

    def test_reporting_commercial_contacts(self):
        child = self.make_customer('Child contact', parent_id=self.customer.id)
        self.make_sale(self.warehouse, child, self.product, 25)
        self.proposal()
        data = self.report(customer_id=child.id)
        self.assertEqual(len(data['customers']), 1)
        self.assertEqual(data['customers'][0]['customer_id'], self.customer.id)
        self.assertEqual(data['customers'][0]['outstanding'], 125)

    def test_reporting_no_mixed_product_quantity_totals(self):
        self.proposal()
        product = self.make_product('Second reporting product')
        product.uom_id = self.env.ref('uom.product_uom_kgm')
        category = self.env['product.category'].create({'name': 'Isolated reporting categories'})
        (self.product | product).categ_id = category
        policy = self.make_policy(self.warehouse, product, code='RPT2')
        policy.action_enable()
        data = self.env['gt.allocation.reporting'].with_user(self.manager).dashboard({'category_id': category.id})
        self.assertIsNone(data['quantities'])
        self.assertEqual(data['counts']['managed_products'], 2)

    def test_reporting_zero_denominator_and_empty(self):
        self.policy.action_enable()
        self.assertIsNone(self.report()['quantities']['coverage'])
        self.assertIsNone(ratio(0, 0))
        self.assertEqual(ratio(5, 10), 50)

    def test_reporting_history_does_not_become_current_demand(self):
        first = self.proposal()
        self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        data = self.report()
        self.assertEqual(len(data['history']), 2)
        self.assertEqual(data['quantities']['outstanding'], 200)
        self.assertEqual(len(data['pending']), 2)
        self.assertEqual(data['historical_groups'][0]['proposed'], 120)

    def test_reporting_backorder_and_historical_accuracy(self):
        batch = self.approved()
        self.apply(batch)
        move = batch.line_ids[0].stock_move_id.with_user(self.manager)
        self.deliver(move, 10)
        unassigned = self.report()
        self.assertFalse(any(row['status_code'] == 'drift' for row in unassigned['reconciliation']))
        # Native completion alone does not assign the new child. Reserve it
        # through the protected native assignment path before testing coverage.
        move.gt_allocation_hold_id.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))._action_assign()
        data = self.report()
        self.assertEqual(data['quantities']['outstanding'], 190)
        self.assertEqual(data['quantities']['reserved'], 50)
        self.assertEqual(data['historical_groups'][0]['applied'], 60)
        self.assertEqual(data['historical_groups'][0]['accuracy'], 100)
        self.assertEqual(sum(r['delivered'] for r in data['reconciliation']), 10)
        self.assertNotIn(move.id, [r['id'] for r in data['pending']])

    def test_reporting_date_bases(self):
        batch = self.approved()
        data = self.report(date_from='2000-01-01', date_to='2000-01-31')
        self.assertFalse(data['history'])
        self.assertEqual(data['quantities']['outstanding'], 200)

    def test_reporting_csv_unicode_and_formula_safety(self):
        self.proposal()
        self.customer.name = '=HYPERLINK("example")\n客户'
        result = self.env['gt.allocation.reporting'].with_user(self.manager).export_csv('customers', {'product_id': self.product.id})
        rows = list(csv.reader(io.StringIO(result['content'].lstrip('\ufeff'))))
        self.assertEqual(len(rows), 3)
        self.assertTrue(any(row[2].startswith("'=HYPERLINK") for row in rows[1:]))
        self.assertEqual(csv_cell(-10), -10)
        self.assertEqual(csv_cell('\n@SUM(1)'), "'\n@SUM(1)")
        self.assertIn('客户', result['content'])

    def test_reporting_csv_empty_and_size_boundaries(self):
        self.proposal()
        service = self.env['gt.allocation.reporting'].with_user(self.manager)
        empty_customer = self.make_customer('Authorized customer without demand')
        empty = service.export_csv('customers', {'product_id': self.product.id, 'customer_id': empty_customer.id})
        self.assertEqual(empty['rows'], 0)
        self.assertEqual(len(list(csv.reader(io.StringIO(empty['content'].lstrip('\ufeff'))))), 1)
        real_data = self.report()
        before = self.native()
        # Exercise the oversized download branch against real authorized rows,
        # lowering only the test cap rather than creating 5,001 stock moves.
        with patch.object(type(service), 'dashboard', return_value=real_data), patch.object(reporting_module, 'LIMIT', 1):
            with self.assertRaises(ValidationError):
                service.export_csv('customers', {'product_id': self.product.id})
        self.assertEqual(before, self.native())

    def test_reporting_nonmutation(self):
        batch = self.approved()
        self.apply(batch)
        before = self.native()
        evidence = (batch.state, batch.actual_reserved_quantity, batch.event_ids.ids,
                    batch.entitlement_ids.read(['applied_qty', 'consumed_qty', 'released_qty', 'cancelled_qty']))
        for role in (self.manager, self.operator, self.auditor):
            service = self.env['gt.allocation.reporting'].with_user(role)
            service.dashboard({'product_id': self.product.id})
            for dataset in ('live', 'customers', 'history', 'exceptions', 'reconciliation'):
                service.export_csv(dataset, {'product_id': self.product.id})
        self.assertEqual(before, self.native())
        self.assertEqual(evidence, (batch.state, batch.actual_reserved_quantity, batch.event_ids.ids,
                    batch.entitlement_ids.read(['applied_qty', 'consumed_qty', 'released_qty', 'cancelled_qty'])))

    def test_reporting_qweb_html_and_direct_access(self):
        batch = self.approved()
        reports = self.env['ir.actions.report'].with_user(self.manager)
        content, kind = reports._render_qweb_html('gt_shortage_allocation_rules.allocation_summary', batch.ids)
        self.assertIn(b'STOCK RESERVATION NOT YET EXECUTED', content)
        data = {'filters': {'product_id': self.product.id, 'customer_id': self.customer.id}}
        content, kind = reports._render_qweb_html('gt_shortage_allocation_rules.customer_statement', [], data=data)
        self.assertIn('Reporting 客户 A'.encode(), content)
        self.assertNotIn(b'Reporting B', content)
        with self.assertRaises(ValidationError):
            reports._render_qweb_html('gt_shortage_allocation_rules.customer_statement', [], data={})

    def test_reporting_mandatory_700_unit_scenario(self):
        customers = self.env['res.partner'].create([{'name': 'Dealer '+letter} for letter in 'ABCD'])
        self.stock_fixture(self.warehouse, self.product, 700)
        orders = self.env['sale.order']
        for partner, demand, reserved in zip(customers, [400, 300, 200, 100], [50, 20, 20, 10]):
            order = self.make_sale(self.warehouse, partner, self.product, demand)
            orders |= order
            self.delivery_moves(order)._update_reserved_quantity(reserved, self.warehouse.lot_stock_id, strict=False)
        self.policy.action_enable()
        data = self.report()
        self.assertEqual({key: data['quantities'][key] for key in ('outstanding', 'reserved', 'pending', 'available', 'shortage', 'coverage')},
                         dict(outstanding=1000, reserved=100, pending=900, available=600, shortage=300, coverage=10))
        batch = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        batch.action_submit()
        wizard = self.wizard(batch, 'override')
        amounts = dict(zip(customers.ids, [250, 180, 120, 50]))
        for line in wizard.line_ids:
            line.new_qty = amounts[line.line_id.commercial_partner_id.id]
        wizard.reason = 'Reviewed four-dealer mandatory reporting allocation.'
        wizard.action_confirm()
        self.wizard(batch, 'approve').action_confirm()
        self.apply(batch)
        data = self.report()
        self.assertEqual(data['quantities']['reserved'], 700)
        self.assertEqual(data['quantities']['pending'], 300)
        self.assertEqual(data['quantities']['coverage'], 70)
        self.assertEqual(data['historical_groups'][0]['accuracy'], 100)
        coverage = {row['customer_id']: row['coverage'] for row in data['customers']}
        for customer, expected in zip(customers, [75, 200/300*100, 70, 60]):
            self.assertAlmostEqual(coverage[customer.id], expected)
        self.assertEqual(sum(row['reserved'] for row in data['reconciliation']), 600)
        self.assertEqual(sum(row['protected'] for row in data['customers']), 100)
        self.assertEqual(sum(self.delivery_moves(orders).mapped('quantity')), 700)

    def test_reporting_500_move_performance(self):
        customers = self.env['res.partner'].create([{'name': 'Reporting Scale %s' % i} for i in range(100)])
        category = self.env['product.category'].create({'name': 'Representative reporting scope'})
        self.product.categ_id = category
        priorities = self.env['gt.allocation.priority'].search([('company_id', '=', self.env.company.id)], order='sequence', limit=4)
        for index, partner in enumerate(customers):
            self.assign_priority(partner, priorities[index % len(priorities)])
        for partner, percent in zip(customers[:4], [50, 30, 15, 5]):
            self.make_quota(self.policy, partner, percent)
        orders = self.env['sale.order'].create([{'partner_id': partner.id, 'warehouse_id': self.warehouse.id,
            'order_line': [(0, 0, {'product_id': self.product.id, 'product_uom_qty': 10}) for _ in range(2+j)]}
            for partner in customers for j in range(2)])
        orders.action_confirm()
        moves = self.delivery_moves(orders)
        self.assertEqual(len(moves), 500)
        self.stock_fixture(self.warehouse, self.product, 2000)
        moves[:20]._action_assign(force_qty=5)
        self.policy.action_enable()
        self.analyze_bulk_fixture()
        self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        secondary = self.make_warehouse(self.env.company, 'RPS2')
        secondary.out_type_id.reservation_method = 'manual'
        bulk = self.make_product('Representative kilograms')
        bulk.write({'uom_id': self.env.ref('uom.product_uom_kgm').id, 'categ_id': category.id})
        secondary_policy = self.make_policy(secondary, bulk, code='RPS2', strategy='proportional')
        self.stock_fixture(secondary, bulk, 60)
        secondary_orders = self.make_sale(secondary, customers[0], bulk, 100) | self.make_sale(secondary, customers[1], bulk, 100)
        secondary_policy.action_enable()
        def cycle():
            allocation = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, secondary, bulk)
            allocation.action_submit()
            self.wizard(allocation, 'approve').action_confirm()
            self.apply(allocation)
            return allocation
        applied = cycle()
        move = applied.line_ids[0].stock_move_id
        self.deliver(move, 10)
        move.gt_allocation_hold_id.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))._action_assign()
        self.stock_fixture(secondary, bulk, 10)
        second_cycle = cycle()
        # Exact coherent native deficit fixture, then actual controlled detection.
        native_line = second_cycle.line_ids.stock_move_id.move_line_ids.filtered(lambda line: line.quantity >= 1)[:1]
        self.env.flush_all()
        self.env.cr.execute('UPDATE stock_move_line SET quantity=quantity-1, quantity_product_uom=quantity_product_uom-1 WHERE id=%s', [native_line.id])
        self.env.cr.execute('UPDATE stock_move SET quantity=quantity-1 WHERE id=%s', [native_line.move_id.id])
        self.env.cr.execute('UPDATE stock_quant SET reserved_quantity=reserved_quantity-1 WHERE product_id=%s AND location_id=%s', [bulk.id, native_line.location_id.id])
        self.env.invalidate_all()
        second_cycle.action_reconcile()
        self.assertTrue(second_cycle.entitlement_ids.hold_id.filtered(lambda hold: hold.attention))
        # Independent product proposals provide simulated/submitted/unapplied
        # approval states without reserving the main benchmark stock repeatedly.
        submitted = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        submitted.action_submit()
        approved = self.env['gt.allocation.batch'].with_user(self.manager)._save_simulation(self.env.company, self.warehouse, self.product)
        self.analyze_bulk_fixture()
        approved.action_submit()
        self.wizard(approved, 'approve').action_confirm()
        self.analyze_bulk_fixture()
        metrics = dict(planner_statistics='ANALYZE after uncommitted bulk fixture setup; outside measurement timers', customers=100, orders=202, moves=len(moves | applied.entitlement_ids.hold_id.move_ids),
            protected_moves=20, warehouses=2, products=2, uoms=['units', 'kilograms'], applied_cycles=2, backorders=1, drift_cases=1)
        service = self.env['gt.allocation.reporting'].with_user(self.manager)
        all_values = service._filters({'category_id': category.id})
        customer_values = service._filters({'product_id': self.product.id, 'customer_id': customers[0].id})
        for name, operation in [('dashboard_initial', lambda: service.dashboard({'category_id': category.id})),
                                ('dashboard_refresh', lambda: service.dashboard({'category_id': category.id})),
                                ('customer_filter', lambda: service.dashboard({'product_id': self.product.id, 'customer_id': customers[0].id})),
                                ('shortage_report_query', lambda: service._live(all_values)),
                                ('customer_report_query', lambda: service._live(customer_values)),
                                ('historical_report_query', lambda: service._history(all_values)),
                                ('reconciliation_report_query', lambda: service._reconciliation(service._complete('gt.allocation.batch', service._domain(all_values)), all_values)),
                                ('csv', lambda: service.export_csv('customers', {'product_id': self.product.id}))]:
            self.env.flush_all()
            queries = sql_db.sql_counter
            start = time.perf_counter()
            operation()
            metrics[name] = dict(seconds=time.perf_counter()-start, queries=sql_db.sql_counter-queries)
        import logging
        logging.getLogger(__name__).info('PHASE5_PERFORMANCE %s', json.dumps(metrics))
