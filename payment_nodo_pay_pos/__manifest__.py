{
    'name': "Nodo Pay: POS add-on (installs by itself)",
    'version': '18.0.1.1.0',
    'category': 'Sales/Point of Sale',
    'summary': "No need to install this one: install Nodo Pay. This add-on is added by itself when you use the Point of Sale.",
    'description': " ",
    'author': "Nodo",
    'website': "https://nodoia.app",
    'depends': ['payment_nodo_pay', 'pos_online_payment'],
    'images': ['static/description/banner.png'],
    'assets': {
        'point_of_sale.assets_prod': [
            'payment_nodo_pay_pos/static/src/**/*',
        ],
        'point_of_sale.customer_display_assets': [
            'payment_nodo_pay_pos/static/src/**/*',
        ],
    },
    'auto_install': True,
    'license': 'LGPL-3',
    'installable': True,
    'application': False,
}
