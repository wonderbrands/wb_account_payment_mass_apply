from odoo import fields, models


class ResCompany(models.Model):
    _inherit = "res.company"

    # Equivalen a ORIGEN_FALLBACK_MOVE_IDS / ORIGEN_FALLBACK_NAME_PREFIJOS /
    # ORIGEN_MOVE_NAME_EXCLUIDOS del script, que estaban fijos en el código.
    wb_mass_apply_fallback_move_ids = fields.Many2many(
        "account.move",
        "wb_mass_apply_company_fallback_move_rel",
        "company_id",
        "move_id",
        string="Asientos de respaldo (saldos iniciales)",
        help="Asientos donde se buscan facturas no migradas y anticipos cuando el asiento "
             "de origen no existe como asiento propio.",
    )
    wb_mass_apply_fallback_prefixes = fields.Char(
        string="Prefijos de asientos de respaldo",
        default="INICI",
        help="Separados por coma. Los asientos cuyo nombre empieza así también son respaldo.",
    )
    wb_mass_apply_excluded_prefixes = fields.Char(
        string="Prefijos que nunca son asiento de origen",
        default="PAPANT",
        help="Separados por coma. Normalmente la secuencia de los pagos de aplicación, para "
             "que un anticipo nunca se concilie contra otro pago de aplicación.",
    )
