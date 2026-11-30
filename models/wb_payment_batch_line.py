from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services.catalog import BLOCK, SEVERITY_ORDER, SEVERITY_SELECTION, describe
from ..services.engine import OK

LINE_STATES = [
    ("pending", "Por validar"),
    ("ready", "Lista"),
    ("warning", "Lista con avisos"),
    ("blocked", "Bloqueada"),
    ("done", "Completa"),
    ("partial", "Parcial"),
    ("error", "Error"),
    ("skipped", "Omitida"),
]
CONC_STATES = [("pending", "Pendiente"), ("ok", "OK"), ("failed", "Falló")]

# Campos que vienen del layout: si el usuario los corrige, la fila vuelve a "Por validar".
LAYOUT_FIELDS = (
    "date", "historic_date", "journal_ref", "journal_name", "method_name", "partner_name",
    "amount_currency", "amount", "currency_code", "payment_way", "memo", "bill",
    "invoice_uuid", "invoice_folio", "origin_entry", "advance_account_code",
    "payable_account_code",
)
EXECUTABLE_STATES = ("ready", "warning", "partial", "error")
TRACE_MAX_CHARS = 20000


class WbPaymentBatchLine(models.Model):
    _name = "wb.payment.batch.line"
    _description = "Fila de aplicación masiva"
    _order = "batch_id, row_number"

    batch_id = fields.Many2one(
        "wb.payment.batch", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="batch_id.company_id", store=True, index=True)
    batch_state = fields.Selection(related="batch_id.state", string="Estado de la corrida")
    row_number = fields.Integer(string="Fila Excel", required=True, readonly=True)
    state = fields.Selection(LINE_STATES, default="pending", required=True, index=True,
                             readonly=True)

    # --- Datos del layout --------------------------------------------------- #
    date = fields.Date(string="Fecha")
    historic_date = fields.Date(string="Fecha de pago real (histórica)")
    journal_ref = fields.Char(string="journal_id")
    journal_name = fields.Char(string="Diario (layout)")
    method_name = fields.Char(string="Método de pago (layout)")
    partner_name = fields.Char(string="Proveedor (layout)")
    amount_currency = fields.Float(string="Importe en moneda")
    amount = fields.Float(string="Importe")
    amount_to_apply = fields.Float(
        string="Importe a aplicar", compute="_compute_amount_to_apply", store=True)
    currency_code = fields.Char(string="Moneda")
    payment_way = fields.Char(string="Forma de pago")
    memo = fields.Char()
    difference_handling = fields.Char(string="Diferencia de pago")
    po = fields.Char(string="PO")
    concept = fields.Char(string="Concepto")
    invoice_uuid = fields.Char(string="UUID factura")
    invoice_folio = fields.Char(string="Folio factura")
    folio_ant = fields.Char(string="Folio ANT")
    origin_entry = fields.Char(string="Asiento contable origen")
    matching_method = fields.Char(string="Método de matching")
    origin_block = fields.Char(string="Origen (bloque)")
    bill = fields.Char(string="BILL")
    advance_account_code = fields.Char(string="Cuenta de pago (control)")
    payable_account_code = fields.Char(string="Cuenta de factura (control)")
    parse_error = fields.Text(string="Error de lectura", readonly=True)
    duplicate_key = fields.Boolean(
        string="Duplicada en layout", readonly=True,
        help="Otra fila tiene proveedor+diario+fecha+importe+memo idénticos.")

    # --- Resolución (validación) ------------------------------------------ #
    partner_id = fields.Many2one("res.partner", string="Proveedor", readonly=True)
    journal_id = fields.Many2one("account.journal", string="Diario", readonly=True)
    payment_method_line_id = fields.Many2one(
        "account.payment.method.line", string="Método de pago", readonly=True)
    currency_id = fields.Many2one("res.currency", readonly=True)
    payable_account_id = fields.Many2one(
        "account.account", string="Cuenta Proveedores", readonly=True)
    advance_account_id = fields.Many2one(
        "account.account", string="Cuenta Anticipos", readonly=True)
    invoice_id = fields.Many2one("account.move", string="Factura", readonly=True)
    invoice_target_line_id = fields.Many2one(
        "account.move.line", string="Apunte destino (Conc. 1)", readonly=True)
    invoice_match = fields.Char(string="Cómo se localizó la factura", readonly=True)
    invoice_residual = fields.Float(string="Saldo factura", readonly=True)
    origin_line_id = fields.Many2one(
        "account.move.line", string="Apunte de origen (Conc. 2)", readonly=True)
    origin_move_id = fields.Many2one(
        related="origin_line_id.move_id", string="Asiento de origen")
    origin_match = fields.Char(string="Cómo se localizó el origen", readonly=True)

    # --- Resultado (ejecución) -------------------------------------------- #
    payment_id = fields.Many2one(
        "account.payment", string="Pago", readonly=True, ondelete="set null", index=True,
        copy=False)
    payment_move_id = fields.Many2one(related="payment_id.move_id", string="Asiento del pago")
    payment_payable_line_id = fields.Many2one(
        "account.move.line", string="Apunte Proveedores del pago", readonly=True)
    payment_advance_line_id = fields.Many2one(
        "account.move.line", string="Apunte Anticipos del pago", readonly=True)
    conc1_state = fields.Selection(CONC_STATES, string="Conc. 1 (factura)", default="pending",
                                   required=True, readonly=True)
    conc1_detail = fields.Char(string="Detalle Conc. 1", readonly=True)
    conc2_state = fields.Selection(CONC_STATES, string="Conc. 2 (origen)", default="pending",
                                   required=True, readonly=True)
    conc2_detail = fields.Char(string="Detalle Conc. 2", readonly=True)
    payment_residual = fields.Float(string="Residual del pago", readonly=True)
    last_run_seq = fields.Integer(readonly=True, copy=False)
    executed_at = fields.Datetime(string="Ejecutada el", readonly=True, copy=False)
    trace = fields.Text(string="Traza", readonly=True)

    # --- Incidencias -------------------------------------------------------- #
    issue_ids = fields.One2many("wb.payment.batch.issue", "line_id", string="Incidencias")
    severity = fields.Selection(SEVERITY_SELECTION, string="Severidad", readonly=True,
                                index=True)
    issue_codes = fields.Char(string="Categorías", readonly=True)

    _sql_constraints = [
        ("row_unique", "unique(batch_id, row_number)",
         "La fila ya existe en esta corrida."),
    ]

    @api.depends("amount_currency", "amount")
    def _compute_amount_to_apply(self):
        for line in self:
            line.amount_to_apply = line.amount_currency or line.amount or 0.0

    @api.depends("row_number", "bill", "origin_entry")
    def _compute_display_name(self):
        for line in self:
            line.display_name = _("Fila %(row)s · %(bill)s ← %(origin)s",
                                  row=line.row_number, bill=line.bill or "-",
                                  origin=line.origin_entry or "-")

    # ------------------------------------------------------------------ #
    # Edición por el usuario
    # ------------------------------------------------------------------ #

    def write(self, vals):
        edited = set(vals) & set(LAYOUT_FIELDS)
        if edited and not self.env.context.get("wb_mass_apply_internal"):
            for line in self:
                if line.state in ("done", "skipped"):
                    raise UserError(_("La fila %s ya está %s: no se puede editar.")
                                    % (line.row_number, dict(LINE_STATES)[line.state]))
                if line.batch_id.state in ("validating", "running"):
                    raise UserError(_("No se pueden editar filas mientras la corrida está en "
                                      "proceso. Pausa la corrida primero."))
        res = super().write(vals)
        if edited and not self.env.context.get("wb_mass_apply_internal"):
            self.issue_ids.unlink()
            self.with_context(wb_mass_apply_internal=True).write({
                "state": "pending", "severity": False, "issue_codes": False,
                "parse_error": False,
            })
            for line in self:
                line.batch_id._log(
                    "info", _("Fila %s editada por %s (%s): queda por validar.")
                    % (line.row_number, self.env.user.name, ", ".join(sorted(edited))), line)
        return res

    # ------------------------------------------------------------------ #
    # Aplicar resultado del motor
    # ------------------------------------------------------------------ #

    def _apply_outcome(self, outcome, stage):
        """Escribe el resultado de una validación/ejecución y regenera sus incidencias.

        Igual que reporte_excepciones.csv, las incidencias reflejan la última pasada.
        """
        self.ensure_one()
        vals = dict(outcome.vals)
        issues = list(outcome.issues)
        if stage == "validation":
            if self.parse_error and not any(c == "DATOS_DEL_LAYOUT" for c, _m in issues):
                issues.insert(0, ("DATOS_DEL_LAYOUT", "Datos/maestros: %s" % self.parse_error))
            severities = {describe(code)[0] for code, _m in issues}
            if BLOCK in severities:
                vals["state"] = "blocked"
            elif severities:
                vals["state"] = "warning"
            else:
                vals["state"] = "ready"
            header = _("=== Validación %s ===") % fields.Datetime.now()
            vals["trace"] = "\n".join([header] + outcome.trace)
        else:
            conc1 = vals.get("conc1_state", self.conc1_state)
            conc2 = vals.get("conc2_state", self.conc2_state)
            if conc1 == OK and conc2 == OK:
                vals["state"] = "done"
            elif self.payment_id:
                vals["state"] = "partial"
            else:
                vals["state"] = "error"
            if vals["state"] != "done" and not issues:
                issues.append(("OTRO", "La fila quedó %s sin detalle: conc.1=%s | conc.2=%s"
                               % (vals["state"], conc1, conc2)))
            vals["executed_at"] = fields.Datetime.now()
            header = _("=== Ejecución %s ===") % vals["executed_at"]
            previous = self.trace or ""
            vals["trace"] = ("\n".join([header] + outcome.trace) + "\n\n" + previous)[
                :TRACE_MAX_CHARS]

        ranked = sorted(issues, key=lambda i: SEVERITY_ORDER[describe(i[0])[0]])
        vals["severity"] = describe(ranked[0][0])[0] if ranked else False
        vals["issue_codes"] = ", ".join(sorted({c for c, _m in issues})) or False

        self.issue_ids.unlink()
        self.with_context(wb_mass_apply_internal=True).write(vals)
        if issues:
            self.env["wb.payment.batch.issue"].create([{
                "line_id": self.id,
                "stage": stage,
                "code": code,
                "severity": describe(code)[0],
                "severity_rank": SEVERITY_ORDER[describe(code)[0]],
                "message": message,
                "suggested_action": describe(code)[2],
            } for code, message in issues])

    def _add_issue(self, code, message, stage="validation"):
        """Agrega una incidencia sin borrar las existentes (comprobaciones por grupo)."""
        severity = describe(code)[0]
        self.env["wb.payment.batch.issue"].create([{
            "line_id": line.id,
            "stage": stage,
            "code": code,
            "severity": severity,
            "severity_rank": SEVERITY_ORDER[severity],
            "message": message,
            "suggested_action": describe(code)[2],
        } for line in self])
        self._recompute_from_issues()

    def _recompute_from_issues(self):
        """Recalcula severidad, categorías y estado de validación a partir de las incidencias."""
        for line in self:
            issues = line.issue_ids
            ranked = issues.sorted("severity_rank")
            vals = {
                "severity": ranked[:1].severity or False,
                "issue_codes": ", ".join(sorted(set(issues.mapped("code")))) or False,
            }
            if line.state in ("ready", "warning", "blocked"):
                if any(i.severity == BLOCK for i in issues):
                    vals["state"] = "blocked"
                elif issues:
                    vals["state"] = "warning"
                else:
                    vals["state"] = "ready"
            line.with_context(wb_mass_apply_internal=True).write(vals)

    # ------------------------------------------------------------------ #
    # Acciones de destrabe
    # ------------------------------------------------------------------ #

    def action_revalidate(self):
        lines = self.filtered(lambda l: l.state not in ("done", "skipped"))
        for batch in lines.batch_id:
            batch._check_not_processing()
            batch._run_validation_now(lines.filtered(lambda l, b=batch: l.batch_id == b))
        return True

    def action_execute_now(self):
        """Reintenta (o ejecuta) estas filas de inmediato, sin esperar al proceso en segundo plano."""
        if not self.env.user.has_group("wb_account_payment_mass_apply.group_mass_apply_manager"):
            raise UserError(_("Solo un Responsable de aplicación masiva puede ejecutar filas."))
        lines = self.filtered(lambda l: l.state in EXECUTABLE_STATES)
        if not lines:
            raise UserError(_("Solo se pueden ejecutar filas validadas (Lista, Lista con avisos, "
                              "Parcial o Error). Las filas bloqueadas o por validar deben "
                              "revalidarse primero."))
        if len(lines) > 50:
            raise UserError(_("Para más de 50 filas usa 'Ejecutar' en la corrida."))
        for batch in lines.batch_id:
            batch._check_not_processing()
            batch._run_execution_now(lines.filtered(lambda l, b=batch: l.batch_id == b))
        return True

    def action_skip(self):
        lines = self.filtered(lambda l: l.state not in ("done", "skipped"))
        for line in lines:
            line.batch_id._check_not_processing()
            line.with_context(wb_mass_apply_internal=True).write({"state": "skipped"})
            line.batch_id._log("warning", _("Fila %s omitida por %s.")
                               % (line.row_number, self.env.user.name), line)
        return True

    def action_unskip(self):
        for line in self.filtered(lambda l: l.state == "skipped"):
            line.batch_id._check_not_processing()
            line.with_context(wb_mass_apply_internal=True).write({"state": "pending"})
            line.batch_id._log("info", _("Fila %s reactivada por %s: queda por validar.")
                               % (line.row_number, self.env.user.name), line)
        return True

    def action_open_payment(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.payment",
            "res_id": self.payment_id.id,
            "view_mode": "form",
        }
