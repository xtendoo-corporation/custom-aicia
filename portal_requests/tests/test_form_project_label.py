# -*- coding: utf-8 -*-
"""El selector de proyecto de los formularios del portal se llama "Proyecto".

Los formularios enlazan con cuentas analíticas (proyectos), no con compañías,
así que la etiqueta antigua "Compañía" induce a error al solicitante.
"""
from odoo.tests import HttpCase, tagged

from .test_expense_request_routing_and_approve import ExpenseRoutingSetupMixin

FORM_ROUTES = [
    '/portal/hr_expensive_request',
    '/portal/purchase_order_request',
    '/portal/project_end_request',
    '/portal/project_request',
]
HR_FORM_ROUTES = [
    '/portal/hr_employee_request',
    '/portal/hr_employee_intern_request',
]
PROJECT_LABEL = 's_website_form_label_content">Proyecto'
OLD_COMPANY_LABEL = 's_website_form_label_content">Compañía'


@tagged('post_install', '-at_install')
class TestProjectLabelInPortalForms(HttpCase, ExpenseRoutingSetupMixin):

    def setUp(self):
        super().setUp()
        self.password = 'project_label_form_test'
        self._setup_expense_routing_team(
            team_member_vals={'password': self.password},
        )

    def _assert_form_labels(self, routes):
        for route in routes:
            with self.subTest(route=route):
                response = self.url_open(route)
                self.assertEqual(response.status_code, 200)
                self.assertIn(PROJECT_LABEL, response.text)
                self.assertNotIn(OLD_COMPANY_LABEL, response.text)

    def test_request_forms_label_the_project_selector_as_proyecto(self):
        self.authenticate(self.team_member.login, self.password)
        self._assert_form_labels(FORM_ROUTES)

    def test_hr_forms_label_the_project_selector_as_proyecto(self):
        # Los formularios de RRHH exigen acceso a contratos y puestos.
        hr_user = self.env['res.users'].create({
            'name': 'RRHH Etiqueta Proyecto',
            'login': 'project_label_hr_test',
            'email': 'project_label_hr_test@example.com',
            'password': self.password,
            'group_ids': [(6, 0, [
                self.env.ref('base.group_user').id,
                self.env.ref('hr.group_hr_user').id,
            ])],
        })
        self.authenticate(hr_user.login, self.password)
        self._assert_form_labels(HR_FORM_ROUTES)
