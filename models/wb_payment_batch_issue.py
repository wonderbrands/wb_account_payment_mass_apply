from odoo import fields, models

from ..services.catalog import CODE_SELECTION, SEVERITY_SELECTION


class WbPaymentBatchIssue(models.Model):
    """Incidencia de una fila (equivalente a una línea de reporte_excepciones.csv)."""

    _name = "wb.payment.batch.issue"
    _description = "Incidencia de aplicación masiva"
    _order = "severity_rank, row_number, id"

    line_id = fields.Many2one(
        "wb.payment.batch.line", required=True, ondelete="cascade", index=True)
    batch_id = fields.Many2one(
        related="line_id.batch_id", store=True, index=True)
    company_id = fields.Many2one(related="line_id.company_id", store=True)
    row_number = fields.Integer(related="line_id.row_number", store=True, string="Fila Excel")
    stage = fields.Selection(
        [("validation", "Validación"), ("execution", "Ejecución")],
        required=True)
    code = fields.Selection(CODE_SELECTION, string="Categoría", required=True)
    severity = fields.Selection(SEVERITY_SELECTION, required=True)
    severity_rank = fields.Integer()
    message = fields.Text(string="Qué pasó", required=True)
    suggested_action = fields.Text(string="Acción sugerida")
    amount = fields.Float(related="line_id.amount_to_apply", string="Importe")
    partner_name = fields.Char(related="line_id.partner_name", string="Proveedor")
    bill = fields.Char(related="line_id.bill")
    origin_entry = fields.Char(related="line_id.origin_entry", string="Asiento origen")
    line_state = fields.Selection(related="line_id.state", string="Estado de la fila")
