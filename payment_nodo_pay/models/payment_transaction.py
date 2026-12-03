import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlparse

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.payment_nodo_pay import const


_logger = logging.getLogger(__name__)

# A payment of the exact amount up to 30 minutes after expiry still belongs to the charge.
GRACE = timedelta(minutes=30)


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    # The Nodo payment page of this transaction's charge: the POS QR opens it straight away,
    # and scanning the QR again reuses it while it is open (see payment_nodo_pay_pos).
    nodo_pay_url = fields.Char(string="Nodo payment page", readonly=True, copy=False)

    # === CHECKOUT === #

    def _get_specific_rendering_values(self, processing_values):
        """ Override of `payment` to create the Nodo charge and redirect to its payment page.

        Note: self.ensure_one() from `_get_rendering_values`.
        """
        res = super()._get_specific_rendering_values(processing_values)
        if self.provider_code != 'nodo_pay':
            return res
        charge = self._nodo_create_charge()
        return {'api_url': charge['pay_url']}

    def _nodo_return_url(self):
        """ Where the Nodo page takes the customer after paying, by itself: Odoo's payment status
        page. None keeps the customer on Nodo's "paid" screen.

        :return: The URL, or None.
        :rtype: str
        """
        self.ensure_one()
        return f"{self.provider_id.get_base_url().rstrip('/')}/payment/status"

    def _nodo_create_charge(self):
        """ Create the charge for this transaction (amount, currency and reference).

        :return: The charge returned by the API.
        :rtype: dict
        """
        self.ensure_one()
        if self.currency_id.name not in const.SUPPORTED_CURRENCIES:
            raise ValidationError(_("Nodo Pay works with USD, EUR or DOP."))

        reference = re.sub(r'[^\x20-\x7E]', '', self.reference or '')[:64]
        note = f"{self.reference} - {self.company_id.name or ''}".strip(' -')[:140]
        db_uuid = self.env['ir.config_parameter'].sudo().get_param('database.uuid', '')
        idempotency_key = 'odoo-' + hashlib.sha256(f'{db_uuid}:{self.id}'.encode()).hexdigest()[:40]
        payload = {
            'amount': f'{self.amount:.2f}',
            'currency': self.currency_id.name,
            'reference': reference,
            'note': note,
            'asset': 'usdt_tron',
        }
        return_url = self._nodo_return_url()
        if return_url and self._nodo_safe_url(return_url):
            payload['return_url'] = return_url
        try:
            data = self.provider_id._nodo_make_request(
                '/charges', payload=payload, idempotency_key=idempotency_key
            )
        except ValidationError as error:
            # The customer sees the readable part only.
            raise ValidationError(str(error).split(' (nodo_error:')[0])

        charge = data.get('charge') or {}
        pay_url = charge.get('pay_url') or ''
        if not charge.get('id') or not self._nodo_safe_url(pay_url):
            raise ValidationError(_("Nodo Pay: the request could not be completed."))
        self.provider_reference = charge['id']
        self.nodo_pay_url = pay_url
        return charge

    def _nodo_note_shortfall(self, charge):
        """ The customer sent a little less and the rest was too small for any network to carry:
        the charge counts as paid; say so on the order or invoice. """
        try:
            received = float(charge.get('amount_received'))
            asked = float(charge.get('usd_amount'))
        except (TypeError, ValueError):
            return
        if asked - received >= 0.01:
            self._log_message_on_linked_documents(_(
                "Nodo Pay: the customer sent %(received).2f of %(asked).2f USD. The rest was too small "
                "to send on any network, so the charge counts as paid.",
                received=received, asked=asked,
            ))

    @api.model
    def _nodo_safe_url(self, url):
        parsed = urlparse(url or '')
        if parsed.scheme == 'https' and parsed.hostname:
            return True
        return parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1')

    # === NOTIFICATIONS === #

    def _get_tx_from_notification_data(self, provider_code, notification_data):
        """ Override of `payment` to find the transaction of a Nodo charge.

        :param dict notification_data: A Nodo charge (`id`, `reference`, …).
        """
        tx = super()._get_tx_from_notification_data(provider_code, notification_data)
        if provider_code != 'nodo_pay' or len(tx) == 1:
            return tx

        charge_id = notification_data.get('id')
        if charge_id:
            tx = self.search(
                [('provider_code', '=', 'nodo_pay'), ('provider_reference', '=', charge_id)],
                limit=1,
            )
        reference = notification_data.get('reference')
        if not tx and reference:
            # The charge id may never have been stored (lost response): match the reference.
            tx = self.search(
                [('provider_code', '=', 'nodo_pay'), ('reference', '=', reference),
                 ('provider_reference', 'in', (False, ''))],
                limit=1,
            )
        if not tx:
            raise ValidationError("Nodo Pay: " + _("No transaction found for this charge."))
        return tx

    def _process_notification_data(self, notification_data):
        """ Override of `payment` to update the transaction from the Nodo charge.

        The notice is only a hint: the state always comes from the API itself, asked with the
        store's own key (`GET /charges/{id}`).

        Note: self.ensure_one() from `_process_notification_data`.
        """
        super()._process_notification_data(notification_data)
        if self.provider_code != 'nodo_pay':
            return

        charge_id = notification_data.get('id') or self.provider_reference
        if not charge_id:
            raise ValidationError("Nodo Pay: " + _("Received data with missing charge id."))

        verified = self.provider_id._nodo_make_request(
            f'/charges/{quote(str(charge_id), safe="")}', method='GET'
        ).get('charge') or {}
        if verified.get('id') != charge_id:
            raise ValidationError("Nodo Pay: " + _("The API did not confirm this charge."))
        if self.provider_reference and self.provider_reference != charge_id:
            raise ValidationError("Nodo Pay: " + _("This charge belongs to another transaction."))
        self.provider_reference = charge_id

        status = verified.get('status')
        if status in const.STATUS_MAPPING['done']:
            same_currency = (verified.get('currency') or '').upper() == self.currency_id.name
            try:
                paid_amount = float(verified.get('amount'))
            except (TypeError, ValueError):
                paid_amount = None
            if not same_currency or paid_amount is None or \
                    self.currency_id.compare_amounts(paid_amount, self.amount) != 0:
                _logger.warning("Nodo Pay: amount or currency mismatch for %s", self.reference)
                self._set_error(_("Nodo Pay: the paid amount does not match this order. "
                                  "Check it before shipping."))
                return
            # A confirmed payment always wins, even over an earlier cancellation.
            # `_set_done` returns the transactions it moved: the note is written once.
            if self._set_done(extra_allowed_states=('cancel',)):
                self._nodo_note_shortfall(verified)
        elif status in const.STATUS_MAPPING['pending']:
            self._set_pending()
        elif status in const.STATUS_MAPPING['cancel']:
            if self._nodo_past_grace(verified.get('expires_at')):
                self._set_canceled(state_message=_(
                    "Nodo Pay: the payment request expired without payment. The customer can "
                    "pay again."
                ))
            else:
                self._set_pending()
        else:
            _logger.warning("Nodo Pay: unknown status %s for %s", status, self.reference)

    @api.model
    def _nodo_past_grace(self, expires_at):
        """ True once expiry + 30 minutes has passed (or when the expiry is unknown). A test
        database may shorten the 30 minutes with the system parameter
        `payment_nodo_pay.grace_minutes`. """
        if not expires_at:
            return True
        try:
            moment = datetime.fromisoformat(str(expires_at).replace('Z', '+00:00'))
        except ValueError:
            return True
        grace = GRACE
        param = self.env['ir.config_parameter'].sudo().get_param('payment_nodo_pay.grace_minutes')
        if param and str(param).isdigit():
            grace = timedelta(minutes=int(param))
        return datetime.now(timezone.utc) >= moment + grace

    def _nodo_post_process_now(self):
        """ Run Odoo's post-processing right away for confirmed payments. With Nodo the customer
        stays on the Nodo payment page and never comes back to Odoo's status page, so without
        this the order, invoice or POS payment would wait for Odoo's 10-minute cron. """
        to_process = self.filtered(lambda t: t.state in ('authorized', 'done') and not t.is_post_processed)
        if not to_process:
            return
        try:
            to_process._cron_post_process()
        except Exception:  # Odoo's cron retries later; never lose the payment state.
            _logger.exception("Nodo Pay: post-processing of %s will be retried", to_process.mapped('reference'))

    # === SCHEDULED CHECK === #

    @api.model
    def _cron_nodo_check_pending(self):
        """ Every 10 minutes: ask the API about recent open Nodo transactions. It catches lost
        notices and closes expired payment requests. """
        since = fields.Datetime.now() - timedelta(days=2)
        txs = self.search([
            ('provider_code', '=', 'nodo_pay'),
            ('state', 'in', ('draft', 'pending')),
            ('provider_reference', '!=', False),
            ('create_date', '>=', since),
        ], limit=50)
        for tx in txs:
            try:
                tx._process_notification_data({'id': tx.provider_reference})
            except ValidationError as error:
                _logger.info("Nodo Pay: check of %s skipped: %s", tx.reference, error)
        txs._nodo_post_process_now()
