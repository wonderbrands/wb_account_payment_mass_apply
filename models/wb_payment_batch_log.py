from odoo import fields, models


class WbPaymentBatchLog(models.Model):
    """Bitácora de eventos de la corrida (inicio, pausas, fin, resúmenes)."""

    _name = "wb.payment.batch.log"
    _description = "Bitácora de aplicación masiva"
    _order = "id desc"

    batch_id = fields.Many2one(
        "wb.payment.batch", required=True, ondelete="cascade", index=True)
    line_id = fields.Many2one("wb.payment.batch.line", ondelete="set null")
    level = fields.Selection(
        [("info", "Info"), ("warning", "Aviso"), ("error", "Error")],
        default="info", required=True)
    message = fields.Text(required=True)
    user_id = fields.Many2one("res.users", default=lambda self: self.env.user)
