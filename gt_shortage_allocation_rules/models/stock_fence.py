# Copyright 2026 Golok Technology
"""Native mutation fences. No inventory quantity is stored in these tables."""
from contextlib import contextmanager
from contextvars import ContextVar

from odoo import models
from odoo.tools import SQL

_CAPABILITY = ContextVar('gt051_stock_capability', default=None)


@contextmanager
def capability(kind, holds=(), extra=None, scopes=()):
    previous = _CAPABILITY.get()
    value = dict(kind=kind, holds=frozenset(holds), extra=extra or {}, scopes=tuple(scopes), previous=previous)
    token = _CAPABILITY.set(value)
    try:
        yield value
    finally:
        _CAPABILITY.reset(token)


def permitted(kind, hold_id=None):
    value = _CAPABILITY.get()
    while value:
        if value['kind'] in kind and (hold_id is None or hold_id in value['holds']):
            return True
        value = value['previous']
    return False


def extra_authorization(hold_id):
    value = _CAPABILITY.get()
    while value:
        if hold_id in value['extra']:
            return value['extra'][hold_id]
        value = value['previous']
    return 0


def reservation_scope(product_id, location_id):
    value = _CAPABILITY.get()
    while value:
        for scope in value['scopes']:
            if scope.product_id.id == product_id and location_id in scope.location_ids.ids:
                return scope
        value = value['previous']
    return None


