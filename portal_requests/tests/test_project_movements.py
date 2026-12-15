# -*- coding: utf-8 -*-
"""Histórico de movimientos de un proyecto en el portal.

Los jefes de equipo y la secretaría consultan los apuntes analíticos de sus
proyectos (todos, no solo los de facturas) con el saldo acumulado. Se
comprueba:
- el cálculo de movimientos, saldo acumulado, filtros por año y texto y
  paginación;
- el alcance por perfil: la Secretaria ve todos los proyectos, el Jefe de
  Equipo los de su grupo y el Administrativo ninguno (no ve datos económicos);
- la página y la exportación a CSV.
"""
from datetime import date

from odoo.tests import HttpCase, TransactionCase, tagged

from .test_secretary_access import SecretaryAccessCommon


class ProjectMovementsCommon(SecretaryAccessCommon):

    @classmethod
    def _create_movements_data(cls):
        cls._create_secretary_data()
        # El Jefe de Equipo entra al portal como usuario de portal.
        cls.boss.group_ids = [(4, cls.env.ref('base.group_portal').id)]
        cls.expense_account = cls.env['account.account'].create({
            'name': 'Gasto Movimientos', 'code': '629901', 'account_type': 'expense',
        })
        cls.supplier = cls.env['res.partner'].create({'name': 'Proveedor Movimientos'})
        Line = cls.env['account.analytic.line']
        column = cls.project.plan_id._column_name()
        cls.line_2025 = Line.create({
            'name': 'Ingreso inicial', column: cls.project.id,
            'amount': 1000.0, 'date': date(2025, 3, 1),
        })
        cls.line_2026_a = Line.create({
            'name': 'Compra material', column: cls.project.id,
            'amount': -300.0, 'date': date(2026, 2, 10),
            'general_account_id': cls.expense_account.id,
            'partner_id': cls.supplier.id,
        })
        cls.line_2026_b = Line.create({
            'name': 'Viaje', column: cls.project.id,
            'amount': -50.0, 'date': date(2026, 5, 20),
        })
        cls.other_line = Line.create({
            'name': 'Otro proyecto', column: cls.other_project.id,
            'amount': 75.0, 'date': date(2026, 1, 1),
        })


@tagged('post_install', '-at_install')
class TestProjectMovementValues(ProjectMovementsCommon, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_movements_data()

    def _lines(self, values):
        return [movement['line'] for movement in values['movements']]

    def test_movements_newest_first_with_running_balance(self):
        values = self.project._portal_movement_values()
        self.assertEqual(
            self._lines(values), [self.line_2026_b, self.line_2026_a, self.line_2025])
        self.assertEqual(
            [movement['balance'] for movement in values['movements']], [650.0, 700.0, 1000.0])
        self.assertEqual(values['total'], 650.0)
        self.assertEqual(values['total'], self.project.balance)

    def test_running_balance_respects_page_offset(self):
        values = self.project._portal_movement_values(offset=1, limit=1)
        self.assertEqual(self._lines(values), [self.line_2026_a])
        self.assertEqual(values['movements'][0]['balance'], 700.0)

    def test_year_filter(self):
        values = self.project._portal_movement_values(year=2026)
        self.assertEqual(self._lines(values), [self.line_2026_b, self.line_2026_a])
        self.assertEqual(values['total'], -350.0)

    def test_search_by_concept_account_and_partner(self):
        for needle in ('material', '629901', 'Proveedor Movimientos'):
            values = self.project._portal_movement_values(search=needle)
            self.assertEqual(self._lines(values), [self.line_2026_a], needle)

    def test_empty_project(self):
        empty = self.env['account.analytic.account'].create({
            'name': 'Proyecto vacío', 'plan_id': self.project.plan_id.id,
        })
        values = empty._portal_movement_values()
        self.assertEqual(values, {'movements': [], 'total': 0.0})
        self.assertEqual(empty._portal_movement_years(), [])

    def test_years_most_recent_first(self):
        self.assertEqual(self.project._portal_movement_years(), [2026, 2025])


@tagged('post_install', '-at_install')
class TestProjectMovementsPortal(ProjectMovementsCommon, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_movements_data()

    def _open(self, user, url):
        self.authenticate(user.login, self.password)
        return self.url_open(url)

    def _movements_url(self, project):
        return f'/my/analytic_projects/{project.id}/movements'

    def test_secretary_sees_every_project(self):
        for project, concept in ((self.project, 'Compra material'), (self.other_project, 'Otro proyecto')):
            response = self._open(self.secretary, self._movements_url(project))
            self.assertEqual(response.status_code, 200)
            self.assertIn(concept, response.text)

    def test_boss_sees_only_own_team_projects(self):
        response = self._open(self.boss, self._movements_url(self.project))
        self.assertEqual(response.status_code, 200)
        self.assertIn('Compra material', response.text)
        response = self._open(self.boss, self._movements_url(self.other_project))
        self.assertNotIn('Otro proyecto', response.text)
        self.assertTrue(response.url.endswith('/my'))

    def test_administrative_has_no_access(self):
        response = self._open(self.administrative, self._movements_url(self.project))
        self.assertNotIn('Compra material', response.text)
        self.assertTrue(response.url.endswith('/my'))
        detail = self._open(self.administrative, f'/my/analytic_projects/{self.project.id}')
        self.assertNotIn('Ver Movimientos', detail.text)

    def test_project_detail_links_movements(self):
        response = self._open(self.boss, f'/my/analytic_projects/{self.project.id}')
        self.assertIn(self._movements_url(self.project), response.text)

    def test_year_and_search_filters(self):
        response = self._open(self.secretary, self._movements_url(self.project) + '?year=2025')
        self.assertIn('Ingreso inicial', response.text)
        self.assertNotIn('Compra material', response.text)
        response = self._open(self.secretary, self._movements_url(self.project) + '?search=viaje')
        self.assertIn('Viaje', response.text)
        self.assertNotIn('Compra material', response.text)
        # Un año que no es un número se ignora en lugar de romper la página.
        response = self._open(self.secretary, self._movements_url(self.project) + '?year=abc')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Ingreso inicial', response.text)

    def test_export_csv(self):
        response = self._open(self.boss, self._movements_url(self.project) + '/export?year=2026')
        self.assertEqual(response.status_code, 200)
        self.assertIn('movimientos_proyecto_%s_2026.csv' % self.project.id,
                      response.headers['Content-Disposition'])
        rows = response.content.decode('utf-8-sig').splitlines()
        self.assertEqual(rows[0], 'Fecha;Asiento;Cuenta;Concepto;Empresa;Importe;Saldo')
        self.assertEqual(len(rows), 3)
        self.assertIn('10/02/2026', rows[2])
        self.assertIn('Proveedor Movimientos', rows[2])
        self.assertTrue(rows[2].endswith(';-300,00;-300,00'))

    def test_export_denied_to_other_team(self):
        response = self._open(self.boss, self._movements_url(self.other_project) + '/export')
        self.assertNotIn('Otro proyecto', response.text)
