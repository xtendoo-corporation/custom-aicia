from odoo import _, models
from odoo.exceptions import UserError


class ResCompany(models.Model):
    _inherit = 'res.company'

    def _employee_debt_account(self):
        """Cuenta 465 en la que queda lo que se debe a un empleado por los
        gastos que ha adelantado. Es única para todos: cada empleado se
        distingue por el contacto del apunte. Debe ser de tipo «a pagar» para
        poder liquidarla con el registro de pagos y las remesas."""
        self.ensure_one()
        Account = self.env['account.account'].sudo().with_company(self)
        account = Account.search([
            *Account._check_company_domain(self),
            ('code', '=like', '465%'),
            ('account_type', '=', 'liability_payable'),
        ], order='code', limit=1)
        if not account:
            raise UserError(_(
                'No hay ninguna cuenta 465 de tipo «A pagar» en %s para registrar la deuda '
                'con el empleado. Créela o revise su tipo en el plan contable.', self.name))
        return account
