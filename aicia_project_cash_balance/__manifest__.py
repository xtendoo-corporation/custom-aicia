{
    "name": "AICIA Project Cash Balance",
    "version": "19.0.1.0.4",
    "summary": "Disponibilidad por proyecto y pendientes sin IVA",
    "description": "Saldo disponible por caja, apertura y transferencias de proyectos.",
    "license": "AGPL-3",
    "author": "Xtendoo",
    "depends": ["account", "analytic"],
    "data": [
        "security/ir.model.access.csv",
        "security/cash_security.xml",
        "views/cash_views.xml",
    ],
    "installable": True,
}
