from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """«Importe de las facturas» pasa a incluir la factura de proveedor de las
    solicitudes que no son liquidación: se recalculan los importes guardados."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    requests = env['portal.hr.expensive.request'].with_context(active_test=False).search([])
    for field_name in ('liquidation_invoices_amount', 'liquidation_tickets_amount', 'liquidation_difference'):
        env.add_to_compute(requests._fields[field_name], requests)
    requests.flush_recordset()
