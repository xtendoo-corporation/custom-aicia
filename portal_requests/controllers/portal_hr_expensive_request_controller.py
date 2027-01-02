from odoo.http import request, Controller, route
import base64

from .portal_pdf_utils import ensure_pdf

class PortalHrExpensiveRequestController(Controller):
    # Por encima de este importe el gasto requiere al Director Gerente.
    DIRECTOR_THRESHOLD = 10000.0

    @staticmethod
    def _parse_amount(value):
        """Importe del formulario: admite coma o punto decimal. Un valor no
        numérico se trata como cero (el formulario lo rechaza)."""
        try:
            return float((value or '').strip().replace(',', '.'))
        except ValueError:
            return 0.0

    @staticmethod
    def _uploaded_files(field_name):
        return [
            file_storage for file_storage in request.httprequest.files.getlist(field_name)
            if file_storage and file_storage.filename
        ]

    @staticmethod
    def _get_beneficiary(expensive_type, project, requester, value):
        """Empleado elegido en «A favor de». Sin elegir, una liquidación es a
        favor del solicitante y una compra se sigue pagando al proveedor.
        Devuelve None si el valor recibido no es un empleado permitido."""
        ExpenseRequest = request.env['portal.hr.expensive.request'].sudo()
        no_employee = request.env['hr.employee'].sudo()
        if expensive_type not in ExpenseRequest._beneficiary_types:
            return no_employee
        if not value:
            if expensive_type != 'liquidacion_gastos':
                return no_employee
            return ExpenseRequest._employees_of_users(requester)[:1]
        allowed = ExpenseRequest._employees_of_users(project.work_group_id.user_ids | requester)
        return allowed.filtered(lambda employee: str(employee.id) == value) or None

    @staticmethod
    def _create_attachment(expensive, file_storage, name=None):
        return request.env['ir.attachment'].sudo().create({
            'name': name or file_storage.filename,
            'res_model': 'portal.hr.expensive.request',
            'res_id': expensive.id,
            'datas': base64.b64encode(file_storage.read()),
            'type': 'binary',
            'mimetype': file_storage.content_type or 'application/pdf',
        })

    @classmethod
    def _create_payment_orders(cls, expensive, file_storages):
        """Adjuntos de la orden de pago: sin límite de archivos ni de formato."""
        attachments = request.env['ir.attachment'].sudo()
        for file_storage in file_storages:
            attachments |= cls._create_attachment(
                expensive, file_storage, name="orden_pago_" + file_storage.filename)
        return attachments

    @route('/portal/hr_expensive_request', auth='user', website=True)
    def hr_expensive_request_form(self, **kwargs):
        # Obtener el usuario actual
        user = request.env.user
        # Obtener las compañías permitidas para el usuario logueado
        allowed_work_groups = request.env['portal.work.group'].search(
            request.env['portal.work.group']._boss_or_administrative_domain(user)
        )
        allowed_companies = request.env['account.analytic.account'].search([
            ('responsible_id', '=', user.id)
        ])

        if allowed_work_groups and user.has_group('portal_requests.group_equip_boss'):
            wg_companies = request.env['account.analytic.account'].search(
                [('work_group_id', 'in', allowed_work_groups.ids)]
            )
            allowed_companies = allowed_companies | wg_companies
        return request.render('portal_requests.portal_hr_expensive_request_template', {
            'companies': allowed_companies,
            'beneficiaries': request.env['portal.hr.expensive.request']._beneficiary_options(
                allowed_companies, user),
        })

    @route('/portal/hr_expensive_request/submit', type='http', auth='user', website=True, methods=['POST'])
    def hr_expensive_request_submit(self, **post):
        expensive_type = post.get('expensive_type')
        user_id = int(post.get('user_id'))
        status = 'approved_by_boss_group'
        project = int(post.get('company_id'))
        analytic = request.env['account.analytic.account'].sudo().browse(project)
        work_group_id = analytic.work_group_id
        first_approver = (work_group_id.free_roles and analytic.approver_id) or work_group_id.equip_boss
        user_to_notify = [first_approver]
        user_name = request.env['res.users'].sudo().browse(int(user_id)).name
        company_name = request.env['account.analytic.account'].sudo().browse(project).name
        is_more = post.get('is_more')
        liquidation_amount = 0.0
        ticket_files = invoice_files = []
        payment_order_files = []
        hired_by_aicia = False
        gratification_amount = 0.0
        gratification_beneficiary = False
        proforma_values = {}
        if expensive_type == 'proforma':
            proforma_values = {
                'proforma_supplier_name': (post.get('proforma_supplier_name') or '').strip(),
                'proforma_supplier_vat': (post.get('proforma_supplier_vat') or '').strip(),
                'proforma_concept': (post.get('proforma_concept') or '').strip(),
                'proforma_amount': self._parse_amount(post.get('proforma_amount')),
            }
            if (proforma_values['proforma_amount'] <= 0 or not proforma_values['proforma_supplier_name']
                    or not proforma_values['proforma_concept'] or not self._uploaded_files('file')):
                return request.redirect('/portal/hr_expensive_request?error=proforma')
            # Siempre pasa por el Director Gerente; is_more solo informa del importe.
            is_more = proforma_values['proforma_amount'] > self.DIRECTOR_THRESHOLD
        if expensive_type == 'gratificacion':
            hired_by_aicia = bool(post.get('hired_by_aicia'))
            gratification_beneficiary = (post.get('gratification_beneficiary') or '').strip()
            gratification_amount = self._parse_amount(post.get('gratification_amount'))
            if gratification_amount <= 0 or not gratification_beneficiary:
                return request.redirect('/portal/hr_expensive_request?error=gratification')
        if expensive_type == 'liquidacion_gastos':
            liquidation_amount = self._parse_amount(post.get('liquidation_amount'))
            ticket_files = self._uploaded_files('ticket_files')
            invoice_files = self._uploaded_files('invoice_files')
            if liquidation_amount <= 0 or not (ticket_files or invoice_files):
                return request.redirect('/portal/hr_expensive_request?error=liquidation')
            payment_order_files = self._uploaded_files('payment_order_file')
            ensure_pdf(*ticket_files, *invoice_files)
            # En la liquidación el umbral se decide con el total declarado.
            is_more = liquidation_amount > self.DIRECTOR_THRESHOLD
        requester = request.env['res.users'].sudo().browse(int(user_id))
        beneficiary = self._get_beneficiary(
            expensive_type, request.env['account.analytic.account'].sudo().browse(project),
            requester, post.get('beneficiary_employee_id'))
        if beneficiary is None:
            return request.redirect('/portal/hr_expensive_request?error=beneficiary')
        # A petición del cliente, el Administrativo vuelve a pasar por la
        # aprobación del Jefe de Equipo: solo el propio Jefe de Equipo
        # solicita directamente al Responsable de Compras (o de
        # Clientes/Becarios para gratificaciones).
        if requester.id == first_approver.id:
            status = 'approved_purchase_responsible'
            # Usar sudo para evitar error de permisos al acceder a grupos desde portal
            group_xmlid = (
                'portal_requests.group_intern_partner_responsible'
                if expensive_type == 'gratificacion' and not hired_by_aicia
                else 'portal_requests.group_personnel_purchase_responsible'
            )
            group = request.env.ref(group_xmlid).sudo()
            user_to_notify = group.user_ids
        expensive = request.env['portal.hr.expensive.request'].sudo().create({
            'type': expensive_type,
            'user_id': user_id,
            'status': status,
            'project': project,
            'is_more': is_more,
            'liquidation_amount': liquidation_amount,
            'hired_by_aicia': hired_by_aicia,
            'gratification_amount': gratification_amount,
            'gratification_beneficiary': gratification_beneficiary,
            'beneficiary_employee_id': beneficiary.id,
            **proforma_values,
        })
        if expensive_type == 'liquidacion_gastos':
            for ticket_file in ticket_files:
                self._create_attachment(expensive, ticket_file)
            invoice_attachments = request.env['ir.attachment'].sudo()
            for invoice_file in invoice_files:
                invoice_attachments |= self._create_attachment(expensive, invoice_file)
            expensive.employee_invoice_attachment_ids = invoice_attachments
            expensive.payment_order_attachment_ids = self._create_payment_orders(expensive, payment_order_files)
        else:
            attachments = self._uploaded_files('file')
            inventory_attachment = next(iter(self._uploaded_files('inventory_file')), None)
            ensure_pdf(*attachments, inventory_attachment)
            for attachment in attachments:
                self._create_attachment(expensive, attachment)
            if expensive_type == 'bienes_servicios':
                # Orden de pago: sin límite de archivos ni de formato.
                expensive.payment_order_attachment_ids = self._create_payment_orders(
                    expensive, self._uploaded_files('payment_order_file'))
            if inventory_attachment:
                self._create_attachment(
                    expensive, inventory_attachment, name="inventario_" + inventory_attachment.filename)
        self.send_request_email(user_to_notify,user_name, company_name, expensive)

        return request.redirect('/my/expenses/thank-you')

    def send_request_email(self,to_notify_users, user_name,company_name, expensive_request):
        backend_link = f"/web#id={expensive_request.id}&cids=1-24-28-29-32-25-30-31&menu_id=899&active_id=1&model=portal.hr.expensive.request&view_type=form"
        for admin_user in to_notify_users:
            admin_name = admin_user.name
            # El Jefe de Equipo es usuario de portal: enlace al portal.
            expensive_request_link = expensive_request._notify_link_for(admin_user, backend_link)
            body_html = f"""
                        <p>Estimado/a {admin_name},</p>
                        <p>El usuario {user_name} ha creado una solicitud de gasto en el proyecto {company_name}.</p>
                        <p>A continuación, se detallan los datos de la solicitud:
                        <ul>
                            <li><strong>Usuario:</strong> {user_name}</li>
                            <li><strong>Proyecto:</strong> {company_name}</li>
                            <li><strong>Enlace:</strong> <a href="{expensive_request_link}">Solicitud</a></li>
                        <ul>
                        </p>
                        {expensive_request._gratification_beneficiary_html()}{expensive_request._beneficiary_html()}
                        <p>Saludos cordiales, Odoo</p>
                    """
            email = admin_user.email
            mail_values = {
                'subject': f'Solicitud de Gasto',
                'email_from': request.env.user.email or 'no-reply@example.com',
                'email_to': email,
                'body_html': body_html,
            }
            mail = request.env['mail.mail'].sudo().create(mail_values)

            mail.send()

        return request.render("portal.email_sent_confirmation")
