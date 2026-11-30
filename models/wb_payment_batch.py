import base64
import io
import logging
import re
import time
from collections import defaultdict
from datetime import timedelta

from psycopg2.extensions import TransactionRollbackError

from odoo import _, api, fields, models, modules
from odoo.exceptions import UserError

from ..services import layout
from ..services.engine import EPSILON, OK, MassApplyEngine, Outcome
from .wb_payment_batch_line import EXECUTABLE_STATES

_logger = logging.getLogger(__name__)

BATCH_STATES = [
    ("draft", "Borrador"),
    ("loaded", "Cargada"),
    ("validating", "Validando"),
    ("validated", "Validada"),
    ("running", "Ejecutando"),
    ("paused", "Pausada"),
    ("done", "Terminada"),
    ("cancel", "Cancelada"),
]
# Clave de los advisory locks de PostgreSQL de este módulo (primer entero).
LOCK_CLASS = 727001
SYNC_VALIDATION_LIMIT = 80   # hasta este nº de filas se valida en el momento
VALIDATION_COMMIT_EVERY = 25
EXECUTION_MAX_ATTEMPTS = 3   # reintentos ante deadlock / serialización
DEFAULT_TIME_BUDGET = 120
RE_UUID = re.compile(r"[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}")
MANAGER_GROUP = "wb_account_payment_mass_apply.group_mass_apply_manager"


