"""Motor de aplicación: port al ORM de odoo_pago_conciliacion.py.

Cada función conserva el comportamiento y las guardas del script (se cita el
nombre original en el docstring). Diferencias deliberadas, todas para ser más
estricto, nunca más permisivo:

* Los errores se lanzan con su código de catálogo (`ApplyError`).
* Búsquedas por nombre parcial (`ilike`) de proveedor/diario exigen un único
  resultado: en multi-proveedor, elegir "el primero" puede ser otro contacto.
* Todas las búsquedas se limitan a la empresa de la corrida.
* Si el método de pago no tiene "Cuenta de pagos pendientes", la fila se bloquea:
  en Odoo 18 con Contabilidad instalada ese pago no genera asiento
  (`account.payment._generate_journal_entry` exige `outstanding_account_id`), así
  que el respaldo del script a la cuenta del diario nunca podía funcionar.
* Se valida la fecha contable contra las fechas de bloqueo.
* La heurística de "pago idéntico existente" ignora pagos que ya pertenecen a
  otra fila de cualquier corrida.
"""

import logging

from odoo.exceptions import AccessError, UserError, ValidationError
from psycopg2.extensions import TransactionRollbackError

from .catalog import ApplyError

_logger = logging.getLogger(__name__)

EPSILON = 0.005
POSTED_PAYMENT_STATES = ("in_process", "paid")
OK, FAILED, PENDING = "ok", "failed", "pending"


class Outcome:
    """Lo que una validación/ejecución de fila produce: valores, incidencias y traza."""

    def __init__(self):
        self.vals = {}
        self.issues = []  # [(código, mensaje)]
        self.trace = []

    def issue(self, code, message):
        self.issues.append((code, str(message)))

    def log(self, message):
        self.trace.append(str(message))

    def has_code(self, code):
        return any(c == code for c, _m in self.issues)


def _odoo_error_code(error):
    if isinstance(error, ApplyError):
        return error.code
    if isinstance(error, (UserError, ValidationError, AccessError)):
        return "ERROR_ODOO"
    return "ERROR_TECNICO"


def _error_text(error):
    if isinstance(error, (UserError, ValidationError, AccessError)):
        return error.args[0] if error.args else str(error)
    return str(error) or error.__class__.__name__


