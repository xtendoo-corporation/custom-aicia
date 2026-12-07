# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

{
    "name": "Balance de comprobación por grupo de trabajo (AICIA)",
    "summary": (
        "Botón en el balance de comprobación para filtrar por grupo de trabajo."
    ),
    "version": "19.0.1.1.0",
    "description": """
Botón «Grupo de trabajo» en el balance de comprobación (Trial Balance y variantes
por país que usan el mismo manejador).

- El botón abre un asistente para elegir un grupo de trabajo.
- Al confirmar, el balance se reabre con las cuentas analíticas de ese grupo
  cargadas en el filtro «Analítico» habitual.
- El detalle de apuntes de cada cuenta respeta el mismo filtro analítico.
- Sin usar el botón, el informe no cambia.
""",
    "author": "Manuel Calero, Xtendoo",
    "company": "Xtendoo",
    "website": "https://xtendoo.es",
    "category": "Accounting",
    "depends": [
        "account_reports",
        "portal_requests",
    ],
    "license": "AGPL-3",
    "data": [
        "security/ir.model.access.csv",
        "views/work_group_wizard_views.xml",
    ],
    "installable": True,
    "auto_install": False,
}
