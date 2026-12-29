from odoo import models

DEBT_TRANSFER_CODE = "465000"


class ResCompany(models.Model):
    _inherit = "res.company"

    def _get_debt_transfer_account(self):
        """Cuenta 465000 de la compañía, a la que se traslada la deuda de un
        proveedor cuando la ha pagado otra persona."""
        self.ensure_one()
        accounts = self.env["account.account"].with_company(self)
        return accounts.search(
            [
                *accounts._check_company_domain(self),
                ("code", "=", DEBT_TRANSFER_CODE),
            ],
            limit=1,
        )
