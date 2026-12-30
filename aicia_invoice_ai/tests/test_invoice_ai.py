from unittest.mock import patch

from odoo.addons.xtd_ai.agent.errors import ProviderError
from odoo.addons.xtd_ai.providers.fake import FakeProvider, tool_response
from odoo.tests import TransactionCase, tagged

CONFIG = "odoo.addons.xtd_ai.models.xtd_ai_config.XtdAiAgentConfig"
CONVERSATION = "odoo.addons.xtd_ai.models.xtd_ai_conversation.XtdAiConversation"


@tagged("post_install", "-at_install")
class TestInvoiceAi(TransactionCase):
    def _move(self):
        move = self.env["account.move"].create({"move_type": "in_invoice"})
        move.message_main_attachment_id = self.env["ir.attachment"].create({
            "name": "factura.pdf",
            "raw": b"%PDF-1.4 test",
            "mimetype": "application/pdf",
            "res_model": "account.move",
            "res_id": move.id,
        })
        return move

    def _analyze(self, move, step):
        with patch(f"{CONFIG}._xtd_ai_config_error", return_value=False), \
                patch(f"{CONFIG}._xtd_ai_build_provider", return_value=FakeProvider([step])), \
                patch(f"{CONVERSATION}._xtd_ai_check_attachment_content", return_value=None):
            move._invoice_ai_analyze()

    def _data(self, **extra):
        return tool_response(("registrar_datos_factura", dict({
            "supplier_name": "Proveedor Leído SL",
            "invoice_number": "F-2026-001",
            "issue_date": "2026-12-01",
            "due_date": "2026-12-31",
            "total": 1000.0,
            "lines": [{"description": "Servicio", "quantity": 2, "unit_price": 500.0}],
        }, **extra)))

    def test_invoice_is_filled_from_the_document(self):
        move = self._move()
        self.env.company.account_purchase_tax_id = False
        data = self._data()
        self._analyze(move, data)
        self.assertEqual(move.partner_id.name, "Proveedor Leído SL")
        self.assertEqual(move.ref, "F-2026-001")
        self.assertEqual(str(move.invoice_date), "2026-12-01")
        self.assertEqual(str(move.invoice_date_due), "2026-12-31")
        self.assertEqual(move.invoice_line_ids.name, "Servicio")
        self.assertEqual(move.state, "draft")

    def test_total_mismatch_flags_review(self):
        move = self._move()
        self._analyze(move, self._data(total=5.0))
        self.assertEqual(move.invoice_ai_state, "review")

    def test_ai_failure_leaves_the_invoice_to_be_filled_by_hand(self):
        move = self._move()
        self._analyze(move, ProviderError("boom"))
        self.assertEqual(move.invoice_ai_state, "failed")
        self.assertFalse(move.invoice_line_ids)

    def test_placeholder_values_are_not_written(self):
        move = self._move()
        self._analyze(move, self._data(invoice_number="omitido"))
        self.assertFalse(move.ref)
        self.assertEqual(move.invoice_ai_state, "review")
