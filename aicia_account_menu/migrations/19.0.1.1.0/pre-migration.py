import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Adopta el menú «Importes a liquidar» creado a mano para no duplicarlo."""
    cr.execute(
        """
        INSERT INTO ir_model_data (module, name, model, res_id, noupdate)
        SELECT 'aicia_account_menu', 'menu_amounts_to_settle',
               'ir.ui.menu', menu.id, FALSE
          FROM ir_ui_menu menu
          JOIN ir_model_data parent
            ON parent.module = 'account'
           AND parent.name = 'menu_finance_payables'
           AND parent.res_id = menu.parent_id
          JOIN ir_model_data action
            ON action.module = 'account'
           AND action.name = 'action_amounts_to_settle'
           AND menu.action = action.model || ',' || action.res_id
         WHERE menu.active
           AND NOT EXISTS (
               SELECT 1
                 FROM ir_model_data
                WHERE model = 'ir.ui.menu' AND res_id = menu.id
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM ir_model_data
                WHERE module = 'aicia_account_menu'
                  AND name = 'menu_amounts_to_settle'
           )
         ORDER BY menu.id
         LIMIT 1
     RETURNING res_id
        """
    )
    adopted = cr.fetchone()
    if adopted:
        _logger.info("Menú manual %s adoptado como menu_amounts_to_settle", adopted[0])
