from odoo.addons.portal_requests.controllers.portal_main import PortalRequestsCustomerPortal
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestProjectInvoiceAccess(TransactionCase):
    """Desde un proyecto solo se llega a sus facturas, aunque se cambie el
    número de la dirección."""

    def test_only_invoices_of_the_project(self):
        plan = self.env["account.analytic.plan"].create({"name": "Plan facturas"})
        mine, other = self.env["account.analytic.account"].create(
            [{"name": name, "plan_id": plan.id} for name in ("Propio", "Ajeno")])
        partner = self.env["res.partner"].create({"name": "Proveedor"})
        bill, foreign = self.env["account.move"].create([{
            "move_type": "in_invoice",
            "partner_id": partner.id,
            "invoice_line_ids": [(0, 0, {
                "name": "Línea", "price_unit": 10,
                "analytic_distribution": {str(account.id): 100.0},
            })],
        } for account in (mine, other)])
        portal = PortalRequestsCustomerPortal()

        self.assertTrue(portal._project_has_invoice(mine, bill))
        self.assertFalse(portal._project_has_invoice(mine, foreign))
        self.assertFalse(portal._project_has_invoice(mine, self.env["account.move"].browse(0)))
