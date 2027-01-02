# Disponible por proyecto

El disponible se calcula desde cobros y pagos registrados en Odoo, sin modificar
`account.analytic.account.balance` ni crear asientos contables adicionales.

- Disponible: apertura + bases cobradas - aportación AICIA - bases pagadas
  + transferencias recibidas - transferencias enviadas.
- Pendiente de cobro: base pendiente de facturas publicadas, neta de AICIA.
- Pendiente de pago: base pendiente de facturas recibidas publicadas.
- IVA: movimientos separados del proyecto receptor AICIA. No consume el
  disponible de los proyectos operativos.
- Pagos `in_process` y `paid`: cuentan al registrarlos, sin esperar al banco.
- Compensaciones y cierres sin caja no cambian el disponible.
- Abonos reembolsados invierten el efecto del ingreso/gasto correspondiente.

## Configuración

En Ajustes > Disponible AICIA seleccionar la cuenta receptora real.
Sin fecha de arranque ni saldo inicial, se parte de cero y se suman todos los
cobros y pagos registrados hasta la fecha de consulta. No hace falta crear una
apertura de cero euros ni configurar una fecha para empezar a calcular.

La fecha de arranque es opcional: limita los movimientos incluidos cuando se
quieren incorporar saldos iniciales. En ese caso Contabilidad registra una
apertura por proyecto, neta de IVA y de aportaciones ya realizadas, con fecha
igual al arranque. Los cobros y pagos anteriores quedan fuera del cálculo.
Las facturas anteriores que sigan pendientes afectan al disponible al cobrarse
o pagarse después del arranque; no volver a incluirlos en la apertura.
Mantener el corte mientras haya aperturas confirmadas evita sumar también el
histórico que ya está incluido en esos saldos iniciales.

La ficha muestra un aviso y oculta los importes si falta la cuenta receptora.
Las consultas anteriores a un arranque explícito también se distinguen de un
saldo activo de cero euros.

El menú Contabilidad > Aperturas y transferencias de disponible registra apuntes
de gestión, no asientos del libro mayor. Solo Contabilidad puede crearlos. Las
transferencias restan y suman simultáneamente, sin generar otro 10 %.

## Retención y anticipos

Por defecto se retiene el 10 % de la base de ingresos. Si una línea de factura
incluye explícitamente a la cuenta receptora en su reparto, ese reparto sustituye
la retención automática para esa línea. Por ejemplo, 95 % al proyecto y 5 % a
AICIA deja el 95 % de la base al proyecto; no se vuelve a descontar un 10 %.
Los ingresos de la propia receptora no se retienen a sí mismos.

Para un anticipo sin factura, indicar proyecto e importe de base sin IVA en el
pago. El resto corresponde al fondo de impuestos de AICIA. Al conciliarlo con
una factura se utiliza el documento origen, sin contar otra vez el anticipo.

Los pagos de nóminas pueden obtener el reparto del asiento salarial conciliado.
Las remesas contabilizadas directamente contra banco también se incluyen cuando
se puede seguir la conciliación hasta el documento con reparto analítico.
Un pago sin factura, proyecto ni origen trazable no se asigna por suposición.

## Reparto visible del cobro o pago

El pago registrado muestra automáticamente «Reparto automático de la base sin
IVA», con los nombres de las cuentas y sus porcentajes. Se calcula desde los
mismos documentos y reglas que el disponible, incluidos pagos parciales,
devoluciones y excepciones explícitas. El porcentaje de aportación procede de
«Retención AICIA (%)» del proyecto; la receptora procede de la configuración de
la compañía. Los pagos a proveedores no generan retención sobre ingresos.

El reparto y el saldo disponible funcionan sin fecha de arranque ni apertura.
El reparto es informativo y no duplica apuntes analíticos ni modifica la factura.

## Consulta y convivencia

El smart button «Saldo disponible» de la cabecera muestra el importe disponible
y abre los cobros y pagos del proyecto. Cada fila distingue el tipo, el pago,
la factura o asiento de origen, el diario y la base y aportación asignadas.
El IVA y los apuntes de apertura o transferencia también se pueden consultar.
Las filas se pueden abrir para ver su desglose y navegar a los documentos.
Los filtros permiten separar cobros, pagos, aperturas y transferencias. El contexto `cash_to_date` permite consultar una fecha de
corte. Los importes se expresan en moneda de la compañía.

El módulo no necesita `aicia_account_cash_distribution`. Si está instalado,
sus asientos de redistribución sin banco no se suman como dinero adicional.
Este módulo no corrige ni reconfigura el motor contable anterior.

`aicia_project_cash_portal` muestra en el portal y en las aprobaciones el saldo
analítico (`balance`), el mismo que suman los movimientos del proyecto, y no el
disponible. El disponible solo entiende facturas y pagos nativos de Odoo: con los
asientos importados de AiciaWIN da importes incorrectos. Por eso el portal tampoco
muestra los pendientes. Revisar esta decisión cuando AICIA facture en Odoo, porque
el saldo analítico suma el ingreso al facturar y no al cobrar.
No reserva gastos aprobados ni bloquea aprobaciones por saldo insuficiente.

## Pruebas

Ejecutar en una base de pruebas con contabilidad configurada:

```bash
odoo -d BASE_PRUEBAS -u aicia_project_cash_balance,aicia_project_cash_portal \
  --test-enable \
  --test-tags /aicia_project_cash_balance,/aicia_project_cash_portal \
  --stop-after-init --workers=0 --max-cron-threads=0
```

## Rendimiento

La consulta de un proyecto limita el cálculo a sus documentos y recorre las
conciliaciones que los conectan con cobros, pagos o traspasos de deuda. Incluye
también anticipos asignados directamente al proyecto y pagos sin asiento. No
se guarda un saldo en caché: los cambios contables se reflejan al consultar.
La cuenta central receptora AICIA conserva el cálculo global, porque recibe
aportaciones e IVA procedentes de todos los proyectos.
