from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError


def require_accountant(env):
    if not env.user.has_group("account.group_account_user"):
        raise AccessError(_("Solo Contabilidad puede registrar la gratificación."))


class ResCompany(models.Model):
    _inherit = "res.company"

    gratification_expense_account_id = fields.Many2one(
        "account.account",
        string="Cuenta anterior de gratificaciones (legado)",
        readonly=True,
    )
    gratification_withholding_account_id = fields.Many2one(
        "account.account",
        string="Retenciones de gratificaciones (475)",
        check_company=True,
        domain="[('account_type', '=', 'liability_current'), ('reconcile', '=', True)]",
    )


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    gratification_expense_account_id = fields.Many2one(
        related="company_id.gratification_expense_account_id",
        readonly=True,
    )
    gratification_withholding_account_id = fields.Many2one(
        related="company_id.gratification_withholding_account_id",
        readonly=False,
    )


class ResPartner(models.Model):
    _inherit = "res.partner"

    gratification_net_account_id = fields.Many2one(
        "account.account",
        string="Gratificación neta (610)",
        company_dependent=True,
        check_company=True,
    )
    gratification_irpf_expense_account_id = fields.Many2one(
        "account.account",
        string="Gasto IRPF gratificación (611)",
        company_dependent=True,
        check_company=True,
    )

    def _gratification_accounts(self, company):
        require_accountant(self.env)
        self.ensure_one()
        partner = self.with_company(company).sudo()
        self.env.cr.execute(
            "SELECT id FROM res_partner WHERE id = %s FOR UPDATE", [self.id]
        )
        names = [
            "gratification_net_account_id",
            "gratification_irpf_expense_account_id",
        ]
        partner.invalidate_recordset(names)
        result = []
        for field, prefix, label in zip(
            names,
            ("610", "611"),
            ("Gratificación neta", "IRPF gratificación"),
            strict=True,
        ):
            account = partner[field]
            if not account:
                if self.id > 999999:
                    raise UserError(
                        _("Asigne manualmente las subcuentas del beneficiario.")
                    )
                code = f"{prefix}{self.id:06d}"
                model = self.env["account.account"].sudo().with_company(company)
                if model.search_count(
                    [("company_ids", "in", company.id), ("code", "=", code)]
                ):
                    raise UserError(
                        _(
                            "La subcuenta %s ya existe. Asígnela al beneficiario "
                            "tras revisarla.",
                            code,
                        )
                    )
                account = model.create(
                    {
                        "name": f"{label} - {self.name}",
                        "code": code,
                        "account_type": "expense",
                        "company_ids": [(6, 0, company.ids)],
                    }
                )
                partner[field] = account
            if (
                company not in account.company_ids
                or account.account_type not in ("expense", "expense_direct_cost")
                or not account.with_company(company).code.startswith(prefix)
            ):
                raise UserError(
                    _("Revise la cuenta %s del beneficiario y su compañía.", prefix)
                )
            if partner.with_context(active_test=False).search_count(
                [
                    ("id", "!=", partner.id),
                    (field, "=", account.id),
                ]
            ):
                raise UserError(_("La subcuenta ya está asignada a otro PDI."))
            result.append(account)
        return result


