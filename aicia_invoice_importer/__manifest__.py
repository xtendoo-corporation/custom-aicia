{
    "name": "Aicia: importar facturas del sistema anterior",
    "summary": "Convierte en facturas los asientos importados y les añade el estado de ICA win",
    "version": "19.0.1.1.0",
    "category": "Accounting",
    "author": "Xtendoo",
    "website": "https://xtendoo.es",
    "license": "AGPL-3",
    "depends": ["aicia_account_importer"],
    "data": [
        "security/ir.model.access.csv",
        "views/invoice_import_views.xml",
        "views/historic_invoice_views.xml",
    ],
    "installable": True,
}
