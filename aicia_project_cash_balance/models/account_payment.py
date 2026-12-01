from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class AccountPayment(models.Model):
    _inherit = "account.payment"

    cash_analytic_distribution = fields.Json(
        string="Reparto automático de la base sin IVA",
        compute="_compute_cash_analytic_distribution",
        compute_sudo=True,
        help="Se obtiene de la factura: el proyecto aporta a AICIA su retención "
        "sobre ingresos. El IVA se controla aparte y no entra en este reparto.",
    )
    analytic_precision = fields.Integer(default=2)

    @api.depends(
        "state",
        "amount",
        "invoice_ids",
        "move_id",
        "cash_project_id",
        "cash_base_amount",
        "company_id",
        "payment_type",
        "partner_type",
    )
    def _compute_cash_analytic_distribution(self):
        for payment in self:
            service = self.env["aicia.project.cash.service"].with_company(
                payment.company_id
            )
            payment.cash_analytic_distribution = service.payment_distribution(payment)

    cash_project_id = fields.Many2one(
        "account.analytic.account",
        string="Proyecto del anticipo / pago directo",
        check_company=True,
        help="Para movimientos sin factura. Al conciliar se usa el documento origen.",
    )
    cash_base_amount = fields.Monetary(
        string="Base sin IVA del anticipo",
        compute="_compute_cash_base_amount",
        store=True,
        readonly=False,
        help="El resto del importe se atribuye al fondo de IVA de AICIA.",
    )

    @api.depends("amount")
    def _compute_cash_base_amount(self):
        for payment in self:
            payment.cash_base_amount = payment.amount

    @api.constrains("cash_project_id", "cash_base_amount", "amount")
    def _check_cash_base(self):
        for payment in self:
            if (
                payment.cash_project_id
                and not 0 <= payment.cash_base_amount <= payment.amount
            ):
                raise ValidationError(
                    _("La base debe estar entre cero y el importe del pago.")
                )

    @api.model_create_multi
    def create(self, vals_list):
        result = super().create(vals_list)
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result

    def write(self, vals):
        result = super().write(vals)
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result

    def unlink(self):
        result = super().unlink()
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result
