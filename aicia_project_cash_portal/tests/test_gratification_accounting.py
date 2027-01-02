from odoo import Command
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestGratificationAccounting(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context={**cls.env.context, "tracking_disable": True})
        cls.company = cls.env.company
        cls.plan = cls.env["account.analytic.plan"].create(
            {"name": "Gratification test"}
        )
        cls.project, cls.receiver = cls.env["account.analytic.account"].create(
            [
                {
                    "name": "PDI project",
                    "plan_id": cls.plan.id,
                    "company_id": cls.company.id,
                },
                {
                    "name": "Receiver",
                    "plan_id": cls.plan.id,
                    "company_id": cls.company.id,
                },
            ]
        )
        cls.liability = cls.env["account.account"].create(
            {
                "code": "475GRATX",
                "name": "IRPF test",
                "account_type": "liability_current",
                "reconcile": True,
                "company_ids": [Command.set(cls.company.ids)],
            }
        )
        cls.company.write(
            {
                "project_cash_start_date": False,
                "project_cash_receiver_id": cls.receiver.id,
                "gratification_withholding_account_id": cls.liability.id,
            }
        )
        cls.partner = cls.env["res.partner"].create({"name": "Test PDI"})
        cls.bank = cls.env["account.journal"].search(
            [
                ("company_id", "=", cls.company.id),
                ("type", "=", "bank"),
            ],
            limit=1,
        )

    def request(self, amount=7200, **values):
        return self.env["portal.hr.expensive.request"].create(
            {
                "user_id": self.env.uid,
                "type": "gratificacion",
                "status": "approve",
                "project": self.project.id,
                "gratification_amount": amount,
                "gratification_beneficiary": self.partner.name,
                "gratification_partner_id": self.partner.id,
                **values,
            }
        )

    def wizard(self, request, date="2026-01-10"):
        return self.env["portal.gratification.payment"].create(
            {
                "request_id": request.id,
                "journal_id": self.bank.id,
                "date": date,
            }
        )

    def post(self, amount=7200, date="2026-01-10"):
        request = self.request(amount)
        wizard = self.wizard(request, date)
        wizard.action_post()
        return request.gratification_move_id

    def settle(self, move, amount=1080, date="2026-04-20"):
        entry = self.env["account.move"].create(
            {
                "journal_id": self.bank.id,
                "date": date,
                "line_ids": [
                    Command.create(
                        {
                            "name": "Modelo 111",
                            "account_id": self.liability.id,
                            "debit": amount,
                        }
                    ),
                    Command.create(
                        {
                            "name": "Banco",
                            "account_id": self.bank.default_account_id.id,
                            "credit": amount,
                        }
                    ),
                ],
            }
        )
        entry.action_post()
        (
            entry.line_ids.filtered(lambda line: line.account_id == self.liability)
            | move.gratification_tax_line_id
        ).reconcile()
        return entry

    def test_journal_matches_7200_example_without_invoice(self):
        request = self.request()
        self.assertEqual(self.project.cash_available, 0)
        self.assertEqual(request.gratification_pending_amount, 7200)
        wizard = self.wizard(request)
        self.assertEqual((wizard.net, wizard.withholding), (6120, 1080))
        wizard.action_post()
        move = request.gratification_move_id
        self.assertEqual((move.move_type, move.state), ("entry", "posted"))
        self.assertEqual(len(move.line_ids), 4)
        self.assertFalse(request.gratification_bill_id)
        self.assertEqual(move.gratification_tax_line_id.credit, 1080)
        expenses = move.line_ids.filtered(lambda line: line.debit)
        self.assertEqual(sum(expenses.mapped("debit")), 7200)
        self.assertTrue(
            all(
                line.analytic_distribution == {str(self.project.id): 100}
                for line in expenses
            )
        )
        self.assertFalse(
            any(
                move.line_ids.filtered(lambda line: line.credit).mapped(
                    "analytic_distribution"
                )
            )
        )
        self.assertTrue(request.is_paid)
        self.assertEqual(request.gratification_pending_amount, 0)
        self.assertEqual(self.project.cash_available, -7200)
        self.assertEqual(self.project.cash_payable, 1080)
        self.assertEqual(self.receiver.cash_available, 0)
        action = self.project.action_cash_detail()
        detail = self.env[action["res_model"]].search(action["domain"])
        self.assertEqual(sum(detail.mapped("amount")), -7200)
        self.assertEqual(
            detail.filtered("reserve_amount").movement_type, "irpf_reserve"
        )

    def test_partial_and_full_irpf_settlement_does_not_charge_twice(self):
        move = self.post()
        self.settle(move, 540)
        self.assertEqual(self.project.cash_available, -7200)
        self.assertEqual(self.project.cash_payable, 540)
        historical = self.project.with_context(cash_to_date="2026-04-19")
        self.assertEqual(historical.cash_available, -7200)
        self.assertEqual(historical.cash_payable, 1080)
        self.settle(move, 540, date="2026-07-20")
        self.assertEqual(self.project.cash_available, -7200)
        self.assertEqual(self.project.cash_payable, 0)

    def test_opening_already_reserves_old_retention(self):
        move = self.post(date="2025-12-10")
        self.company.project_cash_start_date = "2026-01-01"
        opening = self.env["aicia.project.cash.adjustment"].create(
            {
                "name": "Opening net of reserves",
                "date": "2026-01-01",
                "destination_id": self.project.id,
                "amount": 2800,
            }
        )
        opening.action_post()
        self.assertEqual(self.project.cash_available, 2800)
        self.settle(move)
        self.assertEqual(self.project.cash_available, 2800)
        self.assertEqual(self.project.cash_payable, 0)

    def test_duplicate_wizard_and_manual_mark_are_rejected(self):
        request = self.request()
        first, second = self.wizard(request), self.wizard(request)
        first.action_post()
        with self.assertRaises(UserError):
            second.action_post()
        with self.assertRaises(UserError):
            request.action_mark_paid()
        self.assertEqual(
            self.env["account.move"].search_count(
                [("gratification_request_id", "=", request.id)]
            ),
            1,
        )
        with self.assertRaises(UserError):
            request.write({"gratification_amount": 8000})
        with self.assertRaises(UserError):
            request.unlink()
        with self.assertRaises(UserError):
            request.write({"gratification_move_id": False})
        with self.assertRaises(UserError):
            request.gratification_move_id.write({"gratification_request_id": False})
        with self.assertRaises(UserError):
            request.gratification_move_id.line_ids.write(
                {
                    "analytic_distribution": {str(self.receiver.id): 100},
                }
            )

    def test_personal_subaccounts_are_reused(self):
        first = self.post()
        accounts = first.line_ids.filtered(lambda line: line.debit).account_id
        second = self.post(1000)
        self.assertEqual(
            second.line_ids.filtered(lambda line: line.debit).account_id, accounts
        )
        self.assertEqual({account.code[:3] for account in accounts}, {"610", "611"})
        other = self.env["res.partner"].create({"name": "Other PDI"})
        self.assertFalse(
            set(other._gratification_accounts(self.company)) & set(accounts)
        )

    def test_missing_configuration_and_approval_are_rejected(self):
        request = self.request(status="approved_by_boss_group")
        with self.assertRaises(UserError):
            request.action_pay_gratification()
        request.status = "approve"
        self.company.gratification_withholding_account_id = False
        with self.assertRaises(UserError):
            self.wizard(request).action_post()
        self.assertFalse(request.gratification_move_id)

    def test_non_accountant_cannot_post(self):
        user = self.env["res.users"].create(
            {
                "name": "No accounting",
                "login": "gratification_no_accounting",
                "group_ids": [Command.set(self.env.ref("base.group_user").ids)],
            }
        )
        request = self.request()
        wizard = self.wizard(request)
        with self.assertRaises(AccessError):
            request.with_user(user).action_pay_gratification()
        with self.assertRaises(AccessError):
            wizard.with_user(user).action_post()

    def test_draft_reset_and_reversal_release_reserve(self):
        move = self.post()
        request = move.gratification_request_id
        move.button_draft()
        self.assertFalse(request.is_paid)
        self.assertEqual(request.gratification_pending_amount, 7200)
        self.assertEqual(self.project.cash_available, 0)
        move.action_post()
        self.assertTrue(request.is_paid)
        reversal = move._reverse_moves([{"date": "2026-01-11"}], cancel=True)
        if reversal.state != "posted":
            reversal.action_post()
        self.assertFalse(request.is_paid)
        self.assertEqual(self.project.cash_available, 0)
        self.assertEqual(self.project.cash_payable, 0)

    def test_altered_entry_cannot_be_reposted(self):
        move = self.post()
        move.button_draft()
        expense = move.line_ids.filtered(lambda line: line.debit)
        expense.write({"analytic_distribution": {str(self.receiver.id): 100}})
        with self.assertRaises(UserError):
            move.action_post()
        self.assertEqual(self.project.cash_available, 0)

    def test_combined_tax_settlement_preserves_each_project_balance(self):
        first = self.post()
        other = self.project.copy({"name": "Other PDI project"})
        request = self.request(amount=1000, project=other.id)
        self.wizard(request).action_post()
        second = request.gratification_move_id
        entry = self.env["account.move"].create(
            {
                "journal_id": self.bank.id,
                "date": "2026-04-20",
                "line_ids": [
                    Command.create(
                        {
                            "name": "IRPF first",
                            "account_id": self.liability.id,
                            "debit": 1080,
                        }
                    ),
                    Command.create(
                        {
                            "name": "IRPF second",
                            "account_id": self.liability.id,
                            "debit": 150,
                        }
                    ),
                    Command.create(
                        {
                            "name": "Bank",
                            "account_id": self.bank.default_account_id.id,
                            "credit": 1230,
                        }
                    ),
                ],
            }
        )
        entry.action_post()
        for source, label in [(first, "IRPF first"), (second, "IRPF second")]:
            (
                source.gratification_tax_line_id
                | entry.line_ids.filtered(
                    lambda line, current=label: line.name == current
                )
            ).reconcile()
        self.assertEqual(self.project.cash_available, -7200)
        self.assertEqual(other.cash_available, -1000)
        self.assertEqual(self.project.cash_payable, 0)
        self.assertEqual(other.cash_payable, 0)
