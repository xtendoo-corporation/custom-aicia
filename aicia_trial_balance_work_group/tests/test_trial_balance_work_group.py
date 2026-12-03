# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import Command
from odoo.tests import tagged
from odoo.tools import SQL

from odoo.addons.account_reports.tests.common import TestAccountReportsCommon

from ..models.account_trial_balance_report import WORK_GROUP_UNASSIGNED


@tagged("post_install", "-at_install")
class TestTrialBalanceWorkGroup(TestAccountReportsCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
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

    def _get_options(self, work_group_id):
        return self._generate_options(
            self.report,
            self.date_from,
            self.date_to,
            default_options={"work_group_id": work_group_id},
        )

    def _get_balance_sum(self, work_group_id):
        """Sum of the balance of the report query for the given work group selection."""
        options = self._get_options(work_group_id)
        query = self.report._get_report_query(options, "strict_range")
        self.env.cr.execute(
            SQL(
                "SELECT COALESCE(SUM(account_move_line.balance), 0) FROM %s WHERE %s",
                query.from_clause,
                query.where_clause,
            )
        )
        return self.env.cr.fetchone()[0]

    def test_no_selection_matches_unfiltered_report(self):
        options = self._get_options(None)
        self.assertIsNone(options["work_group_id"])
        self.assertEqual(self._get_balance_sum(None), 0.0)
        self.assertTrue(self.report._get_lines(options))

    def test_group_keeps_only_fully_distributed_lines_of_that_group(self):
        # Group 1: 100 + 200. Group 2: 30 + 10 (archived AA5).
        self.assertAlmostEqual(self._get_balance_sum(self.group_1.id), 300.0)
        self.assertAlmostEqual(self._get_balance_sum(self.group_2.id), 40.0)

    def test_partial_mixed_and_undistributed_lines_go_to_unassigned(self):
        # Debits: partial 50 + mixed 50 + undistributed 70.
        # Credits: all payable lines (510).
        self.assertAlmostEqual(self._get_balance_sum(WORK_GROUP_UNASSIGNED), -340.0)

    def test_groups_and_unassigned_reconcile_with_total(self):
        total = self._get_balance_sum(None)
        buckets = (
            self._get_balance_sum(self.group_1.id)
            + self._get_balance_sum(self.group_2.id)
            + self._get_balance_sum(WORK_GROUP_UNASSIGNED)
        )
        self.assertAlmostEqual(buckets, total)

    def test_work_group_options_list_unassigned_and_groups(self):
        options = self._get_options(None)
        self.assertEqual(
            options["work_group_options"],
            [
                [WORK_GROUP_UNASSIGNED, "Sin grupo"],
                [self.group_1.id, "Grupo 1"],
                [self.group_2.id, "Grupo 2"],
            ],
        )

    def test_report_lines_render_with_group_selected(self):
        lines = self.report._get_lines(self._get_options(self.group_1.id))
        self.assertTrue(lines)
