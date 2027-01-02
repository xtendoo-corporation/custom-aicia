import html
from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class ExpenseRequestBeneficiary(models.Model):
    """«A favor de»: empleado del grupo de trabajo que ha adelantado el gasto y
    a quien, al contabilizarlo, se le debe el importe en lugar de al proveedor."""

    _inherit = 'portal.hr.expensive.request'

    _beneficiary_types = ('liquidacion_gastos', 'bienes_servicios', 'material_inventariable')

    beneficiary_employee_id = fields.Many2one(
        'hr.employee', string='A favor de', copy=False, tracking=True, index='btree_not_null',
        help='Empleado del grupo de trabajo que ha adelantado el gasto. Al contabilizar la '
             'factura, la deuda pasa del proveedor a este empleado (cuenta 465000). En una '
             'liquidación sin indicar es el solicitante; en una compra, se paga al proveedor.')
    allowed_beneficiary_ids = fields.Many2many(
        'hr.employee', compute='_compute_allowed_beneficiary_ids', compute_sudo=True)

    @api.model
    def _employees_of_users(self, users):
        """Fichas de empleado de `users`. Quien tenga varias aparece una vez,
        con la de la compañía activa si existe."""
        employees = self.env['hr.employee'].sudo().search([('user_id', 'in', users.ids)])
        preferred = employees.filtered(lambda employee: employee.company_id == self.env.company)
        others = employees.filtered(lambda employee: employee.user_id not in preferred.user_id)
        return (preferred | others).sorted('name')

    @api.depends('project', 'project.work_group_id.user_ids', 'user_id')
    def _compute_allowed_beneficiary_ids(self):
        for record in self:
            record.allowed_beneficiary_ids = record._employees_of_users(
                record.project.work_group_id.user_ids | record.user_id)

    @api.model
    def _beneficiary_options(self, projects, requester):
        """Empleados que ofrece el formulario del portal, con los grupos de
        trabajo a los que pertenecen para filtrarlos según el proyecto."""
        group_ids_by_user = defaultdict(list)
        for group in projects.sudo().work_group_id:
            for user in group.user_ids:
                group_ids_by_user[user.id].append(str(group.id))
        users = self.env['res.users'].sudo().browse(group_ids_by_user) | requester.sudo()
        return [{
            'id': employee.id,
            'name': employee.name,
            'work_groups': ','.join(group_ids_by_user.get(employee.user_id.id, [])),
            'is_requester': employee.user_id.id == requester.id,
        } for employee in self._employees_of_users(users)]

    @api.constrains('beneficiary_employee_id', 'project', 'type')
    def _check_beneficiary_employee(self):
        for record in self.sudo().filtered('beneficiary_employee_id'):
            if record.type not in record._beneficiary_types:
                raise ValidationError(_(
                    '«A favor de» solo se puede indicar en liquidaciones de gastos y en compras.'))
            if record.beneficiary_employee_id.user_id not in (
                    record.project.work_group_id.user_ids | record.user_id):
                raise ValidationError(_(
                    '%(employee)s no pertenece al grupo de trabajo del proyecto %(project)s.',
                    employee=record.beneficiary_employee_id.name, project=record.project.name))

    def _check_reimbursable_employee(self, employee):
        """El reembolso se hace por transferencia: hace falta su cuenta."""
        if not employee._reimbursement_bank_account(self.env.company):
            raise UserError(_(
                'El empleado %s no tiene cuenta bancaria ni en su ficha ni en su contacto. '
                'Indíquela antes de aprobar la solicitud para poder transferirle el '
                'reembolso.',
                employee.sudo().name))

    def _get_beneficiary_employee(self):
        """Empleado al que se reembolsa una liquidación: el indicado en «A
        favor de» o, si no se indicó, el solicitante."""
        self.ensure_one()
        employee = self.sudo().beneficiary_employee_id
        if not employee:
            return self._get_requester_employee()
        self._check_reimbursable_employee(employee)
        return employee

    def _has_employee_debt(self):
        """True si lo que se paga de esta solicitud se debe a un empleado."""
        self.ensure_one()
        return self.type == 'liquidacion_gastos' or bool(
            self.sudo().invoice_created.paid_by_employee_id)

    def _beneficiary_html(self):
        """Párrafo de los avisos por correo con el empleado que cobra."""
        self.ensure_one()
        employee = self.sudo().beneficiary_employee_id
        if not employee:
            return ''
        return f'<p><strong>A favor de:</strong> {html.escape(employee.name or "")}</p>'
