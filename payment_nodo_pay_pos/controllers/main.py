from datetime import timedelta

from odoo import fields, http
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.http import request

from odoo.addons.payment.controllers.post_processing import PaymentPostProcessing
from odoo.addons.pos_online_payment.controllers.payment_portal import PaymentPortal

# A charge on the Nodo page stays open 60 minutes: reuse it for a second scan only well before that.
REUSE_MINUTES = 45


class NodoPayPosPortal(PaymentPortal):

    @http.route()
    def pos_order_pay(self, pos_order_id, access_token=None, exit_route=None):
        """ Override of `pos_online_payment`: when Nodo Pay is the only way to pay this order online,
        the QR on the POS screen opens the Nodo payment page straight away, without Odoo's page to
        choose a payment method. In any other case, Odoo's own page as before. """
        direct = self._nodo_pay_direct(pos_order_id, access_token, exit_route)
        if direct:
            return direct
        return super().pos_order_pay(pos_order_id, access_token=access_token, exit_route=exit_route)

    def _nodo_pay_direct(self, pos_order_id, access_token, exit_route):
        """ The redirect to the Nodo page of this order, or None to show Odoo's page. """
        try:
            order_sudo = self._check_order_access(pos_order_id, access_token)
            self._ensure_session_open(order_sudo)
        except (AccessError, ValidationError):
            return None  # Odoo's page shows the error.

        user_sudo = request.env.user
        if not order_sudo.partner_id:
            user_sudo = order_sudo.company_id._get_public_user()
        partner_sudo = order_sudo.partner_id or self._get_partner_sudo(user_sudo)
        currency = order_sudo.currency_id
        if not partner_sudo or not currency.active:
            return None
        amount = self._get_amount_to_pay(order_sudo)
        if not self._is_valid_amount(amount, currency):
            return None
        providers_sudo = self._get_allowed_providers_sudo(order_sudo, partner_sudo.id, amount)
        if len(providers_sudo) != 1 or providers_sudo.code != 'nodo_pay':
            return None
        method_sudo = providers_sudo.payment_method_ids.filtered(lambda m: m.code == 'nodo_pay')[:1]
        if not method_sudo:
            return None

        # The same QR scanned again, or the page reloaded: the same charge while it is open.
        recent_sudo = request.env['payment.transaction'].sudo().search([
            ('pos_order_id', '=', order_sudo.id),
            ('provider_id', '=', providers_sudo.id),
            ('state', 'in', ('draft', 'pending')),
            ('nodo_pay_url', '!=', False),
            ('create_date', '>=', fields.Datetime.now() - timedelta(minutes=REUSE_MINUTES)),
        ], order='id desc', limit=1)
        if recent_sudo and currency.compare_amounts(recent_sudo.amount, amount) == 0:
            PaymentPostProcessing.monitor_transaction(recent_sudo)
            return request.redirect(recent_sudo.nodo_pay_url, local=False)

        try:
            tx_sudo = self._create_transaction(
                provider_id=providers_sudo.id,
                payment_method_id=method_sudo.id,
                token_id=None,
                amount=amount,
                currency_id=currency.id,
                partner_id=partner_sudo.id,
                flow='redirect',
                tokenization_requested=False,
                landing_route='',
                reference_prefix=None,  # Computed from pos_order_id, as in pos_online_payment.
                custom_create_values={'pos_order_id': order_sudo.id, 'tokenize': False},
            )
            tx_sudo.landing_route = self._get_landing_route(
                order_sudo.id, access_token, exit_route=exit_route, tx_id=tx_sudo.id
            )
            # Creates the Nodo charge (payment_nodo_pay) and keeps its payment page on the transaction.
            tx_sudo._get_processing_values()
        except (UserError, ValidationError):
            return None  # Odoo's page, where the customer sees what went wrong.
        if not tx_sudo.nodo_pay_url:
            return None
        return request.redirect(tx_sudo.nodo_pay_url, local=False)
