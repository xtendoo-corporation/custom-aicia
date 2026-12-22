# Copyright 2026 Xtendoo - https://www.xtendoo.es/
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

"""Tests del importador de apuntes contables AICIA.

Estructura del libro de datos (DatosAAAA.xlsx):
  - Hoja Apuntes: ID_Apunte, Numero_Apunte, Fecha_Contable (YYYYMMDD),
    Descripcion, Importe_Total (céntimos o céntimos × 10.000), Validado, Anulado
  - Hoja Lineas_Apunte: ID_Apunte, Cuenta_Contable (9 dig), Descripcion,
    Importe (céntimos), Tipo_Contable (D/H)
  - Hojas opcionales: Personal, Proyectos y Plan_Contable

Reglas que cubren estos tests:
  - Cuenta_Contable de 9 dígitos: 5 primeros + "0" = cuenta de Odoo (sin cuentas
    colectivas, sin redirección de grupos, sin búsqueda por prefijo);
    4 últimos = código AICIA del contacto de la línea (aicia.partner.code).
  - Un contacto puede tener varios códigos AICIA; cada código es único dentro
    de su tipo de tercero (personal, proveedor, cliente). El tipo sale del
    grupo de la cuenta; los demás grupos (bancos, gastos…) no llevan contacto.
  - Contacto no encontrado → asiento en borrador con aviso.
  - El total de un asiento es siempre la suma de sus líneas (céntimos enteros);
    el Importe_Total de la cabecera no se usa y, si difiere, solo se anota en el log.
  - Mapeo manual opcional de cuentas (vacío por defecto).
  - Parseo de fechas, idempotencia, anulados, estados, log HTML.
"""

import collections
from base64 import b64encode
from datetime import date, datetime
from io import BytesIO
from unittest.mock import patch

from psycopg2 import IntegrityError

from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

APUNTES_HEADER = [
    "ID_Apunte", "Numero_Apunte", "Fecha_Contable", "Fecha_Introduccion",
    "Descripcion", "Numero_Documento", "Importe_Total", "Validado",
    "Anulado", "Clase_Apunte",
]
LINEAS_HEADER = [
    "ID_Apunte", "ID_Linea", "Cuenta_Contable", "ID_Departamento",
    "ID_Proyecto", "Descripcion", "Importe", "Tipo_Contable",
]
PERSONAL_HEADER = ["ID_Personal", "Nombre", "NIF"]
PROYECTOS_HEADER = ["ID_Departamento", "ID_Proyecto", "Nombre"]
PLAN_HEADER = ["ID_Plan", "Nombre", "Nivel"]


