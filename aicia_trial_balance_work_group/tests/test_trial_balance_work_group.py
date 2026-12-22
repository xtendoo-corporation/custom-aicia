# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged
from odoo.tools import SQL

from odoo.addons.account_reports.tests.common import TestAccountReportsCommon


@tagged("post_install", "-at_install")
class TestTrialBalanceWorkGroup(TestAccountReportsCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.user.group_ids += cls.env.ref("analytic.group_analytic_accounting")
        cls.report = cls.env.ref("account_reports.trial_balance_report")
        cls.date_from = "2025-01-01"
        cls.date_to = "2025-12-31"

        plan = cls.env["account.analytic.plan"].create({"name": "Proyectos AICIA test"})
        cls.group_1 = cls.env["portal.work.group"].create(
            {"name": "Grupo 1", "code": "G1"}
        )
        cls.group_2 = cls.env["portal.work.group"].create(
            {"name": "Grupo 2", "code": "G2"}
        )
        cls.group_empty = cls.env["portal.work.group"].create(
            {"name": "Grupo vacío", "code": "G0"}
        )
        cls.analytic_1 = cls._create_analytic(plan, "AA1", cls.group_1)
        cls.analytic_2 = cls._create_analytic(plan, "AA2", cls.group_1)
        cls.analytic_3 = cls._create_analytic(plan, "AA3", cls.group_2)
        cls.analytic_no_group = cls._create_analytic(plan, "AA4", False)
        cls.analytic_archived = cls._create_analytic(plan, "AA5", cls.group_2)

        expense = cls.company_data["default_account_expense"]
        payable = cls.company_data["default_account_payable"]
        # Expense amounts and distributions; payable lines have no distribution.
        cases = [
            (100.0, {cls.analytic_1.id: 100.0}),
            (200.0, {cls.analytic_1.id: 60.0, cls.analytic_2.id: 40.0}),
            (30.0, {cls.analytic_3.id: 100.0}),
            (50.0, {cls.analytic_3.id: 90.0}),
            (50.0, {cls.analytic_1.id: 50.0, cls.analytic_3.id: 50.0}),
            (70.0, False),
            (10.0, {cls.analytic_archived.id: 100.0}),
            (25.0, {cls.analytic_no_group.id: 100.0}),
        ]
        for amount, distribution in cases:
            cls.env["account.move"].create(
                {
                    "move_type": "entry",
                    "date": "2025-03-01",
                    "journal_id": cls.company_data["default_journal_misc"].id,
                    "line_ids": [
                        Command.create(
                            {
                                "account_id": expense.id,
                                "debit": amount,
                                "credit": 0.0,
                                "analytic_distribution": distribution or False,
                            }
                        ),
                        Command.create(
                            {"account_id": payable.id, "debit": 0.0, "credit": amount}
                        ),
                    ],
                }
            ).action_post()
        # Archive after posting; archived accounts cannot receive new entries.
        cls.analytic_archived.active = False

    @classmethod
    def _create_analytic(cls, plan, name, work_group):
        return cls.env["account.analytic.account"].create(
            {
                "name": name,
                "plan_id": plan.id,
                "work_group_id": work_group.id if work_group else False,
            }
        )

    def _get_options(self, analytic_account_ids=None):
        default_options = {}
        if analytic_account_ids is not None:
            default_options["analytic_accounts"] = analytic_account_ids
        return self._generate_options(
            self.report,
            self.date_from,
            self.date_to,
            default_options=default_options,
        )

    def _get_report_sum(self, column, analytic_account_ids=None):
        """Sum of a move line column in the report query for the analytic filter."""
        options = self._get_options(analytic_account_ids)
        query = self.report._get_report_query(options, "strict_range")
        self.env.cr.execute(
            SQL(
                "SELECT COALESCE(SUM(account_move_line.%s), 0) FROM %s WHERE %s",
                SQL(column),
                query.from_clause,
                query.where_clause,
            )
        )
        return self.env.cr.fetchone()[0]

    def _get_balance_sum(self, analytic_account_ids=None):
        return self._get_report_sum("balance", analytic_account_ids)

    def _open_wizard(self, work_group, user=None):
        wizard = (
            self.env["aicia.trial.balance.work.group.wizard"]
            .with_user(user or self.env.user)
            .create({"work_group_id": work_group.id})
        )
        return wizard.with_context(
            work_group_report_options=self._get_options(),
        )

    def test_no_analytic_filter_matches_unfiltered_report(self):
        options = self._get_options()
        self.assertFalse(options.get("analytic_accounts"))
        # Double entry: total balance is zero; the debit side holds all 535.
        self.assertAlmostEqual(self._get_balance_sum(), 0.0)
        self.assertAlmostEqual(self._get_report_sum("debit"), 535.0)
        self.assertTrue(self.report._get_lines(options))

    def test_group_balance_includes_lines_touching_its_accounts(self):
        # Group 1 (AA1, AA2): 100 + 200 + mixed 50 (touches AA1) = 350.
        self.assertAlmostEqual(
            self._get_balance_sum([self.analytic_1.id, self.analytic_2.id]),
            350.0,
        )
        # Group 2 (AA3, archived AA5): 30 + 50 + mixed 50 + 10 = 140.
        self.assertAlmostEqual(
            self._get_balance_sum([self.analytic_3.id, self.analytic_archived.id]),
            140.0,
        )

    def test_wizard_reopens_report_with_group_analytic_accounts(self):
        wizard = self._open_wizard(self.group_2)
        action = wizard.action_apply()

        group_accounts = self.analytic_3 | self.analytic_archived
        self.assertEqual(action["tag"], "account_report")
        self.assertEqual(action["context"], {"report_id": self.report.id})
        self.assertTrue(action["params"]["ignore_session"])
        self.assertEqual(
            sorted(action["params"]["options"]["analytic_accounts"]),
            sorted(group_accounts.ids),
        )
        self.assertEqual(action["params"]["options"]["report_id"], self.report.id)

    def test_wizard_keeps_other_report_options(self):
        wizard = self._open_wizard(self.group_1)
        options = self._get_options()
        options["date"]["date_from"] = "2025-02-01"
        action = wizard.with_context(work_group_report_options=options).action_apply()
        self.assertEqual(action["params"]["options"]["date"]["date_from"], "2025-02-01")

    def test_wizard_replaces_previous_analytic_selection(self):
        options = self._get_options([self.analytic_no_group.id])
        action = (
            self._open_wizard(self.group_1)
            .with_context(work_group_report_options=options)
            .action_apply()
        )
        self.assertNotIn(
            self.analytic_no_group.id,
            action["params"]["options"]["analytic_accounts"],
        )

    def test_group_without_analytic_accounts_raises(self):
        with self.assertRaisesRegex(UserError, "no tiene cuentas analíticas"):
            self._open_wizard(self.group_empty).action_apply()

    def test_wizard_requires_analytic_accounting_group(self):
        user = new_test_user(
            self.env, login="no_analytic_user", groups="base.group_user"
        )
        with self.assertRaisesRegex(UserError, "contabilidad analítica"):
            self._open_wizard(self.group_1, user=user).action_apply()

    def test_report_lines_render_with_group_selected(self):
        options = self._get_options([self.analytic_1.id, self.analytic_2.id])
        self.assertTrue(self.report._get_lines(options))

    def test_trial_balance_has_work_group_button(self):
        options = self._get_options()
        buttons = [button["action"] for button in options["buttons"]]
        self.assertIn("action_open_work_group_wizard", buttons)

    def test_open_wizard_action_carries_report_options(self):
        options = self._get_options()
        action = (
            self.env["account.trial.balance.report.handler"]
            .with_context(active_test=False)
            .action_open_work_group_wizard(options)
        )
        self.assertEqual(action["res_model"], "aicia.trial.balance.work.group.wizard")
        self.assertEqual(action["context"]["work_group_report_options"], options)

    def _button_names(self, options):
        return [button["name"] for button in options["buttons"]]

    def test_button_shows_selected_group_after_wizard(self):
        action = self._open_wizard(self.group_2).action_apply()
        self.assertEqual(action["params"]["options"]["work_group_id"], self.group_2.id)
        options = self.report.get_options(action["params"]["options"])
        self.assertIn("Grupo de trabajo: Grupo 2", self._button_names(options))
        self.assertEqual(options["work_group_id"], self.group_2.id)

    def test_button_name_resets_when_analytic_filter_is_changed(self):
        action = self._open_wizard(self.group_1).action_apply()
        previous_options = {
            **action["params"]["options"],
            "analytic_accounts": [self.analytic_no_group.id],
        }
        options = self.report.get_options(previous_options)
        self.assertIn("Grupo de trabajo", self._button_names(options))
        self.assertNotIn("Grupo de trabajo: Grupo 1", self._button_names(options))
        self.assertIsNone(options["work_group_id"])

    def test_button_name_without_work_group(self):
        options = self._get_options()
        self.assertIn("Grupo de trabajo", self._button_names(options))
