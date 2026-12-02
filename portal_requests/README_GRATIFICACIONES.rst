Gratificaciones PDI
==================

Contabilidad abre una solicitud aprobada de tipo «Gratificación», selecciona
el contacto beneficiario y pulsa «Pagar gratificación». El asistente pide el
diario bancario o de caja y la fecha. Muestra el bruto, el IRPF fijo del 15 %
y el neto antes de registrar el asiento. No crea una factura de proveedor.

Configuración
-------------

En Ajustes > Gratificaciones PDI seleccionar una cuenta 475 de pasivo corriente
que permita conciliación. En la instancia AICIA, la cuenta 475100 corresponde
a retenciones practicadas; la 475000 corresponde al IVA y no se debe confundir
con el código utilizado en la aplicación anterior.

Cada contacto PDI tiene una subcuenta 610 para el neto y una 611 para la parte
del gasto retenida. Si faltan, se crean con el ID del contacto como sufijo de
seis cifras y el nombre del beneficiario. Se reutilizan para sus siguientes
pagos dentro de la misma compañía. Si existe un código sin asignar, hay que
revisar y asignar las cuentas en la ficha del contacto; no se reutilizan por
coincidencia de nombre ni se comparten entre personas.

Ejemplo de 7.200 EUR
-------------------

* Debe 610 del PDI: 6.120 EUR.
* Debe 611 del PDI: 1.080 EUR.
* Haber banco: 6.120 EUR.
* Haber 475 de retenciones: 1.080 EUR.

Las dos líneas de gasto llevan el proyecto de la solicitud al 100 %. Banco y
retenciones no necesitan reparto analítico. No hay aportación adicional del
10 % a AICIA sobre este gasto.

Disponible e ingreso de las retenciones
--------------------------------------

Con ``aicia_project_cash_portal``, el disponible baja por los 7.200 EUR:
6.120 de salida bancaria y 1.080 de reserva de IRPF. El smart button muestra
la salida de caja y una fila «Reserva IRPF», con su importe separado. El
pendiente de pago incluye la retención todavía no ingresada.

Al registrar el ingreso a Hacienda, hay que conciliar las líneas de la cuenta
475 con las retenciones originales. La liquidación puede ser parcial o reunir
varias personas y proyectos. La salida bancaria queda atribuida siguiendo la
conciliación y la reserva se reduce en paralelo: no se descuenta otra vez del
disponible. Las consultas históricas respetan la fecha de conciliación. Las
aperturas netas de reservas tampoco sufren una segunda deducción al liquidar.

Este flujo registra la contabilidad. No ejecuta la transferencia bancaria,
no genera una remesa SEPA ni presenta o rellena automáticamente el modelo 111.

Seguridad y correcciones
-----------------------

Solo Contabilidad registra el pago. No se puede marcar pagada manualmente una
solicitud sin su asiento. Un bloqueo de fila y una restricción de unicidad
impiden dos pagos de la misma solicitud. La orden contabilizada no puede
eliminarse ni perder sus vínculos con el asiento y la reserva. No se permite modificar el proyecto,
beneficiario o importe de una solicitud ya contabilizada. Al volver el asiento
a borrador o revertirlo se actualizan el estado y los saldos. Para corregirlo
se revisa el asiento existente; el asistente no crea otro para la misma orden.

La contabilización comprueba los importes, el reparto aprobado y las cuentas
610/611/475. Las solicitudes antiguas marcadas manualmente como pagadas se
conservan. Si existe una factura del flujo anterior, se exige revisión antes
de cualquier nuevo pago para evitar duplicidades.

Validación
----------

En una base de pruebas con contabilidad configurada::

    odoo -d BASE_PRUEBAS \
      -u portal_requests,aicia_project_cash_balance,aicia_project_cash_portal \
      --test-enable \
      --test-tags /aicia_project_cash_balance,/aicia_project_cash_portal,/portal_requests:TestGratificationPayment,/portal_requests:TestGratificationPaymentWizard \
      --stop-after-init --workers=0 --http-port=0 --max-cron-threads=0
