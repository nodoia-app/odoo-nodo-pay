import hashlib
import hmac
import json
import logging
import re
import time
from datetime import timedelta

from odoo import fields, http
from odoo.exceptions import ValidationError
from odoo.http import request

from odoo.addons.payment_nodo_pay import const


_logger = logging.getLogger(__name__)


def verify_signature(raw, header, secret, now=None):
    """ Check `Nodo-Signature: t=<unix>,v1=<hex>`: HMAC-SHA256 of `<t>.<raw body>` with the secret.

    :param bytes raw: The body exactly as received.
    :param str header: The header value.
    :param str secret: The webhook secret (whsec_…).
    :rtype: bool
    """
    parts = {}
    for piece in (header or '').split(','):
        key, sep, value = piece.strip().partition('=')
        if sep:
            parts[key] = value
    t = parts.get('t', '')
    v1 = parts.get('v1', '').lower()
    if not t.isdigit() or not re.fullmatch(r'[0-9a-f]{64}', v1):
        return False
    now = int(time.time()) if now is None else int(now)
    if abs(now - int(t)) > const.SIGNATURE_TOLERANCE:
        return False
    expected = hmac.new(secret.encode(), t.encode() + b'.' + raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, v1)


class NodoPayController(http.Controller):

    @http.route(const.WEBHOOK_ROUTE, type='http', methods=['POST'], auth='public', csrf=False)
    def nodo_pay_webhook(self, **_kwargs):
        """ Signed notices from Nodo: charge.paid, charge.completed and ping.

        Only a valid signature is accepted, and the order is updated from what the Nodo API
        itself says about the charge (see `_process_notification_data`).
        """
        raw = request.httprequest.get_data(cache=False)
        header = request.httprequest.headers.get('Nodo-Signature', '')

        providers = request.env['payment.provider'].sudo().search(
            [('code', '=', 'nodo_pay'), ('state', '!=', 'disabled')]
        )
        provider = next(
            (p for p in providers
             if p.nodo_webhook_secret and verify_signature(raw, header, p.nodo_webhook_secret)),
            None,
        )
        if not provider:
            _logger.info("Nodo Pay: rejected a notice with a bad or old signature")
            return self._reply({'error': 'invalid_signature'}, 401)

        try:
            event = json.loads(raw)
        except ValueError:
            return self._reply({'error': 'invalid_body'}, 400)
        event_type = event.get('type') if isinstance(event, dict) else None
        if event_type == 'ping':
            return self._reply({'ok': True})
        if event_type not in ('charge.paid', 'charge.completed'):
            return self._reply({'ok': True, 'ignored': event_type})

        charge = (event.get('data') or {}).get('charge') or {}
        if not charge.get('id'):
            return self._reply({'error': 'invalid_body'}, 400)

        tx_model = request.env['payment.transaction'].sudo()
        try:
            tx = tx_model._get_tx_from_notification_data('nodo_pay', charge)
        except ValidationError:
            # Not one of this database's transactions: 200 so Nodo stops retrying.
            return self._reply({'ok': True, 'ignored': 'transaction_not_found'})
        if tx.provider_id != provider:
            return self._reply({'ok': True, 'ignored': 'other_provider'})

        try:
            tx._process_notification_data(charge)
        except ValidationError as error:
            message = str(error)
            if 'nodo_error:charge_not_found' in message:
                return self._reply({'ok': True, 'ignored': 'charge_not_found'})
            if 'nodo_error:' in message:
                # The API could not confirm it now: mark nothing; Nodo retries, the cron checks.
                _logger.info("Nodo Pay: notice not applied yet for %s", tx.reference)
                return self._reply({'error': 'unconfirmed'}, 503)
            _logger.warning("Nodo Pay: notice refused for %s: %s", tx.reference, message)
            return self._reply({'ok': True, 'ignored': 'not_applied'})
        tx._nodo_post_process_now()
        return self._reply({'ok': True})

    @http.route(const.CONNECT_ROUTE, type='http', methods=['GET'], auth='user')
    def nodo_pay_connect(self, state=None, code=None, error=None, **_kwargs):
        """ Back from Nodo's connect page: trade the code for the key and secret, then show the
        provider. Only an administrator, and only for the connection this database started. """
        if not request.env.user.has_group('base.group_system'):
            return request.redirect('/odoo')
        providers = request.env['payment.provider'].sudo().search(
            [('code', '=', 'nodo_pay'), ('nodo_connect_state', '!=', False)]
        )
        provider = next(
            (p for p in providers if state and hmac.compare_digest(p.nodo_connect_state, str(state))),
            None,
        )
        if not provider:
            return request.redirect('/odoo/action-payment.action_payment_provider')
        started = provider.nodo_connect_started
        # The state is spent at once: the same answer never counts twice.
        provider.write({'nodo_connect_state': False})
        form = f'/odoo/action-payment.action_payment_provider/{provider.id}'
        fresh = started and fields.Datetime.now() - started <= timedelta(minutes=const.CONNECT_TTL_MINUTES)
        if not error and code and fresh and re.fullmatch(r'[A-Za-z0-9_\-]{20,128}', str(code)):
            if not provider._nodo_connect_finish(str(code)):
                _logger.info("Nodo Pay: connection not completed for provider %s", provider.id)
        provider.write({'nodo_connect_verifier': False, 'nodo_connect_started': False})
        return request.redirect(form)

    @staticmethod
    def _reply(body, status=200):
        return request.make_json_response(body, status=status)