class WbPaymentBatch(models.Model):
    _name = "wb.payment.batch"
    _description = "Corrida de aplicación masiva de anticipos"
    _inherit = ["mail.thread"]
    _order = "id desc"

    name = fields.Char(string="Corrida", required=True, readonly=True, copy=False,
                       default=lambda self: _("Nueva"))
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company, index=True)
    state = fields.Selection(BATCH_STATES, default="draft", required=True, tracking=True,
                             readonly=True, copy=False)
    file = fields.Binary(string="Layout (.xlsx)", attachment=True, copy=False)
    file_name = fields.Char(string="Nombre del archivo")
    file_hash = fields.Char(readonly=True, copy=False, index=True)
    sheet_name = fields.Char(string="Hoja leída", readonly=True)
    note = fields.Text(string="Notas")

    # Opciones de la corrida (equivalen a los flags del script)
    use_historic_date = fields.Boolean(
        string="Usar fecha histórica",
        help="Usa la columna 'Fecha de pago real (histórica)' como fecha contable "
             "(flag --usar-fecha-historica del script).")
    reuse_existing_payments = fields.Boolean(
        string="Reutilizar pagos idénticos existentes", default=True,
        help="Si existe un pago idéntico (proveedor+diario+fecha+importe+memo) creado fuera de "
             "cualquier corrida, se reutiliza en vez de crear otro. Desactivar equivale a "
             "--sin-reutilizar.")
    stop_on_error = fields.Boolean(
        string="Detener al primer error",
        help="Pausa la ejecución en cuanto una fila termina en Error o Parcial.")

    processing_user_id = fields.Many2one(
        "res.users", string="Procesa como", readonly=True, copy=False,
        help="Usuario con cuyos permisos se ejecuta el proceso en segundo plano.")
    run_seq = fields.Integer(string="Ejecución nº", readonly=True, copy=False)
    run_started_at = fields.Datetime(string="Inicio de la ejecución", readonly=True, copy=False)
    finished_at = fields.Datetime(string="Fin", readonly=True, copy=False)
    status_message = fields.Char(string="Estado del proceso", readonly=True, copy=False)

    line_ids = fields.One2many("wb.payment.batch.line", "batch_id", string="Filas")
    issue_ids = fields.One2many("wb.payment.batch.issue", "batch_id", string="Incidencias")
    log_ids = fields.One2many("wb.payment.batch.log", "batch_id", string="Bitácora")

    line_count = fields.Integer(compute="_compute_counters", string="Nº de filas")
    count_pending = fields.Integer(compute="_compute_counters", string="Por validar")
    count_ready = fields.Integer(compute="_compute_counters", string="Listas")
    count_warning = fields.Integer(compute="_compute_counters", string="Con avisos")
    count_blocked = fields.Integer(compute="_compute_counters", string="Bloqueadas")
    count_done = fields.Integer(compute="_compute_counters", string="Completas")
    count_partial = fields.Integer(compute="_compute_counters", string="Parciales")
    count_error = fields.Integer(compute="_compute_counters", string="Con error")
    count_skipped = fields.Integer(compute="_compute_counters", string="Omitidas")
    count_issues = fields.Integer(compute="_compute_counters", string="Nº de incidencias")
    amount_total = fields.Float(compute="_compute_counters", string="Importe total")
    amount_done = fields.Float(compute="_compute_counters", string="Importe aplicado")
    progress = fields.Float(compute="_compute_counters", string="Avance (%)")
    eta_text = fields.Char(compute="_compute_counters", string="Avance de la ejecución")

    # ------------------------------------------------------------------ #
    # ORM
    # ------------------------------------------------------------------ #

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("name", _("Nueva")) == _("Nueva"):
                vals["name"] = self.env["ir.sequence"].next_by_code("wb.payment.batch") or _("Nueva")
        return super().create(vals_list)

    def unlink(self):
        for batch in self:
            if batch.state not in ("draft", "loaded", "cancel"):
                raise UserError(_("Solo se pueden eliminar corridas en Borrador, Cargada o "
                                  "Cancelada (%s está %s).") % (batch.name, batch.state))
            if batch.line_ids.filtered("payment_id"):
                raise UserError(_("La corrida %s tiene pagos creados: no se puede eliminar.")
                                % batch.name)
        return super().unlink()

    def _compute_counters(self):
        groups = self.env["wb.payment.batch.line"]._read_group(
            [("batch_id", "in", self.ids)], ["batch_id", "state"],
            ["__count", "amount_to_apply:sum"])
        data = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))
        for batch, state, count, amount in groups:
            data[batch.id][state] = [count, amount or 0.0]
        issue_groups = self.env["wb.payment.batch.issue"]._read_group(
            [("batch_id", "in", self.ids)], ["batch_id"], ["__count"])
        issues = {batch.id: count for batch, count in issue_groups}
        for batch in self:
            counts = data[batch.id]
            total = sum(c for c, _a in counts.values())
            batch.line_count = total
            for state in ("pending", "ready", "warning", "blocked", "done", "partial", "error",
                          "skipped"):
                batch["count_%s" % state] = counts[state][0]
            batch.count_issues = issues.get(batch.id, 0)
            batch.amount_total = sum(a for _c, a in counts.values())
            batch.amount_done = counts["done"][1]
            finished = counts["done"][0] + counts["skipped"][0]
            batch.progress = (100.0 * finished / total) if total else 0.0
            batch.eta_text = batch._eta_text() if batch.state in ("running", "paused") else False

    def _eta_text(self):
        Line = self.env["wb.payment.batch.line"]
        processed = Line.search_count([("batch_id", "=", self.id),
                                       ("last_run_seq", "=", self.run_seq)])
        remaining = Line.search_count(self._execution_domain())
        text = _("Ejecución nº %(seq)s: %(done)s procesadas, %(left)s pendientes",
                 seq=self.run_seq, done=processed, left=remaining)
        if processed and remaining and self.run_started_at and self.state == "running":
            elapsed = (fields.Datetime.now() - self.run_started_at).total_seconds()
            eta = timedelta(seconds=int(elapsed / processed * remaining))
            text += _(" · ETA %s") % eta
        return text

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _log(self, level, message, line=None):
        self.ensure_one()
        self.env["wb.payment.batch.log"].sudo().create({
            "batch_id": self.id,
            "line_id": line.id if line else False,
            "level": level,
            "message": message,
            "user_id": self.env.user.id,
        })

    def _check_manager(self):
        if not self.env.user.has_group(MANAGER_GROUP):
            raise UserError(_("Esta acción requiere el permiso 'Responsable' de aplicación "
                              "masiva de anticipos."))

    def _check_not_processing(self):
        for batch in self:
            if batch.state in ("validating", "running"):
                raise UserError(_("La corrida %s se está procesando. Pausa la corrida o espera a "
                                  "que termine.") % batch.name)
            if batch.state == "cancel":
                raise UserError(_("La corrida %s está cancelada.") % batch.name)

    def _trigger_cron(self):
        cron = self.env.ref("wb_account_payment_mass_apply.ir_cron_process_batches",
                            raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    def _try_lock(self):
        self.env.cr.execute("SELECT pg_try_advisory_lock(%s, %s)", (LOCK_CLASS, self.id))
        return self.env.cr.fetchone()[0]

    def _unlock(self):
        self.env.cr.execute("SELECT pg_advisory_unlock(%s, %s)", (LOCK_CLASS, self.id))

    def _acquire_lock_or_raise(self):
        if not self._try_lock():
            raise UserError(_("La corrida %s se está procesando en segundo plano en este momento. "
                              "Intenta de nuevo en unos segundos.") % self.name)

    def _fresh_state(self):
        self.invalidate_recordset(["state", "stop_on_error", "run_seq"])
        return self.state

    def _make_engine(self):
        return MassApplyEngine(
            self.env, self.company_id,
            use_historic_date=self.use_historic_date,
            reuse_payments=self.reuse_existing_payments,
        )

    def _as_processing_user(self):
        user = self.processing_user_id or self.env.user
        return self.with_user(user).with_company(self.company_id)

    def _execution_domain(self):
        return [("batch_id", "=", self.id), ("state", "in", EXECUTABLE_STATES),
                ("last_run_seq", "<", self.run_seq)]

    def _can_commit(self):
        # Mismo criterio que account (account_move_send._can_commit).
        return not modules.module.current_test

    # ------------------------------------------------------------------ #
    # Carga del layout
    # ------------------------------------------------------------------ #

    def action_download_template(self):
        attachment = self.env["ir.attachment"].create({
            "name": "layout_aplicacion_anticipos.xlsx",
            "datas": base64.b64encode(layout.build_template()),
            "type": "binary",
        })
        return {"type": "ir.actions.act_url",
                "url": "/web/content/%s?download=true" % attachment.id, "target": "self"}

    def action_load(self):
        self.ensure_one()
        if self.state != "draft":
            raise UserError(_("El layout solo se carga en una corrida en Borrador."))
        if not self.file:
            raise UserError(_("Adjunta primero el archivo del layout (.xlsx)."))
        content = base64.b64decode(self.file)
        digest = layout.file_hash(content)
        duplicate = self.search([("id", "!=", self.id), ("file_hash", "=", digest),
                                 ("company_id", "=", self.company_id.id),
                                 ("state", "!=", "cancel")], limit=1)
        if duplicate:
            raise UserError(_("Este mismo archivo ya se cargó en la corrida %s (estado: %s). "
                              "Continúa esa corrida o cancélala antes de volver a cargarlo.")
                            % (duplicate.name, dict(BATCH_STATES)[duplicate.state]))
        try:
            sheet, rows = layout.read_layout(content)
        except layout.LayoutError as error:
            raise UserError(str(error)) from None

        keys = defaultdict(int)
        for row in rows:
            keys[layout.layout_key(row)] += 1
        for row in rows:
            row["duplicate_key"] = keys[layout.layout_key(row)] > 1
            row["batch_id"] = self.id
        Line = self.env["wb.payment.batch.line"]
        for start in range(0, len(rows), 1000):
            Line.create(rows[start:start + 1000])

        duplicates = sum(1 for r in rows if r["duplicate_key"])
        with_errors = sum(1 for r in rows if r["parse_error"])
        self.write({"state": "loaded", "file_hash": digest, "sheet_name": sheet,
                    "status_message": False})
        message = _("Layout '%(file)s' cargado: hoja '%(sheet)s', %(rows)s filas.",
                    file=self.file_name or "", sheet=sheet, rows=len(rows))
        if duplicates:
            message += _(" %s filas con clave repetida (no reutilizarán pagos por heurística).") \
                % duplicates
        if with_errors:
            message += _(" %s filas con datos ilegibles (quedarán bloqueadas).") % with_errors
        self._log("info", message)
        self.message_post(body=message)
        return True

    def action_reset_draft(self):
        for batch in self:
            batch._check_not_processing()
            if batch.line_ids.filtered("payment_id"):
                raise UserError(_("La corrida %s ya tiene pagos creados: no se puede volver a "
                                  "Borrador. Corrige las filas y revalida.") % batch.name)
            batch.line_ids.unlink()
            batch.write({"state": "draft", "file_hash": False, "sheet_name": False,
                         "run_seq": 0, "status_message": False})
            batch._log("info", _("Corrida devuelta a Borrador por %s.") % self.env.user.name)
        return True

    def action_cancel(self):
        for batch in self:
            if batch.state in ("validating", "running"):
                raise UserError(_("Pausa la corrida antes de cancelarla."))
            if batch.line_ids.filtered("payment_id"):
                raise UserError(_(
                    "La corrida %s tiene pagos creados y no se puede cancelar: cancelarla "
                    "permitiría volver a cargar el mismo archivo y duplicar pagos. Omite las "
                    "filas que no quieras aplicar.") % batch.name)
            batch.write({"state": "cancel", "status_message": False})
            batch._log("warning", _("Corrida cancelada por %s.") % self.env.user.name)
        return True

    # ------------------------------------------------------------------ #
    # Validación (pre-flight)
    # ------------------------------------------------------------------ #

    def action_validate(self):
        self.ensure_one()
        if self.state not in ("loaded", "validated", "paused", "done"):
            raise UserError(_("La corrida no se puede validar en estado %s.")
                            % dict(BATCH_STATES)[self.state])
        lines = self.line_ids.filtered(lambda l: l.state not in ("done", "skipped"))
        if not lines:
            raise UserError(_("No hay filas pendientes de validar."))
        lines.with_context(wb_mass_apply_internal=True).write({"state": "pending"})
        self.write({"state": "validating", "processing_user_id": self.env.user.id,
                    "status_message": _("Validando %s filas…") % len(lines)})
        self._log("info", _("Validación (pre-flight) iniciada por %s sobre %s filas. No se "
                            "escribe nada en contabilidad.") % (self.env.user.name, len(lines)))
        if len(lines) <= SYNC_VALIDATION_LIMIT:
            self._as_processing_user()._process(time.monotonic() + 600, commit=False)
        else:
            self._trigger_cron()
        return True

    def _run_validation_now(self, lines):
        """Revalida unas filas en el momento (botón de la fila)."""
        self.ensure_one()
        batch = self.with_company(self.company_id)
        lines = lines.with_env(batch.env)
        batch._acquire_lock_or_raise()
        try:
            engine = batch._make_engine()
            for line in lines:
                line._apply_outcome(engine.validate_line(line), "validation")
            batch._check_group_limits()
            batch._log("info", _("%s fila(s) revalidadas por %s: %s")
                       % (len(lines), self.env.user.name,
                          ", ".join(str(r) for r in lines.mapped("row_number")[:30])))
            if batch.state == "loaded" and not batch.line_ids.filtered(
                    lambda l: l.state == "pending"):
                batch.state = "validated"
        finally:
            batch._unlock()

    def _check_group_limits(self):
        """Comprobaciones por grupo de filas: suma por factura y por anticipo vs. saldo.

        La suma por factura es la del pre-flight del script; la suma por anticipo de
        origen es nueva (antes se hacía fuera, en la "Regla cero" del layout).
        """
        self.ensure_one()
        lines = self.line_ids.filtered(lambda l: l.state in ("ready", "warning", "blocked"))
        stale = lines.issue_ids.filtered(
            lambda i: i.code in ("SOBRE_APLICACION_FACTURA", "SOBRE_APLICACION_ORIGEN"))
        if stale:
            touched = stale.line_id
            stale.unlink()
            touched._recompute_from_issues()

        # Solo cuentan las filas que se van a ejecutar: una fila bloqueada que comparte
        # factura/anticipo no consume saldo. Si se corrige, al revalidarla se recalcula.
        by_target = defaultdict(lambda: self.env["wb.payment.batch.line"])
        by_origin = defaultdict(lambda: self.env["wb.payment.batch.line"])
        for line in lines.filtered(lambda l: l.state in ("ready", "warning")):
            if line.invoice_target_line_id and line.conc1_state != OK:
                by_target[line.invoice_target_line_id] |= line
            if line.origin_line_id and line.conc2_state != OK:
                by_origin[line.origin_line_id] |= line

        for target, group in by_target.items():
            total = sum(group.mapped("amount_to_apply"))
            residual = abs(target.amount_residual)
            if total - residual > EPSILON:
                label = target.move_id.name
                group._add_issue(
                    "SOBRE_APLICACION_FACTURA",
                    _("La suma de las %(n)s filas para %(doc)s (%(total).2f) excede su saldo "
                      "(%(res).2f) en %(diff).2f. Filas: %(rows)s",
                      n=len(group), doc=label, total=total, res=residual, diff=total - residual,
                      rows=", ".join(str(r) for r in group.mapped("row_number")[:20])))
        for origin, group in by_origin.items():
            total = sum(group.mapped("amount_to_apply"))
            residual = abs(origin.amount_residual)
            if total - residual > EPSILON:
                group._add_issue(
                    "SOBRE_APLICACION_ORIGEN",
                    _("La suma de las %(n)s filas que consumen el anticipo %(doc)s (apunte "
                      "%(line)s) es %(total).2f y su saldo abierto es %(res).2f (excede en "
                      "%(diff).2f). Filas: %(rows)s",
                      n=len(group), doc=origin.move_id.name, line=origin.id, total=total,
                      res=residual, diff=total - residual,
                      rows=", ".join(str(r) for r in group.mapped("row_number")[:20])))

    def _finish_validation(self):
        self._check_group_limits()
        self.invalidate_recordset()
        summary = _("Validación terminada: %(ready)s listas, %(warning)s con avisos, "
                    "%(blocked)s bloqueadas.", ready=self.count_ready,
                    warning=self.count_warning, blocked=self.count_blocked)
        self.write({"state": "validated", "status_message": summary})
        self._log("warning" if self.count_blocked else "info", summary)
        self.message_post(body=summary)

    # ------------------------------------------------------------------ #
    # Ejecución
    # ------------------------------------------------------------------ #

    def _check_can_execute(self, require_all_validated=True):
        self._check_manager()
        if not self.env.user.has_group("account.group_account_invoice"):
            raise UserError(_("Tu usuario no tiene permisos de Contabilidad para registrar pagos."))
        pending = self.line_ids.filtered(lambda l: l.state == "pending")
        if pending and require_all_validated:
            raise UserError(_("Hay %s fila(s) por validar (por ejemplo la fila %s). Pulsa "
                              "'Validar' antes de ejecutar.") % (len(pending),
                                                                 pending[0].row_number))
        other = self.search([("id", "!=", self.id), ("company_id", "=", self.company_id.id),
                             ("state", "=", "running")], limit=1)
        if other:
            raise UserError(_("La corrida %s se está ejecutando en esta empresa. Espera a que "
                              "termine o páusala: dos corridas a la vez pueden competir por las "
                              "mismas facturas y anticipos.") % other.name)

    def action_start(self):
        self.ensure_one()
        if self.state not in ("validated", "done"):
            raise UserError(_("Primero valida la corrida."))
        self._check_can_execute()
        executable = self.line_ids.filtered(lambda l: l.state in EXECUTABLE_STATES)
        if not executable:
            raise UserError(_("No hay filas para ejecutar (todas están completas, omitidas o "
                              "bloqueadas)."))
        self.write({
            "state": "running",
            "run_seq": self.run_seq + 1,
            "run_started_at": fields.Datetime.now(),
            "finished_at": False,
            "processing_user_id": self.env.user.id,
            "status_message": _("Ejecutando %s filas en segundo plano…") % len(executable),
        })
        blocked = self.count_blocked
        self._log("info", _("Ejecución nº %(seq)s iniciada por %(user)s: %(n)s filas. "
                            "%(blocked)s bloqueadas no se ejecutan.",
                            seq=self.run_seq, user=self.env.user.name, n=len(executable),
                            blocked=blocked))
        self._trigger_cron()
        return True

    def action_run_one(self):
        """Equivalente a `--limit 1`: ejecuta la siguiente fila ahora y muestra el resultado."""
        self.ensure_one()
        if self.state not in ("validated", "done", "paused"):
            raise UserError(_("Primero valida la corrida."))
        self._check_can_execute()
        line = self.env["wb.payment.batch.line"].search(
            [("batch_id", "=", self.id), ("state", "in", EXECUTABLE_STATES)],
            order="row_number", limit=1)
        if not line:
            raise UserError(_("No hay filas para ejecutar."))
        self._run_execution_now(line)
        return {
            "type": "ir.actions.act_window",
            "res_model": "wb.payment.batch.line",
            "res_id": line.id,
            "view_mode": "form",
            "target": "current",
        }

    def _run_execution_now(self, lines):
        self.ensure_one()
        self._check_can_execute(require_all_validated=False)
        self = self.with_company(self.company_id)  # noqa: PLW0642
        lines = lines.with_env(self.env)
        self.processing_user_id = self.env.user
        self._acquire_lock_or_raise()
        try:
            engine = self._make_engine()
            for line in lines:
                self._execute_one(engine, line)
            self._log("info", _("%(user)s ejecutó manualmente la(s) fila(s) %(rows)s: %(res)s",
                                user=self.env.user.name,
                                rows=", ".join(str(r) for r in lines.mapped("row_number")),
                                res=", ".join("%s=%s" % (l.row_number, l.state) for l in lines)))
            if not self.line_ids.filtered(
                    lambda l: l.state in EXECUTABLE_STATES + ("pending", "blocked")):
                self.write({"state": "done", "finished_at": fields.Datetime.now()})
        finally:
            self._unlock()

    def _execute_one(self, engine, line):
        """Ejecuta una fila con reintentos ante conflictos de concurrencia."""
        cr = self.env.cr
        outcome = None
        for attempt in range(1, EXECUTION_MAX_ATTEMPTS + 1):
            self.env.invalidate_all()
            try:
                with cr.savepoint():
                    outcome = engine.execute_line(line)
                break
            except TransactionRollbackError as error:
                _logger.warning("Fila %s: conflicto de concurrencia (intento %s/%s): %s",
                                line.row_number, attempt, EXECUTION_MAX_ATTEMPTS, error)
                if attempt == EXECUTION_MAX_ATTEMPTS:
                    outcome = Outcome()
                    outcome.issue("ERROR_TECNICO",
                                  "Conflicto de concurrencia con otro proceso tras %s intentos: %s"
                                  % (attempt, error))
                    break
                time.sleep(2 ** attempt)
        line._apply_outcome(outcome, "execution")
        line.with_context(wb_mass_apply_internal=True).last_run_seq = self.run_seq

    def _finish_execution(self):
        self.invalidate_recordset()
        pending = self.count_partial + self.count_error + self.count_blocked + self.count_pending
        summary = _("Ejecución nº %(seq)s terminada: %(done)s completas, %(partial)s parciales, "
                    "%(error)s con error, %(blocked)s bloqueadas, %(skipped)s omitidas.",
                    seq=self.run_seq, done=self.count_done, partial=self.count_partial,
                    error=self.count_error, blocked=self.count_blocked,
                    skipped=self.count_skipped)
        if pending:
            summary += _(" Corrige las filas con incidencias, revalídalas y vuelve a pulsar "
                         "'Ejecutar': las completas no se repiten.")
        self.write({"state": "done", "finished_at": fields.Datetime.now(),
                    "status_message": summary})
        self._log("warning" if pending else "info", summary)
        self.message_post(body=summary)

    def action_pause(self):
        for batch in self.filtered(lambda b: b.state in ("running", "validating")):
            batch._check_manager()
            previous = batch.state
            batch.write({"state": "paused" if previous == "running" else "loaded",
                         "status_message": _("Pausada por %s.") % self.env.user.name})
            batch._log("warning", _("%s pausada por %s.")
                       % ("Ejecución" if previous == "running" else "Validación",
                          self.env.user.name))
        return True

    def action_resume(self):
        self.ensure_one()
        if self.state != "paused":
            raise UserError(_("Solo se reanuda una corrida pausada."))
        self._check_can_execute()
        self.write({"state": "running", "processing_user_id": self.env.user.id,
                    "status_message": _("Reanudada por %s.") % self.env.user.name})
        self._log("info", _("Ejecución reanudada por %s.") % self.env.user.name)
        self._trigger_cron()
        return True

    def action_refresh(self):
        return True

    # ------------------------------------------------------------------ #
    # Proceso en segundo plano
    # ------------------------------------------------------------------ #

    def _process(self, deadline, commit=True):
        """Avanza la fase en curso (validación o ejecución) hasta `deadline`.

        Devuelve el número de filas procesadas. Hace commit por fila en ejecución
        (y cada pocas filas en validación, que es solo lectura), así que un corte
        del servidor nunca pierde más que la fila en curso, y esa fila se revierte
        completa.
        """
        self.ensure_one()
        commit = commit and self._can_commit()
        if not self._try_lock():
            return 0
        processed = 0
        try:
            engine = self._make_engine()
            Line = self.env["wb.payment.batch.line"]
            while time.monotonic() < deadline:
                state = self._fresh_state()
                if state == "validating":
                    lines = Line.search([("batch_id", "=", self.id), ("state", "=", "pending")],
                                        order="row_number", limit=100)
                    if not lines:
                        self._finish_validation()
                        if commit:
                            self.env.cr.commit()
                        break
                    for line in lines:
                        line._apply_outcome(engine.validate_line(line), "validation")
                        processed += 1
                        if commit and processed % VALIDATION_COMMIT_EVERY == 0:
                            self.env.cr.commit()
                        if time.monotonic() >= deadline:
                            break
                    if commit:
                        self.env.cr.commit()
                elif state == "running":
                    lines = Line.search(self._execution_domain(), order="row_number", limit=20)
                    if not lines:
                        self._finish_execution()
                        if commit:
                            self.env.cr.commit()
                        break
                    for line in lines:
                        if self._fresh_state() != "running" or time.monotonic() >= deadline:
                            break
                        self._execute_one(engine, line)
                        processed += 1
                        if commit:
                            self.env.cr.commit()
                        if self.stop_on_error and line.state in ("error", "partial"):
                            message = _("Ejecución detenida en la fila %(row)s (%(state)s) por la "
                                        "opción 'Detener al primer error'. Revisa la fila y "
                                        "pulsa 'Reanudar'.", row=line.row_number,
                                        state=dict(line._fields["state"].selection)[line.state])
                            self.write({"state": "paused", "status_message": message})
                            self._log("error", message, line)
                            if commit:
                                self.env.cr.commit()
                            return processed
                else:
                    break
        except Exception:
            if commit:
                self.env.cr.rollback()
            _logger.exception("Error inesperado procesando la corrida %s", self.name)
            self._log("error", _("Error inesperado del proceso en segundo plano; se reintentará "
                                 "en el siguiente ciclo. Si se repite, contacta a TI."))
            if commit:
                self.env.cr.commit()
            raise
        finally:
            self._unlock()
        return processed

    @api.model
    def _cron_process_batches(self):
        budget = int(self.env["ir.config_parameter"].sudo().get_param(
            "wb_account_payment_mass_apply.cron_time_budget", DEFAULT_TIME_BUDGET) or 0)
        deadline = time.monotonic() + max(budget, 15)
        batches = self.sudo().search([("state", "in", ("validating", "running"))], order="id")
        processed = 0
        for batch in batches:
            if time.monotonic() >= deadline:
                break
            try:
                processed += batch._as_processing_user()._process(deadline)
            except Exception:  # noqa: BLE001 - una corrida rota no detiene a las demás
                _logger.exception("Aplicación masiva: la corrida %s falló en este ciclo",
                                  batch.name)
                continue
        pending_work = False
        for batch in batches.exists():
            batch.invalidate_recordset(["state", "run_seq"])
            if batch.state in ("validating", "running"):
                pending_work = True
        # Se informa el bloque como terminado y, si queda trabajo, el cron se re-encola con
        # _trigger(). Así no retiene el hilo de cron durante toda la corrida (el API de
        # progreso lo repetiría hasta 10 veces seguidas): entre bloque y bloque pueden
        # correr los demás crons del servidor, que además tienen más prioridad.
        self.env["ir.cron"]._notify_progress(done=processed, remaining=0)
        if pending_work and processed:
            self._trigger_cron()

    # ------------------------------------------------------------------ #
    # Navegación y exportación
    # ------------------------------------------------------------------ #

    def action_view_lines(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "wb_account_payment_mass_apply.action_wb_payment_batch_line")
        action["domain"] = [("batch_id", "=", self.id)]
        states = self.env.context.get("line_states")
        if states:
            action["domain"].append(("state", "in", states))
        action["context"] = {"default_batch_id": self.id}
        return action

    def action_view_issues(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "wb_account_payment_mass_apply.action_wb_payment_batch_issue")
        action["domain"] = [("batch_id", "=", self.id)]
        return action

    def action_view_payments(self):
        self.ensure_one()
        payments = self.line_ids.payment_id
        return {
            "type": "ir.actions.act_window",
            "name": _("Pagos de %s") % self.name,
            "res_model": "account.payment",
            "view_mode": "list,form",
            "domain": [("id", "in", payments.ids)],
        }

    def action_export_xlsx(self):
        self.ensure_one()
        content = self._build_report_xlsx()
        attachment = self.env["ir.attachment"].create({
            "name": "%s_resultado.xlsx" % self.name.replace("/", "_"),
            "datas": base64.b64encode(content),
            "res_model": self._name,
            "res_id": self.id,
            "type": "binary",
        })
        return {"type": "ir.actions.act_url",
                "url": "/web/content/%s?download=true" % attachment.id, "target": "self"}

    def _build_report_xlsx(self):
        """Excel con las mismas columnas que los CSV del script: resultado, validación y
        excepciones."""
        import xlsxwriter  # noqa: PLC0415

        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output, {"in_memory": True})
        bold = workbook.add_format({"bold": True, "bg_color": "#DDEBF7", "border": 1})
        states = dict(self.env["wb.payment.batch.line"]._fields["state"].selection)
        severities = dict(self.env["wb.payment.batch.issue"]._fields["severity"].selection)

        def sheet(name, headers, rows):
            ws = workbook.add_worksheet(name)
            for col, title in enumerate(headers):
                ws.write(0, col, title, bold)
                ws.set_column(col, col, max(12, min(45, len(title) + 4)))
            for r, row in enumerate(rows, start=1):
                for c, value in enumerate(row):
                    ws.write(r, c, value if value not in (None, False) else "")
            ws.freeze_panes(1, 0)
            ws.autofilter(0, 0, max(len(rows), 1), len(headers) - 1)

        lines = self.line_ids.sorted("row_number")
        sheet("Resultado", [
            "fila_excel", "estado", "proveedor", "importe", "pago_id", "pago", "asiento_pago",
            "factura", "conciliacion_1", "conciliacion_2", "residual_pago", "detalle",
            "po", "bill", "asiento_origen", "severidad", "categorias",
        ], [[
            l.row_number, states.get(l.state), l.partner_id.display_name or l.partner_name,
            l.amount_to_apply, l.payment_id.id or "", l.payment_id.name or "",
            l.payment_move_id.name or "",
            l.invoice_id.name or (l.invoice_target_line_id and "apunte %s de %s" % (
                l.invoice_target_line_id.id, l.invoice_target_line_id.move_id.name)) or "",
            l.conc1_detail or l.conc1_state, l.conc2_detail or l.conc2_state,
            l.payment_residual, " | ".join(l.issue_ids.mapped("message")),
            l.po, l.bill, l.origin_entry, severities.get(l.severity, ""), l.issue_codes,
        ] for l in lines])

        sheet("Validación", [
            "fila_excel", "resultado", "proveedor", "diario", "importe", "fecha",
            "cuenta_proveedor", "cuenta_anticipo", "factura", "factura_residual",
            "asiento_origen", "apunte_origen", "incidencias",
        ], [[
            l.row_number, states.get(l.state), l.partner_id.display_name or l.partner_name,
            l.journal_id.display_name or l.journal_name, l.amount_to_apply,
            str(l.date or ""), l.payable_account_id.code or "", l.advance_account_id.code or "",
            l.invoice_id.name or "", l.invoice_residual, l.origin_entry,
            l.origin_line_id and "%s (%s)" % (l.origin_line_id.id, l.origin_match) or "",
            " | ".join(l.issue_ids.mapped("message")),
        ] for l in lines])

        issues = self.issue_ids.sorted(lambda i: (i.severity_rank, i.row_number))
        sheet("Excepciones", [
            "fila_excel", "severidad", "categoria", "que_paso", "accion_sugerida", "proveedor",
            "importe", "moneda", "fecha", "po", "bill", "folio_factura", "uuid_factura_memo",
            "concepto", "asiento_origen", "pago_id", "pago", "asiento_pago",
            "factura_localizada", "conciliacion_1", "conciliacion_2", "etapa",
        ], [[
            i.row_number, severities.get(i.severity), i.code, i.message, i.suggested_action,
            i.line_id.partner_id.display_name or i.line_id.partner_name, i.line_id.amount_to_apply,
            i.line_id.currency_code, str(i.line_id.date or ""), i.line_id.po, i.line_id.bill,
            i.line_id.invoice_folio,
            (RE_UUID.search(i.line_id.memo or "") or [""])[0] if i.line_id.memo else "",
            i.line_id.concept, i.line_id.origin_entry, i.line_id.payment_id.id or "",
            i.line_id.payment_id.name or "", i.line_id.payment_move_id.name or "",
            i.line_id.invoice_id.name or "", i.line_id.conc1_detail or i.line_id.conc1_state,
            i.line_id.conc2_detail or i.line_id.conc2_state,
            dict(i._fields["stage"].selection).get(i.stage),
        ] for i in issues])

        workbook.close()
        return output.getvalue()
