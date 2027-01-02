from odoo import _, api, fields, models


class ProjectCashService(models.AbstractModel):
    _inherit = "aicia.project.cash.service"

    def _gratification_reserves(self):
        start, end = self._dates()
        moves = self.env["account.move"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("state", "=", "posted"),
                ("gratification_request_id", "!=", False),
                ("date", "<=", end),
            ]
            + self._move_domain()
        )
        for move in moves:
            debt = move.gratification_tax_line_id
            if not debt:
                continue

            def remaining(cutoff, inclusive, move=move, debt=debt):
                is_before = lambda date: date <= cutoff if inclusive else date < cutoff
                if not is_before(move.date):
                    return 0
                if move.reversal_move_ids.filtered(
                    lambda reversal: (
                        reversal.state == "posted" and is_before(reversal.date)
                    )
                ):
                    return 0
                settled = sum(
                    partial.amount
                    for partial in debt.matched_debit_ids
                    if is_before(partial.max_date)
                )
                return max(-debt.balance - settled, 0)

            pending = remaining(end, True)
            opening_reserve = remaining(start, False) if start else 0
            shares = self._project_shares(
                move.gratification_tax_expense_line_id.analytic_distribution
            )
            for project_id, share in shares.items():
                yield (
                    move,
                    project_id,
                    self.env.company.currency_id.round(pending * share),
                    self.env.company.currency_id.round(
                        (opening_reserve - pending) * share
                    ),
                )

    def events(self):
        events = super().events()
        start, end = self._dates()
        if not self.env.company.project_cash_receiver_id or (start and end < start):
            return events
        for move, project_id, _pending, delta in self._gratification_reserves():
            if delta:
                events.append(
                    {
                        "project_id": project_id,
                        "company_id": self.env.company.id,
                        "date": end,
                        "name": _("Reserva IRPF: %s", move.name),
                        "move_id": move.id,
                        "base_amount": 0,
                        "retention_amount": 0,
                        "tax_amount": 0,
                        "reserve_amount": delta,
                        "amount": delta,
                    }
                )
        return events

    def _pending(self):
        yield from super()._pending()
        for _move, project_id, pending, _delta in self._gratification_reserves():
            yield project_id, "cash_payable", pending


class ProjectCashDetail(models.TransientModel):
    _inherit = "aicia.project.cash.detail"

    amount = fields.Monetary(
        help="Variación de caja más variación de reservas de IRPF. "
        "Los importes positivos suman disponible y los negativos lo reducen."
    )
    reserve_amount = fields.Monetary(string="Reserva IRPF", readonly=True)
    movement_type = fields.Selection(
        selection_add=[("irpf_reserve", "Reserva IRPF")],
        ondelete={"irpf_reserve": "set null"},
    )

    @api.depends(
        "reserve_amount",
        "payment_id.payment_type",
        "payment_id.journal_id",
        "move_id.journal_id",
        "move_id.line_ids.balance",
        "move_id.line_ids.account_id.account_type",
        "adjustment_id.kind",
        "amount",
    )
    def _compute_source_info(self):
        super()._compute_source_info()
        for detail in self.filtered("reserve_amount"):
            detail.movement_type = "irpf_reserve"
