from odoo import fields, models

DEFAULT_DEBT_TRANSFER_CODE = "465000"


class ResCompany(models.Model):
    _inherit = "res.company"

    debt_transfer_account_id = fields.Many2one(
        "account.account",
        string="Cuenta de traslados de deuda",
        check_company=True,
        help="Cuenta a la que se traslada la deuda de un proveedor cuando la ha "
        "pagado otra persona. Vacía, se usa la 465000.",
    )

    def _get_debt_transfer_account(self):
        """Cuenta configurada o, en su defecto, la 465000 de la compañía."""
        self.ensure_one()
        if self.debt_transfer_account_id:
            return self.debt_transfer_account_id
        accounts = self.env["account.account"].with_company(self)
        return accounts.search(
            [
                *accounts._check_company_domain(self),
                ("code", "=", DEFAULT_DEBT_TRANSFER_CODE),
            ],
            limit=1,
        )
