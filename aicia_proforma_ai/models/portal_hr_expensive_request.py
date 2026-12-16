from odoo import models


class PortalHrExpensiveRequest(models.Model):
    _inherit = "portal.hr.expensive.request"

    def _create_proforma_purchase_order(self):
        """Tras crear y confirmar el pedido, encola el análisis de la proforma.

        El análisis es asíncrono: la aprobación no espera a la IA y un fallo de
        la IA nunca la deshace.
        """
        order = super()._create_proforma_purchase_order()
        order.sudo()._proforma_ai_enqueue()
        return order
