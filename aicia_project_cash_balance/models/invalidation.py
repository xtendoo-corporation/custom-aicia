from odoo import api, models


class AccountMove(models.Model):
    _inherit = "account.move"

    def write(self, vals):
        result = super().write(vals)
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result

    def unlink(self):
        result = super().unlink()
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    @api.model_create_multi
    def create(self, vals_list):
        result = super().create(vals_list)
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result

    def write(self, vals):
        result = super().write(vals)
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result

    def unlink(self):
        result = super().unlink()
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result


class AccountPartialReconcile(models.Model):
    _inherit = "account.partial.reconcile"

    @api.model_create_multi
    def create(self, vals_list):
        result = super().create(vals_list)
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result

    def unlink(self):
        result = super().unlink()
        self.env["account.analytic.account"]._invalidate_cash_balances()
        return result
