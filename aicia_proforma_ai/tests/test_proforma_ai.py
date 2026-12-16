from unittest.mock import patch

from odoo.addons.portal_requests.tests.test_expense_proforma import ProformaCommon
from odoo.addons.xtd_ai.agent.errors import ProviderError
from odoo.addons.xtd_ai.providers.fake import FakeProvider, tool_response
from odoo.tests import TransactionCase, tagged

CONFIG = "odoo.addons.xtd_ai.models.xtd_ai_config.XtdAiAgentConfig"
CONVERSATION = "odoo.addons.xtd_ai.models.xtd_ai_conversation.XtdAiConversation"


@tagged("post_install", "-at_install")
class TestProformaAi(ProformaCommon, TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_proforma_data()
        cls.env = cls.env(context=dict(cls.env.context, queue_job__no_delay=True))

    def _approve(self, step, request=None):
        request = request or self._proforma()
        patches = [
            patch(f"{CONFIG}._xtd_ai_config_error", return_value=False),
            patch(f"{CONFIG}._xtd_ai_build_provider", return_value=step),
            patch(f"{CONVERSATION}._xtd_ai_check_attachment_content", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return request, self._approve_to_the_end(request)

    def _provider(self, *steps):
        return FakeProvider(list(steps))

    def test_lines_are_filled_when_amounts_match(self):
        data = {
            "proforma_number": "PRO-2026-001",
            "lines": [
                {"description": "Licencia A", "quantity": 2, "unit_price": 500.0, "tax_percent": 21},
                {"description": "Soporte", "quantity": 1, "unit_price": 500.0, "discount_percent": 0},
            ],
        }
        _request, order = self._approve(self._provider(tool_response(("registrar_datos_proforma", data))))
        self.assertEqual(order.proforma_ai_state, "done")
        self.assertEqual(order.partner_ref, "PRO-2026-001")
        self.assertEqual(len(order.order_line), 2)
        self.assertEqual(order.amount_untaxed, 1500.0)
        self.assertEqual(order.order_line[0].name, "Licencia A")
        self.assertEqual(
            order.order_line[1].analytic_distribution, order.order_line[0].analytic_distribution)

    def test_amount_mismatch_shows_the_analyzed_lines_and_flags_review(self):
        data = {"lines": [{"description": "Otra cosa", "quantity": 1, "unit_price": 9999.0}]}
        _request, order = self._approve(self._provider(tool_response(("registrar_datos_proforma", data))))
        self.assertEqual(order.proforma_ai_state, "review")
        self.assertEqual(order.amount_untaxed, 9999.0)
        self.assertEqual(len(order.order_line), 1)
        self.assertEqual(order.order_line.name, "Otra cosa")
        self.assertTrue(order.activity_ids)

    def test_supplier_is_taken_from_the_proforma(self):
        data = {
            "supplier_name": "Proveedor Leído SL",
            "supplier_vat": "B12345674",
            "lines": [{"description": "Servicio", "quantity": 1, "unit_price": 1500.0}],
        }
        request, order = self._approve(self._provider(tool_response(("registrar_datos_proforma", data))))
        self.assertEqual(order.partner_id.name, "Proveedor Leído SL")
        self.assertNotEqual(order.partner_id, request._proforma_supplier())

    def test_analysis_runs_before_the_order_is_confirmed(self):
        states = []
        original = type(self.env["purchase.order"])._proforma_ai_apply

        def spy(order, data):
            states.append(order.state)
            return original(order, data)

        data = {"lines": [{"description": "Servicio", "quantity": 1, "unit_price": 1500.0}]}
        with patch.object(type(self.env["purchase.order"]), "_proforma_ai_apply", spy):
            _request, order = self._approve(
                self._provider(tool_response(("registrar_datos_proforma", data))))
        self.assertEqual(states, ["draft"])
        self.assertEqual(order.state, "purchase")

    def test_ai_failure_does_not_break_the_approval(self):
        request, order = self._approve(self._provider(ProviderError("boom")))
        self.assertEqual(request.status, "approve")
        self.assertEqual(order.state, "purchase")
        self.assertEqual(order.proforma_ai_state, "failed")

    def test_tool_schema_objects_are_closed(self):
        """Anthropic rechaza (HTTP 400) un objeto sin additionalProperties=false."""
        from odoo.addons.aicia_proforma_ai.models.purchase_order import PROFORMA_SCHEMA

        def check(node):
            if isinstance(node, dict):
                if node.get("type") == "object":
                    self.assertIs(node.get("additionalProperties"), False)
                for value in node.values():
                    check(value)

        check(PROFORMA_SCHEMA)
