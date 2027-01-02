from odoo import _, models
from odoo.exceptions import UserError

EMPLOYEE_DEBT_CODE = '465000'


class ResCompany(models.Model):
    _inherit = 'res.company'

    def _employee_debt_account(self):
        """Cuenta 465000 en la que queda lo que se debe a un empleado por los
        gastos que ha adelantado. Es única para todos: cada empleado se
        distingue por el contacto del apunte. Debe ser de tipo «a pagar» para
        poder liquidarla con el registro de pagos y las remesas."""
        self.ensure_one()
        Account = self.env['account.account'].sudo().with_company(self)
        account = Account.search([
            *Account._check_company_domain(self),
            ('code', '=', EMPLOYEE_DEBT_CODE),
            ('account_type', '=', 'liability_payable'),
        ], limit=1)
        if not account:
            raise UserError(_(
                'No existe la cuenta %(code)s de tipo «A pagar» en %(company)s para registrar '
                'la deuda con el empleado. Créela o revise su tipo en el plan contable.',
                code=EMPLOYEE_DEBT_CODE, company=self.name))
        return account
