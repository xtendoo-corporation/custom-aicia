from odoo import api, models


class AccountAnalyticAccount(models.Model):
    _inherit = "account.analytic.account"

    @api.depends("work_group_id", "responsible_id")
    @api.depends_context("uid")
    def _compute_user_can_edit(self):
        super()._compute_user_can_edit()
        user = self.env.user
        # These profiles already have full access in the analytic record rules.
        full_access = user._is_superuser() or any(
            user.has_group(group)
            for group in (
                "base.group_system",
                "portal_requests.group_director_manager",
                "portal_requests.group_director_investigation_and_development",
                "portal_requests.group_intern_partner_responsible",
                "portal_requests.group_personnel_purchase_responsible",
            )
        )
        if full_access:
            for account in self:
                account.user_can_edit = True
