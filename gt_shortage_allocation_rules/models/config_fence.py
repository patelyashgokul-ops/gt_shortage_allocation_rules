# Copyright 2026 Golok Technology
from odoo import api, models


class Policy(models.Model):
    _inherit = 'gt.allocation.policy'

    def _lock_scope(self):
        self.env['gt.allocation.stock.fence']._configuration(self.company_id.ids, exclusive=True)
        return super()._lock_scope()

    def action_enable(self):
        result = super().action_enable()
        for policy in self:
            self.env['gt.allocation.scope']._bootstrap(policy, system=self.env.su)
        return result

    def action_new_revision(self):
        self.env['gt.allocation.stock.fence']._configuration(self.company_id.ids, exclusive=True)
        return super().action_new_revision()


class Location(models.Model):
    _inherit = 'stock.location'

    @api.model_create_multi
    def create(self, values):
        self.env['gt.allocation.stock.fence']._configuration(exclusive=True)
        return super().create(values)

    def write(self, values):
        if values.keys() & {'name', 'active', 'usage', 'company_id', 'location_id', 'warehouse_id', 'removal_strategy_id', 'parent_path', 'complete_name'}:
            self.env['gt.allocation.stock.fence']._configuration(exclusive=True)
        return super().write(values)

    def unlink(self):
        self.env['gt.allocation.stock.fence']._configuration(exclusive=True)
        return super().unlink()


class PickingType(models.Model):
    _inherit = 'stock.picking.type'

    def write(self, values):
        self.env['gt.allocation.stock.fence']._configuration(self.company_id.ids, exclusive=True)
        return super().write(values)


class Warehouse(models.Model):
    _inherit = 'stock.warehouse'

    def write(self, values):
        self.env['gt.allocation.stock.fence']._configuration(self.company_id.ids, exclusive=True)
        return super().write(values)


class Product(models.Model):
    _inherit = 'product.product'

    def write(self, values):
        if values.keys() & {'tracking', 'is_storable', 'uom_id', 'categ_id', 'active', 'company_id', 'route_ids', 'product_tmpl_id'}:
            self.env['gt.allocation.stock.fence']._configuration(exclusive=True)
        return super().write(values)


class Template(models.Model):
    _inherit = 'product.template'

    def write(self, values):
        if values.keys() & {'tracking', 'is_storable', 'uom_id', 'categ_id', 'active', 'company_id', 'route_ids'}:
            self.env['gt.allocation.stock.fence']._configuration(exclusive=True)
        return super().write(values)


class Partner(models.Model):
    _inherit = 'res.partner'

    def write(self, values):
        if values.keys() & {'parent_id', 'company_id', 'allocation_priority_id', 'tz'}:
            self.env['gt.allocation.stock.fence']._configuration(exclusive=True)
        return super().write(values)
