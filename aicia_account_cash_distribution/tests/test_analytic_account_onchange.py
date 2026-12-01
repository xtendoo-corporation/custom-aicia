from odoo import Command
from odoo.tests import Form, TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestAnalyticAccountOnchange(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.plan = cls.env["account.analytic.plan"].create({"name": "NewId regression"})
        cls.accounts = cls.env["account.analytic.account"]
        cls.margin_fields = (
            "project_income",
            "project_expense",
            "project_margin",
            "project_margin_line_count",
            "distribution_move_count",
        )

    def test_new_account_has_zero_margin_and_counters(self):
        account = self.accounts.new({"name": "Unsaved", "plan_id": self.plan.id})
        for field in self.margin_fields:
            self.assertEqual(account[field], 0)
        if "journal_item_count" in account._fields:
            self.assertEqual(account.journal_item_count, 0)

    def test_rpc_onchange_for_new_account(self):
        names = ["name", "plan_id", *self.margin_fields]
        for optional in (
            "journal_item_count",
            "cash_available",
            "cash_receivable",
            "cash_payable",
        ):
            if optional in self.accounts._fields:
                names.append(optional)
        result = self.accounts.onchange(
            {
                "name": "New RPC project",
                "plan_id": self.plan.id,
                "company_id": self.env.company.id,
            },
            [],
            {name: {} for name in names},
        )
        self.assertIn("value", result)
        for field in self.margin_fields:
            self.assertEqual(result["value"][field], 0)

    def test_create_using_actual_form_view(self):
        director = self.env.ref(
            "portal_requests.group_director_manager",
            raise_if_not_found=False,
        )
        if director:
            self.env.user.group_ids = [Command.link(director.id)]
        with Form(self.accounts) as form:
            form.name = "Project created through form"
            form.plan_id = self.plan
        self.assertTrue(form.record.id)
        self.assertEqual(form.record.project_margin, 0)

    def test_edit_snapshot_preserves_existing_margin_and_counts(self):
        account = self.accounts.create({"name": "Saved", "plan_id": self.plan.id})
        ledger = self.env["account.account"].create(
            [
                {
                    "name": "Regression income",
                    "code": "799999901",
                    "account_type": "income",
                },
                {
                    "name": "Regression cost",
                    "code": "699999901",
                    "account_type": "expense",
                },
                {
                    "name": "Regression counterpart",
                    "code": "499999901",
                    "account_type": "asset_current",
                },
            ]
        )
        journal = self.env["account.journal"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("type", "=", "general"),
            ],
            limit=1,
        )
        move = self.env["account.move"].create(
            {
                "journal_id": journal.id,
                "is_cash_distribution_move": True,
                "distribution_source_analytic_ids": [Command.set(account.ids)],
                "line_ids": [
                    Command.create(
                        {
                            "account_id": ledger[0].id,
                            "credit": 1000,
                            "analytic_distribution": {str(account.id): 100},
                        }
                    ),
                    Command.create(
                        {
                            "account_id": ledger[1].id,
                            "debit": 200,
                            "analytic_distribution": {str(account.id): 100},
                        }
                    ),
                    Command.create({"account_id": ledger[2].id, "debit": 800}),
                ],
            }
        )
        move.action_post()
        edited = self.accounts.new(
            {"name": "Edited", "plan_id": self.plan.id}, origin=account
        )
        self.assertEqual(edited.project_income, 1000)
        self.assertEqual(edited.project_expense, 200)
        self.assertEqual(edited.project_margin, 800)
        self.assertEqual(edited.project_margin_line_count, 2)
        self.assertEqual(edited.distribution_move_count, 1)
        if "journal_item_count" in edited._fields:
            self.assertEqual(edited.journal_item_count, 2)
