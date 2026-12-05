# Copyright 2026 Golok Technology
from odoo.tests.common import TransactionCase, new_test_user


class AllocationCase(TransactionCase):
    """Reusable fixtures. No commits, external databases or production data."""

    def analyze_bulk_fixture(self):
        """Autovacuum cannot observe an uncommitted rollback-only bulk fixture.

        Refresh planner statistics outside benchmark timers, as a maintained
        distributor database would have. This changes neither data nor access.
        """
        from psycopg2 import sql
        self.env.flush_all()
        self.env.cr.execute("""SELECT tablename FROM pg_tables WHERE schemaname='public'
            AND (tablename LIKE 'gt_allocation_%%' OR tablename LIKE 'stock_%%'
                 OR tablename LIKE 'sale_%%' OR tablename IN
                 ('res_partner','product_product','product_template','uom_uom'))""")
        tables=[sql.Identifier(row[0]) for row in self.env.cr.fetchall()]
        self.env.cr.execute(sql.SQL('ANALYZE {}').format(sql.SQL(', ').join(tables)))

    def setUp(self):
        super().setUp()
        # Earlier-phase calculation/approval fixtures represent existing native
        # stock before operational enrollment. Keep that dataset construction
        # explicit and test-only; manager approval enrolls its actual baseline.
        # Operational tests exercise policy-enable enrollment without this setup.
        if type(self).__name__ in ('TestEngine', 'TestWorkflow', 'TestStockExecution'):
            policy = getattr(self, 'policy', None)
            if getattr(policy, '_name', None) == 'gt.allocation.policy':
                scopes = self.env['gt.allocation.scope'].sudo().search([
                    ('company_id', '=', policy.company_id.id), ('product_id', '=', policy.product_id.id),
                    ('warehouse_id', '=', policy.warehouse_id.id)])
                for scope in scopes:
                    if not scope.hold_ids:
                        scope._set({'state': 'retired'})

    @classmethod
    def make_company(cls, name):
        return cls.env['res.company'].create({'name': name})

    @classmethod
    def make_user(cls, login, role='user', **values):
        return new_test_user(cls.env, login=login, groups=f'gt_shortage_allocation_rules.group_{role}', **values)

    @classmethod
    def make_warehouse(cls, company, code):
        return cls.env['stock.warehouse'].create({'name': code, 'code': code, 'company_id': company.id})

    @classmethod
    def make_product(cls, name='Test inventory'):
        return cls.env['product.product'].create({'name': name, 'is_storable': True, 'tracking': False})

    @classmethod
    def make_customer(cls, name='Test customer', **values):
        return cls.env['res.partner'].create(dict({'name': name}, **values))

    @classmethod
    def make_policy(cls, warehouse, product, **values):
        return cls.env['gt.allocation.policy'].create(dict({'name': 'Test', 'code': 'TEST', 'company_id': warehouse.company_id.id, 'warehouse_id': warehouse.id, 'product_id': product.id}, **values))

    @classmethod
    def make_priority(cls, company, code='TEST'):
        return cls.env['gt.allocation.priority'].create({'name': code, 'code': code, 'company_id': company.id})

    @classmethod
    def assign_priority(cls, customer, priority):
        customer.with_company(priority.company_id).allocation_priority_id = priority

    @classmethod
    def make_quota(cls, policy, customer, percentage):
        return cls.env['gt.allocation.quota'].create({'policy_id': policy.id, 'partner_id': customer.id, 'percentage': percentage})

    @classmethod
    def make_sale(cls, warehouse, customer, product, quantity=10):
        order = cls.env['sale.order'].with_company(warehouse.company_id).create({'partner_id': customer.id, 'warehouse_id': warehouse.id, 'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': quantity})]})
        order.action_confirm()
        return order

    @classmethod
    def delivery_moves(cls, order):
        return order.order_line.move_ids.filtered(lambda m: m.location_dest_id.usage == 'customer')

    @classmethod
    def stock_fixture(cls, warehouse, product, quantity):
        return cls.env['stock.quant']._update_available_quantity(product, warehouse.lot_stock_id, quantity)

    @classmethod
    def make_batch(cls, policy):
        return cls.env['gt.allocation.batch'].create({'company_id': policy.company_id.id, 'policy_id': policy.id})
