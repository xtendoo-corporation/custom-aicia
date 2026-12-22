# -*- coding: utf-8 -*-
"""Seguimiento de proformas pagadas sin factura definitiva.

- Contabilidad marca la proforma como pagada y aparece en el informe con su
  responsable, equipo y proyecto y los días que lleva sin factura.
- Al publicarse la factura de proveedor del pedido deja de estar pendiente.
- Como medida disuasoria, Contabilidad carga el importe como anticipo (460)
  al Jefe de Equipo: Debe 460 (Jefe de Equipo) / Haber proveedor.
"""
from datetime import timedelta

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, tagged

from .test_expense_proforma import ProformaCommon


@tagged('post_install', '-at_install')
class TestExpenseProformaFollowup(ProformaCommon, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._create_proforma_data()
        cls.accountant = cls._internal_user('proforma_accountant_test', 'account.group_account_manager')
        cls.boss = cls.env['res.users'].create({
            'name': 'Jefe Proforma', 'login': 'proforma_boss_test', 'email': 'proforma_boss_test@example.com',
            'group_ids': [(6, 0, [cls.env.ref('portal_requests.group_equip_boss').id,
                                  cls.env.ref('base.group_portal').id])],
        })
        cls.boss_employee = cls.env['hr.employee'].create({'name': 'Jefe Proforma', 'user_id': cls.boss.id})
        cls.team = cls.env['portal.work.group'].create({
            'name': 'Equipo Proforma', 'code': 'PROF',
            'user_ids': [(6, 0, [cls.boss.id])], 'equip_boss': cls.boss.id,
        })
        cls.project.work_group_id = cls.team
        cls.advance_account = cls.env['account.account'].create({
            'name': 'Anticipos proformas', 'code': '460999', 'account_type': 'asset_current',
        })
        cls.env.company.proforma_advance_account_id = cls.advance_account

    def _paid_proforma(self):
        request = self._proforma()
        self._approve_to_the_end(request)
        request.with_user(self.accountant).action_mark_proforma_paid()
        return request

    def _pending_report(self):
        """Dominio del informe con el filtro por defecto "Pagadas sin factura"."""
        return self.env['portal.hr.expensive.request'].search([
            ('type', '=', 'proforma'), ('status', '=', 'approve'),
            ('is_paid', '=', True), ('proforma_invoiced', '=', False),
        ])

    def _post_bill(self, order):
        order.action_create_invoice()
        bill = order.invoice_ids
        bill.invoice_date = fields.Date.today()
        bill.action_post()
        return bill

    def test_paid_proforma_appears_in_report(self):
        request = self._paid_proforma()
        self.assertTrue(request.is_paid)
        self.assertEqual(request.paid_by_id, self.accountant)
        self.assertIn(request, self._pending_report())
        self.assertEqual(request.equip_boss, self.boss)
        self.assertEqual(request.work_group_id, self.team)
        self.assertEqual(request.proforma_order_amount, request.purchase_order_id.amount_total)

    def test_days_pending_since_payment(self):
        request = self._paid_proforma()
        request.paid_date = fields.Date.today() - timedelta(days=45)
        self.assertEqual(request.proforma_days_pending, 45)

    def test_definitive_invoice_clears_pending(self):
        request = self._paid_proforma()
        self._post_bill(request.purchase_order_id)
        self.assertTrue(request.proforma_invoiced)
        self.assertEqual(request.proforma_days_pending, 0)
        self.assertNotIn(request, self._pending_report())
        with self.assertRaises(UserError):
            request.with_user(self.accountant).action_charge_proforma_advance()

    def test_charge_advance_to_team_boss(self):
        request = self._paid_proforma()
        order = request.purchase_order_id
        request.with_user(self.accountant).action_charge_proforma_advance()
        move = request.proforma_advance_move_id
        self.assertEqual(move.state, 'posted')
        debit = move.line_ids.filtered(lambda line: line.debit)
        credit = move.line_ids.filtered(lambda line: line.credit)
        self.assertEqual(debit.account_id, self.advance_account)
        self.assertEqual(debit.partner_id, self.boss_employee.work_contact_id)
        self.assertEqual(debit.debit, order.amount_total)
        self.assertEqual(credit.account_id, order.partner_id.property_account_payable_id)
        self.assertEqual(credit.partner_id, order.partner_id)
        with self.assertRaises(UserError):
            request.with_user(self.accountant).action_charge_proforma_advance()

    def test_advance_requires_configured_account(self):
        request = self._paid_proforma()
        self.env.company.proforma_advance_account_id = False
        with self.assertRaises(UserError):
            request.with_user(self.accountant).action_charge_proforma_advance()

    def test_advance_requires_team_boss(self):
        request = self._paid_proforma()
        self.project.work_group_id = False
        with self.assertRaises(UserError):
            request.with_user(self.accountant).action_charge_proforma_advance()

    def test_only_accounting_marks_paid_or_charges(self):
        request = self._proforma()
        self._approve_to_the_end(request)
        with self.assertRaises(AccessError):
            request.with_user(self.director).action_mark_proforma_paid()
        request.with_user(self.accountant).action_mark_proforma_paid()
        with self.assertRaises(AccessError):
            request.with_user(self.director).action_charge_proforma_advance()
        with self.assertRaises(UserError):
            request.with_user(self.accountant).action_mark_proforma_paid()

    def test_unapproved_or_unpaid_proforma_is_rejected(self):
        request = self._proforma()
        with self.assertRaises(UserError):
            request.with_user(self.accountant).action_mark_proforma_paid()
        with self.assertRaises(UserError):
            request.with_user(self.accountant).action_charge_proforma_advance()

    def test_boss_without_employee_uses_user_partner(self):
        self.boss_employee.user_id = False
        request = self._paid_proforma()
        self.assertEqual(request._proforma_boss_partner(), self.boss.partner_id)
