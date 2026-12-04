from odoo import api, SUPERUSER_ID


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    for policy in env['gt.allocation.policy'].search([('status', '=', 'enabled'), ('active', '=', True)]):
        env['gt.allocation.scope']._bootstrap(policy, system=True)
