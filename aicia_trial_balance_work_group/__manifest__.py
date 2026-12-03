# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

{
    "name": "Balance de comprobación por grupo de trabajo (AICIA)",
    "summary": (
        "Añade el filtro «Grupo de trabajo» a los informes de balance de comprobación."
    ),
    "version": "19.0.1.0.0",
    "description": """
Filtro opcional «Grupo de trabajo» en los informes de balance de comprobación
(Trial Balance y variantes por país que usan el mismo manejador).

- Sin selección, el informe no cambia.
- Con un grupo, solo entran los apuntes cuya distribución analítica reparte el
  100% entre cuentas analíticas de ese grupo.
- «Sin grupo» agrupa los apuntes sin distribución, con reparto parcial o
  repartidos entre varios grupos, de modo que los grupos más «Sin grupo»
  cuadran con el balance general.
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
    "assets": {
        "web.assets_backend": [
            "aicia_trial_balance_work_group/static/src/components/**/*",
        ],
    },
    "installable": True,
    "auto_install": False,
}
