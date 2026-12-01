from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ResCompany(models.Model):
    _inherit = "res.company"

    project_cash_start_date = fields.Date(
        string="Inicio del saldo disponible",
        help="Opcional. Sin fecha se parte de cero y se incluyen todos los cobros "
        "y pagos registrados. Con fecha se incluyen los movimientos desde el arranque.",
    )
    project_cash_receiver_id = fields.Many2one(
        "account.analytic.account",
        string="Proyecto [0] AICIA",
        check_company=True,
    )

    @api.constrains("project_cash_start_date", "project_cash_receiver_id")
    def _check_cash_configuration(self):
        for company in self:
            if company.project_cash_start_date and not company.project_cash_receiver_id:
                raise ValidationError(_("Seleccione el proyecto receptor [0] AICIA."))

    def write(self, vals):
        result = super().write(vals)
        if {"project_cash_start_date", "project_cash_receiver_id"} & vals.keys():
            self.env["account.analytic.account"]._invalidate_cash_balances()
        return result


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    project_cash_start_date = fields.Date(
        related="company_id.project_cash_start_date",
        readonly=False,
    )
    project_cash_receiver_id = fields.Many2one(
        related="company_id.project_cash_receiver_id",
        readonly=False,
    )
