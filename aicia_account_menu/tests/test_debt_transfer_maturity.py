from odoo import Command, fields
from odoo.tests import Form, tagged
from odoo.tools.safe_eval import safe_eval

from odoo.addons.account.tests.common import AccountTestInvoicingCommon


@tagged("post_install", "-at_install")
class TestDebtTransferMaturity(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.misc = cls.company_data["default_journal_misc"]
        cls.payable = cls.company_data["default_account_payable"]
        cls.expense = cls.company_data["default_account_expense"]
        cls.debt_account = cls.env["account.account"].search(
            [("code", "=", "465000"), ("company_ids", "in", cls.env.company.id)],
            limit=1,
        ) or cls._create_account("465000")
        cls.supplier = cls.partner_a
        cls.team_boss = cls.env["res.partner"].create({"name": "Jefe de equipo"})

    @classmethod
    def _create_account(cls, code):
        return cls.env["account.account"].create(
            {
                "name": f"Remuneraciones {code}",
                "code": code,
                "account_type": "liability_payable",
                "reconcile": True,
            }
        )

    def _post_entry(
        self,
        debit_account=None,
        debit_partner=None,
        credit_account=None,
        credit_partner=None,
        journal=None,
        maturity=False,
    ):
        """Publica el asiento y devuelve su línea al haber."""
        move = self.env["account.move"].create(
            {
                "move_type": "entry",
                "date": "2026-11-15",
                "journal_id": (journal or self.misc).id,
                "line_ids": [
                    Command.create(
                        {
                            "account_id": (debit_account or self.payable).id,
                            "partner_id": (debit_partner or self.supplier).id,
                            "debit": 100.0,
                        }
                    ),
                    Command.create(
                        {
                            "account_id": (credit_account or self.debt_account).id,
                            "partner_id": (
                                self.team_boss
                                if credit_partner is None
                                else credit_partner
                            ).id,
                            "credit": 100.0,
                            "date_maturity": maturity,
                        }
                    ),
                ],
            }
        )
        move.action_post()
        return move.line_ids.filtered("credit")

    def test_transfer_gets_maturity_and_can_be_settled(self):
        line = self._post_entry()
        self.assertEqual(line.date_maturity, fields.Date.to_date("2026-11-15"))
        supplier_line = line.move_id.line_ids - line
        self.assertFalse(supplier_line.date_maturity)

        action = self.env.ref("account.action_amounts_to_settle").sudo()
        settled = self.env["account.move.line"].search(
            safe_eval(action.domain) + [("move_id", "=", line.move_id.id)]
        )
        self.assertEqual(settled, line)

    def test_payroll_is_not_modified(self):
        self.assertFalse(self._post_entry(debit_account=self.expense).date_maturity)

    def test_manual_maturity_is_kept(self):
        line = self._post_entry(maturity="2026-12-31")
        self.assertEqual(line.date_maturity, fields.Date.to_date("2026-12-31"))

    def test_entries_that_are_not_transfers_are_not_modified(self):
        cases = {
            "mismo contacto": {"credit_partner": self.supplier},
            "sin contacto": {"credit_partner": self.env["res.partner"]},
            "misma cuenta": {"debit_account": self.debt_account},
            "otra cuenta": {"credit_account": self._create_account("465900")},
            "diario de banco": {"journal": self.company_data["default_journal_bank"]},
        }
        for name, values in cases.items():
            with self.subTest(name):
                self.assertFalse(self._post_entry(**values).date_maturity)

    def test_bill_maturity_is_not_modified(self):
        bill = self.init_invoice("in_invoice", amounts=[100.0])
        bill.invoice_payment_term_id = False
        bill.invoice_date_due = "2027-01-31"
        bill.action_post()
        term_line = bill.line_ids.filtered(
            lambda line: line.display_type == "payment_term"
        )
        self.assertEqual(term_line.date_maturity, fields.Date.to_date("2027-01-31"))

    def test_account_is_configurable_in_settings(self):
        account = self._create_account("465900")
        with Form(self.env["res.config.settings"].sudo()) as settings:
            settings.debt_transfer_account_id = account
        settings.record.execute()
        self.assertEqual(self.env.company.debt_transfer_account_id, account)
        self.assertTrue(self._post_entry(credit_account=account).date_maturity)
        self.assertFalse(self._post_entry().date_maturity)

    def test_company_without_account_posts_normally(self):
        self.debt_account.code = "465999"
        self.assertFalse(self._post_entry().date_maturity)
