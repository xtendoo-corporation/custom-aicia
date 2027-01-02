# -*- coding: utf-8 -*-
"""Pago de factura proforma.

Una proforma de proveedor se solicita como un gasto más, pero:
- pasa siempre por el Director Gerente, sea cual sea el importe;
- al aprobarla se crea un pedido de compra confirmado (no una factura
  borrador) con la base imponible, imputado al proyecto y con la proforma
  adjunta, para que quede el compromiso hasta recibir la factura definitiva;
- el proveedor se busca por NIF o por nombre exacto y, si no existe, se crea.
"""
from unittest.mock import patch

from odoo.exceptions import UserError, ValidationError
from odoo.http import Request
from odoo.tests import HttpCase, TransactionCase, tagged

from .test_expense_request_routing_and_approve import ExpenseRoutingSetupMixin

PDF = b'%PDF-1.4 proforma'


class ProformaCommon:

    @classmethod
    def _create_proforma_data(cls):
        plan = cls.env['account.analytic.plan'].create({'name': 'Plan Proforma'})
        cls.project = cls.env['account.analytic.account'].create({
            'name': 'Proyecto Proforma', 'plan_id': plan.id, 'company_id': cls.env.company.id,
        })
        cls.requester = cls.env['res.users'].create({
            'name': 'Solicitante Proforma', 'login': 'proforma_requester_test',
            'email': 'proforma_requester_test@example.com',
        })
        cls.approver = cls._internal_user(
            'proforma_approver_test', 'portal_requests.group_personnel_purchase_responsible')
        cls.director = cls._internal_user('proforma_director_test', 'portal_requests.group_director_manager')

    @classmethod
    def _internal_user(cls, login, group_xmlid):
        return cls.env['res.users'].create({
            'name': login, 'login': login, 'email': f'{login}@example.com',
            'group_ids': [(4, cls.env.ref('base.group_user').id), (4, cls.env.ref(group_xmlid).id)],
        })

    def _proforma(self, **values):
        request = self.env['portal.hr.expensive.request'].create({
            'type': 'proforma',
            'project': self.project.id,
            'user_id': self.requester.id,
            'status': 'approved_purchase_responsible',
            'proforma_supplier_name': 'Proveedor Proforma Test',
            'proforma_concept': 'Licencias de software',
            'proforma_amount': 1500.0,
            **values,
        })
        self.env['ir.attachment'].create({
            'name': 'proforma.pdf', 'raw': PDF,
            'res_model': request._name, 'res_id': request.id,
        })
        return request

    def _approve_to_the_end(self, request):
        request.with_user(self.approver).action_approve()
        request.with_user(self.director).action_approve()
        return request.purchase_order_id


