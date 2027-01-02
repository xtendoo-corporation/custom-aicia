# Copyright 2026 Xtendoo - https://www.xtendoo.es/
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

"""Tests de la carga de proyectos del libro de datos en las cuentas analíticas.

Cubren las hojas Proyectos, Proyectos_Personal y Proyectos_Memorias:
  - Importes de céntimos a euros y fechas AAAAMMDD.
  - Las cuentas nuevas llevan nombre, convenio y observaciones; en las que ya
    existen solo se actualizan fechas, importes y memoria.
  - El proyecto general (código 0) no se toca.
  - El responsable sale del jefe de Proyectos_Personal, con su desempate.
  - Una segunda carga con los mismos datos no modifica nada.
"""

from base64 import b64encode
from datetime import date
from io import BytesIO

from odoo.tests.common import TransactionCase

from .test_aicia_account_importer_wizard import APUNTES_HEADER, LINEAS_HEADER

PROYECTOS_HEADER = [
    "ID_Departamento", "ID_Proyecto", "Nombre", "Jefe_Proyecto",
    "Sujeto_Convenio", "Presupuesto", "Tope_Ingresos", "Material_Fungible",
    "Material_Inventariable", "Personal_SConvenio", "Otras_Colaboraciones",
    "Desplazamientos", "Otros_Gastos", "Retenciones", "Fecha_Alta",
    "Fecha_Baja", "Observaciones",
]
PERSONAL_HEADER = ["ID_Departamento", "ID_Proyecto", "ID_Personal", "Jefe_Proyecto"]
MEMORIAS_HEADER = ["ID_Departamento", "ID_Proyecto", "Descripcion"]


def project_row(
    code, name, boss=0, budget=0, closed=0, convenio=0, notes=None, department=1
):
    """Fila de la hoja Proyectos con un desglose que suma el presupuesto."""
    return [
        department, code, name, boss, convenio, budget, 1800000, budget, 0, 0, 0, 0,
        0, 0, 20190401, closed, notes,
    ]


