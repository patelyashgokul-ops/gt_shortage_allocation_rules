# Copyright 2026 Golok Technology
import json
import logging
import time
from odoo.tests.common import tagged
from odoo.exceptions import AccessError, ValidationError
from .common import AllocationCase

_logger = logging.getLogger(__name__)


@tagged('post_install', '-at_install')
class TestEngine(AllocationCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.user.group_ids |= cls.env.ref('gt_shortage_allocation_rules.group_manager')
        cls.warehouse = cls.env['stock.warehouse'].search([('company_id','=',cls.env.company.id)], limit=1)
        cls.warehouse.out_type_id.reservation_method = 'manual'
        cls.product = cls.make_product('Phase 2 engine')
        cls.customer = cls.make_customer()
        cls.policy = cls.make_policy(cls.warehouse, cls.product)
        cls.policy.action_enable()
        cls.engine = cls.env['gt.allocation.engine']

    def collect(self):
        return self.engine._calculate(self.env.company, self.warehouse, self.product)

    def sale(self, qty=100, customer=None):
        return self.make_sale(self.warehouse, customer or self.customer, self.product, qty)

    def save(self):
        return self.env['gt.allocation.batch']._save_simulation(self.env.company, self.warehouse, self.product)

    def test_policy_resolution(self):
        self.assertEqual(self.collect()['policy'], self.policy)
        self.policy.action_retire()
        with self.assertRaises(ValidationError): self.collect()

    def test_draft_and_future_policy(self):
        self.policy.action_retire()
        draft = self.make_policy(self.warehouse, self.product, code='FUTURE', effective_start='2099-01-01')
        with self.assertRaises(ValidationError): self.collect()
        draft.action_enable()
        with self.assertRaises(ValidationError): self.collect()

    def test_warehouse_configuration(self):
        self.warehouse.out_type_id.reservation_method = 'at_confirm'
        with self.assertRaises(ValidationError): self.collect()

    def test_archived_product(self):
        self.product.active = False
        with self.assertRaises(ValidationError): self.collect()

    def test_physical_negative_and_locations(self):
        child = self.env['stock.location'].create({'name':'Bin','location_id':self.warehouse.lot_stock_id.id,'company_id':self.env.company.id})
        self.stock_fixture(self.warehouse, self.product, -5)
        self.env['stock.quant']._update_available_quantity(self.product, child, 10)
        result = self.collect()
        self.assertEqual(result['physical'], 5)
        self.assertEqual(result['pool'], 5)

    def test_zero_negative_stock(self):
        self.sale()
        self.stock_fixture(self.warehouse, self.product, -5)
        self.assertEqual(self.collect()['allocated'], 0)

    def test_incoming_forecast(self):
        self.env['stock.move'].create({'product_id':self.product.id,'product_uom_qty':999,'uom_id':self.product.uom_id.id,
            'location_id':self.env.ref('stock.stock_location_suppliers').id,'location_dest_id':self.warehouse.lot_stock_id.id})._action_confirm()
        self.assertEqual(self.collect()['pool'], 0)

    def test_consignment(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.warehouse.lot_stock_id, 50, owner_id=self.customer)
        result = self.collect()
        self.assertEqual(result['pool'], 0)
        self.assertEqual(result['excluded_physical'], 50)

    def test_partial_and_unrelated_reservations(self):
        self.stock_fixture(self.warehouse, self.product, 60)
        order = self.sale()
        move = self.delivery_moves(order)
        move._action_assign(force_qty=20)
        other = self.env['stock.move'].create({'product_id':self.product.id,'product_uom_qty':10,'uom_id':self.product.uom_id.id,
            'location_id':self.warehouse.lot_stock_id.id,'location_dest_id':self.env.ref('stock.stock_location_customers').id})
        other._action_confirm(); other._action_assign()
        result = self.collect()
        self.assertEqual((result['physical'],result['protected'],result['pool']), (60,30,30))
        self.assertEqual((result['outstanding'],result['reserved'],result['unmet'],result['allocated']), (100,20,80,30))

    def test_fully_reserved(self):
        self.stock_fixture(self.warehouse,self.product,100)
        self.delivery_moves(self.sale())._action_assign()
        result = self.collect()
        self.assertEqual((result['unmet'],result['pool'],result['allocated']), (0,0,0))

    def test_cancelled_and_done(self):
        order = self.sale()
        order.action_cancel()
        self.assertEqual(self.collect()['unmet'], 0)

    def test_partial_delivery_backorder(self):
        self.stock_fixture(self.warehouse,self.product,40)
        move = self.delivery_moves(self.sale())
        move._action_assign()
        move.picked = True
        move._action_done()
        result = self.collect()
        self.assertEqual(result['outstanding'],60)
        self.assertEqual(len(result['rows']),1)

    def test_picked_and_mto_excluded(self):
        move = self.delivery_moves(self.sale())
        move.procure_method = 'make_to_order'
        result = self.collect()
        self.assertEqual(result['allocated'],0)
        self.assertEqual(len(result['exclusions']),1)

    def test_commercial_aggregation(self):
        child = self.make_customer('Delivery contact',parent_id=self.customer.id)
        self.sale(100); self.sale(100,child)
        result = self.collect()
        self.assertEqual(len(result['customers']),1)
        self.assertEqual(result['unmet'],200)

    def test_native_read_only_and_snapshot(self):
        self.stock_fixture(self.warehouse,self.product,60)
        move = self.delivery_moves(self.sale())
        move._action_assign(force_qty=20)
        def state():
            return (self.env['stock.quant'].search([('product_id','=',self.product.id)]).read(['quantity','reserved_quantity','owner_id']),
                    move.read(['product_uom_qty','quantity','state','picked','procure_method']),
                    move.move_line_ids.read(['quantity','quantity_product_uom','owner_id','location_id']),
                    move.sale_line_id.read(['product_uom_qty']),move.picking_id.state)
        before = state()
        batch = self.save()
        self.assertEqual(before,state())
        self.assertEqual(batch.state,'simulated')
        self.assertEqual(batch.proposed_allocation_quantity,40)
        self.assertTrue(batch.line_ids.allocation_reason)
        self.assertEqual(batch.approved_allocation_quantity,0)
        self.assertTrue(self.engine._is_current(batch))
        old = batch.source_snapshot
        move.product_uom_qty = 110
        self.assertFalse(self.engine._is_current(batch))
        self.assertEqual(old,batch.source_snapshot)
        with self.assertRaises(AccessError): batch.write({'state':'approved'})
        with self.assertRaises(AccessError): batch.line_ids.write({'proposed_qty':99})

    def test_no_shortage_save(self):
        with self.assertRaises(ValidationError): self.save()
        self.sale(10); self.stock_fixture(self.warehouse,self.product,20)
        with self.assertRaises(ValidationError): self.save()

    def test_fingerprint_changes(self):
        move = self.delivery_moves(self.sale())
        old = self.collect()['fingerprint']
        self.customer.comment = 'irrelevant note'
        self.assertEqual(old,self.collect()['fingerprint'])
        for action in (lambda: self.stock_fixture(self.warehouse,self.product,50),
                       lambda: move._action_assign(force_qty=10),
                       lambda: move.write({'product_uom_qty':120}),
                       lambda: move.picking_id.write({'scheduled_date':'2026-12-20 00:00:00'}),
                       lambda: self.assign_priority(self.customer,self.make_priority(self.env.company,'CUSTOM')),
                       lambda: move._action_cancel()):
            action()
            new = self.collect()['fingerprint']
            self.assertNotEqual(old,new)
            old = new

    def test_auditor_and_unauthorized(self):
        for role in ('auditor','user'):
            user = self.make_user('engine_'+role,role=role)
            if role == 'auditor':
                with self.assertRaises(AccessError): self.engine.with_user(user)._calculate(self.env.company,self.warehouse,self.product)
                with self.assertRaises(AccessError): self.env['gt.allocation.generate.wizard'].with_user(user).create({})
            else:
                # Allocation role does not grant native inventory/sales access.
                with self.assertRaises(AccessError): self.engine.with_user(user)._calculate(self.env.company,self.warehouse,self.product)

    def test_multicompany(self):
        company = self.make_company('Engine Company B')
        wh = self.env['stock.warehouse'].search([('company_id','=',company.id)],limit=1)
        wh.out_type_id.reservation_method = 'manual'
        policy = self.make_policy(wh,self.product,code='COMPANY_B')
        policy.action_enable()
        self.stock_fixture(wh,self.product,1000)
        self.stock_fixture(self.warehouse,self.product,7)
        self.assertEqual(self.collect()['pool'],7)
        self.assertEqual(self.engine.with_company(company)._calculate(company,wh,self.product)['pool'],1000)
        with self.assertRaises(ValidationError): self.engine._calculate(self.env.company,wh,self.product)

    def test_wizard_recomputes_forged_preview(self):
        self.sale(100); self.stock_fixture(self.warehouse,self.product,30)
        wizard = self.env['gt.allocation.generate.wizard'].create({'company_id':self.env.company.id,'warehouse_id':self.warehouse.id,'product_id':self.product.id})
        wizard.action_analyze()
        self.assertEqual(wizard.allocated,30)
        wizard.write({'eligible_pool':999,'allocated':999})
        batch = self.env['gt.allocation.batch'].browse(wizard.action_save()['res_id'])
        self.assertEqual(batch.proposed_allocation_quantity,30)

    def test_distributor_performance(self):
        customers = self.env['res.partner'].create([{'name':f'Scale {i}'} for i in range(100)])
        orders = self.env['sale.order'].create([{'partner_id':p.id,'warehouse_id':self.warehouse.id,
            'order_line':[(0,0,{'product_id':self.product.id,'product_uom_qty':10}) for _ in range(2+j)]}
            for p in customers for j in range(2)])
        orders.action_confirm()
        moves = self.delivery_moves(orders)
        self.assertEqual(len(moves),500)
        child = self.env['stock.location'].create({'name':'Scale bin','location_id':self.warehouse.lot_stock_id.id,'company_id':self.env.company.id})
        self.stock_fixture(self.warehouse,self.product,1000)
        self.env['stock.quant']._update_available_quantity(self.product,child,1000)
        moves[:20]._action_assign(force_qty=5)
        self.env.flush_all()
        queries = self.cr.sql_log_count
        start = time.perf_counter()
        result = self.collect()
        calculation = time.perf_counter()-start
        calculation_queries = self.cr.sql_log_count-queries
        queries = self.cr.sql_log_count
        start = time.perf_counter()
        batch = self.save()
        persistence = time.perf_counter()-start
        persistence_queries = self.cr.sql_log_count-queries
        self.assertEqual(len(batch.line_ids),500)
        self.assertEqual(len(result['customers']),100)
        _logger.info('PHASE2_PERFORMANCE %s',json.dumps(dict(customers=100,orders=200,moves=500,locations=2,
            partially_reserved_moves=20, calculation_seconds=calculation,calculation_queries=calculation_queries,
            save_including_recalculation_seconds=persistence,save_queries=persistence_queries)))
