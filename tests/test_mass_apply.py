import base64
import time

from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from .test_layout import make_xlsx

HEADERS = ["Fecha", "journal_id", "Diario", "Método de pago", "Proveedor", "Importe en moneda",
           "Moneda del pago", "Importe", "Memo", "BILL", "Asiento Contable origen"]


@tagged("post_install", "-at_install", "wb_mass_apply")
class TestMassApply(AccountTestInvoicingCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.user.groups_id = [
            Command.link(cls.env.ref("wb_account_payment_mass_apply.group_mass_apply_manager").id)]
        cls.company = cls.env.company
        cls.date = fields.Date.from_string("2026-01-15")

        # Cuenta de anticipos de tipo "por pagar", como 120.01.001 en producción:
        # por tipo es indistinguible de la cuenta de Proveedores.
        cls.advance_account = cls.env["account.account"].create({
            "code": "120.99.001",
            "name": "Anticipo a proveedores (test)",
            "account_type": "liability_payable",
            "reconcile": True,
        })
        cls.payable_account = cls.company_data["default_account_payable"]
        cls.journal = cls.company_data["default_journal_bank"]
        cls.method_line = cls.journal.outbound_payment_method_line_ids.filtered(
            lambda l: l.code == "manual")[:1]
        cls.method_line.payment_account_id = cls.advance_account
        cls.partner = cls.partner_a

        cls.bill = cls.env["account.move"].create({
            "move_type": "in_invoice",
            "partner_id": cls.partner.id,
            "invoice_date": cls.date,
            "date": cls.date,
            "invoice_line_ids": [Command.create({
                "name": "Servicio", "quantity": 1, "price_unit": 1000.0, "tax_ids": []})],
        })
        cls.bill.action_post()

        # Asiento de origen: el anticipo original (débito en la cuenta de anticipos).
        cls.origin = cls.env["account.move"].create({
            "move_type": "entry",
            "date": cls.date,
            "journal_id": cls.company_data["default_journal_misc"].id,
            "line_ids": [
                Command.create({"name": "Anticipo", "account_id": cls.advance_account.id,
                                "partner_id": cls.partner.id, "debit": 1000.0}),
                Command.create({"name": "Banco", "account_id": cls.journal.default_account_id.id,
                                "credit": 1000.0}),
            ],
        })
        cls.origin.action_post()
        cls.origin_line = cls.origin.line_ids.filtered(
            lambda l: l.account_id == cls.advance_account)

    # ------------------------------------------------------------------ #

    def _row(self, amount, memo, bill=None, origin=None):
        return ["2026-01-15", self.journal.id, self.journal.name, None, self.partner.name,
                amount, self.company.currency_id.name, amount, memo,
                bill or self.bill.name, origin or self.origin.name]

    def _batch(self, rows, **options):
        batch = self.env["wb.payment.batch"].create(dict({
            "file": base64.b64encode(make_xlsx(HEADERS, rows)),
            "file_name": "layout.xlsx",
        }, **options))
        batch.action_load()
        return batch

    def _run(self, batch):
        batch._process(time.monotonic() + 120, commit=False)

    def _payments(self):
        return self.env["account.payment"].search([("partner_id", "=", self.partner.id)])

    # ------------------------------------------------------------------ #

    def test_full_flow_two_rows(self):
        batch = self._batch([self._row(400.0, "m1"), self._row(300.0, "m2")])
        self.assertEqual(batch.state, "loaded")
        self.assertEqual(len(batch.line_ids), 2)

        batch.action_validate()  # <= 80 filas: síncrono
        self.assertEqual(batch.state, "validated")
        self.assertEqual(set(batch.line_ids.mapped("state")), {"ready"})
        self.assertEqual(batch.line_ids.mapped("invoice_id"), self.bill)
        self.assertEqual(batch.line_ids.mapped("origin_line_id"), self.origin_line)
        self.assertEqual(self._payments(), self.env["account.payment"],
                         "la validación no debe escribir nada en contabilidad")

        batch.action_start()
        self.assertEqual(batch.state, "running")
        self._run(batch)
        self.assertEqual(batch.state, "done")
        self.assertEqual(set(batch.line_ids.mapped("state")), {"done"})

        payments = batch.line_ids.payment_id
        self.assertEqual(len(payments), 2)
        self.assertTrue(all(p.state in ("in_process", "paid") for p in payments))
        self.assertAlmostEqual(self.bill.amount_residual, 300.0)
        self.assertEqual(self.bill.payment_state, "partial")
        self.assertAlmostEqual(abs(self.origin_line.amount_residual), 300.0)
        for line in batch.line_ids:
            self.assertEqual((line.conc1_state, line.conc2_state), ("ok", "ok"))
            self.assertTrue(line.payment_payable_line_id.reconciled)
            self.assertTrue(line.payment_advance_line_id.reconciled)
            self.assertEqual(line.payment_payable_line_id.account_id, self.payable_account)
            self.assertEqual(line.payment_advance_line_id.account_id, self.advance_account)

        # Volver a ejecutar no repite filas completas ni crea pagos.
        with self.assertRaises(UserError):
            batch.action_start()
        self.assertEqual(len(self._payments()), 2)

    def test_resume_partial_line_reuses_payment(self):
        """Una fila PARCIAL retoma con su pago: corregir y reintentar no duplica el pago."""
        batch = self._batch([self._row(400.0, "m1", origin="NO-EXISTE/0001")])
        batch.action_validate()
        line = batch.line_ids
        self.assertEqual(line.state, "blocked")
        self.assertIn("ORIGEN_NO_LOCALIZADO", line.issue_codes)

        # Forzamos su ejecución (como haría el script, que no exige pre-flight):
        line.with_context(wb_mass_apply_internal=True).state = "ready"
        batch.action_start()
        self._run(batch)
        self.assertEqual(line.state, "partial")
        self.assertEqual((line.conc1_state, line.conc2_state), ("ok", "failed"))
        payment = line.payment_id
        self.assertTrue(payment)

        # Finanzas corrige el dato en la fila, revalida y vuelve a ejecutar.
        line.origin_entry = self.origin.name
        self.assertEqual(line.state, "pending")
        batch.action_validate()
        self.assertEqual(line.state, "ready")
        batch.action_start()
        self._run(batch)
        self.assertEqual(line.state, "done")
        self.assertEqual(line.payment_id, payment)
        self.assertEqual(len(self._payments()), 1)
        self.assertAlmostEqual(self.bill.amount_residual, 600.0)

    def test_missing_bill_is_blocked_and_not_executed(self):
        batch = self._batch([self._row(100.0, "m1", bill="BILL/NO/EXISTE"),
                             self._row(100.0, "m2")])
        batch.action_validate()
        bad, good = batch.line_ids.sorted("row_number")
        self.assertEqual(bad.state, "blocked")
        self.assertIn("FACTURA_NO_EXISTE", bad.issue_codes)
        self.assertEqual(good.state, "ready")
        batch.action_start()
        self._run(batch)
        self.assertEqual(bad.state, "blocked")
        self.assertFalse(bad.payment_id)
        self.assertEqual(good.state, "done")

    def test_group_limits_warn_over_application(self):
        batch = self._batch([self._row(700.0, "m1"), self._row(700.0, "m2")])
        batch.action_validate()
        for line in batch.line_ids:
            self.assertEqual(line.state, "warning")
            self.assertIn("SOBRE_APLICACION_FACTURA", line.issue_codes)
            self.assertIn("SOBRE_APLICACION_ORIGEN", line.issue_codes)

    def test_group_limits_ignore_blocked_rows(self):
        """Una fila bloqueada no consume saldo: no debe provocar un aviso en las demás."""
        batch = self._batch([self._row(700.0, "m1"),
                             self._row(700.0, "m2", bill="BILL/NO/EXISTE")])
        batch.action_validate()
        good, bad = batch.line_ids.sorted("row_number")
        self.assertEqual(bad.state, "blocked")
        self.assertEqual(good.state, "ready")
        self.assertFalse(good.issue_codes)

    def test_cron_path_processes_validation_and_execution(self):
        rows = [self._row(10.0, "c%s" % i) for i in range(85)]  # > 80: validación en cron
        batch = self._batch(rows)
        batch.action_validate()
        self.assertEqual(batch.state, "validating")
        self.env["wb.payment.batch"]._cron_process_batches()
        self.assertEqual(batch.state, "validated")
        self.assertEqual(batch.count_ready, 85)
        batch.action_start()
        while batch.state == "running":
            self.env["wb.payment.batch"]._cron_process_batches()
        self.assertEqual(batch.state, "done")
        self.assertEqual(batch.count_done, 85)
        self.assertAlmostEqual(self.bill.amount_residual, 150.0)

    def test_stop_on_error_pauses_batch(self):
        batch = self._batch([self._row(100.0, "m1", origin="NO-EXISTE/0001"),
                             self._row(100.0, "m2")], stop_on_error=True)
        batch.action_validate()
        first, second = batch.line_ids.sorted("row_number")
        first.with_context(wb_mass_apply_internal=True).state = "ready"
        batch.action_start()
        self._run(batch)
        self.assertEqual(batch.state, "paused")
        self.assertEqual(first.state, "partial")
        self.assertEqual(second.state, "ready", "la segunda fila no debe ejecutarse")

        batch.action_resume()
        self._run(batch)
        self.assertEqual(second.state, "done")
        self.assertEqual(batch.state, "done")

    def test_method_without_outstanding_account_blocks(self):
        self.method_line.payment_account_id = False
        batch = self._batch([self._row(100.0, "m1")])
        batch.action_validate()
        self.assertEqual(batch.line_ids.state, "blocked")
        self.assertIn("CONFIG_CUENTAS", batch.line_ids.issue_codes)

    def test_same_file_cannot_be_loaded_twice(self):
        content = base64.b64encode(make_xlsx(HEADERS, [self._row(100.0, "m1")]))
        Batch = self.env["wb.payment.batch"]
        Batch.create({"file": content, "file_name": "a.xlsx"}).action_load()
        with self.assertRaises(UserError):
            Batch.create({"file": content, "file_name": "a.xlsx"}).action_load()

    def test_duplicate_rows_flagged(self):
        batch = self._batch([self._row(100.0, "igual"), self._row(100.0, "igual")])
        self.assertTrue(all(batch.line_ids.mapped("duplicate_key")))
        batch.action_validate()
        self.assertTrue(all("CLAVE_DUPLICADA" in l.issue_codes for l in batch.line_ids))
        batch.action_start()
        self._run(batch)
        self.assertEqual(len(batch.line_ids.payment_id), 2, "filas duplicadas = dos pagos reales")

    def test_cancel_forbidden_with_payments(self):
        batch = self._batch([self._row(100.0, "m1")])
        batch.action_validate()
        batch.action_start()
        self._run(batch)
        with self.assertRaises(UserError):
            batch.action_cancel()
        with self.assertRaises(UserError):
            batch.unlink()

    def test_export_xlsx(self):
        batch = self._batch([self._row(100.0, "m1", bill="BILL/NO/EXISTE")])
        batch.action_validate()
        content = batch._build_report_xlsx()
        self.assertTrue(content.startswith(b"PK"))