class MassApplyEngine:
    """Resuelve y ejecuta filas de una corrida. Una instancia por bloque de proceso:
    mantiene cachés de maestros (los cientos de filas comparten proveedor, diario,
    método, moneda y pocas facturas)."""

    def __init__(self, env, company, use_historic_date=False, reuse_payments=True):
        self.env = env
        self.company = company
        self.use_historic_date = use_historic_date
        self.reuse_payments = reuse_payments
        self.fallback_prefixes = tuple(
            p.strip() for p in (company.wb_mass_apply_fallback_prefixes or "").split(",") if p.strip()
        )
        self.excluded_prefixes = tuple(
            p.strip().upper()
            for p in (company.wb_mass_apply_excluded_prefixes or "").split(",") if p.strip()
        )
        self._cache = {}
        self._fallback_move_ids = None
        self._used_payment_ids = None

    # ------------------------------------------------------------------ #
    # Utilidades
    # ------------------------------------------------------------------ #

    def _cached(self, key, compute):
        if key not in self._cache:
            self._cache[key] = compute()
        return self._cache[key]

    def _company_domain(self, model):
        return self.env[model]._check_company_domain(self.company)

    @staticmethod
    def _code(account):
        return account.code if account else "?"

    # ------------------------------------------------------------------ #
    # Maestros (resolver_* del script)
    # ------------------------------------------------------------------ #

    def resolve_partner(self, name):
        """resolver_proveedor: exacto -> =ilike -> ilike (único) -> RFC."""
        if not name:
            raise ApplyError("DATOS_DEL_LAYOUT", "Falta el Proveedor en la fila.")

        def compute():
            Partner = self.env["res.partner"]
            base = self._company_domain("res.partner")
            for domain, must_be_unique in (
                ([("name", "=", name)], False),
                ([("name", "=ilike", name)], False),
                ([("name", "ilike", name)], True),
                ([("vat", "=", name)], False),
            ):
                found = Partner.search(base + domain, limit=2)
                if not found:
                    continue
                if must_be_unique and len(found) > 1:
                    raise ApplyError(
                        "DATOS_DEL_LAYOUT",
                        "El proveedor %r no existe con ese nombre exacto y coincide parcialmente "
                        "con varios contactos (%s). Escribe el nombre exacto."
                        % (name, ", ".join(found.mapped("display_name"))))
                return found[:1]
            raise ApplyError("DATOS_DEL_LAYOUT", "Proveedor no encontrado en Odoo: %r" % name)

        return self._cached(("partner", name), compute)

    def resolve_journal(self, journal_ref, name, outcome=None):
        """resolver_diario: prioriza el ID explícito; si no existe, cae al nombre."""

        def compute():
            Journal = self.env["account.journal"]
            note = None
            if journal_ref:
                try:
                    journal_id = int(float(journal_ref))
                except (TypeError, ValueError):
                    journal_id = None
                if journal_id:
                    journal = Journal.browse(journal_id).exists()
                    if journal and journal.company_id == self.company:
                        return journal, None
                    note = ("journal_id=%s no existe en la empresa %s; se buscó por nombre."
                            % (journal_ref, self.company.name))
            if not name:
                raise ApplyError("DATOS_DEL_LAYOUT",
                                 "No se pudo resolver el Diario (ni journal_id ni nombre).")
            base = [("company_id", "=", self.company.id)]
            journal = Journal.search(base + [("name", "=", name)], limit=1)
            if not journal:
                found = Journal.search(base + [("name", "ilike", name)], limit=2)
                if len(found) > 1:
                    raise ApplyError(
                        "DATOS_DEL_LAYOUT",
                        "El diario %r coincide parcialmente con varios diarios (%s)."
                        % (name, ", ".join(found.mapped("display_name"))))
                journal = found
            if not journal:
                raise ApplyError("DATOS_DEL_LAYOUT", "Diario no encontrado en Odoo: %r" % name)
            return journal, note

        journal, note = self._cached(("journal", journal_ref, name), compute)
        if note and outcome:
            outcome.log("! " + note)
        if journal.type not in ("bank", "cash", "credit"):
            raise ApplyError(
                "DATOS_DEL_LAYOUT",
                "El diario %s es de tipo '%s': los pagos solo se registran en diarios de banco, "
                "efectivo o tarjeta." % (journal.display_name, journal.type))
        return journal

    def resolve_method_line(self, journal, method_name):
        """resolver_metodo_pago: método saliente del diario (por nombre, código o el primero)."""

        def compute():
            lines = journal.outbound_payment_method_line_ids
            if method_name:
                wanted = method_name.casefold()
                for match in (
                    lambda l: (l.name or "").casefold() == wanted,
                    lambda l: wanted in (l.name or "").casefold(),
                    lambda l: wanted in (l.payment_method_id.name or "").casefold(),
                ):
                    found = lines.filtered(match)
                    if found:
                        return found[:1]
            found = lines.filtered(lambda l: l.code == "manual") or lines
            if not found:
                raise ApplyError(
                    "CONFIG_CUENTAS",
                    "El diario %s no tiene métodos de pago salientes (%r)."
                    % (journal.display_name, method_name))
            return found[:1]

        return self._cached(("method", journal.id, method_name), compute)

    def _account_by_code(self, code):
        def compute():
            Account = self.env["account.account"].with_company(self.company)
            return Account.search(
                self._company_domain("account.account") + [("code", "=", code)], limit=1)

        return self._cached(("account", code), compute)

    def advance_account(self, method_line, override_code=None):
        """cuenta_anticipo_del_metodo: la cuenta de pagos pendientes del método.

        Es la ÚNICA fuente del rol del apunte de Anticipos: nunca se deduce del
        `account_type` (120.01.001 es `liability_payable` a propósito, igual que
        201.01.001).
        """
        account = method_line.payment_account_id
        if not account:
            raise ApplyError(
                "CONFIG_CUENTAS",
                "El método de pago '%s' del diario %s no tiene 'Cuenta de pagos pendientes'. "
                "En Odoo 18 un pago así no genera asiento, así que no se puede conciliar. "
                "Configúrala en el diario (pestaña Pagos salientes)."
                % (method_line.name, method_line.journal_id.display_name))
        if override_code:
            wanted = self._account_by_code(override_code.strip())
            if not wanted:
                raise ApplyError(
                    "CONFIG_CUENTAS",
                    "La cuenta de pago %r del layout no existe en Odoo." % override_code)
            if wanted != account:
                raise ApplyError(
                    "CONFIG_CUENTAS",
                    "La cuenta de pago del layout (%s) no coincide con la cuenta de pagos "
                    "pendientes del método '%s' (%s): el pago generaría su apunte en %s."
                    % (wanted.code, method_line.name, account.code, account.code))
        return account

    def payable_account(self, partner, control_code=None):
        """cuenta_pagar_del_socio: `property_account_payable_id` del contacto."""
        account = partner.with_company(self.company).property_account_payable_id
        if not account:
            raise ApplyError(
                "CONFIG_CUENTAS",
                "El proveedor %s no tiene cuenta de Proveedores configurada."
                % partner.display_name)
        if control_code and control_code.strip() != account.code:
            raise ApplyError(
                "CONFIG_CUENTAS",
                "La cuenta de factura del layout (%s) no coincide con la cuenta de Proveedores "
                "del contacto %s (%s)." % (control_code, partner.display_name, account.code))
        return account

    def resolve_currency(self, code):
        if not code:
            return self.env["res.currency"]

        def compute():
            Currency = self.env["res.currency"].with_context(active_test=False)
            currency = Currency.search([("name", "=", code.strip().upper())], limit=1)
            if not currency:
                raise ApplyError("DATOS_DEL_LAYOUT", "Moneda no encontrada: %r" % code)
            if not currency.active:
                raise ApplyError("DATOS_DEL_LAYOUT", "La moneda %s está inactiva en Odoo." % code)
            return currency

        return self._cached(("currency", code), compute)

    DEFAULT_MX_PAYMENT_WAY = "l10n_mx_edi.payment_method_transferencia"  # 03

    def resolve_mx_payment_way(self, name):
        """resolver_forma_pago_sat: solo si está la localización MX.

        Vacía -> «Transferencia electrónica de fondos» (03), como pide Finanzas.
        Acepta el nombre o la clave SAT ("03"). Si no se reconoce, la fila se bloquea
        en lugar de dejar que Odoo ponga otra forma de pago en el complemento.
        """
        if ("l10n_mx_edi.payment.method" not in self.env
                or "l10n_mx_edi_payment_method_id" not in self.env["account.payment"]._fields):
            return None
        name = (name or "").strip()

        def compute():
            Way = self.env["l10n_mx_edi.payment.method"]
            if not name:
                return (self.env.ref(self.DEFAULT_MX_PAYMENT_WAY, raise_if_not_found=False)
                        or Way.search([("code", "=", "03")], limit=1))
            return (Way.search([("code", "=", name)], limit=1)
                    or Way.search([("name", "=ilike", name)], limit=1)
                    or Way.search([("name", "ilike", name)], limit=1))

        way = self._cached(("mx_way", name), compute)
        if not way:
            raise ApplyError(
                "DATOS_DEL_LAYOUT",
                "Forma de pago %r no reconocida: usa el nombre o la clave SAT (p. ej. 03) "
                "o deja la columna vacía para «Transferencia electrónica de fondos»." % name)
        return way

    # ------------------------------------------------------------------ #
    # Valores del pago (construir_valores_pago)
    # ------------------------------------------------------------------ #

    def build_payment_values(self, line, outcome=None):
        """Traduce la fila a valores de `account.payment` + contexto de cuentas."""
        if line.parse_error:
            raise ApplyError("DATOS_DEL_LAYOUT", "Datos/maestros: %s" % line.parse_error)
        pay_date = (self.use_historic_date and line.historic_date) or line.date
        if not pay_date:
            raise ApplyError("DATOS_DEL_LAYOUT", "Falta la Fecha del pago.")
        amount = line.amount_to_apply
        if not amount or amount <= 0:
            raise ApplyError("DATOS_DEL_LAYOUT", "Importe inválido o cero: %r" % amount)

        partner = self.resolve_partner(line.partner_name)
        journal = self.resolve_journal(line.journal_ref, line.journal_name, outcome)
        method_line = self.resolve_method_line(journal, line.method_name)
        currency = self.resolve_currency(line.currency_code)
        payable = self.payable_account(partner, line.payable_account_code)
        advance = self.advance_account(method_line, line.advance_account_code)
        if payable == advance:
            raise ApplyError(
                "CONFIG_CUENTAS",
                "La cuenta de Proveedores y la de Anticipos son la misma (%s): los dos apuntes "
                "del pago serían indistinguibles." % payable.code)

        violated = self.company._get_violated_lock_dates(pay_date, False, journal)
        if violated:
            lock_date, lock_field = violated[-1]
            raise ApplyError(
                "FECHA_BLOQUEADA",
                "La fecha %s cae en un periodo bloqueado (%s: %s)."
                % (pay_date, lock_field, lock_date))

        vals = {
            "payment_type": "outbound",
            "partner_type": "supplier",
            "partner_id": partner.id,
            "amount": round(amount, 6),
            "date": pay_date,
            "journal_id": journal.id,
            "payment_method_line_id": method_line.id,
            "company_id": self.company.id,
        }
        if currency:
            vals["currency_id"] = currency.id
        if line.memo:
            vals["memo"] = line.memo
        way = self.resolve_mx_payment_way(line.payment_way)
        if way:
            vals["l10n_mx_edi_payment_method_id"] = way.id

        ctx = {
            "partner": partner,
            "journal": journal,
            "method_line": method_line,
            "currency": currency,
            "payable": payable,
            "advance": advance,
            "date": pay_date,
            "amount": vals["amount"],
        }
        return vals, ctx

    # ------------------------------------------------------------------ #
    # Facturas (criterios_factura / buscar_factura / apunte_factura_abierto)
    # ------------------------------------------------------------------ #

    def _bill_criteria(self, line, bill_only=False):
        criteria = []
        if line.bill:
            criteria.append([("name", "=", line.bill)])
        if bill_only:
            return criteria
        if line.invoice_uuid and "l10n_mx_edi_cfdi_uuid" in self.env["account.move"]._fields:
            criteria.append([("l10n_mx_edi_cfdi_uuid", "=", line.invoice_uuid)])
        if line.invoice_folio:
            criteria.append([("ref", "ilike", line.invoice_folio)])
            criteria.append([("payment_reference", "ilike", line.invoice_folio)])
        return criteria

    def _find_bill(self, criteria, partner):
        Move = self.env["account.move"]
        base = [("move_type", "=", "in_invoice"), ("state", "=", "posted"),
                ("company_id", "=", self.company.id)]
        passes = []
        if partner:
            passes.append(base + [("commercial_partner_id", "=", partner.commercial_partner_id.id)])
        passes.append(base)
        for pass_domain in passes:
            for criterion in criteria:
                domain = pass_domain + criterion
                bill_id = self._cached(("bill", repr(domain)),
                                       lambda d=domain: Move.search(d, limit=1).id)
                if bill_id:
                    return Move.browse(bill_id)
        return Move

    def bill_open_line(self, bill, account):
        lines = bill.line_ids.filtered(
            lambda l: l.account_id == account and not l.reconciled
            and abs(l.amount_residual) > EPSILON
        ).sorted("id")
        if not lines:
            raise ApplyError(
                "FACTURA_SIN_SALDO",
                "La factura %s no tiene apuntes pendientes de conciliar en la cuenta %s."
                % (bill.name, account.code))
        return lines[0]

    # ------------------------------------------------------------------ #
    # Candidatos (filtrar_candidatos_origen / elegir_candidato_origen)
    # ------------------------------------------------------------------ #

    def _is_excluded_move(self, move):
        name = (move.name or "").upper()
        return any(name.startswith(p) for p in self.excluded_prefixes)

    def _filter_candidates(self, candidates, reference_line, exclude_move_ids):
        """Descarta el asiento del propio pago y los apuntes del mismo signo."""
        ref_balance = reference_line.balance if reference_line else 0.0
        valid, discarded = self.env["account.move.line"], []
        for cand in candidates:
            if cand.move_id.id in exclude_move_ids or self._is_excluded_move(cand.move_id):
                discarded.append("apunte %s: es el asiento del propio pago (%s)"
                                 % (cand.id, cand.move_id.name))
                continue
            if ref_balance and cand.balance * ref_balance > 0:
                discarded.append("apunte %s: mismo signo (balance %s vs %s), no es contrapartida"
                                 % (cand.id, cand.balance, ref_balance))
                continue
            valid |= cand
        return valid, discarded

    @staticmethod
    def _choose_candidate(candidates, level, amount, partner, ambiguous_code):
        """Desempata por importe exacto y luego por proveedor; si sigue ambiguo, falla."""
        if len(candidates) == 1:
            return candidates, level
        if amount:
            exact = candidates.filtered(lambda c: abs(abs(c.amount_residual) - amount) <= EPSILON)
            if len(exact) == 1:
                return exact, "%s, importe exacto" % level
            if exact:
                candidates = exact
        if partner:
            same = candidates.filtered(lambda c: c.partner_id == partner)
            if len(same) == 1:
                return same, "%s, socio exacto" % level
            if same:
                candidates = same
        raise ApplyError(
            ambiguous_code,
            "Hay %d apuntes candidatos igual de válidos (%s) y ni el importe ni el proveedor los "
            "desempatan: %s. Concílialo a mano o precisa la referencia."
            % (len(candidates), level, ", ".join(str(i) for i in candidates.ids[:8])))

    def fallback_move_ids(self):
        """Asientos de respaldo (INICI): los configurados + los que empiezan por el prefijo."""
        if self._fallback_move_ids is None:
            ids = set(self.company.wb_mass_apply_fallback_move_ids.ids)
            Move = self.env["account.move"]
            for prefix in self.fallback_prefixes:
                ids.update(Move.search([("company_id", "=", self.company.id),
                                        ("name", "=like", prefix + "%")]).ids)
            self._fallback_move_ids = sorted(ids)
        return self._fallback_move_ids

    def _fallback_label(self):
        return "/".join(self.fallback_prefixes) or "respaldo"

    # ------------------------------------------------------------------ #
    # Conciliación 1: destino (localizar_destino_conciliacion1)
    # ------------------------------------------------------------------ #

    def _fallback_invoice_line(self, label, account, partner, payment_line, amount):
        """localizar_apunte_factura_respaldo: apunte abierto del INICI con esa etiqueta."""
        if not label:
            raise ApplyError("FACTURA_NO_EXISTE",
                             "No hay etiqueta (BILL ni UUID) con la que buscar en el respaldo.")
        fallback_ids = self.fallback_move_ids()
        candidates = self.env["account.move.line"]
        if fallback_ids:
            candidates = self.env["account.move.line"].search([
                ("account_id", "=", account.id),
                ("reconciled", "=", False),
                ("parent_state", "=", "posted"),
                ("move_id", "in", fallback_ids),
                ("name", "ilike", label),
            ], order="id asc")
        valid, discarded = self._filter_candidates(candidates, payment_line, set())
        if not valid:
            raise ApplyError(
                "FACTURA_NO_EXISTE",
                "No hay apunte abierto con la etiqueta %r en el asiento de respaldo (%s), cuenta "
                "%s (candidatos: %d%s)."
                % (label, self._fallback_label(), account.code, len(candidates),
                   "; " + "; ".join(discarded[:5]) if discarded else ""))
        return self._choose_candidate(
            valid, "respaldo %s, etiqueta contiene %s" % (self._fallback_label(), label),
            amount, partner, "DESTINO_AMBIGUO")

    def locate_invoice_target(self, line, account, partner, payment_line=None, amount=None):
        """Cascada de 4 niveles: BILL -> respaldo por BILL -> UUID/folio -> respaldo por UUID.

        Devuelve (tipo, registro, cómo) con tipo 'invoice' (account.move) o
        'line' (account.move.line del respaldo).
        """
        failures = []
        bill = self._find_bill(self._bill_criteria(line, bill_only=True), partner)
        if bill:
            return "invoice", bill, "factura por BILL"
        if line.bill:
            try:
                target, how = self._fallback_invoice_line(
                    line.bill, account, partner, payment_line, amount)
                return "line", target, how
            except ApplyError as error:
                if error.code == "DESTINO_AMBIGUO":
                    raise
                failures.append("por BILL: %s" % error)
        bill = self._find_bill(self._bill_criteria(line), partner)
        if bill:
            return "invoice", bill, "factura por UUID/folio"
        if line.invoice_uuid:
            try:
                target, how = self._fallback_invoice_line(
                    line.invoice_uuid, account, partner, payment_line, amount)
                return "line", target, how
            except ApplyError as error:
                if error.code == "DESTINO_AMBIGUO":
                    raise
                failures.append("por UUID: %s" % error)
        raise ApplyError(
            "FACTURA_NO_EXISTE",
            "Factura de proveedor no encontrada (BILL=%r, Folio=%r, UUID=%r) y tampoco hay un "
            "apunte abierto con esa etiqueta en el asiento de respaldo%s."
            % (line.bill, line.invoice_folio, line.invoice_uuid,
               " [%s]" % " | ".join(failures) if failures else ""))

    # ------------------------------------------------------------------ #
    # Conciliación 2: origen (localizar_apunte_origen)
    # ------------------------------------------------------------------ #

    def locate_origin_line(self, origin_name, account, partner, advance_line=None, amount=None,
                           exclude_move_ids=()):
        """Nivel 1 asiento propio (si existe y está agotado, FALLA: no cae al respaldo);
        nivel 2 respaldo con etiqueta exacta; nivel 3 respaldo con etiqueta que contiene."""
        if not origin_name:
            raise ApplyError("ORIGEN_NO_LOCALIZADO", "La fila no trae 'Asiento Contable origen'.")
        exclude_move_ids = set(exclude_move_ids or ())
        AML = self.env["account.move.line"]
        base = [("account_id", "=", account.id), ("reconciled", "=", False),
                ("parent_state", "=", "posted")]

        move_ids = self._cached(
            ("origin_moves", origin_name),
            lambda: self.env["account.move"].search(
                [("name", "=", origin_name), ("company_id", "=", self.company.id)],
                order="id asc").ids)
        if move_ids:
            usable = [m for m in move_ids if m not in exclude_move_ids]
            candidates = AML.search(base + [("move_id", "in", usable)], order="id asc") \
                if usable else AML
            valid, discarded = self._filter_candidates(candidates, advance_line, exclude_move_ids)
            if valid:
                return self._choose_candidate(
                    valid, "asiento contable propio %s" % origin_name, amount, partner,
                    "ORIGEN_AMBIGUO")
            raise ApplyError(
                "ORIGEN_AGOTADO",
                "El asiento origen %r SÍ existe (id=%s) pero no tiene ningún apunte abierto y "
                "utilizable en la cuenta de anticipos %s (candidatos: %d%s). NO se cae al respaldo "
                "%s para no consumir dos veces el mismo anticipo."
                % (origin_name, ", ".join(str(m) for m in move_ids), account.code,
                   len(candidates), "; " + "; ".join(discarded[:5]) if discarded else "",
                   self._fallback_label()))

        fallback_ids = self.fallback_move_ids()
        if fallback_ids:
            for level, criterion in (
                ("respaldo %s, etiqueta exacta" % self._fallback_label(), ("name", "=", origin_name)),
                ("respaldo %s, etiqueta contiene" % self._fallback_label(),
                 ("name", "ilike", origin_name)),
            ):
                candidates = AML.search(
                    base + [("move_id", "in", fallback_ids), criterion], order="id asc")
                valid, _discarded = self._filter_candidates(
                    candidates, advance_line, exclude_move_ids)
                if valid:
                    return self._choose_candidate(valid, level, amount, partner, "ORIGEN_AMBIGUO")

        raise ApplyError(
            "ORIGEN_NO_LOCALIZADO",
            "El asiento origen %r no existe como asiento contable y tampoco se encontró un apunte "
            "abierto con esa etiqueta en el asiento de respaldo (%s), cuenta %s."
            % (origin_name, self._fallback_label(), account.code))

    # ------------------------------------------------------------------ #
    # Conciliación: verificación (conciliados_entre_si / contrapartidas_de)
    # ------------------------------------------------------------------ #

    def reconciled_together(self, line_a, line_b):
        return bool(self.env["account.partial.reconcile"].search_count([
            "|",
            "&", ("debit_move_id", "=", line_a.id), ("credit_move_id", "=", line_b.id),
            "&", ("debit_move_id", "=", line_b.id), ("credit_move_id", "=", line_a.id),
        ]))

    def counterparts(self, line):
        partials = self.env["account.partial.reconcile"].search([
            "|", ("debit_move_id", "=", line.id), ("credit_move_id", "=", line.id)])
        others = (partials.debit_move_id | partials.credit_move_id) - line
        return others

    @staticmethod
    def already_reconciled(line):
        return line.reconciled or abs(line.amount_residual) <= EPSILON

    def verify(self, payment_line, other_line, label):
        """verificar_conciliacion: los DOS apuntes deben quedar conciliados entre sí."""
        if not self.reconciled_together(payment_line, other_line):
            raise ApplyError(
                "OTRO",
                "%s: los apuntes %s y %s NO quedaron conciliados entre sí después de la operación "
                "(el apunte %s está conciliado contra %s)."
                % (label, payment_line.id, other_line.id, payment_line.id,
                   self.counterparts(payment_line).ids or "nada"))
        return payment_line.amount_residual

    # ------------------------------------------------------------------ #
    # Pago (buscar_pago_existente / obtener_pago_publicado / apuntes_del_pago)
    # ------------------------------------------------------------------ #

    def used_payment_ids(self):
        if self._used_payment_ids is None:
            Line = self.env["wb.payment.batch.line"].sudo()
            self._used_payment_ids = set(
                Line.search([("payment_id", "!=", False)]).payment_id.ids)
        return self._used_payment_ids

    def find_existing_payment(self, vals):
        domain = [
            ("company_id", "=", self.company.id),
            ("partner_id", "=", vals["partner_id"]),
            ("journal_id", "=", vals["journal_id"]),
            ("payment_type", "=", vals["payment_type"]),
            ("date", "=", vals["date"]),
            ("amount", ">=", vals["amount"] - EPSILON),
            ("amount", "<=", vals["amount"] + EPSILON),
            ("state", "!=", "canceled"),
        ]
        if vals.get("memo"):
            domain.append(("memo", "=", vals["memo"]))
        used = self.used_payment_ids()
        for payment in self.env["account.payment"].search(domain, order="id desc", limit=20):
            if payment.id not in used:
                return payment
        return self.env["account.payment"]

    def get_posted_payment(self, line, vals, outcome):
        Payment = self.env["account.payment"].with_company(self.company)
        payment = line.payment_id
        if payment:
            outcome.log("♻ Pago de una ejecución anterior: %s (id=%s)" % (payment.name, payment.id))
        else:
            existing = (self.find_existing_payment(vals)
                        if self.reuse_payments and not line.duplicate_key else Payment)
            if existing:
                payment = existing
                outcome.issue("PAGO_REUTILIZADO",
                              "Se reutilizó el pago existente %s (id=%s, estado %s)."
                              % (payment.name, payment.id, payment.state))
                outcome.log("♻ Pago idéntico ya existente reutilizado: %s (id=%s)"
                            % (payment.name, payment.id))
            else:
                payment = Payment.create(vals)
                outcome.log("✔ Pago creado: id=%s" % payment.id)
            # Se guarda en la fila en la MISMA transacción que la creación del pago:
            # no puede quedar un pago creado sin registro en la corrida.
            line.payment_id = payment
            self.used_payment_ids().add(payment.id)

        if payment.state == "draft":
            payment.action_post()
        if payment.state not in POSTED_PAYMENT_STATES:
            raise ApplyError(
                "PAGO_SIN_PUBLICAR",
                "El pago %s no quedó publicado (estado=%s); no se puede conciliar."
                % (payment.id, payment.state))
        outcome.log("✔ Pago publicado: %s (estado=%s)" % (payment.name, payment.state))
        return payment

    def payment_lines(self, payment, payable, advance):
        move = payment.move_id
        if not move:
            raise ApplyError("PAGO_SIN_ASIENTO",
                             "El pago %s no generó asiento contable." % payment.id)
        payables = move.line_ids.filtered(lambda l: l.account_id == payable)
        advances = move.line_ids.filtered(lambda l: l.account_id == advance)
        if len(payables) != 1 or len(advances) != 1:
            raise ApplyError(
                "APUNTES_DEL_PAGO",
                "El asiento %s no tiene exactamente un apunte en la cuenta de Proveedores (%s: %d) "
                "y uno en la cuenta de Anticipos (%s: %d). Apuntes: %s."
                % (move.name, payable.code, len(payables), advance.code, len(advances),
                   ", ".join("%s=%s" % (l.id, l.account_id.code) for l in move.line_ids)))
        return payables, advances

    # ------------------------------------------------------------------ #
    # VALIDACIÓN (validar_fila): solo lectura
    # ------------------------------------------------------------------ #

    def validate_line(self, line):
        outcome = Outcome()
        v = outcome.vals
        v.update({
            "partner_id": False, "journal_id": False, "payment_method_line_id": False,
            "currency_id": False, "payable_account_id": False, "advance_account_id": False,
            "invoice_id": False, "invoice_target_line_id": False, "invoice_match": False,
            "invoice_residual": 0.0, "origin_line_id": False, "origin_match": False,
        })
        try:
            vals, ctx = self.build_payment_values(line, outcome)
        except ApplyError as error:
            outcome.issue(error.code, error.message)
            return outcome
        v.update({
            "partner_id": ctx["partner"].id,
            "journal_id": ctx["journal"].id,
            "payment_method_line_id": ctx["method_line"].id,
            "currency_id": ctx["currency"].id or False,
            "payable_account_id": ctx["payable"].id,
            "advance_account_id": ctx["advance"].id,
        })
        outcome.log("Proveedor %s | Diario %s | Método %s | %s %s | Fecha %s"
                    % (ctx["partner"].display_name, ctx["journal"].display_name,
                       ctx["method_line"].name, ctx["amount"], line.currency_code or "",
                       ctx["date"]))
        outcome.log("Cuentas: Proveedores %s | Anticipos %s"
                    % (ctx["payable"].code, ctx["advance"].code))

        exclude = {line.payment_id.move_id.id} if line.payment_id.move_id else set()

        if line.conc1_state != OK:
            try:
                kind, target, how = self.locate_invoice_target(
                    line, ctx["payable"], ctx["partner"], amount=ctx["amount"])
                v["invoice_match"] = how
                if kind == "invoice":
                    v["invoice_id"] = target.id
                    v["invoice_residual"] = target.amount_residual
                    if line.bill and target.name != line.bill:
                        outcome.issue(
                            "FACTURA_DISTINTA_AL_BILL",
                            "La factura localizada %s no coincide con el BILL del layout %s "
                            "(se encontró por UUID/folio)." % (target.name, line.bill))
                    open_line = self.bill_open_line(target, ctx["payable"])
                    v["invoice_target_line_id"] = open_line.id
                    outcome.log("Conc.1 -> %s (%s), residual %s" % (target.name, how,
                                                                     target.amount_residual))
                else:
                    v["invoice_target_line_id"] = target.id
                    v["invoice_residual"] = target.amount_residual
                    outcome.issue(
                        "FACTURA_EN_SALDOS_INICIALES",
                        "El BILL %s no existe como factura en Odoo: se aplicaría al apunte %s del "
                        "respaldo (%s)." % (line.bill, target.id, how))
                    outcome.log("Conc.1 -> apunte %s de %s (%s)" % (target.id, target.move_id.name,
                                                                   how))
            except ApplyError as error:
                outcome.issue(error.code, "Conc.1: %s" % error.message)

        if line.conc2_state != OK:
            try:
                origin, how = self.locate_origin_line(
                    line.origin_entry, ctx["advance"], ctx["partner"], amount=ctx["amount"],
                    exclude_move_ids=exclude)
                v["origin_line_id"] = origin.id
                v["origin_match"] = how
                outcome.log("Conc.2 -> apunte %s de %s (%s), residual %s"
                            % (origin.id, origin.move_id.name, how, origin.amount_residual))
            except ApplyError as error:
                outcome.issue(error.code, "Conc.2: %s" % error.message)

        if line.duplicate_key:
            outcome.issue(
                "CLAVE_DUPLICADA",
                "Otra fila del Excel tiene proveedor+diario+fecha+importe+memo idénticos; no se "
                "reutilizarán pagos por heurística para esta fila.")
        return outcome

    # ------------------------------------------------------------------ #
    # EJECUCIÓN (procesar_fila)
    # ------------------------------------------------------------------ #

    def execute_line(self, line):
        """Crea/publica el pago y ejecuta las dos conciliaciones de la fila.

        Cada paso va en su propio savepoint: si una conciliación falla, el pago y la
        otra conciliación se conservan (igual que el script, donde son independientes).
        Los errores de concurrencia (TransactionRollbackError) se propagan para que el
        llamador reintente la fila completa.
        """
        outcome = Outcome()
        v = outcome.vals
        cr = self.env.cr

        if not line.payment_id and (line.conc1_state == OK or line.conc2_state == OK):
            outcome.log("! La fila tenía conciliaciones en OK pero su pago ya no existe: "
                        "se reinician.")
            line.write({"conc1_state": PENDING, "conc2_state": PENDING})

        # --- Paso 1: pago ------------------------------------------------- #
        try:
            with cr.savepoint():
                vals, ctx = self.build_payment_values(line, outcome)
                payment = self.get_posted_payment(line, vals, outcome)
                payable_line, advance_line = self.payment_lines(
                    payment, ctx["payable"], ctx["advance"])
        except TransactionRollbackError:
            raise
        except Exception as error:  # noqa: BLE001 - una fila nunca tumba la corrida
            outcome.issue(_odoo_error_code(error), "Pago: %s" % _error_text(error))
            outcome.log("✖ Pago: %s" % _error_text(error))
            if not isinstance(error, (ApplyError, UserError, ValidationError, AccessError)):
                _logger.exception("Fila %s: error inesperado en el pago", line.row_number)
            return outcome

        v.update({
            "partner_id": ctx["partner"].id,
            "journal_id": ctx["journal"].id,
            "payment_method_line_id": ctx["method_line"].id,
            "currency_id": ctx["currency"].id or False,
            "payable_account_id": ctx["payable"].id,
            "advance_account_id": ctx["advance"].id,
            "payment_payable_line_id": payable_line.id,
            "payment_advance_line_id": advance_line.id,
        })
        outcome.log("Asiento del pago %s | apunte Proveedores %s (%s) | apunte Anticipos %s (%s)"
                    % (payment.move_id.name, payable_line.id, ctx["payable"].code,
                       advance_line.id, ctx["advance"].code))

        # --- Paso 2: Conciliación 1 --------------------------------------- #
        if line.conc1_state == OK:
            outcome.log("= Conciliación 1 ya realizada en una ejecución anterior.")
        else:
            try:
                with cr.savepoint():
                    self._reconcile_invoice(line, ctx, payable_line, outcome)
            except TransactionRollbackError:
                raise
            except Exception as error:  # noqa: BLE001
                v["conc1_state"] = FAILED
                v["conc1_detail"] = "FALLÓ: %s" % _error_text(error)
                outcome.issue(_odoo_error_code(error), "Conc.1: %s" % _error_text(error))
                outcome.log("✖ Conciliación 1 FALLÓ: %s" % _error_text(error))
                if not isinstance(error, (ApplyError, UserError, ValidationError, AccessError)):
                    _logger.exception("Fila %s: error inesperado en Conc.1", line.row_number)

        # --- Paso 3: Conciliación 2 --------------------------------------- #
        if line.conc2_state == OK:
            outcome.log("= Conciliación 2 ya realizada en una ejecución anterior.")
        else:
            try:
                with cr.savepoint():
                    self._reconcile_origin(line, ctx, payment, advance_line, outcome)
            except TransactionRollbackError:
                raise
            except Exception as error:  # noqa: BLE001
                v["conc2_state"] = FAILED
                v["conc2_detail"] = "FALLÓ: %s" % _error_text(error)
                outcome.issue(_odoo_error_code(error), "Conc.2: %s" % _error_text(error))
                outcome.log("✖ Conciliación 2 FALLÓ: %s" % _error_text(error))
                if not isinstance(error, (ApplyError, UserError, ValidationError, AccessError)):
                    _logger.exception("Fila %s: error inesperado en Conc.2", line.row_number)

        if line.duplicate_key:
            outcome.issue(
                "CLAVE_DUPLICADA",
                "Otra fila del Excel tiene proveedor+diario+fecha+importe+memo idénticos; no se "
                "reutilizó ningún pago previo por heurística.")
        return outcome

    def _reconcile_invoice(self, line, ctx, payable_line, outcome):
        """conciliar_con_factura."""
        v = outcome.vals
        kind, target, how = self.locate_invoice_target(
            line, payable_line.account_id, ctx["partner"], payment_line=payable_line,
            amount=ctx["amount"])
        label = target.name if kind == "invoice" else "apunte %s de %s" % (
            target.id, target.move_id.name)
        v["invoice_match"] = how
        if kind == "invoice":
            v["invoice_id"] = target.id
            if line.bill and target.name != line.bill:
                outcome.issue("FACTURA_DISTINTA_AL_BILL",
                              "Conc.1: la factura localizada %s no coincide con el BILL del layout "
                              "%s (se encontró por UUID/folio)." % (target.name, line.bill))
        else:
            v["invoice_id"] = False
            v["invoice_target_line_id"] = target.id
            outcome.issue("FACTURA_EN_SALDOS_INICIALES",
                          "Conc.1: el BILL %s no existe como factura en Odoo: el pago se aplica al "
                          "%s (%s)." % (line.bill, label, how))

        # El atajo "ya estaba conciliado" solo vale si lo está CONTRA este destino.
        if self.already_reconciled(payable_line):
            others = self.counterparts(payable_line)
            expected = others.filtered(
                lambda l: l.move_id == target if kind == "invoice" else l == target)
            if expected:
                v["conc1_state"] = OK
                v["conc1_detail"] = "OK (ya estaba conciliado, apuntes %s+%s)" % (
                    payable_line.id, expected[0].id)
                outcome.log("= Conciliación 1: el apunte %s ya estaba conciliado con %s."
                            % (payable_line.id, label))
                return
            raise ApplyError(
                "YA_CONCILIADO_CON_OTRO",
                "El apunte de Proveedores %s ya está conciliado, pero contra %s y no contra %s."
                % (payable_line.id, others.ids or "nada identificable", label))

        if kind == "invoice":
            target_line = self.bill_open_line(target, payable_line.account_id)
            # Mismo método que el botón «Añadir» del widget de pagos pendientes.
            target.js_assign_outstanding_line(payable_line.id)
            method = "js_assign_outstanding_line"
        else:
            target_line = target
            (payable_line | target_line).reconcile()
            method = "reconcile"
        v["invoice_target_line_id"] = target_line.id

        residual = self.verify(payable_line, target_line, "Conc.1")
        v["payment_residual"] = residual
        v["conc1_state"] = OK
        if kind == "invoice":
            v["invoice_residual"] = target.amount_residual
            v["conc1_detail"] = (
                "OK (factura %s, apuntes %s+%s, %s, payment_state=%s, residual_factura=%s)"
                % (target.name, payable_line.id, target_line.id, method, target.payment_state,
                   target.amount_residual))
            outcome.log("✔ Conciliación 1 OK: pago aplicado a %s vía %s | factura "
                        "payment_state=%s residual=%s"
                        % (target.name, method, target.payment_state, target.amount_residual))
        else:
            v["invoice_residual"] = target_line.amount_residual
            v["conc1_detail"] = "OK (%s, apuntes %s+%s, %s, %s)" % (
                label, payable_line.id, target_line.id, method, how)
            outcome.log("✔ Conciliación 1 OK: apunte %s <-> %s (%s)"
                        % (payable_line.id, target_line.id, how))
        if abs(residual) > EPSILON:
            outcome.issue("APLICACION_PARCIAL",
                          "Conc.1: aplicación PARCIAL: el apunte del pago %s quedó con residual %s"
                          % (payable_line.id, residual))

    def _reconcile_origin(self, line, ctx, payment, advance_line, outcome):
        """conciliar_con_origen."""
        v = outcome.vals
        origin, how = self.locate_origin_line(
            line.origin_entry, advance_line.account_id, ctx["partner"],
            advance_line=advance_line, amount=ctx["amount"],
            exclude_move_ids={payment.move_id.id})
        v["origin_line_id"] = origin.id
        v["origin_match"] = how

        if self.reconciled_together(advance_line, origin):
            v["conc2_state"] = OK
            v["conc2_detail"] = "OK (ya estaba conciliado, apuntes %s+%s)" % (
                advance_line.id, origin.id)
            outcome.log("= Conciliación 2: los apuntes %s y %s ya estaban conciliados entre sí."
                        % (advance_line.id, origin.id))
            return
        if self.already_reconciled(advance_line):
            raise ApplyError(
                "YA_CONCILIADO_CON_OTRO",
                "El apunte de Anticipos %s ya está conciliado, pero contra %s y no contra el "
                "apunte de origen %s." % (advance_line.id,
                                          self.counterparts(advance_line).ids or "nada", origin.id))

        (advance_line | origin).reconcile()
        residual = self.verify(advance_line, origin, "Conc.2")
        v["conc2_state"] = OK
        v["conc2_detail"] = "OK (%s, asiento %s, apuntes %s+%s, reconcile)" % (
            how, origin.move_id.name, advance_line.id, origin.id)
        outcome.log("✔ Conciliación 2 OK: apunte %s <-> %s (%s)"
                    % (advance_line.id, origin.id, how))
        if abs(residual) > EPSILON:
            outcome.issue("APLICACION_PARCIAL",
                          "Conc.2: aplicación PARCIAL: el apunte de anticipo %s quedó con residual "
                          "%s" % (advance_line.id, residual))
