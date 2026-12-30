from odoo import models


class HrEmployee(models.Model):
    _inherit = 'hr.employee'

    def _reimbursement_bank_account(self, company):
        """Cuenta a la que se transfiere un reembolso: la de la ficha del
        empleado o, si no tiene, la de su contacto de trabajo (antes las que
        están marcadas como de confianza)."""
        self.ensure_one()
        employee = self.sudo()
        if employee.primary_bank_account_id:
            return employee.primary_bank_account_id
        banks = employee.work_contact_id.bank_ids.filtered_domain([
            *self.env['res.partner.bank']._check_company_domain(company),
            ('active', '=', True),
        ])
        return banks.sorted(lambda bank: not bank.allow_out_payment)[:1]
