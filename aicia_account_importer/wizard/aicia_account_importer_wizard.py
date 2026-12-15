# Copyright 2026 Xtendoo - https://www.xtendoo.es/
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import logging
from base64 import b64decode
from collections import defaultdict
from datetime import date, datetime
from html import escape
from io import BytesIO

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)

try:
    import openpyxl
except ImportError:
    _logger.warning("La librería 'openpyxl' no está instalada.")
    openpyxl = None

# ---------------------------------------------------------------------------
# Estructura del Excel de origen (sistema contable legado AICIA):
#
#  Apuntes2025.xlsx — hoja "Apuntes"  (cabecera del asiento)
#    Col 0: ID_Apunte          → clave de unión con Lineas_Apunte
#    Col 1: Numero_Apunte      → referencia del asiento (numero_asiento_aicia)
#    Col 2: Fecha_Contable     → entero YYYYMMDD  (ej: 20250103)
#    Col 3: Fecha_Introduccion → datetime (no se usa)
#    Col 4: Descripcion        → nombre del asiento
#    Col 5: Numero_Documento   → referencia adicional
#    Col 6: Importe_Total      → céntimos × 10.000 (HEADER_TOTAL_SCALE); NO se usa
#                                como total. Si no coincide con la suma de las
#                                líneas solo se anota en el log
#    Col 7: Validado           → True/False; solo se importan los True
#    Col 8: Anulado            → True/False; se omiten los True si skip_anulados
#    Col 9: Clase_Apunte       → no se usa
#
#  Lineas_Apunte2025.xlsx — hoja "Lineas_Apunte"  (líneas contables)
#    Col 0: ID_Apunte          → clave de unión con Apuntes (col 0 de ambos ficheros)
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
# Importe_Total de la cabecera viene en céntimos × 10.000 (7,99 € → 7.990.000);
# las líneas vienen en céntimos.
HEADER_TOTAL_SCALE = 10000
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
    file_apuntes = fields.Binary(
        string="Apuntes2025.xlsx  (cabecera de asientos)",
    )
    filename_apuntes = fields.Char()
    file_lineas = fields.Binary(
        string="Lineas_Apunte2025.xlsx  (líneas contables)",
    )
    filename_lineas = fields.Char()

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
        [("draft", "Borrador"), ("review", "Revisión"), ("done", "Completado")],
        default="draft",
    )
    import_log = fields.Html(string="Log de importación", readonly=True)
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
        apuntes, lineas_by_apunte = self._read_import_files()
        self._analyze_pending(apuntes, lineas_by_apunte)
        self.state = "review"
        return self._action_reopen()

    def action_import(self):
        """Punto de entrada: cruza los dos Excel y crea los account.move.

        Repite el análisis previo. Si alguna subcuenta pendiente no tiene nombre,
        no importa nada y vuelve al paso de revisión. Si no, crea las subcuentas
        pendientes, guarda los códigos AICIA de los socios elegidos e importa.
        """
        self.ensure_one()
        if not self.file_apuntes and not self.file_lineas:
            return self._action_apply_account_mappings_to_existing_move_lines()

        activity_log = []
        self._append_import_activity(
            activity_log,
            "info",
            _("Iniciando importación de apuntes contables AICIA."),
        )
        apuntes, lineas_by_apunte = self._read_import_files(activity_log)
        self._analyze_pending(apuntes, lineas_by_apunte)
        if self.unnamed_account_count:
            self.state = "review"
            return self._action_reopen()
        created_accounts = self._create_pending_accounts()
        self._assign_pending_partner_codes()

        # Reglas de mapeo manual de cuentas (vacías por defecto)
        account_mapping = self._get_account_mapping_rules()
        self._append_import_activity(
            activity_log,
            "info",
            _("%d reglas de mapeo manual de cuentas cargadas.")
            % len(account_mapping.get("prefixes", account_mapping)),
        )
        runtime = self._prepare_import_runtime(
            apuntes, lineas_by_apunte, account_mapping
        )
        results = []
        created = skipped = errors = warnings = 0
        total_debe_cents = total_haber_cents = 0
        mismatches = []
        missing_accounts = set()
        missing_partners = {}
        total_apuntes = len(apuntes)

        for index, (id_apunte, cabecera) in enumerate(apuntes.items(), start=1):
            numero_key = cabecera["numero"]
            # Join por ID_Apunte (col 0 de ambos ficheros)
            lineas = lineas_by_apunte.get(id_apunte) or []
            self._append_import_activity(
                activity_log,
                "info",
                _("Procesando asiento %(index)d/%(total)d — ID=%(id)s, Nº=%(num)s, líneas=%(lines)d.")
                % {
                    "index": index,
                    "total": total_apuntes,
                    "id": id_apunte,
                    "num": numero_key,
                    "lines": len(lineas),
                },
            )
            if not lineas:
                ids_lineas = sorted(lineas_by_apunte.keys(), key=str)
                ids_str = ", ".join(str(x) for x in ids_lineas[:20])
                if len(ids_lineas) > 20:
                    ids_str += f" … ({len(ids_lineas)} en total)"
                result = {
                    "status": "error",
                    "ref": str(numero_key),
                    "msg": _(
                        "Asiento ID=%s (Nº %s) no tiene líneas contables. "
                        "IDs encontrados en Lineas_Apunte: [%s]"
                    ) % (id_apunte, numero_key, ids_str or "ninguno"),
                }
                results.append(result)
                self._append_import_activity(activity_log, "error", result["msg"])
                errors += 1
                continue

            result = self._process_asiento(
                cabecera,
                lineas,
                missing_accounts,
                missing_partners,
                account_mapping,
                runtime=runtime,
            )
            results.append(result)
            if result["status"] in ("created", "warning"):
                total_debe_cents += result.get("debe_cents", 0)
                total_haber_cents += result.get("haber_cents", 0)
            if result.get("header_mismatch"):
                mismatches.append(result["header_mismatch"])
            if result["status"] == "created":
                created += 1
                activity_status = "success"
            elif result["status"] == "skipped":
                skipped += 1
                activity_status = "warning"
            elif result["status"] == "warning":
                warnings += 1
                activity_status = "warning"
            else:
                errors += 1
                activity_status = "error"
            self._append_import_activity(activity_log, activity_status, result["msg"])

        self._log_partner_summary(runtime)

        no_partner_lines = runtime.get("no_partner_lines", 0)
        if no_partner_lines:
            self._append_import_activity(
                activity_log,
                "info",
                _("%d líneas de cuentas sin socio importadas sin contacto.") % no_partner_lines,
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
            % {"debe": total_debe_cents / 100, "haber": total_haber_cents / 100},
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

        self.write(
            {
                "state": "done",
                "total_created": created,
                "total_skipped": skipped,
                "total_errors": errors,
                "total_warnings": warnings,
                "total_mismatches": len(mismatches),
                "total_accounts_created": len(created_accounts),
                "total_debe": total_debe_cents / 100,
                "total_haber": total_haber_cents / 100,
                "import_log": self._build_log_html(
                    results,
                    missing_accounts,
                    missing_partners,
                    activity_log,
                    totals={
                        "debe": total_debe_cents / 100,
                        "haber": total_haber_cents / 100,
                    },
                    mismatches=mismatches,
                    created_accounts=created_accounts,
                ),
            }
        )
        return self._action_reopen()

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
        """Lee los dos Excel. Devuelve (apuntes, lineas_by_apunte)."""
        if not self.file_apuntes or not self.file_lineas:
            raise UserError(
                _("Debes subir los dos archivos Excel antes de importar.")
            )
        if not openpyxl:
            raise UserError(
                _("La librería 'openpyxl' no está instalada en el servidor.")
            )
        if activity_log is None:
            activity_log = []

        self._append_import_activity(
            activity_log, "info", _("Leyendo archivo de apuntes.")
        )
        apuntes = self._parse_apuntes(b64decode(self.file_apuntes))
        self._append_import_activity(
            activity_log,
            "success",
            _("%d cabeceras de asiento válidas leídas.") % len(apuntes),
        )

        self._append_import_activity(
            activity_log, "info", _("Leyendo archivo de líneas.")
        )
        lineas_by_apunte = self._parse_lineas(b64decode(self.file_lineas))
        total_lineas = sum(len(lineas) for lineas in lineas_by_apunte.values())
        self._append_import_activity(
            activity_log,
            "success",
            _("%d líneas contables leídas.") % total_lineas,
        )
        return apuntes, lineas_by_apunte

    @api.depends("pending_account_ids.name")
    def _compute_unnamed_account_count(self):
        for wizard in self:
            wizard.unnamed_account_count = len(
                wizard.pending_account_ids.filtered(
                    lambda pending: not (pending.name or "").strip()
                )
            )

    def _analyze_pending(self, apuntes, lineas_by_apunte):
        """Calcula las subcuentas que no existen y los socios que faltan.

        Resuelve cada línea igual que la importación. Conserva lo que el usuario
        ya completó en un análisis anterior (nombre, tipo y socio elegidos).
        """
        account_mapping = self._get_account_mapping_rules()
        runtime = self._prepare_import_runtime(
            apuntes, lineas_by_apunte, account_mapping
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
            {"legacy_account_code": legacy_code, "lines": 0, "descriptions": []},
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
            (pending.partner_type, pending.code): pending.partner_id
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
        partner_vals = [
            {
                "partner_type": partner_type,
                "code": code,
                "legacy_account_code": entry["legacy_account_code"],
                "line_count": entry["lines"],
                "line_descriptions": " | ".join(entry["descriptions"]),
                "partner_id": previous_partners.get((partner_type, code), False)
                and previous_partners[(partner_type, code)].id,
            }
            for (partner_type, code), entry in sorted(partners.items())
        ]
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

    def _assign_pending_partner_codes(self):
        """Guarda el código AICIA en el socio elegido para cada pendiente."""
        PartnerCode = self.env["aicia.partner.code"]
        for pending in self.pending_partner_ids.filtered("partner_id"):
            domain = [
                ("partner_type", "=", pending.partner_type),
                ("code", "=", pending.code),
            ]
            if not PartnerCode.search_count(domain, limit=1):
                PartnerCode.create(
                    {
                        "partner_id": pending.partner_id.id,
                        "partner_type": pending.partner_type,
                        "code": pending.code,
                    }
                )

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
        """Devuelve la hoja cuya primera fila contiene header_name.

        Si ninguna hoja tiene esa cabecera, usa la primera hoja del libro.
        """
        for ws in wb.worksheets:
            first_row = next(ws.iter_rows(max_row=1, values_only=True), ())
            headers = {str(value or "").strip().lower() for value in first_row}
            if header_name.lower() in headers:
                return ws
        return wb.worksheets[0]

    @staticmethod
    def _to_cents(value) -> int:
        """Convierte un importe del Excel (céntimos) a entero.

        Lanza ValueError/TypeError si el valor no es numérico.
        """
        if value is None or value == "":
            return 0
        return int(round(float(value)))

    @staticmethod
    def _header_total_to_cents(value) -> int | None:
        """Importe_Total de la cabecera (céntimos × 10.000) en céntimos, o None.

        Lanza ValueError/TypeError si el valor no es numérico.
        """
        if value is None or value == "":
            return None
        return int(round(float(value) / HEADER_TOTAL_SCALE))

    # ── Parseo de Apuntes2025.xlsx ────────────────────────────────────────────

    def _parse_apuntes(self, content: bytes) -> dict:
        """Lee Apuntes2025.xlsx y devuelve {ID_Apunte: cabecera_dict}.

        Solo incluye apuntes Validado=True y Anulado=False (si skip_anulados).
        """
        wb = self._open_workbook(content, "Apuntes2025.xlsx")
        ws = self._select_worksheet(wb, "ID_Apunte")

        apuntes = {}
        filas_con_id = 0
        c = self._column_indexes(
            ws,
            APUNTES_COLUMNS,
            "Apuntes2025.xlsx",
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
            try:
                importe_total = self._header_total_to_cents(
                    self._cell(row, c["importe_total"])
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
                    "El archivo Apuntes2025.xlsx no contiene asientos válidos "
                    "(Validado=True, Anulado=False). Hoja leída: '%(hoja)s', "
                    "filas con ID_Apunte: %(filas)s."
                )
                % {"hoja": ws.title, "filas": filas_con_id}
            )
        return apuntes

    # ── Parseo de Lineas_Apunte2025.xlsx ─────────────────────────────────────

    def _parse_lineas(self, content: bytes) -> dict:
        """Lee Lineas_Apunte2025.xlsx y devuelve {ID_Apunte: [linea_dict, ...]}.

        Cada línea lleva su importe en céntimos enteros ("cents") para sumar sin
        errores de coma flotante. Las líneas con importe o tipo inválidos llevan
        el motivo en "error" y hacen fallar el asiento al que pertenecen.
        """
        wb = self._open_workbook(content, "Lineas_Apunte2025.xlsx")
        ws = self._select_worksheet(wb, "ID_Apunte")

        lineas_by_apunte = defaultdict(list)
        c = self._column_indexes(ws, LINEAS_COLUMNS, "Lineas_Apunte2025.xlsx")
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
        # Idempotencia: busca en el diario detectado usando una marca técnica.
        legacy_marker = self._legacy_import_marker(legacy_number)
        runtime = runtime or {}
        existing = runtime.get("existing_moves", {}).get((journal.id, legacy_marker))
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
                ],
                limit=1,
            )
            if existing_move:
                existing = {"id": existing_move.id, "state": existing_move.state}
                runtime.setdefault("existing_moves", {})[
                    (journal.id, legacy_marker)
                ] = existing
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
        runtime.setdefault("existing_moves", {})[(journal.id, legacy_marker)] = move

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

        El nombre sale de la regla de recodificación de la cuenta legada (p. ej.
        "COSELA, S.L."). Se busca por nombre exacto sin distinguir mayúsculas; si
        hay varios socios con ese nombre no se asigna ninguno.
        """
        rule = self.env["aicia.account.pgc.recode.rule"].search(
            [
                ("company_id", "=", self.env.company.id),
                ("old_code", "=", legacy_code),
            ],
            limit=1,
        )
        name = (rule.old_name or "").strip()
        if not name:
            return None
        if runtime is None:
            runtime = {}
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

    # ── Preparación del contexto de importación ──────────────────────────────

    def _prepare_import_runtime(self, apuntes, lineas_by_apunte, account_mapping):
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
            ["journal_id", "state", "narration"],
        )
        existing_moves = {}
        for move in moves:
            marker = self._extract_legacy_marker_from_narration(move.get("narration"))
            journal_data = move.get("journal_id")
            journal_id = journal_data[0] if journal_data else False
            if marker and journal_id:
                existing_moves[(journal_id, marker)] = move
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

    def _build_log_html(
        self,
        results: list,
        missing_accounts: set = None,
        missing_partners: dict = None,
        activity_log: list = None,
        totals: dict = None,
        mismatches: list = None,
        created_accounts: dict = None,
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
