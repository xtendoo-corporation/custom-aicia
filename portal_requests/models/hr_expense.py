from odoo import models


class HrExpense(models.Model):
    _inherit = 'hr.expense'

    def _is_portal_liquidation(self):
        """True si son tickets de una liquidación del portal, pagados por el
        empleado."""
        return (
            set(self.mapped('payment_mode')) == {'own_account'}
            and bool(self.env['portal.hr.expensive.request'].sudo().search_count(
                [('expense_id', 'in', self.ids)], limit=1))
        )

    def _prepare_receipts_vals(self):
        """Los tickets de una liquidación se reembolsan en la misma cuenta que
        sus facturas; con cuentas distintas saldrían dos pagos."""
        receipts_vals = super()._prepare_receipts_vals()
        expenses_by_employee = self.sudo().grouped('employee_id').items()
        for vals, (employee, expenses) in zip(
                receipts_vals, expenses_by_employee, strict=True):
            if not vals['partner_bank_id'] and expenses._is_portal_liquidation():
                vals['partner_bank_id'] = employee._reimbursement_bank_account(
                    expenses.company_id).id
        return receipts_vals


class AccountMoveLine(models.Model):
    _inherit = 'account.move.line'

    def _compute_account_id(self):
        """Los tickets de una liquidación del portal se deben al empleado en la
        cuenta 465000, igual que las facturas que ha pagado, para reembolsarlo
        todo en un único pago. El resto de gastos mantiene la cuenta estándar."""
        super()._compute_account_id()
        for line in self.filtered(lambda line: line.display_type == 'payment_term'):
            if line.move_id.expense_ids and line.move_id.expense_ids._is_portal_liquidation():
                line.account_id = line.move_id.company_id._employee_debt_account()