class GratificationRequest(models.Model):
    _inherit = "portal.hr.expensive.request"

    gratification_partner_id = fields.Many2one(
        "res.partner",
        string="Contacto del beneficiario (opcional)",
        copy=False,
        tracking=True,
    )
    gratification_net_account_id = fields.Many2one(
        "account.account",
        copy=False,
        readonly=True,
        groups="account.group_account_user",
        string="Cuenta del neto de la gratificación",
    )
    gratification_irpf_expense_account_id = fields.Many2one(
        "account.account",
        copy=False,
        readonly=True,
        groups="account.group_account_user",
        string="Cuenta del gasto IRPF de la gratificación",
    )

    gratification_bill_id = fields.Many2one(
        "account.move",
        string="Factura anterior (legado)",
        copy=False,
        readonly=True,
    )
    gratification_move_id = fields.Many2one(
        "account.move",
        string="Asiento de gratificación",
        copy=False,
        readonly=True,
    )
    gratification_pending_amount = fields.Monetary(
        string="Gratificación pendiente",
        currency_field="currency_id",
        compute="_compute_gratification_pending_amount",
    )
    gratification_paid_amount = fields.Monetary(
        string="Gratificación pagada (bruto)",
        currency_field="currency_id",
        compute="_compute_gratification_pending_amount",
        help="Importe bruto pagado, incluida la retención de IRPF reservada.",
    )
    show_pay_gratification_button = fields.Boolean(compute="_compute_legacy_pay_button")

    def _gratification_beneficiary_name(self):
        self.ensure_one()
        return (
            (self.gratification_beneficiary or "").strip()
            or self.gratification_partner_id.name
            or ""
        )

    def _gratification_expense_accounts(self, company, create=False):
        """Use optional contact accounts or accounts belonging to this request."""
        self.ensure_one()
        require_accountant(self.env)
        partner = self.gratification_partner_id.with_company(company)
        if partner:
            if create:
                return partner._gratification_accounts(company)
            return (
                partner.gratification_net_account_id,
                partner.gratification_irpf_expense_account_id,
            )
        names = (
            "gratification_net_account_id",
            "gratification_irpf_expense_account_id",
        )
        if create:
            # Serialize account allocation and preserve existing account codes.
            self.env.cr.execute(
                "SELECT id FROM res_company WHERE id = %s FOR UPDATE", [company.id]
            )
            model = self.env["account.account"].sudo().with_company(company)
            beneficiary = self._gratification_beneficiary_name()
            for field, prefix, label in zip(
                names,
                ("610", "611"),
                ("Gratificación neta", "IRPF gratificación"),
                strict=True,
            ):
                if not self[field]:
                    code = model._search_new_account_code(f"{prefix}000001")
                    if not code.startswith(prefix):
                        raise UserError(
                            _("No hay una subcuenta %s disponible.", prefix)
                        )
                    account = model.create(
                        {
                            "name": f"{label} - {beneficiary}",
                            "code": code,
                            "account_type": "expense",
                            "company_ids": [(6, 0, company.ids)],
                        }
                    )
                    self.sudo()[field] = account
        accounts = tuple(self[field] for field in names)
        for field, account, prefix in zip(names, accounts, ("610", "611"), strict=True):
            if account and (
                company not in account.company_ids
                or account.account_type not in ("expense", "expense_direct_cost")
                or not account.with_company(company).code.startswith(prefix)
            ):
                raise UserError(_("Revise las subcuentas de la gratificación."))
            if account and self.sudo().search_count(
                [
                    ("id", "!=", self.id),
                    (field, "=", account.id),
                ]
            ):
                raise UserError(_("La subcuenta pertenece a otra gratificación."))
        return accounts

    def _compute_legacy_pay_button(self):
        for request in self:
            request.show_pay_gratification_button = False

    @api.depends(
        "type",
        "status",
        "is_paid",
        "gratification_amount",
        "gratification_move_id.state",
        "gratification_move_id.reversal_move_ids.state",
    )
    def _compute_gratification_pending_amount(self):
        for request in self:
            pending = request._get_gratification_pending_amount()
            request.gratification_pending_amount = pending
            request.gratification_paid_amount = (
                request.gratification_amount - pending
                if request.type == "gratificacion" and request.status == "approve"
                else 0.0
            )

    def _get_gratification_pending_amount(self):
        self.ensure_one()
        if self.type != "gratificacion" or self.status != "approve":
            return 0
        move = self.gratification_move_id
        paid = (
            move.state == "posted"
            and not move.reversal_move_ids.filtered(
                lambda reversal: reversal.state == "posted"
            )
            if move
            else self.is_paid
        )
        return 0 if paid else self.gratification_amount

    def _compute_show_mark_paid_button(self):
        for request in self:
            request.show_mark_paid_button = False

    def _complete_approval(self):
        if self.type != "gratificacion":
            return super()._complete_approval()
        self.status = "approve"
        return self.show_notificacion(
            "Solicitud aprobada",
            "Contabilidad puede registrar el pago de la gratificación.",
            "success",
        )

    def action_mark_paid(self):
        require_accountant(self.env)
        raise UserError(
            _(
                "Registre el pago contable de la gratificación; "
                "no se puede marcar pagada sin asiento."
            )
        )

    def _create_gratification_bill(self, *args):
        raise UserError(_("La gratificación se paga mediante asiento, sin factura."))

    def action_view_gratification_move(self):
        self.ensure_one()
        self.check_access("read")
        move = self.gratification_move_id
        if not move:
            raise UserError(_("La gratificación todavía no tiene un asiento contable."))
        move.check_access("read")
        return {
            "type": "ir.actions.act_window",
            "name": _("Asiento de gratificación"),
            "res_model": "account.move",
            "res_id": move.id,
            "views": [(False, "form")],
            "target": "current",
        }

    def action_pay_gratification(self):
        require_accountant(self.env)
        self.ensure_one()
        self.check_access("read")
        if self.type != "gratificacion" or self.status != "approve":
            raise UserError(_("La gratificación debe estar aprobada."))
        if self.gratification_bill_id or self.gratification_move_id or self.is_paid:
            raise UserError(
                _("Revise el documento o pago ya registrado antes de volver a pagar.")
            )
        if self.gratification_amount <= 0:
            raise UserError(_("El importe de la gratificación debe ser positivo."))
        if not self._gratification_beneficiary_name():
            raise UserError(_("Indique el beneficiario de la gratificación."))
        return {
            "type": "ir.actions.act_window",
            "name": _("Pagar gratificación"),
            "res_model": "portal.gratification.payment",
            "view_mode": "form",
            "target": "new",
            "context": {"default_request_id": self.id},
        }

    @api.ondelete(at_uninstall=False)
    def _unlink_except_accounted_gratification(self):
        if self.gratification_move_id or self.gratification_bill_id:
            raise UserError(
                _("No elimine una solicitud con un documento contable asociado.")
            )

    def write(self, values):
        if {
            "gratification_amount",
            "gratification_beneficiary",
            "gratification_net_account_id",
            "gratification_irpf_expense_account_id",
            "gratification_partner_id",
            "project",
            "type",
        } & values.keys() and any(request.gratification_move_id for request in self):
            raise UserError(
                _(
                    "No cambie el beneficiario, importe o proyecto "
                    "de una gratificación contabilizada."
                )
            )
        account_fields = {
            "gratification_net_account_id",
            "gratification_irpf_expense_account_id",
        }
        if account_fields & values.keys():
            require_accountant(self.env)
        if {"gratification_move_id", "gratification_bill_id"} & values.keys():
            require_accountant(self.env)
            if any(request.gratification_move_id for request in self):
                raise UserError(
                    _("No modifique el vínculo con el asiento de gratificación.")
                )
        return super().write(values)


