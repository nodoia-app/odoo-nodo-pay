import base64
import hashlib
import logging
import re
import secrets
from urllib.parse import urlencode, urlparse

import requests

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from odoo.addons.payment_nodo_pay import const


_logger = logging.getLogger(__name__)


class PaymentProvider(models.Model):
    _inherit = 'payment.provider'

    code = fields.Selection(
        selection_add=[('nodo_pay', "Nodo Pay")], ondelete={'nodo_pay': 'set default'}
    )
    nodo_api_key = fields.Char(
        string="Nodo API key",
        help="In the Nodo app: Profile → Settings → API integration → Create key. "
             "It starts with nodo_live_.",
        required_if_provider='nodo_pay',
        groups='base.group_system',
    )
    nodo_webhook_secret = fields.Char(
        string="Webhook secret",
        help="The Nodo app shows it (whsec_…) the first time you save the webhook address.",
        groups='base.group_system',
    )
    # "Connect with Nodo Pay": the connection on its way (state + PKCE verifier), until it comes back.
    nodo_connect_state = fields.Char(groups='base.group_system', copy=False)
    nodo_connect_verifier = fields.Char(groups='base.group_system', copy=False)
    nodo_connect_started = fields.Datetime(groups='base.group_system', copy=False)
    nodo_webhook_url = fields.Char(
        string="Payment notice (webhook)",
        compute='_compute_nodo_webhook_url',
        help="Paste this address in the Nodo app (API integration → Webhook) so paid orders "
             "update by themselves.",
    )

    # === COMPUTE METHODS === #

    def _compute_nodo_webhook_url(self):
        base_url = self.get_base_url().rstrip('/')
        for provider in self:
            provider.nodo_webhook_url = f'{base_url}{const.WEBHOOK_ROUTE}'

    # === CONSTRAINT METHODS === #

    @api.constrains('nodo_api_key', 'nodo_webhook_secret')
    def _check_nodo_credentials(self):
        for provider in self.filtered(lambda p: p.code == 'nodo_pay'):
            key = (provider.nodo_api_key or '').strip()
            if key and not re.fullmatch(r'nodo_(live|test)_[A-Za-z0-9_\-]{8,}', key):
                raise ValidationError(_("Nodo Pay: the API key should start with nodo_live_."))
            secret = (provider.nodo_webhook_secret or '').strip()
            if secret and not secret.startswith('whsec_'):
                raise ValidationError(_("Nodo Pay: the webhook secret starts with whsec_."))

    # === BUSINESS METHODS === #

    def _get_supported_currencies(self):
        """ Override of `payment` to return the supported currencies. """
        supported_currencies = super()._get_supported_currencies()
        if self.code == 'nodo_pay':
            supported_currencies = supported_currencies.filtered(
                lambda c: c.name in const.SUPPORTED_CURRENCIES
            )
        return supported_currencies

    def _get_default_payment_method_codes(self):
        """ Override of `payment` to return the default payment method codes. """
        default_codes = super()._get_default_payment_method_codes()
        if self.code != 'nodo_pay':
            return default_codes
        return const.DEFAULT_PAYMENT_METHOD_CODES

    def _nodo_api_base(self):
        """ The store never types an address: a live key goes to the production API. Only a test
        database may point elsewhere, with the system parameter `payment_nodo_pay.api_base`
        (that is also how test keys reach the test API).

        :return: The API base URL, or an empty string when there is none for this key.
        :rtype: str
        """
        self.ensure_one()
        param = (self.env['ir.config_parameter'].sudo().get_param(const.API_BASE_PARAM) or '')
        param = param.strip().rstrip('/')
        if param and self._nodo_valid_base(param):
            return param
        return const.LIVE_API_BASE if (self.nodo_api_key or '').startswith('nodo_live_') else ''

    @api.model
    def _nodo_valid_base(self, url):
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.hostname or not parsed.path.endswith('/api/v1'):
            return False
        if parsed.scheme == 'https':
            return True
        local_hosts = ('localhost', '127.0.0.1', 'host.docker.internal')
        return parsed.scheme == 'http' and parsed.hostname in local_hosts

    def _nodo_make_request(self, endpoint, payload=None, method='POST', idempotency_key=None):
        """ Make a request to the Nodo Pay API.

        :param str endpoint: Path after the API base, e.g. `/charges`.
        :param dict payload: JSON body for POST requests, or query params for GET requests.
        :param str method: `GET` or `POST`.
        :param str idempotency_key: Sent as the `Idempotency-Key` header for POST requests.
        :return: The JSON response.
        :rtype: dict
        :raise ValidationError: When the API cannot be reached or answers with an error. The
            error code from the API is kept in the message after `nodo_error:`.
        """
        self.ensure_one()
        base = self._nodo_api_base()
        if not base:
            raise ValidationError(_(
                "Nodo Pay: this is a test key (nodo_test_). Test keys only work on a test "
                "database prepared by Nodo. Use your nodo_live_ key."
            ) if (self.nodo_api_key or '').startswith('nodo_test_') else _(
                "Nodo Pay: add your API key first."
            ))
        headers = {
            'Authorization': f'Bearer {self.nodo_api_key}',
            'Accept': 'application/json',
            'User-Agent': 'NodoPay-Odoo/18.0.1.0.0',
        }
        if idempotency_key:
            headers['Idempotency-Key'] = idempotency_key
        url = f'{base}{endpoint}'
        try:
            if method == 'GET':
                response = requests.get(
                    url, params=payload, headers=headers, timeout=20, allow_redirects=False
                )
            else:
                response = requests.post(
                    url, json=payload, headers=headers, timeout=20, allow_redirects=False
                )
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            _logger.warning("Nodo Pay: unable to reach %s", endpoint)
            raise ValidationError(_("Nodo Pay: could not reach Nodo. Try again in a few minutes.")
                                  + " (nodo_error:network)")
        try:
            data = response.json()
        except ValueError:
            data = {}
        if 200 <= response.status_code < 300 and isinstance(data, dict):
            return data
        code = data.get('error') if isinstance(data, dict) else None
        code = re.sub(r'[^a-z0-9_]', '', str(code or f'http_{response.status_code}').lower())
        _logger.warning("Nodo Pay: API answered %s on %s (%s)", response.status_code, endpoint, code)
        raise ValidationError(self._nodo_error_message(code) + f" (nodo_error:{code})")

    @api.model
    def _nodo_error_message(self, code):
        messages = {
            'invalid_api_key': _("Nodo Pay: the key was not accepted. Check that you copied it "
                                 "whole and that it was not revoked."),
            'api_key_required': _("Nodo Pay: add your API key first."),
            'wrong_mode_api_key': _("Nodo Pay: this key is not valid here. Use the nodo_live_ key "
                                    "from the app."),
            'account_not_active': _("Nodo Pay: your business is not enabled to collect yet "
                                    "(verification pending). Write to us from the app."),
            'amount_below_minimum': _("This amount is below the minimum for paying with USDT or "
                                      "USDC. Please choose another payment method."),
            'rate_limited': _("Nodo Pay is busy right now. Please try again in a few seconds."),
            'service_unavailable': _("Nodo Pay is busy right now. Please try again in a few "
                                     "seconds."),
            'rate_unavailable': _("Nodo Pay is busy right now. Please try again in a few seconds."),
        }
        return messages.get(code, _("Nodo Pay: the request could not be completed."))

    @api.model
    def _nodo_connect_url(self):
        """ Nodo's connect page; a test database may set `payment_nodo_pay.connect_url`. """
        param = (self.env['ir.config_parameter'].sudo().get_param(const.CONNECT_URL_PARAM) or '').strip()
        parsed = urlparse(param)
        local = parsed.hostname in ('localhost', '127.0.0.1')
        if parsed.hostname and (parsed.scheme == 'https' or (parsed.scheme == 'http' and local)):
            return param
        return const.CONNECT_URL

    @api.model
    def _nodo_connect_base(self):
        """ Where the one-time code is traded (there is no key yet to choose by). """
        param = (self.env['ir.config_parameter'].sudo().get_param(const.API_BASE_PARAM) or '')
        param = param.strip().rstrip('/')
        return param if param and self._nodo_valid_base(param) else const.LIVE_API_BASE

    def action_nodo_connect(self):
        """ Button "Connect with Nodo Pay": open Nodo's connect page. The business signs in and
        confirms with Face ID; Nodo sends the browser back to CONNECT_ROUTE with a one-time code,
        traded server to server (with the PKCE verifier kept here) for the key and secret. """
        self.ensure_one()
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_("Only an administrator can connect Nodo Pay."))
        verifier = secrets.token_urlsafe(48)
        state = secrets.token_urlsafe(24)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        base = self.get_base_url().rstrip('/')
        parsed = urlparse(base)
        self.sudo().write({
            'nodo_connect_state': state,
            'nodo_connect_verifier': verifier,
            'nodo_connect_started': fields.Datetime.now(),
        })
        params = {
            'platform': 'odoo',
            'site_url': f'{parsed.scheme}://{parsed.netloc}',
            'site_name': (self.company_id.name or parsed.hostname or '')[:120],
            'webhook_url': f'{base}{const.WEBHOOK_ROUTE}',
            'redirect_uri': f'{base}{const.CONNECT_ROUTE}',
            'state': state,
            'code_challenge': challenge,
            'code_challenge_method': 'S256',
        }
        return {
            'type': 'ir.actions.act_url',
            'url': f'{self._nodo_connect_url()}?{urlencode(params)}',
            'target': 'self',
        }

    def _nodo_connect_finish(self, code):
        """ Trade the one-time code for the key and secret, and save them.

        :return: Whether the store is connected now.
        :rtype: bool
        """
        self.ensure_one()
        verifier = self.sudo().nodo_connect_verifier
        try:
            response = requests.post(
                f'{self._nodo_connect_base()}/connect/token',
                json={'code': code, 'code_verifier': verifier},
                headers={'Accept': 'application/json', 'User-Agent': 'NodoPay-Odoo/18.0.1.0.0'},
                timeout=20,
                allow_redirects=False,
            )
            data = response.json() if response.status_code == 200 else {}
        except (requests.exceptions.RequestException, ValueError):
            _logger.warning("Nodo Pay: the connection could not be completed")
            return False
        key = str((data or {}).get('api_key') or '')
        secret = str((data or {}).get('webhook_secret') or '')
        if not re.fullmatch(r'nodo_(live|test)_[A-Za-z0-9_\-]{32}', key) or not re.fullmatch(r'whsec_[A-Za-z0-9_\-]{8,}', secret):
            _logger.warning("Nodo Pay: the connection answer was not valid")
            return False
        self.sudo().write({
            'nodo_api_key': key,
            'nodo_webhook_secret': secret,
            'state': 'enabled' if key.startswith('nodo_live_') else 'test',
        })
        return True

    def action_nodo_test_connection(self):
        """ Button on the provider form: check the key against the API. """
        self.ensure_one()
        try:
            self._nodo_make_request('/charges', payload={'limit': 1}, method='GET')
        except ValidationError as error:
            raise UserError(str(error).split(' (nodo_error:')[0])
        mode = _("test mode") if (self.nodo_api_key or '').startswith('nodo_test_') else _("live")
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _("Nodo Pay is connected"),
                'message': _("The key works (%s).", mode),
                'type': 'success',
                'sticky': False,
            },
        }
