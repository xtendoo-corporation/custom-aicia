from odoo import api, fields, models


class WorkGroup(models.Model):
    _name = 'portal.work.group'
    _description = 'Grupos de Trabajo'

    name = fields.Char(string='Nombre', required=True)
    code = fields.Char(string='Código', required=True)
    user_ids = fields.Many2many(
        'res.users',
        'work_group_users_rel',
        'group_id',
        'user_id',
        string='Usuarios'
    )

    free_roles = fields.Boolean(
        string='Asignación libre de roles',
        help='En sus proyectos se puede elegir a cualquier empleado como responsable, '
             'miembro o aprobador de gastos.')

    equip_boss_domain = fields.Many2many('res.users', compute='_compute_equip_boss_domain')


    @api.depends('user_ids')
    def _compute_equip_boss_domain(self):
        for record in self:
            if record.user_ids:
                # Usar has_group para detectar correctamente usuarios portal/internos
                # ya que group_ids no incluye grupos implícitos/heredados
                domain_user = record.user_ids.filtered(
                    lambda u: u.has_group('portal_requests.group_equip_boss')
                )
                record.equip_boss_domain = domain_user.ids
            else:
                record.equip_boss_domain = []

    equip_boss = fields.Many2one(
        'res.users',
        string='Jefe de Equipo'
    )

    administrative_domain = fields.Many2many('res.users', compute='_compute_administrative_domain')

    @api.depends('user_ids')
    def _compute_administrative_domain(self):
        for record in self:
            if record.user_ids:
                # Usar has_group para detectar correctamente usuarios portal/internos
                # ya que group_ids no incluye grupos implícitos/heredados. Se filtra
                # específicamente por group_administrative (no por group_equip_boss)
                # para que solo aparezcan usuarios con el rol Administrativo.
                domain_user = record.user_ids.filtered(
                    lambda u: u.has_group('portal_requests.group_administrative')
                )
                record.administrative_domain = domain_user.ids
            else:
                record.administrative_domain = []

    administrative_id = fields.Many2one(
        'res.users',
        string='Administrativo'
    )

    def _is_boss_or_administrative(self, user):
        """True si `user` es el Jefe de Equipo o el Administrativo de este
        grupo de trabajo. Ambos roles ven los mismos proyectos y solicitudes
        del equipo; el Administrativo solo se diferencia en que no ve la
        información económica (ver _hide_project_financials en el portal)."""
        if not self:
            return False
        self.ensure_one()
        if self._sees_all_work_groups(user):
            return True
        return self.equip_boss == user or self.administrative_id == user

    def _is_equip_boss_step_approver(self, user):
        """True si `user` puede aprobar o rechazar el paso "Aprobación del
        Jefe de Equipo" de una solicitud de este grupo de trabajo: solo el
        Jefe de Equipo del grupo, nunca el Administrativo (no tiene un estado
        propio en el circuito). Sin grupo de trabajo (recordset vacío, p.ej.
        las solicitudes de "Finalizar proyecto"), cualquier usuario con el
        perfil de Jefe de Equipo que no sea Administrativo."""
        if user.has_group('portal_requests.group_aicia_admin'):
            # El perfil Admin puede aprobar este paso en cualquier grupo.
            return True
        if self:
            self.ensure_one()
            return self.equip_boss == user
        return (
            user.has_group('portal_requests.group_equip_boss')
            and not user.has_group('portal_requests.group_administrative')
        )

    def _equip_boss_step_recipients(self):
        """A quién avisar de una solicitud pendiente del paso "Aprobación del
        Jefe de Equipo": el Jefe de Equipo de este grupo. Sin grupo de trabajo
        (recordset vacío) se mantiene el aviso de siempre a todos los Jefes
        de Equipo, excluyendo a los Administrativos, que no aprueban ese paso."""
        if self:
            self.ensure_one()
            return self.equip_boss
        boss_users = self.env.ref('portal_requests.group_equip_boss').sudo().user_ids
        return boss_users.filtered(
            lambda user: not user.has_group('portal_requests.group_administrative')
        )

    @api.model
    def _sees_all_work_groups(self, user):
        """True si `user` ve los proyectos y solicitudes de todos los grupos
        de trabajo: el perfil Admin y la Secretaria. Solo da visibilidad; la
        aprobación se decide aparte en _is_equip_boss_step_approver()."""
        return user.has_group('portal_requests.group_aicia_admin') or user.has_group(
            'portal_requests.group_secretary'
        )

    @api.model
    def _boss_or_administrative_domain(self, user):
        """Dominio ir.rule-friendly: grupos de trabajo donde `user` es Jefe
        de Equipo o Administrativo (Admin y Secretaria los ven todos)."""
        if self._sees_all_work_groups(user):
            return [(1, '=', 1)]
        return ['|', ('equip_boss', '=', user.id), ('administrative_id', '=', user.id)]

    @api.model
    def _requestable_domain(self, user):
        """Grupos de trabajo para los que `user` puede crear solicitudes:
        aquellos de los que es miembro, o todos si los ve todos."""
        if self._sees_all_work_groups(user):
            return []
        return [('user_ids', 'in', user.id)]
