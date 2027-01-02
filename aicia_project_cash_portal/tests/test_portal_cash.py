from types import SimpleNamespace
from unittest.mock import patch

from lxml import etree

from odoo import Command, fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.portal_requests.controllers.portal_main import (
    PortalRequestsCustomerPortal,
)
from odoo.addons.portal_requests.tests.common import ensure_employee_debt_account


@tagged("post_install", "-at_install")
class TestPortalCash(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.group = cls.env["portal.work.group"].create(
            {
                "name": "Cash team",
                "code": "CASH-TEST",
            }
        )
        cls.plan = cls.env["account.analytic.plan"].create({"name": "Portal cash"})
        cls.project, cls.receiver = cls.env["account.analytic.account"].create(
            [
                {
                    "name": "Cash project",
                    "company_id": cls.env.company.id,
                    "plan_id": cls.plan.id,
                    "work_group_id": cls.group.id,
                },
                {
                    "name": "Receiver",
                    "company_id": cls.env.company.id,
                    "plan_id": cls.plan.id,
                },
            ]
        )
        cls.env.company.write(
            {
                "project_cash_start_date": fields.Date.today(),
                "project_cash_receiver_id": cls.receiver.id,
            }
        )
        cls.opening = cls.env["aicia.project.cash.adjustment"].create(
            {
                "name": "Opening",
                "date": fields.Date.today(),
                "destination_id": cls.project.id,
                "amount": 500,
            }
        )
        cls.opening.action_post()

    def _account(self, account_type, code):
        return self.env["account.account"].create(
            {"name": code, "code": code, "account_type": account_type}
        )

    def _imported_project_moves(self):
        """Asientos como los importa AiciaWIN: tipo asiento, sin facturas ni pagos,
        y con el proyecto también en las cuentas de balance."""
        customer = self._account("asset_receivable", "T43000")
        customer.reconcile = True
        bank = self._account("asset_cash", "T57200")
        income = self._account("income", "T70500")
        vat = self._account("liability_current", "T47700")
        project = {str(self.project.id): 100}
        receiver = {str(self.receiver.id): 100}
        invoice = [
            (customer, 35848.34, project),
            (income, -29626.73, project),
            (vat, -6221.61, project),
        ]
        receipt = [
            (bank, 35848.34, receiver),
            (customer, -35848.34, project),
            (vat, 6221.61, project),
            (vat, -6221.61, receiver),
            (income, 2962.67, project),
            (income, -2962.67, receiver),
        ]
        journal = self.env["account.journal"].search(
            [("company_id", "=", self.env.company.id), ("type", "=", "general")],
            limit=1,
        )
        for lines in (invoice, receipt):
            self.env["account.move"].create(
                {
                    "journal_id": journal.id,
                    "date": fields.Date.today(),
                    "line_ids": [
                        Command.create(
                            {
                                "name": "Importado",
                                "account_id": account.id,
                                "debit": max(balance, 0),
                                "credit": max(-balance, 0),
                                "analytic_distribution": distribution,
                            }
                        )
                        for account, balance, distribution in lines
                    ],
                }
            ).action_post()

    def test_imported_moves_match_portal_movements(self):
        self.opening.action_draft()
        self.env.company.project_cash_start_date = False
        self._imported_project_moves()
        expense = self.env["portal.hr.expensive.request"].create(
            {
                "user_id": self.env.user.id,
                "type": "gratificacion",
                "project": self.project.id,
                "work_group_id": self.group.id,
            }
        )
        total = self.project._portal_movement_values()["total"]
        self.assertAlmostEqual(total, 26664.06, 2)
        self.assertAlmostEqual(self.project.balance, total, 2)
        self.assertAlmostEqual(self.project.portal_balance, total, 2)
        self.assertAlmostEqual(self.group.portal_balance, total, 2)
        self.assertAlmostEqual(expense.project_credit, total, 2)
        self.assertAlmostEqual(expense.group_credit, total, 2)
        self.assertAlmostEqual(expense._get_balance_work_group(), total, 2)
        # El disponible por caja no sabe leer estos asientos.
        self.assertNotAlmostEqual(self.project.cash_available, total, 2)

    def test_project_pages_show_the_movements_balance(self):
        for name in ("portal_my_projects", "portal_my_project_detail"):
            arch = self.env.ref(f"portal_requests.{name}")._get_combined_arch()
            self.assertTrue(arch.xpath("//span[@t-esc='project.balance']"))
            self.assertFalse(arch.xpath("//span[starts-with(@t-esc, 'project.cash_')]"))
        expense = self.env.ref("portal_requests.portal_my_expense_detail")
        arch = expense._get_combined_arch()
        self.assertTrue(arch.xpath("//span[@t-field='expense.project_credit']"))
        self.assertFalse(arch.xpath("//span[@t-field='expense.project_receivable']"))
        self.assertFalse(arch.xpath("//span[@t-field='expense.project_payable']"))

    def test_expense_template_works_with_older_portal_layout(self):
        parent = self.env.ref("portal_requests.portal_my_expense_detail")
        original = etree.fromstring(parent.arch_db.encode())
        for node in original.xpath("//span[@t-field='expense.project_credit']/../.."):
            node.getparent().remove(node)
        parent.arch_db = etree.tostring(original, encoding="unicode")
        combined = parent._get_combined_arch()
        self.assertTrue(combined.xpath("//span[@t-field='expense.project_credit']"))

    def test_administrative_and_secretary_visibility_is_preserved(self):
        self._imported_project_moves()
        controller = PortalRequestsCustomerPortal()
        for xmlid, hidden in (
            ("group_administrative", True),
            ("group_secretary", False),
        ):
            user = self.env["res.users"].create(
                {
                    "name": xmlid,
                    "login": f"cash_{xmlid}",
                    "group_ids": [
                        Command.set(self.env.ref(f"portal_requests.{xmlid}").ids)
                    ],
                }
            )
            self.assertEqual(controller._hide_project_financials(user), hidden)
            project = self.project.with_user(user).sudo()
            self.assertEqual(project.cash_available == 0, hidden)
            self.assertAlmostEqual(
                project.portal_balance, 0 if hidden else 26664.06, 2
            )

    def test_export_respects_financial_visibility(self):
        self._imported_project_moves()
        controller = PortalRequestsCustomerPortal()
        fake_request = SimpleNamespace(
            env=self.env,
            make_response=lambda data, headers: (data, headers),
        )
        path = "odoo.addons.portal_requests.controllers.portal_main.request"
        for hidden in (True, False):
            values = {
                "hide_financials": hidden,
                "groupby": "none",
                "project_groups": [{"label": "Projects", "projects": self.project}],
            }
            with (
                patch(path, fake_request),
                patch.object(
                    controller,
                    "_get_analytic_project_listing_values",
                    return_value=values,
                ),
            ):
                content, _headers = (
                    controller.portal_my_projects_export.original_endpoint(controller)
                )
            content = content.decode("utf-8-sig")
            self.assertEqual("Saldo" in content, not hidden)
            self.assertEqual("26.664,06" in content, not hidden)

    def test_approval_type_uses_existing_state_field(self):
        approval_type = self.env["type.approval"].create({"name": "Cash approval"})
        self.env["document.approval"].create(
            {
                "type_id": approval_type.id,
                "description": "Pending",
                "user_id": self.env.uid,
            }
        )
        self.assertEqual(approval_type.count_unapproved, 1)

    def _employee_reimbursement(self, no_entry=False):
        ensure_employee_debt_account(self.env)
        vendor = self.env["res.partner"].create({"name": "Cash employee vendor"})
        employee = self.env["hr.employee"].create(
            {
                "name": "Cash employee",
                "work_contact_id": vendor.id,
            }
        )
        account = self.env["account.account"].search(
            [
                ("company_ids", "in", self.env.company.id),
                ("account_type", "=", "expense"),
            ],
            limit=1,
        )
        invoice = self.env["account.move"].create(
            {
                "move_type": "in_invoice",
                "partner_id": vendor.id,
                "paid_by_employee_id": employee.id,
                "invoice_date": fields.Date.today(),
                "invoice_line_ids": [
                    Command.create(
                        {
                            "name": "Paid by employee",
                            "price_unit": 100,
                            "account_id": account.id,
                            "tax_ids": [Command.clear()],
                            "analytic_distribution": {str(self.project.id): 100},
                        }
                    )
                ],
            }
        )
        invoice.action_post()
        self.assertEqual(invoice.amount_residual, 0)
        self.assertEqual(self.project.cash_payable, 100)
        self.assertEqual(self.project.cash_available, 500)
        bank = self.env["account.journal"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("type", "=", "bank"),
            ],
            limit=1,
        )
        if no_entry:
            payment = self.env["account.payment"].create(
                {
                    "journal_id": bank.id,
                    "date": fields.Date.today(),
                    "amount": 100,
                    "partner_type": "supplier",
                    "payment_type": "outbound",
                    "partner_id": vendor.id,
                    "invoice_ids": [Command.set(invoice.employee_transfer_move_id.ids)],
                }
            )
            payment.outstanding_account_id = False
            payment.action_post()
            self.assertFalse(payment.move_id)
        else:
            self.env["account.payment.register"].with_context(
                active_model="account.move",
                active_ids=invoice.employee_transfer_move_id.ids,
            ).create({"journal_id": bank.id})._create_payments()
        self.assertEqual(self.project.cash_available, 400)
        self.assertEqual(self.project.cash_payable, 0)

    def test_employee_reimbursement_retains_pending_until_aicia_pays(self):
        self._employee_reimbursement()

    def test_employee_reimbursement_without_payment_entry(self):
        self._employee_reimbursement(no_entry=True)
