from odoo import api, fields, models


class ExpenseRequestAmounts(models.Model):
    _inherit = "portal.hr.expensive.request"

    request_amount_currency_id = fields.Many2one(
        "res.currency", compute="_compute_request_amounts"
    )
    request_total_amount = fields.Monetary(
        string="Importe total",
        currency_field="request_amount_currency_id",
        compute="_compute_request_amounts",
    )
    request_paid_amount = fields.Monetary(
        string="Importe pagado",
        currency_field="request_amount_currency_id",
        compute="_compute_request_amounts",
        help="En gratificaciones, importe bruto pagado, incluido el IRPF reservado.",
    )
    request_pending_amount = fields.Monetary(
        string="Importe pendiente",
        currency_field="request_amount_currency_id",
        compute="_compute_request_amounts",
        help="Importe pendiente de pago. En liquidaciones, saldo contabilizado "
        "pendiente de reembolsar al empleado.",
    )

    @api.depends(
        "type",
        "currency_id",
        "gratification_amount",
        "gratification_paid_amount",
        "gratification_pending_amount",
        "liquidation_amount",
        "liquidation_paid_amount",
        "liquidation_pending_amount",
        "invoice_created.state",
        "invoice_created.amount_total",
        "invoice_created.amount_residual",
        "invoice_created.currency_id",
        "invoice_created.employee_transfer_move_id",
    )
    def _compute_request_amounts(self):
        for request in self:
            total = paid = pending = 0.0
            currency = request.currency_id
            if request.type == "gratificacion":
                total = request.gratification_amount
                paid = request.gratification_paid_amount
                pending = request.gratification_pending_amount
            elif request.type == "liquidacion_gastos":
                total = request.liquidation_amount
                paid = request.liquidation_paid_amount
                pending = request.liquidation_pending_amount
            else:
                invoice = request.sudo().invoice_created
                if invoice and invoice.state != "cancel":
                    currency = invoice.currency_id
                    total = invoice.amount_total
                    pending = (
                        invoice.amount_residual if invoice.state == "posted" else total
                    )
                    if invoice.employee_transfer_move_id:
                        # Saldada con el proveedor, pero se debe al empleado.
                        pending = -sum(
                            request._employee_payable_lines().mapped(
                                "amount_residual_currency"
                            )
                        )
                    paid = total - pending
            request.request_amount_currency_id = currency
            request.request_total_amount = total
            request.request_paid_amount = paid
            request.request_pending_amount = pending
