"""Extrae de General.mdb las hojas de facturas que lee el asistente.

Uso: python mdb_to_xlsx.py General.mdb facturas.xlsx
Necesita: pip install access-parser openpyxl
"""
import logging
import sys

import openpyxl
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from access_parser import AccessParser

TABLES = ("Fact_Clientes", "Fact_Proveedores", "Clientes", "Proveedores")

logging.disable(logging.CRITICAL)
database = AccessParser(sys.argv[1])
book = openpyxl.Workbook(write_only=True)
for name in TABLES:
    table = database.parse_table(name)
    sheet = book.create_sheet(name)
    sheet.append(list(table))
    for row in zip(*table.values()):
        sheet.append([ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v for v in row])
book.save(sys.argv[2])
