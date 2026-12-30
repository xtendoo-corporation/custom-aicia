from odoo import fields, models


class AccountMove(models.Model):
    _inherit = "account.move"

    aicia_legacy_invoice = fields.Char(
        string="Factura ICA win", readonly=True, copy=False, index="btree_not_null",
        help="Año y número interno de la factura en el sistema anterior.")
    aicia_legacy_state = fields.Selection(
        [("pending", "Pendiente"), ("settled", "Liquidada"), ("cancelled", "Anulada")],
        string="Estado en ICA win", readonly=True, copy=False)
