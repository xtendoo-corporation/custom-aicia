# Copyright 2026 Xtendoo - https://www.xtendoo.es/
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import gzip
import json
import logging
from base64 import b64decode, b64encode
from collections import defaultdict
from datetime import date, datetime
from html import escape
from io import BytesIO

from markupsafe import Markup

from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare

_logger = logging.getLogger(__name__)

try:
    import openpyxl
except ImportError:
    _logger.warning("La librería 'openpyxl' no está instalada.")
    openpyxl = None

# ---------------------------------------------------------------------------
# Estructura del Excel de origen (sistema contable legado AICIA): un único libro
# (DatosAAAA.xlsx) con una hoja por tabla del legado. Se usan estas hojas:
#
#  - Apuntes y Lineas_Apunte (obligatorias): los asientos, ver abajo.
#  - Personal (opcional): ID_Personal, Nombre, NIF → códigos AICIA de empleado.
#  - Proyectos (opcional): crea las cuentas analíticas que falten y actualiza
#    en todas las fechas de alta y baja, el presupuesto y su desglose y el tope
#    de ingresos (de céntimos a euros). Ver PROYECTOS_COLUMNS.
#    El grupo de trabajo es el del departamento (ET-<ID_Departamento>).
#  - Proyectos_Personal (opcional): el jefe del proyecto (Jefe_Proyecto = 1)
#    pasa a ser el responsable de la cuenta analítica.
#  - Proyectos_Memorias (opcional): Descripcion → memoria del proyecto.
#  - Plan_Contable (opcional): ID_Plan, Nombre → nombre del proveedor o cliente
#    de cada cuenta de 9 dígitos, para buscarlo o crearlo.
#  Las hojas se buscan por su nombre; Apuntes y Lineas_Apunte también por su
#  cabecera. El resto de hojas del libro no se leen.
#
#  Hoja "Apuntes"  (cabecera del asiento)
#    Col 0: ID_Apunte          → clave de unión con Lineas_Apunte
#    Col 1: Numero_Apunte      → referencia del asiento (numero_asiento_aicia)
#    Col 2: Fecha_Contable     → entero YYYYMMDD  (ej: 20250103)
#    Col 3: Fecha_Introduccion → datetime (no se usa)
#    Col 4: Descripcion        → nombre del asiento
#    Col 5: Numero_Documento   → referencia adicional
#    Col 6: Importe_Total      → céntimos (2026) o céntimos × 10.000 (2025): la
#                                escala se detecta por fichero. NO se usa como
#                                total; si no coincide con la suma de las líneas
#                                solo se anota en el log
#    Col 7: Validado           → True/False; solo se importan los True
#    Col 8: Anulado            → True/False; se omiten los True si skip_anulados
#    Col 9: Clase_Apunte       → no se usa
#
#  Hoja "Lineas_Apunte"  (líneas contables)
#    Col 0: ID_Apunte          → clave de unión con Apuntes
#    Col 1: ID_Linea           → identificador de línea (no se usa)
#    Col 2: Cuenta_Contable    → 9 dígitos (ej: 610000495)
#    Col 3: ID_Departamento    → no se usa
#    Col 4: ID_Proyecto        → cuenta analítica (code en account.analytic.account)
#    Col 5: Descripcion        → descripción de la línea
#    Col 6: Importe            → entero en CÉNTIMOS (siempre positivo)
#    Col 7: Tipo_Contable      → "D" = Debe / "H" = Haber
#
#  Reglas de transformación:
#    - Cuenta_Contable tiene 9 dígitos: los 5 PRIMEROS más un "0" son la cuenta
#      contable de Odoo y los 4 ÚLTIMOS el código AICIA del contacto asociado a
#      la línea (aicia.partner.code). Ej.: 610003495 → cuenta 610000, contacto
#      con el código AICIA 3495.
#    - El código es único por TIPO de tercero (personal, proveedor, cliente). El
#      tipo se deduce del grupo de la cuenta (3 primeros dígitos), ver
#      PARTNER_TYPE_BY_ACCOUNT_GROUP. Las cuentas de otros grupos (bancos, gastos,
#      ingresos…) no llevan contacto.
#    - Cuentas sin socio (aicia.account.importer.no.partner.account): por criterio
#      contable algunas cuentas de los grupos de tercero no llevan contacto (p. ej.
#      las generales con código 0). No se busca contacto ni se avisa. Las reglas de
#      9 dígitos con "use_full_code" se importan con los 9 dígitos como cuenta.
#    - Subvenciones pendientes de imputar (grupo 135): no van a 135000 (diferencias
#      de conversión en el PGC de Odoo). Proyecto 0 (general AICIA) → 137100; resto
#      de proyectos → 132100. El proyecto va en analítica. Ver SUBSIDY_ACCOUNT_*.
#    - Cuentas destino: las reglas de aicia.account.pgc.recode.rule (módulo
#      aicia_account_pgc_recode) son la fuente única. Sin regla, 5 + "0".
#    - Las reglas que llevan a una subcuenta por empleado (460XXX, 629XXX,
#      640XXX) se reducen a la cuenta principal del grupo (460000, 629000,
#      640000): el empleado va como socio de la línea. Ver EMPLOYEE_MAIN_ACCOUNTS.
#    - No se redirigen el resto de grupos ni se usan cuentas colectivas. Solo existe
#      el mapeo manual opcional (aicia.account.importer.account.mapping).
#    - Los importes están en CÉNTIMOS; se suman como enteros para comprobar el
#      cuadre. El total de un asiento es siempre la suma de sus líneas.
#    - Tipo_Contable "D" → debit; "H" → credit; otro valor es un error.
#    - Clave de idempotencia: Numero_Apunte (marca técnica en narration).
#    - Solo se importan apuntes con Validado=True.
# ---------------------------------------------------------------------------

# Cuenta de Odoo = ACCOUNT_PREFIX_LENGTH primeros dígitos de la cuenta legada + "0"
# (6 dígitos en total)
ACCOUNT_PREFIX_LENGTH = 5
ACCOUNT_CODE_LENGTH = 6
# Código AICIA del contacto = últimos dígitos de la cuenta legada
PARTNER_CODE_LENGTH = 4
# Subvenciones pendientes de imputar (grupo legado 135). El PGC de Odoo no tiene una
# subcuenta por subvención: la cuenta depende del proyecto de la línea. ID_Proyecto 0
# es el proyecto general de AICIA (cuenta analítica propia), no la ausencia de
# proyecto; el resto de proyectos se registra en analítica con su propio código.
SUBSIDY_LEGACY_GROUP = "135"
SUBSIDY_ACCOUNT_SPECIFIC_PROJECT = "132100"
SUBSIDY_ACCOUNT_GENERAL_PROJECT = "137100"
# Nóminas (Numero_Documento "NO-"): se contabilizan con cuentas generales y sin
# socio, como en el asiento de referencia de Odoo. Bruto = 610 + 611; la
# Seguridad Social de la empresa (617) va a 642; el neto pendiente (banco 572)
# va a 465; IRPF (475) y Seguridad Social acreedora (477) a 475100 y 476000.
PAYROLL_ACCOUNT_BY_GROUP = {
    "610": "640000",
    "611": "640000",
    "617": "642000",
    "572": "465000",
    "475": "475100",
    "477": "476000",
}
# Líneas que se loguean por cada motivo/tipo al resolver el contacto
PARTNER_LOG_SAMPLES = 5
# Tipo de tercero de cada grupo de cuentas (3 primeros dígitos de la cuenta
# legada). El código AICIA solo es único dentro de un mismo tipo. Los grupos que
# no aparecen aquí no llevan contacto.
PARTNER_TYPE_BY_ACCOUNT_GROUP = {
    # Personal: remuneraciones y sueldos con una subcuenta por empleado
    "460": "employee",
    "465": "employee",
    "610": "employee",
    "611": "employee",
    "616": "employee",
    "618": "employee",
    # Proveedores y acreedores
    "400": "supplier",
    "401": "supplier",
    "410": "supplier",
    # Clientes
    "430": "customer",
    "431": "customer",
    "436": "customer",
}
# Cuenta principal de Odoo de cada grupo de tercero. El socio se resuelve por su
# código AICIA y, si no existe, por el nombre de la cuenta legada. Las
# subcuentas por socio (400XXX, 430XXX…) no se crean: se usa una sola cuenta.
PARTNER_MAIN_ACCOUNT_BY_GROUP = {
    "400": "400000",
    "401": "400000",
    "410": "410000",
    "430": "430000",
    "431": "430000",
    "436": "430000",
}
# Cuenta principal de los grupos destino en los que las reglas de recodificación
# crean una subcuenta por empleado (las 3 últimas cifras del código de 4 cifras,
# así que varias personas acabarían en la misma subcuenta). Se usa una sola cuenta
# y el empleado va como socio, igual que con proveedores y clientes. El nombre es
# el del PGC, por si hay que crear la cuenta.
EMPLOYEE_MAIN_ACCOUNTS = {
    "460000": "Anticipos de remuneraciones",
    "629000": "Otros servicios",
    "640000": "Sueldos y salarios",
}
# Escalas posibles de Importe_Total respecto a los céntimos de las líneas: la
# exportación de 2026 trae céntimos y la de 2025 céntimos × 10.000 (7,99 € →
# 7.990.000). Se usa la que cuadra con más asientos; si empatan, la primera.
HEADER_TOTAL_SCALES = (1, 10000)
# Hojas del libro de datos
SHEET_APUNTES = "Apuntes"
SHEET_LINEAS = "Lineas_Apunte"
SHEET_PERSONAL = "Personal"
SHEET_PROYECTOS = "Proyectos"
SHEET_PROYECTOS_PERSONAL = "Proyectos_Personal"
SHEET_PROYECTOS_MEMORIAS = "Proyectos_Memorias"
SHEET_PLAN = "Plan_Contable"
# Proyecto general de AICIA: la hoja Proyectos lo repite una vez por
# departamento, así que no se le copian los datos de ninguna de esas filas.
GENERAL_PROJECT_CODE = "0"
# Columnas de la hoja Proyectos. Solo ID_Proyecto es obligatoria; los datos de
# las columnas que falten no se tocan.
PROYECTOS_COLUMNS = {
    "id": "ID_Proyecto",
    "department": "ID_Departamento",
    "name": "Nombre",
    "boss": "Jefe_Proyecto",
    "sujeto_convenio": "Sujeto_Convenio",
    "observaciones": "Observaciones",
    "fecha_alta": "Fecha_Alta",
    "fecha_baja": "Fecha_Baja",
}
# Grupo de trabajo de cada departamento: el de código ET-<ID_Departamento>
WORK_GROUP_CODE_PREFIX = "ET-"
# Importes de la hoja Proyectos (en céntimos) → campo de la cuenta analítica
# (en euros)
PROJECT_AMOUNT_COLUMNS = {
    "presupuesto": "Presupuesto",
    "tope_ingresos": "Tope_Ingresos",
    "presupuesto_material_fungible": "Material_Fungible",
    "presupuesto_material_inventariable": "Material_Inventariable",
    "presupuesto_personal_sin_convenio": "Personal_SConvenio",
    "presupuesto_otras_colaboraciones": "Otras_Colaboraciones",
    "presupuesto_desplazamientos": "Desplazamientos",
    "presupuesto_otros_gastos": "Otros_Gastos",
    "presupuesto_retenciones": "Retenciones",
}
# Datos que manda el legado: se actualizan también en las cuentas que ya
# existen. El nombre, el convenio y las observaciones solo se usan al crear.
PROJECT_SYNC_FIELDS = (
    "fecha_alta",
    "fecha_baja",
    "memoria",
    *PROJECT_AMOUNT_COLUMNS,
)
# Proyectos con diferencias que se listan en el cuadre del log
PROJECT_BALANCE_SAMPLES = 200
# Importación por lotes. Un libro con más asientos que IMPORT_INLINE_MAX_MOVES
# no cabe en una petición web (limit_time_cpu): se importa en segundo plano con
# el cron ir_cron_aicia_account_importer_batches, que crea IMPORT_BATCH_SIZE
# asientos en cada vuelta y confirma (commit) lo hecho antes de seguir.
IMPORT_INLINE_MAX_MOVES = 300
IMPORT_BATCH_SIZE = 100
# Cuentas legadas de ejemplo que se muestran por cada subcuenta pendiente
PENDING_LEGACY_SAMPLES = 5
# Descripciones de línea distintas que se muestran por cada socio pendiente
PENDING_DESCRIPTION_SAMPLES = 3
# Tipos de tercero obligatorios: un apunte con proveedor o cliente sin socio no se
# importa (no sabemos a quién compramos o vendemos). Se pueden resolver por nombre.
PARTNER_REQUIRED_TYPES = {"supplier", "customer"}
PARTNER_TYPE_LABELS = {
    "employee": "Personal",
    "supplier": "Proveedor",
    "customer": "Cliente",
}

FLAG_TRUE_VALUES = {"1", "-1", "true", "verdadero", "v", "sí", "si", "s", "yes", "x"}

# Columnas que se leen por nombre de cabecera: el orden de columnas del legado
# ha cambiado entre exportaciones, así que no se usan posiciones fijas.
APUNTES_COLUMNS = {
    "id": "ID_Apunte",
    "numero": "Numero_Apunte",
    "fecha": "Fecha_Contable",
    "descripcion": "Descripcion",
    "numero_documento": "Numero_Documento",
    "importe_total": "Importe_Total",
    "validado": "Validado",
    "anulado": "Anulado",
    "clase_apunte": "Clase_Apunte",
}

LINEAS_COLUMNS = {
    "id_apunte": "ID_Apunte",
    "cuenta": "Cuenta_Contable",
    # ID_Proyecto → cuenta analítica (code en account.analytic.account)
    "id_proyecto": "ID_Proyecto",
    "descripcion": "Descripcion",
    "importe": "Importe",
    "tipo": "Tipo_Contable",
}


class AiciaAccountImporterAccountMapping(models.Model):
    """Mapeo manual de cuentas: código legado → cuenta Odoo (persistente y global).

    Es opcional y está vacío por defecto. Permite forzar una redirección
    puntual; sin reglas, la cuenta destino son los 5 primeros dígitos más un 0.
    """

    _name = "aicia.account.importer.account.mapping"
    _description = "Mapeo de cuentas para importación AICIA (persistente)"
    _rec_name = "source_code"
    _order = "source_code"

    source_code = fields.Char(
        string="Código origen (legado)",
        required=True,
        help=(
            "Código del sistema legado que se quiere redirigir. "
            "Puede ser el código de 9 dígitos tal cual viene del Excel "
            "(ej: 478000000) o sólo el prefijo (ej: 478000). "
            "Se aplica por coincidencia exacta o por prefijo."
        ),
    )
    source_code_normalized = fields.Char(
        string="Código origen normalizado",
        compute="_compute_source_code_normalized",
        store=True,
        index=True,
    )
    target_account_id = fields.Many2one(
        "account.account",
        string="Cuenta destino (Odoo)",
        required=False,
    )

    @api.depends("source_code")
    def _compute_source_code_normalized(self):
        for mapping in self:
            mapping.source_code_normalized = mapping._normalize_source_code(
                mapping.source_code
            )

    @api.constrains("source_code")
    def _check_source_code(self):
        for mapping in self:
            normalized_code = mapping._normalize_source_code(mapping.source_code)
            if not normalized_code:
                raise ValidationError(
                    _("Debes indicar un código origen válido para el mapeo.")
                )
            duplicated = self.search(
                [
                    ("source_code_normalized", "=", normalized_code),
                    ("id", "!=", mapping.id),
                ],
                limit=1,
            )
            if duplicated:
                raise ValidationError(
                    _("Ya existe un mapeo para el código origen '%s'.")
                    % normalized_code
                )

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if "source_code" in vals:
                vals["source_code"] = self._normalize_source_code(vals["source_code"])
        return super().create(vals_list)

    def write(self, vals):
        if "source_code" in vals:
            vals = dict(
                vals,
                source_code=self._normalize_source_code(vals["source_code"]),
            )
        return super().write(vals)

    @api.model
    def _normalize_source_code(self, code):
        return str(code or "").strip().replace(" ", "")


