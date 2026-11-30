# -*- coding: utf-8 -*-
"""Beneficiario de la gratificación visible para quien aprueba la solicitud.

El beneficiario se guarda en la solicitud y debe aparecer en el detalle del
portal y en los correos de aprobación, para que el aprobador sepa a quién se
le pide la gratificación. Solo aplica al tipo 'gratificacion'.
"""
from odoo.tests import HttpCase, TransactionCase, tagged

from .test_expense_request_routing_and_approve import ExpenseRoutingSetupMixin

BENEFICIARY = 'Ana Pérez'


class TestGratificationBeneficiaryHtml(TransactionCase, ExpenseRoutingSetupMixin):

    def setUp(self):
        super().setUp()
        self._setup_expense_routing_team()

    def _create_expense(self, expense_type, beneficiary=False):
        return self.env['portal.hr.expensive.request'].create({
            'user_id': self.team_member.id,
            'type': expense_type,
            'project': self.analytic.id,
            'status': 'approved_by_boss_group',
            'gratification_beneficiary': beneficiary,
        })

    def test_empty_for_other_expense_types(self):
        expense = self._create_expense('bienes_servicios', beneficiary=BENEFICIARY)
        self.assertEqual(expense._gratification_beneficiary_html(), '')

    def test_renders_beneficiary_for_gratification(self):
        expense = self._create_expense('gratificacion', beneficiary=BENEFICIARY)
        html_line = expense._gratification_beneficiary_html()
        self.assertIn('Beneficiario de la gratificación:', html_line)
        self.assertIn(BENEFICIARY, html_line)

    def test_escapes_beneficiary_text(self):
        expense = self._create_expense('gratificacion', beneficiary='<b>Ana</b> & Co')
        html_line = expense._gratification_beneficiary_html()
        self.assertNotIn('<b>Ana</b>', html_line)
        self.assertIn('&lt;b&gt;Ana&lt;/b&gt; &amp; Co', html_line)

    def test_empty_beneficiary_renders_empty_value(self):
        expense = self._create_expense('gratificacion')
        self.assertIn('<strong>Beneficiario de la gratificación:</strong> </p>',
                      expense._gratification_beneficiary_html())


@tagged('post_install', '-at_install')
class TestGratificationBeneficiaryApprovalMail(TransactionCase, ExpenseRoutingSetupMixin):

    def setUp(self):
        super().setUp()
        self._setup_expense_routing_team()
        self.responsible = self.env['res.users'].create({
            'name': 'Responsable Clientes Becarios Beneficiario',
            'login': 'gratification_beneficiary_responsible',
            'email': 'gratification_beneficiary_responsible@example.com',
            'group_ids': [(6, 0, [
                self.env.ref('base.group_user').id,
                self.env.ref('portal_requests.group_intern_partner_responsible').id,
            ])],
        })

    def _mails_with_beneficiary(self):
        return self.env['mail.mail'].sudo().search([('body_html', 'ilike', BENEFICIARY)])

    def test_boss_approval_mail_names_the_beneficiary(self):
        expense = self.env['portal.hr.expensive.request'].create({
            'user_id': self.team_member.id,
            'type': 'gratificacion',
            'project': self.analytic.id,
            'status': 'approved_by_boss_group',
            'gratification_beneficiary': BENEFICIARY,
            'gratification_amount': 300.0,
        })
        expense.with_user(self.boss).action_approve()
        mails = self._mails_with_beneficiary()
        self.assertTrue(mails)
        self.assertIn(
            f'<strong>Beneficiario de la gratificación:</strong> {BENEFICIARY}',
            mails[0].body_html,
        )

    def test_other_expense_types_mail_has_no_beneficiary_line(self):
        expense = self.env['portal.hr.expensive.request'].create({
            'user_id': self.team_member.id,
            'type': 'bienes_servicios',
            'project': self.analytic.id,
            'status': 'approved_by_boss_group',
            'gratification_beneficiary': BENEFICIARY,
        })
        expense.with_user(self.boss).action_approve()
        self.assertFalse(self._mails_with_beneficiary())


@tagged('post_install', '-at_install')
class TestGratificationBeneficiaryPortalDetail(HttpCase, ExpenseRoutingSetupMixin):

    def setUp(self):
        super().setUp()
        self.password = 'gratification_beneficiary_detail_test'
        self._setup_expense_routing_team(
            boss_vals={'password': self.password},
        )
        self.expense = self.env['portal.hr.expensive.request'].create({
            'user_id': self.boss.id,
            'type': 'gratificacion',
            'project': self.analytic.id,
            'status': 'approved_by_boss_group',
            'gratification_beneficiary': BENEFICIARY,
        })

    def test_approver_sees_beneficiary_in_portal_detail(self):
        self.authenticate(self.boss.login, self.password)
        response = self.url_open(f'/my/expenses/{self.expense.id}')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Beneficiario de la gratificación:', response.text)
        self.assertIn(BENEFICIARY, response.text)

    def test_portal_detail_hides_beneficiary_for_other_types(self):
        self.expense.type = 'bienes_servicios'
        self.authenticate(self.boss.login, self.password)
        response = self.url_open(f'/my/expenses/{self.expense.id}')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Beneficiario de la gratificación:', response.text)
