# Copyright 2026 Xtendoo - https://www.xtendoo.es/
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).
"""Resultado del análisis previo del importador AICIA.

Antes de importar, el wizard lista las subcuentas que no existen en Odoo y los
proveedores o clientes cuyo código AICIA no tiene socio. El usuario completa lo
que falta y la importación crea las subcuentas y guarda los códigos AICIA.
"""

from odoo import api, fields, models


class AiciaAccountImporterPendingAccount(models.TransientModel):
    _name = "aicia.account.importer.pending.account"
    _description = "Subcuenta pendiente de crear (importador AICIA)"
    _order = "code"

    wizard_id = fields.Many2one(
        "aicia.account.importer.wizard",
        required=True,
        ondelete="cascade",
    )
    code = fields.Char(string="Código", required=True, readonly=True)
    legacy_codes = fields.Char(string="Cuentas legadas", readonly=True)
    line_count = fields.Integer(string="Líneas", readonly=True)
    name = fields.Char(string="Nombre")
    name_source = fields.Selection(
        [
            ("legacy", "Sistema legado"),
            ("user", "Usuario"),
        ],
        string="Origen del nombre",
        readonly=True,
        default="user",
    )
    account_type = fields.Selection(
        selection="_selection_account_type",
        string="Tipo",
        required=True,
    )

    @api.model
    def _selection_account_type(self):
        return self.env["account.account"]._fields["account_type"].selection


class AiciaAccountImporterPendingPartner(models.TransientModel):
    _name = "aicia.account.importer.pending.partner"
    _description = "Socio pendiente de asignar (importador AICIA)"
    _order = "partner_type, code"

    wizard_id = fields.Many2one(
        "aicia.account.importer.wizard",
        required=True,
        ondelete="cascade",
    )
    partner_type = fields.Selection(
        [("supplier", "Proveedor"), ("customer", "Cliente")],
        string="Tipo",
        required=True,
        readonly=True,
    )
    code = fields.Char(string="Código AICIA", required=True, readonly=True)
    legacy_account_code = fields.Char(string="Cuenta legada", readonly=True)
    line_count = fields.Integer(string="Líneas", readonly=True)
    line_descriptions = fields.Char(
        string="Descripción de las líneas",
        readonly=True,
        help="Descripciones del fichero; suelen llevar el nombre del tercero.",
    )
    new_partner_name = fields.Char(
        string="Crear con el nombre",
        help="Si no eliges un socio, se crea uno con este nombre (del "
        "Plan_Contable). Vacío: sus apuntes no se importan.",
    )
    partner_id = fields.Many2one("res.partner", string="Socio")
