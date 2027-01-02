from odoo import models


class PortalHrExpensiveRequest(models.Model):
    _inherit = "portal.hr.expensive.request"

    def _create_purchase_invoice(self):
        """Compra de bienes, servicios o material: la factura creada al aprobar
        se completa con los datos leídos del adjunto."""
        res = super()._create_purchase_invoice()
        account = (
            self.inmovilizado_account_id
            if self.type == "material_inventariable" else None
        )
        self.invoice_created.sudo()._invoice_ai_analyze(
            project=self.project, account=account, declared_over_limit=self.is_more)
        return res

    def _create_employee_invoice(self, employee, attachment):
        """Liquidación de gastos: cada factura a nombre de AICIA."""
        invoice = super()._create_employee_invoice(employee, attachment)
        invoice._invoice_ai_analyze(project=self.project)
        return invoice
