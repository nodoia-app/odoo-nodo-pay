from odoo import models


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    def _nodo_return_url(self):
        """ Override of `payment_nodo_pay`: at the table, the customer stays on Nodo's "paid" screen.
        The order is closed at the till by Nodo's notice, not by the customer coming back. """
        if self.pos_order_id:
            return None
        return super()._nodo_return_url()
