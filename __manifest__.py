{
    "name": "WB - Aplicación masiva de anticipos a facturas de proveedor",
    "version": "18.0.1.0.0",
    "category": "Accounting/Accounting",
    "summary": "Carga un layout de Excel, valida (pre-flight) y aplica en segundo plano "
               "anticipos contra facturas de proveedor con doble conciliación.",
    "description": """
Migración a Odoo del script odoo_pago_conciliacion.py.

Por cada fila del layout:
  1. Crea y publica un pago de proveedor en el diario de anticipos.
  2. Conciliación 1: aplica el apunte de Proveedores del pago a la factura (BILL)
     con el mismo método del widget de pagos pendientes de la factura.
  3. Conciliación 2: concilia el apunte de Anticipos del pago contra el apunte
     abierto del asiento contable de origen.

Incluye pre-flight en solo lectura, ejecución en segundo plano reanudable
(commit por fila), pausa, detener al primer error, catálogo de incidencias con
acción sugerida y exportación del resultado a Excel.
""",
    "author": "Wonder Brands",
    "license": "LGPL-3",
    "depends": ["account", "mail"],
    "external_dependencies": {"python": ["openpyxl", "xlsxwriter"]},
    "data": [
        "security/wb_mass_apply_security.xml",
        "security/ir.model.access.csv",
        "data/ir_sequence_data.xml",
        "data/ir_cron_data.xml",
        "views/wb_payment_batch_line_views.xml",
        "views/wb_payment_batch_issue_views.xml",
        "views/wb_payment_batch_views.xml",
        "views/res_config_settings_views.xml",
        "views/menus.xml",
    ],
    "installable": True,
    "application": False,
    "auto_install": False,
}
