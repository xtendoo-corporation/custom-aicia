from odoo import api, fields, models


class AccountAnalyticAccount(models.Model):
    _inherit = "account.analytic.account"

    @api.depends_context("uid", "company", "allowed_company_ids", "cash_to_date")
    def _compute_cash_balances(self):
        super()._compute_cash_balances()
        user = self.env.user
        hidden = user.has_group("portal_requests.group_administrative") and not (
            user.has_group("portal_requests.group_secretary")
        )
        internal = user.has_group("base.group_user")
        global_access = self.env["portal.work.group"]._sees_all_work_groups(user)
        for account in self:
            visible = not hidden and (
                internal
                or global_access
                or account.responsible_id == user
                or account.work_group_id.equip_boss == user
            )
            if not visible:
                for name in ("cash_available", "cash_receivable", "cash_payable"):
                    account[name] = 0

    @api.model
    def _invalidate_cash_balances(self):
        super()._invalidate_cash_balances()
        self.env["portal.hr.expensive.request"].invalidate_model(
            [
                "project_credit",
                "group_credit",
                "project_receivable",
                "project_payable",
            ]
        )
        self.env["portal.work.group"].invalidate_model(
            [
                "cash_available",
                "cash_receivable",
                "cash_payable",
            ]
        )


class ExpenseRequest(models.Model):
    _inherit = "portal.hr.expensive.request"

    project_credit = fields.Float(string="Saldo disponible del proyecto")
    group_credit = fields.Float(string="Saldo disponible del grupo")
    project_receivable = fields.Monetary(
        related="project.cash_receivable",
        string="Pendiente de cobro (neto AICIA)",
    )
    project_payable = fields.Monetary(
        related="project.cash_payable",
        string="Pendiente de pago (sin IVA)",
    )

    @api.depends("project", "project.cash_available")
    def _compute_project_credit(self):
        for request in self:
            request.project_credit = request.project.cash_available

    @api.depends("work_group_id", "work_group_id.cash_available")
    def _compute_group_credit(self):
        for request in self:
            request.group_credit = request.work_group_id.cash_available

    def _get_balance_work_group(self):
        self.ensure_one()
        return self.work_group_id.cash_available


class WorkGroup(models.Model):
    _inherit = "portal.work.group"

    cash_currency_id = fields.Many2one(
        "res.currency",
        compute="_compute_cash_totals",
        compute_sudo=True,
    )
    cash_available = fields.Monetary(
        string="Saldo disponible",
        currency_field="cash_currency_id",
        compute="_compute_cash_totals",
        compute_sudo=True,
    )
    cash_receivable = fields.Monetary(
        string="Pendiente de cobro (neto AICIA)",
        currency_field="cash_currency_id",
        compute="_compute_cash_totals",
        compute_sudo=True,
    )
    cash_payable = fields.Monetary(
        string="Pendiente de pago (sin IVA)",
        currency_field="cash_currency_id",
        compute="_compute_cash_totals",
        compute_sudo=True,
    )

    @api.depends_context("company", "allowed_company_ids", "cash_to_date")
    def _compute_cash_totals(self):
        accounts = self.env["account.analytic.account"].search(
            [
                ("work_group_id", "in", self.ids),
                ("company_id", "in", [False, *self.env.companies.ids]),
            ]
        )
        date = fields.Date.to_date(self.env.context.get("cash_to_date"))
        date = date or fields.Date.context_today(self)
        for group in self:
            group.cash_currency_id = self.env.company.currency_id
            projects = accounts.filtered(
                lambda account, current=group: account.work_group_id == current
            )
            for name in ("cash_available", "cash_receivable", "cash_payable"):
                group[name] = sum(
                    (account.company_id or self.env.company).currency_id._convert(
                        account[name],
                        group.cash_currency_id,
                        account.company_id or self.env.company,
                        date,
                    )
                    for account in projects
                )


class ApprovalType(models.Model):
    _inherit = "type.approval"

    def _compute_count_unapproved(self):
        for approval_type in self:
            approval_type.count_unapproved = self.env["document.approval"].search_count(
                [
                    ("type_id", "=", approval_type.id),
                    ("status", "not in", ("approve", "rejected")),
                ]
            )


class ProjectCashService(models.AbstractModel):
    _inherit = "aicia.project.cash.service"

    def _pending(self):
        yield from super()._pending()
        _start, end = self._dates()
        invoices = self.env["account.move"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("state", "=", "posted"),
                ("employee_transfer_move_id", "!=", False),
                ("date", "<=", end),
            ]
            + self._move_domain()
        )
        for invoice in invoices:
            transfer = invoice.employee_transfer_move_id
            if transfer.state != "posted" or transfer.date > end:
                continue
            debt = transfer.line_ids.filtered(
                lambda line: (
                    line.balance < 0
                    and line.account_id.account_type == "liability_payable"
                )
            )
            gross = -sum(debt.mapped("balance"))
            pending = sum(
                max(
                    abs(line.balance)
                    - sum(
                        partial.amount
                        for partial in (
                            line.matched_debit_ids | line.matched_credit_ids
                        )
                        if partial.max_date <= end
                    ),
                    0,
                )
                for line in debt
            )
            for payment in transfer.reconciled_payment_ids.filtered(
                lambda pay: (
                    not pay.move_id
                    and pay.state in ("in_process", "paid")
                    and pay.date <= end
                )
            ):
                total = sum(
                    amount for _move, _line, amount in self._payment_documents(payment)
                )
                if total:
                    pending -= (
                        abs(payment.amount_company_currency_signed) * gross / total
                    )
            pending = max(pending, 0)
            ratio = pending / gross if gross else 0
            for project_id, amounts in self._invoice_amounts(invoice).items():
                yield project_id, "cash_payable", amounts["base_amount"] * ratio