class AiciaAccountImporterWizard(models.TransientModel):
    _name = "aicia.account.importer.wizard"
    _description = "Importador de Apuntes Contables AICIA"

    # ── Ficheros ─────────────────────────────────────────────────────────────
    file_datos = fields.Binary(
        string="Libro de datos (DatosAAAA.xlsx)",
        help="Exportación completa del legado con las hojas Apuntes, "
        "Lineas_Apunte y, si están, Personal, Proyectos, Proyectos_Personal, "
        "Proyectos_Memorias y Plan_Contable.",
    )
    filename_datos = fields.Char()

    # ── Configuración ────────────────────────────────────────────────────────
    move_state = fields.Selection(
        [("draft", "Borrador"), ("posted", "Confirmado")],
        string="Estado de los asientos importados",
        default="draft",
        required=True,
    )
    skip_anulados = fields.Boolean(
        string="Omitir asientos anulados",
        default=True,
    )

    # ── Análisis previo: lo que falta para poder importar ────────────────────
    pending_account_ids = fields.One2many(
        "aicia.account.importer.pending.account",
        "wizard_id",
        string="Subcuentas pendientes",
    )
    pending_partner_ids = fields.One2many(
        "aicia.account.importer.pending.partner",
        "wizard_id",
        string="Socios pendientes",
    )
    unnamed_account_count = fields.Integer(
        string="Subcuentas sin nombre",
        compute="_compute_unnamed_account_count",
    )

    # ── Mapeo manual de cuentas ──────────────────────────────────────────────
    account_mapping_ids = fields.Many2many(
        "aicia.account.importer.account.mapping",
        "aicia_account_importer_wizard_mapping_rel",
        "wizard_id",
        "mapping_id",
        string="Mapeo de cuentas (global)",
        help=(
            "Define aquí las cuentas del sistema legado que deben redirigirse "
            "a otra cuenta de Odoo antes de importar. El mapeo es global y persistente."
        ),
        readonly=False,
    )

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        # Cargar todos los mapeos existentes al abrir el wizard
        res["account_mapping_ids"] = [
            (6, 0, self.env["aicia.account.importer.account.mapping"].search([]).ids)
        ]
        return res

    # ── Estado y log ─────────────────────────────────────────────────────────
    state = fields.Selection(
        [
            ("draft", "Borrador"),
            ("review", "Revisión"),
            ("importing", "Importando"),
            ("failed", "Fallida"),
            ("done", "Completado"),
        ],
        default="draft",
    )
    import_log = fields.Html(string="Log de importación", readonly=True)

    # ── Importación por lotes ────────────────────────────────────────────────
    import_company_id = fields.Many2one("res.company", readonly=True)
    import_payload = fields.Binary(
        string="Asientos leídos del libro (JSON comprimido)",
        attachment=True,
        readonly=True,
    )
    import_progress = fields.Text(
        string="Acumulado de la importación (JSON)", readonly=True
    )
    import_moves_total = fields.Integer(string="Asientos a procesar", readonly=True)
    import_moves_done = fields.Integer(string="Asientos procesados", readonly=True)
    batch_log_ids = fields.One2many(
        "aicia.account.importer.batch.log", "wizard_id", readonly=True
    )
    total_created = fields.Integer(string="Asientos creados", readonly=True)
    total_skipped = fields.Integer(string="Omitidos (ya existían)", readonly=True)
    total_errors = fields.Integer(string="Errores", readonly=True)
    total_warnings = fields.Integer(
        string="Con avisos (borrador)", readonly=True
    )
    total_accounts_created = fields.Integer(
        string="Subcuentas creadas", readonly=True
    )
    total_mismatches = fields.Integer(
        string="Asientos con total de cabecera ≠ suma de líneas (informativo)",
        readonly=True,
    )
    total_project_differences = fields.Integer(
        string="Proyectos cuyo saldo en Odoo no cuadra con el Excel",
        readonly=True,
    )
    total_debe = fields.Float(
        string="Total Debe importado (suma de líneas)",
        digits=(16, 2),
        readonly=True,
    )
    total_haber = fields.Float(
        string="Total Haber importado (suma de líneas)",
        digits=(16, 2),
        readonly=True,
    )

    # ── Acciones sobre el mapeo manual ───────────────────────────────────────

    def _reload_account_mapping_ids(self):
        self.write(
            {
                "account_mapping_ids": [
                    (
                        6,
                        0,
                        self.env["aicia.account.importer.account.mapping"].search([]).ids,
                    )
                ]
            }
        )

    def action_open_account_mappings(self):
        """Abre la tabla persistente global de mapeos de cuentas."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Mapeo de cuentas AICIA"),
            "res_model": "aicia.account.importer.account.mapping",
            "view_mode": "list,form",
            "views": [(False, "list"), (False, "form")],
            "target": "current",
            "context": {"default_target_account_id": False},
        }

    def action_reload_account_mappings(self):
        """Recarga en el wizard los mapeos persistentes guardados."""
        self.ensure_one()
        self._reload_account_mapping_ids()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Mapeos recargados"),
                "message": _("Se han recargado los mapeos globales guardados."),
                "type": "success",
                "sticky": False,
            },
        }

    def action_clear_account_mappings(self):
        """Borra todos los mapeos globales de cuentas AICIA."""
        self.ensure_one()
        AccountMapping = self.env["aicia.account.importer.account.mapping"]
        AccountMapping.search([]).unlink()
        self.write({"account_mapping_ids": [(5, 0, 0)]})
        return False

    DELETE_BATCH = 500

    def action_delete_imported_moves(self):
        """Elimina los asientos creados por este importador, confirmados o no.

        Solo toca los asientos que llevan Nº de asiento AICIA, es decir, los que
        importó este módulo. Los confirmados se pasan antes a borrador. No toca
        facturas ni asientos creados de otra forma.
        """
        self.ensure_one()
        Move = self.env["account.move"].with_context(force_delete=True)
        moves = Move.search([("numero_asiento_aicia", "!=", False)])
        count = len(moves)
        if not count:
            raise UserError(_("No hay asientos importados por el importador AICIA."))
        ids = moves.ids
        for start in range(0, count, self.DELETE_BATCH):
            batch = Move.browse(ids[start : start + self.DELETE_BATCH])
            batch.filtered(lambda m: m.state != "draft").button_draft()
            batch.unlink()
            _logger.info("Borrado de importados: %d/%d", min(start + self.DELETE_BATCH, count), count)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Asientos importados eliminados"),
                "message": _("%d asientos importados eliminados.") % count,
                "type": "success",
                "sticky": False,
                "next": {
                    "type": "ir.actions.act_window",
                    "res_model": self._name,
                    "res_id": self.id,
                    "view_mode": "form",
                    "views": [(False, "form")],
                    "target": "new",
                },
            },
        }

    # ── Acción principal ─────────────────────────────────────────────────────

    def action_analyze(self):
        """Paso previo: lista las subcuentas y los socios que faltan para importar."""
        self.ensure_one()
        data = self._read_import_files()
        self._analyze_pending(
            data["apuntes"], data["lineas_by_apunte"], data["partner_names"]
        )
        self.state = "review"
        return self._action_reopen()

    def action_import(self):
        """Punto de entrada: lee el libro de datos y crea los account.move.

        Repite el análisis previo. Si alguna subcuenta pendiente no tiene nombre,
        no importa nada y vuelve al paso de revisión. Si no, crea las cuentas
        analíticas y los códigos de empleado que falten, las subcuentas
        pendientes y los proveedores o clientes nuevos, e importa.

        Los asientos se crean por lotes (ver ``_import_next_step``). Hasta
        IMPORT_INLINE_MAX_MOVES asientos, todos los lotes se hacen en esta misma
        petición; con más, no cabrían en el límite de CPU de una petición web y
        los hace en segundo plano el cron ir_cron_aicia_account_importer_batches.
        """
        self.ensure_one()
        # sudo: los wizards de otros usuarios también cuentan
        running = self.sudo().search([("state", "=", "importing")])
        if running:
            raise UserError(
                _(
                    "Ya hay una importación de apuntes AICIA en marcha en segundo "
                    "plano (%(done)d de %(total)d asientos). Espera a que termine "
                    "antes de lanzar otra."
                )
                % {
                    "done": running[0].import_moves_done,
                    "total": running[0].import_moves_total,
                }
            )
        if not self.file_datos:
            return self._action_apply_account_mappings_to_existing_move_lines()

        activity_log = []
        self._append_import_activity(
            activity_log,
            "info",
            _("Iniciando importación de apuntes contables AICIA."),
        )
        data = self._read_import_files(activity_log)
        apuntes = data["apuntes"]
        lineas_by_apunte = data["lineas_by_apunte"]
        self._analyze_pending(apuntes, lineas_by_apunte, data["partner_names"])
        if self.unnamed_account_count:
            self.state = "review"
            return self._action_reopen()
        self._load_projects(
            data["projects"],
            data["project_bosses"],
            data["project_memories"],
            activity_log,
        )
        self._load_personal_codes(data["personal"], activity_log)
        created_accounts = self._create_pending_accounts()
        self._resolve_pending_partners(activity_log)

        # Reglas de mapeo manual de cuentas (vacías por defecto)
        account_mapping = self._get_account_mapping_rules()
        self._append_import_activity(
            activity_log,
            "info",
            _("%d reglas de mapeo manual de cuentas cargadas.")
            % len(account_mapping.get("prefixes", account_mapping)),
        )
        self._start_import(data, created_accounts, activity_log)
        if len(apuntes) > IMPORT_INLINE_MAX_MOVES:
            self.env.ref(
                "aicia_account_importer.ir_cron_aicia_account_importer_batches"
            )._trigger()
            return self._action_reopen()
        while self._import_next_step():
            pass
        return self._action_reopen()

    def action_refresh_import(self):
        """Vuelve a mostrar el wizard con el progreso de la importación."""
        self.ensure_one()
        return self._action_reopen()

    # ── Importación por lotes ────────────────────────────────────────────────

    def _start_import(self, data, created_accounts, activity_log):
        """Guarda lo leído del libro y deja el wizard listo para importar por lotes."""
        apuntes = data["apuntes"]
        lineas_by_apunte = data["lineas_by_apunte"]
        line_ids = sorted(lineas_by_apunte.keys(), key=str)
        line_ids_sample = ", ".join(str(x) for x in line_ids[:20])
        if len(line_ids) > 20:
            line_ids_sample += f" … ({len(line_ids)} en total)"
        payload = {
            "apuntes": [
                [id_apunte, dict(cabecera, fecha=cabecera["fecha"].isoformat())]
                for id_apunte, cabecera in apuntes.items()
            ],
            "lineas": [
                [id_apunte, lineas] for id_apunte, lineas in lineas_by_apunte.items()
            ],
            "line_ids_sample": line_ids_sample,
            "partner_names": data["partner_names"],
            "project_names": {
                code: values["name"]
                for code, values in (data["projects"] or {}).items()
            },
        }
        progress = {
            "created": 0,
            "skipped": 0,
            "warnings": 0,
            "errors": 0,
            "debe_cents": 0,
            "haber_cents": 0,
            "no_partner_lines": 0,
            "mismatches": [],
            "missing_accounts": [],
            "missing_partners": [],
            "created_accounts": created_accounts,
        }
        self.batch_log_ids.unlink()
        self.write(
            {
                "state": "importing",
                "import_company_id": self.env.company.id,
                "import_payload": b64encode(
                    gzip.compress(json.dumps(payload).encode())
                ),
                "import_progress": json.dumps(progress),
                "import_moves_total": len(apuntes),
                "import_moves_done": 0,
                "import_log": False,
                "batch_log_ids": [
                    Command.create({"activity": json.dumps(activity_log)})
                ],
            }
        )

    def _load_import_payload(self):
        payload = json.loads(
            gzip.decompress(
                b64decode(self.with_context(bin_size=False).import_payload)
            )
        )
        for _id_apunte, cabecera in payload["apuntes"]:
            cabecera["fecha"] = date.fromisoformat(cabecera["fecha"])
        return payload

    def _import_steps_left(self):
        """Pasos que le quedan: los lotes por hacer y el cierre."""
        self.ensure_one()
        moves_left = max(self.import_moves_total - self.import_moves_done, 0)
        return -(-moves_left // IMPORT_BATCH_SIZE) + 1

    def _import_next_step(self):
        """Importa el siguiente lote o, si ya no quedan asientos, cierra la importación.

        Devuelve True mientras quede trabajo por hacer.
        """
        self.ensure_one()
        if self.import_moves_done < self.import_moves_total:
            self._import_batch(IMPORT_BATCH_SIZE)
            return True
        self._finish_import()
        return False

    @staticmethod
    def _count_import_result(progress, result):
        """Suma el resultado de un asiento al acumulado y devuelve su nivel de log."""
        status = result["status"]
        if status in ("created", "warning"):
            progress["debe_cents"] += result.get("debe_cents", 0)
            progress["haber_cents"] += result.get("haber_cents", 0)
        if result.get("header_mismatch"):
            progress["mismatches"].append(result["header_mismatch"])
        counter, level = {
            "created": ("created", "success"),
            "skipped": ("skipped", "warning"),
            "warning": ("warnings", "warning"),
        }.get(status, ("errors", "error"))
        progress[counter] += 1
        return level

    def _import_batch(self, batch_size):
        """Crea los asientos del siguiente lote y guarda su resultado."""
        payload = self._load_import_payload()
        start = self.import_moves_done
        chunk = payload["apuntes"][start : start + batch_size]
        apuntes = dict(chunk)
        all_lineas = dict(payload["lineas"])
        lineas_by_apunte = {
            id_apunte: all_lineas[id_apunte]
            for id_apunte in apuntes
            if id_apunte in all_lineas
        }
        progress = json.loads(self.import_progress)
        missing_accounts = set(progress["missing_accounts"])
        missing_partners = {
            tuple(key): legacy for key, legacy in progress["missing_partners"]
        }
        account_mapping = self._get_account_mapping_rules()
        runtime = self._prepare_import_runtime(
            apuntes, lineas_by_apunte, account_mapping, payload["partner_names"]
        )
        results = []
        activity_log = []
        total_apuntes = self.import_moves_total

        for index, (id_apunte, cabecera) in enumerate(chunk, start=start + 1):
            numero_key = cabecera["numero"]
            # Join por ID_Apunte (col 0 de ambos ficheros)
            lineas = lineas_by_apunte.get(id_apunte) or []
            self._append_import_activity(
                activity_log,
                "info",
                _(
                    "Procesando asiento %(index)d/%(total)d — ID=%(id)s, "
                    "Nº=%(num)s, líneas=%(lines)d."
                )
                % {
                    "index": index,
                    "total": total_apuntes,
                    "id": id_apunte,
                    "num": numero_key,
                    "lines": len(lineas),
                },
            )
            if not lineas:
                result = {
                    "status": "error",
                    "ref": str(numero_key),
                    "msg": _(
                        "Asiento ID=%s (Nº %s) no tiene líneas contables. "
                        "IDs encontrados en Lineas_Apunte: [%s]"
                    )
                    % (id_apunte, numero_key, payload["line_ids_sample"] or "ninguno"),
                }
            else:
                result = self._process_asiento(
                    cabecera,
                    lineas,
                    missing_accounts,
                    missing_partners,
                    account_mapping,
                    runtime=runtime,
                )
            results.append(result)
            level = self._count_import_result(progress, result)
            self._append_import_activity(activity_log, level, result["msg"])

        self._log_partner_summary(runtime)
        progress["no_partner_lines"] += runtime.get("no_partner_lines", 0)
        progress["missing_accounts"] = sorted(missing_accounts)
        progress["missing_partners"] = [
            [list(key), legacy] for key, legacy in missing_partners.items()
        ]
        self.write(
            {
                "import_moves_done": start + len(chunk),
                "import_progress": json.dumps(progress),
                "batch_log_ids": [
                    Command.create(
                        {
                            "results": json.dumps(results),
                            "activity": json.dumps(activity_log),
                        }
                    )
                ],
            }
        )
        _logger.info(
            "AICIA importer · lote: %d/%d asientos procesados (wizard %s)",
            start + len(chunk),
            total_apuntes,
            self.id,
        )

    def _finish_import(self):
        """Cierra la importación: cuadre por proyecto, totales y log HTML."""
        payload = self._load_import_payload()
        progress = json.loads(self.import_progress)
        results = []
        activity_log = []
        for batch in self.batch_log_ids.sorted("id"):
            results += json.loads(batch.results)
            activity_log += json.loads(batch.activity)
        created_accounts = progress["created_accounts"]
        created = progress["created"]
        skipped = progress["skipped"]
        warnings = progress["warnings"]
        errors = progress["errors"]
        total_debe = progress["debe_cents"] / 100
        total_haber = progress["haber_cents"] / 100

        if progress["no_partner_lines"]:
            self._append_import_activity(
                activity_log,
                "info",
                _("%d líneas de cuentas sin socio importadas sin contacto.")
                % progress["no_partner_lines"],
            )
        if created_accounts:
            self._append_import_activity(
                activity_log,
                "info",
                _("%d subcuentas creadas antes de importar.") % len(created_accounts),
            )
        self._reload_account_mapping_ids()
        self._append_import_activity(
            activity_log,
            "info",
            _(
                "Totales importados (suma de líneas): Debe %(debe).2f € — "
                "Haber %(haber).2f €."
            )
            % {"debe": total_debe, "haber": total_haber},
        )
        self._append_import_activity(
            activity_log,
            "success" if not errors else "warning",
            _(
                "Importación finalizada: %(created)d creados, %(skipped)d omitidos, "
                "%(warnings)d avisos y %(errors)d errores."
            )
            % {
                "created": created,
                "skipped": skipped,
                "warnings": warnings,
                "errors": errors,
            },
        )
        project_balance = self._check_project_balances(
            dict(payload["apuntes"]),
            dict(payload["lineas"]),
            payload["project_names"],
        )
        import_log = self._build_log_html(
            results,
            set(progress["missing_accounts"]),
            {tuple(key): legacy for key, legacy in progress["missing_partners"]},
            activity_log,
            totals={"debe": total_debe, "haber": total_haber},
            mismatches=progress["mismatches"],
            created_accounts=created_accounts,
            project_balance=project_balance,
        )
        self.batch_log_ids.unlink()
        self.write(
            {
                "state": "done",
                "total_created": created,
                "total_skipped": skipped,
                "total_errors": errors,
                "total_warnings": warnings,
                "total_mismatches": len(progress["mismatches"]),
                "total_project_differences": len(project_balance["differences"]),
                "total_accounts_created": len(created_accounts),
                "total_debe": total_debe,
                "total_haber": total_haber,
                "import_log": import_log,
                "import_payload": False,
                "import_progress": False,
            }
        )

    def _fail_import(self, error):
        """Deja constancia de un fallo inesperado del cron y libera la importación."""
        self.batch_log_ids.unlink()
        self.write(
            {
                "state": "failed",
                "import_payload": False,
                "import_progress": False,
                "import_log": Markup(
                    "<p style='color:red'>{}</p><p>{}</p>"
                ).format(
                    _(
                        "La importación se detuvo tras %(done)d de %(total)d "
                        "asientos: %(error)s"
                    )
                    % {
                        "done": self.import_moves_done,
                        "total": self.import_moves_total,
                        "error": error,
                    },
                    _(
                        "Los asientos ya creados se conservan. Corrige la causa y "
                        "pulsa Importar de nuevo: los que ya existen se omiten."
                    ),
                ),
            }
        )

    def _notify_import_user(self, title, message, notification_type):
        self.create_uid._bus_send(
            "simple_notification",
            {
                "title": title,
                "message": message,
                "type": notification_type,
                "sticky": True,
            },
        )

    @api.model
    def _cron_import_batches(self):
        """Avanza un paso de la importación en segundo plano más antigua.

        Cada llamada hace un lote (o el cierre) y confirma lo hecho con
        ``ir.cron._commit_progress``: el cron repite la llamada mientras queden
        pasos y, si una ejecución se corta por tiempo, la siguiente sigue desde el
        último lote confirmado.
        """
        Cron = self.env["ir.cron"]
        wizards = self.search([("state", "=", "importing")], order="id")
        if not wizards:
            Cron._commit_progress(remaining=0)
            return
        steps_left = sum(wizard._import_steps_left() for wizard in wizards)
        wizard = wizards[0]
        runner = wizard.with_user(wizard.create_uid).with_company(
            wizard.import_company_id
        )
        try:
            # Si el paso falla se deshace solo ese lote: lo anterior ya está confirmado
            with self.env.cr.savepoint():
                finished = not runner._import_next_step()
        except Exception as exc:
            self.env.invalidate_all()
            _logger.exception(
                "AICIA importer · la importación del wizard %s ha fallado", wizard.id
            )
            wizard._fail_import(exc)
            wizard._notify_import_user(
                _("Importación AICIA detenida"),
                _("Error tras %(done)d de %(total)d asientos: %(error)s")
                % {
                    "done": wizard.import_moves_done,
                    "total": wizard.import_moves_total,
                    "error": exc,
                },
                "danger",
            )
            steps_left = sum(
                other._import_steps_left() for other in wizards - wizard
            ) + 1
        else:
            if finished:
                wizard._notify_import_user(
                    _("Importación AICIA terminada"),
                    _(
                        "%(created)d creados, %(skipped)d omitidos, %(warnings)d "
                        "avisos y %(errors)d errores."
                    )
                    % {
                        "created": wizard.total_created,
                        "skipped": wizard.total_skipped,
                        "warnings": wizard.total_warnings,
                        "errors": wizard.total_errors,
                    },
                    "success" if not wizard.total_errors else "warning",
                )
        Cron._commit_progress(processed=1, remaining=max(steps_left - 1, 0))

    # ── Análisis previo ──────────────────────────────────────────────────────

    def _action_reopen(self):
        """Acción que vuelve a mostrar este wizard."""
        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "views": [(False, "form")],
            "target": "new",
        }

    def _read_import_files(self, activity_log=None):
        """Lee el libro de datos.

        Devuelve un dict con ``apuntes``, ``lineas_by_apunte``, ``personal``
        (filas de la hoja Personal o None), ``projects`` ({código: datos} o
        None, ver _parse_projects), ``project_bosses`` ({código: [ID_Personal]}
        o None), ``project_memories`` ({código: memoria} o None) y
        ``partner_names`` ({cuenta de 9 dígitos: nombre} de proveedores y
        clientes).
        """
        if not self.file_datos:
            raise UserError(_("Debes subir el libro de datos antes de importar."))
        if not openpyxl:
            raise UserError(
                _("La librería 'openpyxl' no está instalada en el servidor.")
            )
        label = self.filename_datos or "DatosAAAA.xlsx"
        wb = self._open_workbook(b64decode(self.file_datos), label)

        self._append_import_activity(
            activity_log, "info", _("Leyendo hoja %s.") % SHEET_APUNTES
        )
        apuntes = self._parse_apuntes(
            self._required_sheet(wb, SHEET_APUNTES, "Numero_Apunte", label)
        )
        self._append_import_activity(
            activity_log,
            "success",
            _("%d cabeceras de asiento válidas leídas.") % len(apuntes),
        )
        self._append_import_activity(
            activity_log, "info", _("Leyendo hoja %s.") % SHEET_LINEAS
        )
        lineas_by_apunte = self._parse_lineas(
            self._required_sheet(wb, SHEET_LINEAS, "Cuenta_Contable", label)
        )
        total_lineas = sum(len(lineas) for lineas in lineas_by_apunte.values())
        self._append_import_activity(
            activity_log,
            "success",
            _("%d líneas contables leídas.") % total_lineas,
        )
        scale = self._apply_header_total_scale(apuntes, lineas_by_apunte)
        if scale != 1:
            self._append_import_activity(
                activity_log,
                "info",
                _("Importe_Total de la cabecera en céntimos × %d.") % scale,
            )

        personal_sheet = self._optional_sheet(wb, SHEET_PERSONAL)
        project_sheet = self._optional_sheet(wb, SHEET_PROYECTOS)
        boss_sheet = self._optional_sheet(wb, SHEET_PROYECTOS_PERSONAL)
        memory_sheet = self._optional_sheet(wb, SHEET_PROYECTOS_MEMORIAS)
        plan_sheet = self._optional_sheet(wb, SHEET_PLAN)
        return {
            "apuntes": apuntes,
            "lineas_by_apunte": lineas_by_apunte,
            "personal": (
                self.env["aicia.partner.code.import.wizard"]._rows_from_sheet(
                    personal_sheet
                )
                if personal_sheet
                else None
            ),
            "projects": self._parse_projects(project_sheet) if project_sheet else None,
            "project_bosses": (
                self._parse_project_bosses(boss_sheet) if boss_sheet else None
            ),
            "project_memories": (
                self._parse_project_memories(memory_sheet) if memory_sheet else None
            ),
            "partner_names": (
                self._parse_partner_names(plan_sheet) if plan_sheet else {}
            ),
        }

    def _required_sheet(self, wb, sheet_name, header_name, label):
        """Hoja por nombre o, si no, la que tiene esa columna; si no, UserError."""
        sheet = self._optional_sheet(wb, sheet_name) or self._select_worksheet(
            wb, header_name
        )
        if not sheet:
            raise UserError(
                _("El libro %(label)s no tiene la hoja %(sheet)s.")
                % {"label": label, "sheet": sheet_name}
            )
        return sheet

    @staticmethod
    def _optional_sheet(wb, sheet_name):
        """Hoja con ese nombre exacto, o None."""
        return wb[sheet_name] if sheet_name in wb.sheetnames else None

    def _parse_projects(self, ws):
        """Hoja Proyectos → {ID_Proyecto: datos}; se queda con la primera fila.

        Los datos llevan siempre ``name`` y, de las columnas que tenga la hoja,
        ``department`` (ID_Departamento), ``boss`` (ID_Personal del
        Jefe_Proyecto), ``sujeto_convenio``,
        ``observaciones``, las fechas y los importes en euros, con el nombre del
        campo de la cuenta analítica.
        """
        columns = {**PROYECTOS_COLUMNS, **PROJECT_AMOUNT_COLUMNS}
        optional = set(columns) - {"id"}
        c = self._column_indexes(ws, columns, SHEET_PROYECTOS, optional=optional)
        projects = {}
        general_departments = set()
        for row in ws.iter_rows(min_row=2, values_only=True):
            code = self._project_code(self._cell(row, c["id"]))
            if code is None:
                continue
            # El proyecto general se repite una vez por departamento: se anotan
            # todos, porque cada equipo tiene su propia cuenta general.
            if code == GENERAL_PROJECT_CODE and c["department"] is not None:
                general_departments.add(self._project_code(self._cell(row, c["department"])))
            if code in projects:
                continue
            values = {"name": str(self._cell(row, c["name"]) or "").strip()}
            if c["department"] is not None:
                values["department"] = self._project_code(
                    self._cell(row, c["department"])
                )
            if c["boss"] is not None:
                values["boss"] = self._project_code(self._cell(row, c["boss"]))
            if c["sujeto_convenio"] is not None:
                values["sujeto_convenio"] = self._is_flag_set(
                    self._cell(row, c["sujeto_convenio"])
                )
            if c["observaciones"] is not None:
                values["observaciones"] = (
                    str(self._cell(row, c["observaciones"]) or "").strip() or False
                )
            for key in ("fecha_alta", "fecha_baja"):
                if c[key] is not None:
                    values[key] = self._project_date(self._cell(row, c[key]))
            for key in PROJECT_AMOUNT_COLUMNS:
                if c[key] is not None:
                    values[key] = self._cents_to_euros(self._cell(row, c[key]))
            projects[code] = values
        if general_departments:
            projects[GENERAL_PROJECT_CODE]["general_departments"] = general_departments
        return projects

    def _parse_project_bosses(self, ws):
        """Hoja Proyectos_Personal → {ID_Proyecto: [ID_Personal de sus jefes]}."""
        c = self._column_indexes(
            ws,
            {"id": "ID_Proyecto", "person": "ID_Personal", "boss": "Jefe_Proyecto"},
            SHEET_PROYECTOS_PERSONAL,
        )
        bosses = defaultdict(list)
        for row in ws.iter_rows(min_row=2, values_only=True):
            code = self._project_code(self._cell(row, c["id"]))
            person = self._project_code(self._cell(row, c["person"]))
            is_boss = self._is_flag_set(self._cell(row, c["boss"]))
            if code is not None and person is not None and is_boss:
                if person not in bosses[code]:
                    bosses[code].append(person)
        return dict(bosses)

    def _parse_project_memories(self, ws):
        """Hoja Proyectos_Memorias → {ID_Proyecto: Descripcion}.

        Si un proyecto tiene varias filas con texto, se unen por orden.
        """
        c = self._column_indexes(
            ws, {"id": "ID_Proyecto", "text": "Descripcion"}, SHEET_PROYECTOS_MEMORIAS
        )
        memories = defaultdict(list)
        for row in ws.iter_rows(min_row=2, values_only=True):
            code = self._project_code(self._cell(row, c["id"]))
            text = str(self._cell(row, c["text"]) or "").strip()
            if code is not None and text:
                memories[code].append(text)
        return {code: "\n\n".join(texts) for code, texts in memories.items()}

    @staticmethod
    def _project_date(value):
        """Fecha AAAAMMDD del legado (entero o texto) → date; 0 o vacío → False."""
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        try:
            return datetime.strptime(str(int(float(value))), "%Y%m%d").date()
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _cents_to_euros(value):
        """Importe del legado en céntimos → euros; vacío o no numérico → 0."""
        try:
            return float(value or 0) / 100
        except (TypeError, ValueError):
            return 0.0

    def _parse_partner_names(self, ws):
        """Hoja Plan_Contable → {cuenta de 9 dígitos: nombre} de terceros."""
        c = self._column_indexes(
            ws, {"code": "ID_Plan", "name": "Nombre"}, SHEET_PLAN
        )
        names = {}
        for row in ws.iter_rows(min_row=2, values_only=True):
            code = str(self._cell(row, c["code"]) or "").strip()
            name = str(self._cell(row, c["name"]) or "").strip()
            partner_type = PARTNER_TYPE_BY_ACCOUNT_GROUP.get(code[:3])
            if len(code) == 9 and name and partner_type in PARTNER_REQUIRED_TYPES:
                names[code] = name
        return names

    @staticmethod
    def _project_code(value):
        """ID_Proyecto como texto ("0", "2187"), o None si está vacío."""
        if value is None or value == "":
            return None
        try:
            return str(int(float(value)))
        except (ValueError, TypeError):
            return str(value).strip() or None

    def _apply_header_total_scale(self, apuntes, lineas_by_apunte):
        """Pasa Importe_Total a céntimos con la escala que cuadra con las líneas.

        Devuelve la escala usada (ver HEADER_TOTAL_SCALES).
        """
        debe_by_apunte = {
            id_apunte: sum(
                linea["cents"] for linea in lineas if linea["tipo"] == "D"
            )
            for id_apunte, lineas in lineas_by_apunte.items()
        }
        totals = {
            id_apunte: cabecera["importe_total"]
            for id_apunte, cabecera in apuntes.items()
            if cabecera["importe_total"] is not None
        }

        def matches(scale):
            return sum(
                1
                for id_apunte, total in totals.items()
                if total == debe_by_apunte.get(id_apunte, 0) * scale
            )

        scale = max(HEADER_TOTAL_SCALES, key=matches)
        for id_apunte, total in totals.items():
            apuntes[id_apunte]["importe_total"] = int(round(total / scale))
        return scale

    @api.depends("pending_account_ids.name")
    def _compute_unnamed_account_count(self):
        for wizard in self:
            wizard.unnamed_account_count = len(
                wizard.pending_account_ids.filtered(
                    lambda pending: not (pending.name or "").strip()
                )
            )

    def _analyze_pending(self, apuntes, lineas_by_apunte, partner_names=None):
        """Calcula las subcuentas que no existen y los socios que faltan.

        Resuelve cada línea igual que la importación. Conserva lo que el usuario
        ya completó en un análisis anterior (nombre, tipo y socio elegidos).
        """
        account_mapping = self._get_account_mapping_rules()
        runtime = self._prepare_import_runtime(
            apuntes, lineas_by_apunte, account_mapping, partner_names
        )
        accounts = {}
        partners = {}
        for id_apunte, cabecera in apuntes.items():
            is_payroll = self._is_payroll_header(cabecera)
            for linea in lineas_by_apunte.get(id_apunte) or []:
                if linea.get("error"):
                    continue
                legacy_code = linea["cuenta"]
                payroll_code = (
                    self._payroll_account_code(legacy_code) if is_payroll else None
                )
                self._collect_pending_account(
                    accounts,
                    legacy_code,
                    payroll_code,
                    linea.get("id_proyecto"),
                    account_mapping,
                    runtime,
                )
                if not payroll_code:
                    self._collect_pending_partner(
                        partners, legacy_code, linea.get("descripcion"), runtime
                    )
        self._write_pending(accounts, partners, runtime)

    def _collect_pending_account(
        self, accounts, legacy_code, payroll_code, id_proyecto, account_mapping, runtime
    ):
        if self._match_account_mapping(legacy_code, account_mapping):
            return
        code = payroll_code or self._target_account_code(
            legacy_code, runtime, id_proyecto
        )
        if self._get_exact_account_by_code(code, runtime=runtime):
            return
        entry = accounts.setdefault(code, {"legacy_codes": set(), "lines": 0})
        entry["legacy_codes"].add(legacy_code)
        entry["lines"] += 1

    def _collect_pending_partner(self, partners, legacy_code, description, runtime):
        partner_type = PARTNER_TYPE_BY_ACCOUNT_GROUP.get(legacy_code[:3])
        if partner_type not in PARTNER_REQUIRED_TYPES:
            return
        if self._no_partner_rule(legacy_code, runtime):
            return
        code = self._partner_code_from_account(legacy_code)
        partner = self._resolve_partner_by_aicia_code(
            code, partner_type, runtime=runtime
        ) or self._resolve_partner_by_legacy_name(
            legacy_code, partner_type, runtime=runtime
        )
        if partner:
            return
        entry = partners.setdefault(
            (partner_type, code),
            {
                "legacy_account_code": legacy_code,
                "lines": 0,
                "descriptions": [],
                "name": self._legacy_partner_name(legacy_code, runtime),
            },
        )
        entry["lines"] += 1
        # Pista para elegir el socio a mano: la descripción suele llevar su nombre
        description = (description or "").strip()
        if (
            description
            and description not in entry["descriptions"]
            and len(entry["descriptions"]) < PENDING_DESCRIPTION_SAMPLES
        ):
            entry["descriptions"].append(description)

    def _write_pending(self, accounts, partners, runtime):
        """Sustituye las listas de pendientes conservando lo que puso el usuario."""
        previous_accounts = {
            pending.code: pending for pending in self.pending_account_ids
        }
        previous_partners = {
            (pending.partner_type, pending.code): pending
            for pending in self.pending_partner_ids
        }
        account_vals = []
        for code, entry in sorted(accounts.items()):
            legacy_name = self._legacy_account_name(
                code, entry["legacy_codes"], runtime
            )
            vals = {
                "code": code,
                "legacy_codes": ", ".join(
                    sorted(entry["legacy_codes"])[:PENDING_LEGACY_SAMPLES]
                ),
                "line_count": entry["lines"],
                "name": legacy_name or False,
                "name_source": "legacy" if legacy_name else "user",
                "account_type": self._guess_account_type(code, runtime),
            }
            previous = previous_accounts.get(code)
            if previous:
                vals["account_type"] = previous.account_type
                if previous.name:
                    vals["name"] = previous.name
                    vals["name_source"] = previous.name_source
            account_vals.append(vals)
        partner_vals = []
        for (partner_type, code), entry in sorted(partners.items()):
            previous = previous_partners.get((partner_type, code))
            partner_vals.append(
                {
                    "partner_type": partner_type,
                    "code": code,
                    "legacy_account_code": entry["legacy_account_code"],
                    "line_count": entry["lines"],
                    "line_descriptions": " | ".join(entry["descriptions"]),
                    "new_partner_name": (
                        previous.new_partner_name if previous else entry["name"]
                    )
                    or False,
                    "partner_id": previous.partner_id.id if previous else False,
                }
            )
        self.pending_account_ids.unlink()
        self.pending_partner_ids.unlink()
        self.write(
            {
                "pending_account_ids": [(0, 0, vals) for vals in account_vals],
                "pending_partner_ids": [(0, 0, vals) for vals in partner_vals],
            }
        )

    def _legacy_account_names(self, runtime):
        """Nombres del sistema legado según las reglas de recodificación.

        Devuelve ``(por cuenta legada, reglas por subcuenta destino)``.
        """
        if "legacy_account_names" not in runtime:
            rules = self.env["aicia.account.pgc.recode.rule"].search(
                [("company_id", "=", self.env.company.id)], order="old_code"
            )
            by_legacy = {}
            by_target = {}
            for rule in rules:
                if (rule.old_name or "").strip():
                    by_legacy[rule.old_code] = rule.old_name.strip()
                if rule.status != "discarded" and rule.proposed_code:
                    by_target.setdefault(rule.proposed_code, []).append(rule)
            runtime["legacy_account_names"] = (by_legacy, by_target)
        return runtime["legacy_account_names"]

    def _legacy_account_name(self, code, legacy_codes, runtime):
        """Nombre de una subcuenta según el sistema legado, o None si no se sabe.

        - Cuenta de 9 dígitos (regla sin socio): el nombre de la regla o el de la
          cuenta legada.
        - Subcuenta de una regla de recodificación: el nombre legado si solo una
          regla va a ella; si van varias, la etiqueta de la cuenta destino.
        - Cuenta principal de los empleados (460000, 629000, 640000): su nombre
          del PGC.
        - Cuenta de 5 dígitos + "0": el nombre de la cuenta legada general del
          grupo (código terminado en 0000).
        """
        if code in EMPLOYEE_MAIN_ACCOUNTS:
            return EMPLOYEE_MAIN_ACCOUNTS[code]
        by_legacy, by_target = self._legacy_account_names(runtime)
        if len(code) > ACCOUNT_CODE_LENGTH:
            rule = self._no_partner_rule(code, runtime)
            return (rule and rule["name"]) or by_legacy.get(code)
        target_rules = by_target.get(code, [])
        if len(target_rules) == 1:
            rule = target_rules[0]
            return (rule.old_name or rule.target_label or "").strip() or None
        for rule in target_rules:
            if (rule.target_label or "").strip():
                return rule.target_label.strip()
        for legacy_code in sorted(legacy_codes):
            if code == self._odoo_account_code(legacy_code):
                name = by_legacy.get(legacy_code[:ACCOUNT_PREFIX_LENGTH] + "0000")
                if name:
                    return name
        return None

    def _create_pending_accounts(self):
        """Crea las subcuentas pendientes. Devuelve {código: (nombre, líneas)}.

        Se llama justo después de ``_analyze_pending``, así que ninguna existe.
        """
        Account = self.env["account.account"]
        company = self.env.company
        created = {}
        for pending in self.pending_account_ids:
            name = pending.name.strip()
            Account.create(
                {
                    "code": pending.code,
                    "name": name,
                    "account_type": pending.account_type,
                    "company_ids": [(4, company.id)],
                }
            )
            created[pending.code] = (name, pending.line_count)
        return created

    def _resolve_pending_partners(self, activity_log=None):
        """Da socio a cada proveedor o cliente pendiente y le guarda el código.

        Usa el socio elegido por el usuario; si no eligió ninguno, crea el
        contacto con el nombre propuesto (Plan_Contable). Sin ninguno de los dos,
        sus apuntes no se importan. Devuelve los contactos creados.
        """
        PartnerCode = self.env["aicia.partner.code"]
        Partner = self.env["res.partner"]
        created = Partner.browse()
        for pending in self.pending_partner_ids:
            partner = pending.partner_id
            name = (pending.new_partner_name or "").strip()
            if not partner and name:
                rank_field = (
                    "supplier_rank"
                    if pending.partner_type == "supplier"
                    else "customer_rank"
                )
                partner = Partner.create({"name": name, rank_field: 1})
                created |= partner
            if not partner:
                continue
            domain = [
                ("partner_type", "=", pending.partner_type),
                ("code", "=", pending.code),
            ]
            if not PartnerCode.search_count(domain, limit=1):
                PartnerCode.create(
                    {
                        "partner_id": partner.id,
                        "partner_type": pending.partner_type,
                        "code": pending.code,
                    }
                )
        if created:
            self._append_import_activity(
                activity_log,
                "info",
                _("%d proveedores o clientes creados con el nombre del Plan_Contable.")
                % len(created),
            )
        return created

    def _load_projects(self, projects, bosses=None, memories=None, activity_log=None):
        """Crea las cuentas analíticas que faltan y actualiza sus datos.

        ``projects`` es el resultado de _parse_projects. Las cuentas nuevas
        llevan el nombre, el convenio y las observaciones del legado; en las que
        ya existen no se tocan. Después, en todas salvo la del proyecto general,
        se actualizan los datos de PROJECT_SYNC_FIELDS y el responsable (ver
        _update_projects). Devuelve las cuentas creadas.
        """
        created = self._create_missing_projects(projects, activity_log)
        general = (projects or {}).get(GENERAL_PROJECT_CODE, {})
        created |= self._create_team_general_accounts(
            general.get("general_departments", set()), activity_log)
        self._update_projects(projects, bosses, memories, activity_log)
        return created

    def _create_missing_projects(self, projects, activity_log=None):
        """Crea las cuentas analíticas de los proyectos que aún no existen.

        Usa el plan de las cuentas analíticas con código o, si no hay ninguna,
        el primero. Devuelve las cuentas creadas.
        """
        Analytic = self.env["account.analytic.account"]
        if not projects:
            return Analytic.browse()
        existing = set(
            Analytic.with_context(active_test=False)
            .search([("code", "in", sorted(projects))])
            .mapped("code")
        )
        missing = {
            code: values for code, values in projects.items() if code not in existing
        }
        if not missing:
            return Analytic.browse()
        plan = (
            Analytic.search([("code", "!=", False)], order="id", limit=1).plan_id
            or self.env["account.analytic.plan"].search([], order="id", limit=1)
        )
        if not plan:
            raise UserError(
                _("Crea un plan analítico antes de importar los proyectos.")
            )
        created = Analytic.create(
            [
                {
                    "code": code,
                    "name": values.get("name") or _("Proyecto %s") % code,
                    "plan_id": plan.id,
                    "company_id": self.env.company.id,
                    **{
                        key: values[key]
                        for key in ("sujeto_convenio", "observaciones")
                        if key in values
                    },
                }
                for code, values in sorted(missing.items())
            ]
        )
        self._append_import_activity(
            activity_log,
            "info",
            _("%d cuentas analíticas creadas desde la hoja Proyectos.") % len(created),
        )
        return created

    def _create_team_general_accounts(self, departments, activity_log=None):
        """Cuenta general de cada equipo: «<grupo> – CUENTA GENERAL».

        Lleva la referencia 0-<ID_Departamento> y el grupo de trabajo, para que
        la vea su Jefe de Equipo. Los apuntes del proyecto 0 siguen en la cuenta
        general de AICIA (referencia 0). El departamento 0 es la propia AICIA y
        los departamentos sin grupo de trabajo se omiten. Devuelve las creadas.
        """
        Analytic = self.env["account.analytic.account"]
        codes = {
            WORK_GROUP_CODE_PREFIX + department: f"{GENERAL_PROJECT_CODE}-{department}"
            for department in departments
            if department and department != GENERAL_PROJECT_CODE
        }
        if not codes:
            return Analytic.browse()
        existing = set(
            Analytic.with_context(active_test=False)
            .search([("code", "in", list(codes.values()))])
            .mapped("code")
        )
        groups = self.env["portal.work.group"].search([("code", "in", list(codes))], order="id")
        plan = (
            Analytic.search([("code", "!=", False)], order="id", limit=1).plan_id
            or self.env["account.analytic.plan"].search([], order="id", limit=1)
        )
        values = [
            {
                "code": codes[group.code],
                "name": f"{group.name} – CUENTA GENERAL",
                "work_group_id": group.id,
                "plan_id": plan.id,
                "company_id": self.env.company.id,
            }
            for group in groups
            if codes[group.code] not in existing
        ]
        if not values:
            return Analytic.browse()
        created = Analytic.create(values)
        self._append_import_activity(
            activity_log, "info",
            _("%d cuentas generales de equipo creadas.") % len(created))
        return created

    def _update_projects(self, projects, bosses=None, memories=None, activity_log=None):
        """Actualiza los datos del legado en las cuentas analíticas.

        Solo escribe lo que cambia y nunca toca la cuenta del proyecto general.
        El grupo de trabajo es el del departamento del proyecto (código
        ET-<ID_Departamento>); si el departamento no tiene grupo, se deja el
        que haya y se avisa en el log. El responsable sale de
        Proyectos_Personal (ver _project_responsible); si ningún jefe del
        proyecto tiene usuario, se deja el que haya. Devuelve las cuentas
        modificadas.
        """
        Analytic = self.env["account.analytic.account"]
        codes = sorted(set(projects or {}) - {GENERAL_PROJECT_CODE})
        if not codes:
            return Analytic.browse()
        users = self._users_by_personal_code() if bosses is not None else {}
        groups = {
            group.code: group
            for group in self.env["portal.work.group"].search(
                [("code", "=like", WORK_GROUP_CODE_PREFIX + "%")]
            )
        }
        departments_without_group = set()
        updated = Analytic.browse()
        accounts = Analytic.with_context(active_test=False).search(
            [("code", "in", codes)]
        )
        for account in accounts:
            values = dict(projects[account.code])
            department = values.get("department")
            if department is not None:
                group = groups.get(WORK_GROUP_CODE_PREFIX + department)
                if group:
                    values["work_group_id"] = group
                else:
                    departments_without_group.add(department)
            if memories is not None:
                values["memoria"] = memories.get(account.code) or False
            if bosses is not None:
                responsible = self._project_responsible(
                    account, bosses.get(account.code, []), values.get("boss"), users
                )
                if responsible:
                    values["responsible_id"] = responsible
            changes = self._project_changes(account, values)
            if changes:
                account.write(changes)
                updated |= account
        self._append_import_activity(
            activity_log,
            "info",
            _("%d cuentas analíticas actualizadas con los datos de la hoja Proyectos.")
            % len(updated),
        )
        if departments_without_group:
            self._append_import_activity(
                activity_log,
                "warning",
                _("Departamentos sin grupo de trabajo %(prefix)s<id>: %(codes)s.")
                % {
                    "prefix": WORK_GROUP_CODE_PREFIX,
                    "codes": ", ".join(
                        sorted(departments_without_group, key=lambda c: (len(c), c))
                    ),
                },
            )
        return updated

    @staticmethod
    def _project_changes(account, values):
        """Valores de ``values`` que difieren de los de la cuenta analítica."""
        changes = {}
        for key in (*PROJECT_SYNC_FIELDS, "work_group_id", "responsible_id"):
            if key not in values:
                continue
            new = values[key]
            field = account._fields[key]
            if field.type == "many2one":
                if account[key] != new:
                    changes[key] = new.id
            elif field.type == "float":
                if float_compare(account[key], new, precision_digits=2):
                    changes[key] = new
            elif (account[key] or False) != (new or False):
                changes[key] = new
        return changes

    def _users_by_personal_code(self):
        """{ID_Personal: usuario} de los contactos con código AICIA de personal.

        El usuario es el del empleado cuyo contacto de trabajo es ese contacto
        o, si no, el propio usuario del contacto.
        """
        codes = self.env["aicia.partner.code"].search(
            [("partner_type", "=", "employee")]
        )
        employee_users = {}
        Employee = self.env.get("hr.employee")
        if Employee is not None:
            employees = Employee.search(
                [
                    ("work_contact_id", "in", codes.partner_id.ids),
                    ("user_id", "!=", False),
                ],
                order="id",
            )
            for employee in employees:
                employee_users.setdefault(employee.work_contact_id, employee.user_id)
        users = {}
        for partner_code in codes:
            partner = partner_code.partner_id
            user = employee_users.get(partner) or partner.user_ids[:1]
            if user:
                users[partner_code.code] = user
        return users

    @staticmethod
    def _project_responsible(account, boss_codes, sheet_boss, users):
        """Responsable del proyecto entre sus jefes de Proyectos_Personal.

        Con varios jefes se queda el responsable actual si es uno de ellos; si
        no, el Jefe_Proyecto de la hoja Proyectos si es uno de ellos; si no, el
        primero. Devuelve None si ningún jefe tiene usuario.
        """
        candidates = [users[code] for code in boss_codes if code in users]
        if not candidates:
            return None
        if account.responsible_id in candidates:
            return account.responsible_id
        if sheet_boss in boss_codes and sheet_boss in users:
            return users[sheet_boss]
        return candidates[0]

    def _load_personal_codes(self, rows, activity_log=None):
        """Carga los códigos AICIA de empleado de la hoja Personal.

        Usa el mismo emparejamiento que el asistente de la hoja Personal; no
        cambia los códigos que ya existen. Devuelve sus estadísticas.
        """
        if rows is None:
            return None
        CodeWizard = self.env["aicia.partner.code.import.wizard"]
        stats = CodeWizard._apply(CodeWizard._match_rows(rows), dry_run=False)
        self._append_import_activity(
            activity_log,
            "info",
            _(
                "Hoja Personal: %(created)d códigos de empleado creados, "
                "%(existing)d ya existían, %(conflicts)d en conflicto."
            )
            % stats,
        )
        return stats

    # ── Cuadre por proyecto ──────────────────────────────────────────────────

    @staticmethod
    def _balance_kind(account_code):
        """0 = resultados (grupos 6 y 7), 1 = balance (resto)."""
        return 0 if str(account_code or "")[:1] in ("6", "7") else 1

    def _check_project_balances(self, apuntes, lineas_by_apunte, projects=None):
        """Compara el Debe − Haber de cada proyecto en el Excel y en Odoo.

        Excel: las líneas de los asientos leídos, por ID_Proyecto. Odoo: las
        líneas de los asientos importados con esos números y fechas (en borrador
        o confirmados), por cuenta analítica. Ambos se separan en resultados
        (grupos 6 y 7) y balance (resto). Devuelve ``{"projects": n,
        "differences": [...]}`` con las diferencias de mayor a menor.
        """
        excel = defaultdict(lambda: [0, 0])
        for id_apunte in apuntes:
            for linea in lineas_by_apunte.get(id_apunte) or []:
                code = self._project_code(linea.get("id_proyecto"))
                if code is None or linea.get("error"):
                    continue
                sign = 1 if linea["tipo"] == "D" else -1
                excel[code][self._balance_kind(linea["cuenta"])] += (
                    sign * linea["cents"]
                )
        odoo, analytic_count = self._odoo_project_balances(apuntes)
        differences = []
        for code in sorted(set(excel) | set(odoo)):
            excel_amounts = excel.get(code, [0, 0])
            odoo_amounts = odoo.get(code, [0, 0])
            if excel_amounts == odoo_amounts:
                continue
            if not analytic_count.get(code):
                reason = _("Sin cuenta analítica con ese código")
            elif analytic_count[code] > 1:
                reason = _("Varias cuentas analíticas con ese código")
            else:
                reason = _("Líneas no importadas o con otro proyecto")
            differences.append(
                {
                    "code": code,
                    "name": (projects or {}).get(code) or "",
                    "excel": [amount / 100 for amount in excel_amounts],
                    "odoo": [amount / 100 for amount in odoo_amounts],
                    "reason": reason,
                }
            )
        differences.sort(
            key=lambda diff: -sum(
                abs(excel_amount - odoo_amount)
                for excel_amount, odoo_amount in zip(diff["excel"], diff["odoo"])
            )
        )
        return {"projects": len(set(excel) | set(odoo)), "differences": differences}

    def _odoo_project_balances(self, apuntes):
        """Debe − Haber en céntimos por código de proyecto de lo importado.

        Devuelve ``({código: [resultados, balance]}, {código: nº de cuentas
        analíticas con ese código})``.
        """
        balances = defaultdict(lambda: [0, 0])
        numbers = sorted({str(cabecera["numero"]) for cabecera in apuntes.values()})
        dates = [cabecera["fecha"] for cabecera in apuntes.values()]
        lines = self.env["account.move.line"].search_read(
            [
                ("move_id.numero_asiento_aicia", "in", numbers),
                ("date", ">=", min(dates)),
                ("date", "<=", max(dates)),
                ("analytic_distribution", "!=", False),
            ],
            ["balance", "account_id", "analytic_distribution"],
        )
        account_ids = {line["account_id"][0] for line in lines}
        account_codes = {
            account.id: account.code
            for account in self.env["account.account"].browse(account_ids)
        }
        analytic_ids = {
            int(key)
            for line in lines
            for keys in line["analytic_distribution"]
            for key in keys.split(",")
        }
        analytic_codes = {
            analytic.id: analytic.code
            for analytic in self.env["account.analytic.account"].browse(analytic_ids)
        }
        for line in lines:
            kind = self._balance_kind(account_codes[line["account_id"][0]])
            for keys, percent in line["analytic_distribution"].items():
                for key in keys.split(","):
                    code = analytic_codes.get(int(key))
                    if code:
                        balances[code][kind] += int(
                            round(line["balance"] * percent)
                        )
        analytic_count = defaultdict(int)
        for analytic in self.env["account.analytic.account"].search(
            [("code", "!=", False)]
        ):
            analytic_count[analytic.code] += 1
        return balances, analytic_count

    @staticmethod
    def _is_payroll_header(cabecera):
        """Asiento de nómina: Numero_Documento empieza por "NO-"."""
        return str(cabecera.get("numero_documento", "") or "").upper().startswith("NO-")

    def _action_apply_account_mappings_to_existing_move_lines(self):
        """Aplica los mapeos guardados sobre apuntes contables ya existentes."""
        self.ensure_one()
        activity_log = []
        self._append_import_activity(
            activity_log,
            "info",
            _(
                "No se han indicado archivos Excel; se revisarán los apuntes "
                "contables existentes con el mapeo de cuentas guardado."
            ),
        )

        results = []
        moved_count = skipped_count = 0
        processed_line_ids = set()
        mapping_rules = self._get_account_mapping_rules()
        for source_code, target_account in mapping_rules.get("prefixes", mapping_rules):
            if self.env.company not in target_account.company_ids:
                skipped_count += 1
                msg = _(
                    "Mapeo %(source)s omitido: la cuenta destino %(target)s "
                    "no pertenece a la compañía actual."
                ) % {
                    "source": source_code,
                    "target": target_account.display_name,
                }
                results.append({"status": "skipped", "ref": source_code, "msg": msg})
                self._append_import_activity(activity_log, "warning", msg)
                continue

            source_accounts = self._get_source_accounts_for_mapping(
                source_code, target_account
            )
            if not source_accounts:
                skipped_count += 1
                msg = _(
                    "Mapeo %(source)s omitido: no existe ninguna cuenta origen "
                    "en Odoo para ese código."
                ) % {"source": source_code}
                results.append({"status": "skipped", "ref": source_code, "msg": msg})
                self._append_import_activity(activity_log, "info", msg)
                continue

            domain = [
                ("company_id", "=", self.env.company.id),
                ("account_id", "in", source_accounts.ids),
            ]
            if processed_line_ids:
                domain.append(("id", "not in", list(processed_line_ids)))
            move_lines = self.env["account.move.line"].search(domain)
            if not move_lines:
                skipped_count += 1
                msg = _(
                    "Mapeo %(source)s → %(target)s sin apuntes pendientes de mover."
                ) % {
                    "source": source_code,
                    "target": target_account.display_name,
                }
                results.append({"status": "skipped", "ref": source_code, "msg": msg})
                self._append_import_activity(activity_log, "info", msg)
                continue

            move_lines.with_context(check_move_validity=False).write(
                {"account_id": target_account.id}
            )
            processed_line_ids.update(move_lines.ids)
            moved_count += len(move_lines)
            msg = _(
                "Mapeo %(source)s → %(target)s aplicado a %(count)d apuntes."
            ) % {
                "source": source_code,
                "target": target_account.display_name,
                "count": len(move_lines),
            }
            results.append({"status": "created", "ref": source_code, "msg": msg})
            self._append_import_activity(activity_log, "success", msg)

        if not mapping_rules.get("prefixes", mapping_rules):
            msg = _("No hay mapeos de cuentas configurados.")
            results.append({"status": "skipped", "ref": "-", "msg": msg})
            self._append_import_activity(activity_log, "warning", msg)
            skipped_count = 1

        self._append_import_activity(
            activity_log,
            "success" if moved_count else "warning",
            _(
                "Revisión finalizada: %(moved)d apuntes movidos, "
                "%(skipped)d mapeos sin cambios."
            )
            % {"moved": moved_count, "skipped": skipped_count},
        )
        self._reload_account_mapping_ids()
        self.write(
            {
                "state": "done",
                "total_created": moved_count,
                "total_skipped": skipped_count,
                "total_errors": 0,
                "total_warnings": 0,
                "import_log": self._build_log_html(
                    results, set(), {}, activity_log
                ),
            }
        )
        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "views": [(False, "form")],
            "target": "new",
        }

    # ── Utilidades de lectura de celdas ───────────────────────────────────────

    @staticmethod
    def _cell(row, index):
        """Valor de la celda o None si no existe la columna o la fila es corta."""
        if index is None or len(row) <= index:
            return None
        return row[index]

    @staticmethod
    def _is_flag_set(value) -> bool:
        """Interpreta una marca Sí/No del legado: booleano, número o texto."""
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        return str(value or "").strip().lower() in FLAG_TRUE_VALUES

    @staticmethod
    def _column_indexes(ws, columns: dict, label: str, optional=()) -> dict:
        """Devuelve la posición de cada columna lógica según la cabecera de la hoja.

        Las claves de `optional` pueden faltar y devuelven None. Si falta otra
        columna obligatoria, lanza UserError con los nombres que faltan.
        """
        first_row = next(ws.iter_rows(max_row=1, values_only=True), ())
        positions = {
            str(value or "").strip().lower(): index
            for index, value in enumerate(first_row)
        }
        indexes = {}
        missing = []
        for key, header in columns.items():
            indexes[key] = positions.get(header.lower())
            if indexes[key] is None and key not in optional:
                missing.append(header)
        if missing:
            raise UserError(
                _("El archivo %(label)s no tiene las columnas: %(columns)s.")
                % {"label": label, "columns": ", ".join(missing)}
            )
        return indexes

    @staticmethod
    def _select_worksheet(wb, header_name: str):
        """Devuelve la hoja cuya primera fila contiene header_name, o None."""
        for ws in wb.worksheets:
            first_row = next(ws.iter_rows(max_row=1, values_only=True), ())
            headers = {str(value or "").strip().lower() for value in first_row}
            if header_name.lower() in headers:
                return ws
        return None

    @staticmethod
    def _to_cents(value) -> int:
        """Convierte un importe del Excel (céntimos) a entero.

        Lanza ValueError/TypeError si el valor no es numérico.
        """
        if value is None or value == "":
            return 0
        return int(round(float(value)))

    # ── Parseo de la hoja Apuntes ─────────────────────────────────────────────

    def _parse_apuntes(self, ws) -> dict:
        """Lee la hoja Apuntes y devuelve {ID_Apunte: cabecera_dict}.

        Solo incluye apuntes Validado=True y Anulado=False (si skip_anulados).
        Importe_Total queda en la escala del fichero; ver
        ``_apply_header_total_scale``.
        """
        apuntes = {}
        filas_con_id = 0
        c = self._column_indexes(
            ws,
            APUNTES_COLUMNS,
            SHEET_APUNTES,
            optional=("importe_total", "clase_apunte"),
        )
        for row in ws.iter_rows(min_row=2, values_only=True):
            id_apunte = self._cell(row, c["id"])
            if id_apunte is None:
                continue
            filas_con_id += 1
            try:
                id_apunte = int(float(id_apunte))
            except (ValueError, TypeError):
                id_apunte = str(id_apunte).strip()

            validado = self._cell(row, c["validado"])
            anulado = self._cell(row, c["anulado"])

            if not self._is_flag_set(validado):
                continue
            if self.skip_anulados and self._is_flag_set(anulado):
                continue

            numero_raw = self._cell(row, c["numero"])
            try:
                numero_key = int(float(numero_raw))
            except (ValueError, TypeError):
                numero_key = str(numero_raw).strip()

            # Importe_Total de la cabecera. Solo sirve para avisar si no coincide
            # con la suma de las líneas; None si falta o no es válido.
            importe_total = self._cell(row, c["importe_total"])
            try:
                importe_total = (
                    None
                    if importe_total is None or importe_total == ""
                    else self._to_cents(importe_total)
                )
            except (ValueError, TypeError):
                importe_total = None

            clase_raw = self._cell(row, c["clase_apunte"])

            # Clave: ID_Apunte (col 0) — es la clave de unión con el fichero de líneas.
            # Numero_Apunte (col 1) se guarda en "numero" y se usa como nº de asiento AICIA.
            apuntes[id_apunte] = {
                "id": id_apunte,
                "numero": numero_key,
                "fecha": self._parse_fecha_contable(self._cell(row, c["fecha"])),
                "descripcion": str(self._cell(row, c["descripcion"]) or "").strip(),
                "numero_documento": str(
                    self._cell(row, c["numero_documento"]) or ""
                ).strip(),
                "importe_total": importe_total,
                "clase_apunte": str(clase_raw or "").strip().upper(),
            }

        if not apuntes:
            raise UserError(
                _(
                    "La hoja Apuntes no contiene asientos válidos "
                    "(Validado=True, Anulado=False). Hoja leída: '%(hoja)s', "
                    "filas con ID_Apunte: %(filas)s."
                )
                % {"hoja": ws.title, "filas": filas_con_id}
            )
        return apuntes

    # ── Parseo de la hoja Lineas_Apunte ───────────────────────────────────────

    def _parse_lineas(self, ws) -> dict:
        """Lee la hoja Lineas_Apunte y devuelve {ID_Apunte: [linea_dict, ...]}.

        Cada línea lleva su importe en céntimos enteros ("cents") para sumar sin
        errores de coma flotante. Las líneas con importe o tipo inválidos llevan
        el motivo en "error" y hacen fallar el asiento al que pertenecen.
        """
        lineas_by_apunte = defaultdict(list)
        c = self._column_indexes(ws, LINEAS_COLUMNS, SHEET_LINEAS)
        for row in ws.iter_rows(min_row=2, values_only=True):
            id_apunte = self._cell(row, c["id_apunte"])
            if id_apunte is None:
                continue
            # Normalizar a int para que el cruce con Apuntes funcione
            # independientemente del tipo devuelto por openpyxl (int/float/str)
            try:
                id_apunte = int(float(id_apunte))
            except (ValueError, TypeError):
                id_apunte = str(id_apunte).strip()
            cuenta_raw = self._cell(row, c["cuenta"])
            if isinstance(cuenta_raw, (int, float)):
                cuenta = str(int(cuenta_raw)).zfill(9)
            else:
                cuenta = str(cuenta_raw or "").strip().zfill(9)
            tipo = str(self._cell(row, c["tipo"]) or "").strip().upper()
            descripcion = str(self._cell(row, c["descripcion"]) or "").strip()

            error = None
            cents = 0
            importe_raw = self._cell(row, c["importe"])
            try:
                cents = self._to_cents(importe_raw)
            except (ValueError, TypeError):
                error = _("Importe no numérico '%s'") % importe_raw
            if not error and cents < 0:
                error = _("Importe negativo '%s'") % importe_raw
            if not error and tipo not in ("D", "H"):
                error = _("Tipo_Contable inválido '%s' (debe ser D o H)") % tipo

            # ID_Proyecto → cuenta analítica (col 4)
            id_proyecto_raw = self._cell(row, c["id_proyecto"])
            try:
                id_proyecto = int(float(id_proyecto_raw)) if id_proyecto_raw is not None else None
            except (ValueError, TypeError):
                id_proyecto = str(id_proyecto_raw).strip() if id_proyecto_raw else None

            importe = round(cents / 100, 2)
            lineas_by_apunte[id_apunte].append(
                {
                    "cuenta": cuenta,
                    "descripcion": descripcion,
                    "cents": cents,
                    "tipo": tipo,
                    "debit": importe if tipo == "D" else 0.0,
                    "credit": importe if tipo == "H" else 0.0,
                    "id_proyecto": id_proyecto,
                    "error": error,
                }
            )

        return lineas_by_apunte

    # ── Procesamiento de un asiento ───────────────────────────────────────────

    def _process_asiento(
        self,
        cabecera: dict,
        lineas: list,
        missing_accounts: set,
        missing_partners: dict,
        account_mapping: dict = None,
        runtime: dict | None = None,
    ) -> dict:
        """Crea un account.move a partir de la cabecera y sus líneas.

        El total del asiento es siempre la suma de sus líneas (en céntimos). Si
        la cabecera trae un Importe_Total distinto, no se usa: el asiento se
        importa igual y la diferencia solo queda anotada en el log.
        """
        legacy_number = str(cabecera["numero"])
        # ── Detectar si es un asiento de nómina ──────────────────────────────
        # Criterio: Numero_Documento empieza por "NO-" (insensible a mayúsculas).
        # Solo afecta al diario: las nóminas van siempre al diario misceláneo.
        is_nomina = self._is_payroll_header(cabecera)
        nomina_tag = " 💼" if is_nomina else ""

        # Detectar el diario automáticamente según las cuentas de las líneas
        journal = self._get_journal_for_lines(lineas, is_nomina=is_nomina, runtime=runtime)
        # Idempotencia: busca en el diario detectado usando una marca técnica. El
        # legado vuelve a numerar desde 1 cada año, así que cuenta el año.
        legacy_marker = self._legacy_import_marker(legacy_number)
        year = cabecera["fecha"].year
        existing_key = (journal.id, legacy_marker, year)
        runtime = runtime or {}
        existing = runtime.get("existing_moves", {}).get(existing_key)
        if existing and not isinstance(existing, dict):
            existing = {
                "id": existing.id,
                "state": existing.state,
            }
        if not existing:
            existing_move = self.env["account.move"].search(
                [
                    ("journal_id", "=", journal.id),
                    ("state", "in", ["draft", "posted"]),
                    ("narration", "ilike", legacy_marker),
                    ("date", ">=", date(year, 1, 1)),
                    ("date", "<=", date(year, 12, 31)),
                ],
                limit=1,
            )
            if existing_move:
                existing = {"id": existing_move.id, "state": existing_move.state}
                runtime.setdefault("existing_moves", {})[existing_key] = existing
        if existing:
            state_label = {"draft": "borrador", "posted": "confirmado"}.get(
                existing["state"], existing["state"]
            )
            return {
                "status": "skipped",
                "ref": legacy_number,
                "msg": _(
                    "Asiento Nº %s%s ya existe en Odoo (ID %d, estado: %s). "
                    "Elimínalo o resetéalo a borrador para poder reimportarlo."
                ) % (legacy_number, nomina_tag, existing["id"], state_label),
            }

        # Construir líneas del asiento
        line_vals = []
        errors = []
        line_warnings = []
        for linea in lineas:
            vals, error, warning = self._build_line_vals(
                linea,
                cabecera["descripcion"],
                missing_accounts,
                missing_partners,
                account_mapping,
                runtime=runtime,
                is_nomina=is_nomina,
            )
            if error:
                errors.append(error)
            else:
                line_vals.append((0, 0, vals))
                if warning:
                    line_warnings.append(warning)

        if errors:
            return {
                "status": "error",
                "ref": legacy_number,
                "msg": _("Asiento Nº %s%s — errores en líneas: %s")
                % (legacy_number, nomina_tag, "; ".join(errors)),
            }
        if not line_vals:
            return {
                "status": "error",
                "ref": legacy_number,
                "msg": _("Asiento Nº %s%s no generó ninguna línea válida.")
                % (legacy_number, nomina_tag),
            }

        # ── Totales a partir de las líneas (enteros en céntimos) ─────────────
        debe_cents = sum(linea["cents"] for linea in lineas if linea["tipo"] == "D")
        haber_cents = sum(linea["cents"] for linea in lineas if linea["tipo"] == "H")
        if debe_cents != haber_cents:
            return {
                "status": "error",
                "ref": legacy_number,
                "msg": _(
                    "Asiento Nº %s%s no cuadra: Debe=%.2f Haber=%.2f (diferencia=%.2f)"
                ) % (
                    legacy_number,
                    nomina_tag,
                    debe_cents / 100,
                    haber_cents / 100,
                    abs(debe_cents - haber_cents) / 100,
                ),
            }

        # El Importe_Total de la cabecera no se usa como total: solo se compara
        # con la suma de las líneas para anotar en el log los descuadres del legado.
        header_cents = cabecera.get("importe_total")
        header_mismatch = None
        if header_cents is not None and header_cents != debe_cents:
            header_mismatch = {
                "ref": legacy_number,
                "header": header_cents / 100,
                "lines": debe_cents / 100,
            }

        move_vals = {
            "ref": self._build_move_ref(cabecera) or False,
            "name": "/",
            "date": cabecera["fecha"],
            "journal_id": journal.id,
            "line_ids": line_vals,
            "narration": self._build_move_narration(cabecera, legacy_number),
            "numero_asiento_aicia": legacy_number,
        }

        try:
            with self.env.cr.savepoint():
                move = self.env["account.move"].create(move_vals)
        except Exception as exc:
            return {
                "status": "error",
                "ref": legacy_number,
                "msg": _("Error al crear asiento Nº %s%s: %s")
                % (legacy_number, nomina_tag, str(exc)),
            }
        runtime.setdefault("existing_moves", {})[existing_key] = move

        needs_review = bool(line_warnings)
        post_error = None
        if not needs_review and self.move_state == "posted":
            try:
                with self.env.cr.savepoint():
                    move.action_post()
            except Exception as exc:
                post_error = str(exc)

        totals = {"debe_cents": debe_cents, "haber_cents": haber_cents}
        reasons = []
        if line_warnings:
            refs_uniq = sorted({w.split("'")[1] for w in line_warnings if "'" in w})
            reasons.append(
                _("contactos no resueltos: %s")
                % (", ".join(refs_uniq) if refs_uniq else "; ".join(line_warnings))
            )
        if post_error:
            reasons.append(_("no se pudo confirmar: %s") % post_error)
        if reasons:
            return {
                "status": "warning",
                "ref": legacy_number,
                "msg": _(
                    "Asiento Nº %s%s creado en BORRADOR (ID Odoo %d) — %s"
                ) % (legacy_number, nomina_tag, move.id, "; ".join(reasons)),
                "header_mismatch": header_mismatch,
                **totals,
            }
        return {
            "status": "created",
            "ref": legacy_number,
            "msg": _("Asiento Nº %s%s creado (ID Odoo %d).")
            % (legacy_number, nomina_tag, move.id),
            "header_mismatch": header_mismatch,
            **totals,
        }

    def _build_line_vals(
        self,
        linea: dict,
        asiento_desc: str,
        missing_accounts: set,
        missing_partners: dict,
        account_mapping: dict = None,
        runtime: dict | None = None,
        is_nomina: bool = False,
    ) -> tuple:
        """Construye el dict de valores para una account.move.line.

        La cuenta legada de 9 dígitos se divide en:
          - 5 primeros + "0" → cuenta contable de Odoo
          - 4 últimos         → código AICIA del contacto (aicia.partner.code),
                                único por tipo de tercero

        Solo los grupos de cuenta con tipo de tercero (personal, proveedor,
        cliente) llevan contacto. Devuelve (vals, error, warning). Si no existe
        contacto con ese código, la línea se crea sin contacto y se devuelve un
        aviso.
        """
        if linea.get("error"):
            return None, linea["error"], None

        legacy_account_code = linea["cuenta"]
        payroll_code = None
        if is_nomina:
            payroll_code = self._payroll_account_code(legacy_account_code)

        id_proyecto = linea.get("id_proyecto")
        account, _origin = self._resolve_account(
            legacy_account_code,
            missing_accounts,
            account_mapping,
            runtime=runtime,
            id_proyecto=id_proyecto,
            target_code=payroll_code,
        )
        if not account:
            return None, _(
                "Cuenta '%(account)s' no encontrada en el plan contable "
                "(cuenta legada: %(legacy)s)."
            ) % {
                "account": payroll_code
                or self._target_account_code(legacy_account_code, runtime, id_proyecto),
                "legacy": legacy_account_code,
            }, None

        partner = None
        warning_msg = None
        partner_type = (
            None
            if payroll_code
            else PARTNER_TYPE_BY_ACCOUNT_GROUP.get(legacy_account_code[:3])
        )
        if not partner_type:
            self._log_partner_decision(
                runtime, "sin_tipo", None, None, legacy_account_code, None
            )
        if partner_type and self._no_partner_rule(legacy_account_code, runtime):
            # Cuenta sin socio por criterio contable: sin contacto y sin aviso
            self._log_partner_decision(
                runtime, "regla_sin_socio", partner_type, None, legacy_account_code, None
            )
            partner_type = None
            if runtime is not None:
                runtime["no_partner_lines"] = runtime.get("no_partner_lines", 0) + 1
        if partner_type:
            partner_code = self._partner_code_from_account(legacy_account_code)
            partner = self._resolve_partner_by_aicia_code(
                partner_code, partner_type, runtime=runtime
            )
            reason = "encontrado" if partner else "no_encontrado"
            if not partner and partner_type in PARTNER_REQUIRED_TYPES:
                partner = self._resolve_partner_by_legacy_name(
                    legacy_account_code, partner_type, runtime=runtime
                )
                if partner:
                    reason = "encontrado_por_nombre"
            self._log_partner_decision(
                runtime,
                reason,
                partner_type,
                partner_code,
                legacy_account_code,
                partner,
            )
            if not partner:
                message = _(
                    "Contacto no encontrado para el código AICIA '%(code)s' de tipo "
                    "%(type)s (cuenta legada: %(legacy)s)"
                ) % {
                    "code": partner_code,
                    "type": PARTNER_TYPE_LABELS[partner_type],
                    "legacy": legacy_account_code,
                }
                if missing_partners is not None:
                    missing_partners[(partner_type, partner_code)] = legacy_account_code
                if partner_type in PARTNER_REQUIRED_TYPES:
                    # Sin socio no se crea el apunte: se reimporta cuando exista
                    return None, message, None
                warning_msg = message

        # ── Distribución analítica por ID_Proyecto (100%) ────────────────────
        # ID_Proyecto=0 es un proyecto válido ([0] AICIA), por lo que se debe
        # distinguir explícitamente de la ausencia de valor (None).
        analytic_distribution = {}
        if id_proyecto is not None:
            runtime = runtime or {}
            analytic = runtime.get("analytic_by_code", {}).get(str(id_proyecto))
            if analytic is None:
                analytic = self.env["account.analytic.account"].search(
                    [("code", "=", str(id_proyecto))], order="id", limit=1
                )
                runtime.setdefault("analytic_by_code", {})[str(id_proyecto)] = analytic
            if analytic:
                analytic_distribution = {str(analytic.id): 100.0}
            else:
                _logger.debug(
                    "Cuenta analítica no encontrada para ID_Proyecto=%s", id_proyecto
                )

        return (
            {
                "account_id": account.id,
                "partner_id": partner.id if partner else False,
                "name": linea["descripcion"] or asiento_desc or "/",
                "debit": linea["debit"],
                "credit": linea["credit"],
                "analytic_distribution": analytic_distribution or False,
            },
            None,
            warning_msg,
        )

    # ── Resolución de diarios ────────────────────────────────────────────────

    def _get_journal_for_lines(
        self, lineas: list, is_nomina: bool = False, runtime: dict | None = None
    ):
        """Determina el diario automáticamente según los prefijos de cuenta.
        - Nóminas (is_nomina=True)  → diario misceláneo (type='general') siempre
        - Cuentas 430/431/436       → diario de ventas (type='sale')
        - Cuentas 400/401           → diario de compras (type='purchase')
        - Ambos o ninguno           → diario misceláneo (type='general')
        """
        journal_type = self._get_journal_type_for_lines(lineas, is_nomina=is_nomina)
        runtime = runtime or {}
        journal = runtime.get("journals_by_type", {}).get(journal_type)
        if not journal:
            journal = self.env["account.journal"].search(
                [("type", "=", journal_type), ("company_id", "=", self.env.company.id)],
                limit=1,
            )
            runtime.setdefault("journals_by_type", {})[journal_type] = journal
        if not journal:
            journal = runtime.get("fallback_journal")
        if not journal:
            journal = self.env["account.journal"].search(
                [("company_id", "=", self.env.company.id)], limit=1
            )
            runtime["fallback_journal"] = journal
        if not journal:
            raise UserError(_("No se encontró ningún diario contable en la empresa."))
        return journal

    def _get_journal_type_for_lines(self, lineas: list, is_nomina: bool = False) -> str:
        if is_nomina:
            return "general"
        prefixes = {l["cuenta"][:3] for l in lineas if l.get("cuenta")}
        has_customer = bool(prefixes & {"430", "431", "436"})
        has_supplier = bool(prefixes & {"400", "401"})
        if has_customer and not has_supplier:
            return "sale"
        if has_supplier and not has_customer:
            return "purchase"
        return "general"

    # ── Resolución de cuentas contables ──────────────────────────────────────

    def _load_no_partner_rules(self):
        """Reglas de cuentas sin socio, las más específicas primero."""
        rules = [
            {
                "code": rule.source_code,
                "full": bool(rule.use_full_code) and len(rule.source_code) == 9,
                "name": rule.account_name or rule.name or "",
            }
            for rule in self.env["aicia.account.importer.no.partner.account"].search([])
        ]
        return sorted(rules, key=lambda rule: len(rule["code"]), reverse=True)

    @staticmethod
    def _match_no_partner_rule(code, rules):
        for rule in rules or ():
            if code.startswith(rule["code"]):
                return rule
        return None

    def _no_partner_rule(self, code, runtime):
        """Regla "sin socio" de una cuenta legada de 9 dígitos, o None."""
        if runtime is None:
            rules = self._load_no_partner_rules()
        else:
            rules = runtime.get("no_partner_rules")
            if rules is None:
                rules = runtime["no_partner_rules"] = self._load_no_partner_rules()
        return self._match_no_partner_rule(code, rules)

    def _target_account_code(self, legacy_code, runtime=None, id_proyecto=None):
        """Código de la cuenta de Odoo de una línea.

        Subvenciones (grupo 135): cuenta fija según tenga proyecto. Proveedores y
        clientes: su cuenta principal. Resto: la regla de recodificación (reducida
        a la cuenta principal si es una subcuenta por empleado), 9 dígitos si la
        regla sin socio lo pide, si no 5 + "0".
        """
        if self._is_subsidy_line(legacy_code):
            return self._subsidy_account_code(id_proyecto)
        rule = self._no_partner_rule(legacy_code, runtime)
        is_full_code = bool(rule and rule["full"])
        main_account_code = PARTNER_MAIN_ACCOUNT_BY_GROUP.get(str(legacy_code)[:3])
        if main_account_code:
            return legacy_code if is_full_code else main_account_code
        recode_target = self._recode_targets(runtime).get(legacy_code)
        if recode_target:
            return self._employee_main_account_code(recode_target) or recode_target
        if is_full_code:
            return legacy_code
        return self._odoo_account_code(legacy_code)

    def _recode_targets(self, runtime: dict | None = None) -> dict:
        """Cuenta destino (6 dígitos) por código legado, según las reglas PGC.

        Usa las reglas de la compañía que no están descartadas y tienen una cuenta
        destino de 6 dígitos. Las reglas sin destino válido no se aplican.
        """
        if runtime is not None and "recode_targets" in runtime:
            return runtime["recode_targets"]
        rules = self.env["aicia.account.pgc.recode.rule"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("status", "!=", "discarded"),
                ("proposed_code", "!=", False),
            ]
        )
        targets = {rule.old_code: rule.proposed_code for rule in rules}
        if runtime is not None:
            runtime["recode_targets"] = targets
        return targets

    @staticmethod
    def _employee_main_account_code(account_code: str) -> str | None:
        """Cuenta principal si la cuenta es una subcuenta por empleado, o None."""
        main_code = account_code[:3] + "000"
        return main_code if main_code in EMPLOYEE_MAIN_ACCOUNTS else None

    @staticmethod
    def _payroll_account_code(legacy_code: str) -> str | None:
        """Cuenta general de nómina para el grupo legado, o None si no es de nómina."""
        return PAYROLL_ACCOUNT_BY_GROUP.get(str(legacy_code or "")[:3])

    @staticmethod
    def _is_subsidy_line(legacy_code: str) -> bool:
        return str(legacy_code or "").startswith(SUBSIDY_LEGACY_GROUP)

    @staticmethod
    def _subsidy_account_code(id_proyecto) -> str:
        """Cuenta de una subvención según su proyecto. ID_Proyecto 0 = general AICIA."""
        is_general_project = str(id_proyecto or "").strip() in ("", "0")
        if is_general_project:
            return SUBSIDY_ACCOUNT_GENERAL_PROJECT
        return SUBSIDY_ACCOUNT_SPECIFIC_PROJECT

    @staticmethod
    def _odoo_account_code(legacy_code: str) -> str:
        """Cuenta de Odoo (6 dígitos) de una cuenta legada: 5 primeros + "0"."""
        return str(legacy_code or "")[:ACCOUNT_PREFIX_LENGTH] + "0"

    @staticmethod
    def _partner_code_from_account(legacy_code: str) -> str:
        """Código AICIA del contacto: últimos dígitos de la cuenta legada, como número."""
        last = str(legacy_code or "")[-PARTNER_CODE_LENGTH:]
        return str(int(last)) if last.isdigit() else last

    def _get_exact_account_by_code(self, code: str, runtime: dict | None = None):
        """Busca una cuenta exacta de la empresa por su código."""
        if not code:
            return None
        if runtime is None:
            runtime = {}
        cache = runtime.setdefault("accounts_by_code", {})
        if code in cache:
            return cache[code] or None
        if runtime.get("accounts_preloaded"):
            return None
        account = self.env["account.account"].search(
            [("code", "=", code), ("company_ids", "in", [self.env.company.id])],
            limit=1,
        )
        cache[code] = account
        return account or None

    def _get_account(
        self,
        code: str,
        missing_accounts: set = None,
        account_mapping: dict = None,
        runtime: dict | None = None,
        id_proyecto=None,
    ):
        """Cuenta Odoo para un código legado de 9 dígitos (ver _resolve_account)."""
        return self._resolve_account(
            code,
            missing_accounts,
            account_mapping,
            runtime=runtime,
            id_proyecto=id_proyecto,
        )[0]

    def _resolve_account(
        self,
        code: str,
        missing_accounts: set = None,
        account_mapping: dict = None,
        runtime: dict | None = None,
        id_proyecto=None,
        target_code: str | None = None,
    ):
        """Devuelve (cuenta, origen) para un código legado de 9 dígitos.

        Orden de resolución:
          1. Mapeo manual del usuario (opcional): exacto o por prefijo → "mapped".
          2. Cuenta de Odoo cuyo código son los 5 primeros dígitos más un "0"
             → "found". Si la cuenta tiene una regla "sin socio" con 9 dígitos,
             la cuenta de Odoo es el código legado completo. Las subvenciones
             (grupo 135) usan la cuenta fija según ``id_proyecto``.
          3. Si no existe, devuelve (None, "missing") y registra el código en
             ``missing_accounts``. Las subcuentas que faltan se crean en el
             análisis previo (``action_analyze``), nunca aquí.

        No hay cuentas colectivas, redirecciones de grupo ni búsquedas por prefijo.
        """
        if not code:
            return None, "missing"

        mapped_account = self._match_account_mapping(code, account_mapping)
        if mapped_account:
            return mapped_account, "mapped"

        account_code = target_code or self._target_account_code(
            code, runtime, id_proyecto
        )
        account = self._get_exact_account_by_code(account_code, runtime=runtime)
        if account:
            return account, "found"
        if missing_accounts is not None:
            missing_accounts.add(account_code)
        return None, "missing"

    def _guess_account_type(self, account_code, runtime):
        """Tipo contable de una cuenta nueva: el de la cuenta más parecida del plan."""
        cache = runtime.setdefault("account_type_by_prefix", {})
        Account = self.env["account.account"]
        for length in (3, 2, 1):
            prefix = account_code[:length]
            if prefix not in cache:
                reference = Account.search(
                    [
                        ("code", "=like", f"{prefix}%"),
                        ("company_ids", "in", [self.env.company.id]),
                    ],
                    order="code",
                    limit=1,
                )
                cache[prefix] = reference.account_type if reference else None
            if cache[prefix]:
                return cache[prefix]
        return "expense"

    def _get_account_mapping_rules(self, runtime: dict | None = None):
        """Devuelve reglas persistentes ordenadas: exactas antes que prefijos."""
        runtime = runtime or {}
        if runtime.get("compiled_mapping_rules"):
            return runtime["compiled_mapping_rules"]
        mappings = self.env["aicia.account.importer.account.mapping"].search(
            [("target_account_id", "!=", False)]
        )
        rules = []
        for mapping in mappings:
            source_code = mapping.source_code_normalized or mapping.source_code
            if source_code:
                rules.append((source_code, mapping.target_account_id))
        compiled = self._compile_account_mapping_rules(rules)
        runtime["compiled_mapping_rules"] = compiled
        return compiled

    def _get_source_accounts_for_mapping(self, source_code: str, target_account):
        """Busca cuentas Odoo que pueden actuar como origen para un mapeo."""
        Account = self.env["account.account"]
        normalized_source = self.env[
            "aicia.account.importer.account.mapping"
        ]._normalize_source_code(source_code)
        if not normalized_source:
            return Account.browse()

        domain = [("company_ids", "in", [self.env.company.id])]
        if len(normalized_source) < ACCOUNT_CODE_LENGTH:
            domain.append(("code", "=like", f"{normalized_source}%"))
        else:
            # Código legado de 9 dígitos → cuenta de Odoo (5 primeros + "0")
            account_code = (
                normalized_source
                if len(normalized_source) == ACCOUNT_CODE_LENGTH
                else self._odoo_account_code(normalized_source)
            )
            domain.append(("code", "=", account_code))

        source_accounts = Account.search(domain)
        if target_account:
            source_accounts -= target_account
        return source_accounts

    def _match_account_mapping(self, code: str, account_mapping=None):
        if not code:
            return None

        normalized_code = self.env[
            "aicia.account.importer.account.mapping"
        ]._normalize_source_code(code)
        mapping_rules = account_mapping or self._get_account_mapping_rules()

        if isinstance(mapping_rules, dict):
            target_account = mapping_rules.get("exact", {}).get(normalized_code)
            if target_account:
                return target_account
            for source_code, target_account in mapping_rules.get("prefixes", []):
                if normalized_code.startswith(source_code):
                    _logger.debug(
                        "Cuenta '%s' redirigida a '%s' por prefijo de usuario '%s'.",
                        code,
                        target_account.code,
                        source_code,
                    )
                    return target_account
            return None

        for source_code, target_account in mapping_rules:
            if normalized_code == source_code:
                return target_account
        for source_code, target_account in mapping_rules:
            if normalized_code.startswith(source_code):
                return target_account
        return None

    # ── Resolución de contactos ──────────────────────────────────────────────

    def _log_partner_decision(
        self, runtime, reason, partner_type, code, legacy_code, partner
    ):
        """Cuenta cómo se resolvió el contacto de cada línea y loguea las primeras.

        Motivos: encontrado, no_encontrado (el código no está en
        aicia.partner.code), regla_sin_socio (cuenta sin socio por criterio
        contable) y sin_tipo (grupo de cuenta sin tipo de tercero).
        """
        if runtime is None:
            return
        stats = runtime.setdefault("partner_stats", {})
        key = (reason, partner_type or "-")
        stats[key] = stats.get(key, 0) + 1
        if stats[key] <= PARTNER_LOG_SAMPLES:
            _logger.info(
                "AICIA importer · contacto [%s/%s] cuenta legada=%s código=%r → %s",
                reason,
                partner_type or "-",
                legacy_code,
                code,
                "%s (id %s)" % (partner.display_name, partner.id) if partner else "SIN SOCIO",
            )

    def _log_partner_summary(self, runtime):
        stats = (runtime or {}).get("partner_stats", {})
        if not stats:
            _logger.info("AICIA importer · resumen contactos: sin líneas procesadas")
            return
        for (reason, partner_type), count in sorted(stats.items()):
            _logger.info(
                "AICIA importer · resumen contactos: %-15s %-9s %d líneas",
                reason,
                partner_type,
                count,
            )

    def _resolve_partner_by_aicia_code(
        self, code: str, partner_type: str, runtime: dict | None = None
    ):
        """Devuelve el contacto que tiene ese código AICIA para ese tipo, o None.

        El código son los 4 últimos dígitos de la cuenta legada. Un contacto
        puede tener varios códigos; cada código pertenece a un único contacto
        dentro de su tipo de tercero (personal, proveedor, cliente).
        """
        code = str(code or "").strip()
        if not code or not partner_type:
            return None
        if runtime is None:
            runtime = {}
        cache = runtime.setdefault("partner_by_aicia_code", {})
        key = (partner_type, code)
        if key in cache:
            return cache[key]
        record = self.env["aicia.partner.code"].search(
            [("partner_type", "=", partner_type), ("code", "=", code)], limit=1
        )
        partner = record.partner_id or None
        cache[key] = partner
        return partner

    def _resolve_partner_by_legacy_name(
        self, legacy_code: str, partner_type: str, runtime: dict | None = None
    ):
        """Socio por el nombre de la cuenta legada, si el nombre es único.

        El nombre sale de ``_legacy_partner_name`` (p. ej. "COSELA, S.L."). Se
        busca por nombre exacto sin distinguir mayúsculas; si hay varios socios
        con ese nombre no se asigna ninguno.
        """
        if runtime is None:
            runtime = {}
        name = self._legacy_partner_name(legacy_code, runtime)
        if not name:
            return None
        cache = runtime.setdefault("partner_by_legacy_name", {})
        key = (partner_type, name.lower())
        if key not in cache:
            rank_field = (
                "supplier_rank" if partner_type == "supplier" else "customer_rank"
            )
            partners = self.env["res.partner"].search(
                [("name", "=ilike", name), (rank_field, ">", 0)], limit=2
            )
            cache[key] = partners if len(partners) == 1 else None
        return cache[key]

    def _legacy_partner_name(self, legacy_code, runtime=None):
        """Nombre del proveedor o cliente de una cuenta legada, o None.

        Primero la hoja Plan_Contable del libro; si no está, el nombre legado de
        la regla de recodificación.
        """
        name = ((runtime or {}).get("legacy_partner_names") or {}).get(legacy_code)
        if name:
            return name
        rule = self.env["aicia.account.pgc.recode.rule"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("old_code", "=", legacy_code),
            ],
            limit=1,
        )
        return (rule.old_name or "").strip() or None

    # ── Preparación del contexto de importación ──────────────────────────────

    def _prepare_import_runtime(
        self, apuntes, lineas_by_apunte, account_mapping, partner_names=None
    ):
        account_model = self.env["account.account"]
        accounts = account_model.search([("company_ids", "in", [self.env.company.id])])
        accounts_by_code = {account.code: account for account in accounts}

        journals = self.env["account.journal"].search(
            [("company_id", "=", self.env.company.id)]
        )
        journals_by_type = {}
        for journal in journals:
            journals_by_type.setdefault(journal.type, journal)

        project_codes = {
            str(linea["id_proyecto"])
            for lineas in lineas_by_apunte.values()
            for linea in lineas
            if linea.get("id_proyecto") is not None
        }
        analytic_by_code = {}
        if project_codes:
            # Si varias cuentas analíticas comparten código se usa la de menor id,
            # de forma determinista (en vez de la última que devuelva la búsqueda).
            analytics = self.env["account.analytic.account"].search(
                [("code", "in", sorted(project_codes))], order="id"
            )
            for analytic in analytics:
                analytic_by_code.setdefault(analytic.code, analytic)

        # Códigos AICIA de contacto presentes en el fichero: una sola búsqueda.
        no_partner_rules = self._load_no_partner_rules()
        partner_keys = set()
        for lineas in lineas_by_apunte.values():
            for linea in lineas:
                cuenta = linea.get("cuenta")
                partner_type = PARTNER_TYPE_BY_ACCOUNT_GROUP.get(cuenta[:3]) if cuenta else None
                if partner_type and not self._match_no_partner_rule(cuenta, no_partner_rules):
                    partner_keys.add(
                        (partner_type, self._partner_code_from_account(cuenta))
                    )
        partner_by_aicia_code = {key: None for key in partner_keys}
        if partner_keys:
            for record in self.env["aicia.partner.code"].search(
                [
                    ("partner_type", "in", sorted({t for t, _c in partner_keys})),
                    ("code", "in", sorted({c for _t, c in partner_keys})),
                ]
            ):
                key = (record.partner_type, record.code)
                if key in partner_by_aicia_code:
                    partner_by_aicia_code[key] = record.partner_id

        self._log_partner_preload(partner_keys, partner_by_aicia_code, no_partner_rules)

        return {
            "accounts_by_code": accounts_by_code,
            "accounts_preloaded": True,
            "compiled_mapping_rules": self._compile_account_mapping_rules(account_mapping),
            "journals_by_type": journals_by_type,
            "fallback_journal": journals[:1],
            "analytic_by_code": analytic_by_code,
            "partner_by_aicia_code": partner_by_aicia_code,
            "legacy_partner_names": partner_names or {},
            "no_partner_rules": no_partner_rules,
            "existing_moves": self._prepare_existing_move_index(apuntes, lineas_by_apunte),
        }

    def _log_partner_preload(self, partner_keys, partner_by_aicia_code, no_partner_rules):
        """Diagnóstico de la precarga: qué códigos pide el fichero y cuántos existen."""
        counts = {}
        for record in self.env["aicia.partner.code"].search([]):
            counts[record.partner_type] = counts.get(record.partner_type, 0) + 1
        _logger.info(
            "AICIA importer · tabla aicia.partner.code: %s · reglas sin socio: %d · "
            "compañía: %s",
            counts or "VACÍA",
            len(no_partner_rules or []),
            self.env.company.display_name,
        )
        for partner_type in sorted({t for t, _c in partner_keys}):
            needed = {c for t, c in partner_keys if t == partner_type}
            missing = sorted(
                c for c in needed if partner_by_aicia_code.get((partner_type, c)) is None
            )
            _logger.info(
                "AICIA importer · códigos %s pedidos por el fichero: %d · encontrados: %d "
                "· sin contacto: %d %s",
                partner_type,
                len(needed),
                len(needed) - len(missing),
                len(missing),
                missing[:15],
            )
        if not partner_keys:
            _logger.warning(
                "AICIA importer · ninguna línea del fichero pertenece a un grupo de "
                "cuenta con tipo de tercero (o todas caen en reglas sin socio)."
            )

    @staticmethod
    def _compile_account_mapping_rules(rules):
        if isinstance(rules, dict):
            return rules
        exact = {}
        prefixes = []
        for source_code, target_account in sorted(
            rules or [], key=lambda rule: len(rule[0]), reverse=True
        ):
            exact[source_code] = target_account
            prefixes.append((source_code, target_account))
        return {"exact": exact, "prefixes": prefixes}

    def _prepare_existing_move_index(self, apuntes, lineas_by_apunte):
        journals = self.env["account.journal"].search(
            [("company_id", "=", self.env.company.id)]
        )
        journals_by_type = {}
        for journal in journals:
            journals_by_type.setdefault(journal.type, journal)
        fallback_journal = journals[:1]
        journal_ids = set()
        for id_apunte, cabecera in apuntes.items():
            lineas = lineas_by_apunte.get(id_apunte) or []
            is_nomina = self._is_payroll_header(cabecera)
            journal_type = self._get_journal_type_for_lines(lineas, is_nomina=is_nomina)
            journal = journals_by_type.get(journal_type) or fallback_journal
            if journal:
                journal_ids.add(journal.id)

        if not journal_ids:
            return {}

        moves = self.env["account.move"].search_read(
            [
                ("journal_id", "in", sorted(journal_ids)),
                ("state", "in", ["draft", "posted"]),
                ("narration", "ilike", "[AICIA_IMPORT_ID:"),
            ],
            ["journal_id", "state", "narration", "date"],
        )
        existing_moves = {}
        for move in moves:
            marker = self._extract_legacy_marker_from_narration(move.get("narration"))
            journal_data = move.get("journal_id")
            journal_id = journal_data[0] if journal_data else False
            if marker and journal_id:
                existing_moves[(journal_id, marker, move["date"].year)] = move
        return existing_moves

    @staticmethod
    def _extract_legacy_marker_from_narration(narration):
        text = str(narration or "")
        start = text.find("[AICIA_IMPORT_ID:")
        if start == -1:
            return None
        end = text.find("]", start)
        if end == -1:
            return None
        return text[start : end + 1]

    # ── Utilidades ────────────────────────────────────────────────────────────

    def _open_workbook(self, content: bytes, label: str):
        """Abre un workbook openpyxl desde bytes; lanza UserError si falla."""
        try:
            return openpyxl.load_workbook(
                BytesIO(content), read_only=True, data_only=True
            )
        except Exception as exc:
            raise UserError(
                _("No se pudo abrir el archivo '%s': %s") % (label, str(exc))
            ) from exc

    @staticmethod
    def _legacy_import_marker(legacy_number: str) -> str:
        """Marca técnica para detectar reimportaciones sin ocupar name/ref."""
        return f"[AICIA_IMPORT_ID:{legacy_number}]"

    def _build_move_ref(self, cabecera: dict) -> str:
        """Texto visible en Referencia del asiento Odoo."""
        descripcion = str(cabecera.get("descripcion") or "").strip()
        numero_documento = str(cabecera.get("numero_documento") or "").strip()
        return descripcion or numero_documento or ""

    def _build_move_narration(self, cabecera: dict, legacy_number: str) -> str:
        """Conserva la descripción y añade la marca técnica del legado."""
        descripcion = str(cabecera.get("descripcion") or "").strip()
        numero_documento = str(cabecera.get("numero_documento") or "").strip()
        marker = self._legacy_import_marker(legacy_number)

        parts = []
        if descripcion:
            parts.append(descripcion)
        if numero_documento and numero_documento != descripcion:
            parts.append(_("Documento origen: %s") % numero_documento)
        parts.append(marker)
        return "\n".join(parts)

    @staticmethod
    def _parse_fecha_contable(value) -> date:
        """Convierte el campo Fecha_Contable del legado a datetime.date."""
        if value is None:
            return date.today()
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        try:
            return datetime.strptime(str(int(value)), "%Y%m%d").date()
        except (ValueError, TypeError):
            pass
        for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
            try:
                return datetime.strptime(str(value).strip(), fmt).date()
            except ValueError:
                continue
        _logger.warning(
            "No se pudo parsear Fecha_Contable: %s — se usa fecha de hoy.", value
        )
        return date.today()

    @staticmethod
    def _append_import_activity(activity_log: list, level: str, message: str):
        """Añade una entrada cronológica al log de importación."""
        if activity_log is None:
            return
        activity_log.append(
            {
                "time": fields.Datetime.now().strftime("%H:%M:%S"),
                "level": level,
                "message": str(message or ""),
            }
        )

    # ── Generación del log HTML ───────────────────────────────────────────────

    @staticmethod
    def _project_balance_html(project_balance):
        """Tabla del cuadre por proyecto (solo los que no cuadran)."""
        differences = project_balance["differences"]
        title = _(
            "Cuadre por proyecto: %(diff)d de %(total)d proyectos no cuadran "
            "(Debe − Haber; resultados = grupos 6 y 7, balance = resto)"
        ) % {"diff": len(differences), "total": project_balance["projects"]}
        html = f"<hr/><p><strong style='color:#1f4e79'>📊 {escape(title)}</strong></p>"
        if not differences:
            return html
        cell = "style='border:1px solid #ccc; padding:2px 6px;'"
        number = "style='border:1px solid #ccc; padding:2px 6px; text-align:right;'"
        html += (
            "<table style='border-collapse:collapse;'><tr>"
            f"<th {cell}>Proyecto</th><th {cell}>Excel resultados</th>"
            f"<th {cell}>Odoo resultados</th><th {cell}>Excel balance</th>"
            f"<th {cell}>Odoo balance</th><th {cell}>Motivo probable</th></tr>"
        )
        for diff in differences[:PROJECT_BALANCE_SAMPLES]:
            label = f"{diff['code']} {diff['name']}".strip()
            html += (
                f"<tr><td {cell}>{escape(label)}</td>"
                f"<td {number}>{diff['excel'][0]:,.2f}</td>"
                f"<td {number}>{diff['odoo'][0]:,.2f}</td>"
                f"<td {number}>{diff['excel'][1]:,.2f}</td>"
                f"<td {number}>{diff['odoo'][1]:,.2f}</td>"
                f"<td {cell}>{escape(diff['reason'])}</td></tr>"
            )
        html += "</table>"
        if len(differences) > PROJECT_BALANCE_SAMPLES:
            html += "<p>" + escape(
                _("… y %d proyectos más.")
                % (len(differences) - PROJECT_BALANCE_SAMPLES)
            ) + "</p>"
        return html

    def _build_log_html(
        self,
        results: list,
        missing_accounts: set = None,
        missing_partners: dict = None,
        activity_log: list = None,
        totals: dict = None,
        mismatches: list = None,
        created_accounts: dict = None,
        project_balance: dict = None,
    ) -> str:
        """Genera el HTML del resumen de la importación."""
        created = [r for r in results if r["status"] == "created"]
        skipped = [r for r in results if r["status"] == "skipped"]
        errors = [r for r in results if r["status"] == "error"]
        warn_results = [r for r in results if r["status"] == "warning"]

        html = "<div style='font-family: monospace; font-size: 12px;'>"
        html += (
            "<p><strong>Resumen:</strong> "
            f"<span style='color:green'>{len(created)} creados</span> | "
            f"<span style='color:orange'>{len(skipped)} omitidos</span> | "
            f"<span style='color:#e67e00'>{len(warn_results)} con avisos (borrador)</span> | "
            f"<span style='color:red'>{len(errors)} errores</span></p>"
        )
        if totals:
            html += (
                "<p><strong>Totales importados (suma de las líneas):</strong> "
                f"Debe {totals['debe']:,.2f} € — Haber {totals['haber']:,.2f} €</p>"
            )

        # ── Actividad cronológica de importación ─────────────────────────────
        if activity_log:
            status_styles = {
                "info": ("#1f4e79", "ℹ️"),
                "success": ("green", "✅"),
                "warning": ("#e67e00", "⚠️"),
                "error": ("red", "❌"),
            }
            html += (
                "<hr/>"
                "<p><strong style='color:#1f4e79'>📋 Actividad de importación:"
                "</strong></p>"
                "<div style='max-height:360px; overflow:auto; border:1px solid #ddd; "
                "padding:8px; background:#fafafa;'>"
                "<ul style='list-style:none; padding-left:0; margin:0;'>"
            )
            for entry in activity_log:
                color, icon = status_styles.get(entry["level"], status_styles["info"])
                html += (
                    f"<li style='color:{color}; padding:2px 0;'>"
                    f"<span style='color:#777'>[{escape(entry['time'])}]</span> "
                    f"{icon} {escape(entry['message'])}</li>"
                )
            html += "</ul></div>"

        # ── Totales de cabecera que no coinciden con la suma de líneas ───────
        if mismatches:
            html += (
                "<hr/>"
                f"<p><strong style='color:#1f4e79'>🧮 Total de cabecera distinto de la "
                f"suma de líneas ({len(mismatches)} asientos — informativo: se importan "
                f"con la suma de sus líneas):</strong></p><ul>"
            )
            for m in mismatches:
                html += (
                    f"<li style='color:#1f4e79'>Nº {escape(str(m['ref']))}: "
                    f"cabecera {m['header']:,.2f} € — líneas {m['lines']:,.2f} €</li>"
                )
            html += "</ul>"

        if project_balance:
            html += self._project_balance_html(project_balance)

        # ── Subcuentas creadas en el análisis previo ──────────────────────────
        if created_accounts:
            html += (
                "<hr/>"
                f"<p><strong style='color:#7B3F00'>🆕 Subcuentas creadas "
                f"({len(created_accounts)}):</strong></p>"
                "<ul style='columns:2; column-gap:24px; list-style:none; padding:0;'>"
            )
            for code, (name, lines_count) in sorted(created_accounts.items()):
                html += (
                    f"<li style='padding:1px 0;'><code>{escape(str(code))}</code> "
                    f"{escape(name)} <span style='color:#999; font-size:10px;'>"
                    f"({lines_count} líneas)</span></li>"
                )
            html += "</ul>"

        # ── Cuentas no encontradas ────────────────────────────────────────────
        missing = missing_accounts or set()
        if missing:
            html += (
                "<hr/>"
                f"<p><strong style='color:#8B0000'>🔍 Cuentas no encontradas en el "
                f"plan contable ({len(missing)} únicas — créalas o mapéalas antes de "
                f"reimportar):</strong></p>"
                "<ul style='columns:3; column-gap:24px; list-style:none; padding:0;'>"
            )
            for code in sorted(missing):
                html += (
                    f"<li style='color:#8B0000; padding:1px 0;'>"
                    f"<code>{escape(str(code))}</code></li>"
                )
            html += "</ul>"

        # ── Contactos no encontrados ──────────────────────────────────────────
        missing_p = missing_partners or {}
        if missing_p:
            html += (
                "<hr/>"
                f"<p><strong style='color:#7B3F00'>👤 Contactos no encontrados por código "
                f"AICIA y tipo ({len(missing_p)} únicos — proveedores y clientes "
                f"no se importaron; personal quedó en borrador):"
                f"</strong></p>"
                "<ul style='columns:3; column-gap:24px; list-style:none; padding:0;'>"
            )
            for (ptype, ref_code), cuenta in sorted(missing_p.items()):
                html += (
                    f"<li style='color:#7B3F00; padding:2px 0;'>"
                    f"<code>{escape(str(ref_code))}</code> "
                    f"<span style='color:#999; font-size:10px;'>"
                    f"({escape(PARTNER_TYPE_LABELS.get(ptype, ptype))}, "
                    f"cta: {escape(str(cuenta))})</span>"
                    f"</li>"
                )
            html += '</ul>'

        if errors:
            html += "<hr/><p><strong style='color:red'>❌ Errores:</strong></p><ul>"
            for r in errors:
                html += f"<li style='color:red'>{escape(r['msg'])}</li>"
            html += "</ul>"

        if warn_results:
            html += (
                "<hr/><p><strong style='color:#e67e00'>"
                "⚠️ Con avisos (borrador):</strong></p><ul>"
            )
            for r in warn_results:
                html += f"<li style='color:#e67e00'>{escape(r['msg'])}</li>"
            html += "</ul>"

        if skipped:
            html += (
                "<hr/><p><strong style='color:orange'>"
                "⏭️ Omitidos (ya existían):</strong></p><ul>"
            )
            for r in skipped:
                html += f"<li style='color:orange'>{escape(r['msg'])}</li>"
            html += "</ul>"

        if created:
            html += "<hr/><p><strong style='color:green'>✅ Creados:</strong></p><ul>"
            for r in created:
                html += f"<li style='color:green'>{escape(r['msg'])}</li>"
            html += "</ul>"

        html += "</div>"
        return html
