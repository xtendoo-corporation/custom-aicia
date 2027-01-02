# Copyright 2026 Xtendoo - https://www.xtendoo.es/
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

from odoo import fields, models


class AiciaAccountImporterBatchLog(models.TransientModel):
    """Resultado de un lote de la importación por lotes.

    Cada lote añade una fila en vez de reescribir un log que crece: al terminar,
    el wizard las junta en orden para montar el log HTML y las borra.
    """

    _name = "aicia.account.importer.batch.log"
    _description = "Lote de la importación de apuntes AICIA"
    _order = "id"

    wizard_id = fields.Many2one(
        "aicia.account.importer.wizard", required=True, ondelete="cascade"
    )
    results = fields.Text(default="[]")
    activity = fields.Text(default="[]")

    def _transient_clean_rows_older_than(self, seconds):
        # Una importación grande dura más que transient_age_limit y los lotes
        # ya escritos no se vuelven a tocar: se borran con su wizard (cascade).
        return False
