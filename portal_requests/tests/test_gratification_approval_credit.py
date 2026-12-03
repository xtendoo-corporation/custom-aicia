"""Importe y saldo del proyecto en la aprobación de una gratificación.

Quien aprueba una gratificación (Responsable de Clientes y Becarios, o Jefe de
Equipo) debe ver el importe y el saldo del proyecto. El Administrativo sigue
sin acceso a los datos económicos del proyecto.
"""

from odoo import SUPERUSER_ID
from odoo.exceptions import UserError
from odoo.http import Request
from odoo.tests import HttpCase, TransactionCase, tagged

from .test_expense_request_routing_and_approve import ExpenseRoutingSetupMixin

PASSWORD = "gratification_credit_test"
AMOUNT_LABEL = "Importe de la gratificación:"
CREDIT_LABEL = "Saldo del proyecto:"


class TestShowProjectCreditForGratificationApprover(
    TransactionCase, ExpenseRoutingSetupMixin
):
    def setUp(self):
        super().setUp()
        self._setup_expense_routing_team()
        self.intern_responsible = self.env["res.users"].create(
            {
                "name": "Responsable Clientes Becarios Saldo",
                "login": "gratification_credit_intern_responsible",
                "email": "gratification_credit_intern_responsible@example.com",
                "group_ids": [
                    (
                        6,
                        0,
                        [
                            self.env.ref("base.group_user").id,
                            self.env.ref(
                                "portal_requests.group_intern_partner_responsible"
                            ).id,
                        ],
                    )
                ],
            }
        )

    def _create_expense(self, expense_type, hired_by_aicia=False):
        return self.env["portal.hr.expensive.request"].create(
            {
                "user_id": self.team_member.id,
                "type": expense_type,
                "project": self.analytic.id,
                "status": "approved_purchase_responsible",
                "gratification_beneficiary": "Ana Pérez",
                "gratification_amount": 300.0,
                "hired_by_aicia": hired_by_aicia,
            }
        )

    def test_intern_responsible_sees_credit_on_gratification(self):
        expense = self._create_expense("gratificacion")
        self.assertTrue(expense.with_user(self.intern_responsible).show_project_credit)

    def test_intern_responsible_does_not_see_credit_on_other_types(self):
        expense = self._create_expense("bienes_servicios")
        self.assertFalse(expense.with_user(self.intern_responsible).show_project_credit)

    def test_intern_responsible_does_not_see_credit_when_hired_by_aicia(self):
        # Contratado AICIA: la revisa Personal, no Clientes y Becarios.
        expense = self._create_expense("gratificacion", hired_by_aicia=True)
        self.assertFalse(expense.with_user(self.intern_responsible).show_project_credit)

    def test_superuser_approval_finishes_and_exposes_payment(self):
        expense = self._create_expense("gratificacion").with_user(SUPERUSER_ID)
        self.assertTrue(expense.show_approve_button)
        result = expense.action_approve()
        self.assertEqual(expense.status, "approve")
        self.assertEqual(expense.gratification_pending_amount, 300.0)
        self.assertFalse(expense.show_approve_button)
        self.assertFalse(expense.gratification_bill_id)
        self.assertFalse(expense.gratification_move_id)
        self.assertEqual(result["tag"], "display_notification")

    def test_regular_approver_finishes_without_creating_payment(self):
        expense = self._create_expense("gratificacion").with_user(
            self.intern_responsible
        )
        expense.action_approve()
        self.assertEqual(expense.status, "approve")
        self.assertEqual(expense.gratification_pending_amount, 300.0)
        self.assertFalse(expense.is_paid)

    def test_wrong_role_cannot_approve_or_see_approval_button(self):
        expense = self._create_expense("gratificacion").with_user(self.administrative)
        self.assertFalse(expense.show_approve_button)
        with self.assertRaises(UserError):
            expense.action_approve()
        self.assertEqual(expense.status, "approved_purchase_responsible")

    def test_sudo_does_not_grant_portal_users_approval(self):
        expense = (
            self._create_expense("gratificacion").with_user(self.administrative).sudo()
        )
        self.assertFalse(expense.show_approve_button)
        with self.assertRaises(UserError):
            expense.action_approve()

    def test_technical_administrator_can_complete_approval(self):
        admin = self.env["res.users"].create(
            {
                "name": "Approval technical administrator",
                "login": "gratification_technical_admin",
                "group_ids": [(6, 0, [self.env.ref("base.group_system").id])],
            }
        )
        expense = self._create_expense("gratificacion").with_user(admin)
        self.assertTrue(expense.show_approve_button)
        expense.action_approve()
        self.assertEqual(expense.status, "approve")
        self.assertEqual(expense.gratification_pending_amount, 300.0)

    def test_superuser_preserves_director_step_for_large_amounts(self):
        expense = self._create_expense("gratificacion").with_user(SUPERUSER_ID)
        expense.is_more = True
        expense.action_approve()
        self.assertEqual(expense.status, "approved_director")
        expense.action_approve()
        self.assertEqual(expense.status, "approve")


@tagged("post_install", "-at_install")
class TestGratificationApprovalCreditPortal(HttpCase, ExpenseRoutingSetupMixin):
    def setUp(self):
        super().setUp()
        self._setup_expense_routing_team(
            boss_vals={"password": PASSWORD},
            administrative_vals={"password": PASSWORD},
        )
        self.expense = self.env["portal.hr.expensive.request"].create(
            {
                "user_id": self.team_member.id,
                "type": "gratificacion",
                "project": self.analytic.id,
                "status": "approved_purchase_responsible",
                "gratification_beneficiary": "Ana Pérez",
                "gratification_amount": 300.0,
            }
        )

    def _open_detail_as(self, user):
        self.authenticate(user.login, PASSWORD)
        response = self.url_open(f"/my/expenses/{self.expense.id}")
        self.assertEqual(response.status_code, 200)
        return response.text

    def test_boss_sees_amount_and_project_balance(self):
        text = self._open_detail_as(self.boss)
        self.assertIn(AMOUNT_LABEL, text)
        self.assertIn(CREDIT_LABEL, text)

    def test_administrative_sees_amount_but_not_project_balance(self):
        text = self._open_detail_as(self.administrative)
        self.assertIn(AMOUNT_LABEL, text)
        self.assertNotIn(CREDIT_LABEL, text)

    def test_other_types_do_not_show_amount_or_balance(self):
        self.expense.type = "bienes_servicios"
        text = self._open_detail_as(self.boss)
        self.assertNotIn(AMOUNT_LABEL, text)
        self.assertNotIn(CREDIT_LABEL, text)

    def test_portal_sudo_does_not_bypass_second_approver(self):
        self.authenticate(self.administrative.login, PASSWORD)
        response = self.url_open(
            f"/my/expenses/{self.expense.id}/approve",
            data={"csrf_token": Request.csrf_token(self)},
            allow_redirects=False,
        )
        self.assertTrue(response.headers["Location"].endswith("/my"))
        self.expense.invalidate_recordset()
        self.assertEqual(self.expense.status, "approved_purchase_responsible")
