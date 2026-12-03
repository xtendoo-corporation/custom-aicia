from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.gratification_accounting import require_accountant


class GratificationPayment(models.TransientModel):
    _name = "portal.gratification.payment"
    _description = "Pago contable de una gratificación"

    request_id = fields.Many2one(
        "portal.hr.expensive.request", required=True, readonly=True
    )
    company_id = fields.Many2one(related="request_id.project.company_id")
    currency_id = fields.Many2one(related="request_id.currency_id")
    date = fields.Date(required=True, default=fields.Date.context_today)
    journal_id = fields.Many2one(
        "account.journal", required=True, domain="[('type', 'in', ('bank', 'cash'))]"
    )
    beneficiary = fields.Char(
        related="request_id.gratification_beneficiary", string="Beneficiario"
    )
    amount = fields.Monetary(
        related="request_id.gratification_amount", string="Importe de la gratificación"
    )
    withholding = fields.Monetary(
        compute="_compute_amounts", string="IRPF reservado (15 %)"
    )
    net = fields.Monetary(compute="_compute_amounts", string="Transferencia al PDI")

    @api.depends("amount", "currency_id")
    def _compute_amounts(self):
        for wizard in self:
            wizard.withholding = wizard.currency_id.round(wizard.amount * 0.15)
            wizard.net = wizard.amount - wizard.withholding

    def action_post(self):
        require_accountant(self.env)
        self.ensure_one()
        request = self.request_id
        request.check_access("read")
        request.flush_recordset()
        self.env.cr.execute(
            "SELECT id FROM portal_hr_expensive_request WHERE id = %s FOR UPDATE",
            [request.id],
        )
        request.invalidate_recordset()
        self.invalidate_recordset(["amount", "currency_id", "withholding", "net"])
        request.action_pay_gratification()
        company = request.project.company_id or self.env.company
        if company not in self.env.companies or self.journal_id.company_id != company:
            raise UserError(_("Use un diario de la compañía del proyecto."))
        if request.currency_id != company.currency_id:
            raise UserError(
                _("La gratificación debe estar en la moneda de la compañía.")
            )
        bank = self.journal_id.default_account_id
        liability = company.gratification_withholding_account_id
        if (
            self.journal_id.type not in ("bank", "cash")
            or not bank
            or bank.account_type != "asset_cash"
        ):
            raise UserError(
                _("Seleccione un diario bancario o de caja con su cuenta de tesorería.")
            )
        if (
            not liability
            or company not in liability.company_ids
            or not liability.reconcile
            or liability.account_type != "liability_current"
            or not liability.with_company(company).code.startswith("475")
        ):
            raise UserError(
                _(
                    "Configure una cuenta 475 de pasivo conciliable "
                    "en Ajustes > Gratificaciones PDI."
                )
            )
        net_account, tax_expense = request._gratification_expense_accounts(
            company, create=True
        )
        distribution = {str(request.project.id): 100}
        partner = request.gratification_partner_id
        beneficiary = request._gratification_beneficiary_name()
        lines = [
            {
                "name": _("Gratificación neta: %s", beneficiary),
                "account_id": net_account.id,
                "debit": self.net,
                "partner_id": partner.id,
                "analytic_distribution": distribution,
            },
            {
                "name": _("IRPF gratificación: %s", beneficiary),
                "account_id": tax_expense.id,
                "debit": self.withholding,
                "partner_id": partner.id,
                "analytic_distribution": distribution,
            },
            {
                "name": _("Transferencia: %s", beneficiary),
                "account_id": bank.id,
                "credit": self.net,
                "partner_id": partner.id,
            },
            {
                "name": _("IRPF pendiente: %s", beneficiary),
                "account_id": liability.id,
                "credit": self.withholding,
            },
        ]
        move = (
            self.env["account.move"]
            .with_company(company)
            .create(
                {
                    "move_type": "entry",
                    "journal_id": self.journal_id.id,
                    "date": self.date,
                    "ref": request.computed_name,
                    "gratification_request_id": request.id,
                    "line_ids": [(0, 0, values) for values in lines],
                }
            )
        )
        move.gratification_tax_line_id = move.line_ids.filtered(
            lambda line: line.account_id == liability
        )
        move.gratification_tax_expense_line_id = move.line_ids.filtered(
            lambda line: line.account_id == tax_expense
        )
        move.action_post()
        request.sudo().write(
            {
                "gratification_move_id": move.id,
                "is_paid": True,
                "paid_date": self.date,
                "paid_by_id": self.env.uid,
            }
        )
        request.message_post(
            body=_(
                "Gratificación contabilizada: bruto %s; "
                "transferencia %s; IRPF reservado %s.",
                self.amount,
                self.net,
                self.withholding,
            )
        )
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.move",
            "res_id": move.id,
            "view_mode": "form",
        }
