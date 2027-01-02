# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""La analítica de la cabecera solo se copia a las líneas de producto.

Las contrapartidas y los impuestos no deben anular el ingreso o gasto analítico.
"""

from odoo import Command
from odoo.tests import Form, TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestAnalyticPropagation(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Client defaults are not fixtures; each test defines its own rules.
        cls.env["account.analytic.distribution.model"].search(
            [
                ("company_id", "in", [False, cls.env.company.id]),
            ]
        ).unlink()
        cls.partner_a = cls.env["res.partner"].create({"name": "Propagation partner"})
        cls.income = cls.env["account.account"].search(
            [
                ("company_ids", "in", cls.env.company.id),
                ("account_type", "=", "income"),
            ],
            limit=1,
        )
        cls.expense = cls.env["account.account"].search(
            [
                ("company_ids", "in", cls.env.company.id),
                ("account_type", "=", "expense"),
            ],
            limit=1,
        )
        cls.tax_account = cls.env["account.account"].create(
            {
                "name": "Propagation tax",
                "code": "479998991",
                "account_type": "liability_current",
            }
        )
        taxes = []
        for tax_use in ("sale", "purchase"):
            repartition = [
                Command.create({"repartition_type": "base"}),
                Command.create(
                    {"repartition_type": "tax", "account_id": cls.tax_account.id}
                ),
            ]
            taxes.append(
                cls.env["account.tax"].create(
                    {
                        "name": f"Propagation {tax_use}",
                        "amount": 21,
                        "type_tax_use": tax_use,
                        "invoice_repartition_line_ids": repartition,
                        "refund_repartition_line_ids": repartition,
                    }
                )
            )
        cls.tax_sale_a, cls.tax_purchase_a = taxes
        cls.product = cls.env["product.product"].create(
            {
                "name": "Propagation service",
                "type": "service",
                "property_account_income_id": cls.income.id,
                "property_account_expense_id": cls.expense.id,
                "taxes_id": [Command.set(cls.tax_sale_a.ids)],
                "supplier_taxes_id": [Command.set(cls.tax_purchase_a.ids)],
            }
        )
        cls.plan = cls.env["account.analytic.plan"].create({"name": "Plan Propagación"})
        cls.plan2 = cls.env["account.analytic.plan"].create(
            {"name": "Plan Propagación 2"}
        )
        cls.project = cls.env["account.analytic.account"].create(
            {"name": "Proyecto A", "plan_id": cls.plan.id}
        )
        cls.other = cls.env["account.analytic.account"].create(
            {"name": "Proyecto B", "plan_id": cls.plan2.id}
        )

    def _invoice(self, move_type="in_invoice", header=True, price=100.0):
        vals = {
            "move_type": move_type,
            "partner_id": self.partner_a.id,
            "invoice_date": "2026-11-02",
            "invoice_line_ids": [
                Command.create(
                    {
                        "name": "Servicio",
                        "quantity": 1,
                        "price_unit": price,
                        "account_id": (
                            self.expense if move_type == "in_invoice" else self.income
                        ).id,
                        "tax_ids": [
                            Command.set(
                                (
                                    self.tax_purchase_a
                                    if move_type == "in_invoice"
                                    else self.tax_sale_a
                                ).ids
                            )
                        ],
                    }
                )
            ],
        }
        if header:
            vals["analytic_distribution"] = {str(self.project.id): 100.0}
        return self.env["account.move"].create(vals)

    def _by_type(self, move, display_type):
        return move.line_ids.filtered(lambda line: line.display_type == display_type)

    def test_only_product_lines_get_the_header_analytic(self):
        for move_type in ("in_invoice", "out_invoice"):
            move = self._invoice(move_type)
            self.assertEqual(
                self._by_type(move, "product").analytic_distribution,
                {str(self.project.id): 100.0},
            )
            self.assertFalse(
                self._by_type(move, "payment_term").analytic_distribution, move_type
            )
            self.assertFalse(
                self._by_type(move, "tax").analytic_distribution, move_type
            )

    def test_posted_invoice_analytic_lines_only_for_the_expense(self):
        move = self._invoice("in_invoice", price=100.0)
        move.action_post()
        analytic_lines = move.line_ids.analytic_line_ids
        self.assertEqual(len(analytic_lines), 1)
        self.assertEqual(analytic_lines[self.plan._column_name()], self.project)
        self.assertAlmostEqual(analytic_lines.amount, -100.0)

    def test_posted_customer_invoice_keeps_the_income(self):
        move = self._invoice("out_invoice", price=100.0)
        move.action_post()
        self.assertAlmostEqual(
            sum(move.line_ids.analytic_line_ids.mapped("amount")), 100.0
        )

    def test_line_added_later_gets_the_analytic(self):
        move = self._invoice("in_invoice")
        move.write(
            {
                "invoice_line_ids": [
                    Command.create({"name": "Otro", "quantity": 1, "price_unit": 10.0})
                ]
            }
        )
        products = self._by_type(move, "product")
        self.assertEqual(len(products), 2)
        self.assertEqual(
            set(map(str, products.mapped("analytic_distribution"))),
            {str({str(self.project.id): 100.0})},
        )
        self.assertFalse(self._by_type(move, "payment_term").analytic_distribution)

    def test_changing_header_updates_only_product_lines(self):
        move = self._invoice("in_invoice", header=False)
        move.write({"analytic_distribution": {str(self.project.id): 100.0}})
        self.assertEqual(
            self._by_type(move, "product").analytic_distribution,
            {str(self.project.id): 100.0},
        )
        self.assertFalse(self._by_type(move, "payment_term").analytic_distribution)
        self.assertFalse(self._by_type(move, "tax").analytic_distribution)

    def test_journal_item_count_counts_each_line_once(self):
        self._invoice("in_invoice")
        self.project.invalidate_recordset()
        self.assertEqual(self.project.journal_item_count, 1)

    def test_journal_item_count_with_combined_keys_and_several_accounts(self):
        move = self._invoice("in_invoice", header=False)
        product = self._by_type(move, "product")
        product.analytic_distribution = {f"{self.project.id},{self.other.id}": 100.0}
        accounts = self.project | self.other
        accounts.invalidate_recordset()
        self.assertEqual(self.project.journal_item_count, 1)
        self.assertEqual(self.other.journal_item_count, 1)
        # En un único cálculo para varias cuentas.
        self.assertEqual(accounts.mapped("journal_item_count"), [1, 1])

    def test_action_view_journal_items_domain(self):
        move = self._invoice("in_invoice")
        action = self.project.action_view_journal_items()
        self.assertEqual(
            action["domain"], [("id", "in", self._by_type(move, "product").ids)]
        )

    def test_header_widget_is_present_once(self):
        arch = self.env.ref("account.view_move_form")._get_combined_arch()
        header_fields = arch.xpath(
            "//group[@id='header_right_group']/field[@name='analytic_distribution']"
        )
        self.assertEqual(len(header_fields), 1)
        self.assertEqual(header_fields[0].get("widget"), "analytic_distribution")
        self.assertEqual(header_fields[0].get("readonly"), "state != 'draft'")

    def test_header_takes_priority_over_product_distribution_defaults(self):
        self.env["account.analytic.distribution.model"].create(
            {
                "product_id": self.product.id,
                "analytic_distribution": {str(self.other.id): 100},
            }
        )
        with Form(
            self.env["account.move"].with_context(
                default_move_type="out_invoice",
            )
        ) as invoice:
            invoice.partner_id = self.partner_a
            invoice.analytic_distribution = {str(self.project.id): 100}
            with invoice.invoice_line_ids.new() as line:
                line.product_id = self.product
                self.assertEqual(
                    line.analytic_distribution, {str(self.project.id): 100}
                )

    def test_explicit_line_distribution_is_preserved_on_create(self):
        move = self.env["account.move"].create(
            {
                "move_type": "out_invoice",
                "partner_id": self.partner_a.id,
                "analytic_distribution": {str(self.project.id): 100},
                "invoice_line_ids": [
                    Command.create(
                        {
                            "name": "Explicit exception",
                            "account_id": self.income.id,
                            "price_unit": 100,
                            "analytic_distribution": {str(self.other.id): 100},
                        }
                    )
                ],
            }
        )
        self.assertEqual(
            self._by_type(move, "product").analytic_distribution,
            {str(self.other.id): 100},
        )

    def test_header_selection_before_adding_invoice_lines(self):
        for move_type in ("out_invoice", "in_invoice"):
            with self.subTest(move_type=move_type):
                with Form(
                    self.env["account.move"].with_context(
                        default_move_type=move_type,
                    )
                ) as invoice:
                    invoice.partner_id = self.partner_a
                    invoice.analytic_distribution = {str(self.project.id): 100}
                    with invoice.invoice_line_ids.new() as line:
                        line.product_id = self.product
                        self.assertEqual(
                            line.analytic_distribution, {str(self.project.id): 100}
                        )
                move = invoice.record
                self.assertEqual(
                    self._by_type(move, "product").analytic_distribution,
                    {str(self.project.id): 100},
                )
                self.assertFalse(self._by_type(move, "tax").analytic_distribution)
                self.assertFalse(
                    self._by_type(move, "payment_term").analytic_distribution
                )

    def test_header_change_and_clear_on_unsaved_invoice(self):
        with Form(
            self.env["account.move"].with_context(
                default_move_type="out_invoice",
            )
        ) as invoice:
            invoice.partner_id = self.partner_a
            with invoice.invoice_line_ids.new() as line:
                line.product_id = self.product
            invoice.analytic_distribution = {str(self.project.id): 100}
            with invoice.invoice_line_ids.edit(0) as line:
                self.assertEqual(
                    line.analytic_distribution, {str(self.project.id): 100}
                )
            invoice.analytic_distribution = False
            with invoice.invoice_line_ids.edit(0) as line:
                self.assertFalse(line.analytic_distribution)
