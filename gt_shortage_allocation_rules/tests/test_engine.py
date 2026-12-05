# Copyright 2026 Golok Technology
import json
import logging
import time
from decimal import Decimal
from odoo import sql_db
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
        self.warehouse.out_type_id.reservation_method = 'manual'
        self.warehouse.delivery_steps = 'pick_ship'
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
        restricted_move = self.delivery_moves(self.sale())
        restricted_move.location_id = child
        result = self.collect()
        self.assertEqual(result['unmet'],0)
        self.assertEqual(result['exclusions'][0]['code'],'unsupported_source_restriction')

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
        self.stock_fixture(self.warehouse,self.product,65)
        move = self.delivery_moves(self.sale())
        move._action_assign(force_qty=20)
        unrelated = self.env['stock.move'].create({'product_id':self.product.id,'product_uom_qty':5,'uom_id':self.product.uom_id.id,
            'location_id':self.warehouse.lot_stock_id.id,'location_dest_id':self.env.ref('stock.stock_location_customers').id})
        unrelated._action_confirm(); unrelated._action_assign()
        def state():
            scope = self.env['stock.move'].search([('product_id','=',self.product.id)])
            return (self.env['stock.quant'].search([('product_id','=',self.product.id)]).read(['quantity','reserved_quantity','owner_id']),
                    scope.read(['product_uom_qty','quantity','state','picked','procure_method','reference_ids']),
                    scope.move_line_ids.read(['quantity','quantity_product_uom','owner_id','location_id']),
                    move.sale_line_id.read(['product_uom_qty']),move.picking_id.state,self.env['stock.reference'].search([]).ids)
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

    def test_restricted_visibility_and_snapshot_reads(self):
        self.stock_fixture(self.warehouse,self.product,10)
        order = self.sale()
        batch = self.save()
        operator = self.make_user('full_scope_planner')
        operator.group_ids |= self.env.ref('stock.group_stock_manager') | self.env.ref('sales_team.group_sale_manager')
        self.engine.with_user(operator)._calculate(self.env.company,self.warehouse,self.product)
        batch.with_user(operator).read(['source_snapshot'])
        targets = [('sale.order',order.id), ('stock.move',self.delivery_moves(order).id),
                   ('stock.quant',self.env['stock.quant'].search([('product_id','=',self.product.id)]).id)]
        for model, record_id in targets:
            restriction = self.env['ir.access'].create({'name':'Scope restriction','model_id':self.env['ir.model']._get_id(model),
                'operation':'r','domain':repr([('id','!=',record_id)])})
            with self.assertRaises(AccessError) as denied:
                self.engine.with_user(operator)._calculate(self.env.company,self.warehouse,self.product)
            self.assertNotIn(order.name,str(denied.exception))
            with self.assertRaises(AccessError): batch.with_user(operator).read(['source_snapshot'])
            with self.assertRaises(AccessError): batch.line_ids.with_user(operator).read(['proposed_qty'])
            restriction.unlink()

    def test_expired_and_ambiguous_policy(self):
        self.policy.action_retire()
        old = self.make_policy(self.warehouse,self.product,code='OLD',effective_start='2000-01-01',effective_end='2001-01-01')
        old.action_enable()
        with self.assertRaises(ValidationError): self.collect()
        # SQL corruption fixture proves resolution never silently selects a policy.
        self.env.cr.execute("UPDATE gt_allocation_policy SET status='enabled' WHERE id=%s", [self.policy.id])
        self.env.invalidate_all()
        self.make_policy(self.warehouse,self.product,code='DUPLICATE')
        self.env.flush_all()
        self.env.cr.execute("UPDATE gt_allocation_policy SET status='enabled' WHERE code='DUPLICATE' AND product_id=%s", [self.product.id])
        self.env.invalidate_all()
        with self.assertRaises(ValidationError): self.collect()

    def test_invalid_reservation_reconciliation(self):
        self.stock_fixture(self.warehouse,self.product,50)
        self.sale()
        quant = self.env['stock.quant'].search([('product_id','=',self.product.id)])
        # Corrupt only a disposable test fixture; production never writes quants.
        self.env.cr.execute('UPDATE stock_quant SET reserved_quantity=10 WHERE id=%s',[quant.id])
        self.env.invalidate_all()
        with self.assertRaises(ValidationError): self.collect()

    def test_invalid_native_numeric(self):
        self.stock_fixture(self.warehouse,self.product,50)
        quant = self.env['stock.quant'].search([('product_id','=',self.product.id)])
        self.env.flush_all()
        self.env.cr.execute("UPDATE stock_quant SET quantity='NaN'::numeric WHERE id=%s",[quant.id])
        self.env.invalidate_all()
        with self.assertRaisesRegex(ValidationError,'Invalid stock or demand quantity'):
            self.collect()

    def test_product_types_and_routes(self):
        category = self.env['product.category'].create({'name':'Full-packaging restriction','packaging_reserve_method':'full'})
        self.product.categ_id = category
        with self.assertRaisesRegex(ValidationError,'Full-packaging'): self.collect()
        category.packaging_reserve_method = 'partial'
        self.product.tracking = 'lot'
        with self.assertRaises(ValidationError): self.collect()
        self.product.tracking = False
        self.product.is_storable = False
        with self.assertRaises(ValidationError): self.collect()

    def test_variants_are_separate(self):
        self.sale()
        other = self.make_product('Different variant')
        self.stock_fixture(self.warehouse,other,1000)
        self.make_sale(self.warehouse,self.customer,other,500)
        self.assertEqual((self.collect()['pool'],self.collect()['outstanding']),(0,100))

    def test_incompatible_move_uom(self):
        move = self.delivery_moves(self.sale())
        move.uom_id = self.env.ref('uom.product_uom_kgm')
        result = self.collect()
        self.assertEqual(len(result['rows']),0)
        self.assertEqual(result['exclusions'][0]['code'],'incompatible_uom')

    def test_native_fractional_and_converted_uom(self):
        precision = self.env['decimal.precision'].search([('name','=','Product Unit')])
        precision.digits = 2
        dozen = self.env.ref('uom.product_uom_dozen')
        self.product.uom_ids |= dozen
        order = self.env['sale.order'].create({'partner_id':self.customer.id,'warehouse_id':self.warehouse.id,
            'order_line':[(0,0,{'product_id':self.product.id,'product_uom_id':dozen.id,'product_uom_qty':2})]})
        order.action_confirm()
        self.delivery_moves(order).write({'uom_id':dozen.id,'product_uom_qty':2})
        self.stock_fixture(self.warehouse,self.product,10.25)
        result = self.collect()
        self.assertEqual(result['outstanding'],24)
        # Dozen quantities must be representable at the native 0.01 precision.
        self.assertEqual(result['allocated'],Decimal('10.20'))
        self.assertAlmostEqual(float(result['precision_residual']),.05)
        triple = self.env['uom.uom'].create({'name':'Triple allocation unit','relative_uom_id':self.product.uom_id.id,'relative_factor':3})
        self.product.uom_ids |= triple
        move = self.delivery_moves(order)
        move.write({'uom_id':triple.id,'product_uom_qty':.1})
        move._action_assign(force_qty=.1)
        result = self.collect()
        self.assertEqual((result['outstanding'],result['reserved'],result['unmet']),(Decimal('.3'),Decimal('.3'),0))

    def test_fingerprint_policy_quota_precision_scope(self):
        self.sale()
        original = self.collect()['fingerprint']
        self.policy.action_retire()
        draft = self.env['gt.allocation.policy'].browse(self.policy.action_new_revision()['res_id'])
        self.make_quota(draft,self.customer,25)
        draft.action_enable()
        updated = self.collect()['fingerprint']
        self.assertNotEqual(original,updated)
        precision = self.env['decimal.precision'].search([('name','=','Product Unit')])
        precision.digits += 1
        changed = self.collect()['fingerprint']
        self.assertNotEqual(updated,changed)
        self.env['stock.location'].create({'name':'New scope bin','company_id':self.env.company.id,'location_id':self.warehouse.lot_stock_id.id})
        self.assertNotEqual(changed,self.collect()['fingerprint'])

    def test_fingerprint_commercial_identity(self):
        order = self.sale()
        original = self.collect()['fingerprint']
        parent = self.make_customer('New commercial group')
        order.partner_id.parent_id = parent
        self.assertNotEqual(original,self.collect()['fingerprint'])

    def test_repeated_calls_and_actor(self):
        self.sale(); self.stock_fixture(self.warehouse,self.product,10)
        operator = self.make_user('simulation_actor')
        operator.group_ids |= self.env.ref('stock.group_stock_manager') | self.env.ref('sales_team.group_sale_manager')
        wizard = self.env['gt.allocation.generate.wizard'].with_user(operator).create({'company_id':self.env.company.id,
            'warehouse_id':self.warehouse.id,'product_id':self.product.id})
        results = [wizard.action_save() for _ in range(2)]
        batches = self.env['gt.allocation.batch'].browse([r['res_id'] for r in results])
        self.assertEqual(len(set(batches.mapped('source_fingerprint'))),1)
        self.assertEqual(batches.requested_by,operator)
        self.assertEqual(batches.event_ids.actor_id,operator)
        self.assertTrue(all(b.state=='simulated' for b in batches))
    def test_multicompany(self):
        company = self.make_company('Engine Company B')
        wh = self.env['stock.warehouse'].search([('company_id','=',company.id)],limit=1)
        wh.out_type_id.reservation_method = 'manual'
        policy = self.make_policy(wh,self.product,code='COMPANY_B')
        policy.strategy = 'quota'
        self.make_quota(policy,self.customer,100)
        priority = self.make_priority(company,'ONLY_B')
        self.assign_priority(self.customer,priority)
        policy.action_enable()
        self.stock_fixture(wh,self.product,1000)
        self.stock_fixture(self.warehouse,self.product,7)
        self.sale(100)
        self.make_sale(wh,self.customer,self.product,2000)
        result_a = self.collect()
        result_b = self.engine.with_company(company)._calculate(company,wh,self.product)
        self.assertEqual((result_a['pool'],result_a['unmet'],result_a['allocated']),(7,100,7))
        self.assertEqual((result_b['pool'],result_b['unmet'],result_b['allocated']),(1000,2000,1000))
        self.assertEqual(result_a['quotas'],{})
        self.assertEqual(result_b['quotas'],{self.customer.id:100})
        self.assertNotEqual(result_a['rows'][0]['priority_name'],priority.name)
        a = self.save()
        b = self.env['gt.allocation.batch'].with_company(company)._save_simulation(company,wh,self.product)
        self.assertEqual(a.company_id,self.env.company)
        self.assertEqual(b.company_id,company)
        self.assertFalse(a.line_ids.stock_move_id & b.line_ids.stock_move_id)
        self.assertEqual(a.event_ids.company_id,self.env.company)
        self.assertEqual(b.event_ids.company_id,company)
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
        self.analyze_bulk_fixture()
        queries = sql_db.sql_counter
        start = time.perf_counter()
        result = self.collect()
        calculation = time.perf_counter()-start
        calculation_queries = sql_db.sql_counter-queries
        queries = sql_db.sql_counter
        start = time.perf_counter()
        batch = self.save()
        persistence = time.perf_counter()-start
        persistence_queries = sql_db.sql_counter-queries
        self.assertEqual(len(batch.line_ids),500)
        self.assertEqual(len(result['customers']),100)
        _logger.info('PHASE2_PERFORMANCE %s',json.dumps(dict(customers=100,orders=200,moves=500,locations=2,
            partially_reserved_moves=20, calculation_seconds=calculation,calculation_queries=calculation_queries,
            save_including_recalculation_seconds=persistence,save_queries=persistence_queries)))