def install_fences(env):
    """Addon-owned SQL functions/triggers fence native SQL as well as ORM writes.

    UPSERT is intentional: it also serializes the first insertion of a key.
    PostgreSQL RR raises 40001 after a conflicting committed fence version.
    """
    env.cr.execute('''
        CREATE TABLE IF NOT EXISTS gt051_config_epoch (
            company_id integer PRIMARY KEY REFERENCES res_company(id) ON DELETE CASCADE,
            version bigint NOT NULL DEFAULT 0);
        INSERT INTO gt051_config_epoch(company_id) SELECT id FROM res_company ON CONFLICT DO NOTHING;
        CREATE TABLE IF NOT EXISTS gt051_stock_fence (
            company_id integer NOT NULL, product_id integer NOT NULL, location_id integer NOT NULL,
            version bigint NOT NULL DEFAULT 0, PRIMARY KEY(company_id, product_id, location_id));
        CREATE OR REPLACE FUNCTION gt051_touch_stock(c integer, p integer, l integer)
        RETURNS void LANGUAGE plpgsql AS $$ BEGIN
            IF c IS NULL OR p IS NULL OR l IS NULL THEN RETURN; END IF;
            PERFORM company_id FROM gt051_config_epoch WHERE company_id=c FOR SHARE;
            INSERT INTO gt051_stock_fence AS f(company_id, product_id, location_id, version)
                VALUES(c,p,l,1) ON CONFLICT(company_id, product_id, location_id)
                DO UPDATE SET version=f.version+1;
        END $$;
        CREATE OR REPLACE FUNCTION gt051_inventory_fence() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE r record; oldj jsonb; newj jsonb;
        BEGIN
            IF TG_OP <> 'INSERT' THEN oldj=to_jsonb(OLD); END IF;
            IF TG_OP <> 'DELETE' THEN newj=to_jsonb(NEW); END IF;
            FOR r IN SELECT DISTINCT c,p,l FROM (
                SELECT COALESCE((oldj->>'company_id')::integer,
                    (SELECT company_id FROM stock_location WHERE id=(oldj->>'location_id')::integer)) c,
                    (oldj->>'product_id')::integer p, (oldj->>'location_id')::integer l
                UNION ALL
                SELECT COALESCE((newj->>'company_id')::integer,
                    (SELECT company_id FROM stock_location WHERE id=(newj->>'location_id')::integer)),
                    (newj->>'product_id')::integer, (newj->>'location_id')::integer
            ) s WHERE c IS NOT NULL AND p IS NOT NULL AND l IS NOT NULL ORDER BY c,p,l
            LOOP PERFORM gt051_touch_stock(r.c,r.p,r.l); END LOOP;
            IF TG_OP='DELETE' THEN RETURN OLD; END IF; RETURN NEW;
        END $$;
        CREATE OR REPLACE FUNCTION gt051_header_fence() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE r record; identity integer;
        BEGIN
            IF TG_OP='DELETE' THEN identity=OLD.id; ELSE identity=NEW.id; END IF;
            FOR r IN SELECT DISTINCT m.company_id c,m.product_id p,m.location_id l FROM stock_move m
                LEFT JOIN sale_order_line sol ON sol.id=m.sale_line_id
                WHERE (TG_TABLE_NAME='stock_picking' AND m.picking_id=identity)
                   OR (TG_TABLE_NAME='sale_order_line' AND sol.id=identity)
                   OR (TG_TABLE_NAME='sale_order' AND sol.order_id=identity)
                ORDER BY c,p,l
            LOOP PERFORM gt051_touch_stock(r.c,r.p,r.l); END LOOP;
            IF TG_OP='DELETE' THEN RETURN OLD; END IF; RETURN NEW;
        END $$;
        CREATE OR REPLACE FUNCTION gt051_configuration_fence() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE c integer; target_c integer; oldj jsonb; newj jsonb;
        BEGIN
            IF TG_TABLE_NAME='res_company' AND TG_OP='INSERT' THEN
                INSERT INTO gt051_config_epoch(company_id) VALUES(NEW.id) ON CONFLICT DO NOTHING;
                RETURN NEW;
            END IF;
            IF TG_OP <> 'INSERT' THEN oldj=to_jsonb(OLD); END IF;
            IF TG_OP <> 'DELETE' THEN newj=to_jsonb(NEW); END IF;
            IF TG_OP='UPDATE' THEN
                IF TG_TABLE_NAME='stock_location' AND
                    (oldj->'name',oldj->'active',oldj->'usage',oldj->'company_id',oldj->'location_id',oldj->'warehouse_id',oldj->'removal_strategy_id',oldj->'parent_path',oldj->'complete_name') IS NOT DISTINCT FROM
                    (newj->'name',newj->'active',newj->'usage',newj->'company_id',newj->'location_id',newj->'warehouse_id',newj->'removal_strategy_id',newj->'parent_path',newj->'complete_name') THEN RETURN NEW; END IF;
                IF TG_TABLE_NAME='res_company' AND
                    (oldj-ARRAY['allocation_lock_version','write_uid','write_date']) IS NOT DISTINCT FROM
                    (newj-ARRAY['allocation_lock_version','write_uid','write_date']) THEN RETURN NEW; END IF;
                IF TG_TABLE_NAME='res_partner' AND
                    (oldj->'allocation_priority_id',oldj->'parent_id',oldj->'company_id',oldj->'tz') IS NOT DISTINCT FROM
                    (newj->'allocation_priority_id',newj->'parent_id',newj->'company_id',newj->'tz') THEN RETURN NEW; END IF;
                IF TG_TABLE_NAME IN ('product_product','product_template') AND
                    (oldj->'tracking',oldj->'is_storable',oldj->'uom_id',oldj->'categ_id',oldj->'active',oldj->'company_id',oldj->'product_tmpl_id') IS NOT DISTINCT FROM
                    (newj->'tracking',newj->'is_storable',newj->'uom_id',newj->'categ_id',newj->'active',newj->'company_id',newj->'product_tmpl_id') THEN RETURN NEW; END IF;
            END IF;
            IF TG_TABLE_NAME IN ('gt_allocation_policy','gt_allocation_priority','stock_location',
                                 'stock_warehouse','stock_picking_type','stock_rule') THEN
                target_c=COALESCE((newj->>'company_id')::integer,(oldj->>'company_id')::integer);
            ELSIF TG_TABLE_NAME='gt_allocation_quota' THEN
                SELECT company_id INTO target_c FROM gt_allocation_policy
                    WHERE id=COALESCE((newj->>'policy_id')::integer,(oldj->>'policy_id')::integer);
            ELSIF TG_TABLE_NAME='res_company' THEN target_c=COALESCE(NEW.id,OLD.id);
            END IF;
            FOR c IN SELECT company_id FROM gt051_config_epoch
                WHERE target_c IS NULL OR company_id=target_c ORDER BY company_id LOOP
                UPDATE gt051_config_epoch SET version=version+1 WHERE company_id=c;
            END LOOP;
            IF TG_OP='DELETE' THEN RETURN OLD; END IF; RETURN NEW;
        END $$;
    ''')
    for table in ('stock_quant', 'stock_move', 'stock_move_line'):
        env.cr.execute(SQL('DROP TRIGGER IF EXISTS gt051_inventory_fence ON %s', SQL.identifier(table)))
        env.cr.execute(SQL('CREATE TRIGGER gt051_inventory_fence BEFORE INSERT OR UPDATE OR DELETE ON %s '
                           'FOR EACH ROW EXECUTE FUNCTION gt051_inventory_fence()', SQL.identifier(table)))
    for table in ('stock_picking', 'sale_order', 'sale_order_line'):
        env.cr.execute(SQL('DROP TRIGGER IF EXISTS gt051_header_fence ON %s', SQL.identifier(table)))
        env.cr.execute(SQL('CREATE TRIGGER gt051_header_fence BEFORE UPDATE OR DELETE ON %s '
                           'FOR EACH ROW EXECUTE FUNCTION gt051_header_fence()', SQL.identifier(table)))
    tables = ('stock_location', 'stock_warehouse', 'stock_picking_type', 'stock_rule', 'product_category',
              'uom_uom', 'decimal_precision', 'gt_allocation_policy', 'gt_allocation_priority',
              'gt_allocation_quota', 'res_company', 'res_partner', 'product_product', 'product_template')
    for table in tables:
        operations = 'INSERT OR UPDATE OR DELETE' if table not in ('res_partner', 'product_product', 'product_template') else 'UPDATE OR DELETE'
        timing = 'AFTER' if table == 'res_company' else 'BEFORE'
        env.cr.execute(SQL('DROP TRIGGER IF EXISTS gt051_configuration_fence ON %s', SQL.identifier(table)))
        env.cr.execute(SQL('CREATE TRIGGER gt051_configuration_fence %s %s ON %s FOR EACH ROW '
                           'EXECUTE FUNCTION gt051_configuration_fence()', SQL(timing), SQL(operations), SQL.identifier(table)))


