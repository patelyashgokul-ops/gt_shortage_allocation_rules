{
    'name': 'Shortage Allocation Rules',
    'version': '20.0.1.0.0',
    'author': 'Golok Technology',
    'support': 'patelyash.gokul@gmail.com',
    'license': 'OPL-1',
    'category': 'Inventory/Inventory',
    'depends': ['stock', 'sale_stock', 'mail'],
    'data': ['security/security.xml', 'security/ir.model.access.csv', 'views/allocation_views.xml'],
    'installable': True,
    'application': True,
    'post_init_hook': 'post_init_hook',
}
