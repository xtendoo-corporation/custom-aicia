import base64
import logging
from collections import defaultdict
from datetime import datetime
from io import BytesIO

import openpyxl

from odoo import Command, _, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Hoja → (diario, tipo de tercero, columna del tercero, uso del impuesto)
SHEETS = {
    "Fact_Clientes": ("sale", "customer", "ID_Cliente", "sale"),
    "Fact_Proveedores": ("purchase", "supplier", "ID_Proveedor", "purchase"),
}
VAT_PREFIXES = ("477", "472")
WITHHOLDING_PREFIX = "4751"


class Mismatch(Exception):
    """La factura no reproduce el asiento: se deshace y se anota el motivo."""


class AiciaInvoiceImportWizard(models.TransientModel):
    _name = "aicia.invoice.import.wizard"
    _description = "Importar facturas del sistema anterior"

    data_file = fields.Binary(string="Facturas (xlsx)", required=True)
    year = fields.Integer(string="Año", required=True, default=2026)
    report = fields.Text(string="Resultado", readonly=True)

    # ------------------------------------------------------------------
    # Lectura
    # ------------------------------------------------------------------
    def _read_invoices(self):
        """{hoja: [factura]} del año. Los importes vienen en céntimos; la base y
        la cuota de una factura con varios tipos se suman."""
        book = openpyxl.load_workbook(BytesIO(base64.b64decode(self.data_file)), read_only=True)
        result = {}
        for sheet in SHEETS:
            if sheet not in book.sheetnames:
                raise UserError(_("Falta la hoja %s.", sheet))
            rows = book[sheet].iter_rows(values_only=True)
            header = next(rows)
            invoices = {}
            for values in rows:
                row = dict(zip(header, values))
                if row.get("Año_Apunte") != self.year:
                    continue
                invoice = invoices.setdefault(row["ID_Factura"], dict(row, total=0.0))
                invoice["total"] = round(
                    invoice["total"] + (row["Base"] + row["Cuota"]) / 100.0, 2)
            result[sheet] = list(invoices.values())
        return result

    @staticmethod
    def _legacy_date(value):
        """Fecha del sistema anterior (AAAAMMDD) o False."""
        try:
            return datetime.strptime(str(value), "%Y%m%d").date()
        except ValueError:
            return False

    # ------------------------------------------------------------------
    # Casado con los asientos
    # ------------------------------------------------------------------
    def _entries_by_document(self, journal_type):
        moves = self.env["account.move"].search([
            ("company_id", "=", self.env.company.id),
            ("move_type", "=", "entry"),
            ("state", "=", "posted"),
            ("journal_id.type", "=", journal_type),
            ("date", ">=", f"{self.year}-01-01"),
            ("date", "<=", f"{self.year}-12-31"),
        ])
        by_document = defaultdict(list)
        marker = "Documento origen: "
        for move in moves:
            text = str(move.narration or "")
            if marker in text:
                document = text.split(marker, 1)[1].split("<", 1)[0].split("\n", 1)[0].strip()
                by_document[document].append(move)
        return by_document

    def _third_line(self, move, journal_type):
        account_type = "asset_receivable" if journal_type == "sale" else "liability_payable"
        return move.line_ids.filtered(lambda line: line.account_id.account_type == account_type)

    def _match(self, invoice, candidates, journal_type, partner):
        """Asientos cuyo cobro o pago cuadra con la factura (con o sin retención)."""
        found = []
        for move in candidates:
            third = self._third_line(move, journal_type)
            if len(third) != 1:
                continue
            withheld = sum(move.line_ids.filtered(
                lambda line: line.account_id.code.startswith(WITHHOLDING_PREFIX)).mapped("balance"))
            gross = abs(third.balance) + abs(withheld)
            if abs(gross - abs(invoice["total"])) > 0.02:
                continue
            if third.partner_id and third.partner_id.commercial_partner_id != partner:
                continue
            # Cobro al Debe en una venta y pago al Haber en una compra (al revés
            # en los abonos); un asiento con banco o caja es un cobro o un pago.
            positive = third.balance > 0 if journal_type == "sale" else third.balance < 0
            if positive != (invoice["total"] >= 0):
                continue
            if any(line.account_id.code.startswith("57") for line in move.line_ids):
                continue
            found.append(move)
        return found

    # ------------------------------------------------------------------
    # Conversión
    # ------------------------------------------------------------------
    def _footprint(self, move):
        """Lo que no puede cambiar: saldo por cuenta y analítica por cuenta."""
        accounts = defaultdict(float)
        for line in move.line_ids:
            accounts[line.account_id.id] += line.balance
        analytic = defaultdict(float)
        for item in move.line_ids.analytic_line_ids:
            key = (item.general_account_id.id, item[item.auto_account_id._column_name()
                                                    if item.auto_account_id else "account_id"].id)
            analytic[key] += item.amount
        return (
            {key: round(value, 2) for key, value in accounts.items() if round(value, 2)},
            {key: round(value, 2) for key, value in analytic.items() if round(value, 2)},
        )

    def _tax(self, use, percent, account):
        """Impuesto de la compañía; en compras, «S» para servicios (62x) y «G» el resto."""
        taxes = self.env["account.tax"].search([
            *self.env["account.tax"]._check_company_domain(self.env.company),
            ("type_tax_use", "=", use), ("amount_type", "=", "percent"),
            ("amount", "=", percent), ("price_include_override", "!=", "tax_included"),
        ], order="sequence, id")
        suffix = "S" if use == "sale" or account.code.startswith("62") else "G"
        exact = taxes.filtered(lambda tax: tax.name in (f"{percent:g}% {suffix}", f"{percent:g}% S"))
        return (exact or taxes)[:1]

    def _convert(self, move, invoice, sheet, partner):
        journal_type, _kind, _column, use = SHEETS[sheet]
        third = self._third_line(move, journal_type)
        rest = move.line_ids - third
        vat = rest.filtered(lambda line: line.account_id.code.startswith(VAT_PREFIXES))
        withholding = rest.filtered(lambda line: line.account_id.code.startswith(WITHHOLDING_PREFIX))
        base = rest - vat - withholding
        if not base:
            raise Mismatch("sin líneas de base")
        if third.matched_debit_ids or third.matched_credit_ids:
            raise Mismatch("asiento ya conciliado")
        refund = third.balance < 0 if journal_type == "sale" else third.balance > 0
        move_type = ("out_" if journal_type == "sale" else "in_") + ("refund" if refund else "invoice")
        # Signo de una línea de base en la factura: ingreso al Haber, gasto al Debe.
        sign = -1 if move_type in ("out_invoice", "in_refund") else 1

        taxes = self.env["account.tax"]
        if vat:
            percent = float(invoice.get("IVA") or 0)
            tax = self._tax(use, percent, base[0].account_id)
            if not percent or not tax:
                raise Mismatch(f"sin impuesto del {percent:g} %")
            if abs(abs(sum(base.mapped("balance"))) * percent / 100 - abs(sum(vat.mapped("balance")))) > 0.05:
                raise Mismatch("IVA sobre solo parte de la base o varios tipos")
            taxes |= tax
        if withholding:
            amount = abs(sum(withholding.mapped("balance")))
            percent = round(amount / abs(sum(base.mapped("balance"))) * 100)
            tax = self._tax(use, -percent, base[0].account_id)
            if not tax:
                raise Mismatch(f"sin retención del {percent} %")
            taxes |= tax

        invoice_date = self._legacy_date(invoice.get("Fecha_Factura")) or move.date
        number = str(invoice.get("Numero_Factura") or "").strip()
        state = ("cancelled" if invoice.get("Anulada")
                 else "settled" if invoice.get("Liquidada") else "pending")
        values = {
            "move_type": move_type,
            "name": move.name,
            "journal_id": move.journal_id.id,
            "company_id": move.company_id.id,
            "partner_id": partner.id,
            "date": move.date,
            "invoice_date": invoice_date,
            "invoice_date_due": invoice_date,
            "ref": number if journal_type == "purchase" else move.ref,
            "payment_reference": number,
            "narration": move.narration,
            "aicia_legacy_invoice": f"{self.year}/{invoice['ID_Factura']}",
            "aicia_legacy_state": state,
            "invoice_line_ids": [Command.create({
                "name": line.name or number,
                "account_id": line.account_id.id,
                "quantity": 1,
                "price_unit": sign * line.balance,
                "analytic_distribution": line.analytic_distribution,
                "tax_ids": [Command.set(taxes.ids)],
            }) for line in base],
        }
        if "numero_asiento_aicia" in move._fields:
            values["numero_asiento_aicia"] = move.numero_asiento_aicia

        before = self._footprint(move)
        third_account_id = third.account_id.id
        third_analytic = third.analytic_distribution
        tax_originals = [(line.account_id, line.balance, line.analytic_distribution)
                         for line in vat + withholding]
        move.button_draft()
        move.with_context(force_delete=True).unlink()
        new = self.env["account.move"].create(values)

        # Las líneas que calcula Odoo (cobro e impuestos) toman las cuentas,
        # importes y analítica del asiento original.
        commands = []
        tax_lines = new.line_ids.filtered("tax_repartition_line_id")
        if len(tax_lines) != len(tax_originals):
            raise Mismatch("líneas de impuestos distintas")
        for account, balance, distribution in tax_originals:
            line = min(tax_lines, key=lambda item: abs(item.balance - balance))
            tax_lines -= line
            commands.append(Command.update(line.id, {
                "account_id": account.id, "balance": balance,
                "amount_currency": balance, "analytic_distribution": distribution}))
        term = new.line_ids.filtered(lambda line: line.display_type == "payment_term")
        commands.append(Command.update(term.id, {
            "account_id": third_account_id, "analytic_distribution": third_analytic}))
        new.write({"line_ids": commands})
        new.action_post()
        if new.name != values["name"] or new.date != values["date"]:
            raise Mismatch("cambia el número o la fecha contable")
        if self._footprint(new) != before:
            raise Mismatch("los saldos por cuenta o proyecto no coinciden")
        return new

    # ------------------------------------------------------------------
    # Cobros y pagos
    # ------------------------------------------------------------------
    @staticmethod
    def _document(move):
        marker = "Documento origen: "
        text = str(move.narration or "")
        if marker not in text:
            return ""
        return text.split(marker, 1)[1].split("<", 1)[0].split("\n", 1)[0].strip()

    def _reconcile_settled(self):
        """Concilia cada factura liquidada con su asiento de cobro o pago: mismo
        documento de origen, cuenta e importe, con banco y candidato único."""
        invoices = self.env["account.move"].search([
            ("aicia_legacy_invoice", "=like", f"{self.year}/%"),
            ("aicia_legacy_state", "=", "settled"),
            ("payment_state", "=", "not_paid"),
            ("state", "=", "posted"),
        ])
        by_document = defaultdict(list)
        for journal_type in ("sale", "purchase"):
            for document, moves in self._entries_by_document(journal_type).items():
                by_document[document] += moves
        paid, missing = 0, []
        for invoice in invoices:
            third = invoice.line_ids.filtered(lambda line: line.display_type == "payment_term")
            found = self.env["account.move.line"]
            for move in by_document.get(self._document(invoice), []):
                if (move.date < invoice.date or not any(
                        line.account_id.code.startswith("57") for line in move.line_ids)):
                    continue
                found |= move.line_ids.filtered(
                    lambda line: line.account_id == third.account_id and not line.reconciled
                    and abs(line.balance + third.balance) < 0.005
                    and (not line.partner_id or line.partner_id == third.partner_id))
            if len(third) != 1 or len(found) != 1:
                missing.append(f"{invoice.name};{invoice.payment_reference};{len(found)}")
                continue
            if not found.partner_id:
                found.partner_id = third.partner_id
            (third | found).reconcile()
            paid += 1
        return paid, missing

    # ------------------------------------------------------------------
    # Histórico (solo consulta)
    # ------------------------------------------------------------------
    def _load_historic(self):
        """Carga las facturas anteriores a `year` sin contabilidad. Las ya
        cargadas se omiten. Devuelve cuántas crea por tipo."""
        book = openpyxl.load_workbook(BytesIO(base64.b64decode(self.data_file)), read_only=True)

        def rows(sheet):
            if sheet not in book.sheetnames:
                raise UserError(_("Falta la hoja %s.", sheet))
            values = book[sheet].iter_rows(values_only=True)
            header = next(values)
            return (dict(zip(header, row)) for row in values)

        # Los usuarios solo consultan el histórico: lo carga el asistente, que es
        # exclusivo del responsable de contabilidad.
        Historic = self.env["aicia.historic.invoice"].sudo()
        created = {}
        for sheet, (_journal, kind, column, _use) in SHEETS.items():
            thirds_sheet, vat_column = (
                ("Clientes", "NIF") if kind == "customer" else ("Proveedores", "CIF"))
            thirds = {row[column]: row for row in rows(thirds_sheet)}
            partners = {
                code.code: code.partner_id.commercial_partner_id.id
                for code in self.env["aicia.partner.code"].search([("partner_type", "=", kind)])
            }
            invoices = {}
            for row in rows(sheet):
                if not row.get("Año_Apunte") or row["Año_Apunte"] >= self.year:
                    continue
                key = (row["Año_Apunte"], row["ID_Factura"])
                invoice = invoices.setdefault(key, dict(row, base=0, tax=0))
                invoice["base"] += row["Base"] or 0
                invoice["tax"] += row["Cuota"] or 0
            done = {
                (item["year"], item["legacy_id"])
                for item in Historic.search_read(
                    [("kind", "=", kind), ("company_id", "=", self.env.company.id)],
                    ["year", "legacy_id"])
            }
            batch, total = [], 0
            for (year, legacy_id), invoice in invoices.items():
                if (year, legacy_id) in done:
                    continue
                third = thirds.get(invoice[column]) or {}
                batch.append({
                    "kind": kind,
                    "year": year,
                    "legacy_id": legacy_id,
                    "number": str(invoice.get("Numero_Factura") or "").strip(),
                    "date": self._legacy_date(invoice.get("Fecha_Factura")),
                    "partner_name": " ".join(filter(None, (
                        str(third.get(name) or "").strip() for name in ("Nombre", "Nombre2")))),
                    "partner_vat": str(third.get(vat_column) or "").strip(),
                    "partner_id": partners.get(str(invoice[column]), False),
                    "description": str(invoice.get("Descripcion") or "").strip(),
                    "amount_untaxed": invoice["base"] / 100.0,
                    "amount_tax": invoice["tax"] / 100.0,
                    "amount_total": (invoice["base"] + invoice["tax"]) / 100.0,
                    "state": ("cancelled" if invoice.get("Anulada")
                              else "settled" if invoice.get("Liquidada") else "pending"),
                })
                if len(batch) == 2000:
                    Historic.create(batch)
                    total += len(batch)
                    batch = []
                    self.env.flush_all()
                    self.env.invalidate_all()
            Historic.create(batch)
            created[kind] = total + len(batch)
        return created

    def action_load_historic(self):
        self.ensure_one()
        created = self._load_historic()
        self.report = _(
            "Facturas históricas cargadas: %(customer)s de cliente y %(supplier)s de proveedor.",
            **created)
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new"}

    # ------------------------------------------------------------------
    # Acción
    # ------------------------------------------------------------------
    def action_import(self):
        self.ensure_one()
        sheets = self._read_invoices()
        done = set(self.env["account.move"].search(
            [("aicia_legacy_invoice", "=like", f"{self.year}/%")]).mapped("aicia_legacy_invoice"))
        lines, pending_rows = [], []
        for sheet, invoices in sheets.items():
            journal_type, kind, column, _use = SHEETS[sheet]
            by_document = self._entries_by_document(journal_type)
            partners = {
                code.code: code.partner_id.commercial_partner_id
                for code in self.env["aicia.partner.code"].search([("partner_type", "=", kind)])
            }
            count = defaultdict(int)
            used = set()
            for invoice in invoices:
                number = str(invoice.get("Numero_Factura") or "").strip()
                reason = None
                if f"{self.year}/{invoice['ID_Factura']}" in done:
                    count["ya importada"] += 1
                    continue
                partner = partners.get(str(invoice[column]))
                # Un asiento ya convertido no existe: se descarta antes de leerlo.
                candidates = [move for move in by_document.get(number, []) if move.id not in used]
                found = self._match(invoice, candidates, journal_type, partner) if partner else []
                if not partner:
                    reason = "tercero sin código en Odoo"
                elif not found:
                    reason = "sin asiento que cuadre"
                elif len(found) > 1 and len(same_day := [
                        move for move in found
                        if move.date == self._legacy_date(invoice.get("Fecha_Factura"))]) != 1:
                    reason = "varios asientos posibles"
                else:
                    if len(found) > 1:
                        found = same_day
                    used.add(found[0].id)
                    try:
                        with self.env.cr.savepoint():
                            self._convert(found[0], invoice, sheet, partner)
                        count["convertida"] += 1
                        continue
                    except (Mismatch, UserError) as error:
                        reason = str(error).split("\n")[0][:120]
                    except Exception as error:  # noqa: BLE001 - queda en el informe
                        _logger.exception("Invoice import failed for %s/%s", self.year, invoice["ID_Factura"])
                        reason = f"error {type(error).__name__}"
                    self.env.invalidate_all()
                count[reason] += 1
                pending_rows.append(f"{sheet};{invoice['ID_Factura']};{number};{invoice['total']};{reason}")
            lines.append(f"{sheet}: {len(invoices)} facturas")
            lines += [f"  {value:5d}  {key}" for key, value in sorted(count.items(), key=lambda x: -x[1])]
        paid, missing = self._reconcile_settled()
        lines += [f"Conciliadas con su cobro o pago: {paid}",
                  f"Liquidadas sin cobro o pago identificado: {len(missing)}"]
        self.report = "\n".join(
            lines + ["", "Sin convertir:"] + pending_rows
            + ["", "Liquidadas sin conciliar (factura;número;candidatos):"] + missing)
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new"}
