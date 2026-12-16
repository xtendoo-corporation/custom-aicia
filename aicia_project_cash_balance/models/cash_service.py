from collections import defaultdict

from odoo import _, fields, models
from odoo.exceptions import AccessError

COMPONENTS = ("base_amount", "retention_amount", "tax_amount")
INVOICE_TYPES = ("out_invoice", "out_refund", "in_invoice", "in_refund")
PROFIT_TYPES = ("income", "income_other", "expense", "expense_direct_cost")


def empty_amounts():
    return dict.fromkeys(COMPONENTS, 0.0)


def merge_amounts(target, source, factor=1.0):
    for project_id, amounts in source.items():
        for component in COMPONENTS:
            target[project_id][component] += amounts[component] * factor


class ProjectCashService(models.AbstractModel):
    _name = "aicia.project.cash.service"
    _description = "Cálculo de caja por proyecto desde sus documentos de origen"

    def for_projects(self, project_ids):
        """Follow only documents connected to the requested analytic accounts."""
        projects = set(project_ids)
        receiver = self.env.company.project_cash_receiver_id
        if receiver.id in projects:
            # The central account receives implicit retention and VAT from all projects.
            context = dict(self.env.context)
            context.pop("cash_scope_project_ids", None)
            context.pop("cash_scope_move_ids", None)
            return self.with_context(context)
        moves = self.env["account.move.line"]._read_group(
            [
                ("company_id", "=", self.env.company.id),
                ("parent_state", "=", "posted"),
                ("analytic_distribution", "in", list(projects)),
            ],
            ["move_id"],
        )
        move_ids = {move.id for (move,) in moves}
        frontier = set(move_ids)
        first = True
        while frontier or first:
            partials = (
                self.env["account.partial.reconcile"].search(
                    [
                        "|",
                        ("debit_move_id.move_id", "in", list(frontier)),
                        ("credit_move_id.move_id", "in", list(frontier)),
                    ]
                )
                if frontier
                else self.env["account.partial.reconcile"]
            )
            linked = set(
                (partials.debit_move_id.move_id | partials.credit_move_id.move_id).ids
            )
            domain = [
                "|",
                ("move_id", "in", list(frontier)),
                ("invoice_ids", "in", list(frontier)),
            ]
            if first:
                domain = ["|", ("cash_project_id", "in", list(projects))] + domain
            payments = self.env["account.payment"].search(
                [("company_id", "=", self.env.company.id)] + domain
            )
            linked.update((payments.move_id | payments.invoice_ids).ids)
            frontier = linked - move_ids
            move_ids.update(frontier)
            first = False
        return self.with_context(
            cash_scope_project_ids=tuple(sorted(projects)),
            cash_scope_move_ids=tuple(sorted(move_ids)),
        )

    def _move_domain(self, field="id"):
        if "cash_scope_move_ids" not in self.env.context:
            return []
        return [(field, "in", self.env.context["cash_scope_move_ids"])]

    def _payment_domain(self):
        if "cash_scope_project_ids" not in self.env.context:
            return []
        return [
            "|",
            "|",
            ("cash_project_id", "in", self.env.context["cash_scope_project_ids"]),
            ("move_id", "in", self.env.context["cash_scope_move_ids"]),
            ("invoice_ids", "in", self.env.context["cash_scope_move_ids"]),
        ]

    def _dates(self):
        return (
            self.env.company.project_cash_start_date,
            fields.Date.to_date(self.env.context.get("cash_to_date"))
            or fields.Date.context_today(self),
        )

    def _date_domain(self, start, end):
        domain = [("date", "<=", end)]
        if start:
            domain.append(("date", ">=", start))
        return domain

    def _project_shares(self, distribution):
        """Combined keys refer to different plans, not to an equal split."""
        plan = self.env.company.project_cash_receiver_id.plan_id
        shares = defaultdict(float)
        for key, percentage in (distribution or {}).items():
            for part in str(key).split(","):
                if part.strip().isdigit():
                    account = self.env["account.analytic.account"].browse(int(part))
                    if (
                        account.exists()
                        and account.plan_id == plan
                        and (
                            not account.company_id
                            or account.company_id == self.env.company
                        )
                    ):
                        shares[account.id] += percentage / 100.0
        return shares

    def _split_base(self, amount, distribution, income):
        result = defaultdict(empty_amounts)
        shares = self._project_shares(distribution)
        receiver = self.env.company.project_cash_receiver_id
        explicit = receiver.id in shares
        for project_id, share in shares.items():
            base = amount * share
            result[project_id]["base_amount"] += base
            if income and not explicit and project_id != receiver.id:
                project = self.env["account.analytic.account"].browse(project_id)
                retention = base * project.cash_retention_percentage / 100.0
                result[project_id]["retention_amount"] -= retention
                result[receiver.id]["retention_amount"] += retention
        return result

    def _invoice_amounts(self, move):
        result = defaultdict(empty_amounts)
        income = move.move_type in ("out_invoice", "out_refund")
        direction = -1 if move.move_type in ("out_invoice", "in_refund") else 1
        for line in move.invoice_line_ids.filtered(
            lambda item: item.display_type == "product"
        ):
            merge_amounts(
                result,
                self._split_base(
                    direction * line.balance,
                    line.analytic_distribution,
                    income,
                ),
            )
        if result:
            receiver = self.env.company.project_cash_receiver_id
            tax = direction * sum(
                move.line_ids.filtered("tax_line_id").mapped("balance")
            )
            # Unassigned invoice lines do not silently become project money.
            base = direction * sum(move.invoice_line_ids.mapped("balance"))
            assigned = sum(values["base_amount"] for values in result.values())
            if base:
                result[receiver.id]["tax_amount"] += tax * assigned / base
        return result

    def _profile(self, line, seen=None):
        """Amounts per company-currency unit settled on this debt or bank line.

        Non-cash debt transfers are followed to their original invoices. Payroll
        liabilities inherit the expense distribution, without rebooking payroll.
        """
        move = line.move_id
        seen = set(seen or ())
        if move.id in seen or move.state != "posted" or move.origin_payment_id:
            return {}
        seen.add(move.id)
        result = defaultdict(empty_amounts)
        if move.move_type in INVOICE_TYPES:
            debt = move.line_ids.filtered(
                lambda item: (
                    item.account_id.account_type
                    in ("asset_receivable", "liability_payable")
                )
            )
            total = abs(sum(debt.mapped("balance")))
            if total:
                merge_amounts(result, self._invoice_amounts(move), 1 / total)
            return result
        profit = move.line_ids.filtered(
            lambda item: (
                item.account_id.account_type in PROFIT_TYPES and not item.tax_line_id
            )
        )
        if profit:
            total = sum(abs(item.balance) for item in profit)
            taxes = move.line_ids.filtered("tax_line_id")
            if line.account_id.account_type == "asset_cash" and taxes:
                total = abs(line.balance)
                tax = sum(abs(item.balance) for item in taxes)
                receiver = self.env.company.project_cash_receiver_id
                result[receiver.id]["tax_amount"] = tax / total if total else 0
            for item in profit:
                income = item.account_id.account_type in ("income", "income_other")
                merge_amounts(
                    result,
                    self._split_base(
                        abs(item.balance) / total if total else 0,
                        item.analytic_distribution,
                        income,
                    ),
                )
            return result
        denominator = abs(line.balance)
        if not denominator:
            return {}
        # A transfer has no P&L: trace the other side back to the original debt.
        for other in move.line_ids - line:
            for partial in other.matched_debit_ids | other.matched_credit_ids:
                counterpart = (
                    partial.credit_move_id
                    if partial.debit_move_id == other
                    else partial.debit_move_id
                )
                merge_amounts(
                    result,
                    self._profile(counterpart, seen),
                    partial.amount / denominator,
                )
        return result

    def _payment_documents(self, payment):
        sign = 1 if payment.payment_type == "inbound" else -1
        for move in payment.invoice_ids.filtered(lambda item: item.state == "posted"):
            debt = move.line_ids.filtered(
                lambda line: (
                    line.partner_id == payment.partner_id
                    and line.balance * sign > 0
                    and line.account_id.account_type
                    in ("asset_receivable", "liability_payable")
                )
            )
            gross = abs(sum(debt.mapped("balance")))
            if debt and gross:
                yield move, debt[:1], gross

    def _payment_sources(self, payment):
        """Yield source profiles and amounts; never infer cash from a write-off."""
        found = False
        for line in payment.move_id.line_ids:
            for partial in line.matched_debit_ids | line.matched_credit_ids:
                other = (
                    partial.credit_move_id
                    if partial.debit_move_id == line
                    else partial.debit_move_id
                )
                if other.move_id == payment.move_id:
                    continue
                profile = self._profile(other, {payment.move_id.id})
                if profile:
                    found = True
                    yield other.move_id, partial.amount, profile
        # Odoo 19 can register a payment without a journal entry. invoice_ids is
        # then the standard source relation; an outstanding payment still counts.
        if not found and not payment.move_id:
            documents = list(self._payment_documents(payment))
            total = sum(gross for _move, _debt, gross in documents)
            remaining = abs(payment.amount_company_currency_signed)
            for invoice, debt, gross in documents:
                amount = min(remaining * gross / total, gross) if total else 0
                if debt and amount:
                    yield invoice, amount, self._profile(debt)

    def payment_distribution(self, payment):
        """Show the cash allocation independently of the opening balance date."""
        if (
            payment.state not in ("in_process", "paid")
            or not self.env.company.project_cash_receiver_id
        ):
            return {}
        amounts = defaultdict(empty_amounts)
        remaining = abs(payment.amount_company_currency_signed)
        for _move, amount, profile in self._payment_sources(payment):
            allocated = min(amount, remaining)
            merge_amounts(amounts, profile, allocated)
            remaining -= allocated
        if payment.cash_project_id and remaining:
            base = payment.currency_id._convert(
                payment.cash_base_amount,
                payment.company_currency_id,
                payment.company_id,
                payment.date,
            )
            base *= remaining / abs(payment.amount_company_currency_signed)
            merge_amounts(
                amounts,
                self._split_base(
                    base,
                    {str(payment.cash_project_id.id): 100},
                    payment.partner_type == "customer",
                ),
            )
        bases = {
            project_id: values["base_amount"] + values["retention_amount"]
            for project_id, values in amounts.items()
            if values["base_amount"] + values["retention_amount"]
        }
        total = sum(bases.values())
        if not total:
            return {}
        distribution = {
            str(project_id): round(amount / total * 100, 2)
            for project_id, amount in bases.items()
        }
        largest = str(max(bases, key=lambda project_id: abs(bases[project_id])))
        distribution[largest] = round(
            distribution[largest] + 100 - sum(distribution.values()), 2
        )
        return distribution

    def _event(self, profile, amount, date, name, previous=0.0, **source):
        currency = self.env.company.currency_id
        for project_id, values in profile.items():
            components = {
                key: (
                    currency.round(values[key] * (previous + amount))
                    - currency.round(values[key] * previous)
                )
                for key in COMPONENTS
            }
            yield {
                "project_id": project_id,
                "company_id": self.env.company.id,
                "date": date,
                "name": name,
                **source,
                **components,
                "amount": sum(components.values()),
            }

    def _payment_events(self, start, end):
        cumulative = defaultdict(float)
        payments = self.env["account.payment"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("state", "in", ("in_process", "paid")),
            ]
            + self._date_domain(start, end)
            + self._payment_domain(),
            order="date, id",
        )
        for payment in payments:
            sign = 1 if payment.payment_type == "inbound" else -1
            allocated = 0.0
            for move, amount, profile in self._payment_sources(payment):
                amount = min(
                    amount,
                    max(abs(payment.amount_company_currency_signed) - allocated, 0),
                )
                if move.move_type in INVOICE_TYPES:
                    amount = min(
                        amount,
                        max(
                            abs(move.amount_total_signed) - abs(cumulative[move.id]),
                            0,
                        ),
                    )
                allocated += amount
                previous = cumulative[move.id]
                cumulative[move.id] += amount * sign
                yield from self._event(
                    profile,
                    amount * sign,
                    payment.date,
                    payment.display_name,
                    previous=previous,
                    payment_id=payment.id,
                    move_id=move.id,
                )
            remaining = max(abs(payment.amount_company_currency_signed) - allocated, 0)
            if payment.cash_project_id and remaining:
                amount = payment.currency_id._convert(
                    payment.cash_base_amount,
                    payment.company_currency_id,
                    payment.company_id,
                    payment.date,
                )
                fraction = remaining / abs(payment.amount_company_currency_signed)
                profile = self._split_base(
                    amount * fraction,
                    {str(payment.cash_project_id.id): 100},
                    payment.partner_type == "customer",
                )
                tax = remaining - amount * fraction
                receiver = self.env.company.project_cash_receiver_id
                profile[receiver.id]["tax_amount"] += tax
                yield from self._event(
                    profile,
                    sign,
                    payment.date,
                    payment.display_name,
                    payment_id=payment.id,
                )

    def _bank_events(self, start, end):
        """Include direct bank/payroll entries, exclude payment moves and transfers."""
        lines = self.env["account.move.line"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("parent_state", "=", "posted"),
                ("account_id.account_type", "=", "asset_cash"),
                ("move_id.origin_payment_id", "=", False),
            ]
            + self._date_domain(start, end)
            + self._move_domain("move_id")
        )
        for line in lines:
            bank_lines = line.move_id.line_ids.filtered(
                lambda item: item.account_id.account_type == "asset_cash"
            )
            if len(bank_lines) != 1:
                continue
            profile = self._profile(line)
            if profile:
                yield from self._event(
                    profile,
                    line.balance,
                    line.date,
                    line.move_id.display_name,
                    move_id=line.move_id.id,
                )

    def events(self):
        if not self.env.su and not self.env.user.has_group(
            "account.group_account_user"
        ):
            raise AccessError(
                _("Solo Contabilidad puede consultar el detalle de caja.")
            )
        start, end = self._dates()
        if not self.env.company.project_cash_receiver_id or (start and end < start):
            return []
        result = list(self._payment_events(start, end))
        result.extend(self._bank_events(start, end))
        adjustments = self.env["aicia.project.cash.adjustment"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("state", "=", "posted"),
            ]
            + self._date_domain(start, end)
        )
        if "cash_scope_project_ids" in self.env.context:
            projects = self.env.context["cash_scope_project_ids"]
            adjustments = adjustments.filtered(
                lambda entry: (
                    entry.source_id.id in projects
                    or entry.destination_id.id in projects
                )
            )
        for entry in adjustments:
            amounts = defaultdict(empty_amounts)
            amounts[entry.destination_id.id]["base_amount"] = entry.amount
            if entry.source_id:
                amounts[entry.source_id.id]["base_amount"] = -entry.amount
            result.extend(
                self._event(
                    amounts,
                    1,
                    entry.date,
                    entry.name,
                    adjustment_id=entry.id,
                )
            )
        return result

    def _pending(self):
        _start, end = self._dates()
        invoices = self.env["account.move"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("state", "=", "posted"),
                ("move_type", "in", INVOICE_TYPES),
                ("date", "<=", end),
            ]
            + self._move_domain()
        )
        for invoice in invoices:
            debt = invoice.line_ids.filtered(
                lambda item: (
                    item.account_id.account_type
                    in ("asset_receivable", "liability_payable")
                )
            )
            gross = abs(sum(debt.mapped("balance")))
            residual = 0.0
            for line in debt:
                reconciles = line.matched_debit_ids | line.matched_credit_ids
                settled = sum(p.amount for p in reconciles if p.max_date <= end)
                residual += max(abs(line.balance) - settled, 0)
            no_entry_payments = invoice.reconciled_payment_ids.filtered(
                lambda pay: (
                    not pay.move_id
                    and pay.state in ("in_process", "paid")
                    and pay.date <= end
                )
            )
            # Allocate a payment covering several invoices by their gross amount.
            for payment in no_entry_payments:
                total = sum(
                    gross for _move, _line, gross in self._payment_documents(payment)
                )
                if total:
                    residual -= (
                        abs(payment.amount_company_currency_signed) * gross / total
                    )
            ratio = max(min(residual / gross, 1), 0) if gross else 0
            sign = -1 if invoice.move_type in ("out_refund", "in_refund") else 1
            field = (
                "cash_receivable"
                if invoice.move_type.startswith("out_")
                else "cash_payable"
            )
            for project_id, values in self._invoice_amounts(invoice).items():
                net = values["base_amount"] + values["retention_amount"]
                yield project_id, field, net * ratio * sign

    def totals(self):
        result = defaultdict(lambda: defaultdict(float))
        start, end = self._dates()
        if not self.env.company.project_cash_receiver_id or (start and end < start):
            return result
        for event in self.events():
            result[event["project_id"]]["cash_available"] += event["amount"]
        for project_id, field, amount in self._pending():
            result[project_id][field] += self.env.company.currency_id.round(amount)
        return result
