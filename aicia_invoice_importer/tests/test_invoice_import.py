import base64
from io import BytesIO

import openpyxl

from odoo import Command
from odoo.tests import TransactionCase, tagged

HEADER = ["ID_Factura", "Año_Apunte", "ID_Proveedor", "ID_Cliente", "Fecha_Factura", "IVA",
          "Base", "Cuota", "Liquidada", "Anulada", "Numero_Factura"]


@tagged("post_install", "-at_install")
class TestInvoiceImport(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Account = cls.env["account.account"]
        cls.payable = Account.create({
            "code": "400999", "name": "Proveedores test", "account_type": "liability_payable",
            "reconcile": True})
        cls.expense = Account.create({"code": "602999", "name": "Compras test", "account_type": "expense"})
        cls.bank = Account.create({"code": "572999", "name": "Banco test", "account_type": "asset_cash"})
        cls.journal = cls.env["account.journal"].create(
            {"name": "Compras test", "code": "TFAC", "type": "purchase"})
        cls.partner = cls.env["res.partner"].create({"name": "Proveedor test"})
        cls.env["aicia.partner.code"].create(
            {"partner_id": cls.partner.id, "code": "99999", "partner_type": "supplier"})
        cls.entry = cls._entry("2001-03-01", [(cls.expense, 100.0), (cls.payable, -100.0)])
        cls.payment = cls._entry("2001-03-10", [(cls.payable, 100.0), (cls.bank, -100.0)])

    @classmethod
    def _entry(cls, date, lines):
        move = cls.env["account.move"].create({
            "move_type": "entry", "journal_id": cls.journal.id, "date": date,
            "narration": "Concepto\nDocumento origen: F-1",
            "line_ids": [Command.create({
                "account_id": account.id, "balance": balance,
                "partner_id": cls.partner.id if account == cls.payable else False,
            }) for account, balance in lines],
        })
        move.action_post()
        return move

    def _wizard(self, year=2001, ids=(1,)):
        book = openpyxl.Workbook()
        book.remove(book.active)
        row = [1, 2001, 99999, None, 20010301, 0.0, 10000, 0, True, False, "F-1"]
        thirds = [99999, None, "PROVEEDOR ANTIGUO", None, None, "B00000000"]
        third_header = ["ID_Proveedor", "ID_Cliente", "Nombre", "Nombre2", "NIF", "CIF"]
        for name, header, rows in (
                ("Fact_Clientes", HEADER, []), ("Fact_Proveedores", HEADER, [[i] + row[1:] for i in ids]),
                ("Clientes", third_header, []), ("Proveedores", third_header, [thirds])):
            sheet = book.create_sheet(name)
            sheet.append(header)
            for values in rows:
                sheet.append(values)
        data = BytesIO()
        book.save(data)
        # Como lo usa una persona: responsable de contabilidad, sin superusuario.
        manager = self.env["res.users"].search([("login", "=", "importador@test.example")]) or \
            self.env["res.users"].create({
                "name": "Importador", "login": "importador@test.example",
                "group_ids": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("account.group_account_manager").id])],
            })
        return self.env["aicia.invoice.import.wizard"].with_user(manager).create(
            {"data_file": base64.b64encode(data.getvalue()), "year": year})

    def test_entry_becomes_a_paid_bill_once(self):
        name = self.entry.name
        self._wizard().action_import()
        self._wizard().action_import()

        bill = self.env["account.move"].search([("aicia_legacy_invoice", "=", "2001/1")])
        self.assertEqual(len(bill), 1)
        self.assertEqual(bill.move_type, "in_invoice")
        self.assertEqual(bill.name, name)
        self.assertEqual(bill.partner_id, self.partner)
        self.assertEqual(bill.amount_total, 100.0)
        self.assertEqual(bill.payment_state, "paid")
        self.assertFalse(self.entry.exists())

    def test_two_bills_sharing_a_number_and_one_entry(self):
        wizard = self._wizard(ids=(1, 2))
        wizard.action_import()

        bills = self.env["account.move"].search([("aicia_legacy_invoice", "=like", "2001/%")])
        self.assertEqual(bills.mapped("aicia_legacy_invoice"), ["2001/1"])
        self.assertIn("sin asiento que cuadre", wizard.report)

    def test_older_years_are_loaded_without_accounting(self):
        moves = self.env["account.move"].search_count([])
        self._wizard(year=2002).action_load_historic()
        self._wizard(year=2002).action_load_historic()

        invoice = self.env["aicia.historic.invoice"].search([("year", "=", 2001)])
        self.assertEqual(len(invoice), 1)
        self.assertEqual(invoice.amount_total, 100.0)
        self.assertEqual(invoice.state, "settled")
        self.assertEqual(invoice.partner_name, "PROVEEDOR ANTIGUO")
        self.assertEqual(invoice.partner_id, self.partner)
        self.assertEqual(self.partner.historic_invoice_count, 1)
        self.assertEqual(self.env["account.move"].search_count([]), moves)
