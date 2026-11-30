"""Catálogo de incidencias (equivalente a CATALOGO_EXCEPCIONES del script).

En el script la categoría se deducía buscando fragmentos de texto en el mensaje.
Aquí cada error se lanza ya con su código, así que la clasificación no depende
de la redacción del mensaje.

Severidades:
    block   (BLOQUEA)  la fila no quedó aplicada: hay que resolverla y relanzar.
    review  (REVISAR)  se procesó o se puede procesar, pero algo no cuadra.
    notice  (AVISO)    informativo, no impide nada.
"""

BLOCK, REVIEW, NOTICE = "block", "review", "notice"

SEVERITY_SELECTION = [
    (BLOCK, "BLOQUEA"),
    (REVIEW, "REVISAR"),
    (NOTICE, "AVISO"),
]
SEVERITY_ORDER = {BLOCK: 0, REVIEW: 1, NOTICE: 2}

# código: (severidad, título corto, acción sugerida)
CATALOG = {
    "FACTURA_EN_SALDOS_INICIALES": (
        REVIEW, "Factura en saldos iniciales",
        "El BILL no se migró como factura: el pago se aplica al apunte equivalente del "
        "asiento de saldos iniciales (INICI), en la cuenta de Proveedores. Queda conciliado "
        "contablemente, pero no hay documento donde se vea aplicado."),
    "FACTURA_NO_EXISTE": (
        BLOCK, "Factura no existe",
        "La factura del layout no existe en Odoo. Cargarla y publicarla, o corregir "
        "BILL/UUID/folio en la fila, y revalidar."),
    "FACTURA_DISTINTA_AL_BILL": (
        REVIEW, "Factura distinta al BILL",
        "El pago se aplica a una factura localizada por folio/UUID, NO por el BILL del "
        "layout. Verificar que sea la factura correcta."),
    "FACTURA_SIN_SALDO": (
        BLOCK, "Factura sin saldo",
        "La factura existe pero no tiene apunte abierto en la cuenta de Proveedores: "
        "comprobar si ya está pagada o si usa otra cuenta."),
    "DESTINO_AMBIGUO": (
        BLOCK, "Factura ambigua en saldos iniciales",
        "Varios apuntes del asiento de saldos iniciales coinciden con la factura y ni el "
        "importe ni el proveedor los desempatan. Precisar el BILL o conciliar a mano."),
    "SOBRE_APLICACION_FACTURA": (
        REVIEW, "Sobre-aplicación de factura",
        "La suma de las filas del layout para esta factura supera su saldo: revisar el "
        "reparto antes de aplicar."),
    "SOBRE_APLICACION_ORIGEN": (
        REVIEW, "Sobre-aplicación de anticipo",
        "La suma de las filas del layout que consumen este asiento de origen supera el "
        "saldo abierto del anticipo: las últimas filas fallarán por ORIGEN_AGOTADO."),
    "ORIGEN_AGOTADO": (
        BLOCK, "Anticipo agotado",
        "El asiento de origen existe pero su anticipo ya se consumió por completo. "
        "Revisar a mano: puede estar duplicado en el layout."),
    "ORIGEN_NO_LOCALIZADO": (
        BLOCK, "Asiento origen no localizado",
        "El 'Asiento Contable origen' no existe como asiento ni aparece como etiqueta en el "
        "asiento de respaldo. Corregir el dato en la fila."),
    "ORIGEN_AMBIGUO": (
        BLOCK, "Asiento origen ambiguo",
        "Varios anticipos abiertos coinciden con el origen y ni el importe ni el proveedor "
        "los desempatan. Indicar el asiento exacto o conciliar a mano."),
    "YA_CONCILIADO_CON_OTRO": (
        BLOCK, "Ya conciliado con otro documento",
        "El apunte del pago ya está aplicado a otro documento. Revisar en Odoo y "
        "desconciliar antes de reintentar."),
    "APLICACION_PARCIAL": (
        REVIEW, "Aplicación parcial",
        "La conciliación dejó residual (suele ser redondeo de centavos). Confirmar si hace "
        "falta un ajuste."),
    "APUNTES_DEL_PAGO": (
        BLOCK, "Apuntes del pago no cuadran",
        "El asiento del pago no cuadra con las cuentas configuradas. Revisar el método de "
        "pago del diario y la cuenta de Proveedores del contacto."),
    "CONFIG_CUENTAS": (
        BLOCK, "Configuración de cuentas",
        "Las cuentas de Proveedores/Anticipos no son válidas para esta operación. Corregir "
        "la configuración del diario, del método de pago o del contacto."),
    "FECHA_BLOQUEADA": (
        BLOCK, "Fecha en periodo bloqueado",
        "La fecha contable cae en un periodo cerrado (fecha de bloqueo). Cambiar la fecha "
        "de la fila o pedir a Contabilidad que abra el periodo."),
    "PAGO_SIN_ASIENTO": (
        BLOCK, "Pago sin asiento",
        "El pago se creó pero no generó asiento. Revisar el pago en Odoo."),
    "PAGO_SIN_PUBLICAR": (
        BLOCK, "Pago sin publicar",
        "El pago quedó sin publicar o está cancelado. Revisarlo en Odoo y publicarlo o "
        "eliminarlo."),
    "PAGO_REUTILIZADO": (
        NOTICE, "Pago existente reutilizado",
        "Se encontró un pago idéntico creado fuera de esta corrida y se reutilizó en vez "
        "de crear otro. Confirmar que corresponde a esta fila."),
    "CLAVE_DUPLICADA": (
        NOTICE, "Fila duplicada en el layout",
        "Otra fila del layout es idéntica (proveedor+diario+fecha+importe+memo): no se "
        "reutilizan pagos por heurística. Confirmar que son dos aplicaciones reales."),
    "DATOS_DEL_LAYOUT": (
        BLOCK, "Dato inválido en la fila",
        "Falta o es inválido un dato de la fila (proveedor, diario, método, moneda, fecha "
        "o importe). Corregir la fila y revalidar."),
    "ERROR_ODOO": (
        BLOCK, "Odoo rechazó la operación",
        "Odoo no permitió la operación (permisos, periodo, configuración). Leer el mensaje "
        "y corregir la causa; luego reintentar."),
    "ERROR_TECNICO": (
        BLOCK, "Error técnico",
        "Error inesperado. Reintentar la fila; si se repite, enviar el detalle técnico a TI."),
    "OTRO": (
        REVIEW, "Otro",
        "Incidencia no catalogada: revisar el detalle técnico."),
}

CODE_SELECTION = [(code, "%s - %s" % (code, data[1])) for code, data in CATALOG.items()]


def describe(code):
    """Devuelve (severidad, título, acción sugerida) del código."""
    return CATALOG.get(code) or CATALOG["OTRO"]


class ApplyError(Exception):
    """Error de negocio con su código de catálogo."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code if code in CATALOG else "OTRO"
        self.message = message

    def __str__(self):
        return self.message
