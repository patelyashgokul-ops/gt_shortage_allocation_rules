# Copyright 2026 Golok Technology
def post_init_hook(env):
    seed_companies(env, env['res.company'].search([]))


def seed_companies(env, companies):
    for company in companies:
        for sequence, name in enumerate(('Platinum', 'Gold', 'Silver', 'Standard'), 1):
            code = name.upper()
            if not env['gt.allocation.priority'].with_context(active_test=False).search_count([('company_id', '=', company.id), ('code', '=', code)]):
                env['gt.allocation.priority'].create({'company_id': company.id, 'name': name, 'code': code, 'sequence': sequence * 10})
        if not env['ir.sequence'].search_count([('code', '=', 'gt.allocation.batch'), ('company_id', '=', company.id)]):
            env['ir.sequence'].create({'name': 'Allocation Batch', 'code': 'gt.allocation.batch', 'company_id': company.id, 'prefix': 'ALLOC/%(year)s/', 'padding': 6})
