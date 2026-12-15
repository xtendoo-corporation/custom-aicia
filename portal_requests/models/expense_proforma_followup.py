"""Seguimiento de las proformas pagadas pendientes de factura definitiva.

Contabilidad marca la proforma como pagada al hacer el pago anticipado al
proveedor. Mientras el pedido de compra no tenga una factura de proveedor
publicada, la proforma aparece en el informe "Proformas sin factura" con su
responsable, equipo y proyecto. Como medida disuasoria, Contabilidad puede
cargar el importe como anticipo (cuenta 460) al Jefe de Equipo: el apunte
traslada al Jefe de Equipo el saldo deudor que el pago dejó en el proveedor.
"""
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

ACCOUNTANT_GROUP = 'account.group_account_invoice'


class ResCompany(models.Model):
    _inherit = 'res.company'

    proforma_advance_account_id = fields.Many2one(
        'account.account',
        string='Anticipos por proformas sin factura (460)',
        check_company=True,
        help='Cuenta a la que se carga al Jefe de Equipo el importe de una proforma pagada '
             'cuya factura definitiva no llega.',
    )


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    proforma_advance_account_id = fields.Many2one(
        related='company_id.proforma_advance_account_id', readonly=False)


class PortalHrExpensiveRequest(models.Model):
    _inherit = 'portal.hr.expensive.request'

    proforma_invoiced = fields.Boolean(
        string='Factura definitiva recibida', compute='_compute_proforma_invoiced', store=True,
        help='El pedido de compra de la proforma tiene una factura de proveedor publicada.')
    proforma_order_amount = fields.Monetary(
        string='Importe del pedido', related='purchase_order_id.amount_total',
        currency_field='proforma_order_currency_id')
    proforma_order_currency_id = fields.Many2one(related='purchase_order_id.currency_id')
    proforma_days_pending = fields.Integer(
        string='Días sin factura', compute='_compute_proforma_days_pending',
        help='Días desde el pago de la proforma sin recibir la factura definitiva.')
    proforma_advance_move_id = fields.Many2one(
        'account.move', string='Anticipo al Jefe de Equipo', copy=False, readonly=True)

    @api.depends('purchase_order_id.order_line.invoice_lines.move_id.state')
    def _compute_proforma_invoiced(self):
        for record in self:
            bills = record.purchase_order_id.order_line.invoice_lines.move_id
            record.proforma_invoiced = any(
                bill.state == 'posted' and bill.move_type == 'in_invoice' for bill in bills)

    @api.depends('is_paid', 'paid_date', 'proforma_invoiced')
    def _compute_proforma_days_pending(self):
        today = fields.Date.context_today(self)
        for record in self:
            pending = record.type == 'proforma' and record.is_paid and not record.proforma_invoiced
            record.proforma_days_pending = (today - record.paid_date).days if pending and record.paid_date else 0

    def _check_proforma_accountant(self):
        if not self.env.user.has_group(ACCOUNTANT_GROUP):
            raise AccessError(_('Solo Contabilidad puede registrar el pago o el anticipo de una proforma.'))

    def action_mark_proforma_paid(self):
        """Contabilidad marca la proforma como pagada al proveedor."""
        self.ensure_one()
        self._check_proforma_accountant()
        if self.type != 'proforma' or self.status != 'approve' or not self.purchase_order_id:
            raise UserError(_('Solo se puede marcar como pagada una proforma aprobada con su pedido de compra.'))
        if self.is_paid:
            raise UserError(_('La proforma ya está marcada como pagada.'))
        self.write({
            'is_paid': True,
            'paid_date': fields.Date.context_today(self),
            'paid_by_id': self.env.user.id,
        })
        self.message_post(body=_('Proforma marcada como pagada por %s.', self.env.user.name))

    def _proforma_boss_partner(self):
        """Contacto al que se carga el anticipo: el de trabajo del Jefe de
        Equipo como empleado o, si no tiene ficha, el de su usuario."""
        self.ensure_one()
        boss = self.equip_boss
        if not boss:
            raise UserError(_('El proyecto %s no tiene Jefe de Equipo al que cargar el anticipo.',
                              self.project.display_name))
        employee = self.env['hr.employee'].sudo().search([('user_id', '=', boss.id)], limit=1)
        return employee.work_contact_id or boss.partner_id

    def action_charge_proforma_advance(self):
        """Carga al Jefe de Equipo, como anticipo, el importe de una proforma
        pagada sin factura definitiva: Debe 460 (Jefe de Equipo) / Haber
        cuenta a pagar del proveedor, que el pago había dejado en deudor."""
        self.ensure_one()
        self._check_proforma_accountant()
        if self.type != 'proforma' or not self.is_paid or self.proforma_invoiced:
            raise UserError(_('Solo se carga el anticipo de una proforma pagada sin factura definitiva.'))
        if self.proforma_advance_move_id and self.proforma_advance_move_id.state != 'cancel':
            raise UserError(_('El anticipo ya está registrado en el asiento %s.',
                              self.proforma_advance_move_id.name))
        order = self.purchase_order_id
        company = order.company_id
        advance_account = company.proforma_advance_account_id
        if not advance_account:
            raise UserError(_('Configure en Ajustes la cuenta de anticipos por proformas sin factura (460).'))
        supplier = order.partner_id.commercial_partner_id
        payable_account = supplier.with_company(company).property_account_payable_id
        journal = self.env['account.journal'].search(
            [*self.env['account.journal']._check_company_domain(company), ('type', '=', 'general')], limit=1)
        if not journal:
            raise UserError(_('No hay ningún diario de operaciones varias en %s.', company.name))
        boss_partner = self._proforma_boss_partner()
        amount = order.amount_total
        label = _('Anticipo por proforma sin factura %(order)s - %(supplier)s',
                  order=order.name, supplier=supplier.name)
        move = self.env['account.move'].with_company(company).create({
            'move_type': 'entry',
            'journal_id': journal.id,
            'date': fields.Date.context_today(self),
            'ref': label,
            'line_ids': [
                fields.Command.create({
                    'name': label, 'account_id': advance_account.id,
                    'partner_id': boss_partner.id, 'debit': amount, 'credit': 0.0,
                }),
                fields.Command.create({
                    'name': label, 'account_id': payable_account.id,
                    'partner_id': supplier.id, 'debit': 0.0, 'credit': amount,
                }),
            ],
        })
        move.action_post()
        self.proforma_advance_move_id = move
        self.message_post(body=_('Importe cargado como anticipo a %(boss)s en el asiento %(move)s.',
                                 boss=boss_partner.name, move=move.name))
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'account.move',
            'res_id': move.id,
            'view_mode': 'form',
        }
