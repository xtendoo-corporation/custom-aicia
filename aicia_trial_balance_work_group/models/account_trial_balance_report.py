# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import _, models


class AccountTrialBalanceReportHandler(models.AbstractModel):
    _inherit = "account.trial.balance.report.handler"

    def _custom_options_initializer(self, report, options, previous_options=None):
        super()._custom_options_initializer(
            report, options, previous_options=previous_options
        )
        options["buttons"].append(
            {
                "name": _("Grupo de trabajo"),
                "sequence": 30,
                "action": "action_open_work_group_wizard",
                "always_show": True,
            }
        )

    def action_open_work_group_wizard(self, options):
        """Open the wizard that selects a work group for the trial balance."""
        form = self.env.ref(
            "aicia_trial_balance_work_group.view_trial_balance_work_group_wizard_form"
        )
        return {
            "name": _("Filtrar por grupo de trabajo"),
            "type": "ir.actions.act_window",
            "res_model": "aicia.trial.balance.work.group.wizard",
            "view_mode": "form",
            "views": [(form.id, "form")],
            "target": "new",
            "context": {
                **self.env.context,
                "work_group_report_options": options,
            },
        }
