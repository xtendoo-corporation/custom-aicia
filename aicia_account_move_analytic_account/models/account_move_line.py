# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import logging

from odoo import api, models

_logger = logging.getLogger(__name__)


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if "move_id" in vals and "analytic_distribution" not in vals:
                move = self.env["account.move"].browse(vals["move_id"])
                if (
                    move.exists()
                    and move.analytic_distribution
                    and vals.get("display_type", "product") == "product"
                ):
                    # Counterpart and tax lines must not cancel the analytic amount.
                    vals["analytic_distribution"] = move.analytic_distribution
                    _logger.info(
                        "Copiando distribución analítica %s a nueva línea",
                        move.analytic_distribution,
                    )

        lines = super().create(vals_list)

        for line in lines:
            if (
                not line.analytic_distribution
                and line.move_id
                and line.move_id.analytic_distribution
                and line.display_type == "product"
            ):
                line.analytic_distribution = line.move_id.analytic_distribution
                _logger.info(
                    "Copiando distribución analítica post-create: %s",
                    line.move_id.analytic_distribution,
                )

        return lines

    @api.depends("move_id.analytic_distribution")
    def _compute_analytic_distribution(self):
        header_lines = self.filtered(
            lambda line: (
                line.display_type == "product" and line.move_id.analytic_distribution
            )
        )
        for line in header_lines:
            line.analytic_distribution = line.move_id.analytic_distribution
        super(AccountMoveLine, self - header_lines)._compute_analytic_distribution()
