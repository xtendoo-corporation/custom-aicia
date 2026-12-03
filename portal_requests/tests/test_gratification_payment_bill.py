"""Gratifications open a bank-entry wizard and never create supplier bills."""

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

    def test_missing_partner_and_nonpositive_gross_are_rejected(self):
        self.request.gratification_partner_id = False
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
