from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestProjectCashBalance(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context={**cls.env.context, "tracking_disable": True})
        cls.partner_a = cls.env["res.partner"].create({"name": "Cash test partner"})
        cls.company_data = {}
        for key, account_type in (
            ("default_account_revenue", "income"),
            ("default_account_expense", "expense"),
        ):
            cls.company_data[key] = cls.env["account.account"].search(
                [
                    ("company_ids", "in", cls.env.company.id),
                    ("account_type", "=", account_type),
                ],
                limit=1,
            )
        cls.company_data["default_journal_bank"] = cls.env["account.journal"].search(
            [
                ("company_id", "=", cls.env.company.id),
                ("type", "=", "bank"),
            ],
            limit=1,
        )
        cls.start = "2026-01-01"
        cls.day = "2026-01-10"
        cls.plan = cls.env["account.analytic.plan"].create({"name": "Cash test"})
        cls.project, cls.receiver = cls.env["account.analytic.account"].create(
            [
                {
                    "name": "Cash project",
                    "company_id": cls.env.company.id,
                    "plan_id": cls.plan.id,
                },
                {
                    "name": "AICIA",
                    "code": "CASH-0",
                    "company_id": cls.env.company.id,
                    "plan_id": cls.plan.id,
                },
            ]
        )
        cls.env.company.write(
            {
                "project_cash_start_date": cls.start,
                "project_cash_receiver_id": cls.receiver.id,
            }
        )
        cls.tax_sale = cls.env["account.tax"].create(
            {
                "name": "Cash sale 21",
                "amount": 21,
                "type_tax_use": "sale",
            }
        )
        cls.tax_purchase = cls.env["account.tax"].create(
            {
                "name": "Cash purchase 21",
                "amount": 21,
                "type_tax_use": "purchase",
            }
        )
        cls.bank = cls.company_data["default_journal_bank"]
        cls.service = cls.env["aicia.project.cash.service"]

    def invoice(self, kind="out_invoice", base=1000, distribution=None, date=None):
        sale = kind.startswith("out_")
        move = self.env["account.move"].create(
            {
                "move_type": kind,
                "partner_id": self.partner_a.id,
                "invoice_date": date or self.day,
                "date": date or self.day,
                "invoice_line_ids": [
                    Command.create(
                        {
                            "name": "Cash test",
                            "quantity": 1,
                            "price_unit": base,
                            "account_id": self.company_data[
                                "default_account_revenue"
                                if sale
                                else "default_account_expense"
                            ].id,
                            "tax_ids": [
                                Command.set(
                                    (self.tax_sale if sale else self.tax_purchase).ids
                                )
                            ],
                            "analytic_distribution": distribution
                            or {str(self.project.id): 100},
                        }
                    )
                ],
            }
        )
        move.action_post()
        return move

    def pay(self, invoice, amount=None, date=None):
        if amount is None:
            amount = invoice.amount_residual
            for payment in invoice.matched_payment_ids.filtered(
                lambda pay: not pay.move_id and pay.state in ("in_process", "paid")
            ):
                amount -= payment.amount
        wizard = (
            self.env["account.payment.register"]
            .with_context(
                active_model="account.move",
                active_ids=invoice.ids,
            )
            .create(
                {
                    "journal_id": self.bank.id,
                    "payment_date": date or self.day,
                    "amount": amount,
                }
            )
        )
        return wizard._create_payments()

    def amounts(self, account=None):
        account = account or self.project
        return tuple(
            account[name]
            for name in (
                "cash_available",
                "cash_receivable",
                "cash_payable",
            )
        )

    def test_invoice_is_pending_until_registered_payment(self):
        invoice = self.invoice()
        self.assertEqual(self.amounts(), (0, 900, 0))
        analytic_before = self.project.balance
        self.pay(invoice)
        self.assertEqual(self.amounts(), (900, 0, 0))
        self.assertEqual(self.receiver.cash_available, 310)
        self.assertAlmostEqual(self.project.balance, analytic_before)

    def test_partial_receipts(self):
        invoice = self.invoice()
        self.pay(invoice, 605)
        self.assertEqual(self.amounts(), (450, 450, 0))
        self.assertEqual(self.receiver.cash_available, 155)
        self.pay(invoice)
        self.assertEqual(self.amounts(), (900, 0, 0))

    def test_partial_payment_rounding_matches_full_invoice(self):
        invoice = self.invoice(base=1)
        self.pay(invoice, 0.33)
        self.pay(invoice, 0.33)
        self.pay(invoice)
        self.assertAlmostEqual(self.project.cash_available, 0.90)
        self.assertAlmostEqual(self.receiver.cash_available, 0.31)

    def test_vendor_payment_uses_base_without_retention(self):
        bill = self.invoice("in_invoice", 200)
        self.assertEqual(self.amounts(), (0, 0, 200))
        self.pay(bill, 121)
        self.assertEqual(self.amounts(), (-100, 0, 100))
        self.assertEqual(self.receiver.cash_available, -21)

    def test_income_then_expense(self):
        self.pay(self.invoice())
        self.pay(self.invoice("in_invoice", 200))
        self.assertEqual(self.amounts(), (700, 0, 0))
        self.assertEqual(self.receiver.cash_available, 268)

    def test_explicit_distribution_replaces_default_retention(self):
        invoice = self.invoice(
            distribution={
                str(self.project.id): 95,
                str(self.receiver.id): 5,
            }
        )
        self.assertEqual(self.project.cash_receivable, 950)
        self.pay(invoice)
        self.assertEqual(self.project.cash_available, 950)
        self.assertEqual(self.receiver.cash_available, 260)

    def test_project_rate_exception_and_receiver_own_income(self):
        self.project.cash_retention_percentage = 0
        self.pay(self.invoice())
        self.assertEqual(self.project.cash_available, 1000)
        self.pay(self.invoice(distribution={str(self.receiver.id): 100}))
        self.assertEqual(self.receiver.cash_available, 1420)

    def test_customer_refund_reverses_income_retention_and_tax(self):
        self.pay(self.invoice())
        self.pay(self.invoice("out_refund"))
        self.assertEqual(self.amounts(), (0, 0, 0))
        self.assertEqual(self.receiver.cash_available, 0)

    def test_supplier_refund(self):
        self.pay(self.invoice("in_invoice", 200))
        self.pay(self.invoice("in_refund", 200))
        self.assertEqual(self.amounts(), (0, 0, 0))

    def test_compensation_does_not_generate_cash(self):
        invoice, refund = self.invoice(), self.invoice("out_refund")
        (invoice | refund).line_ids.filtered(
            lambda line: line.account_id.account_type == "asset_receivable"
        ).reconcile()
        self.assertEqual(self.amounts(), (0, 0, 0))
        self.assertEqual(self.receiver.cash_available, 0)

    def test_old_invoice_collected_after_opening(self):
        invoice = self.invoice(date="2025-12-15")
        self.assertEqual(self.project.cash_receivable, 900)
        self.pay(invoice)
        self.assertEqual(self.project.cash_available, 900)

    def test_before_start_is_not_double_counted(self):
        invoice = self.invoice(date="2025-12-15")
        self.pay(invoice, date="2025-12-20")
        self.assertEqual(self.amounts(), (0, 0, 0))

    def test_draft_cancel_and_direct_advance(self):
        payment = self.env["account.payment"].create(
            {
                "journal_id": self.bank.id,
                "partner_id": self.partner_a.id,
                "partner_type": "customer",
                "payment_type": "inbound",
                "date": self.day,
                "amount": 1210,
                "cash_project_id": self.project.id,
                "cash_base_amount": 1000,
            }
        )
        self.assertEqual(self.project.cash_available, 0)
        payment.action_post()
        self.assertEqual(self.project.cash_available, 900)
        self.assertEqual(self.receiver.cash_available, 310)
        payment.action_cancel()
        self.assertEqual(self.project.cash_available, 0)

    def test_direct_vendor_advance(self):
        payment = self.env["account.payment"].create(
            {
                "journal_id": self.bank.id,
                "partner_id": self.partner_a.id,
                "partner_type": "supplier",
                "payment_type": "outbound",
                "date": self.day,
                "amount": 242,
                "cash_project_id": self.project.id,
                "cash_base_amount": 200,
            }
        )
        payment.action_post()
        self.assertEqual(self.project.cash_available, -200)
        self.assertEqual(self.receiver.cash_available, -42)

    def test_initial_balance_and_internal_transfer(self):
        model = self.env["aicia.project.cash.adjustment"]
        opening = model.create(
            {
                "name": "Opening",
                "date": self.start,
                "destination_id": self.project.id,
                "amount": 500,
            }
        )
        self.assertEqual(self.project.cash_available, 0)
        opening.action_post()
        self.assertEqual(self.project.cash_available, 500)
        transfer = model.create(
            {
                "name": "Transfer",
                "kind": "transfer",
                "date": self.day,
                "source_id": self.project.id,
                "destination_id": self.receiver.id,
                "amount": 200,
            }
        )
        transfer.action_post()
        self.assertEqual(self.project.cash_available, 300)
        self.assertEqual(self.receiver.cash_available, 200)
        action = self.project.action_cash_detail()
        detail = self.env["aicia.project.cash.detail"].search(action["domain"])
        self.assertEqual(set(detail.mapped("movement_type")), {"opening", "transfer"})
        self.assertFalse(detail.mapped("journal_id"))
        self.assertEqual(sum(detail.mapped("amount")), 300)
        with self.assertRaises(UserError):
            opening.write({"amount": 700})
        with self.assertRaises(UserError):
            opening.unlink()
        transfer.action_draft()
        self.assertEqual(self.project.cash_available, 500)

    def test_invalid_opening_and_duplicate(self):
        model = self.env["aicia.project.cash.adjustment"]
        opening = model.create(
            {
                "name": "Opening",
                "date": self.start,
                "destination_id": self.project.id,
                "amount": -50,
            }
        )
        opening.action_post()
        duplicate = opening.copy({"state": "draft"})
        with self.assertRaises(UserError):
            duplicate.action_post()
        duplicate.date = self.day
        with self.assertRaises(UserError):
            duplicate.action_post()

    def test_invalid_transfer_and_retention(self):
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.env["aicia.project.cash.adjustment"].create(
                {
                    "name": "Invalid",
                    "kind": "transfer",
                    "date": self.day,
                    "source_id": self.project.id,
                    "destination_id": self.project.id,
                    "amount": 10,
                }
            )
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.project.cash_retention_percentage = 101

    def test_optional_start_date_and_future_cutoff(self):
        self.env.company.project_cash_start_date = False
        self.pay(self.invoice())
        self.assertEqual(self.project.cash_available, 900)
        self.env.company.project_cash_start_date = self.start
        account = self.project.with_context(cash_to_date="2026-01-09")
        self.assertEqual(account.cash_available, 0)
        self.assertEqual(self.project.cash_available, 900)

    def test_only_accounting_can_register_openings(self):
        user = self.env["res.users"].create(
            {
                "name": "Cash no accountant",
                "login": "cash_no_accountant",
                "group_ids": [Command.set(self.env.ref("base.group_user").ids)],
            }
        )
        with self.assertRaises(AccessError):
            self.env["aicia.project.cash.adjustment"].with_user(user).create(
                {
                    "name": "Forbidden",
                    "date": self.start,
                    "destination_id": self.project.id,
                    "amount": 20,
                }
            )

    def test_detail_matches_balance(self):
        self.pay(self.invoice())
        action = self.project.action_cash_detail()
        lines = self.env[action["res_model"]].search(action["domain"])
        self.assertEqual(sum(lines.mapped("amount")), self.project.cash_available)
        self.assertTrue(lines.payment_id)

    def test_no_tax_invoice_and_combined_analytic_plans(self):
        other_plan = self.env["account.analytic.plan"].create({"name": "Other axis"})
        other = self.env["account.analytic.account"].create(
            {
                "name": "Other axis account",
                "plan_id": other_plan.id,
            }
        )
        invoice = self.invoice(distribution={f"{self.project.id},{other.id}": 100})
        invoice.button_draft()
        invoice.invoice_line_ids.tax_ids = [Command.clear()]
        invoice.action_post()
        self.pay(invoice)
        self.assertEqual(self.project.cash_available, 900)
        self.assertEqual(other.cash_available, 0)
        self.assertEqual(self.receiver.cash_available, 100)

    def test_payment_without_entry_counts_once(self):
        invoice = self.invoice()
        payment = self.env["account.payment"].create(
            {
                "journal_id": self.bank.id,
                "partner_id": self.partner_a.id,
                "partner_type": "customer",
                "payment_type": "inbound",
                "date": self.day,
                "amount": 1210,
                "outstanding_account_id": False,
                "invoice_ids": [Command.set(invoice.ids)],
            }
        )
        payment.outstanding_account_id = False
        payment.action_post()
        self.assertFalse(payment.move_id)
        self.assertEqual(self.amounts(), (900, 0, 0))

    def test_invalid_advance_and_configuration(self):
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.env["account.payment"].create(
                {
                    "journal_id": self.bank.id,
                    "amount": 100,
                    "cash_project_id": self.project.id,
                    "cash_base_amount": 200,
                }
            )
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.env.company.project_cash_receiver_id = False

    def test_unreconcile_removes_invoice_allocation(self):
        outstanding = self.env["account.account"].create(
            {
                "name": "Cash test unreconcile",
                "code": "CASHUNREC",
                "account_type": "asset_current",
                "reconcile": True,
            }
        )
        self.bank.inbound_payment_method_line_ids[:1].payment_account_id = outstanding
        invoice = self.invoice()
        payment = self.pay(invoice)
        self.assertEqual(self.project.cash_available, 900)
        payment.move_id.line_ids.remove_move_reconcile()
        self.assertEqual(self.amounts(), (0, 900, 0))

    def _payroll_entry(self):
        journal = self.env["account.journal"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("type", "=", "general"),
            ],
            limit=1,
        )
        entry = self.env["account.move"].create(
            {
                "journal_id": journal.id,
                "date": self.day,
                "line_ids": [
                    Command.create(
                        {
                            "name": "Payroll cost",
                            "debit": 800,
                            "account_id": self.company_data[
                                "default_account_expense"
                            ].id,
                            "analytic_distribution": {str(self.project.id): 100},
                        }
                    ),
                    Command.create(
                        {
                            "name": "Employee debt",
                            "credit": 800,
                            "account_id": self.partner_a.property_account_payable_id.id,
                            "partner_id": self.partner_a.id,
                        }
                    ),
                ],
            }
        )
        entry.action_post()
        return entry

    def test_payroll_entry_only_consumes_when_disbursed(self):
        entry = self._payroll_entry()
        self.assertEqual(self.project.cash_available, 0)
        self.pay(entry, 800)
        self.assertEqual(self.project.cash_available, -800)

    def test_payroll_payment_without_journal_entry(self):
        entry = self._payroll_entry()
        payment = self.env["account.payment"].create(
            {
                "journal_id": self.bank.id,
                "partner_id": self.partner_a.id,
                "partner_type": "supplier",
                "payment_type": "outbound",
                "date": self.day,
                "amount": 800,
                "invoice_ids": [Command.set(entry.ids)],
            }
        )
        payment.outstanding_account_id = False
        payment.action_post()
        self.assertFalse(payment.move_id)
        self.assertEqual(self.project.cash_available, -800)

    def test_direct_bank_entry_and_its_reversal_without_start_date(self):
        self.env.company.project_cash_start_date = False
        entry = self.env["account.move"].create(
            {
                "journal_id": self.bank.id,
                "date": self.day,
                "line_ids": [
                    Command.create(
                        {
                            "name": "Direct expense",
                            "debit": 200,
                            "account_id": self.company_data[
                                "default_account_expense"
                            ].id,
                            "analytic_distribution": {str(self.project.id): 100},
                        }
                    ),
                    Command.create(
                        {
                            "name": "Bank",
                            "credit": 200,
                            "account_id": self.bank.default_account_id.id,
                        }
                    ),
                ],
            }
        )
        entry.action_post()
        self.assertEqual(self.project.cash_available, -200)
        action = self.project.action_cash_detail()
        detail = self.env["aicia.project.cash.detail"].search(action["domain"])
        self.assertEqual(detail.movement_type, "payment")
        self.assertFalse(detail.payment_id)
        self.assertEqual(detail.move_id, entry)
        self.assertEqual(detail.journal_id, self.bank)
        entry.button_draft()
        self.assertEqual(self.project.cash_available, 0)

    def test_bank_confirmation_does_not_count_registered_receipt_twice(self):
        outstanding = self.env["account.account"].create(
            {
                "name": "Cash test outstanding",
                "code": "CASHOUT",
                "account_type": "asset_current",
                "reconcile": True,
            }
        )
        self.bank.inbound_payment_method_line_ids[:1].payment_account_id = outstanding
        payment = self.pay(self.invoice())
        liquidity, _counterpart, _writeoff = payment._seek_for_lines()
        bank_entry = self.env["account.move"].create(
            {
                "journal_id": self.bank.id,
                "date": self.day,
                "line_ids": [
                    Command.create(
                        {
                            "name": "Bank confirmation",
                            "debit": 1210,
                            "account_id": self.bank.default_account_id.id,
                        }
                    ),
                    Command.create(
                        {
                            "name": "Clear outstanding",
                            "credit": 1210,
                            "account_id": liquidity.account_id.id,
                        }
                    ),
                ],
            }
        )
        bank_entry.action_post()
        (
            bank_entry.line_ids.filtered(
                lambda line: line.account_id == liquidity.account_id
            )
            | liquidity
        ).reconcile()
        self.assertAlmostEqual(self.project.cash_available, 900)

    def test_payment_automatic_distribution_without_start_date(self):
        invoice = self.invoice()
        self.env.company.project_cash_start_date = False
        payment = self.pay(invoice)
        self.assertEqual(
            payment.cash_analytic_distribution,
            {
                str(self.project.id): 90,
                str(self.receiver.id): 10,
            },
        )
        self.assertEqual(
            invoice.invoice_line_ids.analytic_distribution,
            {
                str(self.project.id): 100,
            },
        )

    def test_payment_partial_distribution_and_rate_change(self):
        invoice = self.invoice()
        payment = self.pay(invoice, amount=605)
        self.assertEqual(
            payment.cash_analytic_distribution,
            {
                str(self.project.id): 90,
                str(self.receiver.id): 10,
            },
        )
        self.project.cash_retention_percentage = 5
        self.assertEqual(
            payment.cash_analytic_distribution,
            {
                str(self.project.id): 95,
                str(self.receiver.id): 5,
            },
        )

    def test_payment_explicit_distribution_without_second_retention(self):
        invoice = self.invoice(
            distribution={
                str(self.project.id): 95,
                str(self.receiver.id): 5,
            }
        )
        payment = self.pay(invoice)
        self.assertEqual(
            payment.cash_analytic_distribution,
            {
                str(self.project.id): 95,
                str(self.receiver.id): 5,
            },
        )

    def test_supplier_payment_distribution_without_retention(self):
        payment = self.pay(self.invoice(kind="in_invoice"))
        self.assertEqual(
            payment.cash_analytic_distribution,
            {
                str(self.project.id): 100,
            },
        )

    def test_refund_payment_distribution(self):
        payment = self.pay(self.invoice(kind="out_refund"))
        self.assertEqual(
            payment.cash_analytic_distribution,
            {
                str(self.project.id): 90,
                str(self.receiver.id): 10,
            },
        )

    def test_advance_payment_distribution_and_draft(self):
        payment = self.env["account.payment"].create(
            {
                "payment_type": "inbound",
                "partner_type": "customer",
                "partner_id": self.partner_a.id,
                "journal_id": self.bank.id,
                "amount": 1210,
                "cash_project_id": self.project.id,
                "cash_base_amount": 1000,
                "date": self.day,
            }
        )
        self.assertFalse(payment.cash_analytic_distribution)
        payment.action_post()
        self.assertEqual(
            payment.cash_analytic_distribution,
            {
                str(self.project.id): 90,
                str(self.receiver.id): 10,
            },
        )

    def test_payment_distribution_without_source_or_receiver(self):
        payment = self.env["account.payment"].create(
            {
                "payment_type": "inbound",
                "partner_type": "customer",
                "partner_id": self.partner_a.id,
                "journal_id": self.bank.id,
                "amount": 1210,
                "date": self.day,
            }
        )
        payment.action_post()
        self.assertFalse(payment.cash_analytic_distribution)
        payment.write({"cash_project_id": self.project.id, "cash_base_amount": 0})
        self.assertFalse(payment.cash_analytic_distribution)
        self.env.company.write(
            {
                "project_cash_start_date": False,
                "project_cash_receiver_id": False,
            }
        )
        self.assertFalse(payment.cash_analytic_distribution)

    def test_paid_invoice_computes_without_opening_or_start_date(self):
        invoice = self.invoice()
        self.pay(invoice)
        self.env.company.project_cash_start_date = False
        self.assertEqual(self.project.cash_status, "active")
        self.assertFalse(self.project.cash_start_date)
        self.assertEqual(self.project.cash_available, 900)
        action = self.project.action_cash_detail()
        detail = self.env["aicia.project.cash.detail"].search(action["domain"])
        self.assertEqual(sum(detail.mapped("amount")), 900)
        self.assertFalse(
            self.env["aicia.project.cash.adjustment"].search(
                [
                    ("destination_id", "=", self.project.id),
                ]
            )
        )
        self.env.company.project_cash_start_date = self.start
        self.assertEqual(self.project.cash_status, "active")
        self.assertEqual(str(self.project.cash_start_date), self.start)
        self.assertEqual(self.project.cash_available, 900)
        action = self.project.action_cash_detail()
        detail = self.env["aicia.project.cash.detail"].search(action["domain"])
        self.assertEqual(sum(detail.mapped("amount")), 900)

    def test_cash_status_distinguishes_before_start_and_real_zero(self):
        self.pay(self.invoice())
        before_start = self.project.with_context(cash_to_date="2025-12-31")
        self.assertEqual(before_start.cash_status, "before_start")
        with self.assertRaisesRegex(UserError, "anterior al arranque"):
            before_start.action_cash_detail()
        before_payment = self.project.with_context(cash_to_date="2026-01-05")
        self.assertEqual(before_payment.cash_status, "active")
        self.assertEqual(before_payment.cash_available, 0)
        self.assertEqual(self.project.cash_available, 900)

    def test_shared_project_cash_status_uses_current_company(self):
        self.project.company_id = False
        self.assertEqual(self.project.cash_status, "active")
        self.env.company.write(
            {
                "project_cash_start_date": False,
                "project_cash_receiver_id": False,
            }
        )
        self.assertEqual(self.project.cash_status, "unconfigured")
        self.assertFalse(self.project.cash_start_date)

    def test_no_start_date_counts_past_receipts_payments_and_pending(self):
        self.env.company.project_cash_start_date = False
        self.pay(self.invoice(date="2025-12-01"), date="2025-12-05")
        self.pay(
            self.invoice(kind="in_invoice", base=200, date="2025-12-01"),
            date="2025-12-06",
        )
        self.invoice(base=500)
        self.invoice(kind="in_invoice", base=100)
        self.assertEqual(self.amounts(), (700, 450, 100))
        self.assertEqual(self.receiver.cash_available, 268)
        self.assertEqual(
            self.project.with_context(cash_to_date="2025-12-04").cash_available, 0
        )
        self.env.company.project_cash_start_date = self.start
        self.assertEqual(self.amounts(), (0, 450, 100))

    def test_no_start_date_transfer_and_missing_receiver(self):
        self.env.company.project_cash_start_date = False
        self.pay(self.invoice())
        transfer = self.env["aicia.project.cash.adjustment"].create(
            {
                "name": "Transfer without opening",
                "kind": "transfer",
                "date": self.day,
                "source_id": self.project.id,
                "destination_id": self.receiver.id,
                "amount": 200,
            }
        )
        transfer.action_post()
        self.assertEqual(self.project.cash_available, 700)
        self.assertEqual(self.receiver.cash_available, 510)
        self.env.company.project_cash_receiver_id = False
        self.assertEqual(self.project.cash_status, "unconfigured")
        self.assertFalse(self.service.events())
        self.assertFalse(self.service.totals())
        with self.assertRaisesRegex(UserError, "proyecto receptor"):
            self.project.action_cash_detail()

    def test_explicit_opening_needs_cutoff_but_zero_opening_is_not_required(self):
        self.env.company.project_cash_start_date = False
        self.assertEqual(self.project.cash_status, "active")
        self.assertEqual(self.project.cash_available, 0)
        opening = self.env["aicia.project.cash.adjustment"].create(
            {
                "name": "Opening needs a cutoff",
                "date": self.day,
                "destination_id": self.project.id,
                "amount": 500,
            }
        )
        with self.assertRaisesRegex(UserError, "saldo inicial"):
            opening.action_post()
        self.env.company.project_cash_start_date = self.day
        opening.action_post()
        self.assertEqual(self.project.cash_available, 500)

    def test_cash_smart_button_is_monetary_and_replaces_lower_link(self):
        view = self.env.ref("analytic.view_account_analytic_account_form")
        arch = view._get_combined_arch()
        buttons = arch.xpath("//button[@name='action_cash_detail']")
        self.assertEqual(len(buttons), 1)
        button = buttons[0]
        self.assertEqual(button.getparent().get("name"), "button_box")
        self.assertIn("oe_stat_button", button.get("class"))
        self.assertEqual(
            button.xpath(".//field[@name='cash_available']/@widget"), ["monetary"]
        )
        self.assertIn("not id", button.get("invisible"))

    def test_cash_detail_distinguishes_receipts_payments_and_refunds(self):
        expected = {}
        for kind, base, movement_type in [
            ("out_invoice", 1000, "receipt"),
            ("in_invoice", 200, "payment"),
            ("out_refund", 1000, "payment"),
            ("in_refund", 200, "receipt"),
        ]:
            invoice = self.invoice(kind=kind, base=base)
            payment = self.pay(invoice)
            expected[payment.id] = (invoice.id, movement_type)
        action = self.project.action_cash_detail()
        self.assertEqual(action["view_mode"], "list,form")
        detail = self.env["aicia.project.cash.detail"].search(action["domain"])
        self.assertEqual(len(detail), 4)
        for line in detail:
            self.assertEqual(
                (line.move_id.id, line.movement_type), expected[line.payment_id.id]
            )
            self.assertEqual(line.journal_id, self.bank)
        self.assertEqual(sum(detail.mapped("amount")), self.project.cash_available)
        for movement_type in ("receipt", "payment"):
            filtered = self.env["aicia.project.cash.detail"].search(
                action["domain"] + [("movement_type", "=", movement_type)]
            )
            self.assertEqual(len(filtered), 2)
        grouped = self.env["aicia.project.cash.detail"]._read_group(
            action["domain"], ["movement_type"], ["amount:sum"]
        )
        self.assertEqual(dict(grouped), {"receipt": 1100, "payment": -1100})

    def test_scoped_cash_matches_global_and_skips_unrelated_invoices(self):
        from unittest.mock import patch

        invoice = self.invoice()
        self.pay(invoice, 605)
        other = self.project.copy({"name": "Unrelated cash project"})
        unrelated = self.invoice(distribution={str(other.id): 100})
        self.pay(unrelated)
        expected = dict(self.service.totals()[self.project.id])
        scoped = self.service.for_projects(self.project.ids)
        visited = []
        original = type(scoped)._profile

        def tracked_profile(service, line, seen=None):
            visited.append(line.move_id.id)
            return original(service, line, seen)

        with patch.object(type(scoped), "_profile", tracked_profile):
            actual = dict(scoped.totals()[self.project.id])
        self.assertEqual(actual, expected)
        self.assertNotIn(unrelated.id, visited)
        self.assertIn(invoice.id, visited)
        self.pay(invoice, 605)
        self.assertEqual(self.project.cash_available, 900)
        self.assertEqual(self.project.cash_receivable, 0)
        self.assertEqual(
            dict(
                self.service.for_projects(self.receiver.ids).totals()[self.receiver.id]
            ),
            dict(self.service.totals()[self.receiver.id]),
        )

    def test_empty_project_scope_does_not_read_cash_history(self):
        self.pay(self.invoice())
        other = self.project.copy({"name": "Empty cash project"})
        scoped = self.service.for_projects(other.ids)
        self.assertFalse(scoped.env.context["cash_scope_move_ids"])
        self.assertFalse(scoped.events())
        self.assertEqual(other.cash_available, 0)