class Fence(models.AbstractModel):
    _name = 'gt.allocation.stock.fence'
    _description = 'Private Inventory Transaction Fence'

    def _configuration(self, companies=None, exclusive=False):
        companies = sorted(set(companies or self.env['res.company'].sudo().search([]).ids))
        if companies:
            if exclusive:
                for company in companies:
                    self.env.cr.execute('UPDATE gt051_config_epoch SET version=version+1 WHERE company_id=%s', [company])
            else:
                self.env.cr.execute(SQL('SELECT company_id FROM gt051_config_epoch WHERE company_id IN %s '
                                        'ORDER BY company_id FOR SHARE', tuple(companies)))

    def _keys(self, keys):
        keys = sorted({tuple(key) for key in keys if all(key)})
        self._configuration([key[0] for key in keys])
        for company, product, location in keys:
            self.env.cr.execute('SELECT gt051_touch_stock(%s,%s,%s)', [company, product, location])

    def _moves(self, moves):
        self._keys([(m.company_id.id, m.product_id.id, m.location_id.id) for m in moves])

    def _scope(self, scope):
        self._configuration([scope.company_id.id])
        locations = self.env['stock.location'].sudo().search([('id', 'child_of', scope.warehouse_id.lot_stock_id.id)])
        self._keys([(scope.company_id.id, scope.product_id.id, location.id) for location in locations])
