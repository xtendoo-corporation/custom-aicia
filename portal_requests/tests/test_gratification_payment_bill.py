"""Gratifications open a bank-entry wizard and never create supplier bills."""

from lxml import etree

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestGratificationPaymentWizard(TransactionCase):
    def setUp(self):
        super().setUp()
        self.env.user.group_ids |= self.env.ref("account.group_account_user")
        plan = self.env["account.analytic.plan"].create(
            {"name": "Gratification wizard"}
        )
        self.project = self.env["account.analytic.account"].create(
            {
                "name": "Wizard project",
                "plan_id": plan.id,
                "company_id": self.env.company.id,
            }
        )
        self.partner = self.env["res.partner"].create({"name": "PDI wizard test"})
        self.request = self.env["portal.hr.expensive.request"].create(
            {
                "user_id": self.env.uid,
                "project": self.project.id,
                "status": "approve",
                "type": "gratificacion",
                "gratification_partner_id": self.partner.id,
                "gratification_beneficiary": "Beneficiario de la solicitud",
                "gratification_amount": 100.03,
            }
        )
        self.bank = self.env["account.journal"].search(
            [("company_id", "=", self.env.company.id), ("type", "=", "bank")], limit=1
        )

    def test_action_opens_wizard_without_creating_invoice(self):
        action = self.request.action_pay_gratification()
        self.assertEqual(action["res_model"], "portal.gratification.payment")
        self.assertEqual(action["context"]["default_request_id"], self.request.id)
        self.assertFalse(self.request.gratification_bill_id)
        self.assertFalse(self.request.gratification_move_id)
        self.assertFalse(self.request.is_paid)
        self.assertFalse(self.request.show_mark_paid_button)

    def test_rounding_is_on_gross_amount(self):
        wizard = self.env["portal.gratification.payment"].create(
            {
                "request_id": self.request.id,
                "journal_id": self.bank.id,
            }
        )
        self.assertEqual(wizard.withholding, 15.0)
        self.assertEqual(wizard.net, 85.03)

    def test_missing_beneficiary_and_nonpositive_gross_are_rejected(self):
        self.request.gratification_partner_id = False
        self.request.gratification_beneficiary = "   "
        with self.assertRaises(UserError):
            self.request.action_pay_gratification()
        self.request.gratification_partner_id = self.partner
        self.request.gratification_amount = 0
        with self.assertRaises(UserError):
            self.request.action_pay_gratification()

    def test_existing_unmapped_account_is_not_silently_reused(self):
        self.env["account.account"].create(
            {
                "name": "Unmapped existing account",
                "account_type": "expense",
                "code": f"610{self.partner.id:06d}",
            }
        )
        with self.assertRaises(UserError):
            self.partner._gratification_accounts(self.env.company)
        self.assertFalse(self.partner.gratification_net_account_id)

    def test_legacy_invoice_blocks_another_payment(self):
        legacy = self.env["account.move"].create(
            {
                "move_type": "in_invoice",
                "partner_id": self.partner.id,
            }
        )
        self.request.gratification_bill_id = legacy
        with self.assertRaises(UserError):
            self.request.action_pay_gratification()

    def test_account_pair_cannot_be_shared_between_people(self):
        accounts = self.partner._gratification_accounts(self.env.company)
        other = self.env["res.partner"].create({"name": "Another PDI"})
        other.gratification_net_account_id = accounts[0]
        with self.assertRaises(UserError):
            other._gratification_accounts(self.env.company)

    def _payment_wizard(self):
        company = self.env.company
        accounts = self.env["account.account"].with_company(company)
        liability = accounts.create(
            {
                "name": "Test gratification withholding",
                "code": accounts._search_new_account_code("475900001"),
                "account_type": "liability_current",
                "reconcile": True,
                "company_ids": [(6, 0, company.ids)],
            }
        )
        company.gratification_withholding_account_id = liability
        return self.env["portal.gratification.payment"].create(
            {
                "request_id": self.request.id,
                "journal_id": self.bank.id,
            }
        )

    def test_named_beneficiary_opens_payment_without_contact(self):
        self.request.gratification_partner_id = False
        self.request.gratification_amount = 1500.0
        before = self.env["res.partner"].search_count([])
        action = self.request.action_pay_gratification()
        wizard = self._payment_wizard()
        self.assertEqual(action["res_model"], "portal.gratification.payment")
        self.assertEqual(wizard.beneficiary, self.request.gratification_beneficiary)
        self.assertEqual(wizard.amount, 1500.0)
        self.assertEqual(wizard.withholding, 225.0)
        self.assertEqual(wizard.net, 1275.0)
        self.assertEqual(self.env["res.partner"].search_count([]), before)

    def test_post_payment_without_contact_uses_declared_amount_and_name(self):
        self.request.gratification_partner_id = False
        self.request.gratification_amount = 1500.0
        before = self.env["res.partner"].search_count([])
        action = self._payment_wizard().action_post()
        move = self.env["account.move"].browse(action["res_id"])
        self.assertEqual(move.state, "posted")
        self.assertEqual(move.move_type, "entry")
        self.assertEqual(self.request.gratification_move_id, move)
        self.assertFalse(move.line_ids.partner_id)
        self.assertTrue(
            all(
                self.request.gratification_beneficiary in line.name
                for line in move.line_ids
            )
        )
        expenses = move.line_ids.filtered(lambda line: line.debit > 0)
        self.assertEqual(sum(expenses.mapped("debit")), 1500.0)
        self.assertEqual(move.gratification_tax_line_id.credit, 225.0)
        self.assertEqual(move.gratification_tax_expense_line_id.debit, 225.0)
        bank = move.line_ids.filtered(
            lambda line: line.account_id == self.bank.default_account_id
        )
        self.assertEqual(bank.credit, 1275.0)
        self.assertTrue(
            all(
                line.analytic_distribution == {str(self.project.id): 100}
                for line in expenses
            )
        )
        self.assertTrue(self.request.is_paid)
        self.assertEqual(self.request.gratification_pending_amount, 0.0)
        self.assertEqual(self.request.gratification_paid_amount, 1500.0)
        self.assertEqual(self.request.request_total_amount, 1500.0)
        self.assertEqual(self.request.request_paid_amount, 1500.0)
        self.assertEqual(self.request.request_pending_amount, 0.0)
        self.assertFalse(self.request.gratification_bill_id)
        self.assertEqual(self.env["res.partner"].search_count([]), before)
        with self.assertRaises(UserError):
            self.request.action_pay_gratification()
        with self.assertRaises(UserError):
            self.request.gratification_beneficiary = "Otra persona"

    def test_post_payment_with_optional_contact_preserves_existing_accounts(self):
        wizard = self._payment_wizard()
        wizard.action_post()
        move = self.request.gratification_move_id
        self.assertEqual(move.state, "posted")
        self.assertIn(
            self.partner.gratification_net_account_id, move.line_ids.account_id
        )
        self.assertEqual(
            move.gratification_tax_expense_line_id.account_id,
            self.partner.gratification_irpf_expense_account_id,
        )

    def test_nonpositive_amount_rejected_with_named_beneficiary(self):
        self.request.gratification_partner_id = False
        for amount in (0, -1500):
            self.request.gratification_amount = amount
            with self.assertRaises(UserError):
                self.request.action_pay_gratification()

    def test_list_payment_amounts_before_and_after_legacy_payment(self):
        self.assertEqual(self.request.gratification_paid_amount, 0.0)
        self.assertEqual(self.request.gratification_pending_amount, 100.03)
        self.request.is_paid = True
        self.assertEqual(self.request.gratification_amount, 100.03)
        self.assertEqual(self.request.gratification_paid_amount, 100.03)
        self.assertEqual(self.request.gratification_pending_amount, 0.0)
        self.request.is_paid = False
        self.assertEqual(self.request.gratification_paid_amount, 0.0)
        self.assertEqual(self.request.gratification_pending_amount, 100.03)

    def test_unapproved_or_other_expense_has_no_gratification_paid_amount(self):
        self.request.status = "approved_purchase_responsible"
        self.assertEqual(self.request.gratification_paid_amount, 0.0)
        self.request.write({"status": "approve", "type": "liquidacion_gastos"})
        self.assertEqual(self.request.gratification_paid_amount, 0.0)

    def test_expense_list_has_only_three_generic_amount_columns(self):
        view = self.request.get_view(
            view_id=self.env.ref(
                "portal_requests.view_portal_hr_expensive_request_tree"
            ).id,
            view_type="list",
        )
        arch = etree.fromstring(view["arch"])
        names = [field.get("name") for field in arch.xpath("//list/field")]
        amounts = [name for name in names if name.endswith("_amount")]
        self.assertEqual(
            amounts,
            ["request_total_amount", "request_paid_amount", "request_pending_amount"],
        )
        for name in amounts:
            self.assertIsNone(arch.xpath(f"//field[@name='{name}']")[0].get("optional"))

    def test_smart_button_opens_the_linked_account_move(self):
        self._payment_wizard().action_post()
        action = self.request.action_view_gratification_move()
        self.assertEqual(action["res_model"], "account.move")
        self.assertEqual(action["res_id"], self.request.gratification_move_id.id)
        self.assertEqual(action["views"], [(False, "form")])
        self.assertEqual(action["target"], "current")

    def test_smart_button_requires_an_account_move(self):
        with self.assertRaises(UserError):
            self.request.action_view_gratification_move()

    def test_form_has_smart_button_and_hides_old_account_move_link(self):
        view = self.request.get_view(
            view_id=self.env.ref(
                "portal_requests.view_portal_hr_expensive_request_form"
            ).id,
            view_type="form",
        )
        arch = etree.fromstring(view["arch"])
        buttons = arch.xpath(
            "//div[@name='button_box']/button[@name='action_view_gratification_move']"
        )
        self.assertEqual(len(buttons), 1)
        self.assertIn("oe_stat_button", buttons[0].get("class"))
        self.assertEqual(buttons[0].get("invisible"), "not gratification_move_id")
        fields = arch.xpath("//field[@name='gratification_move_id']")
        self.assertEqual(len(fields), 1)
        self.assertIn(fields[0].get("invisible"), ("1", "True"))

    def test_generic_amounts_for_unpaid_gratification(self):
        self.assertEqual(self.request.request_total_amount, 100.03)
        self.assertEqual(self.request.request_paid_amount, 0.0)
        self.assertEqual(self.request.request_pending_amount, 100.03)
        self.assertEqual(
            self.request.request_amount_currency_id, self.request.currency_id
        )

    def test_generic_invoice_amounts_follow_partial_payment(self):
        account = self.env["account.account"].search(
            [
                ("company_ids", "in", self.env.company.id),
                ("account_type", "=", "expense"),
            ],
            limit=1,
        )
        bill = self.env["account.move"].create(
            {
                "move_type": "in_invoice",
                "partner_id": self.partner.id,
                "invoice_date": "2026-12-03",
                "invoice_line_ids": [
                    (
                        0,
                        0,
                        {
                            "name": "Generic amount test",
                            "account_id": account.id,
                            "quantity": 1,
                            "price_unit": 100,
                            "tax_ids": [(5, 0, 0)],
                        },
                    )
                ],
            }
        )
        self.request.write({"type": "bienes_servicios", "invoice_created": bill.id})
        self.assertEqual(self.request.request_total_amount, 100)
        self.assertEqual(self.request.request_paid_amount, 0)
        self.assertEqual(self.request.request_pending_amount, 100)
        bill.action_post()
        payable = bill.line_ids.filtered(
            lambda line: line.account_id.account_type == "liability_payable"
        )
        payment = self.env["account.move"].create(
            {
                "journal_id": self.bank.id,
                "line_ids": [
                    (
                        0,
                        0,
                        {
                            "account_id": payable.account_id.id,
                            "partner_id": self.partner.id,
                            "debit": 40,
                        },
                    ),
                    (
                        0,
                        0,
                        {"account_id": self.bank.default_account_id.id, "credit": 40},
                    ),
                ],
            }
        )
        payment.action_post()
        (
            payable
            | payment.line_ids.filtered(
                lambda line: line.account_id == payable.account_id
            )
        ).reconcile()
        self.assertEqual(self.request.request_total_amount, 100)
        self.assertEqual(self.request.request_paid_amount, 40)
        self.assertEqual(self.request.request_pending_amount, 60)

    def test_generic_amounts_without_invoice_are_zero(self):
        self.request.type = "bienes_servicios"
        self.assertEqual(self.request.request_total_amount, 0)
        self.assertEqual(self.request.request_paid_amount, 0)
        self.assertEqual(self.request.request_pending_amount, 0)
