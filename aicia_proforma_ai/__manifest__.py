{
    "name": "Aicia: IA para facturas proforma",
    "summary": (
        "Al aprobar una solicitud de pago de proforma, el agente IA (xtd_ai) lee "
        "la proforma adjunta y completa el pedido de compra"
    ),
    "version": "19.0.1.0.0",
    "category": "Purchase",
    "author": "Xtendoo",
    "website": "https://xtendoo.es",
    "license": "LGPL-3",
    "depends": ["portal_requests", "purchase", "xtd_ai", "queue_job"],
    "data": [
        "views/purchase_order_views.xml",
    ],
    "installable": True,
    "application": False,
}
