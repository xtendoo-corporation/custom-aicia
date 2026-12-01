from types import SimpleNamespace
from unittest.mock import patch

from lxml import etree

from odoo import Command, fields
from odoo.tests import TransactionCase, tagged

from odoo.addons.aicia_project_cash_portal.controllers.portal_cash import (
    ProjectCashPortal,
)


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

    def test_group_sum_and_request_use_available(self):
        expense = self.env["portal.hr.expensive.request"].create(
            {
                "user_id": self.env.user.id,
                "type": "gratificacion",
                "project": self.project.id,
                "work_group_id": self.group.id,
            }
        )
        self.assertEqual(self.project.cash_available, 500)
        self.assertEqual(self.group.cash_available, 500)
        self.assertEqual(expense.project_credit, 500)
        self.assertEqual(expense.group_credit, 500)
        self.assertEqual(expense._get_balance_work_group(), 500)
        self.opening.action_draft()
        self.assertEqual(expense.project_credit, 0)
        self.assertEqual(expense.group_credit, 0)

    def test_group_and_request_compute_without_start_date(self):
        self.opening.action_draft()
        self.env.company.project_cash_start_date = False
        expense = self.env["portal.hr.expensive.request"].create(
            {
                "user_id": self.env.user.id,
                "type": "gratificacion",
                "project": self.project.id,
                "work_group_id": self.group.id,
            }
        )
        self.assertEqual(self.project.cash_status, "active")
        self.assertEqual(self.project.cash_available, 0)
        self.assertEqual(self.group.cash_available, 0)
        self.assertEqual(expense.project_credit, 0)
        payment = self.env["account.payment"].create(
            {
                "journal_id": self.env["account.journal"]
                .search(
                    [("company_id", "=", self.env.company.id), ("type", "=", "bank")],
                    limit=1,
                )
                .id,
                "partner_type": "customer",
                "payment_type": "inbound",
                "partner_id": self.env.company.partner_id.id,
                "amount": 1210,
                "cash_project_id": self.project.id,
                "cash_base_amount": 1000,
            }
        )
        payment.action_post()
        self.assertEqual(self.project.cash_available, 900)
        self.assertEqual(self.group.cash_available, 900)
        self.assertEqual(expense.project_credit, 900)
        self.assertEqual(expense.group_credit, 900)

    def test_project_list_has_hidden_financial_columns(self):
        view = self.env.ref("portal_requests.portal_my_projects")
        arch = view._get_combined_arch()
        for field in ("cash_available", "cash_receivable", "cash_payable"):
            elements = arch.xpath(f"//span[@t-esc='project.{field}']")
            self.assertTrue(elements)
            self.assertEqual(elements[0].getparent().get("t-if"), "not hide_financials")

    def test_detail_and_approval_show_three_amounts(self):
        detail = self.env.ref("portal_requests.portal_my_project_detail")
        arch = detail._get_combined_arch()
        self.assertTrue(arch.xpath("//span[@t-esc='project.cash_available']"))
        self.assertTrue(arch.xpath("//span[@t-esc='project.cash_receivable']"))
        self.assertTrue(arch.xpath("//span[@t-esc='project.cash_payable']"))
        expense = self.env.ref("portal_requests.portal_my_expense_detail")
        arch = expense._get_combined_arch()
        self.assertTrue(arch.xpath("//span[@t-field='expense.project_receivable']"))
        self.assertTrue(arch.xpath("//span[@t-field='expense.project_payable']"))

    def test_expense_template_works_with_older_portal_layout(self):
        parent = self.env.ref("portal_requests.portal_my_expense_detail")
        original = etree.fromstring(parent.arch_db.encode())
        for node in original.xpath("//span[@t-field='expense.project_credit']/../.."):
            node.getparent().remove(node)
        parent.arch_db = etree.tostring(original, encoding="unicode")
        combined = parent._get_combined_arch()
        self.assertTrue(combined.xpath("//span[@t-field='expense.project_credit']"))
        self.assertTrue(combined.xpath("//span[@t-field='expense.project_receivable']"))

    def test_administrative_and_secretary_visibility_is_preserved(self):
        controller = ProjectCashPortal()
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
            value = self.project.with_user(user).sudo().cash_available
            self.assertEqual(value, 0 if hidden else 500)

    def test_export_respects_financial_visibility(self):
        controller = ProjectCashPortal()
        fake_request = SimpleNamespace(
            env=self.env,
            make_response=lambda data, headers: (data, headers),
        )
        path = "odoo.addons.aicia_project_cash_portal.controllers.portal_cash.request"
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
            self.assertEqual("Saldo disponible" in content, not hidden)
            self.assertEqual("500,00" in content, not hidden)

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
