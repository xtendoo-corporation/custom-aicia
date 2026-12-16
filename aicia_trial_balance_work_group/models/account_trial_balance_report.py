# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import _, api, models


class AccountTrialBalanceReportHandler(models.AbstractModel):
    _inherit = "account.trial.balance.report.handler"

    def _custom_options_initializer(self, report, options, previous_options=None):
        super()._custom_options_initializer(
            report, options, previous_options=previous_options
        )
        work_group = self._get_work_group_from_options(options, previous_options or {})
        options["work_group_id"] = work_group.id or None
        options["buttons"].append(
            {
                "name": self._get_work_group_button_name(work_group),
                "sequence": 30,
                "action": "action_open_work_group_wizard",
                "always_show": True,
            }
        )

    @api.model
    def _get_work_group_from_options(self, options, previous_options):
        """Work group set by the wizard, only while its accounts are the filter."""
        group_id = previous_options.get("work_group_id")
        work_group = self.env["portal.work.group"].browse(int(group_id or 0)).exists()
        if not work_group:
            return work_group
        group_account_ids = (
            self.env["account.analytic.account"]
            .with_context(active_test=False)
            .search([("work_group_id", "=", work_group.id)])
            .ids
        )
        if set(options.get("analytic_accounts", [])) != set(group_account_ids):
            return self.env["portal.work.group"]
        return work_group

    @api.model
    def _get_work_group_button_name(self, work_group):
        if work_group:
            return _("Grupo de trabajo: %s", work_group.name)
        return _("Grupo de trabajo")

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
