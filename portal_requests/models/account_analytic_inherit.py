from odoo import api, fields, models


class AccountAnalyticAccountInherit(models.Model):
    _inherit = ['account.analytic.account', 'portal.mixin']
    _name = 'account.analytic.account'

    sujeto_convenio = fields.Boolean(string='Sujeto a Convenio', tracking=True)

    clientes_asociados = fields.Many2many('res.partner', 'account_analytic_partner_rel', 'account_id', 'partner_id',
                                        string='Clientes Asociados',
                                        domain="[('id', 'not in', clientes_asociados_domain)]")
    observaciones = fields.Text(string='Observaciones', tracking=True)


    @api.depends('partner_id', 'clientes_asociados')
    def _compute_clientes_asociados_domain(self):
        for record in self:
            excluded_partners = record.clientes_asociados.ids
            if record.partner_id:
                excluded_partners.append(record.partner_id.id)
            record.clientes_asociados_domain = excluded_partners

    clientes_asociados_domain = fields.Many2many('res.partner', compute='_compute_clientes_asociados_domain')

    work_group_id = fields.Many2one('portal.work.group', string='Grupo de Trabajo', tracking=True)
    responsible_domain = fields.Many2many('res.users', compute='_compute_responsible_domain')
    work_group_boss_id = fields.Many2one('res.users', string='Jefe de Equipo', related='work_group_id.equip_boss', store=True)
    work_group_administrative_id = fields.Many2one('res.users', string='Administrativo', related='work_group_id.administrative_id', store=True)

    @api.depends('work_group_id', 'work_group_id.free_roles')
    def _compute_responsible_domain(self):
        employee_users = None
        for record in self:
            if record.work_group_id.free_roles:
                if employee_users is None:
                    employee_users = self.env['hr.employee'].sudo().search(
                        [('user_id', '!=', False)]).user_id
                record.responsible_domain = employee_users.ids
            elif record.work_group_id:
                record.responsible_domain = record.work_group_id.user_ids.ids
            else:
                record.responsible_domain = []

    responsible_id = fields.Many2one('res.users', string='Responsable', tracking=True,
                                     domain="[('id', 'in', responsible_domain)]")
    member_ids = fields.Many2many(
        'res.users',
        'account_analytic_account_member_rel',
        'account_id',
        'user_id',
        string='Miembros del Proyecto',
        domain="[('id', 'in', responsible_domain)]",
    )

    free_roles = fields.Boolean(related='work_group_id.free_roles')
    approver_id = fields.Many2one(
        'res.users', string='Aprobador de gastos', tracking=True,
        domain="[('id', 'in', responsible_domain)]",
        help='Aprueba el primer paso de las solicitudes de gasto del proyecto en lugar '
             'del Jefe de Equipo. Solo en grupos con asignación libre de roles.')

    user_can_edit = fields.Boolean(string='User Can Edit', compute='_compute_user_can_edit')
    presupuesto = fields.Float(string='Presupuesto AICIA', tracking=True)

    # Datos del proyecto en el sistema legado AICIA (hoja Proyectos del libro
    # de datos). Los importes del legado vienen en céntimos y aquí en euros.
    fecha_alta = fields.Date(string='Fecha de alta', tracking=True)
    fecha_baja = fields.Date(string='Fecha de baja', tracking=True)
    tope_ingresos = fields.Float(string='Tope de ingresos', tracking=True)
    presupuesto_material_fungible = fields.Float(string='Material fungible')
    presupuesto_material_inventariable = fields.Float(string='Material inventariable')
    presupuesto_personal_sin_convenio = fields.Float(string='Personal sin convenio')
    presupuesto_otras_colaboraciones = fields.Float(string='Otras colaboraciones')
    presupuesto_desplazamientos = fields.Float(string='Desplazamientos')
    presupuesto_otros_gastos = fields.Float(string='Otros gastos')
    presupuesto_retenciones = fields.Float(string='Retenciones')
    memoria = fields.Text(string='Memoria')

    @api.model
    def _portal_payment_visible_domain(self, user):
        """Proyectos cuyo histórico de pagos y facturas ve `user` en el portal.

        - Admin y Secretaria: todos.
        - Jefe de Equipo: los suyos y los de sus grupos de trabajo.
        - Administrativo y resto: solo los proyectos de los que es
          responsable (el histórico de pagos del equipo es información
          económica que el Administrativo no ve).
        """
        if self.env['portal.work.group']._sees_all_work_groups(user):
            return []
        domain = ['|', ('responsible_id', '=', user.id), ('approver_id', '=', user.id)]
        is_boss = user.has_group('portal_requests.group_equip_boss') and not user.has_group(
            'portal_requests.group_administrative'
        )
        if is_boss and user.work_group_ids:
            domain = ['|'] + domain + [('work_group_id', 'in', user.work_group_ids.ids)]
        return domain

    def _portal_movement_domain(self, year=None, search=None):
        """Apuntes analíticos del proyecto, opcionalmente de un año y que
        contengan `search` en el concepto, la cuenta, la empresa o el asiento."""
        self.ensure_one()
        domain = [(self.plan_id._column_name(), '=', self.id)]
        if year:
            domain += [('date', '>=', f'{year}-01-01'), ('date', '<=', f'{year}-12-31')]
        if search:
            domain += [
                '|', '|', '|', '|',
                ('name', 'ilike', search),
                ('general_account_id.code', 'ilike', search),
                ('general_account_id.name', 'ilike', search),
                ('partner_id.name', 'ilike', search),
                ('move_line_id.move_id.name', 'ilike', search),
            ]
        return domain

    def _portal_movement_years(self):
        """Años con movimientos del proyecto, del más reciente al más antiguo."""
        self.ensure_one()
        groups = self.env['account.analytic.line'].sudo()._read_group(
            self._portal_movement_domain(), groupby=['date:year'],
        )
        return sorted((date.year for (date,) in groups if date), reverse=True)

    def _portal_movement_values(self, year=None, search=None, offset=0, limit=None):
        """Movimientos del proyecto para el portal, del más reciente al más
        antiguo, con el saldo acumulado tras cada movimiento.

        El saldo acumulado se calcula sobre los movimientos filtrados: sin
        filtros, el de la primera fila coincide con el saldo del proyecto.
        """
        self.ensure_one()
        Line = self.env['account.analytic.line'].sudo()
        domain = self._portal_movement_domain(year=year, search=search)
        order = 'date desc, id desc'
        [(total,)] = Line._read_group(domain, aggregates=['amount:sum'])
        total = total or 0.0
        newer_amount = sum(Line.search(domain, order=order, limit=offset).mapped('amount')) if offset else 0.0
        balance = total - newer_amount
        movements = []
        for line in Line.search(domain, order=order, offset=offset, limit=limit):
            movements.append({'line': line, 'balance': balance})
            balance -= line.amount
        return {'movements': movements, 'total': total}

    @api.depends('work_group_id', 'responsible_id')
    def _compute_user_can_edit(self):
        for record in self:
            user = self.env.user
            if user.has_group('portal_requests.group_director_manager'):
                record.user_can_edit = True
            elif user.has_group('portal_requests.group_director_investigation_and_development'):
                record.user_can_edit = True
            elif record.responsible_id == user:
                record.user_can_edit = True
            else:
                record.user_can_edit = False

    def _compute_attachment_count(self):
        Attachment = self.env['ir.attachment']
        for record in self:
            attachment_count = Attachment.search_count([
                ('res_model', '=', 'account.analytic.account'),
                ('res_id', '=', record.id)
            ])
            record.attachment_count = attachment_count

    attachment_count = fields.Integer(string='Adjuntos', compute='_compute_attachment_count')

    def _compute_invoice_count(self):
        """Cuenta las facturas asociadas a esta cuenta analítica"""
        for record in self:
            # Buscar facturas que tengan líneas con distribución analítica para este proyecto
            invoice_lines = self.env['account.move.line'].search([
                ('analytic_distribution', '!=', False),
                ('move_id.move_type', 'in', ['out_invoice', 'out_refund', 'in_invoice', 'in_refund']),
                ('move_id.state', '!=', 'cancel')
            ])

            # Filtrar las que contienen este analytic account en su distribución
            # analytic_distribution es un JSON como: {"42": 100.0} o {"42,43": 50.0}
            invoice_ids = set()
            for line in invoice_lines:
                if line.analytic_distribution:
                    for key in line.analytic_distribution.keys():
                        # Las claves pueden ser "42" o "42,43" (múltiples IDs separados por coma)
                        analytic_ids = [int(id_str) for id_str in key.split(',')]
                        if record.id in analytic_ids:
                            invoice_ids.add(line.move_id.id)
                            break

            record.invoice_count = len(invoice_ids)

    invoice_count = fields.Integer(string='Facturas Asociadas', compute='_compute_invoice_count')

    def action_view_invoices(self):
        """Abre las facturas asociadas a esta cuenta analítica"""
        # Buscar facturas que tengan líneas con distribución analítica para este proyecto
        invoice_lines = self.env['account.move.line'].search([
            ('analytic_distribution', '!=', False),
            ('move_id.move_type', 'in', ['out_invoice', 'out_refund', 'in_invoice', 'in_refund']),
            ('move_id.state', '!=', 'cancel')
        ])

        # Filtrar las que contienen este analytic account en su distribución
        # analytic_distribution es un JSON como: {"42": 100.0} o {"42,43": 50.0}
        invoice_ids = []
        for line in invoice_lines:
            if line.analytic_distribution:
                for key in line.analytic_distribution.keys():
                    # Las claves pueden ser "42" o "42,43" (múltiples IDs separados por coma)
                    analytic_ids = [int(id_str) for id_str in key.split(',')]
                    if self.id in analytic_ids:
                        if line.move_id.id not in invoice_ids:
                            invoice_ids.append(line.move_id.id)
                        break

        return {
            'name': 'Facturas del Proyecto',
            'type': 'ir.actions.act_window',
            'res_model': 'account.move',
            'view_mode': 'tree,form',
            'domain': [('id', 'in', invoice_ids)],
            'context': {'create': False},
            'target': 'current',
        }

    def action_open_attachments(self):
        return {
            'name': 'Adjuntos',
            'type': 'ir.actions.act_window',
            'res_model': 'ir.attachment',
            'view_mode': 'tree,kanban,form',
            'domain': [
                ('res_model', '=', 'account.analytic.account'),
                ('res_id', '=', self.id)
            ],
            'context': {
                'default_res_model': 'account.analytic.account',
                'default_res_id': self.id,
            },
            'target': 'current',
        }
