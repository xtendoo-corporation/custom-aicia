# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from collections import defaultdict

from odoo import _, api, models
from odoo.tools import SQL

# Valor del filtro que selecciona los apuntes que no pertenecen a ningún grupo.
WORK_GROUP_UNASSIGNED = 0
# Un apunte cuenta como asignado a un grupo solo si su reparto suma el 100%.
FULL_DISTRIBUTION_MIN = 99.99
FULL_DISTRIBUTION_MAX = 100.01


class AccountTrialBalanceReportHandler(models.AbstractModel):
    _inherit = "account.trial.balance.report.handler"

    def _custom_options_initializer(self, report, options, previous_options=None):
        super()._custom_options_initializer(
            report, options, previous_options=previous_options
        )
        previous_options = previous_options or {}
        options["work_group_id"] = self._get_selected_work_group_id(previous_options)
        options["work_group_options"] = self._get_work_group_options()

    @api.model
    def _get_selected_work_group_id(self, previous_options):
        value = previous_options.get("work_group_id")
        if value in (None, ""):
            return None
        return int(value)

    @api.model
    def _get_work_group_options(self):
        groups = self.env["portal.work.group"].search([], order="name")
        return [[WORK_GROUP_UNASSIGNED, _("Sin grupo")]] + [
            [group.id, group.name] for group in groups
        ]

    @api.model
    def _get_work_group_sql(self, work_group_id):
        """Select one work group bucket from account.move.line."""
        account_ids_by_group = self._get_analytic_account_ids_by_work_group()
        if work_group_id == WORK_GROUP_UNASSIGNED:
            if not account_ids_by_group:
                return SQL("TRUE")
            assigned_conditions = [
                self._get_work_group_line_condition(account_ids)
                for account_ids in account_ids_by_group.values()
            ]
            return SQL(
                "NOT (%s)",
                SQL(" OR ").join(
                    SQL("(%s)", condition) for condition in assigned_conditions
                ),
            )
        return self._get_work_group_line_condition(
            account_ids_by_group.get(work_group_id, [])
        )

    @api.model
    def _get_analytic_account_ids_by_work_group(self):
        analytic_accounts = (
            self.env["account.analytic.account"]
            .with_context(active_test=False)
            .search(
                [("work_group_id", "!=", False)],
            )
        )
        account_ids_by_group = defaultdict(list)
        for analytic_account in analytic_accounts:
            account_ids_by_group[analytic_account.work_group_id.id].append(
                analytic_account.id
            )
        return account_ids_by_group

    @api.model
    def _get_work_group_line_condition(self, account_ids):
        """Select lines fully distributed among the given analytic accounts."""
        if not account_ids:
            return SQL("FALSE")
        account_keys = tuple(str(account_id) for account_id in account_ids)
        return SQL(
            """
            (
                SELECT COALESCE(SUM(distribution.value::numeric), 0)
                FROM jsonb_each_text(
                    account_move_line.analytic_distribution
                ) AS distribution
            ) BETWEEN %(min_percentage)s AND %(max_percentage)s
            AND NOT EXISTS (
                SELECT 1
                FROM jsonb_object_keys(
                    account_move_line.analytic_distribution
                ) AS account_key
                WHERE account_key NOT IN %(account_keys)s
            )
            """,
            min_percentage=FULL_DISTRIBUTION_MIN,
            max_percentage=FULL_DISTRIBUTION_MAX,
            account_keys=account_keys,
        )
