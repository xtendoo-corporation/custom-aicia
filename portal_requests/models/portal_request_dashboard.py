from odoo import models, fields, tools, _
import base64

# Nota: Se reemplazaron llamadas a `self.user_has_groups(...)` por
# `self.env.user.has_group(...)` porque `user_has_groups` no es un
# método de instancias del modelo; usar `env.user.has_group(xmlid)` es
# la API correcta en Odoo para comprobar pertenencia a grupos.

class PortalRequestDashboard(models.Model):
    _name = 'portal.request.dashboard'
    _description = 'Portal Request Dashboard'

    name = fields.Char(string='Name', required=True)
    type = fields.Char(string='Type')
    model = fields.Char(string='Model')
    count_unapproved = fields.Integer(string='Count Rejected', compute='_compute_count_unapproved')
    unaproved_text = fields.Char(string='Unapproved Text', compute='_compute_unapproved_text')

    count_approved = fields.Integer(string='Count Approved', compute='_compute_count_approved')
    approved_text = fields.Char(string='Approved Text', compute='_compute_approved_text')

    count_to_revise = fields.Integer(string='Count To revise', compute='_compute_count_to_revise')
    # to_revise_action = fields.Many2one('ir.actions.act_window', string="Action to Revise" ,compute='_compute_to_revise_action_id')
    to_revise_text = fields.Char(string='To revise Text', compute='_compute_to_revise_text')

    # document_approval_ids = fields.One2many('document.approval', 'type_id', string='Document Approvals')
    image = fields.Binary(string='Image')

    allowed_group_ids = fields.Many2many(
        'res.groups',
        string='Allowed Groups',
        help="Only users in these groups can see this record."
    )
    show_unapproved = fields.Boolean(string='Show Unapproved', default=True)
    # To revise
    def open_new_action_to_revise(self):
        self.ensure_one()
        if self.model == 'document.approval':
            return self.open_to_revise_document()
        elif self.model == 'portal.project.request':
            return self.open_to_revise_project()
        elif self.model == 'portal.invoice.request':
            if self.type == 'out_invoice':
                return self.open_to_revise_invoice()
            else:
                return self.open_to_revise_invoice_refund()
        elif self.model == 'portal.hr.employee.request':
            return self.open_to_revise_employee()
        elif self.model == 'portal.hr.employee.intern.request':
            return self.open_to_revise_intern()
        elif self.model == 'portal.hr.expensive.request':
            return self.open_to_revise_expensive()

    def open_to_revise_expensive(self):
        if self.type == 'gratificacion':
            return {
                'name': _('Gratificaciones para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'portal.hr.expensive.request',
                'view_mode': 'list,form',
                'domain': self._gratification_domain('approved_purchase_responsible'),
                'context': {'search_default_group_project': 1},
            }
        if self.env.user.has_group('portal_requests.group_director_investigation_and_development') or self.env.user.has_group(
            'portal_requests.group_director_manager'):
            return {
                'name': _('Gastos para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'portal.hr.expensive.request',
                'view_mode': 'list,form',
                'domain': [('status', 'in', ('approved_by_boss_group', 'approved_purchase_responsible', 'approved_director'))],
                'context': {'search_default_group_project': 1},
            }
        if self.env.user.has_group('portal_requests.group_personnel_purchase_responsible'):
            return {
                'name': _('Gastos para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'portal.hr.expensive.request',
                'view_mode': 'list,form',
                'domain': [('status', '=', 'approved_purchase_responsible')],
                'context': {'search_default_group_project': 1},
            }
        if self.env.user.has_group('portal_requests.group_equip_boss'):
            return {
                'name': _('Gastos para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'portal.hr.expensive.request',
                'view_mode': 'list,form',
                'domain': [('status', '=', 'approved_by_boss_group'), ('equip_boss', '=', self.env.user.id)],
                'context': {'search_default_group_project': 1},
            }
        if self.env.user.has_group('portal_requests.group_project_boss'):
            return {
                'name': _('Gastos para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'portal.hr.expensive.request',
                'view_mode': 'list,form',
                'domain': [('status', '=', 'to_revise'), ('user_id', '=', self.env.user.id)],
                'context': {'search_default_group_project': 1},
            }


    def open_to_revise_document(self):
        if self.env.user.has_group('portal_requests.group_director_investigation_and_development'):
            return {
                'name': _('Documentos para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'document.approval',
                'view_mode': 'list,form',
                'domain': [('status', 'in', ('approved_by_director_i_d','final_revision','sign_company'))],
                'context': {'group_by': 'type_id'},
            }
        # if self.env.user.has_group('portal_requests.group_financial_director'):
        #     return {
        #         'name': _('Documentos para revisar'),
        #         'type': 'ir.actions.act_window',
        #         'res_model': 'document.approval',
        #         'view_mode': 'list,form',
        #         'domain': [('status', '=', 'sign_director_accounting')],
        #         'context': {'group_by': 'type_id'},
        #     }
        if self.env.user.has_group('portal_requests.group_director_manager'):
            return {
                'name': _('Documentos para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'document.approval',
                'view_mode': 'list,form',
                'domain': [('status', '=','approved_by_director_gerente')],
                'context': {'group_by': 'type_id'},
            }
        if self.env.user.has_group('portal_requests.group_project_boss') or self.env.user.has_group('portal_requests.group_equip_boss'):
            return {
                'name': _('Documentos para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'document.approval',
                'view_mode': 'list,form',
                'domain': [('status', 'not in',('approve', 'rejected')), ('company_id', '=', self.env.user.company_id.id)],
                'context': {'group_by': 'type_id'},
            }

    def open_to_revise_project(self):
        return {
            'name': _('Proyectos para revisar'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.project.request',
            'view_mode': 'list,form',
            'domain': [('is_revised', '=', False)],
            'context': {'group_by': 'company_id'},
        }
    def open_to_revise_invoice(self):
        if self.env.user.has_group('portal_requests.group_director_investigation_and_development') or self.env.user.has_group('portal_requests.group_director_manager'):
            return {
                'name': _('Facturas para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'portal.invoice.request',
                'view_mode': 'list,form',
                'domain': [('status', 'in', ('approved_by_boss_group','approved_by_client_responsible')), ('move_type', '=', 'out_invoice')],
                'context': {'group_by': 'analytic_id'},
            }
        if self.env.user.has_group('portal_requests.group_intern_partner_responsible'):
            return {
                'name': _('Facturas para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'portal.invoice.request',
                'view_mode': 'list,form',
                'domain': [('status', '=', 'approved_by_client_responsible'), ('move_type', '=', 'out_invoice')],
                'context': {'group_by': 'analytic_id'},
            }
        if self.env.user.has_group('portal_requests.group_equip_boss'):
            return {
                'name': _('Facturas para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'portal.invoice.request',
                'view_mode': 'list,form',
                'domain': [('status', '=', 'approved_by_boss_group'), ('equip_boss','=',self.env.user.id), ('move_type', '=', 'out_invoice')],
                'context': {'group_by': 'analytic_id'},
            }
        if self.env.user.has_group('portal_requests.group_project_boss'):
            return {
                'name': _('Facturas para revisar'),
                'type': 'ir.actions.act_window',
                'res_model': 'portal.invoice.request',
                'view_mode': 'list,form',
                'domain': [('status', '=', 'to_revise'), ('responsible_id','=',self.env.user.id), ('move_type', '=', 'out_invoice')],
                'context': {'group_by': 'analytic_id'},
            }
        # return {
        #     'name': _('Facturas para revisar'),
        #     'type': 'ir.actions.act_window',
        #     'res_model': 'portal.invoice.request',
        #     'view_mode': 'list,form',
        #     'domain': [('is_revised', '=', False), ('move_type', '=', 'out_invoice')],
        #     'context': {'group_by': 'analytic_id'},
        # }
    def open_to_revise_invoice_refund(self):
        return {
            'name': _('Facturas rectificativas para revisar'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.invoice.request',
            'view_mode': 'list,form',
            'domain': [('is_revised', '=', False), ('move_type', '=', 'out_refund')],
            'context': {'group_by': 'analytic_id'},
        }

    def open_to_revise_employee(self):
        return {
            'name': _('Empleados para revisar'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.hr.employee.request',
            'view_mode': 'list,form',
            'domain': [('is_revised', '=', False)],
            'context': {'group_by': 'company_id'},
        }

    def open_to_revise_intern(self):
        return {
            'name': _('Becarios para revisar'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.hr.employee.intern.request',
            'view_mode': 'list,form',
            'domain': [('is_revised', '=', False)],
            'context': {'group_by': 'company_id'},
        }

    #Approved
    def open_new_action_approve(self):
        self.ensure_one()
        if self.model == 'document.approval':
            return self.open_approved_document()
        elif self.model == 'portal.project.request':
            return self.open_approved_project()
        elif self.model == 'portal.invoice.request':
            if self.type == 'out_invoice':
                return self.open_approved_invoice()
            else:
                return self.open_approved_invoice_refund()
        elif self.model == 'portal.hr.employee.request':
            return self.open_approved_employee()
        elif self.model == 'portal.hr.employee.intern.request':
            return self.open_approved_intern()
        elif self.model == 'portal.hr.expensive.request':
            return self.open_approved_expensive()

    def open_approved_expensive(self):
        if self.type == 'gratificacion':
            return {
                'name': _('Gratificaciones aprobadas'),
                'type': 'ir.actions.act_window',
                'res_model': 'portal.hr.expensive.request',
                'view_mode': 'list,form',
                'domain': self._gratification_domain('approve'),
                'context': {'search_default_group_project': 1},
            }
        return {
            'name': _('Gastos Aprobadas'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.hr.expensive.request',
            'view_mode': 'list,form',
                'domain': [('status', '=', 'approve')],
            'context': {'search_default_group_project': 1},
        }
    def open_approved_document(self):
        return {
            'name': _('Documentos Aprobados'),
            'type': 'ir.actions.act_window',
            'res_model': 'document.approval',
            'view_mode': 'list,form',
            'domain': [('status', '=', 'approve')],
            'context': {'group_by': 'type_id'},
        }
    def open_approved_project(self):
        return {
            'name': _('Proyectos Aprobados'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.project.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', True), ('is_revised', '=', True)],
            'context': {'group_by': 'company_id'},
        }
    def open_approved_invoice(self):
        return {
            'name': _('Facturas Aprobadas'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.invoice.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', True), ('move_type', '=', 'out_invoice')],
            'context': {'group_by': 'analytic_id'},
        }
    def open_approved_invoice_refund(self):
        return {
            'name': _('Facturas rectificativas Aprobadas'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.invoice.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', True), ('move_type', '=', 'out_refund')],
            'context': {'group_by': 'analytic_id'},
        }

    def open_approved_employee(self):
        return {
            'name': _('Contratos Aprobados'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.hr.employee.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', True), ('is_revised', '=', True)],
            'context': {'group_by': 'company_id'},
        }

    def open_approved_intern(self):
        return {
            'name': _('Becarios Aprobados'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.hr.employee.intern.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', True), ('is_revised', '=', True)],
            'context': {'group_by': 'company_id'},
        }

    #Rejected
    def open_new_action_rejected(self):
        self.ensure_one()
        if self.model == 'document.approval':
            return self.open_rejected_document()
        elif self.model == 'portal.project.request':
            return self.open_rejected_project()
        elif self.model == 'portal.invoice.request':
            if self.type == 'out_invoice':
                return self.open_rejected_invoice()
            else:
                return self.open_rejected_invoice_refund()
        elif self.model == 'portal.hr.employee.request':
            return self.open_rejected_employee()
        elif self.model == 'portal.hr.employee.intern.request':
            return self.open_rejected_intern()
        elif self.model == 'portal.hr.expensive.request':
            return self.open_rejected_expensive()

    def open_rejected_expensive(self):
        return {
            'name': _('Gastos Rechazadas'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.hr.expensive.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', False), ('is_revised', '=', True), ('move_type', '=', 'out_invoice')],
            'context': {'search_default_group_project': 1},
        }

    def open_rejected_document(self):
        return {
            'name': _('Documentos Rechazados'),
            'type': 'ir.actions.act_window',
            'res_model': 'document.approval',
            'view_mode': 'list,form',
            'domain': [('status', '=', 'rejected')],
            'context': {'group_by': 'type_id'},
        }
    def open_rejected_project(self):
        return {
            'name': _('Proyectos Rechazados'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.project.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', False), ('is_revised', '=', True)],
            'context': {'group_by': 'company_id'},
        }
    def open_rejected_invoice(self):
        return {
            'name': _('Facturas Rechazadas'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.invoice.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', False), ('is_revised', '=', True), ('move_type', '=', 'out_invoice')],
            'context': {'group_by': 'analytic_id'},
        }
    def open_rejected_invoice_refund(self):
        return {
            'name': _('Facturas rectificativas Rechazadas'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.invoice.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', False), ('is_revised', '=', True), ('move_type', '=', 'out_refund')],
            'context': {'group_by': 'analytic_id'},
        }

    def open_rejected_employee(self):
        return {
            'name': _('Contratos Rechazados'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.hr.employee.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', False), ('is_revised', '=', True)],
            'context': {'group_by': 'company_id'},
        }

    def open_rejected_intern(self):
        return {
            'name': _('Becarios Rechazados'),
            'type': 'ir.actions.act_window',
            'res_model': 'portal.hr.employee.intern.request',
            'view_mode': 'list,form',
            'domain': [('approved', '=', False), ('is_revised', '=', True)],
            'context': {'group_by': 'company_id'},
        }


    def _compute_to_revise_text(self):
        for record in self:
            number= record.count_to_revise
            number= str(number)
            record.to_revise_text = _('Para revisar: %s', number)

    def _compute_count_to_revise(self):
        for record in self:
            if record.model == 'portal.project.request':
                print("*"*100)
                record.count_to_revise = self.env['portal.project.request'].search_count(
                    [('is_revised', '=', False)])
                print("count_to_revise_project:", record.count_to_revise)
                print("*"*100)
            elif record.model == 'portal.invoice.request':
                if record.type == 'out_invoice':
                    record.count_to_revise = self._compute_count_to_revise_out_invoice()
                    # record.count_to_revise = self.env['portal.invoice.request'].search_count(
                    #     [('is_revised', '=', False),('move_type', '=', 'out_invoice')])
                else:
                    record.count_to_revise = self.env['portal.invoice.request'].search_count(
                        [('is_revised', '=', False), ('move_type', '=', 'out_refund')])
            elif record.model == 'document.approval':
                record.count_to_revise =self._compute_count_to_revise_document()
            elif record.model == 'portal.hr.employee.request':
                record.count_to_revise = self.env['portal.hr.employee.request'].search_count(
                    [('is_revised', '=', False)])
            elif record.model == 'portal.hr.employee.intern.request':
                record.count_to_revise = self.env['portal.hr.employee.intern.request'].search_count(
                    [('is_revised', '=', False)])
            elif record.model == 'portal.hr.expensive.request':
                if record.type == 'gratificacion':
                    record.count_to_revise = self.env['portal.hr.expensive.request'].search_count(
                        record._gratification_domain('approved_purchase_responsible')
                    )
                else:
                    record.count_to_revise = self._compute_count_to_revise_expensive()

    def _gratification_domain(self, status):
        self.ensure_one()
        return [('type', '=', 'gratificacion'), ('status', '=', status)]

    def _compute_count_to_revise_expensive(self):
        if self.env.user.has_group('portal_requests.group_director_investigation_and_development'):
            return self.env['portal.hr.expensive.request'].search_count([('status', 'in', ('approved_by_boss_group','approved_purchase_responsible', 'approved_director'))])
        if self.env.user.has_group('portal_requests.group_director_manager'):
            return self.env['portal.hr.expensive.request'].search_count([('status', 'in', ('approved_by_boss_group','approved_purchase_responsible', 'approved_director'))])
        if self.env.user.has_group('portal_requests.group_personnel_purchase_responsible'):
            return self.env['portal.hr.expensive.request'].search_count([('status', '=','approved_purchase_responsible')])
        if self.env.user.has_group('portal_requests.group_equip_boss'):
            return self.env['portal.hr.expensive.request'].search_count([('status', '=', 'approved_by_boss_group'),('equip_boss','=',self.env.user.id)])
        if self.env.user.has_group('portal_requests.group_project_boss'):
            return self.env['portal.hr.expensive.request'].search_count([('status', '=', 'to_revise'),('user_id','=',self.env.user.id)])
    def _compute_count_to_revise_document(self):
        if self.env.user.has_group('portal_requests.group_director_investigation_and_development'):
            return self.env['document.approval'].search_count([('status', 'in', ('approved_by_director_i_d','final_revision','sign_company'))])
        # if self.env.user.has_group('portal_requests.group_financial_director'):
        #     return self.env['document.approval'].search_count([('status', '=', 'sign_director_accounting')])
        if self.env.user.has_group('portal_requests.group_director_manager'):
            return self.env['document.approval'].search_count([('status', '=','approved_by_director_gerente')])
        if self.env.user.has_group('portal_requests.group_project_boss') or self.env.user.has_group('portal_requests.group_equip_boss'):
            return self.env['document.approval'].search_count([('status', 'not in',('approve', 'rejected'))])
    def _compute_count_to_revise_out_invoice(self):
        if self.env.user.has_group('portal_requests.group_director_investigation_and_development'):
            return self.env['portal.invoice.request'].search_count([('status', 'in', ('approved_by_boss_group','approved_by_client_responsible'))])
        if self.env.user.has_group('portal_requests.group_director_manager'):
            return self.env['portal.invoice.request'].search_count([('status', 'in', ('approved_by_boss_group','approved_by_client_responsible'))])
        if self.env.user.has_group('portal_requests.group_intern_partner_responsible'):
            return self.env['portal.invoice.request'].search_count([('status', '=','approved_by_client_responsible')])
        if self.env.user.has_group('portal_requests.group_equip_boss'):
            return self.env['portal.invoice.request'].search_count([('status', '=', 'approved_by_boss_group'),('equip_boss','=',self.env.user.id)])
        if self.env.user.has_group('portal_requests.group_project_boss'):
            return self.env['portal.invoice.request'].search_count([('status', '=', 'to_revise'),('responsible_id','=',self.env.user.id)])
    def _compute_approved_text(self):
        for record in self:
            number= record.count_approved
            number= str(number)
            if record.model == 'portal.project.request':
                record.approved_text = _('Aprobados: %s', number)
            elif record.model == 'portal.invoice.request':
                record.approved_text = _('Aprobadas: %s', number)
            elif record.model == 'document.approval':
                record.approved_text = _('Aprobados: %s', number)
            elif record.model == 'portal.hr.employee.request':
                record.approved_text = _('Aprobados: %s', number)
            elif record.model == 'portal.hr.employee.intern.request':
                record.approved_text = _('Aprobados: %s', number)
            elif record.model == 'portal.hr.expensive.request':
                record.approved_text = (
                    _('Aprobadas: %s', number)
                    if record.type == 'gratificacion'
                    else _('Aprobados: %s', number)
                )

    def _compute_count_approved(self):
        for record in self:
            if record.model == 'portal.project.request':
                record.count_approved = self.env['portal.project.request'].search_count(
                    [('approved', '=', True), ('is_revised', '=', True)])
            elif record.model == 'portal.invoice.request':
                if record.type == 'out_invoice':
                    record.count_approved = self._compute_count_approved_out_invoice()
                    record.count_approved = self.env['portal.invoice.request'].search_count(
                        [('approved', '=', True), ('is_revised', '=', True),('move_type', '=', 'out_invoice')])
                else:
                    record.count_approved = self.env['portal.invoice.request'].search_count(
                        [('approved', '=', True), ('is_revised', '=', True), ('move_type', '=', 'out_refund')])
            elif record.model == 'document.approval':
                record.count_approved = self.env['document.approval'].search_count(
                    [('status', '=', 'approve')])
            elif record.model == 'portal.hr.employee.request':
                record.count_approved = self.env['portal.hr.employee.request'].search_count(
                    [('approved', '=', True), ('is_revised', '=', True)])
            elif record.model == 'portal.hr.employee.intern.request':
                record.count_approved = self.env['portal.hr.employee.intern.request'].search_count(
                    [('approved', '=', True), ('is_revised', '=', True)])
            elif record.model == 'portal.hr.expensive.request':
                if record.type == 'gratificacion':
                    record.count_approved = self.env['portal.hr.expensive.request'].search_count(
                        record._gratification_domain('approve')
                    )
                else:
                    record.count_approved = self._compute_count_approved_expensive()

    def _compute_count_approved_expensive(self):
        if self.env.user.has_group('portal_requests.group_director_investigation_and_development'):
            return self.env['portal.hr.expensive.request'].search_count([('status', '=', 'approve')])
        if self.env.user.has_group('portal_requests.group_director_manager'):
            return self.env['portal.hr.expensive.request'].search_count([('status', '=', 'approve')])
        if self.env.user.has_group('portal_requests.group_personnel_purchase_responsible'):
            return self.env['portal.hr.expensive.request'].search_count([('status', '=', 'approve')])
        if self.env.user.has_group('portal_requests.group_equip_boss'):
            return self.env['portal.hr.expensive.request'].search_count([('status', '=', 'approve'),('equip_boss','=',self.env.user.id)])
        if self.env.user.has_group('portal_requests.group_project_boss'):
            return self.env['portal.hr.expensive.request'].search_count([('status', '=', 'approve'),('user_id','=',self.env.user.id)])

    def _compute_count_approved_out_invoice(self):
        if self.env.user.has_group('portal_requests.group_director_investigation_and_development'):
            return self.env['portal.invoice.request'].search_count([('status', '=', 'approve')])
        if self.env.user.has_group('portal_requests.group_director_manager'):
            return self.env['portal.invoice.request'].search_count([('status', '=', 'approve')])
        if self.env.user.has_group('portal_requests.group_intern_partner_responsible'):
            return self.env['portal.invoice.request'].search_count([('status', '=', 'approve')])
        if self.env.user.has_group('portal_requests.group_equip_boss'):
            return self.env['portal.invoice.request'].search_count([('status', '=', 'approve'),('equip_boss','=',self.env.user.id)])
        if self.env.user.has_group('portal_requests.group_project_boss'):
            return self.env['portal.invoice.request'].search_count([('status', '=', 'approve'),('responsible_id','=',self.env.user.id)])
    def _compute_unapproved_text(self):
        for record in self:
            number= record.count_unapproved
            number= str(number)
            if record.model == 'portal.project.request':
                record.unaproved_text = _('Rechazados: %s', number)
            elif record.model == 'portal.invoice.request':
                record.unaproved_text = _('Rechazadas: %s', number)
            elif record.model == 'document.approval':
                record.unaproved_text = _('Rechazados: %s', number)
            elif record.model == 'portal.hr.employee.request':
                record.unaproved_text = _('Rechazados: %s', number)
            elif record.model == 'portal.hr.employee.intern.request':
                record.unaproved_text = _('Rechazados: %s', number)
            elif record.model == 'portal.hr.expensive.request':
                record.unaproved_text = _('Rechazados: %s', number)


    def _compute_count_unapproved(self):
        for record in self:
            if record.model == 'portal.project.request':
                record.count_unapproved = self.env['portal.project.request'].search_count(
                    [('approved', '=', False), ('is_revised', '=', True)])
            elif record.model == 'portal.invoice.request':
                if record.type == 'out_invoice':
                    record.count_unapproved = self.env['portal.invoice.request'].search_count(
                        [('approved', '=', False), ('is_revised', '=', True),('move_type', '=', 'out_invoice')])
                else:
                    record.count_unapproved = self.env['portal.invoice.request'].search_count(
                        [('approved', '=', False), ('is_revised', '=', True), ('move_type', '=', 'out_refund')])
            elif record.model == 'document.approval':
                record.count_unapproved = self.env['document.approval'].search_count(
                    [('status', '=', 'rejected')])
            elif record.model == 'portal.hr.employee.request':
                record.count_unapproved = self.env['portal.hr.employee.request'].search_count(
                    [('approved', '=', False), ('is_revised', '=', True)])
            elif record.model == 'portal.hr.employee.intern.request':
                record.count_unapproved = self.env['portal.hr.employee.intern.request'].search_count(
                    [('approved', '=', False), ('is_revised', '=', True)])
            elif record.model == 'portal.hr.expensive.request':
                record.count_unapproved = self.env['portal.hr.expensive.request'].search_count(
                    [('status', '=', 'approve')])




