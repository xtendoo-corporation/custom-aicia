from odoo import models


class AccountMove(models.Model):
    _inherit = "account.move"

    def _post(self, soft=True):
        posted = super()._post(soft=soft)
        posted._set_debt_transfer_maturity()
        return posted

    def _set_debt_transfer_maturity(self):
        """Pone vencimiento a los traslados de deuda de un proveedor a otra
        persona. Odoo solo lo rellena en facturas, y sin él la deuda no aparece
        en «Importes a liquidar»."""
        for move in self:
            if move.move_type != "entry" or move.journal_id.type != "general":
                continue
            account = move.company_id._get_debt_transfer_account()
            if account:
                move._get_debt_transfer_lines(account).date_maturity = move.date

    def _get_debt_transfer_lines(self, account):
        """Líneas al haber en `account` sin vencimiento cuya contrapartida salda
        la deuda de un contacto distinto. Las nóminas no tienen ese debe."""
        self.ensure_one()
        suppliers = self.line_ids.filtered(
            lambda line: (
                line.balance > 0
                and line.account_id != account
                and line.account_id.account_type == "liability_payable"
            )
        ).partner_id
        return self.line_ids.filtered(
            lambda line: (
                line.balance < 0
                and line.account_id == account
                and line.partner_id
                and not line.date_maturity
                and suppliers - line.partner_id
            )
        )
