from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class ProjectCashAdjustment(models.Model):
    _name = "aicia.project.cash.adjustment"
    _description = "Apertura o transferencia de disponible"
    _inherit = "mail.thread"
    _check_company_auto = True
    _order = "date, id"

    name = fields.Char(string="Motivo", required=True, tracking=True)
    company_id = fields.Many2one(
        "res.company",
        required=True,
        default=lambda self: self.env.company,
    )
    currency_id = fields.Many2one(related="company_id.currency_id")
    date = fields.Date(required=True, default=fields.Date.context_today)
    kind = fields.Selection(
        [("opening", "Saldo inicial"), ("transfer", "Transferencia")],
        required=True,
        default="opening",
    )
    source_id = fields.Many2one(
        "account.analytic.account",
        string="Proyecto origen",
        check_company=True,
    )
    destination_id = fields.Many2one(
        "account.analytic.account",
        string="Proyecto destino",
        required=True,
        check_company=True,
    )
    amount = fields.Monetary(required=True, tracking=True)
    state = fields.Selection(
        [("draft", "Borrador"), ("posted", "Confirmado")],
        default="draft",
        required=True,
        readonly=True,
        tracking=True,
    )

    def init(self):
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS aicia_cash_single_opening
            ON aicia_project_cash_adjustment (company_id, destination_id)
            WHERE kind = 'opening' AND state = 'posted'
        """)

    @api.model_create_multi
    def create(self, vals_list):
        result = super().create(vals_list)
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result

    @api.constrains("kind", "source_id", "destination_id", "amount", "date", "state")
    def _check_adjustment(self):
        for entry in self:
            if entry.kind == "opening" and entry.source_id:
                raise ValidationError(_("La apertura no tiene proyecto origen."))
            if entry.kind == "transfer" and (
                not entry.source_id
                or entry.source_id == entry.destination_id
                or entry.amount <= 0
            ):
                raise ValidationError(
                    _(
                        "La transferencia requiere proyectos distintos "
                        "e importe positivo."
                    )
                )
            if any(
                account.plan_id != entry.company_id.project_cash_receiver_id.plan_id
                for account in entry.source_id | entry.destination_id
            ):
                raise ValidationError(_("Use el mismo plan analítico que [0] AICIA."))
        self.filtered(lambda entry: entry.state == "posted")._check_posting()

    def _check_posting(self):
        for entry in self:
            start = entry.company_id.project_cash_start_date
            if start and entry.date < start:
                raise UserError(
                    _("La fecha del apunte es anterior al arranque configurado.")
                )
            if entry.kind == "opening":
                if not start:
                    raise UserError(
                        _(
                            "Para incorporar un saldo inicial, configure su fecha de "
                            "arranque. Sin apertura se parte de cero."
                        )
                    )
                if entry.date != start:
                    raise UserError(_("La apertura debe coincidir con el arranque."))
                duplicate = self.search_count(
                    [
                        ("id", "!=", entry.id),
                        ("state", "=", "posted"),
                        ("kind", "=", "opening"),
                        ("company_id", "=", entry.company_id.id),
                        ("destination_id", "=", entry.destination_id.id),
                    ]
                )
                if duplicate:
                    raise UserError(_("El proyecto ya tiene una apertura confirmada."))

    def action_post(self):
        self._check_posting()
        self.write({"state": "posted"})

    def action_draft(self):
        self.write({"state": "draft"})

    def write(self, vals):
        if vals.keys() - {"state"} and any(e.state == "posted" for e in self):
            raise UserError(_("Vuelva a borrador antes de modificar el apunte."))
        result = super().write(vals)
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result

    def unlink(self):
        if any(entry.state == "posted" for entry in self):
            raise UserError(_("Vuelva a borrador antes de eliminar el apunte."))
        result = super().unlink()
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result
