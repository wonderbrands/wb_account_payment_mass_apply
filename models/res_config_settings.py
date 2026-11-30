from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    wb_mass_apply_fallback_move_ids = fields.Many2many(
        related="company_id.wb_mass_apply_fallback_move_ids", readonly=False)
    wb_mass_apply_fallback_prefixes = fields.Char(
        related="company_id.wb_mass_apply_fallback_prefixes", readonly=False)
    wb_mass_apply_excluded_prefixes = fields.Char(
        related="company_id.wb_mass_apply_excluded_prefixes", readonly=False)
    wb_mass_apply_cron_time_budget = fields.Integer(
        string="Segundos por bloque de proceso",
        config_parameter="wb_account_payment_mass_apply.cron_time_budget",
        default=120,
        help="Tiempo máximo que el proceso en segundo plano trabaja antes de hacer una pausa "
             "y reprogramarse. Mantenerlo por debajo del límite de tiempo de los crons del "
             "servidor.",
    )
