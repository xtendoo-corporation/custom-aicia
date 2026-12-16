# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import _, fields, models
from odoo.exceptions import UserError


class AiciaTrialBalanceWorkGroupWizard(models.TransientModel):
    _name = "aicia.trial.balance.work.group.wizard"
    _description = "Balance de comprobación por grupo de trabajo"

    work_group_id = fields.Many2one(
        comodel_name="portal.work.group",
        string="Grupo de trabajo",
        required=True,
    )

    def action_apply(self):
        """Reopen the trial balance with the group's analytic accounts preselected."""
        self.ensure_one()
        if not self.env.user.has_group("analytic.group_analytic_accounting"):
            raise UserError(
                _("Necesita permiso de contabilidad analítica para filtrar por grupo.")
            )
        analytic_accounts = self._get_analytic_accounts()
        if not analytic_accounts:
            raise UserError(
                _(
                    "El grupo «%s» no tiene cuentas analíticas asignadas.",
                    self.work_group_id.name,
                )
            )
        report_options = self.env.context["work_group_report_options"]
        return {
            "type": "ir.actions.client",
            "tag": "account_report",
            "context": {"report_id": report_options["report_id"]},
            "params": {
                "options": {
                    **report_options,
                    "analytic_accounts": analytic_accounts.ids,
                    "work_group_id": self.work_group_id.id,
                },
                "ignore_session": True,
            },
        }

    def _get_analytic_accounts(self):
        """Analytic accounts of the selected group, including archived ones."""
        return (
            self.env["account.analytic.account"]
            .with_context(active_test=False)
            .search([("work_group_id", "=", self.work_group_id.id)])
        )
