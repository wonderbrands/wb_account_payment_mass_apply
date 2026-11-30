"""Lectura del layout de Excel (equivalente a leer_layout/normalizar_* del script).

Sin pandas: se usa openpyxl en modo `read_only`, que recorre la hoja en streaming
y no carga el libro completo en memoria del servidor.
"""

import hashlib
import io
from datetime import date, datetime, timedelta

PREFERRED_SHEET = "Layout aplicaciones"
MAX_ROWS = 20000
MAX_FILE_BYTES = 15 * 1024 * 1024
EXCEL_EPOCH = date(1899, 12, 30)  # Excel: serial 1 == 1900-01-01
DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%m/%d/%Y")

# Encabezado del layout -> (campo de wb.payment.batch.line, tipo).
# Los mismos encabezados que COLUMNAS del script, más las columnas de control
# opcionales que pidió Finanzas.
COLUMNS = {
    "Fecha": ("date", "date"),
    "journal_id": ("journal_ref", "char"),
    "Diario": ("journal_name", "char"),
    "Método de pago": ("method_name", "char"),
    "Proveedor": ("partner_name", "char"),
    "Importe en moneda": ("amount_currency", "amount"),
    "Moneda del pago": ("currency_code", "char"),
    "Importe": ("amount", "amount"),
    "Forma de pago": ("payment_way", "char"),
    "Memo": ("memo", "char"),
    "Diferencia de pago": ("difference_handling", "char"),
    "PO": ("po", "char"),
    "Concepto": ("concept", "char"),
    "UUID Factura Definitiva": ("invoice_uuid", "char"),
    "Folio Factura Definitiva": ("invoice_folio", "char"),
    "Folio ANT (informativo)": ("folio_ant", "char"),
    "Asiento Contable origen": ("origin_entry", "char"),
    "Fecha de pago real (histórica)": ("historic_date", "date"),
    "Método de matching": ("matching_method", "char"),
    "Origen": ("origin_block", "char"),
    "BILL": ("bill", "char"),
    # Opcionales (control): si vienen, se comparan con lo que Odoo deriva.
    "Cuenta anticipo": ("advance_account_code", "char"),
    "Cuenta contable de pago": ("advance_account_code", "char"),
    "Cuenta contable de factura": ("payable_account_code", "char"),
}
REQUIRED_HEADERS = ("Fecha", "Proveedor", "Importe")
TEMPLATE_HEADERS = [h for h in COLUMNS if h not in ("Cuenta anticipo",)]


class LayoutError(Exception):
    """Error que impide leer el archivo completo (no una fila)."""


def _normalize_header(value):
    return " ".join(str(value).split()).casefold() if value is not None else ""


_HEADER_INDEX = {_normalize_header(k): k for k in COLUMNS}


def clean(value):
    """Celda -> None / str sin espacios / valor tal cual."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def to_text(value):
    """Texto de una celda; los números enteros pierden el '.0' (folios, ids)."""
    value = clean(value)
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def to_date(value):
    """Devuelve un `date` a partir de date/datetime/serial de Excel/str."""
    value = clean(value)
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        return EXCEL_EPOCH + timedelta(days=int(value))
    text = str(value).strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    raise ValueError("Fecha no reconocida: %r" % (value,))


def to_amount(value):
    value = clean(value)
    if value is None:
        return None
    if isinstance(value, str):
        value = value.replace("$", "").replace(",", "").replace(" ", "").strip()
        if not value:
            return None
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError("Importe no numérico: %r" % (value,)) from None


def file_hash(content):
    return hashlib.sha256(content).hexdigest()


def read_layout(content):
    """Lee el layout y devuelve (nombre_hoja, filas).

    Cada fila es un dict con los campos de `wb.payment.batch.line` más
    `row_number` (número de fila en Excel) y `parse_error` (texto o False).
    Las filas completamente vacías se ignoran.
    """
    if not content:
        raise LayoutError("El archivo está vacío.")
    if len(content) > MAX_FILE_BYTES:
        raise LayoutError("El archivo supera %d MB." % (MAX_FILE_BYTES // (1024 * 1024)))

    import openpyxl  # noqa: PLC0415 - dependencia externa declarada en el manifiesto

    try:
        workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as error:  # noqa: BLE001
        raise LayoutError("No se pudo abrir el archivo como Excel (.xlsx): %s" % error) from None

    try:
        if PREFERRED_SHEET in workbook.sheetnames:
            sheet = workbook[PREFERRED_SHEET]
        else:
            sheet = workbook.worksheets[0]
        rows = sheet.iter_rows(values_only=True)
        try:
            header = next(rows)
        except StopIteration:
            raise LayoutError("La hoja '%s' está vacía." % sheet.title) from None

        mapping = {}  # índice de columna -> (campo, tipo)
        found = set()
        for index, title in enumerate(header):
            canonical = _HEADER_INDEX.get(_normalize_header(title))
            if canonical:
                mapping[index] = COLUMNS[canonical]
                found.add(canonical)
        missing = [h for h in REQUIRED_HEADERS if h not in found]
        if missing:
            raise LayoutError(
                "A la hoja '%s' le faltan columnas obligatorias: %s. Encabezados encontrados: %s"
                % (sheet.title, ", ".join(missing),
                   ", ".join(str(h) for h in header if h is not None)))

        result = []
        for row_number, values in enumerate(rows, start=2):
            if not values or all(clean(v) is None for v in values):
                continue
            if len(result) >= MAX_ROWS:
                raise LayoutError("El layout supera el máximo de %d filas por corrida." % MAX_ROWS)
            data = {"row_number": row_number}
            errors = []
            for index, (field_name, kind) in mapping.items():
                raw = values[index] if index < len(values) else None
                try:
                    if kind == "date":
                        data[field_name] = to_date(raw)
                    elif kind == "amount":
                        data[field_name] = to_amount(raw)
                    else:
                        data[field_name] = to_text(raw)
                except ValueError as error:
                    data[field_name] = None
                    errors.append(str(error))
            data["parse_error"] = " | ".join(errors) or False
            result.append(data)
    finally:
        workbook.close()

    if not result:
        raise LayoutError("La hoja '%s' no tiene filas con datos." % sheet.title)
    return sheet.title, result


def layout_key(data):
    """Huella de la fila según el Excel (igual que clave_layout del script)."""
    amount = data.get("amount_currency")
    if amount is None:
        amount = data.get("amount")
    return (
        str(data.get("partner_name")),
        str(data.get("journal_ref")),
        data.get("date") and data["date"].isoformat(),
        amount,
        str(data.get("memo")),
    )


def build_template():
    """Plantilla vacía con los encabezados del layout (xlsx en bytes)."""
    import xlsxwriter  # noqa: PLC0415

    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(output, {"in_memory": True})
    sheet = workbook.add_worksheet(PREFERRED_SHEET)
    bold = workbook.add_format({"bold": True, "bg_color": "#DDEBF7", "border": 1})
    for col, title in enumerate(TEMPLATE_HEADERS):
        sheet.write(0, col, title, bold)
        sheet.set_column(col, col, max(14, len(title) + 2))
    sheet.freeze_panes(1, 0)
    workbook.close()
    return output.getvalue()
