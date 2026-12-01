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

En Ajustes > Disponible AICIA seleccionar la cuenta receptora real y confirmar
la fecha de arranque. No se asigna un año por defecto. Sin fecha el cálculo
permanece desactivado. La ficha del proyecto muestra un aviso «Pendiente de
activar» y oculta los importes y el detalle mientras falte la configuración.
También distingue las consultas anteriores al arranque de un saldo activo de
cero euros. La fecha de arranque se muestra en la ficha una vez configurada.

Contabilidad registra un saldo inicial por proyecto, neto de IVA y de aportaciones
ya realizadas, con fecha igual al arranque. Las facturas anteriores que sigan
pendientes afectan al disponible al cobrarse o pagarse después del arranque.
No volver a incluir estos cobros/pagos pendientes en la apertura.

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

Esta consulta funciona aunque aún no se haya confirmado la fecha de arranque.
El saldo disponible sigue requiriendo dicha fecha y sus saldos iniciales. El
reparto es informativo y no duplica apuntes analíticos ni modifica la factura.

## Consulta y convivencia

El botón «Ver movimientos del disponible» muestra base, aportación, IVA y
documentos de origen. El contexto `cash_to_date` permite consultar una fecha de
corte. Los importes se expresan en moneda de la compañía.

El módulo no necesita `aicia_account_cash_distribution`. Si está instalado,
sus asientos de redistribución sin banco no se suman como dinero adicional.
Este módulo no corrige ni reconfigura el motor contable anterior.

`aicia_project_cash_portal` integra los indicadores en el portal y aprobaciones.
No reserva gastos aprobados ni bloquea aprobaciones por saldo insuficiente.

## Pruebas

Ejecutar en una base de pruebas con contabilidad configurada:

```bash
odoo -d BASE_PRUEBAS -u aicia_project_cash_balance,aicia_project_cash_portal \
  --test-enable \
  --test-tags /aicia_project_cash_balance,/aicia_project_cash_portal \
  --stop-after-init --workers=0 --max-cron-threads=0
```
