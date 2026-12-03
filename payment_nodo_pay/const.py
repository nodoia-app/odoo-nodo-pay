# Production API. Live keys (nodo_live_) always go here.
LIVE_API_BASE = 'https://api.nodoia.app/api/v1'

# System parameter a test database can set to point at another API (the only way to use nodo_test_ keys).
API_BASE_PARAM = 'payment_nodo_pay.api_base'

SUPPORTED_CURRENCIES = ('USD', 'EUR', 'DOP')

DEFAULT_PAYMENT_METHOD_CODES = {'nodo_pay'}

# Nodo charge status -> Odoo transaction state.
STATUS_MAPPING = {
    'pending': ('open',),
    'done': ('paid', 'completed'),
    'cancel': ('expired',),
}

# Signatures older than this are refused (seconds).
SIGNATURE_TOLERANCE = 300

WEBHOOK_ROUTE = '/payment/nodo_pay/webhook'

# "Connect with Nodo Pay": Nodo's page, where the business confirms, and where it sends the browser back.
CONNECT_URL = 'https://login.nodoia.app/conectar-tienda'
# System parameter a test database can set to use another connect page (https, or http on localhost).
CONNECT_URL_PARAM = 'payment_nodo_pay.connect_url'
CONNECT_ROUTE = '/payment/nodo_pay/connect'
# A connection started longer ago than this is refused when it comes back (minutes).
CONNECT_TTL_MINUTES = 15
