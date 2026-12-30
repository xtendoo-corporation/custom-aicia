{
    "name": "Aicia: IA para facturas de proveedor del portal",
    "summary": (
        "Al aprobar una solicitud del portal con factura adjunta, el agente IA "
        "(xtd_ai) la lee y completa la factura de proveedor"
    ),
    "version": "19.0.1.0.0",
    "category": "Accounting",
    "author": "Xtendoo",
    "website": "https://xtendoo.es",
    "license": "LGPL-3",
    "depends": ["aicia_proforma_ai"],
    "data": [
        "views/account_move_views.xml",
    ],
    "installable": True,
    "application": False,
}