class TestAiciaAccountImporterWizard(TransactionCase):
    """Suite de tests del wizard AiciaAccountImporterWizard."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.journal = cls._ensure_journal_cls("general", "AIG")
        cls._ensure_journal_cls("sale", "AIS")
        cls._ensure_journal_cls("purchase", "AIP")

    # ── Helpers ───────────────────────────────────────────────────────────────

    @classmethod
    def _ensure_journal_cls(cls, journal_type, code):
        journal = cls.env["account.journal"].search(
            [("type", "=", journal_type), ("company_id", "=", cls.env.company.id)],
            limit=1,
        )
        if journal:
            return journal
        return cls.env["account.journal"].create({
            "name": f"AICIA test {journal_type}",
            "code": code,
            "type": journal_type,
            "company_id": cls.env.company.id,
        })

    def _make_wizard(self, **kwargs):
        defaults = {"move_state": "draft", "skip_anulados": True}
        defaults.update(kwargs)
        return self.env["aicia.account.importer.wizard"].create(defaults)

    def _make_book(self, sheets: dict) -> bytes:
        """Libro de datos con una hoja por clave: {nombre: (cabecera, filas)}."""
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl no instalado")
        wb = openpyxl.Workbook()
        wb.remove(wb.active)
        for title, (header, rows) in sheets.items():
            ws = wb.create_sheet(title)
            ws.append(header)
            for row in rows:
                ws.append(row)
        buf = BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def _book_sheets(self, apuntes_rows, lineas_rows, extra_sheets=None):
        """Hojas Apuntes y Lineas_Apunte con la cabecera real del legado."""
        sheets = {
            "Apuntes": (APUNTES_HEADER, apuntes_rows),
            "Lineas_Apunte": (LINEAS_HEADER, lineas_rows),
        }
        sheets.update(extra_sheets or {})
        return sheets

    def _enc(self, content: bytes) -> str:
        return b64encode(content).decode()

    def _wizard_with_book(self, sheets, **wizard_kwargs):
        return self._make_wizard(
            file_datos=self._enc(self._make_book(sheets)),
            filename_datos="Datos2026.xlsx",
            **wizard_kwargs,
        )

    def _import(self, apuntes_rows, lineas_rows, extra_sheets=None, **wizard_kwargs):
        """Crea un wizard con el libro de datos, importa y devuelve el wizard."""
        wizard = self._wizard_with_book(
            self._book_sheets(apuntes_rows, lineas_rows, extra_sheets),
            **wizard_kwargs,
        )
        wizard.action_import()
        return wizard

    def _ensure_account(self, code: str, name: str, account_type: str):
        existing = self.env["account.account"].search(
            [("code", "=", code), ("company_ids", "in", [self.env.company.id])],
            limit=1,
        )
        if existing:
            return existing
        return self.env["account.account"].create({
            "code": code,
            "name": name,
            "account_type": account_type,
            "company_ids": [(4, self.env.company.id)],
        })

    def _ensure_basic_accounts(self):
        self._ensure_account("610000", "Gastos test", "expense")
        self._ensure_account("572000", "Bancos test", "asset_cash")

    def _make_partner(self, name: str, *codes: str, partner_type: str = "employee"):
        return self.env["res.partner"].create({
            "name": name,
            "aicia_code_ids": [
                (0, 0, {"code": code, "partner_type": partner_type}) for code in codes
            ],
        })

    def _find_move_by_legacy_number(self, legacy_number: str):
        """Localiza el asiento importado por su Nº de asiento legado AICIA."""
        return self.env["account.move"].search(
            [("numero_asiento_aicia", "=", str(legacy_number))], limit=1
        )

    def _ensure_analytic_account(self, code: str, name: str):
        existing = self.env["account.analytic.account"].search(
            [("code", "=", code)], limit=1
        )
        if existing:
            return existing
        plan = self.env["account.analytic.plan"].search([], limit=1)
        if not plan:
            plan = self.env["account.analytic.plan"].create({"name": "AICIA Plan"})
        return self.env["account.analytic.account"].create({
            "name": name,
            "code": code,
            "plan_id": plan.id,
        })

    # ── Tests: parseo de Fecha_Contable ──────────────────────────────────────

    def test_parse_fecha_contable_entero_yyyymmdd(self):
        wizard = self._make_wizard()
        self.assertEqual(wizard._parse_fecha_contable(20250103), date(2025, 1, 3))

    def test_parse_fecha_contable_datetime(self):
        wizard = self._make_wizard()
        self.assertEqual(
            wizard._parse_fecha_contable(datetime(2025, 6, 15, 10, 0)),
            date(2025, 6, 15),
        )

    def test_parse_fecha_contable_date(self):
        wizard = self._make_wizard()
        self.assertEqual(
            wizard._parse_fecha_contable(date(2025, 3, 31)), date(2025, 3, 31)
        )

    def test_parse_fecha_contable_none_returns_today(self):
        wizard = self._make_wizard()
        self.assertEqual(wizard._parse_fecha_contable(None), date.today())

    def test_parse_fecha_contable_invalid_returns_today(self):
        wizard = self._make_wizard()
        self.assertEqual(wizard._parse_fecha_contable("no-es-fecha"), date.today())

    # ── Tests: Código AICIA del contacto ─────────────────────────────────────

    def test_partner_can_have_several_aicia_codes(self):
        partner = self._make_partner("Contacto multicódigo", "495", "496")
        self.assertEqual(set(partner.aicia_code_ids.mapped("code")), {"495", "496"})

    def test_aicia_code_is_unique_within_the_same_type(self):
        self._make_partner("Contacto A", "495")
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"):
            with self.env.cr.savepoint():
                self._make_partner("Contacto B", "495")

    def test_aicia_code_can_repeat_across_types(self):
        """El 495 de un empleado y el de un proveedor son contactos distintos."""
        empleado = self._make_partner("Empleado 495", "495", partner_type="employee")
        proveedor = self._make_partner("Proveedor 495", "495", partner_type="supplier")
        cliente = self._make_partner("Cliente 495", "495", partner_type="customer")
        wizard = self._make_wizard()
        self.assertEqual(wizard._resolve_partner_by_aicia_code("495", "employee"), empleado)
        self.assertEqual(wizard._resolve_partner_by_aicia_code("495", "supplier"), proveedor)
        self.assertEqual(wizard._resolve_partner_by_aicia_code("495", "customer"), cliente)

    def test_aicia_code_is_stripped(self):
        partner = self._make_partner("Contacto espacios", " 495 ")
        self.assertEqual(partner.aicia_code_ids.code, "495")

    def test_aicia_code_leading_zeros_are_ignored(self):
        """0495 y 495 son el mismo código."""
        partner = self._make_partner("Contacto ceros", "0495")
        self.assertEqual(partner.aicia_code_ids.code, "495")
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"):
            with self.env.cr.savepoint():
                self._make_partner("Contacto repetido", "495")

    def test_aicia_code_all_zeros_is_zero(self):
        partner = self._make_partner("Contacto cero", "0000")
        self.assertEqual(partner.aicia_code_ids.code, "0")

    def test_aicia_codes_are_not_copied_with_the_partner(self):
        partner = self._make_partner("Contacto original", "495")
        self.assertFalse(partner.copy().aicia_code_ids)

    def test_aicia_codes_are_deleted_with_the_partner(self):
        partner = self._make_partner("Contacto borrado", "495")
        code = partner.aicia_code_ids
        partner.unlink()
        self.assertFalse(code.exists())

    def test_partner_form_view_has_aicia_codes_page(self):
        arch = self.env["res.partner"].get_view(
            self.env.ref("base.view_partner_form").id
        )["arch"]
        self.assertIn("aicia_code_ids", arch)
        self.assertIn("partner_type", arch)

    def test_resolve_partner_by_aicia_code_found(self):
        partner = self._make_partner("Contacto 495", "495")
        wizard = self._make_wizard()
        self.assertEqual(wizard._resolve_partner_by_aicia_code("495", "employee"), partner)

    def test_resolve_partner_by_aicia_code_any_of_its_codes(self):
        partner = self._make_partner("Contacto 495/496", "495", "496")
        wizard = self._make_wizard()
        self.assertEqual(wizard._resolve_partner_by_aicia_code("496", "employee"), partner)

    def test_resolve_partner_by_aicia_code_wrong_type_returns_none(self):
        self._make_partner("Empleado 495", "495", partner_type="employee")
        wizard = self._make_wizard()
        self.assertIsNone(wizard._resolve_partner_by_aicia_code("495", "supplier"))

    def test_resolve_partner_by_aicia_code_not_found_returns_none(self):
        wizard = self._make_wizard()
        self.assertIsNone(wizard._resolve_partner_by_aicia_code("998", "employee"))

    def test_resolve_partner_by_aicia_code_empty_returns_none(self):
        wizard = self._make_wizard()
        self.assertIsNone(wizard._resolve_partner_by_aicia_code("", "employee"))
        self.assertIsNone(wizard._resolve_partner_by_aicia_code("495", ""))

    def test_partner_code_is_the_last_four_digits_as_a_number(self):
        wizard = self._make_wizard()
        self.assertEqual(wizard._partner_code_from_account("610003495"), "3495")
        self.assertEqual(wizard._partner_code_from_account("610000495"), "495")
        self.assertEqual(wizard._partner_code_from_account("610000000"), "0")

    # ── Tests: cuenta = 5 primeros dígitos + "0" ─────────────────────────────

    def test_odoo_account_code_is_first_five_digits_plus_zero(self):
        wizard = self._make_wizard()
        self.assertEqual(wizard._odoo_account_code("610003495"), "610000")
        self.assertEqual(wizard._odoo_account_code("616103257"), "616100")
        self.assertEqual(wizard._odoo_account_code("430013604"), "430010")

    def test_get_account_uses_first_five_digits_plus_zero(self):
        """Sin plantilla: 610003495 → 610000. Con plantilla: 610000495 → 640000."""
        account = self._ensure_account("610000", "Gastos test", "expense")
        employee = self._ensure_account("640000", "Sueldos y salarios", "expense")
        wizard = self._make_wizard()
        self.assertEqual(wizard._get_account("610003495"), account)
        self.assertEqual(wizard._get_account("610000495"), employee)

    def test_get_account_keeps_the_fifth_digit(self):
        """Sin plantilla, el quinto dígito cuenta: 616103258 → 616100."""
        self._ensure_account("616000", "Gastos 616", "expense")
        account = self._ensure_account("616100", "Gastos 6161", "expense")
        wizard = self._make_wizard()
        self.assertEqual(wizard._get_account("616103258"), account)

    def test_get_account_follows_the_agreed_template(self):
        """616103257 tiene plantilla (629257): va a 629000, no a 616100."""
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("616103257"), "629000")

    def test_employee_subaccount_rules_use_the_main_account(self):
        """Las reglas a 460XXX, 629XXX y 640XXX se reducen a la cuenta principal."""
        wizard = self._make_wizard()
        targets = {
            "460000034": "460034",
            "610002007": "640007",
            "616000022": "629022",
            "616000000": "629000",
            "618000200": "649200",
            "645004060": "624060",
        }
        with patch.object(type(wizard), "_recode_targets", return_value=targets):
            self.assertEqual(wizard._target_account_code("460000034"), "460000")
            self.assertEqual(wizard._target_account_code("610002007"), "640000")
            self.assertEqual(wizard._target_account_code("616000022"), "629000")
            self.assertEqual(wizard._target_account_code("616000000"), "629000")
            # Otros grupos destino conservan la cuenta de la regla
            self.assertEqual(wizard._target_account_code("618000200"), "649200")
            self.assertEqual(wizard._target_account_code("645004060"), "624060")

    def test_employees_sharing_last_three_digits_keep_their_own_partner(self):
        """0007 y 2007 iban a la misma subcuenta 640007: ahora 640000 + su socio."""
        self._ensure_basic_accounts()
        main = self._ensure_account("640000", "Sueldos y salarios", "expense")
        first = self._make_partner("Empleado 7", "7")
        second = self._make_partner("Empleado 2007", "2007")
        targets = {"610000007": "640007", "610002007": "640007"}
        with patch.object(
            type(self.env["aicia.account.importer.wizard"]),
            "_recode_targets",
            return_value=targets,
        ):
            wizard = self._import(
                [[1, 100, 20250115, None, "Gasto", "DOC", 30000000, True, False, "R"]],
                [
                    [1, 1, "610000007", 0, 0, "Uno", 1000, "D"],
                    [1, 2, "610002007", 0, 0, "Dos", 2000, "D"],
                    [1, 3, "572000001", 0, 0, "Pago", 3000, "H"],
                ],
            )
        self.assertEqual(wizard.total_created, 1)
        self.assertEqual(wizard.total_accounts_created, 0)
        self.assertEqual(wizard.total_mismatches, 0)
        lines = self._find_move_by_legacy_number("100").line_ids.filtered(
            lambda line: line.account_id == main
        )
        self.assertEqual(lines.partner_id, first | second)
        self.assertFalse(
            self.env["account.account"].search_count([("code", "=", "640007")])
        )

    def test_employee_main_account_name_comes_from_the_pgc(self):
        wizard = self._make_wizard()
        self.assertEqual(
            wizard._legacy_account_name("640000", {"610000007"}, {}),
            "Sueldos y salarios",
        )
        self.assertEqual(
            wizard._legacy_account_name("460000", {"460000034"}, {}),
            "Anticipos de remuneraciones",
        )

    def test_get_account_does_not_redirect_to_collective_account(self):
        """430013604 → 430000 (cuenta principal de clientes), sin subcuenta 430010."""
        general = self._ensure_account("430000", "Clientes", "asset_receivable")
        self._ensure_account("430010", "Cliente sub", "asset_receivable")
        wizard = self._make_wizard()
        self.assertEqual(wizard._get_account("430013604"), general)

    def test_get_account_does_not_create_accounts(self):
        before = self.env["account.account"].search_count([])
        wizard = self._make_wizard()
        wizard._get_account("699999123", set())
        self.assertEqual(self.env["account.account"].search_count([]), before)

    def test_get_account_missing_returns_none_and_registers_six_digit_code(self):
        wizard = self._make_wizard()
        missing = set()
        self.assertIsNone(wizard._get_account("699999123", missing))
        self.assertEqual(missing, {"699990"})

    def test_get_account_has_no_prefix_fallback(self):
        """Sin la cuenta exacta de 6 dígitos no se usa otra del mismo grupo."""
        self._ensure_account("610000", "Gastos test", "expense")
        wizard = self._make_wizard()
        self.assertIsNone(wizard._get_account("610999123", set()))

    def test_get_account_keeps_trailing_zeros(self):
        """Los ceros finales de la cuenta no se recortan (600000 es 600000)."""
        account = self._ensure_account("600000", "Compras test", "expense")
        wizard = self._make_wizard()
        self.assertEqual(wizard._get_account("600000012"), account)

    def test_get_account_empty_returns_none(self):
        wizard = self._make_wizard()
        self.assertIsNone(wizard._get_account(""))

    def test_subsidy_with_project_goes_to_132100(self):
        """135002455 con proyecto 2455 → 132100; el proyecto va en analítica."""
        account = self._ensure_account("132100", "Subvenciones de proyectos", "equity")
        wizard = self._make_wizard()
        self.assertEqual(wizard._get_account("135002455", id_proyecto=2455), account)

    def test_subsidy_general_aicia_project_goes_to_137100(self):
        """ID_Proyecto 0 (general AICIA) → 137100, también en 135000000."""
        account = self._ensure_account("137100", "Ingresos fiscales", "equity")
        wizard = self._make_wizard()
        self.assertEqual(wizard._get_account("135000000", id_proyecto=0), account)
        self.assertEqual(wizard._get_account("135000000", id_proyecto="0"), account)
        self.assertEqual(wizard._get_account("135002455", id_proyecto=None), account)

    def test_subsidy_never_goes_to_conversion_differences(self):
        """135000 son diferencias de conversión en el PGC: no recibe subvenciones."""
        conversion = self._ensure_account(
            "135000", "Diferencias de conversión", "equity"
        )
        self._ensure_account("132100", "Subvenciones de proyectos", "equity")
        self._ensure_account("137100", "Ingresos fiscales", "equity")
        wizard = self._make_wizard()
        general = wizard._get_account("135000000", id_proyecto=0)
        specific = wizard._get_account("135002382", id_proyecto=2382)
        self.assertNotEqual(general, conversion)
        self.assertNotEqual(specific, conversion)

    def test_subsidy_missing_account_is_registered_with_target_code(self):
        """Sin la cuenta destino se registra 132100 (no 135000)."""
        self.env["account.account"].search(
            [("code", "=", "132100"), ("company_ids", "in", [self.env.company.id])]
        ).unlink()
        wizard = self._make_wizard()
        missing = set()
        self.assertIsNone(wizard._get_account("135002455", missing, id_proyecto=2455))
        self.assertEqual(missing, {"132100"})

    def test_subsidy_target_account_code(self):
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("135002455", None, 2455), "132100")
        self.assertEqual(wizard._target_account_code("135000000", None, 0), "137100")
        self.assertEqual(wizard._target_account_code("135000000", None, " "), "137100")

    def test_fixed_asset_types_map_to_their_own_account(self):
        """208 se separa en mobiliario, informático y otro inmovilizado."""
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("208000100"), "216000")
        self.assertEqual(wizard._target_account_code("208000200"), "217000")
        self.assertEqual(wizard._target_account_code("208000300"), "219000")
        self.assertEqual(wizard._target_account_code("208000000"), "216000")

    def test_depreciation_follows_the_asset_type(self):
        """La amortización de cada tipo va a su propia cuenta, no a 280000."""
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("280000100"), "281600")
        self.assertEqual(wizard._target_account_code("280000200"), "281700")
        self.assertEqual(wizard._target_account_code("280000300"), "281900")

    def test_patents_and_applications_map_to_pgc_accounts(self):
        """212 propiedad industrial → 203000; 215 aplicaciones informáticas → 206000."""
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("212000000"), "203000")
        self.assertEqual(wizard._target_account_code("215000000"), "206000")

    def test_hacienda_472_and_473_are_not_swapped(self):
        """IVA soportado (legado 473) → 472000; retenciones (legado 472) → 473000."""
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("473000000"), "472000")
        self.assertEqual(wizard._target_account_code("472000000"), "473000")
        self.assertEqual(wizard._target_account_code("472000100"), "473000")

    def test_hacienda_acreedora_475_is_split_by_concept(self):
        """475000000 (retenciones) → 475100; 475000200 (sociedades) → 475200."""
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("475000000"), "475100")
        self.assertEqual(wizard._target_account_code("475000200"), "475200")

    def test_legacy_477_and_479_map_to_hacienda_acreedora(self):
        """477 (retenciones de nóminas) → 475100; 479 (IVA liquidado) → 475000."""
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("477000000"), "475100")
        self.assertEqual(wizard._target_account_code("479000000"), "475000")

    def test_vat_accounts_follow_the_odoo_chart(self):
        """Cuentas de IVA del legado según el plan de Odoo (473, 478, 474 y 479)."""
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("473000000"), "472000")
        self.assertEqual(wizard._target_account_code("478000000"), "477000")
        self.assertEqual(wizard._target_account_code("474000000"), "470000")
        self.assertEqual(wizard._target_account_code("479000000"), "475000")

    def test_fixed_asset_account_is_resolved_in_odoo(self):
        mobiliario = self._ensure_account("216000", "Mobiliario", "asset_fixed")
        wizard = self._make_wizard()
        self.assertEqual(wizard._get_account("208000100"), mobiliario)

    def test_non_subsidy_accounts_ignore_project(self):
        """El proyecto solo cambia la cuenta de las subvenciones (grupo 135)."""
        account = self._ensure_account("610000", "Gastos test", "expense")
        wizard = self._make_wizard()
        self.assertEqual(wizard._get_account("610003495", id_proyecto=2455), account)
        self.assertEqual(wizard._target_account_code("610003495", None, 2455), "610000")

    def test_no_default_mapping_catalog(self):
        """Ya no existe el catálogo de mapeos por defecto ni su carga."""
        self.assertNotIn(
            "aicia.account.importer.account.mapping.default", self.env
        )
        self.assertFalse(
            hasattr(self.env["aicia.account.importer.account.mapping"],
                    "load_default_mappings")
        )
        self.assertFalse(hasattr(
            self.env["aicia.account.importer.wizard"],
            "action_load_default_account_mappings",
        ))

    def test_no_account_mapping_is_created_automatically(self):
        """Resolver una cuenta no deja mapeos automáticos por subcuenta."""
        self._ensure_account("610000", "Gastos test", "expense")
        count = self.env["aicia.account.importer.account.mapping"].search_count([])
        self._make_wizard()._get_account("610000495")
        self.assertEqual(
            self.env["aicia.account.importer.account.mapping"].search_count([]),
            count,
        )

    # ── Tests: mapeo manual (opcional) ───────────────────────────────────────

    def test_account_mapping_source_code_is_unique(self):
        """No permite dos mapeos con el mismo código origen normalizado."""
        target_account = self._ensure_account(
            "477000", "Cuenta destino test", "income"
        )
        Mapping = self.env["aicia.account.importer.account.mapping"]
        Mapping.create({
            "source_code": "478000000",
            "target_account_id": target_account.id,
        })

        with self.assertRaises(ValidationError):
            Mapping.create({
                "source_code": " 478000000 ",
                "target_account_id": target_account.id,
            })

    def test_account_mapping_persists_between_wizards(self):
        """Un mapeo guardado aparece al abrir un nuevo wizard."""
        target_account = self._ensure_account(
            "477001", "Cuenta destino persistente", "income"
        )
        mapping = self.env["aicia.account.importer.account.mapping"].create({
            "source_code": "478000001",
            "target_account_id": target_account.id,
        })

        wizard = self._make_wizard()
        defaults = wizard.default_get(["account_mapping_ids"])
        command = defaults["account_mapping_ids"][0]

        self.assertIn(mapping.id, command[2])

    def test_manual_mapping_wins_over_account_rule(self):
        """Un mapeo manual redirige aunque exista la cuenta de 5 dígitos + 0."""
        self._ensure_account("610000", "Gastos test", "expense")
        target = self._ensure_account("640000", "Sueldos test", "expense")
        self.env["aicia.account.importer.account.mapping"].create({
            "source_code": "610000",
            "target_account_id": target.id,
        })
        wizard = self._make_wizard()
        self.assertEqual(wizard._get_account("610000495"), target)

    def test_get_account_mapping_exact_has_priority_over_prefix(self):
        """El mapeo exacto gana frente al prefijo global más genérico."""
        prefix_account = self._ensure_account(
            "477002", "Cuenta destino por prefijo", "income"
        )
        exact_account = self._ensure_account(
            "475002", "Cuenta destino exacta", "income"
        )
        Mapping = self.env["aicia.account.importer.account.mapping"]
        Mapping.create({
            "source_code": "478000",
            "target_account_id": prefix_account.id,
        })
        Mapping.create({
            "source_code": "478000000",
            "target_account_id": exact_account.id,
        })

        wizard = self._make_wizard()
        account = wizard._get_account("478000000")

        self.assertEqual(account.id, exact_account.id)

    def test_clear_account_mappings_removes_all_global_mappings(self):
        """El botón de borrado vacía la tabla persistente global."""
        target_account = self._ensure_account(
            "477003", "Cuenta destino borrado", "income"
        )
        self.env["aicia.account.importer.account.mapping"].create([
            {"source_code": "478000003", "target_account_id": target_account.id},
            {"source_code": "479000003", "target_account_id": target_account.id},
        ])

        wizard = self._make_wizard()
        wizard.action_clear_account_mappings()

        count = self.env["aicia.account.importer.account.mapping"].search_count([])
        self.assertEqual(count, 0)

    def test_no_files_applies_account_mapping_to_existing_move_lines(self):
        """Sin archivos → aplica el mapeo global sobre apuntes existentes."""
        source_account = self._ensure_account(
            "998001", "Cuenta origen remapeo", "expense"
        )
        target_account = self._ensure_account(
            "998002", "Cuenta destino remapeo", "expense"
        )
        counterpart_account = self._ensure_account(
            "998099", "Contrapartida remapeo", "income"
        )
        self.env["aicia.account.importer.account.mapping"].create({
            "source_code": source_account.code,
            "target_account_id": target_account.id,
        })
        move = self.env["account.move"].create({
            "journal_id": self.journal.id,
            "date": "2025-01-31",
            "line_ids": [
                (0, 0, {
                    "account_id": source_account.id,
                    "debit": 100.0,
                    "credit": 0.0,
                    "name": "Línea a remapear",
                }),
                (0, 0, {
                    "account_id": counterpart_account.id,
                    "debit": 0.0,
                    "credit": 100.0,
                    "name": "Contrapartida",
                }),
            ],
        })
        wizard = self._make_wizard()
        action = wizard.action_import()

        move.invalidate_recordset(["line_ids"])
        remapped_line = move.line_ids.filtered(
            lambda line: line.name == "Línea a remapear"
        )
        counterpart_line = move.line_ids.filtered(
            lambda line: line.name == "Contrapartida"
        )
        self.assertEqual(action["res_id"], wizard.id)
        self.assertEqual(wizard.state, "done")
        self.assertEqual(wizard.total_created, 1)
        self.assertEqual(wizard.total_errors, 0)
        self.assertEqual(remapped_line.account_id, target_account)
        self.assertEqual(counterpart_line.account_id, counterpart_account)
        self.assertIn("aplicado", wizard.import_log)

    def test_book_without_lines_sheet_raises_user_error(self):
        """Un libro sin la hoja Lineas_Apunte → UserError que la nombra."""
        wizard = self._wizard_with_book({
            "Apuntes": (
                APUNTES_HEADER,
                [[10, 1000, 20250101, None, "Test", "DOC", 0, True, False, "R"]],
            ),
        })
        with self.assertRaisesRegex(UserError, "Lineas_Apunte"):
            wizard.action_import()

    def test_wizard_allows_inline_account_mapping_edition(self):
        """La pestaña de cuentas edita el mapeo sin abrir otra ventana."""
        view = self.env.ref(
            "aicia_account_importer.view_aicia_account_importer_wizard_form"
        )
        field_start = view.arch_db.find('name="account_mapping_ids"')
        self.assertNotEqual(field_start, -1)
        field_end = view.arch_db.find("/>", field_start)
        account_mapping_field = view.arch_db[field_start:field_end]

        self.assertNotIn('readonly="1"', account_mapping_field)
        self.assertNotIn("action_open_account_mappings", view.arch_db)

    def test_wizard_view_has_no_create_missing_partners_option(self):
        view = self.env.ref(
            "aicia_account_importer.view_aicia_account_importer_wizard_form"
        )
        self.assertNotIn("create_missing_partners", view.arch_db)
        self.assertNotIn("action_load_default", view.arch_db)

    # ── Tests: importación — cuenta y contacto por línea ─────────────────────

    def test_payroll_entry_uses_general_accounts_without_partner(self):
        """Nómina NO-: bruto 640000, SS empresa 642000, neto 465000, IRPF 475100, SS 476000."""
        for code, name, account_type in (
            ("640000", "Sueldos y salarios", "expense"),
            ("642000", "Seguridad Social a cargo de la empresa", "expense"),
            ("465000", "Remuneraciones pendientes de pago", "liability_current"),
            ("475100", "HP acreedora por retenciones practicadas", "liability_current"),
            ("476000", "Organismos de la Seguridad Social, acreedores", "liability_current"),
            ("572000", "Bancos test", "asset_cash"),
        ):
            self._ensure_account(code, name, account_type)
        self._make_partner("Empleado 3111", "3111")

        wizard = self._import(
            [[1, 100, 20251130, None, "Nómina nov", "NO-251100", 392420, True, False, "M"]],
            [
                [1, 1, "610003111", 0, 0, "Sueldo", 249589, "D"],
                [1, 2, "611003111", 0, 0, "IRPF", 47541, "D"],
                [1, 3, "617000000", 0, 0, "SS empresa", 95290, "D"],
                [1, 4, "572000106", 0, 0, "Neto", 230335, "H"],
                [1, 5, "475000000", 0, 0, "IRPF", 47541, "H"],
                [1, 6, "477000000", 0, 0, "SS", 114544, "H"],
            ],
        )

        self.assertEqual(wizard.total_errors, 0)
        move = self._find_move_by_legacy_number("100")
        totals = collections.defaultdict(float)
        for line in move.line_ids:
            totals[line.account_id.code] += line.debit - line.credit
        codes = sorted((code, round(total, 2)) for code, total in totals.items())
        self.assertEqual(
            codes,
            [
                ("465000", -2303.35),
                ("475100", -475.41),
                ("476000", -1145.44),
                ("640000", 2971.30),
                ("642000", 952.90),
            ],
        )
        self.assertFalse(move.line_ids.mapped("partner_id"))

    def test_payroll_table_covers_only_payroll_groups(self):
        """La tabla de nóminas solo tiene los grupos de nómina; el resto es None."""
        wizard = self._make_wizard()
        self.assertEqual(wizard._payroll_account_code("610003111"), "640000")
        self.assertIsNone(wizard._payroll_account_code("600000300"))
        self.assertIsNone(wizard._payroll_account_code("460000051"))

    def test_import_account_is_five_digits_plus_zero_and_partner_is_last_four(self):
        """610003495 de 1576 € → cuenta 610000 con el contacto del código 3495."""
        self._ensure_basic_accounts()
        gasto = self._make_partner("Empleado 3495", "3495")

        wizard = self._import(
            [[1, 100, 20250115, None, "Gasto", "DOC-1", 157600, True, False, "R"]],
            [
                [1, 1, "610003495", 0, 0, "Gasto", 157600, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 157600, "H"],
            ],
        )

        self.assertEqual(wizard.state, "done")
        self.assertEqual(wizard.total_created, 1)
        self.assertEqual(wizard.total_warnings, 0)
        self.assertEqual(wizard.total_errors, 0)
        move = self._find_move_by_legacy_number("100")
        debit_line = move.line_ids.filtered(lambda line: line.debit > 0)
        credit_line = move.line_ids.filtered(lambda line: line.credit > 0)
        self.assertEqual(debit_line.account_id.code, "610000")
        self.assertAlmostEqual(debit_line.debit, 1576.0)
        self.assertEqual(debit_line.partner_id, gasto)
        # El banco (grupo 572) no es un tercero: sin contacto y sin aviso
        self.assertEqual(credit_line.account_id.code, "572000")
        self.assertFalse(credit_line.partner_id)

    def test_import_code_is_unique_per_type_not_global(self):
        """El mismo código en un empleado y en un proveedor no se confunde."""
        self._ensure_basic_accounts()
        self._ensure_account("400000", "Proveedores", "liability_payable")
        empleado = self._make_partner("Empleado 495", "495", partner_type="employee")
        proveedor = self._make_partner("Proveedor 495", "495", partner_type="supplier")

        self._import(
            [[1, 100, 20250115, None, "Compra", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "610000495", 0, 0, "Gasto", 1000, "D"],
                [1, 2, "400000495", 0, 0, "Proveedor", 1000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("100")
        debit_line = move.line_ids.filtered(lambda line: line.debit > 0)
        credit_line = move.line_ids.filtered(lambda line: line.credit > 0)
        self.assertEqual(debit_line.partner_id, empleado)
        self.assertEqual(credit_line.partner_id, proveedor)

    def test_import_partner_is_not_copied_to_other_lines(self):
        """Cada línea usa su propio código; no se propaga el primer contacto."""
        self._ensure_basic_accounts()
        empleado = self._make_partner("Empleado 495", "495")

        self._import(
            [[1, 100, 20250115, None, "Gasto", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "610000495", 0, 0, "Gasto", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 1000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("100")
        credit_line = move.line_ids.filtered(lambda line: line.credit > 0)
        self.assertNotEqual(credit_line.partner_id, empleado)

    def test_customer_subaccount_uses_main_account_with_partner(self):
        """430013604 va a la cuenta 430000 con el cliente 3604, sin subcuenta 430010."""
        self._ensure_basic_accounts()
        general = self._ensure_account("430000", "Clientes", "asset_receivable")
        cliente = self._make_partner("Cliente 3604", "3604", partner_type="customer")

        self._import(
            [[1, 100, 20250115, None, "Cobro", "DOC", 5000, True, False, "R"]],
            [
                [1, 1, "572000001", 0, 0, "Banco", 5000, "D"],
                [1, 2, "430013604", 0, 0, "Cliente", 5000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("100")
        credit_line = move.line_ids.filtered(lambda line: line.credit > 0)
        self.assertEqual(credit_line.account_id, general)
        self.assertEqual(credit_line.partner_id, cliente)
        self.assertFalse(self._account_by_code("430010"))

    def test_import_missing_partner_leaves_draft_with_warning(self):
        """Sin contacto con ese código el asiento queda en borrador con aviso."""
        self._ensure_basic_accounts()

        wizard = self._import(
            [[1, 100, 20250115, None, "Gasto", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "610000777", 0, 0, "Gasto", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 1000, "H"],
            ],
            move_state="posted",
        )

        self.assertEqual(wizard.total_warnings, 1)
        self.assertEqual(wizard.total_errors, 0)
        self.assertEqual(wizard.total_created, 0)
        move = self._find_move_by_legacy_number("100")
        self.assertEqual(move.state, "draft")
        debit_line = move.line_ids.filtered(lambda line: line.debit > 0)
        self.assertFalse(debit_line.partner_id)
        self.assertIn("777", wizard.import_log)
        self.assertIn("Personal", wizard.import_log)

    def test_import_partner_of_another_type_does_not_count(self):
        """Un proveedor con el código 495 no sirve para una línea de empleado."""
        self._ensure_basic_accounts()
        self._make_partner("Proveedor 495", "495", partner_type="supplier")

        wizard = self._import(
            [[1, 100, 20250115, None, "Gasto", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "610000495", 0, 0, "Gasto", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 1000, "H"],
            ],
        )

        self.assertEqual(wizard.total_warnings, 1)

    def test_import_lines_of_untyped_groups_have_no_partner_and_no_warning(self):
        """Bancos, gastos 600, ingresos… no llevan contacto."""
        self._ensure_account("600000", "Compras test", "expense")
        self._ensure_account("572000", "Bancos test", "asset_cash")

        wizard = self._import(
            [[1, 100, 20250115, None, "Compra", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "600000300", 0, 0, "Compra", 1000, "D"],
                [1, 2, "572000106", 0, 0, "Banco", 1000, "H"],
            ],
        )

        self.assertEqual(wizard.total_created, 1)
        self.assertEqual(wizard.total_warnings, 0)
        move = self._find_move_by_legacy_number("100")
        self.assertFalse(move.line_ids.mapped("partner_id"))

    def test_import_does_not_create_partners(self):
        """El importador no crea contactos de personal."""
        self._ensure_basic_accounts()
        before = self.env["res.partner"].search_count([])

        self._import(
            [[1, 100, 20250115, None, "Gasto", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "610000777", 0, 0, "Gasto", 1000, "D"],
                [1, 2, "572000888", 0, 0, "Pago", 1000, "H"],
            ],
        )

        self.assertEqual(self.env["res.partner"].search_count([]), before)

    def test_import_zero_code_is_looked_up_like_any_other(self):
        """611000000 (sin regla "sin socio") busca el código 0 del tipo personal."""
        self._ensure_basic_accounts()
        self._ensure_account("611000", "Retenciones test", "expense")
        generico = self._make_partner("Contacto cero", "0000")

        wizard = self._import(
            [[1, 100, 20250115, None, "Gasto", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "611000000", 0, 0, "Gasto", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 1000, "H"],
            ],
        )

        self.assertEqual(wizard.total_created, 1)
        move = self._find_move_by_legacy_number("100")
        debit_line = move.line_ids.filtered(lambda line: line.debit > 0)
        self.assertEqual(debit_line.partner_id, generico)

    # ── Tests: análisis previo de subcuentas y socios ───────────────────────

    def _account_by_code(self, code):
        return self.env["account.account"].search(
            [("code", "=", code), ("company_ids", "in", [self.env.company.id])]
        )

    def _wizard_with_files(self, apuntes_rows, lineas_rows, extra_sheets=None):
        return self._wizard_with_book(
            self._book_sheets(apuntes_rows, lineas_rows, extra_sheets)
        )

    def _unknown_account_wizard(self):
        """Un asiento con la cuenta 699990, que no existe ni tiene nombre legado."""
        self._ensure_account("572000", "Bancos test", "asset_cash")
        return self._wizard_with_files(
            [[1, 100, 20250115, None, "Gasto", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "699990123", 0, 0, "Gasto", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 1000, "H"],
            ],
        )

    def test_analyze_requires_the_data_book(self):
        with self.assertRaises(UserError):
            self._make_wizard().action_analyze()

    def test_analyze_lists_the_missing_subaccount_without_name(self):
        wizard = self._unknown_account_wizard()
        wizard.action_analyze()

        self.assertEqual(wizard.state, "review")
        pending = wizard.pending_account_ids
        self.assertEqual(pending.code, "699990")
        self.assertFalse(pending.name)
        self.assertEqual(pending.name_source, "user")
        self.assertEqual(pending.legacy_codes, "699990123")
        self.assertEqual(pending.line_count, 1)
        self.assertTrue(pending.account_type)
        self.assertEqual(wizard.unnamed_account_count, 1)
        self.assertFalse(self._account_by_code("699990"))

    def test_import_does_nothing_while_a_subaccount_has_no_name(self):
        wizard = self._unknown_account_wizard()
        wizard.action_import()

        self.assertEqual(wizard.state, "review")
        self.assertEqual(wizard.total_created, 0)
        self.assertFalse(self._find_move_by_legacy_number("100"))
        self.assertFalse(self._account_by_code("699990"))

    def test_import_creates_the_named_subaccount_and_imports(self):
        wizard = self._unknown_account_wizard()
        wizard.action_analyze()
        wizard.pending_account_ids.write(
            {"name": "Gasto especial", "account_type": "expense"}
        )
        wizard.action_import()

        account = self._account_by_code("699990")
        self.assertEqual(account.name, "Gasto especial")
        self.assertEqual(account.account_type, "expense")
        self.assertEqual(wizard.state, "done")
        self.assertEqual(wizard.total_accounts_created, 1)
        move = self._find_move_by_legacy_number("100")
        self.assertEqual(
            move.line_ids.filtered(lambda line: line.debit > 0).account_id, account
        )
        self.assertIn("Subcuentas creadas", wizard.import_log)
        self.assertIn("Gasto especial", wizard.import_log)

    def test_reanalysis_keeps_what_the_user_completed(self):
        wizard = self._unknown_account_wizard()
        wizard.action_analyze()
        wizard.pending_account_ids.write(
            {"name": "Gasto especial", "account_type": "income"}
        )
        wizard.action_analyze()

        self.assertEqual(wizard.pending_account_ids.name, "Gasto especial")
        self.assertEqual(wizard.pending_account_ids.account_type, "income")

    def test_subaccount_is_created_once_for_every_line(self):
        self._ensure_account("572000", "Bancos test", "asset_cash")
        wizard = self._wizard_with_files(
            [
                [1, 100, 20250115, None, "Uno", "DOC", 1000, True, False, "R"],
                [2, 101, 20250116, None, "Dos", "DOC", 2000, True, False, "R"],
            ],
            [
                [1, 1, "699990000", 0, 0, "Uno", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Uno", 1000, "H"],
                [2, 1, "699990000", 0, 0, "Dos", 2000, "D"],
                [2, 2, "572000001", 0, 0, "Dos", 2000, "H"],
            ],
        )
        wizard.action_analyze()
        self.assertEqual(wizard.pending_account_ids.line_count, 2)
        wizard.pending_account_ids.name = "Gasto especial"
        wizard.action_import()

        self.assertEqual(wizard.total_created, 2)
        self.assertEqual(wizard.total_accounts_created, 1)
        self.assertEqual(len(self._account_by_code("699990")), 1)

    def test_proposed_type_copies_the_closest_account(self):
        # Grupo 996: no existe en ningún plan, así que la referencia es la nuestra
        self._ensure_account("996000", "Ingresos test", "income")
        self._ensure_account("572000", "Bancos test", "asset_cash")
        wizard = self._wizard_with_files(
            [[1, 100, 20250115, None, "Ingreso", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "572000001", 0, 0, "Cobro", 1000, "D"],
                [1, 2, "996990000", 0, 0, "Ingreso", 1000, "H"],
            ],
        )
        wizard.action_analyze()
        self.assertEqual(wizard.pending_account_ids.account_type, "income")

    def test_subaccount_with_legacy_name_is_created_without_asking(self):
        """La cuenta general legada del grupo (código 0000) da nombre a la subcuenta."""
        self.env["aicia.account.pgc.recode.rule"].create(
            {
                "company_id": self.env.company.id,
                "old_code": "699990000",
                "old_name": "Gastos legados",
            }
        )
        wizard = self._unknown_account_wizard()
        wizard.action_analyze()
        self.assertEqual(wizard.pending_account_ids.name, "Gastos legados")
        self.assertEqual(wizard.pending_account_ids.name_source, "legacy")
        self.assertEqual(wizard.unnamed_account_count, 0)

        wizard.action_import()
        self.assertEqual(self._account_by_code("699990").name, "Gastos legados")
        self.assertTrue(self._find_move_by_legacy_number("100"))

    def test_subaccount_shared_by_several_rules_takes_the_target_label(self):
        """Si varias reglas van a la misma subcuenta, el nombre es su etiqueta."""
        for old_code, old_name in (("699990123", "Uno"), ("699990124", "Dos")):
            self.env["aicia.account.pgc.recode.rule"].create(
                {
                    "company_id": self.env.company.id,
                    "old_code": old_code,
                    "old_name": old_name,
                    "target_prefix": "699990",
                    "target_label": "Gastos agrupados",
                }
            )
        wizard = self._unknown_account_wizard()
        wizard.action_analyze()
        self.assertEqual(wizard.pending_account_ids.name, "Gastos agrupados")

    def test_nine_digit_special_account_takes_the_rule_name(self):
        """401000300 (regla sin socio de 9 dígitos) toma el nombre de su regla."""
        self._ensure_basic_accounts()
        self.assertFalse(self._account_by_code("401000300"))
        wizard = self._wizard_with_files(
            [[1, 100, 20250115, None, "Factura", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "572000001", 0, 0, "Banco", 1000, "D"],
                [1, 2, "401000300", 0, 0, "Factura", 1000, "H"],
            ],
        )
        wizard.action_analyze()
        pending = wizard.pending_account_ids
        self.assertEqual(pending.code, "401000300")
        self.assertEqual(pending.name, "Facturas pendientes de reclamar")
        self.assertFalse(wizard.pending_partner_ids)

    def test_existing_accounts_and_mapped_codes_are_not_pending(self):
        self._ensure_basic_accounts()
        destino = self._ensure_account("629000", "Otros servicios test", "expense")
        self.env["aicia.account.importer.account.mapping"].create(
            {"source_code": "699990123", "target_account_id": destino.id}
        )
        wizard = self._unknown_account_wizard()
        wizard.action_analyze()
        self.assertFalse(wizard.pending_account_ids)

    def test_import_does_not_touch_the_manual_mapping(self):
        count = self.env["aicia.account.importer.account.mapping"].search_count([])
        wizard = self._unknown_account_wizard()
        wizard.action_analyze()
        wizard.pending_account_ids.name = "Gasto especial"
        wizard.action_import()
        self.assertEqual(
            self.env["aicia.account.importer.account.mapping"].search_count([]),
            count,
        )

    def test_analyze_lists_the_supplier_without_partner(self):
        self._ensure_basic_accounts()
        self._ensure_account("400000", "Proveedores", "liability_payable")
        self._ensure_account("600000", "Compras test", "expense")
        wizard = self._wizard_with_files(
            [[1, 100, 20250115, None, "Compra", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "600000001", 0, 0, "Compra", 1000, "D"],
                [1, 2, "400000777", 0, 0, "Proveedor", 1000, "H"],
            ],
        )
        wizard.action_analyze()

        pending = wizard.pending_partner_ids
        self.assertEqual(pending.partner_type, "supplier")
        self.assertEqual(pending.code, "777")
        self.assertEqual(pending.legacy_account_code, "400000777")
        self.assertEqual(pending.line_count, 1)
        self.assertEqual(pending.line_descriptions, "Proveedor")
        self.assertFalse(wizard.pending_account_ids)

    def test_pending_partner_shows_distinct_line_descriptions(self):
        """Hasta tres descripciones distintas, sin repetir, como pista del tercero."""
        self._ensure_basic_accounts()
        self._ensure_account("400000", "Proveedores", "liability_payable")
        self._ensure_account("600000", "Compras test", "expense")
        apuntes, lineas = [], []
        descriptions = [
            "SR.PRIETO/RYANAIR", "SR.PRIETO/RYANAIR", "RYANAIR/VUELO", "", "C", "D"
        ]
        for index, description in enumerate(descriptions, start=1):
            apuntes.append(
                [index, 100 + index, 20250115, None, "Compra", "DOC", 1000, True,
                 False, "R"]
            )
            lineas.append([index, 1, "600000001", 0, 0, "Compra", 1000, "D"])
            lineas.append([index, 2, "400000777", 0, 0, description, 1000, "H"])
        wizard = self._wizard_with_files(apuntes, lineas)
        wizard.action_analyze()

        pending = wizard.pending_partner_ids
        self.assertEqual(pending.line_count, 6)
        self.assertEqual(
            pending.line_descriptions, "SR.PRIETO/RYANAIR | RYANAIR/VUELO | C"
        )

    def test_chosen_partner_gets_the_code_and_the_move_is_imported(self):
        self._ensure_basic_accounts()
        general = self._ensure_account("400000", "Proveedores", "liability_payable")
        self._ensure_account("600000", "Compras test", "expense")
        proveedor = self.env["res.partner"].create({"name": "Proveedor sin código"})
        wizard = self._wizard_with_files(
            [[1, 100, 20250115, None, "Compra", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "600000001", 0, 0, "Compra", 1000, "D"],
                [1, 2, "400000777", 0, 0, "Proveedor", 1000, "H"],
            ],
        )
        wizard.action_analyze()
        wizard.pending_partner_ids.partner_id = proveedor
        wizard.action_import()

        code = self.env["aicia.partner.code"].search(
            [("partner_type", "=", "supplier"), ("code", "=", "777")]
        )
        self.assertEqual(code.partner_id, proveedor)
        move = self._find_move_by_legacy_number("100")
        credit_line = move.line_ids.filtered(lambda line: line.credit > 0)
        self.assertEqual(credit_line.account_id, general)
        self.assertEqual(credit_line.partner_id, proveedor)

    def test_reanalysis_keeps_the_chosen_partner(self):
        self._ensure_basic_accounts()
        self._ensure_account("400000", "Proveedores", "liability_payable")
        self._ensure_account("600000", "Compras test", "expense")
        proveedor = self.env["res.partner"].create({"name": "Proveedor sin código"})
        wizard = self._wizard_with_files(
            [[1, 100, 20250115, None, "Compra", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "600000001", 0, 0, "Compra", 1000, "D"],
                [1, 2, "400000777", 0, 0, "Proveedor", 1000, "H"],
            ],
        )
        wizard.action_analyze()
        wizard.pending_partner_ids.partner_id = proveedor
        wizard.action_analyze()
        self.assertEqual(wizard.pending_partner_ids.partner_id, proveedor)

    def test_wizard_view_has_the_analysis_step(self):
        view = self.env.ref(
            "aicia_account_importer.view_aicia_account_importer_wizard_form"
        )
        self.assertIn("action_analyze", view.arch_db)
        self.assertIn("pending_account_ids", view.arch_db)
        self.assertIn("pending_partner_ids", view.arch_db)
        self.assertNotIn("missing_account_mode", view.arch_db)

    # ── Tests: cuentas sin socio ─────────────────────────────────────────────

    def _no_partner_rule(self, source_code, **vals):
        return self.env["aicia.account.importer.no.partner.account"].create(
            dict({"source_code": source_code}, **vals)
        )

    def test_default_no_partner_rules_cover_the_eleven_accounts(self):
        Rule = self.env["aicia.account.importer.no.partner.account"]
        self.assertEqual(Rule.search_count([]), 11)
        full = Rule.search([("use_full_code", "=", True)]).mapped("source_code")
        self.assertEqual(
            sorted(full), ["401000200", "401000300", "401000400", "618000200"]
        )
        self.assertTrue(Rule.search([("source_code", "=", "430000000")]))

    def test_general_zero_account_has_no_contact_and_no_warning(self):
        """430000000 (cuenta general de clientes): sin contacto, sin aviso, 6 dígitos."""
        self._ensure_basic_accounts()
        general = self._ensure_account("430000", "Clientes", "asset_receivable")
        wizard = self._import(
            [[1, 100, 20250115, None, "Cobro", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "572000001", 0, 0, "Banco", 1000, "D"],
                [1, 2, "430000000", 0, 0, "Clientes", 1000, "H"],
            ],
        )
        self.assertEqual(wizard.total_created, 1)
        self.assertEqual(wizard.total_warnings, 0)
        move = self._find_move_by_legacy_number("100")
        credit_line = move.line_ids.filtered(lambda line: line.credit > 0)
        self.assertEqual(credit_line.account_id, general)
        self.assertFalse(credit_line.partner_id)

    def test_special_account_is_imported_with_nine_digits_and_without_contact(self):
        """618000200 va a 649200 por plantilla y no toma el contacto 200."""
        self._ensure_basic_accounts()
        empleado = self._make_partner("Empleado 200", "200")
        self.assertFalse(self._account_by_code("649200"))

        wizard = self._import(
            [[1, 100, 20250115, None, "Póliza", "DOC", 5000, True, False, "R"]],
            [
                [1, 1, "618000200", 0, 0, "Póliza de seguro", 5000, "D"],
                [1, 2, "572000001", 0, 0, "Banco", 5000, "H"],
            ],
        )

        account = self._account_by_code("649200")
        self.assertTrue(account)
        self.assertEqual(account.name, "PÓLIZA DE SEGURO LA ESTRELLA")
        self.assertFalse(self._account_by_code("618000"))
        self.assertEqual(wizard.total_created, 1)
        self.assertEqual(wizard.total_warnings, 0)
        move = self._find_move_by_legacy_number("100")
        debit_line = move.line_ids.filtered(lambda line: line.debit > 0)
        self.assertEqual(debit_line.account_id, account)
        self.assertNotEqual(debit_line.partner_id, empleado)
        self.assertFalse(debit_line.partner_id)

    def test_special_supplier_account_does_not_take_the_supplier_with_that_code(self):
        self._ensure_basic_accounts()
        special = self._ensure_account("401000200", "Convenio", "liability_payable")
        proveedor = self._make_partner("Proveedor 200", "200", partner_type="supplier")
        self._import(
            [[1, 100, 20250115, None, "Convenio", "DOC", 5000, True, False, "R"]],
            [
                [1, 1, "572000001", 0, 0, "Banco", 5000, "D"],
                [1, 2, "401000200", 0, 0, "Liquidación convenio", 5000, "H"],
            ],
        )
        move = self._find_move_by_legacy_number("100")
        credit_line = move.line_ids.filtered(lambda line: line.credit > 0)
        self.assertEqual(credit_line.account_id, special)
        self.assertNotEqual(credit_line.partner_id, proveedor)

    def test_supplier_subaccount_ignores_recode_rule_and_uses_main_account(self):
        """Una regla de recodificación 400XXX no lleva al proveedor a su subcuenta."""
        self._ensure_basic_accounts()
        general = self._ensure_account("400000", "Proveedores", "liability_payable")
        proveedor = self._make_partner("COSELA, S.L.", "2", partner_type="supplier")
        wizard_model = type(self.env["aicia.account.importer.wizard"])
        with patch.object(
            wizard_model, "_recode_targets", return_value={"400000002": "400100"}
        ):
            self._import(
                [[1, 100, 20250115, None, "Compra", "DOC", 1000, True, False, "R"]],
                [
                    [1, 1, "600000001", 0, 0, "Compra", 1000, "D"],
                    [1, 2, "400000002", 0, 0, "Proveedor", 1000, "H"],
                ],
            )
        move = self._find_move_by_legacy_number("100")
        credit_line = move.line_ids.filtered(lambda line: line.credit > 0)
        self.assertEqual(credit_line.account_id, general)
        self.assertEqual(credit_line.partner_id, proveedor)

    def test_supplier_400_401_and_410_map_to_their_main_accounts(self):
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("400000495"), "400000")
        self.assertEqual(wizard._target_account_code("401000495"), "400000")
        self.assertEqual(wizard._target_account_code("410000495"), "410000")
        self.assertEqual(wizard._target_account_code("430000495"), "430000")
        self.assertEqual(wizard._target_account_code("431000495"), "430000")
        self.assertEqual(wizard._target_account_code("436000495"), "430000")

    def test_partner_resolved_by_legacy_name_when_code_is_missing(self):
        """Sin código AICIA, el socio se busca por el nombre de la cuenta legada."""
        self._ensure_basic_accounts()
        general = self._ensure_account("400000", "Proveedores", "liability_payable")
        proveedor = self._make_partner("cosela, s.l.", partner_type="supplier")
        proveedor.supplier_rank = 1
        self.env["aicia.account.pgc.recode.rule"].create({
            "company_id": self.env.company.id,
            "old_code": "400000777",
            "old_name": "COSELA, S.L.",
            "target_prefix": "400",
        })
        self._import(
            [[1, 100, 20250115, None, "Compra", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "600000001", 0, 0, "Compra", 1000, "D"],
                [1, 2, "400000777", 0, 0, "Proveedor", 1000, "H"],
            ],
        )
        move = self._find_move_by_legacy_number("100")
        credit_line = move.line_ids.filtered(lambda line: line.credit > 0)
        self.assertEqual(credit_line.account_id, general)
        self.assertEqual(credit_line.partner_id, proveedor)

    def test_supplier_without_partner_is_not_imported(self):
        """Sin socio de proveedor no se crea el apunte, ni borrador ni validado."""
        self._ensure_basic_accounts()
        self._ensure_account("400000", "Proveedores", "liability_payable")
        wizard = self._import(
            [[1, 100, 20250115, None, "Compra", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "600000001", 0, 0, "Compra", 1000, "D"],
                [1, 2, "400000777", 0, 0, "Proveedor", 1000, "H"],
            ],
        )
        self.assertFalse(self._find_move_by_legacy_number("100"))
        self.assertEqual(wizard.total_errors, 1)
        self.assertEqual(wizard.total_created, 0)
        self.assertIn("777", wizard.import_log)
        self.assertIn("Proveedor", wizard.import_log)

    def test_customer_without_partner_is_not_imported(self):
        self._ensure_basic_accounts()
        self._ensure_account("430000", "Clientes", "asset_receivable")
        wizard = self._import(
            [[1, 100, 20250115, None, "Cobro", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "572000001", 0, 0, "Banco", 1000, "D"],
                [1, 2, "430000555", 0, 0, "Cliente", 1000, "H"],
            ],
        )
        self.assertFalse(self._find_move_by_legacy_number("100"))
        self.assertEqual(wizard.total_errors, 1)
        self.assertIn("Cliente", wizard.import_log)

    def test_supplier_is_imported_once_its_partner_exists(self):
        """Tras crear el socio, el mismo apunte se importa sin duplicados."""
        self._ensure_basic_accounts()
        general = self._ensure_account("400000", "Proveedores", "liability_payable")
        rows = (
            [[1, 100, 20250115, None, "Compra", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "600000001", 0, 0, "Compra", 1000, "D"],
                [1, 2, "400000777", 0, 0, "Proveedor", 1000, "H"],
            ],
        )
        self._import(*rows)
        self.assertFalse(self._find_move_by_legacy_number("100"))
        proveedor = self._make_partner("Proveedor 777", "777", partner_type="supplier")
        wizard = self._import(*rows)
        move = self._find_move_by_legacy_number("100")
        self.assertTrue(move)
        self.assertEqual(wizard.total_created, 1)
        credit_line = move.line_ids.filtered(lambda line: line.credit > 0)
        self.assertEqual(credit_line.account_id, general)
        self.assertEqual(credit_line.partner_id, proveedor)

    def test_partner_by_legacy_name_ambiguous_creates_a_new_partner(self):
        """Dos socios con el mismo nombre: no se elige ninguno y se crea uno nuevo."""
        self._ensure_basic_accounts()
        self._ensure_account("400000", "Proveedores", "liability_payable")
        for _ in range(2):
            self.env["res.partner"].create({
                "name": "Duplicado SL", "supplier_rank": 1,
            })
        self.env["aicia.account.pgc.recode.rule"].create({
            "company_id": self.env.company.id,
            "old_code": "400000888",
            "old_name": "Duplicado SL",
            "target_prefix": "400",
        })
        existing = self.env["res.partner"].search([("name", "=", "Duplicado SL")])
        wizard = self._import(
            [[1, 100, 20250115, None, "Compra", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "600000001", 0, 0, "Compra", 1000, "D"],
                [1, 2, "400000888", 0, 0, "Proveedor", 1000, "H"],
            ],
        )
        self.assertEqual(wizard.total_created, 1)
        credit_line = self._find_move_by_legacy_number("100").line_ids.filtered(
            lambda line: line.credit > 0
        )
        self.assertNotIn(credit_line.partner_id, existing)
        self.assertEqual(credit_line.partner_id.name, "Duplicado SL")

    def test_special_account_uses_the_existing_nine_digit_account(self):
        self._ensure_basic_accounts()
        existing = self._ensure_account("649200", "Cuenta ya existente", "expense")
        wizard = self._import(
            [[1, 100, 20250115, None, "Póliza", "DOC", 5000, True, False, "R"]],
            [
                [1, 1, "618000200", 0, 0, "Póliza", 5000, "D"],
                [1, 2, "572000001", 0, 0, "Banco", 5000, "H"],
            ],
        )
        self.assertEqual(wizard.total_accounts_created, 0)
        self.assertEqual(len(self._account_by_code("649200")), 1)
        move = self._find_move_by_legacy_number("100")
        self.assertEqual(
            move.line_ids.filtered(lambda line: line.debit > 0).account_id, existing
        )

    def test_special_account_created_once_for_all_its_lines(self):
        self._ensure_basic_accounts()
        wizard = self._import(
            [
                [1, 100, 20250115, None, "Uno", "DOC", 1000, True, False, "R"],
                [2, 101, 20250116, None, "Dos", "DOC", 2000, True, False, "R"],
            ],
            [
                [1, 1, "618000200", 0, 0, "Uno", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Uno", 1000, "H"],
                [2, 1, "618000200", 0, 0, "Dos", 2000, "D"],
                [2, 2, "572000001", 0, 0, "Dos", 2000, "H"],
            ],
        )
        self.assertEqual(wizard.total_accounts_created, 1)
        self.assertEqual(len(self._account_by_code("649200")), 1)

    def test_no_partner_lines_are_reported_in_the_log(self):
        self._ensure_basic_accounts()
        self._ensure_account("430000", "Clientes", "asset_receivable")
        wizard = self._import(
            [[1, 100, 20250115, None, "Cobro", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "572000001", 0, 0, "Banco", 1000, "D"],
                [1, 2, "430000000", 0, 0, "Clientes", 1000, "H"],
            ],
        )
        self.assertIn("cuentas sin socio", wizard.import_log)

    def test_manual_mapping_wins_over_the_nine_digit_rule(self):
        self._ensure_basic_accounts()
        destino = self._ensure_account("629000", "Otros servicios test", "expense")
        self.env["aicia.account.importer.account.mapping"].create(
            {"source_code": "618000200", "target_account_id": destino.id}
        )
        self._import(
            [[1, 100, 20250115, None, "Póliza", "DOC", 5000, True, False, "R"]],
            [
                [1, 1, "618000200", 0, 0, "Póliza", 5000, "D"],
                [1, 2, "572000001", 0, 0, "Banco", 5000, "H"],
            ],
        )
        move = self._find_move_by_legacy_number("100")
        self.assertEqual(
            move.line_ids.filtered(lambda line: line.debit > 0).account_id, destino
        )

    def test_user_rule_by_prefix_removes_the_contact_lookup(self):
        """Una regla de prefijo (611) cubre todas las cuentas que empiezan así."""
        self._ensure_basic_accounts()
        self._ensure_account("611000", "Retenciones test", "expense")
        self._make_partner("Empleado 123", "123")
        self._no_partner_rule("611")
        wizard = self._import(
            [[1, 100, 20250115, None, "Retención", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "611000123", 0, 0, "Retención", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Banco", 1000, "H"],
            ],
        )
        self.assertEqual(wizard.total_warnings, 0)
        move = self._find_move_by_legacy_number("100")
        self.assertFalse(move.line_ids.mapped("partner_id"))
        self.assertEqual(
            move.line_ids.filtered(lambda line: line.debit > 0).account_id.code, "611000"
        )

    def test_more_specific_rule_wins_over_a_prefix_rule(self):
        self._no_partner_rule("611")
        self._no_partner_rule("611000123", use_full_code=True, account_name="Específica")
        wizard = self._make_wizard()
        self.assertEqual(wizard._target_account_code("611000123"), "611000123")
        self.assertEqual(wizard._target_account_code("611000999"), "611000")

    def test_full_code_requires_nine_digit_rule(self):
        with self.assertRaises(ValidationError):
            self._no_partner_rule("611", use_full_code=True)

    def test_rule_source_code_must_be_numeric(self):
        with self.assertRaises(ValidationError):
            self._no_partner_rule("61A000200")
        with self.assertRaises(ValidationError):
            self._no_partner_rule("1234567890")

    def test_rule_source_code_is_unique(self):
        with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"):
            with self.env.cr.savepoint():
                self._no_partner_rule("430000000")

    def test_rule_source_code_is_stripped(self):
        rule = self._no_partner_rule(" 612 000 001 ")
        self.assertEqual(rule.source_code, "612000001")

    def test_rules_view_and_menu_exist(self):
        self.assertTrue(
            self.env.ref("aicia_account_importer.action_aicia_no_partner_account")
        )
        self.assertTrue(
            self.env.ref("aicia_account_importer.menu_aicia_no_partner_account")
        )

    # ── Tests: importación — totales ─────────────────────────────────────────

    def test_import_total_is_sum_of_lines_not_header(self):
        """Importe_Total de cabecera distinto → se usan las líneas, sin borrador."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        wizard = self._import(
            # Cabecera dice 9.999,99 €; las líneas suman 1.576,00 €
            [[1, 100, 20250115, None, "Gasto", "DOC", 999999, True, False, "R"]],
            [
                [1, 1, "610000495", 0, 0, "Gasto", 157600, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 157600, "H"],
            ],
            move_state="posted",
        )

        self.assertEqual(wizard.total_created, 1)
        self.assertEqual(wizard.total_warnings, 0)
        self.assertEqual(wizard.total_errors, 0)
        self.assertEqual(wizard.total_mismatches, 1)  # solo informativo
        self.assertAlmostEqual(wizard.total_debe, 1576.0)
        self.assertAlmostEqual(wizard.total_haber, 1576.0)
        move = self._find_move_by_legacy_number("100")
        self.assertEqual(move.state, "posted")
        self.assertAlmostEqual(sum(move.line_ids.mapped("debit")), 1576.0)
        self.assertAlmostEqual(move.amount_total, 1576.0)
        self.assertIn("9,999.99", wizard.import_log)
        self.assertIn("1,576.00", wizard.import_log)

    def test_import_header_total_matching_lines_has_no_mismatch(self):
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        wizard = self._import(
            [[1, 100, 20250115, None, "Gasto", "DOC", 157600, True, False, "R"]],
            [
                [1, 1, "610000495", 0, 0, "Gasto", 157600, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 157600, "H"],
            ],
            move_state="posted",
        )

        self.assertEqual(wizard.total_mismatches, 0)
        self.assertEqual(wizard.total_created, 1)
        self.assertEqual(self._find_move_by_legacy_number("100").state, "posted")

    def test_header_total_scale_of_2025_is_detected(self):
        """Cabecera en céntimos × 10.000: solo avisa el asiento que no cuadra."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")
        wizard = self._import(
            [
                [1, 100, 20250115, None, "Cuadra", "DOC", 10000000, True, False, "R"],
                [2, 101, 20250116, None, "Descuadre", "DOC", 50000000, 1, 0, "R"],
            ],
            [
                [1, 1, "610000495", 0, 0, "Uno", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Uno", 1000, "H"],
                [2, 1, "610000495", 0, 0, "Dos", 2000, "D"],
                [2, 2, "572000001", 0, 0, "Dos", 2000, "H"],
            ],
        )
        self.assertEqual(wizard.total_mismatches, 1)
        self.assertIn("cabecera 50.00", wizard.import_log)
        self.assertIn("céntimos × 10000", wizard.import_log)

    def test_header_total_scale_defaults_to_cents(self):
        wizard = self._make_wizard()
        apuntes = {1: {"importe_total": 1000}, 2: {"importe_total": None}}
        lineas = {1: [{"cents": 1000, "tipo": "D"}, {"cents": 1000, "tipo": "H"}]}
        self.assertEqual(wizard._apply_header_total_scale(apuntes, lineas), 1)
        self.assertEqual(apuntes[1]["importe_total"], 1000)
        self.assertIsNone(apuntes[2]["importe_total"])

    def test_import_with_invalid_header_total_has_no_mismatch(self):
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        wizard = self._import(
            [[1, 100, 20250115, None, "Gasto", "DOC", "mil", True, False, "R"]],
            [
                [1, 1, "610000495", 0, 0, "Gasto", 5000, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 5000, "H"],
            ],
        )

        self.assertEqual(wizard.total_mismatches, 0)
        self.assertEqual(wizard.total_created, 1)

    def test_import_without_header_total_is_accepted(self):
        """Cabecera sin Importe_Total: no hay comparación posible ni aviso."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        wizard = self._import(
            [[1, 100, 20250115, None, "Gasto", "DOC", None, True, False, "R"]],
            [
                [1, 1, "610000495", 0, 0, "Gasto", 5000, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 5000, "H"],
            ],
        )

        self.assertEqual(wizard.total_mismatches, 0)
        self.assertEqual(wizard.total_created, 1)

    def test_import_totals_add_up_lines_of_all_entries(self):
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        wizard = self._import(
            [
                [1, 100, 20250115, None, "Uno", "DOC", 10000, True, False, "R"],
                [2, 101, 20250116, None, "Dos", "DOC", 25050, True, False, "R"],
            ],
            [
                [1, 1, "610000495", 0, 0, "Uno", 10000, "D"],
                [1, 2, "572000001", 0, 0, "Uno", 10000, "H"],
                [2, 1, "610000495", 0, 0, "Dos", 25050, "D"],
                [2, 2, "572000001", 0, 0, "Dos", 25050, "H"],
            ],
        )

        self.assertEqual(wizard.total_created, 2)
        self.assertAlmostEqual(wizard.total_debe, 350.50)
        self.assertAlmostEqual(wizard.total_haber, 350.50)
        self.assertIn("Totales", wizard.import_log)

    def test_import_converts_cents_to_euros(self):
        """Importe 121000 céntimos → 1210,00 € en la línea del asiento."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        self._import(
            [[2, 200, 20250115, None, "Test euros", "DOC", 121000, True, False, "R"]],
            [
                [2, 1, "610000495", 0, 0, "Test", 121000, "D"],
                [2, 2, "572000001", 0, 0, "Test", 121000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("200")
        self.assertTrue(move)
        debit_line = move.line_ids.filtered(lambda line: line.debit > 0)
        self.assertAlmostEqual(debit_line[0].debit, 1210.0)

    def test_import_unbalanced_entry_is_error(self):
        """Asiento que no cuadra → error en log."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        wizard = self._import(
            [[4, 400, 20250115, None, "Descuadrado", "DOC", 0, True, False, "R"]],
            [
                [4, 1, "610000495", 0, 0, "Test", 100000, "D"],
                [4, 2, "572000001", 0, 0, "Test", 90000, "H"],  # diferencia: 100€
            ],
        )

        self.assertEqual(wizard.total_errors, 1)
        self.assertEqual(wizard.total_created, 0)
        self.assertIn("no cuadra", wizard.import_log)

    def test_import_unbalanced_by_one_cent_is_error(self):
        """Un céntimo de diferencia ya es un descuadre (suma en enteros)."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        wizard = self._import(
            [[4, 400, 20250115, None, "Un céntimo", "DOC", 10001, True, False, "R"]],
            [
                [4, 1, "610000495", 0, 0, "Test", 10001, "D"],
                [4, 2, "572000001", 0, 0, "Test", 10000, "H"],
            ],
        )

        self.assertEqual(wizard.total_errors, 1)
        self.assertFalse(self._find_move_by_legacy_number("400"))
        self.assertIn("no cuadra", wizard.import_log)

    def test_import_invalid_tipo_is_error(self):
        """Tipo_Contable distinto de D/H es un error, no una línea a cero."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        wizard = self._import(
            [[4, 400, 20250115, None, "Tipo malo", "DOC", 1000, True, False, "R"]],
            [
                [4, 1, "610000495", 0, 0, "Test", 1000, "D"],
                [4, 2, "572000001", 0, 0, "Test", 1000, "X"],
            ],
        )

        self.assertEqual(wizard.total_errors, 1)
        self.assertFalse(self._find_move_by_legacy_number("400"))
        self.assertIn("Tipo_Contable", wizard.import_log)

    def test_import_non_numeric_amount_is_error(self):
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        wizard = self._import(
            [[4, 400, 20250115, None, "Importe malo", "DOC", 1000, True, False, "R"]],
            [
                [4, 1, "610000495", 0, 0, "Test", "mil", "D"],
                [4, 2, "572000001", 0, 0, "Test", 1000, "H"],
            ],
        )

        self.assertEqual(wizard.total_errors, 1)
        self.assertIn("Importe no numérico", wizard.import_log)

    # ── Tests: importación — flujo general ───────────────────────────────────

    def test_account_code_numeric_zfill(self):
        """Cuenta como entero en Excel (sin ceros a la izq.) → zfill(9) correcto."""
        self._ensure_account("100000", "Capital test", "equity")
        self._ensure_account("572000", "Bancos test", "asset_cash")

        wizard = self._import(
            [[1, 101, 20250115, None, "Test zfill", "DOC", 50000, True, False, "R"]],
            # Cuenta_Contable como ENTERO: 100000001 y 572000001
            [
                [1, 1, 100000001, 0, 0, "Capital", 50000, "H"],
                [1, 2, 572000001, 0, 0, "Banco", 50000, "D"],
            ],
        )

        self.assertEqual(wizard.total_errors, 0)
        self.assertEqual(wizard.total_created, 1)

    def test_numero_apunte_float_no_dot_zero(self):
        """Numero_Apunte como float en Excel → se convierte a int (sin '.0')."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        self._import(
            [[2, 102.0, 20250115, None, "Test float ref", "DOC", 30000, True, False, "R"]],
            [
                [2, 1, "610000495", 0, 0, "Test", 30000, "D"],
                [2, 2, "572000001", 0, 0, "Test", 30000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("102")
        self.assertTrue(move, "El asiento debe tener ref='102', no '102.0'")

    def test_import_skips_duplicate(self):
        """Reimportar el mismo Numero_Apunte → se omite."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")
        apuntes = [[3, 300, 20250115, None, "Duplicado", "DOC", 50000, True, False, "R"]]
        lineas = [
            [3, 1, "610000495", 0, 0, "Test", 50000, "D"],
            [3, 2, "572000001", 0, 0, "Test", 50000, "H"],
        ]

        self._import(apuntes, lineas)
        second = self._import(apuntes, lineas)

        self.assertEqual(second.total_skipped, 1)
        self.assertEqual(second.total_created, 0)

    def test_import_numero_asiento_aicia_is_idempotent_reference(self):
        """Reimportar no duplica: la referencia cruzada apunta a un único asiento."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")
        apuntes = [[41, 4100, 20250115, None, "Dup ref", "DOC", 30000, True, False, "R"]]
        lineas = [
            [41, 1, "610000495", 0, 0, "Test", 30000, "D"],
            [41, 2, "572000001", 0, 0, "Test", 30000, "H"],
        ]

        self._import(apuntes, lineas)
        self._import(apuntes, lineas)

        moves = self.env["account.move"].search(
            [("numero_asiento_aicia", "=", "4100")]
        )
        self.assertEqual(len(moves), 1, "No debe duplicarse el asiento reimportado")

    def test_import_skips_anulados(self):
        """Asientos anulados se omiten cuando skip_anulados=True."""
        wizard = self._wizard_with_files(
            [[5, 500, 20250115, None, "Anulado", "DOC", 0, True, True, "R"]],
            [
                [5, 1, "610000495", 0, 0, "Test", 10000, "D"],
                [5, 2, "572000001", 0, 0, "Test", 10000, "H"],
            ],
        )
        with self.assertRaises(UserError):
            # No hay asientos válidos → UserError del _parse_apuntes
            wizard.action_import()

    def test_import_skips_not_validated(self):
        """Asientos con Validado=False no se importan."""
        wizard = self._wizard_with_files(
            [[6, 600, 20250115, None, "No validado", "DOC", 0, False, False, "R"]],
            [[6, 1, "610000495", 0, 0, "Test", 10000, "D"]],
        )
        with self.assertRaises(UserError):
            wizard.action_import()

    def test_import_reads_sheets_by_header_when_renamed(self):
        """Si las hojas no se llaman Apuntes y Lineas_Apunte, se buscan por cabecera."""
        self._ensure_basic_accounts()
        wizard = self._wizard_with_book({
            "Resumen": (["Total", "Valor"], [["Asientos", 1]]),
            "Cabeceras": (
                APUNTES_HEADER,
                [[5, 510, 20250115, None, "Renombrada", "DOC", 0, 1, 0, "R"]],
            ),
            "Detalle": (
                LINEAS_HEADER,
                [
                    [5, 1, "610000495", 0, 0, "Test", 10000, "D"],
                    [5, 2, "572000001", 0, 0, "Test", 10000, "H"],
                ],
            ),
        })
        wizard.action_import()
        self.assertTrue(self._find_move_by_legacy_number("510"))

    def test_import_reads_columns_by_header_name(self):
        """Las columnas se localizan por cabecera aunque cambie su orden."""
        self._ensure_basic_accounts()
        wizard = self._wizard_with_book({
            "Apuntes": (
                [
                    "ID_Apunte", "Numero_Apunte", "Fecha_Contable",
                    "Fecha_Introduccion", "Importe_Total", "Validado", "Anulado",
                    "Descripcion", "Numero_Documento", "Clase_Apunte",
                ],
                [[11, 1100, 20250115, None, 0, True, False, "Orden nuevo", "DOC", "R"]],
            ),
            "Lineas_Apunte": (
                [
                    "ID_Apunte", "ID_Linea", "ID_Departamento", "ID_Proyecto",
                    "Importe", "Cuenta_Contable", "Descripcion", "Tipo_Contable",
                ],
                [
                    [11, 1, 0, 0, 10000, "610000495", "Test", "D"],
                    [11, 2, 0, 0, 10000, "572000001", "Test", "H"],
                ],
            ),
        })
        wizard.action_import()
        move = self._find_move_by_legacy_number("1100")
        self.assertTrue(move)
        self.assertEqual(move.ref, "Orden nuevo")

    def test_missing_column_error_names_it(self):
        """Si falta una columna obligatoria, el error indica cuál."""
        wizard = self._wizard_with_book({
            "Apuntes": (
                [
                    "ID_Apunte", "Numero_Apunte", "Fecha_Contable", "Descripcion",
                    "Numero_Documento", "Importe_Total", "Anulado", "Clase_Apunte",
                ],
                [[12, 1200, 20250115, "Sin validado", "DOC", 0, False, "R"]],
            ),
            "Lineas_Apunte": (LINEAS_HEADER, []),
        })
        with self.assertRaisesRegex(UserError, "Validado"):
            wizard.action_import()

    def test_import_accepts_textual_flags(self):
        """Validado y Anulado en texto (VERDADERO/FALSO, 0/1) se interpretan bien."""
        self._ensure_basic_accounts()
        apuntes_rows = [
            [7, 700, 20250115, None, "Texto", "DOC", 0, "VERDADERO", "FALSO", "R"],
            [8, 800, 20250115, None, "No validado", "DOC", 0, "0", "FALSO", "R"],
        ]
        lineas_rows = [
            [7, 1, "610000495", 0, 0, "Test", 10000, "D"],
            [7, 2, "572000001", 0, 0, "Test", 10000, "H"],
            [8, 1, "610000495", 0, 0, "Test", 10000, "D"],
            [8, 2, "572000001", 0, 0, "Test", 10000, "H"],
        ]
        self._import(apuntes_rows, lineas_rows, skip_anulados=True)
        self.assertTrue(self._find_move_by_legacy_number("700"))
        self.assertFalse(self._find_move_by_legacy_number("800"))

    def test_no_valid_entries_error_names_sheet(self):
        """El error indica la hoja leída y cuántas filas tenían ID_Apunte."""
        wizard = self._wizard_with_files(
            [[9, 900, 20250115, None, "No validado", "DOC", 0, 0, 0, "R"]], []
        )
        with self.assertRaisesRegex(
            UserError, "Hoja leída: 'Apuntes'.*filas con ID_Apunte: 1"
        ):
            wizard.action_import()

    def test_import_no_lines_for_entry_is_error(self):
        """Asiento válido sin líneas en Lineas_Apunte → error en log."""
        wizard = self._import(
            [[7, 700, 20250115, None, "Sin líneas", "DOC", 0, True, False, "R"]],
            [],
        )

        self.assertEqual(wizard.total_errors, 1)
        self.assertEqual(wizard.total_created, 0)

    def test_import_posted_state(self):
        """move_state='posted' → asiento confirmado si no hay avisos."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        self._import(
            [[8, 800, 20250201, None, "Posted test", "DOC", 80000, True, False, "R"]],
            [
                [8, 1, "610000495", 0, 0, "Test", 80000, "D"],
                [8, 2, "572000001", 0, 0, "Test", 80000, "H"],
            ],
            move_state="posted",
        )

        move = self._find_move_by_legacy_number("800")
        self.assertEqual(move.state, "posted")

    def test_import_puts_entry_name_in_ref_and_leaves_name_for_sequence(self):
        """El texto visible va a ref y el nombre Odoo queda en '/' para la serie."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        self._import(
            [[30, 3000, 20250115, None, "Venta visible en referencia", "DOC-3000", 121000, True, False, "R"]],
            [
                [30, 1, "610000495", 0, 0, "Gasto", 121000, "D"],
                [30, 2, "572000001", 0, 0, "Pago", 121000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("3000")
        self.assertTrue(move)
        self.assertEqual(move.ref, "Venta visible en referencia")
        self.assertEqual(move.name, "/")

    def test_import_stores_numero_asiento_aicia(self):
        """El Numero_Apunte del legado se guarda en numero_asiento_aicia."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        self._import(
            [[40, 4000, 20250115, None, "Ref cruzada", "DOC", 30000, True, False, "R"]],
            [
                [40, 1, "610000495", 0, 0, "Test", 30000, "D"],
                [40, 2, "572000001", 0, 0, "Test", 30000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("4000")
        self.assertTrue(move, "El asiento debe localizarse por numero_asiento_aicia")
        self.assertEqual(move.numero_asiento_aicia, "4000")

    def test_import_log_html_generated(self):
        """Tras importar, import_log contiene HTML con el resumen y los totales."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")

        wizard = self._import(
            [[9, 900, 20250301, None, "Log test", "DOC", 30000, True, False, "R"]],
            [
                [9, 1, "610000495", 0, 0, "Test", 30000, "D"],
                [9, 2, "572000001", 0, 0, "Test", 30000, "H"],
            ],
        )

        self.assertIn("Resumen", wizard.import_log)
        self.assertIn("creados", wizard.import_log)
        self.assertIn("Totales", wizard.import_log)

    def test_import_continues_after_a_database_error_in_one_entry(self):
        """Un error de BD en un asiento no aborta la transacción de los demás."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")
        Move = type(self.env["account.move"])
        original_create = Move.create
        calls = {"n": 0}

        def flaky_create(model, vals):
            calls["n"] += 1
            if calls["n"] == 1:
                model.env.cr.execute("SELECT 1/0")
            return original_create(model, vals)

        with patch.object(Move, "create", flaky_create), mute_logger("odoo.sql_db"):
            wizard = self._import(
                [
                    [1, 100, 20250115, None, "Falla", "DOC", 1000, True, False, "R"],
                    [2, 101, 20250116, None, "Funciona", "DOC", 2000, True, False, "R"],
                ],
                [
                    [1, 1, "610000495", 0, 0, "Uno", 1000, "D"],
                    [1, 2, "572000001", 0, 0, "Uno", 1000, "H"],
                    [2, 1, "610000495", 0, 0, "Dos", 2000, "D"],
                    [2, 2, "572000001", 0, 0, "Dos", 2000, "H"],
                ],
            )

        self.assertEqual(wizard.total_errors, 1)
        self.assertEqual(wizard.total_created, 1)
        self.assertFalse(self._find_move_by_legacy_number("100"))
        self.assertTrue(self._find_move_by_legacy_number("101"))

    # ── Tests: diario ─────────────────────────────────────────────────────────

    def test_import_nomina_entry_goes_to_general_journal(self):
        """Numero_Documento 'NO-…' → diario misceláneo."""
        self._ensure_basic_accounts()
        self._ensure_account("640000", "Sueldos y salarios", "expense")
        self._ensure_account("465000", "Remuneraciones pendientes", "liability_current")
        self._make_partner("Contacto 495", "495")

        self._import(
            [[1, 100, 20250115, None, "Nómina", "NO-001", 1000, True, False, "R"]],
            [
                [1, 1, "610000495", 0, 0, "Nómina", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 1000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("100")
        self.assertEqual(move.journal_id.type, "general")

    def test_import_customer_entry_goes_to_sale_journal(self):
        self._ensure_basic_accounts()
        self._ensure_account("430000", "Clientes", "asset_receivable")
        self._make_partner("Cliente 3604", "3604", partner_type="customer")

        self._import(
            [[1, 100, 20250115, None, "Cobro", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "572000001", 0, 0, "Banco", 1000, "D"],
                [1, 2, "430003604", 0, 0, "Cliente", 1000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("100")
        self.assertEqual(move.journal_id.type, "sale")

    # ── Tests: proyecto analítico ────────────────────────────────────────────

    def test_import_project_zero_assigns_aicia_analytic(self):
        """ID_Proyecto=0 asigna la cuenta analítica [0] AICIA (0 no es 'sin proyecto')."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")
        analytic = self._ensure_analytic_account("0", "AICIA")

        self._import(
            [[42, 4200, 20250115, None, "Proyecto 0", "DOC", 30000, True, False, "R"]],
            [
                [42, 1, "610000495", 0, 0, "Test", 30000, "D"],
                [42, 2, "572000001", 0, 0, "Test", 30000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("4200")
        self.assertTrue(move)
        for line in move.line_ids:
            self.assertEqual(
                line.analytic_distribution,
                {str(analytic.id): 100.0},
                "Toda línea con ID_Proyecto=0 debe imputarse al proyecto AICIA",
            )

    def test_import_project_empty_leaves_no_analytic(self):
        """Celda ID_Proyecto vacía (None) → sin distribución analítica."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")
        self._ensure_analytic_account("0", "AICIA")

        self._import(
            [[43, 4300, 20250115, None, "Sin proyecto", "DOC", 30000, True, False, "R"]],
            [
                [43, 1, "610000495", 0, None, "Test", 30000, "D"],
                [43, 2, "572000001", 0, None, "Test", 30000, "H"],
            ],
        )

        move = self._find_move_by_legacy_number("4300")
        self.assertTrue(move)
        for line in move.line_ids:
            self.assertFalse(
                line.analytic_distribution,
                "Sin ID_Proyecto no debe asignarse distribución analítica",
            )

    # ── Tests: hojas opcionales del libro de datos ──────────────────────────

    def _supplier_entry(self, supplier_account="400000777"):
        return (
            [[1, 100, 20260115, None, "Compra", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "600000001", 0, 0, "Compra", 1000, "D"],
                [1, 2, supplier_account, 0, 0, "Proveedor", 1000, "H"],
            ],
        )

    def test_plan_contable_name_creates_the_missing_supplier(self):
        """Proveedor sin socio: se crea con el nombre del Plan_Contable y su código."""
        self._ensure_basic_accounts()
        general = self._ensure_account("400000", "Proveedores", "liability_payable")
        self._ensure_account("600000", "Compras test", "expense")
        plan = {
            "Plan_Contable": (PLAN_HEADER, [["400000777", "NUEVO PROVEEDOR SL", 9]])
        }

        wizard = self._import(*self._supplier_entry(), extra_sheets=plan)

        self.assertEqual(wizard.total_created, 1)
        credit_line = self._find_move_by_legacy_number("100").line_ids.filtered(
            lambda line: line.credit > 0
        )
        partner = credit_line.partner_id
        self.assertEqual(credit_line.account_id, general)
        self.assertEqual(partner.name, "NUEVO PROVEEDOR SL")
        self.assertEqual(partner.supplier_rank, 1)
        self.assertEqual(
            wizard._resolve_partner_by_aicia_code("777", "supplier"), partner
        )
        self.assertIn("proveedores o clientes creados", wizard.import_log)

    def test_plan_contable_name_finds_the_existing_customer(self):
        """Cliente con ese nombre: se usa y no se crea otro."""
        self._ensure_basic_accounts()
        self._ensure_account("430000", "Clientes", "asset_receivable")
        cliente = self.env["res.partner"].create(
            {"name": "Cliente Conocido SA", "customer_rank": 1}
        )
        before = self.env["res.partner"].search_count([])
        plan = {
            "Plan_Contable": (PLAN_HEADER, [["430000555", "CLIENTE CONOCIDO SA", 9]])
        }

        self._import(
            [[1, 100, 20260115, None, "Cobro", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "572000001", 0, 0, "Banco", 1000, "D"],
                [1, 2, "430000555", 0, 0, "Cliente", 1000, "H"],
            ],
            extra_sheets=plan,
        )

        self.assertEqual(self.env["res.partner"].search_count([]), before)
        credit_line = self._find_move_by_legacy_number("100").line_ids.filtered(
            lambda line: line.credit > 0
        )
        self.assertEqual(credit_line.partner_id, cliente)

    def test_analysis_proposes_the_plan_contable_name(self):
        self._ensure_basic_accounts()
        self._ensure_account("400000", "Proveedores", "liability_payable")
        self._ensure_account("600000", "Compras test", "expense")
        plan = {
            "Plan_Contable": (PLAN_HEADER, [["400000777", "NUEVO PROVEEDOR SL", 9]])
        }
        wizard = self._wizard_with_files(*self._supplier_entry(), extra_sheets=plan)

        wizard.action_analyze()
        wizard.pending_partner_ids.new_partner_name = "Nombre corregido"
        wizard.action_analyze()

        self.assertEqual(
            wizard.pending_partner_ids.new_partner_name, "Nombre corregido"
        )

    def test_plan_contable_reads_only_supplier_and_customer_accounts(self):
        wizard = self._make_wizard()
        content = self._make_book({
            "Plan_Contable": (
                PLAN_HEADER,
                [
                    ["400", "PROVEEDORES", 3],
                    ["400000002", "COSELA, S.L.", 9],
                    ["430000006", "INERCO, S.A.", 9],
                    ["610000004", "SGB EMPLEADO", 9],
                    ["436000013", "", 9],
                ],
            ),
        })
        wb = wizard._open_workbook(content, "Datos2026.xlsx")
        self.assertEqual(
            wizard._parse_partner_names(wb["Plan_Contable"]),
            {"400000002": "COSELA, S.L.", "430000006": "INERCO, S.A."},
        )

    def test_personal_sheet_loads_the_employee_codes(self):
        """La hoja Personal asigna el código AICIA al contacto con ese NIF."""
        self._ensure_basic_accounts()
        persona = self.env["res.partner"].create(
            {"name": "PEREZ LOPEZ, ANA", "vat": "12345678Z"}
        )
        personal = {
            "Personal": (PERSONAL_HEADER, [[77, "PEREZ LOPEZ, ANA", "12345678Z"]])
        }

        wizard = self._import(
            [[1, 100, 20260115, None, "Gasto", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "610000077", 0, 0, "Gasto", 1000, "D"],
                [1, 2, "572000001", 0, 0, "Pago", 1000, "H"],
            ],
            extra_sheets=personal,
        )

        self.assertEqual(wizard.total_warnings, 0)
        debit_line = self._find_move_by_legacy_number("100").line_ids.filtered(
            lambda line: line.debit > 0
        )
        self.assertEqual(debit_line.partner_id, persona)
        self.assertIn("Hoja Personal: 1 códigos de empleado creados", wizard.import_log)

    def test_projects_sheet_creates_only_the_missing_analytic_accounts(self):
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")
        existing = self._ensure_analytic_account("9900", "Nombre en Odoo")
        projects = {
            "Proyectos": (
                PROYECTOS_HEADER,
                [
                    [0, 9900, "NOMBRE EN EL LEGADO"],
                    [3, 9901, "PROYECTO NUEVO"],
                    [4, 9901, "FILA REPETIDA"],
                    [5, 9902, None],
                ],
            )
        }

        wizard = self._import(
            [[1, 100, 20260115, None, "Gasto", "DOC", 1000, True, False, "R"]],
            [
                [1, 1, "610000495", 3, 9901, "Gasto", 1000, "D"],
                [1, 2, "572000001", 0, 9900, "Pago", 1000, "H"],
            ],
            extra_sheets=projects,
        )

        Analytic = self.env["account.analytic.account"]
        created = Analytic.search([("code", "=", "9901")])
        self.assertEqual(created.name, "PROYECTO NUEVO")
        self.assertEqual(Analytic.search([("code", "=", "9902")]).name, "Proyecto 9902")
        self.assertEqual(existing.name, "Nombre en Odoo")
        debit_line = self._find_move_by_legacy_number("100").line_ids.filtered(
            lambda line: line.debit > 0
        )
        self.assertEqual(debit_line.analytic_distribution, {str(created.id): 100.0})
        self.assertEqual(wizard.total_project_differences, 0)

    def test_load_projects_without_any_plan_raises(self):
        wizard = self._make_wizard()
        with patch.object(
            type(self.env["account.analytic.plan"]),
            "search",
            return_value=self.env["account.analytic.plan"],
        ), patch.object(
            type(self.env["account.analytic.account"]),
            "search",
            return_value=self.env["account.analytic.account"],
        ):
            with self.assertRaisesRegex(UserError, "plan analítico"):
                wizard._load_projects({"9903": {"name": "Sin plan"}})

    # ── Tests: cuadre por proyecto ───────────────────────────────────────────

    def test_project_without_analytic_account_appears_in_the_balance_check(self):
        """Un proyecto sin cuenta analítica no cuadra: se lista con su motivo."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")
        self._ensure_analytic_account("9910", "Proyecto con cuenta")

        wizard = self._import(
            [[1, 100, 20260115, None, "Gasto", "DOC", 1500, True, False, "R"]],
            [
                [1, 1, "610000495", 0, 9910, "Gasto", 1000, "D"],
                [1, 2, "610000495", 0, 9911, "Gasto", 500, "D"],
                [1, 3, "572000001", 0, 9910, "Pago", 1500, "H"],
            ],
        )

        self.assertEqual(wizard.total_project_differences, 1)
        self.assertIn("9911", wizard.import_log)
        self.assertIn("Sin cuenta analítica con ese código", wizard.import_log)

    def test_project_balance_splits_results_and_balance_sheet(self):
        wizard = self._make_wizard()
        lineas = {
            1: [
                {"cuenta": "610000495", "tipo": "D", "cents": 1000, "id_proyecto": 7},
                {"cuenta": "572000001", "tipo": "H", "cents": 1000, "id_proyecto": 7},
                {"cuenta": "700000001", "tipo": "H", "cents": 50, "id_proyecto": None},
            ]
        }
        apuntes = {1: {"numero": 999, "fecha": date(2026, 1, 15)}}
        check = wizard._check_project_balances(apuntes, lineas, {"7": "Siete"})
        self.assertEqual(check["projects"], 1)
        diff = check["differences"][0]
        self.assertEqual(diff["name"], "Siete")
        self.assertEqual(diff["excel"], [10.0, -10.0])
        self.assertEqual(diff["odoo"], [0.0, 0.0])

    def test_project_with_two_analytic_accounts_gives_its_reason(self):
        wizard = self._make_wizard()
        lineas = {
            1: [{"cuenta": "610000495", "tipo": "D", "cents": 1000, "id_proyecto": 0}]
        }
        apuntes = {1: {"numero": 998, "fecha": date(2026, 1, 15)}}
        with patch.object(
            type(wizard),
            "_odoo_project_balances",
            return_value=({}, {"0": 2}),
        ):
            check = wizard._check_project_balances(apuntes, lineas)
        self.assertEqual(
            check["differences"][0]["reason"],
            "Varias cuentas analíticas con ese código",
        )

    def test_project_balance_html_lists_only_the_first_samples(self):
        wizard = self._make_wizard()
        differences = [
            {
                "code": str(code),
                "name": "",
                "excel": [1.0, 0.0],
                "odoo": [0.0, 0.0],
                "reason": "Motivo",
            }
            for code in range(3)
        ]
        with patch(
            "odoo.addons.aicia_account_importer.wizard."
            "aicia_account_importer_wizard.PROJECT_BALANCE_SAMPLES",
            2,
        ):
            html = wizard._project_balance_html(
                {"projects": 3, "differences": differences}
            )
        self.assertIn("3 de 3 proyectos", html)
        self.assertIn("1 proyectos más", html)

    def test_same_entry_number_in_another_year_is_imported(self):
        """El legado numera desde 1 cada año: el Nº 100 de 2026 no es el de 2025."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")
        lineas = [
            [1, 1, "610000495", 0, 0, "Gasto", 1000, "D"],
            [1, 2, "572000001", 0, 0, "Pago", 1000, "H"],
        ]
        self._import(
            [[1, 100, 20250115, None, "2025", "DOC", 1000, True, False, "R"]], lineas
        )
        wizard = self._import(
            [[1, 100, 20260115, None, "2026", "DOC", 1000, True, False, "R"]], lineas
        )
        repeated = self._import(
            [[1, 100, 20260320, None, "2026 otra vez", "DOC", 1000, True, False, "R"]],
            lineas,
        )

        self.assertEqual(wizard.total_created, 1)
        self.assertEqual(repeated.total_skipped, 1)
        moves = self.env["account.move"].search([("numero_asiento_aicia", "=", "100")])
        self.assertEqual(sorted(move.date.year for move in moves), [2025, 2026])

    # ── Importación por lotes en segundo plano ────────────────────────────────

    WIZARD_MODULE = (
        "odoo.addons.aicia_account_importer.wizard.aicia_account_importer_wizard"
    )

    def _batch_book_rows(self):
        """Tres asientos con líneas, uno sin líneas y uno de nómina."""
        self._ensure_basic_accounts()
        self._make_partner("Contacto 495", "495")
        apuntes_rows = [
            [1, 101, 20260115, None, "Primero", "DOC1", 1000, True, False, "R"],
            [2, 102, 20260116, None, "Segundo", "DOC2", 2000, True, False, "R"],
            [3, 103, 20260117, None, "Sin líneas", "DOC3", 0, True, False, "R"],
            [4, 104, 20260118, None, "Cuarto", "DOC4", 4000, True, False, "R"],
        ]
        lineas_rows = [
            [1, 1, "610000495", 0, 0, "Gasto 1", 1000, "D"],
            [1, 2, "572000001", 0, 0, "Pago 1", 1000, "H"],
            [2, 1, "610000495", 0, 0, "Gasto 2", 2000, "D"],
            [2, 2, "572000001", 0, 0, "Pago 2", 2000, "H"],
            [4, 1, "610000495", 0, 0, "Gasto 4", 3000, "D"],
            [4, 2, "572000001", 0, 0, "Pago 4", 3000, "H"],
        ]
        return apuntes_rows, lineas_rows

    def _run_cron_step(self):
        """Una vuelta del cron; devuelve los argumentos de _commit_progress."""
        Cron = self.env.registry["ir.cron"]
        with patch.object(Cron, "_commit_progress", autospec=True) as progress:
            self.env["aicia.account.importer.wizard"]._cron_import_batches()
        progress.assert_called_once()
        return progress.call_args

    def test_large_book_is_imported_in_background_batches(self):
        """Por encima del límite, Importar deja el trabajo al cron, que va por lotes."""
        apuntes_rows, lineas_rows = self._batch_book_rows()
        cron = self.env.ref(
            "aicia_account_importer.ir_cron_aicia_account_importer_batches"
        )
        Trigger = self.env["ir.cron.trigger"]
        triggers_before = Trigger.search_count([("cron_id", "=", cron.id)])
        wizard = self._wizard_with_book(self._book_sheets(apuntes_rows, lineas_rows))
        Wizard = self.env.registry["aicia.account.importer.wizard"]
        with (
            patch(f"{self.WIZARD_MODULE}.IMPORT_INLINE_MAX_MOVES", 2),
            patch(f"{self.WIZARD_MODULE}.IMPORT_BATCH_SIZE", 3),
            patch.object(Wizard, "_notify_import_user", autospec=True) as notify,
        ):
            action = wizard.action_import()
            self.assertEqual(action["res_id"], wizard.id)
            self.assertEqual(wizard.state, "importing")
            self.assertEqual(wizard.import_moves_total, 4)
            self.assertEqual(wizard.import_moves_done, 0)
            self.assertTrue(wizard.import_payload)
            self.assertFalse(self._find_move_by_legacy_number("101"))
            self.assertEqual(
                Trigger.search_count([("cron_id", "=", cron.id)]), triggers_before + 1
            )
            self.assertEqual(wizard._import_steps_left(), 3)

            first = self._run_cron_step()
            self.assertEqual(first.kwargs, {"processed": 1, "remaining": 2})
            self.assertEqual(wizard.import_moves_done, 3)
            self.assertTrue(self._find_move_by_legacy_number("102"))
            self.assertFalse(self._find_move_by_legacy_number("104"))

            second = self._run_cron_step()
            self.assertEqual(second.kwargs, {"processed": 1, "remaining": 1})
            self.assertEqual(wizard.import_moves_done, 4)
            self.assertEqual(wizard.state, "importing")

            last = self._run_cron_step()
            self.assertEqual(last.kwargs, {"processed": 1, "remaining": 0})

        self.assertEqual(wizard.state, "done")
        self.assertEqual(wizard.total_created, 3)
        self.assertEqual(wizard.total_errors, 1)
        self.assertEqual(wizard.total_debe, 60.0)
        self.assertEqual(wizard.total_haber, 60.0)
        self.assertEqual(wizard.total_mismatches, 1)
        self.assertFalse(wizard.import_payload)
        self.assertFalse(wizard.import_progress)
        self.assertFalse(wizard.batch_log_ids)
        self.assertIn("Procesando asiento 4/4", wizard.import_log)
        self.assertIn(
            "Asiento ID=3 (Nº 103) no tiene líneas contables", wizard.import_log
        )
        self.assertIn("IDs encontrados en Lineas_Apunte: [1, 2, 4]", wizard.import_log)
        self.assertIn("Importación finalizada: 3 creados", wizard.import_log)
        self.assertEqual(
            self._find_move_by_legacy_number("104").create_uid, wizard.create_uid
        )
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[1], "Importación AICIA terminada")
        self.assertEqual(notify.call_args.args[3], "warning")

    def test_background_import_matches_inline_import(self):
        """Por lotes o de una vez, el resultado y el log son los mismos."""
        apuntes_rows, lineas_rows = self._batch_book_rows()
        inline = self._import(apuntes_rows, lineas_rows)
        self.env["account.move"].search(
            [("numero_asiento_aicia", "in", ["101", "102", "104"])]
        ).unlink()

        batched = self._wizard_with_book(self._book_sheets(apuntes_rows, lineas_rows))
        Wizard = self.env.registry["aicia.account.importer.wizard"]
        with (
            patch(f"{self.WIZARD_MODULE}.IMPORT_INLINE_MAX_MOVES", 0),
            patch(f"{self.WIZARD_MODULE}.IMPORT_BATCH_SIZE", 1),
            patch.object(Wizard, "_notify_import_user", autospec=True),
        ):
            batched.action_import()
            for _step in range(batched._import_steps_left()):
                self._run_cron_step()

        fields_to_compare = [
            "state", "total_created", "total_skipped", "total_errors",
            "total_warnings", "total_mismatches", "total_project_differences",
            "total_debe", "total_haber",
        ]
        self.assertEqual(
            batched.read(fields_to_compare)[0] | {"id": 0},
            inline.read(fields_to_compare)[0] | {"id": 0},
        )
        self.assertEqual(
            batched.import_log.count("Procesando asiento"),
            inline.import_log.count("Procesando asiento"),
        )

    def test_small_book_is_imported_in_the_same_request(self):
        """Hasta el límite, Importar termina en la misma petición, sin cron."""
        apuntes_rows, lineas_rows = self._batch_book_rows()
        with patch(f"{self.WIZARD_MODULE}.IMPORT_BATCH_SIZE", 1):
            wizard = self._import(apuntes_rows, lineas_rows)
        self.assertEqual(wizard.state, "done")
        self.assertEqual(wizard.total_created, 3)
        self.assertFalse(wizard.batch_log_ids)

    def test_cron_without_pending_imports_reports_nothing_left(self):
        """Sin importaciones en marcha, el cron informa de que no queda nada."""
        call = self._run_cron_step()
        self.assertEqual(call.kwargs, {"remaining": 0})

    def test_cron_failure_stops_the_import_and_notifies(self):
        """Un error inesperado deja el wizard en Fallida, con el motivo y avisando."""
        apuntes_rows, lineas_rows = self._batch_book_rows()
        wizard = self._wizard_with_book(self._book_sheets(apuntes_rows, lineas_rows))
        Wizard = self.env.registry["aicia.account.importer.wizard"]
        with (
            patch(f"{self.WIZARD_MODULE}.IMPORT_INLINE_MAX_MOVES", 0),
            patch.object(
                Wizard, "_import_batch", side_effect=ValueError("disco lleno")
            ),
            patch.object(Wizard, "_notify_import_user", autospec=True) as notify,
            mute_logger(self.WIZARD_MODULE),
        ):
            wizard.action_import()
            call = self._run_cron_step()

        self.assertEqual(call.kwargs, {"processed": 1, "remaining": 0})
        self.assertEqual(wizard.state, "failed")
        self.assertIn("disco lleno", wizard.import_log)
        self.assertIn("tras 0 de 4 asientos", wizard.import_log)
        self.assertFalse(wizard.import_payload)
        self.assertFalse(wizard.batch_log_ids)
        self.assertEqual(notify.call_args.args[3], "danger")

    def test_import_refused_while_another_import_is_running(self):
        """No se lanza una importación mientras otra sigue en segundo plano."""
        self._make_wizard().write(
            {"state": "importing", "import_moves_total": 10, "import_moves_done": 4}
        )
        wizard = self._wizard_with_book(self._book_sheets(*self._batch_book_rows()))
        with self.assertRaisesRegex(UserError, "4 de 10 asientos"):
            wizard.action_import()

    def test_refresh_reopens_the_wizard(self):
        wizard = self._make_wizard()
        self.assertEqual(wizard.action_refresh_import()["res_id"], wizard.id)

    def test_batch_logs_are_not_vacuumed_while_importing(self):
        """Los lotes se borran con su wizard, no por antigüedad."""
        wizard = self._make_wizard()
        batch = self.env["aicia.account.importer.batch.log"].create(
            {"wizard_id": wizard.id}
        )
        self.assertFalse(batch._transient_clean_rows_older_than(0))
        self.assertTrue(batch.exists())
        wizard.unlink()
        self.assertFalse(batch.exists())
