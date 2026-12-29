from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    debt_transfer_account_id = fields.Many2one(
        related="company_id.debt_transfer_account_id",
        readonly=False,
    )
