# Copyright 2026 Golok Technology
from odoo import models

from ..hooks import assert_safe_removal


class Module(models.Model):
    _inherit = 'ir.module.module'

    def button_uninstall(self):
        # Also guard removal initiated through an upstream dependency.
        removing = self | self.downstream_dependencies()
        if 'gt_shortage_allocation_rules' in removing.mapped('name'):
            assert_safe_removal(self.env)
        return super().button_uninstall()
