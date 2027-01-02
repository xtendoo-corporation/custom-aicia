"""«A favor de» en las solicitudes de gasto.

El gasto se puede repercutir a un empleado del grupo de trabajo del proyecto:
al contabilizar la factura, la deuda pasa sola del proveedor a ese empleado en
la cuenta 465 y se le liquida con el pago (y la remesa) habitual.
"""
import re

from odoo import Command
from odoo.exceptions import UserError, ValidationError
from odoo.http import Request
from odoo.tests import Form, HttpCase, TransactionCase, tagged
from odoo.tools.safe_eval import safe_eval

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from .common import ensure_employee_debt_account
from .test_expense_request_routing_and_approve import ExpenseRoutingSetupMixin

PDF = b'%PDF-1.4 test'


def create_employee(env, user, iban=None):
    employee = env['hr.employee'].sudo().create({
        'name': user.name, 'user_id': user.id, 'company_id': env.company.id,
    })
    if iban:
        bank = env['res.partner.bank'].sudo().create({
            'acc_number': iban, 'partner_id': employee.work_contact_id.id,
        })
        employee.bank_account_ids = [Command.set(bank.ids)]
    return employee


@tagged('post_install', '-at_install')
class TestExpenseBeneficiaryAccounting(AccountTestInvoicingCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.debt_account = ensure_employee_debt_account(cls.env)
        cls.requester = cls._create_user('beneficiary_requester')
        cls.colleague = cls._create_user('beneficiary_colleague')
        cls.outsider = cls._create_user('beneficiary_outsider')
        cls.responsible = cls._create_user(
            'beneficiary_responsible', 'portal_requests.group_personnel_purchase_responsible')
        cls.requester_employee = create_employee(cls.env, cls.requester, 'ES9121000418450200051332')
        cls.employee = create_employee(cls.env, cls.colleague, 'ES7921000813610123456789')
        cls.outsider_employee = create_employee(cls.env, cls.outsider)
        cls.team = cls.env['portal.work.group'].create({
            'name': 'Equipo A favor de', 'code': 'AFAVOR',
            'user_ids': [Command.set((cls.requester | cls.colleague).ids)],
        })
        plan = cls.env['account.analytic.plan'].create({'name': 'Plan A favor de'})
        cls.project = cls.env['account.analytic.account'].create({
            'name': 'Proyecto A favor de', 'plan_id': plan.id, 'work_group_id': cls.team.id,
        })

    @classmethod
    def _create_user(cls, login, group='base.group_user'):
        return cls.env['res.users'].create({
            'name': login, 'login': login, 'email': f'{login}@example.com',
            'company_id': cls.env.company.id, 'company_ids': [Command.set(cls.env.company.ids)],
            'group_ids': [Command.set([
                cls.env.ref('base.group_user').id, cls.env.ref(group).id])],
        })

    def _create_request(self, expense_type='bienes_servicios', employee=None, **values):
        return self.env['portal.hr.expensive.request'].create({
            'user_id': self.requester.id, 'type': expense_type, 'project': self.project.id,
            'status': 'approved_purchase_responsible',
            'beneficiary_employee_id': employee.id if employee else False,
            **values,
        })

    def _post_invoice(self, invoice, amount=100.0):
        invoice.write({
            'partner_id': self.partner_a.id,
            'invoice_date': '2026-11-02',
            'invoice_line_ids': [Command.create({
                'name': 'Material', 'quantity': 1, 'price_unit': amount,
                'tax_ids': [Command.clear()],
            })],
        })
        invoice.action_post()

    def _pay(self, request):
        action = request.action_register_employee_payment()
        return self.env['account.payment.register'].with_context(**action['context']).create({
            'journal_id': self.company_data['default_journal_bank'].id,
        })._create_payments()

    def _approve(self, request):
        request.with_user(self.responsible).sudo().action_approve()

    def test_purchase_debt_moves_to_beneficiary_and_is_paid(self):
        for expense_type in ('bienes_servicios', 'material_inventariable'):
            with self.subTest(expense_type=expense_type):
                request = self._create_request(expense_type, self.employee)
                self._approve(request)
                invoice = request.invoice_created
                self.assertEqual(invoice.paid_by_employee_id, self.employee)
                self.assertFalse(invoice.employee_transfer_move_id)

                self._post_invoice(invoice)
                self.assertFalse(invoice.amount_residual)
                line = request._employee_payable_lines()
                self.assertEqual(line.account_id, self.debt_account)
                self.assertEqual(line.partner_id, self.employee.work_contact_id)
                self.assertEqual(line.balance, -100.0)
                self.assertEqual(request.liquidation_pending_amount, 100.0)
                # Saldada con el proveedor, pero todavía no pagada al empleado.
                self.assertEqual(request.request_pending_amount, 100.0)
                self.assertFalse(request.is_reimbursed)

                payment = self._pay(request)
                self.assertEqual(payment.partner_id, self.employee.work_contact_id)
                self.assertEqual(payment.destination_account_id, self.debt_account)
                self.assertEqual(payment.partner_bank_id, self.employee.primary_bank_account_id)
                self.assertTrue(line.reconciled)
                self.assertTrue(request.is_reimbursed)
                self.assertEqual(request.request_pending_amount, 0.0)
                self.assertEqual(request.request_paid_amount, 100.0)

    def test_transferred_debt_has_maturity_and_can_be_settled(self):
        request = self._create_request(employee=self.employee)
        self._approve(request)
        invoice = request.invoice_created
        self._post_invoice(invoice)

        line = request._employee_payable_lines()
        self.assertEqual(line.move_id, invoice.employee_transfer_move_id)
        self.assertTrue(line.date_maturity)
        self.assertEqual(line.date_maturity, line.move_id.date)
        action = self.env.ref('account.action_amounts_to_settle').sudo()
        self.assertEqual(line.filtered_domain(safe_eval(action.domain)), line)

    def test_purchase_without_beneficiary_is_owed_to_supplier(self):
        request = self._create_request()
        self._approve(request)
        self._post_invoice(request.invoice_created)
        self.assertFalse(request.invoice_created.employee_transfer_move_id)
        self.assertEqual(request.invoice_created.amount_residual, 100.0)
        self.assertEqual(request.liquidation_pending_amount, 0.0)
        self.assertFalse(request.is_reimbursed)

    def test_liquidation_goes_to_beneficiary_instead_of_requester(self):
        request = self._create_request(
            'liquidacion_gastos', self.employee, liquidation_amount=50.0)
        self._approve(request)
        self.assertEqual(request.expense_id.employee_id, self.employee)

    def test_liquidation_without_beneficiary_goes_to_requester(self):
        request = self._create_request('liquidacion_gastos', liquidation_amount=50.0)
        self._approve(request)
        self.assertEqual(request.expense_id.employee_id, self.requester_employee)

    def _post_expense(self, expense):
        expense.action_submit()
        expense.action_approve()
        action = expense.action_post()
        self.env[action['res_model']].sudo().with_context(**action['context']).create(
            {}).action_post_entry()
        return expense.account_move_id.line_ids.filtered(
            lambda line: line.display_type == 'payment_term')

    def test_only_portal_tickets_use_the_debt_account(self):
        expense = self.env['hr.expense'].sudo().create({
            'name': 'Gasto ajeno al portal', 'employee_id': self.employee.id,
            'product_id': self.env.ref('hr_expense.product_product_no_cost').id,
            'payment_mode': 'own_account', 'price_unit': 10.0, 'total_amount_currency': 10.0,
        })
        self.assertNotEqual(self._post_expense(expense).account_id, self.debt_account)

        request = self._create_request(
            'liquidacion_gastos', self.employee, liquidation_amount=50.0)
        self._approve(request)
        line = self._post_expense(request.expense_id.sudo())
        self.assertEqual(line.account_id, self.debt_account)
        self.assertEqual(line.partner_id, self.employee.work_contact_id)
        self.assertEqual(self._pay(request).amount, 50.0)
        self.assertTrue(request.is_reimbursed)

    def test_beneficiary_without_bank_account_blocks_approval(self):
        self.employee.sudo().bank_account_ids.unlink()
        for expense_type in ('bienes_servicios', 'liquidacion_gastos'):
            with self.subTest(expense_type=expense_type), self.assertRaises(UserError):
                self._approve(self._create_request(expense_type, self.employee))

    def test_contact_bank_account_is_used_when_file_has_none(self):
        employee = self.employee.sudo()
        bank = employee.bank_account_ids
        employee.bank_account_ids = [Command.clear()]
        self.env['res.partner.bank'].create({
            'acc_number': 'ES9121000418450200051332', 'sequence': 1,
            'partner_id': employee.work_contact_id.id,
        })
        bank.write({'sequence': 20, 'allow_out_payment': True})
        self.assertFalse(employee.primary_bank_account_id)

        request = self._create_request(employee=self.employee)
        self._approve(request)
        self._post_invoice(request.invoice_created)
        payment = self._pay(request)

        # De las dos cuentas del contacto, la que está marcada como de confianza.
        self.assertEqual(payment.partner_bank_id, bank)
        self.assertTrue(request.is_reimbursed)

    def test_employee_file_account_prevails_over_contact(self):
        employee = self.employee.sudo()
        self.env['res.partner.bank'].create({
            'acc_number': 'ES9121000418450200051332', 'sequence': 1,
            'partner_id': employee.work_contact_id.id, 'allow_out_payment': True,
        })
        self.assertEqual(
            employee._reimbursement_bank_account(self.env.company),
            employee.bank_account_ids)

    def test_contact_account_of_other_company_or_archived_is_ignored(self):
        employee = self.employee.sudo()
        bank = employee.bank_account_ids
        employee.bank_account_ids = [Command.clear()]
        bank.company_id = self.env['res.company'].create({'name': 'Otra A favor de'})
        self.assertFalse(employee._reimbursement_bank_account(self.env.company))
        bank.write({'company_id': False, 'active': False})
        self.assertFalse(employee._reimbursement_bank_account(self.env.company))

    def test_missing_debt_account_is_reported(self):
        company = self.env['res.company'].create({'name': 'Compañía sin 465'})
        with self.assertRaisesRegex(UserError, '465'):
            company._employee_debt_account()

    def test_only_account_465000_is_used(self):
        # Una 465 anterior en el orden del plan contable no la sustituye.
        self.env['account.account'].create({
            'name': 'Otra 465', 'code': '4650', 'account_type': 'liability_payable'})
        self.assertEqual(self.env.company._employee_debt_account(), self.debt_account)
        self.debt_account.code = '465999'
        with self.assertRaisesRegex(UserError, '465000'):
            self.env.company._employee_debt_account()

    def test_beneficiary_must_belong_to_the_work_group(self):
        with self.assertRaises(ValidationError):
            self._create_request(employee=self.outsider_employee)

    def test_beneficiary_only_in_liquidations_and_purchases(self):
        with self.assertRaises(ValidationError):
            self._create_request('gratificacion', self.employee)

    def test_responsible_without_hr_access_can_change_beneficiary(self):
        request = self._create_request(employee=self.employee)
        self.assertEqual(
            request.allowed_beneficiary_ids, self.employee | self.requester_employee)
        with Form(request.with_user(self.responsible)) as form:
            form.beneficiary_employee_id = self.requester_employee.with_user(self.responsible)
        self.assertEqual(request.beneficiary_employee_id, self.requester_employee)


@tagged('post_install', '-at_install')
class TestExpenseBeneficiaryOptions(TransactionCase, ExpenseRoutingSetupMixin):

    def test_employee_with_several_files_appears_once(self):
        self._setup_expense_routing_team()
        other_company = self.env['res.company'].create({'name': 'Otra compañía A favor de'})
        self.team_member.company_ids = [Command.link(other_company.id)]
        self.env['hr.employee'].create({
            'name': 'Ficha antigua', 'user_id': self.team_member.id, 'company_id': other_company.id})
        employee = create_employee(self.env, self.team_member)
        options = self.env['portal.hr.expensive.request']._beneficiary_options(
            self.analytic, self.team_member)
        self.assertEqual(options, [{
            'id': employee.id, 'name': employee.name,
            'work_groups': str(self.team.id), 'is_requester': True}])


@tagged('post_install', '-at_install')
class TestExpenseBeneficiaryPortal(HttpCase, ExpenseRoutingSetupMixin):

    def setUp(self):
        super().setUp()
        password = 'expense_beneficiary_portal_test'
        self._setup_expense_routing_team(team_member_vals={'password': password})
        self.analytic.responsible_id = self.team_member
        self.requester_employee = create_employee(self.env, self.team_member)
        self.employee = create_employee(self.env, self.administrative)
        outsider = self.env['res.users'].create({
            'name': 'Ajeno al grupo', 'login': 'beneficiary_portal_outsider'})
        self.outsider_employee = create_employee(self.env, outsider)
        self.authenticate(self.team_member.login, password)

    def _submit(self, expense_type, beneficiary):
        response = self.url_open(
            '/portal/hr_expensive_request/submit',
            data={
                'csrf_token': Request.csrf_token(self),
                'expensive_type': expense_type,
                'user_id': str(self.team_member.id),
                'company_id': str(self.analytic.id),
                'liquidation_amount': '80',
                'gratification_amount': '80',
                'gratification_beneficiary': 'Luis Gómez',
                'beneficiary_employee_id': beneficiary,
            },
            files=[(name, ('gasto.pdf', PDF, 'application/pdf')) for name in ('file', 'invoice_files')],
            allow_redirects=False)
        self.assertEqual(response.status_code, 303)
        request = self.env['portal.hr.expensive.request'].sudo().search(
            [('user_id', '=', self.team_member.id)], order='id desc', limit=1)
        return response, request

    def test_form_offers_only_work_group_employees(self):
        text = self.url_open('/portal/hr_expensive_request').text
        select = re.search(
            r'<select id="beneficiary_employee_id".*?</select>', text, re.DOTALL).group()
        self.assertIn(self.employee.name, select)
        self.assertIn(self.requester_employee.name, select)
        self.assertNotIn(self.outsider_employee.name, select)
        self.assertIn(f'data-work-group="{self.team.id}"', text)

    def test_selected_employee_is_stored_shown_and_notified(self):
        for expense_type in ('bienes_servicios', 'liquidacion_gastos'):
            with self.subTest(expense_type=expense_type):
                _response, request = self._submit(expense_type, str(self.employee.id))
                self.assertEqual(request.beneficiary_employee_id, self.employee)
                self.assertIn(self.employee.name, request._beneficiary_html())
                detail = self.url_open(f'/my/expenses/{request.id}').text
                self.assertIn('A favor de', detail)
                self.assertIn(self.employee.name, detail)

    def test_empty_selection_defaults_by_type(self):
        self.assertEqual(
            self._submit('liquidacion_gastos', '')[1].beneficiary_employee_id,
            self.requester_employee)
        self.assertFalse(self._submit('bienes_servicios', '')[1].beneficiary_employee_id)

    def test_gratification_ignores_beneficiary_employee(self):
        _response, request = self._submit('gratificacion', str(self.employee.id))
        self.assertEqual(request.type, 'gratificacion')
        self.assertFalse(request.beneficiary_employee_id)

    def test_employee_outside_the_group_is_rejected(self):
        for value in (str(self.outsider_employee.id), 'abc'):
            with self.subTest(value=value):
                response, request = self._submit('bienes_servicios', value)
                self.assertIn('error=beneficiary', response.headers['Location'])
                self.assertFalse(request)
