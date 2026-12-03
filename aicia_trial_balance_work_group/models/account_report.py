# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import models


class AccountReport(models.Model):
    _inherit = "account.report"

    def _get_report_query(self, options, date_scope, domain=None):
        query = super()._get_report_query(options, date_scope, domain=domain)
        work_group_id = options.get("work_group_id")
        if work_group_id is not None:
            handler = self.env["account.trial.balance.report.handler"]
            query.add_where(handler._get_work_group_sql(work_group_id))
        return query
