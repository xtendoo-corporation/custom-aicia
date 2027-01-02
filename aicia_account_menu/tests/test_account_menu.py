import importlib.util

from odoo import Command, fields
from odoo.tests import tagged
from odoo.tools import file_path
from odoo.tools.safe_eval import safe_eval

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

MENU_XMLID = "aicia_account_menu.menu_amounts_to_settle"
MIGRATION = "aicia_account_menu/migrations/19.0.1.1.0/pre-migration.py"


@tagged("post_install", "-at_install")
class TestAccountMenu(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.menu = cls.env.ref(MENU_XMLID).sudo()
        cls.parent = cls.env.ref("account.menu_finance_payables")
        cls.action = cls.env.ref("account.action_amounts_to_settle").sudo()
        cls.menu_values = {
            "name": "Importes a liquidar",
            "parent_id": cls.parent.id,
            "action": f"ir.actions.act_window,{cls.action.id}",
            "sequence": 22,
        }
        spec = importlib.util.spec_from_file_location(
            "aicia_account_menu_pre_migration", file_path(MIGRATION)
        )
        cls.migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.migration)

    def _get_menus(self):
        return (
            self.env["ir.ui.menu"]
            .sudo()
            .with_context(**{"ir.ui.menu.full_list": True})
            .search(
                [
                    ("parent_id", "=", self.parent.id),
                    ("action", "=", self.menu_values["action"]),
                ]
            )
        )

    def _get_xmlid_record(self):
        return (
            self.env["ir.model.data"]
            .sudo()
            .search(
                [
                    ("module", "=", "aicia_account_menu"),
                    ("name", "=", "menu_amounts_to_settle"),
                ]
            )
        )

    def _remove_module_menu(self):
        self._get_xmlid_record().unlink()
        self.menu.unlink()

    def _migrate(self):
        self.env.flush_all()
        self.migration.migrate(self.env.cr, "19.0.1.0.0")
        self.env.invalidate_all()
        self.env.registry.clear_cache()

    def _create_settlement_line(self, date_maturity):
        account = self.env["account.account"].search(
            [
                ("code", "=", "465000"),
                ("company_ids", "in", self.env.company.id),
            ],
            limit=1,
        ) or self.env["account.account"].create(
            {
                "name": "Remuneraciones pendientes de pago",
                "code": "465000",
                "account_type": "liability_current",
            }
        )
        account.reconcile = True
        move = self.env["account.move"].create(
            {
                "move_type": "entry",
                "journal_id": self.company_data["default_journal_misc"].id,
                "line_ids": [
                    Command.create(
                        {
                            "account_id": account.id,
                            "partner_id": self.partner_a.id,
                            "credit": 100.0,
                            "date_maturity": date_maturity,
                        }
                    ),
                    Command.create(
                        {
                            "account_id": self.company_data[
                                "default_account_expense"
                            ].id,
                            "debit": 100.0,
                        }
                    ),
                ],
            }
        )
        move.action_post()
        return move.line_ids.filtered(lambda line: line.account_id == account)

    def test_single_menu_with_parent_action_and_groups(self):
        self.assertEqual(self._get_menus(), self.menu)
        self.assertEqual(self.menu.parent_id, self.parent)
        self.assertEqual(self.menu.action, self.action)
        self.assertEqual(self.menu.sequence, 22)
        self.assertLessEqual(
            self.env.ref("account.group_account_readonly")
            | self.env.ref("account.group_account_basic"),
            self.menu.group_ids,
        )

    def test_journal_entries_context_shows_maturity(self):
        action = self.env.ref("account.action_move_journal_line").sudo()
        self.assertEqual(
            safe_eval(action.context),
            {"default_move_type": "entry", "search_default_posted": 1},
        )

    def test_migration_adopts_manual_menu(self):
        self._remove_module_menu()
        manual_menu = self.env["ir.ui.menu"].sudo().create(self.menu_values)

        self._migrate()
        self.assertEqual(self.env.ref(MENU_XMLID), manual_menu)

        # Misma carga que hace Odoo con el <menuitem> tras el pre-migrate.
        self.env["ir.ui.menu"].sudo()._load_records(
            [{"xml_id": MENU_XMLID, "values": self.menu_values}], update=True
        )
        self.assertEqual(self._get_menus(), manual_menu)

    def test_migration_without_manual_menu_does_nothing(self):
        self._remove_module_menu()
        self._migrate()
        self.assertFalse(self._get_xmlid_record())

    def test_migration_keeps_existing_xmlid(self):
        self.env["ir.ui.menu"].sudo().create(self.menu_values)
        self._migrate()
        self.assertEqual(self._get_xmlid_record().res_id, self.menu.id)

    def test_migration_ignores_menu_with_other_xmlid(self):
        self._remove_module_menu()
        menu = self.env["ir.ui.menu"].sudo().create(self.menu_values)
        self.env["ir.model.data"].sudo().create(
            {
                "module": "aicia_test",
                "name": "other_menu",
                "model": "ir.ui.menu",
                "res_id": menu.id,
            }
        )
        self._migrate()
        self.assertFalse(self._get_xmlid_record())

    def test_amounts_to_settle_requires_maturity(self):
        due_line = self._create_settlement_line(fields.Date.today())
        line_without_maturity = self._create_settlement_line(False)
        self.assertFalse(line_without_maturity.date_maturity)

        lines = self.env["account.move.line"].search(
            safe_eval(self.action.domain)
            + [("id", "in", (due_line | line_without_maturity).ids)]
        )
        self.assertEqual(lines, due_line)
