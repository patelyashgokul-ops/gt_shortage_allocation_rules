# Copyright 2026 Golok Technology
from odoo.tests.common import TransactionCase, new_test_user, tagged
from odoo.exceptions import AccessError, ValidationError
from psycopg2 import IntegrityError
from .common import AllocationCase
from odoo.addons.gt_shortage_allocation_rules.models.planning import Line


@tagged('post_install', '-at_install')
class TestFoundation(AllocationCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Fixture administrator explicitly holds the allocation manager role.
        cls.env.user.write({'group_ids': [(4, cls.env.ref('gt_shortage_allocation_rules.group_manager').id)]})
        cls.product = cls.env['product.product'].create({'name': 'Allocation Test Product', 'is_storable': True, 'tracking': False})
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        cls.warehouse.out_type_id.reservation_method = 'manual'
        cls.customer = cls.env['res.partner'].create({'name': 'Allocation Test Customer'})
        cls.manager = new_test_user(cls.env, login='allocation_manager', groups='gt_shortage_allocation_rules.group_manager')
        cls.auditor = new_test_user(cls.env, login='allocation_auditor', groups='gt_shortage_allocation_rules.group_auditor')

    def policy(self, **values):
        return self.env['gt.allocation.policy'].create(dict({'name': 'Test Policy', 'code': 'TEST', 'warehouse_id': self.warehouse.id, 'product_id': self.product.id}, **values))

    def test_policy_dates(self):
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.policy(effective_start='2026-12-02', effective_end='2026-12-01')

    def test_tracking(self):
        self.product.tracking = 'lot'
        with self.assertRaises(ValidationError), self.cr.savepoint(): self.policy()

    def test_quota_total(self):
        policy = self.policy()
        quota = self.env['gt.allocation.quota']
        quota.create({'policy_id': policy.id, 'partner_id': self.customer.id, 'percentage': 60})
        other = self.env['res.partner'].create({'name': 'Other Customer'})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            quota.create({'policy_id': policy.id, 'partner_id': other.id, 'percentage': 41})

    def test_batch_protection(self):
        policy = self.policy()
        batch = self.env['gt.allocation.batch'].create({'policy_id': policy.id})
        with self.assertRaises(AccessError): batch.write({'state': 'approved'})
        with self.assertRaises(AccessError): batch.write({'actual_reserved_quantity': 5})
        with self.assertRaises(AccessError): self.env['gt.allocation.batch'].create({'policy_id': policy.id, 'approved_by': self.env.uid})

    def test_event_protection(self):
        with self.assertRaises(AccessError): self.env['gt.allocation.event'].create({})

    def test_auditor(self):
        with self.assertRaises(AccessError): self.env['gt.allocation.policy'].with_user(self.auditor).create({'name': 'Forbidden'})

    def test_enabled_revision(self):
        policy = self.policy().with_user(self.manager)
        policy.action_enable()
        with self.assertRaises(AccessError): policy.write({'strategy': 'quota'})
        policy.action_retire()
        action = policy.action_new_revision()
        self.assertEqual(self.env['gt.allocation.policy'].browse(action['res_id']).revision, 2)

    def test_overlap(self):
        self.policy().with_user(self.manager).action_enable()
        other = self.policy(code='OTHER')
        with self.assertRaises(ValidationError), self.cr.savepoint(): other.with_user(self.manager).action_enable()

    def test_priority(self):
        model = self.env['gt.allocation.priority']
        rec = model.create({'name': 'Test', 'code': 'TEST'})
        with self.assertRaises(ValidationError), self.cr.savepoint(): rec.sequence = -1
        with self.assertRaises(AccessError): rec.unlink()

    def test_child_quota(self):
        child = self.env['res.partner'].create({'name': 'Child', 'parent_id': self.customer.id})
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.env['gt.allocation.quota'].create({'policy_id': self.policy().id, 'partner_id': child.id, 'percentage': 10})

    def test_invalid_percentages(self):
        policy = self.policy()
        for value in [0, -1, 101, float('inf'), float('nan'), 1.123]:
            with self.assertRaises(ValidationError), self.cr.savepoint():
                self.env['gt.allocation.quota'].create({'policy_id': policy.id, 'partner_id': self.customer.id, 'percentage': value})

    def test_cross_company_batch(self):
        company = self.env['res.company'].create({'name': 'Allocation Company B'})
        with self.assertRaises(AccessError):
            self.env['gt.allocation.batch'].with_user(self.manager).create({'company_id': company.id, 'policy_id': self.policy().id})

    def test_no_line_forgery(self):
        with self.assertRaises(AccessError): self.env['gt.allocation.line'].create({'actual_reserved_qty': 100})

    def test_stock_smoke(self):
        move = self.env['stock.move'].create({'product_id': self.product.id, 'product_uom_qty': 2, 'uom_id': self.product.uom_id.id, 'location_id': self.warehouse.lot_stock_id.id, 'location_dest_id': self.env.ref('stock.stock_location_customers').id})
        self.env['stock.quant']._update_available_quantity(self.product, self.warehouse.lot_stock_id, 5)
        move._action_confirm()
        move._action_assign()
        self.assertEqual(move.quantity, 2)
        move._do_unreserve()
        self.assertEqual(move.quantity, 0)

    def test_duplicate_priority(self):
        self.make_priority(self.env.company)
        with self.assertRaises(IntegrityError), self.cr.savepoint(): self.make_priority(self.env.company)

    def test_duplicate_quota(self):
        policy = self.policy()
        self.make_quota(policy, self.customer, 10)
        with self.assertRaises(IntegrityError), self.cr.savepoint(): self.make_quota(policy, self.customer, 20)

    def test_warehouse_company(self):
        company = self.make_company('Warehouse Owner')
        with self.assertRaises(ValidationError), self.cr.savepoint(): self.policy(company_id=company.id)

    def test_batch_sequence(self):
        policy = self.policy()
        a, b = self.make_batch(policy), self.make_batch(policy)
        self.assertNotEqual(a.name, b.name)
        self.assertNotEqual(a.name, 'New')

    def test_user_batch_permissions(self):
        user = self.make_user('allocation_planner')
        batch = self.env['gt.allocation.batch'].with_user(user).create({'policy_id': self.policy().id})
        self.assertEqual(batch.requested_by, user)
        with self.assertRaises(AccessError): batch.write({'approved_by': user.id})
        with self.assertRaises(AccessError): batch.write({'applied_by': user.id})
        with self.assertRaises(AccessError): batch.policy_id.with_user(user).action_enable()

    def test_child_priority(self):
        priority = self.make_priority(self.env.company)
        self.assign_priority(self.customer, priority)
        child = self.make_customer('Child', parent_id=self.customer.id)
        self.assertEqual(child._allocation_priority(), priority)
        with self.assertRaises(ValidationError), self.cr.savepoint(): child.allocation_priority_id = priority

    def test_cross_company_priority(self):
        company = self.make_company('Priority Owner B')
        priority = self.make_priority(company)
        with self.assertRaises(ValidationError), self.cr.savepoint(): self.customer.allocation_priority_id = priority

    def test_company_read_isolation(self):
        company = self.make_company('Secret Company')
        priority = self.make_priority(company)
        with self.assertRaises(AccessError): priority.with_user(self.manager).read(['name'])
        self.assertFalse(self.env['gt.allocation.priority'].with_user(self.manager).search([('id', '=', priority.id)]))

    def test_event_write_unlink(self):
        policy = self.policy()
        batch = self.make_batch(policy)
        event = self.env['gt.allocation.event']._record_event(batch, 'submission', 'draft', 'submitted')
        self.assertEqual(event.actor_id, self.env.user)
        with self.assertRaises(AccessError): event.write({'reason': 'Tampered'})
        with self.assertRaises(AccessError): event.unlink()

    def test_context_cannot_authorize(self):
        batch = self.make_batch(self.policy())
        with self.assertRaises(AccessError): batch.with_context(allocation_internal=True, sudo=True).write({'state': 'applied'})
        with self.assertRaises(AccessError): self.env['gt.allocation.event'].with_user(self.manager).with_context(allocation_internal=True).create({'actor_id': self.manager.id})

    def test_priority_company_values(self):
        company = self.make_company('Priority Context B')
        a, b = self.make_priority(self.env.company), self.make_priority(company)
        self.assign_priority(self.customer, a)
        self.assign_priority(self.customer, b)
        self.assertEqual(self.customer.with_company(self.env.company)._allocation_priority(), a)
        self.assertEqual(self.customer.with_company(company)._allocation_priority(), b)

    def test_import_cannot_approve(self):
        batch = self.make_batch(self.policy())
        result = self.env['gt.allocation.batch'].with_user(self.manager).load(['.id', 'state'], [[str(batch.id), 'approved']])
        self.assertTrue(result['messages'])
        self.assertEqual(batch.state, 'draft')

    def test_auditor_mutations(self):
        policy = self.policy()
        with self.assertRaises(AccessError): policy.with_user(self.auditor).write({'name': 'Changed'})
        with self.assertRaises(AccessError): policy.with_user(self.auditor).unlink()
        with self.assertRaises(AccessError): self.env['gt.allocation.batch'].with_user(self.auditor).create({'policy_id': policy.id})

    def test_manual_configuration_required(self):
        policy = self.policy()
        self.warehouse.out_type_id.reservation_method = 'at_confirm'
        with self.assertRaises(ValidationError), self.cr.savepoint(): policy.with_user(self.manager).action_enable()

    def test_quota_history(self):
        policy = self.policy()
        quota = self.make_quota(policy, self.customer, 20)
        policy.with_user(self.manager).action_enable()
        with self.assertRaises(AccessError): quota.write({'percentage': 30})
        with self.assertRaises(AccessError): quota.unlink()

    def test_no_phase_one_reservation(self):
        self.stock_fixture(self.warehouse, self.product, 5)
        before = self.env['stock.quant'].search([('product_id', '=', self.product.id)]).mapped('reserved_quantity')
        self.make_batch(self.policy())
        after = self.env['stock.quant'].search([('product_id', '=', self.product.id)]).mapped('reserved_quantity')
        self.assertEqual(before, after)

    def test_snapshot_constraints(self):
        policy = self.policy()
        batch = self.make_batch(policy)
        order = self.make_sale(self.warehouse, self.customer, self.product)
        move = self.delivery_moves(order)[:1]
        vals = {'batch_id': batch.id, 'stock_move_id': move.id, 'sale_order_id': order.id, 'sale_order_line_id': move.sale_line_id.id, 'picking_id': move.picking_id.id, 'commercial_partner_id': self.customer.id, 'product_id': self.product.id, 'product_uom_id': self.product.uom_id.id, 'outstanding_demand_snapshot': 10, 'eligible_unmet_demand_snapshot': 10}
        # Test-only parent call exercises constraints without exposing a service bypass.
        line = super(Line, self.env['gt.allocation.line']).create(vals)
        with self.assertRaises(IntegrityError), self.cr.savepoint(): super(Line, self.env['gt.allocation.line']).create(vals)
        with self.assertRaises(ValidationError), self.cr.savepoint(): super(Line, line).write({'proposed_qty': -1})
        with self.assertRaises(ValidationError), self.cr.savepoint(): super(Line, line).write({'sale_order_id': False})
        for value in [float('nan'), float('inf')]:
            with self.assertRaises(ValidationError), self.cr.savepoint(): super(Line, line).write({'remaining_qty': value})
        with self.assertRaises(ValidationError), self.cr.savepoint(): super(Line, line).write({'proposed_qty': 11})
        with self.assertRaises(ValidationError), self.cr.savepoint(): super(Line, line).write({'proposed_qty': 1})
        move.restrict_partner_id = self.customer
        with self.assertRaises(ValidationError), self.cr.savepoint(): super(Line, line).write({'proposed_qty': 0})
