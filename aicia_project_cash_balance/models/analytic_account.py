from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

CASH_FIELDS = ["cash_available", "cash_receivable", "cash_payable"]
CASH_STATUS_FIELDS = ["cash_status", "cash_start_date"]


class AccountAnalyticAccount(models.Model):
    _inherit = "account.analytic.account"

    cash_status = fields.Selection(
        [
            ("unconfigured", "Pendiente de activar"),
            ("before_start", "Consulta anterior al arranque"),
            ("active", "Activo"),
        ],
        string="Estado del disponible",
        compute="_compute_cash_status",
    )
    cash_start_date = fields.Date(
        string="Disponible desde",
        compute="_compute_cash_status",
    )

    @api.depends(
        "company_id",
        "company_id.project_cash_start_date",
        "company_id.project_cash_receiver_id",
    )
    @api.depends_context("company", "allowed_company_ids", "cash_to_date")
    def _compute_cash_status(self):
        for account in self:
            company = account.company_id or self.env.company
            start, end = (
                self.env["aicia.project.cash.service"].with_company(company)._dates()
            )
            account.cash_start_date = start
            if not start or not company.project_cash_receiver_id:
                account.cash_status = "unconfigured"
            elif end < start:
                account.cash_status = "before_start"
            else:
                account.cash_status = "active"

    cash_retention_percentage = fields.Float(
        string="Retención AICIA (%)",
        default=10,
        groups="account.group_account_user",
        help="Solo ingresos. Un reparto explícito hacia [0] sustituye este porcentaje.",
    )
    cash_available = fields.Monetary(
        string="Saldo disponible",
        compute="_compute_cash_balances",
        compute_sudo=True,
    )
    cash_receivable = fields.Monetary(
        string="Pendiente de cobro (neto AICIA)",
        compute="_compute_cash_balances",
        compute_sudo=True,
    )
    cash_payable = fields.Monetary(
        string="Pendiente de pago (sin IVA)",
        compute="_compute_cash_balances",
        compute_sudo=True,
    )

    @api.constrains("cash_retention_percentage")
    def _check_cash_retention(self):
        if any(not 0 <= a.cash_retention_percentage <= 100 for a in self):
            raise ValidationError(_("La retención debe estar entre 0 y 100 %."))

    @api.model
    def _invalidate_cash_balances(self):
        self.invalidate_model(CASH_FIELDS + CASH_STATUS_FIELDS)
        self.env["account.payment"].invalidate_model(["cash_analytic_distribution"])

    @api.depends_context("company", "allowed_company_ids", "cash_to_date")
    def _compute_cash_balances(self):
        for company, accounts in self.grouped("company_id").items():
            company = company or self.env.company
            totals = (
                self.env["aicia.project.cash.service"].with_company(company).totals()
            )
            for account in accounts:
                values = totals.get(account.id, {})
                for field in CASH_FIELDS:
                    account[field] = values.get(field, 0.0)

    def write(self, vals):
        result = super().write(vals)
        if {"cash_retention_percentage", "company_id", "plan_id"} & vals.keys():
            self._invalidate_cash_balances()
        return result

    def action_cash_detail(self):
        self.ensure_one()
        if self.cash_status == "unconfigured":
            raise UserError(
                _(
                    "El saldo disponible está pendiente de activar. Configure la fecha "
                    "de arranque y el proyecto receptor en Ajustes > Disponible AICIA."
                )
            )
        if self.cash_status == "before_start":
            raise UserError(
                _("La fecha de consulta es anterior al arranque del saldo disponible.")
            )
        events = (
            self.env["aicia.project.cash.service"]
            .with_company(self.company_id or self.env.company)
            .events()
        )
        lines = [event for event in events if event["project_id"] == self.id]
        # Snapshot of sources; no second ledger and no duplicate cash entries.
        detail = self.env["aicia.project.cash.detail"].create(lines)
        return {
            "name": _("Movimientos del disponible"),
            "type": "ir.actions.act_window",
            "res_model": "aicia.project.cash.detail",
            "view_mode": "list",
            "domain": [("id", "in", detail.ids)],
        }


class ProjectCashDetail(models.TransientModel):
    _name = "aicia.project.cash.detail"
    _description = "Detalle del disponible a fecha de consulta"
    _order = "date, id"

    project_id = fields.Many2one("account.analytic.account", readonly=True)
    date = fields.Date(readonly=True)
    name = fields.Char(readonly=True)
    company_id = fields.Many2one("res.company", readonly=True)
    currency_id = fields.Many2one(related="company_id.currency_id")
    payment_id = fields.Many2one("account.payment", readonly=True)
    move_id = fields.Many2one("account.move", readonly=True)
    adjustment_id = fields.Many2one("aicia.project.cash.adjustment", readonly=True)
    base_amount = fields.Monetary(string="Base", readonly=True)
    retention_amount = fields.Monetary(string="Aportación AICIA", readonly=True)
    tax_amount = fields.Monetary(string="Fondo IVA AICIA", readonly=True)
    amount = fields.Monetary(string="Variación disponible", readonly=True)