class AccountMove(models.Model):
    _inherit = "account.move"

    gratification_request_id = fields.Many2one(
        "portal.hr.expensive.request",
        copy=False,
        readonly=True,
        index=True,
    )
    gratification_tax_line_id = fields.Many2one(
        "account.move.line",
        copy=False,
        readonly=True,
    )
    gratification_tax_expense_line_id = fields.Many2one(
        "account.move.line",
        copy=False,
        readonly=True,
    )
    _gratification_request_unique = models.Constraint(
        "UNIQUE(gratification_request_id)",
        "La solicitud ya tiene un asiento de gratificación.",
    )

    def _post(self, soft=True):
        for move in self.filtered("gratification_request_id"):
            require_accountant(self.env)
            request = move.gratification_request_id
            currency = move.company_id.currency_id
            gross = currency.round(request.gratification_amount)
            tax = currency.round(gross * 0.15)
            net = gross - tax
            distribution = {str(request.project.id): 100}
            expense = move.line_ids.filtered(lambda line: line.debit > 0)
            bank = move.line_ids.filtered(
                lambda line, current=move: (
                    line.account_id == current.journal_id.default_account_id
                )
            )
            net_account, tax_account = request._gratification_expense_accounts(
                move.company_id
            )
            net_expense = move.line_ids.filtered(
                lambda line, account=net_account: line.account_id == account
            )
            debt = move.gratification_tax_line_id
            tax_expense = move.gratification_tax_expense_line_id
            valid = (
                request.type == "gratificacion"
                and request.status == "approve"
                and move.move_type == "entry"
                and len(move.line_ids) == 4
                and move.journal_id.type in ("bank", "cash")
                and gross > 0
                and len(net_expense) == 1
                and currency.is_zero(net_expense.debit - net)
                and net_expense.account_id.with_company(
                    move.company_id
                ).code.startswith("610")
                and len(bank) == 1
                and currency.is_zero(bank.credit - net)
                and len(debt) == 1
                and debt.move_id == move
                and debt.account_id.account_type == "liability_current"
                and debt.account_id.reconcile
                and debt.account_id.with_company(move.company_id).code.startswith("475")
                and currency.is_zero(debt.credit - tax)
                and len(tax_expense) == 1
                and tax_expense.move_id == move
                and tax_expense.account_id == tax_account
                and currency.is_zero(tax_expense.debit - tax)
                and tax_expense.account_id.with_company(
                    move.company_id
                ).code.startswith("611")
                and all(
                    line.account_id.account_type in ("expense", "expense_direct_cost")
                    for line in expense
                )
                and currency.is_zero(sum(expense.mapped("debit")) - gross)
                and all(line.analytic_distribution == distribution for line in expense)
                and not bank.analytic_distribution
                and not debt.analytic_distribution
            )
            if not valid:
                raise UserError(
                    _(
                        "El asiento de gratificación no coincide con el bruto, "
                        "el neto, el IRPF del 15 % o el proyecto aprobado."
                    )
                )
        return super()._post(soft=soft)

    def write(self, values):
        if {
            "gratification_request_id",
            "gratification_tax_line_id",
            "gratification_tax_expense_line_id",
        } & values.keys() and any(move.state == "posted" for move in self):
            raise UserError(
                _("No modifique los vínculos de una gratificación registrada.")
            )
        result = super().write(values)
        if "state" in values:
            originals = self | self.reversed_entry_id
            requests = (
                self.env["portal.hr.expensive.request"]
                .sudo()
                .search(
                    [
                        ("gratification_move_id", "in", originals.ids),
                    ]
                )
            )
            for request in requests:
                move = request.gratification_move_id
                paid = move.state == "posted" and not move.reversal_move_ids.filtered(
                    lambda reversal: reversal.state == "posted"
                )
                request.write({"is_paid": bool(paid)})
        return result


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    def write(self, values):
        if "analytic_distribution" in values:
            for line in self:
                if (
                    line.move_id.state == "posted"
                    and line.move_id.gratification_request_id
                    and (values["analytic_distribution"] or {})
                    != (line.analytic_distribution or {})
                ):
                    raise UserError(
                        _("Vuelva el asiento a borrador antes de cambiar el proyecto.")
                    )
        return super().write(values)
