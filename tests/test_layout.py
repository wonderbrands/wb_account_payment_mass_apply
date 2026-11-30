import io
from datetime import date

from odoo.tests import BaseCase, tagged

from ..services import layout


def make_xlsx(headers, rows, sheet_name="Layout aplicaciones"):
    import xlsxwriter

    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(output, {"in_memory": True})
    sheet = workbook.add_worksheet(sheet_name)
    for col, title in enumerate(headers):
        sheet.write(0, col, title)
    for r, row in enumerate(rows, start=1):
        for c, value in enumerate(row):
            if value is not None:
                sheet.write(r, c, value)
    workbook.close()
    return output.getvalue()


@tagged("post_install", "-at_install", "wb_mass_apply")
class TestLayout(BaseCase):

    def test_read_layout_rows_and_types(self):
        content = make_xlsx(
            ["Fecha", "journal_id", "Proveedor", "Importe en moneda", "Importe", " Memo ",
             "BILL", "Folio ANT (informativo)", "Columna desconocida"],
            [
                ["2026-09-30", 198, "Ledmania S.A. de C.V.", 1081.43, 1081.43, "m1",
                 "BILL/2026/09/0041", 879, "x"],
                [None, None, None, None, None, None, None, None, None],  # vacía: se ignora
                ["30/09/2026", "198", "Ledmania S.A. de C.V.", None, "$1,500.50", "m2",
                 "BILL/2026/09/0042", "880", None],
                ["fecha mala", 198, "Ledmania", None, "abc", None, None, None, None],
            ])
        sheet, rows = layout.read_layout(content)
        self.assertEqual(sheet, "Layout aplicaciones")
        self.assertEqual([r["row_number"] for r in rows], [2, 4, 5])
        first, second, bad = rows
        self.assertEqual(first["date"], date(2026, 9, 30))
        self.assertEqual(first["journal_ref"], "198")
        self.assertEqual(first["folio_ant"], "879")
        self.assertEqual(first["memo"], "m1")  # encabezado con espacios
        self.assertFalse(first["parse_error"])
        self.assertEqual(second["date"], date(2026, 9, 30))
        self.assertEqual(second["amount"], 1500.50)
        self.assertIsNone(second["amount_currency"])
        self.assertIn("Fecha no reconocida", bad["parse_error"])
        self.assertIn("Importe no numérico", bad["parse_error"])

    def test_missing_required_headers(self):
        content = make_xlsx(["Fecha", "Importe"], [["2026-01-01", 10]])
        with self.assertRaises(layout.LayoutError):
            layout.read_layout(content)

    def test_layout_key_detects_duplicates(self):
        row = {"partner_name": "A", "journal_ref": "1", "date": date(2026, 1, 1),
               "amount_currency": 10.0, "amount": 10.0, "memo": "m"}
        self.assertEqual(layout.layout_key(row), layout.layout_key(dict(row)))
        self.assertNotEqual(layout.layout_key(row), layout.layout_key(dict(row, memo="otro")))

    def test_template_is_readable(self):
        content = layout.build_template()
        with self.assertRaises(layout.LayoutError) as ctx:
            layout.read_layout(content)  # sin filas
        self.assertIn("no tiene filas", str(ctx.exception))
