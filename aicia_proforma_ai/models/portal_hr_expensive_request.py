from odoo import models


class PortalHrExpensiveRequest(models.Model):
    _inherit = "portal.hr.expensive.request"

    def _proforma_prepare_order(self, order):
        """Antes de confirmar el pedido, la IA lee la proforma adjunta y vuelca
        en él proveedor, líneas y precios. Un fallo de la IA nunca deshace la
        aprobación: el pedido se confirma con los datos aprobados."""
        super()._proforma_prepare_order(order)
        order.sudo()._proforma_ai_prepare()
