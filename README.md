# WB · Aplicación masiva de anticipos a facturas de proveedor

Migración a Odoo 18 del script `script_conciliacion_pagos/odoo_pago_conciliacion.py`.
Misma lógica de negocio; se usa desde **Contabilidad › Proveedores › Aplicación masiva de anticipos**.

## Qué hace cada fila del layout

1. Crea y publica un pago de proveedor en el diario del layout (p. ej. *Anticipo Proveedores
   Nacionales*). Sus dos apuntes quedan en la cuenta de Proveedores del contacto (201.01.001) y en
   la cuenta de pagos pendientes del método (120.01.001).
2. **Conciliación 1**: el apunte de Proveedores contra la factura (`BILL`), con
   `js_assign_outstanding_line` (el botón «Añadir» del widget de la factura). Cascada:
   factura por BILL → apunte del respaldo `INICI` por BILL → factura por UUID/folio → respaldo por UUID.
3. **Conciliación 2**: el apunte de Anticipos contra el apunte abierto del *Asiento Contable origen*.
   Si el asiento existe pero está agotado, la fila falla (no cae al respaldo).
4. Verifica en `account.partial.reconcile` que cada par quedó conciliado entre sí.

## Flujo para Finanzas

| Paso | Botón | Quién | Escribe en contabilidad |
|---|---|---|---|
| 1 | Nueva corrida → adjuntar `.xlsx` → **Cargar layout** | Usuario | No |
| 2 | **Validar** (pre-flight, = `--dry-run`) | Usuario | No |
| 3 | Corregir filas bloqueadas (editar la fila → **Revalidar**) u **Omitir** | Usuario | No |
| 4 | **Probar con 1 fila** (= `--limit 1`) | Responsable | Sí (1 fila) |
| 5 | **Ejecutar** (segundo plano) · **Pausar** / **Reanudar** | Responsable | Sí |
| 6 | **Descargar resultado (Excel)**: hojas Resultado, Validación y Excepciones | Usuario | No |

* Hasta 80 filas la validación es inmediata; más filas se validan en segundo plano.
* La ejecución hace **commit por fila**: un corte del servidor solo revierte la fila en curso.
  Al volver a pulsar *Ejecutar* (o *Reanudar*), las filas completas no se repiten y las parciales
  retoman con **su mismo pago** (sin duplicados).
* *Detener al primer error* pausa la corrida en la primera fila Error/Parcial.
* El mismo archivo no se puede cargar dos veces (huella SHA-256) y una corrida con pagos no se
  puede cancelar ni borrar.

## Equivalencias con el script

| Script | Módulo |
|---|---|
| `--dry-run` / `reporte_preflight.csv` | Validar / hoja *Validación* |
| `reporte_pagos_conciliacion.csv` (checkpoint) | Estado por fila en base de datos / hoja *Resultado* |
| `reporte_excepciones.csv` | Pestaña *Incidencias* / hoja *Excepciones* (mismo catálogo) |
| `--limit 1` | Probar con 1 fila |
| `--usar-fecha-historica`, `--sin-reutilizar` | Opciones de la corrida |
| `ORIGEN_FALLBACK_*`, `ORIGEN_MOVE_NAME_EXCLUIDOS` | Ajustes › Contabilidad › Aplicación masiva |
| `CONEXION_ODOO` (usuario y contraseña en el código) | Ya no existe: corre con el usuario que pulsa el botón |

### Diferencias deliberadas (más estricto, nunca más permisivo)

* Si el método de pago no tiene *Cuenta de pagos pendientes*, la fila se **bloquea**: en Odoo 18 con
  Contabilidad ese pago no genera asiento. El respaldo del script a la cuenta del diario no funcionaba.
* Valida la fecha contable contra las **fechas de bloqueo**.
* Proveedor/diario por nombre parcial exige un **único** resultado.
* Nueva comprobación **suma por anticipo de origen vs. saldo** (antes se hacía a mano).
* La reutilización de "pago idéntico" ignora pagos que ya pertenecen a cualquier corrida.
* Columnas opcionales de control *Cuenta contable de pago* y *Cuenta contable de factura*: si vienen,
  deben coincidir con lo que Odoo deriva; si no, la fila se bloquea.
* *Forma de pago* vacía = **Transferencia electrónica de fondos (03)**. Acepta el nombre o la clave
  SAT; si no se reconoce, la fila se bloquea (el script la dejaba en blanco sin avisar).
* La columna *Diferencia de pago* se lee pero **no se usa**, igual que en el script (siempre queda
  abierta la diferencia).

## Permisos

* **Usuario**: carga, valida, corrige, omite y exporta.
* **Responsable**: además ejecuta, prueba, pausa y reanuda. Necesita permisos de Contabilidad
  (Facturación o superior) para crear pagos y conciliar.

## Técnico

* Motor: `services/engine.py` (port 1:1 del script, una función por función original).
* Proceso en segundo plano: cron `Aplicación masiva de anticipos: procesar corridas`, prioridad 10,
  trabaja bloques de `wb_account_payment_mass_apply.cron_time_budget` segundos (120 por defecto) y se
  re-encola; *advisory lock* de PostgreSQL por corrida para que nunca se procese dos veces a la vez.
* Reintenta una fila hasta 3 veces ante *deadlock* / *serialization failure*.
* Pruebas: `--test-tags /wb_account_payment_mass_apply`.
