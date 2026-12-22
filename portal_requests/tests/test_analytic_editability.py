from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests import Form, TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestAnalyticEditability(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.plan = cls.env["account.analytic.plan"].create({"name": "Editability plan"})
        cls.accounts = cls.env["account.analytic.account"]
        cls.clients = cls._make_user(
            "clients",
            "portal_requests.group_intern_partner_responsible",
        )
        cls.personnel = cls._make_user(
            "personnel",
            "portal_requests.group_personnel_purchase_responsible",
        )
        cls.admin = cls._make_user("admin", "base.group_system")
        cls.internal = cls._make_user("internal", "base.group_user")
        cls.administrative = cls.env["res.users"].create(
            {
                "name": "Read-only portal administrative",
                "login": "editability_portal",
                "group_ids": [
                    Command.set(cls.env.ref("portal_requests.group_administrative").ids)
                ],
            }
        )

    @classmethod
    def _make_user(cls, suffix, role):
        groups = [
            cls.env.ref("base.group_user").id,
            cls.env.ref("analytic.group_analytic_accounting").id,
            cls.env.ref(role).id,
        ]
        if suffix in ("clients", "personnel", "admin"):
            groups.append(cls.env.ref("account.group_account_user").id)
        return cls.env["res.users"].create(
            {
                "name": f"Analytic editability {suffix}",
                "login": f"analytic_editability_{suffix}",
                "group_ids": [Command.set(groups)],
            }
        )

    def _create_through_form(self, user):
        self.assertFalse(user._is_superuser())
        self.assertFalse(user.has_group("portal_requests.group_director_manager"))
        with Form(self.accounts.with_user(user)) as form:
            form.name = f"Created by {user.login}"
            form.plan_id = self.plan.with_user(user)
        account = form.record
        self.assertTrue(account.id)
        self.assertFalse(account.responsible_id)
        self.assertTrue(account.user_can_edit)
        account.name = "Updated through normal user access"
        self.assertEqual(account.name, "Updated through normal user access")

    def test_clients_accountant_can_create_without_director_or_admin(self):
        self.assertFalse(self.clients.has_group("base.group_system"))
        self._create_through_form(self.clients)

    def test_personnel_accountant_can_create_without_director_or_admin(self):
        self.assertFalse(self.personnel.has_group("base.group_system"))
        self._create_through_form(self.personnel)

    def test_settings_admin_can_create_without_director(self):
        self._create_through_form(self.admin)

    def test_user_context_does_not_share_editability(self):
        account = self.accounts.create({"name": "Unassigned", "plan_id": self.plan.id})
        self.assertTrue(account.with_user(self.clients).user_can_edit)
        self.assertFalse(account.with_user(self.internal).sudo().user_can_edit)
        self.assertTrue(account.with_user(self.clients).user_can_edit)

    def test_internal_user_keeps_existing_scope(self):
        account = self.accounts.create({"name": "Other owner", "plan_id": self.plan.id})
        with self.assertRaises(AccessError):
            account.with_user(self.internal).read(["name"])
        account.responsible_id = self.internal
        self.assertTrue(account.with_user(self.internal).user_can_edit)
        self.assertFalse(self.accounts.with_user(self.internal).new({}).user_can_edit)

    def test_portal_administrative_cannot_edit_new_project(self):
        account = self.accounts.with_user(self.administrative).new({})
        self.assertFalse(account.user_can_edit)