@tagged('post_install', '-at_install')
class TestExpenseProforma(ProformaCommon, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_proforma_data()

    def test_small_proforma_still_goes_to_director(self):
        request = self._proforma()
        self.assertFalse(request.is_more)
        request.with_user(self.approver).action_approve()
        self.assertEqual(request.status, 'approved_director')
        self.assertFalse(request.purchase_order_id)
        self.assertTrue(request.with_user(self.director).show_approve_button)
        self.assertFalse(request.with_user(self.approver).show_approve_button)

    def test_director_approval_confirms_purchase_order(self):
        request = self._proforma()
        order = self._approve_to_the_end(request)
        self.assertEqual(request.status, 'approve')
        self.assertEqual(order.state, 'purchase')
        self.assertEqual(order.partner_id.name, 'Proveedor Proforma Test')
        self.assertEqual(order.amount_untaxed, 1500.0)
        self.assertEqual(order.origin, request.computed_name)
        line = order.order_line
        self.assertEqual(line.product_id, self.env.ref('portal_requests.product_proforma'))
        self.assertEqual(line.name, 'Licencias de software')
        self.assertEqual(line.analytic_distribution, {str(self.project.id): 100.0})
        attachments = self.env['ir.attachment'].search(
            [('res_model', '=', 'purchase.order'), ('res_id', '=', order.id)])
        self.assertEqual(attachments.mapped('name'), ['proforma.pdf'])
        # La proforma sigue visible en la solicitud.
        self.assertTrue(self.env['ir.attachment'].search_count(
            [('res_model', '=', request._name), ('res_id', '=', request.id)]))
        action = request.action_view_purchase_order()
        self.assertEqual((action['res_model'], action['res_id']), ('purchase.order', order.id))

    def test_purchase_order_is_created_only_once(self):
        request = self._proforma()
        self._approve_to_the_end(request)
        with self.assertRaises(UserError):
            request._create_proforma_purchase_order()

    def test_missing_amount_blocks_approval(self):
        request = self._proforma(proforma_amount=0.0, status='approved_director')
        with self.assertRaises(UserError):
            request.with_user(self.director).action_approve()
        self.assertFalse(request.purchase_order_id)

    def test_supplier_found_by_vat_with_or_without_country_prefix(self):
        supplier = self.env['res.partner'].create({
            'name': 'Nombre Distinto SL', 'vat': 'ESB12345674', 'is_company': True,
        })
        for vat in ('ESB12345674', 'b-12345674'):
            request = self._proforma(proforma_supplier_vat=vat)
            self.assertEqual(request._proforma_supplier(), supplier, vat)

    def test_supplier_found_by_unique_name(self):
        supplier = self.env['res.partner'].create({'name': 'Proveedor Proforma Test', 'supplier_rank': 1})
        self.assertEqual(self._proforma()._proforma_supplier(), supplier)

    def test_supplier_created_with_valid_vat(self):
        partner = self._proforma(proforma_supplier_vat='B12345674')._proforma_supplier()
        self.assertEqual(partner.name, 'Proveedor Proforma Test')
        self.assertEqual(partner.supplier_rank, 1)
        self.assertTrue(partner.vat)

    def test_supplier_created_without_invalid_vat(self):
        # La validación del NIF depende de base_vat y de la configuración de la
        # compañía: se simula que el alta con NIF la rechaza.
        Partner = type(self.env['res.partner'])
        original_create = Partner.create

        def create_rejecting_vat(records, vals_list):
            vals_list = vals_list if isinstance(vals_list, list) else [vals_list]
            if any(vals.get('vat') for vals in vals_list):
                raise ValidationError('NIF no válido')
            return original_create(records, vals_list)

        request = self._proforma(proforma_supplier_vat='NO-VALIDO')
        with patch.object(Partner, 'create', create_rejecting_vat):
            partner = request._proforma_supplier()
        self.assertEqual(partner.name, 'Proveedor Proforma Test')
        self.assertFalse(partner.vat)
        self.assertIn('no es válido', request.message_ids[:1].body)


@tagged('post_install', '-at_install')
class TestExpenseProformaPortal(HttpCase, ExpenseRoutingSetupMixin):

    def setUp(self):
        super().setUp()
        self.password = 'expense_proforma_portal_test'
        self._setup_expense_routing_team(team_member_vals={'password': self.password})
        self.authenticate(self.team_member.login, self.password)

    def _submit(self, with_file=True, **values):
        data = {
            'csrf_token': Request.csrf_token(self),
            'expensive_type': 'proforma',
            'user_id': str(self.team_member.id),
            'company_id': str(self.analytic.id),
            'proforma_supplier_name': 'Proveedor Portal',
            'proforma_supplier_vat': 'B12345674',
            'proforma_concept': 'Equipo de medida',
            'proforma_amount': '12500,00',
            **values,
        }
        files = [('file', ('proforma.pdf', PDF, 'application/pdf'))] if with_file else None
        return self.url_open(
            '/portal/hr_expensive_request/submit', data=data, files=files, allow_redirects=False)

    def _requests(self):
        return self.env['portal.hr.expensive.request'].sudo().search(
            [('user_id', '=', self.team_member.id)])

    def test_form_offers_proforma(self):
        response = self.url_open('/portal/hr_expensive_request')
        self.assertIn('value="proforma"', response.text)
        for name in ('proforma_supplier_name', 'proforma_supplier_vat', 'proforma_concept', 'proforma_amount'):
            self.assertIn(f'name="{name}"', response.text)

    def test_submit_stores_proforma_data(self):
        response = self._submit()
        self.assertEqual(response.status_code, 303)
        request = self._requests()
        self.assertEqual(request.type, 'proforma')
        self.assertEqual(request.status, 'approved_by_boss_group')
        self.assertEqual(request.proforma_supplier_name, 'Proveedor Portal')
        self.assertEqual(request.proforma_supplier_vat, 'B12345674')
        self.assertEqual(request.proforma_concept, 'Equipo de medida')
        self.assertEqual(request.proforma_amount, 12500.0)
        self.assertTrue(request.is_more)

    def test_submit_without_required_data_is_rejected(self):
        for values, with_file in (
            ({'proforma_concept': ''}, True),
            ({'proforma_supplier_name': ' '}, True),
            ({'proforma_amount': '0'}, True),
            ({}, False),
        ):
            response = self._submit(with_file=with_file, **values)
            self.assertIn('error=proforma', response.headers.get('Location', ''), values)
        self.assertFalse(self._requests())

    def test_detail_shows_proforma_data(self):
        self._submit()
        request = self._requests()
        response = self.url_open(f'/my/expenses/{request.id}')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Proveedor Portal', response.text)
        self.assertIn('Equipo de medida', response.text)
