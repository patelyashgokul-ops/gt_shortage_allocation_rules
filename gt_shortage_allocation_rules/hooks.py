# Copyright 2026 Golok Technology
def post_init_hook(env):
    seed_companies(env, env['res.company'].search([]))
    for policy in env['gt.allocation.policy'].search([('status', '=', 'enabled'), ('active', '=', True)]):
        env['gt.allocation.scope']._bootstrap(policy, system=True)


def uninstall_hook(env):
    assert_safe_removal(env)
    # Remove only this addon's coordination objects; never adjust inventory.
    env.cr.execute('''
        DROP FUNCTION IF EXISTS gt051_inventory_fence() CASCADE;
        DROP FUNCTION IF EXISTS gt051_header_fence() CASCADE;
        DROP FUNCTION IF EXISTS gt051_configuration_fence() CASCADE;
        DROP FUNCTION IF EXISTS gt051_touch_stock(integer,integer,integer) CASCADE;
        DROP TABLE IF EXISTS gt051_stock_fence;
        DROP TABLE IF EXISTS gt051_config_epoch;
    ''')


def assert_safe_removal(env):
    """Fail before native uninstall removes the authorization models.

    Check every company, including archived configuration. This is an
    administrative removal prerequisite, not a replacement for stock fences.
    """
    from odoo import _
    from odoo.exceptions import ValidationError

    env = env(su=True)
    env['gt.allocation.stock.fence']._configuration(
        env['res.company'].search([]).ids, exclusive=True)
    active_scope = env['gt.allocation.scope'].search_count([('state', '!=', 'retired')])
    enabled_policy = env['gt.allocation.policy'].with_context(active_test=False).search_count([
        ('status', '=', 'enabled')])
    open_batch = env['gt.allocation.batch'].search_count([
        ('state', 'in', ['submitted', 'approved', 'applied'])])
    if active_scope or enabled_policy or open_batch:
        raise ValidationError(_(
            'Before uninstalling Shortage Allocation Rules, reconcile managed stock, '
            'resolve submitted and approved allocations, close applied allocations, '
            'retire all enabled policy revisions and retire every managed scope in '
            'every company. Back up the database before removal.'))


def seed_companies(env, companies):
    for company in companies:
        for sequence, name in enumerate(('Platinum', 'Gold', 'Silver', 'Standard'), 1):
            code = name.upper()
            if not env['gt.allocation.priority'].with_context(active_test=False).search_count([('company_id', '=', company.id), ('code', '=', code)]):
                env['gt.allocation.priority'].create({'company_id': company.id, 'name': name, 'code': code, 'sequence': sequence * 10})
        if not env['ir.sequence'].search_count([('code', '=', 'gt.allocation.batch'), ('company_id', '=', company.id)]):
            env['ir.sequence'].create({'name': 'Allocation Batch', 'code': 'gt.allocation.batch', 'company_id': company.id, 'prefix': 'ALLOC/%(year)s/', 'padding': 6})
