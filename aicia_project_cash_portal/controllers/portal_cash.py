import csv
import io

from odoo import http
from odoo.http import request

from odoo.addons.portal_requests.controllers.portal_main import (
    PortalRequestsCustomerPortal,
)


class ProjectCashPortal(PortalRequestsCustomerPortal):
    def _analytic_project_balance_label(self, project):
        return self._cash_amount_label(project, "cash_available")

    def _cash_amount_label(self, project, name):
        amount = project[name]
        formatted = (
            f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        )
        currency = project.currency_id or request.env.company.currency_id
        return f"{formatted} {currency.symbol or ''}"

    @http.route()
    def portal_my_projects_export(
        self,
        search=None,
        search_in="all",
        groupby="none",
        **kw,
    ):
        values = self._get_analytic_project_listing_values(
            request.env.user,
            search=search,
            search_in=search_in,
            groupby=groupby,
        )
        hidden = values["hide_financials"]
        output = io.StringIO()
        writer = csv.writer(output, delimiter=";")
        columns = ["Nombre del Proyecto", "Cliente"]
        if not hidden:
            columns += ["Saldo disponible", "Pendiente de cobro", "Pendiente de pago"]
        writer.writerow([*columns, "Estado"])
        for group in values["project_groups"]:
            if values["groupby"] != "none":
                writer.writerow([f"Grupo: {group['label']}", *([""] * len(columns))])
            for project in group["projects"]:
                row = [project.name or "", project.partner_id.name or ""]
                if not hidden:
                    row += [
                        self._cash_amount_label(project, name)
                        for name in (
                            "cash_available",
                            "cash_receivable",
                            "cash_payable",
                        )
                    ]
                writer.writerow([*row, self._analytic_project_state_label(project)])
        return request.make_response(
            "\ufeff" + output.getvalue(),
            headers=[
                ("Content-Type", "text/csv; charset=utf-8"),
                ("Content-Disposition", 'attachment; filename="mis_proyectos.csv"'),
            ],
        )
