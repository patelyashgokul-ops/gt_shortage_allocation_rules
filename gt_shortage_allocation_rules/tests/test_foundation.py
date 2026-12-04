# Copyright 2026 Golok Technology
from odoo.tests.common import TransactionCase, new_test_user, tagged
from odoo.exceptions import AccessError, ValidationError


@tagged('post_install', '-at_install')
class TestFoundation(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.product = cls.env['product.product'].create({'name': 'Allocation Test Product', 'is_storable': True, 'tracking': 'none'})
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
