{
    'name': 'Shortage Allocation Rules',
    'version': '20.0.4.1.0',
    'author': 'Golok Technology',
    'support': 'patelyash.gokul@gmail.com',
    'license': 'OPL-1',
    'category': 'Inventory/Inventory',
    'depends': ['stock', 'sale_stock', 'mail'],
    'data': ['security/security.xml', 'security/ir.access.csv', 'views/allocation_views.xml', 'views/generate_views.xml', 'views/workflow_views.xml', 'views/execution_views.xml'],
    'installable': True,
    'application': True,
    'post_init_hook': 'post_init_hook',
    'uninstall_hook': 'uninstall_hook',
}
