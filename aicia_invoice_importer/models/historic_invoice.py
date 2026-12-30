from odoo import fields, models


class AiciaHistoricInvoice(models.Model):
    """Factura del sistema anterior, solo de consulta: no genera contabilidad."""

    _name = "aicia.historic.invoice"
    _description = "Factura histórica"
    _order = "date desc, id desc"
    _rec_name = "number"

    kind = fields.Selection(
        [("customer", "Cliente"), ("supplier", "Proveedor")], string="Tipo",
        required=True, readonly=True)
    year = fields.Integer(string="Año", required=True, readonly=True, aggregator=None)
    legacy_id = fields.Integer(string="Id. ICA win", required=True, readonly=True, aggregator=None)
    number = fields.Char(string="Número", readonly=True, index="trigram")
    date = fields.Date(string="Fecha", readonly=True, index=True)
    partner_name = fields.Char(string="Cliente / Proveedor", readonly=True, index="trigram")
    partner_vat = fields.Char(string="NIF", readonly=True, index="trigram")
    partner_id = fields.Many2one("res.partner", string="Contacto", readonly=True, index="btree_not_null")
    description = fields.Char(string="Concepto", readonly=True)
    amount_untaxed = fields.Monetary(string="Base", readonly=True)
    amount_tax = fields.Monetary(string="IVA", readonly=True)
    amount_total = fields.Monetary(string="Total", readonly=True)
    state = fields.Selection(
        [("pending", "Pendiente"), ("settled", "Liquidada"), ("cancelled", "Anulada")],
        string="Estado", required=True, readonly=True, index=True)
    company_id = fields.Many2one(
        "res.company", string="Compañía", required=True, readonly=True,
        default=lambda self: self.env.company)
    currency_id = fields.Many2one(related="company_id.currency_id")

    _legacy_unique = models.Constraint(
        "unique(company_id, kind, year, legacy_id)", "La factura ya está cargada.")


class ResPartner(models.Model):
    _inherit = "res.partner"

    historic_invoice_count = fields.Integer(
        string="Facturas históricas", compute="_compute_historic_invoice_count",
        groups="account.group_account_invoice")

    def _compute_historic_invoice_count(self):
        counts = dict(self.env["aicia.historic.invoice"]._read_group(
            [("partner_id", "in", self.ids)], ["partner_id"], ["__count"]))
        for partner in self:
            partner.historic_invoice_count = counts.get(partner, 0)

    def action_view_historic_invoices(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "aicia_invoice_importer.action_historic_invoice")
        action["domain"] = [("partner_id", "=", self.id)]
        return action