class TestAiciaAccountImporterProjects(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.wizard = cls.env["aicia.account.importer.wizard"].create({})
        cls.plan = cls.env["account.analytic.plan"].create({"name": "Plan test"})
        cls.Analytic = cls.env["account.analytic.account"]

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _sheet(header, rows):
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(header)
        for row in rows:
            ws.append(row)
        buf = BytesIO()
        wb.save(buf)
        return openpyxl.load_workbook(BytesIO(buf.getvalue()), read_only=True).active

    def _projects(self, rows):
        return self.wizard._parse_projects(self._sheet(PROYECTOS_HEADER, rows))

    def _bosses(self, rows):
        return self.wizard._parse_project_bosses(self._sheet(PERSONAL_HEADER, rows))

    def _account(self, code, name="En Odoo", **values):
        return self.Analytic.create(
            {"code": code, "name": name, "plan_id": self.plan.id, **values}
        )

    def _person(self, code, name, with_employee=False):
        """Usuario con código AICIA de personal en su contacto."""
        user = self.env["res.users"].create(
            {"name": name, "login": f"persona-{code}@test.example"}
        )
        self.env["aicia.partner.code"].create(
            {"partner_id": user.partner_id.id, "code": code, "partner_type": "employee"}
        )
        if with_employee:
            self.env["hr.employee"].create(
                {
                    "name": name,
                    "user_id": user.id,
                    "work_contact_id": user.partner_id.id,
                }
            )
        return user

    def _search(self, code):
        return self.Analytic.with_context(active_test=False).search(
            [("code", "=", code)]
        )

    # ── Lectura de la hoja Proyectos ─────────────────────────────────────────

    def test_parse_projects_converts_cents_dates_and_flags(self):
        projects = self._projects(
            [project_row(9800, " PROYECTO ", boss=159, budget=4926500,
                         closed=20220331, convenio=1, notes=" Nota ")]
        )

        values = projects["9800"]
        self.assertEqual(values["name"], "PROYECTO")
        self.assertEqual(values["boss"], "159")
        self.assertTrue(values["sujeto_convenio"])
        self.assertEqual(values["observaciones"], "Nota")
        self.assertEqual(values["presupuesto"], 49265.0)
        self.assertEqual(values["tope_ingresos"], 18000.0)
        self.assertEqual(values["presupuesto_material_fungible"], 49265.0)
        self.assertEqual(values["presupuesto_retenciones"], 0.0)
        self.assertEqual(values["fecha_alta"], date(2019, 4, 1))
        self.assertEqual(values["fecha_baja"], date(2022, 3, 31))

    def test_parse_projects_keeps_the_first_row_and_empty_values(self):
        projects = self._projects(
            [project_row(0, "CUENTA GENERAL"), project_row(0, "OTRO DEPARTAMENTO")]
        )

        self.assertEqual(projects["0"]["name"], "CUENTA GENERAL")
        self.assertFalse(projects["0"]["fecha_baja"])
        self.assertFalse(projects["0"]["observaciones"])
        self.assertFalse(projects["0"]["sujeto_convenio"])

    def test_each_team_gets_its_general_account_once(self):
        group = self.env["portal.work.group"].create({"name": "98-PRUEBAS", "code": "ET-98"})
        projects = self._projects([
            project_row(0, "CUENTA GENERAL", department=0),
            project_row(0, "CUENTA GENERAL", department=98),
            project_row(0, "CUENTA GENERAL", department=97),
        ])

        self.wizard._load_projects(projects)
        self.wizard._load_projects(projects)

        account = self._search("0-98")
        self.assertEqual(len(account), 1)
        self.assertEqual(account.name, "98-PRUEBAS – CUENTA GENERAL")
        self.assertEqual(account.work_group_id, group)
        # Sin grupo de trabajo, o de la propia AICIA, no se crea cuenta.
        self.assertFalse(self._search("0-97"))
        self.assertFalse(self._search("0-0"))

    def test_parse_projects_only_needs_the_project_id(self):
        sheet = self._sheet(["ID_Proyecto"], [[9801]])

        self.assertEqual(self.wizard._parse_projects(sheet), {"9801": {"name": ""}})

    def test_project_date_accepts_legacy_formats(self):
        convert = self.wizard._project_date
        self.assertEqual(convert(20260115), date(2026, 1, 15))
        self.assertEqual(convert("20260115"), date(2026, 1, 15))
        self.assertEqual(convert(date(2026, 1, 15)), date(2026, 1, 15))
        self.assertFalse(convert(0))
        self.assertFalse(convert(None))
        self.assertFalse(convert("sin fecha"))

    def test_cents_to_euros_ignores_non_numeric_values(self):
        self.assertEqual(self.wizard._cents_to_euros(12345), 123.45)
        self.assertEqual(self.wizard._cents_to_euros(None), 0.0)
        self.assertEqual(self.wizard._cents_to_euros("n/d"), 0.0)

    def test_parse_project_bosses_only_keeps_flagged_people_once(self):
        bosses = self._bosses(
            [[1, 9802, 14, 1], [1, 9802, 15, 0], [1, 9802, 16, 1], [2, 9802, 14, 1]]
        )

        self.assertEqual(bosses, {"9802": ["14", "16"]})

    def test_parse_project_memories_joins_the_texts_of_a_project(self):
        sheet = self._sheet(
            MEMORIAS_HEADER,
            [[1, 9803, "Primera"], [1, 9803, None], [1, 9803, "Segunda"]],
        )

        self.assertEqual(
            self.wizard._parse_project_memories(sheet), {"9803": "Primera\n\nSegunda"}
        )

    # ── Carga en las cuentas analíticas ──────────────────────────────────────

    def test_new_project_gets_all_the_legacy_data(self):
        projects = self._projects(
            [project_row(9810, "NUEVO", budget=100000, convenio=1, notes="Nota")]
        )

        created = self.wizard._load_projects(projects, memories={"9810": "Memoria"})

        self.assertEqual(created, self._search("9810"))
        self.assertEqual(created.name, "NUEVO")
        self.assertTrue(created.sujeto_convenio)
        self.assertEqual(created.observaciones, "Nota")
        self.assertEqual(created.presupuesto, 1000.0)
        self.assertEqual(created.presupuesto_material_fungible, 1000.0)
        self.assertEqual(created.tope_ingresos, 18000.0)
        self.assertEqual(created.fecha_alta, date(2019, 4, 1))
        self.assertEqual(created.memoria, "Memoria")

    def test_existing_project_keeps_its_name_and_fixes_the_budget(self):
        account = self._account(
            "9811", observaciones="Nota en Odoo", presupuesto=4926500.0
        )
        projects = self._projects(
            [project_row(9811, "EN EL LEGADO", budget=4926500, closed=20220331,
                         convenio=1, notes="Nota en el legado")]
        )

        self.wizard._load_projects(projects)

        self.assertEqual(account.name, "En Odoo")
        self.assertEqual(account.observaciones, "Nota en Odoo")
        self.assertFalse(account.sujeto_convenio)
        self.assertEqual(account.presupuesto, 49265.0)
        self.assertEqual(account.fecha_baja, date(2022, 3, 31))

    def test_archived_project_is_also_updated(self):
        account = self._account("9812", active=False)

        self.wizard._load_projects(self._projects([project_row(9812, "X", budget=500)]))

        self.assertEqual(account.presupuesto, 5.0)

    def test_general_project_is_never_updated(self):
        general = self._account("0", presupuesto=7.0)

        projects = self._projects([project_row(0, "GENERAL", budget=900)])

        self.wizard._load_projects(projects)

        self.assertEqual(general.presupuesto, 7.0)
        self.assertFalse(general.fecha_alta)

    def test_memory_is_cleared_when_the_sheet_has_none(self):
        account = self._account("9813", memoria="Antigua")

        projects = self._projects([project_row(9813, "X")])

        self.wizard._load_projects(projects, memories={})

        self.assertFalse(account.memoria)

    def test_memory_is_kept_without_the_memories_sheet(self):
        account = self._account("9814", memoria="Antigua")

        self.wizard._load_projects(self._projects([project_row(9814, "X")]))

        self.assertEqual(account.memoria, "Antigua")

    def test_second_load_with_the_same_data_changes_nothing(self):
        self._account("9815")
        projects = self._projects([project_row(9815, "X", budget=100)])
        self.wizard._load_projects(projects, memories={"9815": "M"})

        updated = self.wizard._update_projects(projects, memories={"9815": "M"})

        self.assertFalse(updated)

    def test_load_projects_without_projects_does_nothing(self):
        self.assertFalse(self.wizard._load_projects(None))
        self.assertFalse(self.wizard._update_projects({"0": {"name": "General"}}))

    # ── Grupo de trabajo por departamento ────────────────────────────────────

    def _work_group(self, code):
        return self.env["portal.work.group"].create({"name": code, "code": code})

    def test_parse_projects_reads_the_department(self):
        projects = self._projects([project_row(9840, "X", department=7)])

        self.assertEqual(projects["9840"]["department"], "7")

    def test_work_group_is_the_one_of_the_project_department(self):
        old_group = self._work_group("ET-9841")
        group = self._work_group("ET-9842")
        account = self._account("9840", work_group_id=old_group.id)

        self.wizard._load_projects(
            self._projects([project_row(9840, "X", department=9842)])
        )

        self.assertEqual(account.work_group_id, group)

    def test_department_without_work_group_keeps_the_current_one(self):
        group = self._work_group("ET-9843")
        account = self._account("9841", work_group_id=group.id)
        log = []

        self.wizard._load_projects(
            self._projects(
                [
                    project_row(9841, "X", department=98440),
                    project_row(9842, "Y", department=9845),
                ]
            ),
            activity_log=log,
        )

        self.assertEqual(account.work_group_id, group)
        warnings = [entry["message"] for entry in log if entry["level"] == "warning"]
        self.assertEqual(
            warnings, ["Departamentos sin grupo de trabajo ET-<id>: 9845, 98440."]
        )

    # ── Responsable desde Proyectos_Personal ─────────────────────────────────

    def test_single_boss_becomes_the_responsible(self):
        boss = self._person("9901", "Jefa única")
        account = self._account("9820")

        self.wizard._load_projects(
            self._projects([project_row(9820, "X")]), self._bosses([[1, 9820, 9901, 1]])
        )

        self.assertEqual(account.responsible_id, boss)

    def test_boss_is_found_through_the_employee_work_contact(self):
        boss = self._person("9902", "Jefe empleado", with_employee=True)

        self.assertEqual(self.wizard._users_by_personal_code()["9902"], boss)

    def test_current_responsible_is_kept_if_it_is_one_of_the_bosses(self):
        self._person("9903", "Primer jefe")
        second = self._person("9904", "Segundo jefe")
        account = self._account("9821", responsible_id=second.id)

        self.wizard._load_projects(
            self._projects([project_row(9821, "X", boss=9903)]),
            self._bosses([[1, 9821, 9903, 1], [1, 9821, 9904, 1]]),
        )

        self.assertEqual(account.responsible_id, second)

    def test_sheet_boss_breaks_the_tie_between_several_bosses(self):
        self._person("9905", "Primer jefe")
        sheet_boss = self._person("9906", "Jefe de la hoja")
        account = self._account("9822")

        self.wizard._load_projects(
            self._projects([project_row(9822, "X", boss=9906)]),
            self._bosses([[1, 9822, 9905, 1], [1, 9822, 9906, 1]]),
        )

        self.assertEqual(account.responsible_id, sheet_boss)

    def test_first_boss_wins_when_nothing_else_decides(self):
        first = self._person("9907", "Primer jefe")
        self._person("9908", "Segundo jefe")
        account = self._account("9823")

        self.wizard._load_projects(
            self._projects([project_row(9823, "X", boss=1)]),
            self._bosses([[1, 9823, 9907, 1], [1, 9823, 9908, 1]]),
        )

        self.assertEqual(account.responsible_id, first)

    def test_responsible_is_kept_when_no_boss_has_a_user(self):
        current = self._person("9909", "Responsable actual")
        account = self._account("9824", responsible_id=current.id)

        self.wizard._load_projects(
            self._projects([project_row(9824, "X")]), self._bosses([[1, 9824, 1, 1]])
        )

        self.assertEqual(account.responsible_id, current)

    # ── Importación completa ─────────────────────────────────────────────────

    def test_import_reads_the_project_sheets_of_the_book(self):
        import openpyxl

        for code, account_type in (("629000", "expense"), ("572000", "asset_cash")):
            if not self.env["account.account"].search([("code", "=", code)]):
                self.env["account.account"].create(
                    {"code": code, "name": code, "account_type": account_type}
                )
        if not self.env["account.journal"].search([("type", "=", "general")]):
            self.env["account.journal"].create(
                {"name": "Varios", "code": "AIG", "type": "general"}
            )
        boss = self._person("9910", "Jefa")
        account = self._account("9830", presupuesto=100.0)
        wb = openpyxl.Workbook()
        wb.remove(wb.active)
        sheets = {
            "Apuntes": (
                APUNTES_HEADER,
                [[1, 100, 20260115, None, "Gasto", "DOC", 1000, True, False, "R"]],
            ),
            "Lineas_Apunte": (
                LINEAS_HEADER,
                [
                    [1, 1, "629000000", 0, 9830, "Gasto", 1000, "D"],
                    [1, 2, "572000000", 0, 9830, "Pago", 1000, "H"],
                ],
            ),
            "Proyectos": (PROYECTOS_HEADER, [project_row(9830, "X", budget=100)]),
            "Proyectos_Personal": (PERSONAL_HEADER, [[1, 9830, 9910, 1]]),
            "Proyectos_Memorias": (MEMORIAS_HEADER, [[1, 9830, "Memoria"]]),
        }
        for title, (header, rows) in sheets.items():
            ws = wb.create_sheet(title)
            ws.append(header)
            for row in rows:
                ws.append(row)
        buf = BytesIO()
        wb.save(buf)
        wizard = self.env["aicia.account.importer.wizard"].create(
            {"file_datos": b64encode(buf.getvalue()), "filename_datos": "Datos.xlsx"}
        )

        wizard.action_import()

        self.assertEqual(account.presupuesto, 1.0)
        self.assertEqual(account.responsible_id, boss)
        self.assertEqual(account.memoria, "Memoria")
        self.assertIn("1 cuentas analíticas actualizadas", wizard.import_log)
