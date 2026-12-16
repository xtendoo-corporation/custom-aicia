# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import api, fields, models


class AccountMove(models.Model):
    _inherit = "account.move"

    analytic_distribution = fields.Json()

    analytic_precision = fields.Integer(
        store=False,
        default=lambda self: self.env["decimal.precision"].precision_get(
            "Percentage Analytic"
        ),
    )

    work_group_id = fields.Many2one(
        compute="_compute_work_group_id",
        comodel_name="portal.work.group",
        string="Grupo de Trabajo",
        store=False,
        compute_sudo=True,
    )

    @api.depends("analytic_distribution")
    def _compute_work_group_id(self):
        for record in self:
            record.work_group_id = False

    @api.onchange("analytic_distribution")
    def _onchange_analytic_distribution(self):
        """Aplica la cabecera también a las líneas de factura aún sin guardar."""
        # Solo las líneas de producto: ver AccountMoveLine.create.
        product_lines = (self.line_ids | self.invoice_line_ids).filtered(
            lambda line: line.display_type == "product"
        )
        for line in product_lines:
            line.analytic_distribution = self.analytic_distribution or False

    def write(self, vals):
        """Propaga los cambios de cabecera a las líneas persistidas."""
        res = super().write(vals)

        # Si se actualiza analytic_distribution en la cabecera, propagarlo a las líneas
        if "analytic_distribution" in vals:
            for record in self:
                if record.line_ids:
                    record.line_ids.filtered(
                        lambda l: l.display_type == "product"
                    ).write({"analytic_distribution": vals["analytic_distribution"]})

        return res
