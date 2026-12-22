# Carpeta de datos – aicia_account_importer

Esta carpeta contiene los ficheros Excel del sistema legado que se importan
mediante el módulo `aicia_account_importer`.

> **Nota:** Los archivos `.xlsx`, `.xls` y `.csv` están excluidos del repositorio
> (ver `.gitignore`). Cópialos manualmente antes de usarlos.

---

## Libro de datos – `DatosAAAA.xlsx`

Se sube **un único libro**: la exportación completa del legado. El importador lee:

| Hoja            | Obligatoria | Uso |
|-----------------|-------------|-----|
| `Apuntes`       | Sí          | Cabeceras de los asientos (ver abajo) |
| `Lineas_Apunte` | Sí          | Líneas de los asientos (ver abajo) |
| `Personal`      | No          | Códigos AICIA de empleado (`ID_Personal`, `Nombre`, `NIF`), con el mismo emparejamiento que el asistente de la hoja Personal |
| `Proyectos`     | No          | Crea las cuentas analíticas que falten (`ID_Proyecto`, `Nombre`); no cambia las que ya existen |
| `Plan_Contable` | No          | Nombre de cada proveedor o cliente (cuentas 400/401/410/430/431/436 de 9 dígitos), para buscarlo o crearlo |

`Apuntes` y `Lineas_Apunte` se buscan por nombre y, si no, por su cabecera. El
resto de hojas del libro no se leen.

- El legado numera los asientos desde 1 cada año: un asiento ya importado se
  reconoce por su número, su diario y su **año**.
- Al terminar, el log incluye el **cuadre por proyecto**: Debe − Haber de cada
  `ID_Proyecto` en el Excel y en Odoo (asientos importados, en borrador o
  confirmados), separado en resultados (grupos 6 y 7) y balance. Solo se listan
  los proyectos que no cuadran, con el motivo probable.

### Hoja `Apuntes`

Contiene las **cabeceras** de los asientos contables.

| Posición | Columna            | Tipo              | Ejemplo          | Notas                           |
|----------|--------------------|-------------------|------------------|---------------------------------|
| 0        | ID_Apunte          | Entero            | `12345`          | Clave de unión con Lineas       |
| 1        | Numero_Apunte      | Entero            | `100`            | Usado como `ref` en Odoo        |
| 2        | Fecha_Contable     | Entero YYYYMMDD   | `20250103`       | Se convierte a `date`           |
| 3        | Fecha_Introduccion | Entero YYYYMMDD   | `20250104`       | No se importa                   |
| 4        | Descripcion        | Texto             | `"Venta enero"`  | `narration` del asiento         |
| 5        | Numero_Documento   | Texto             | `"DOC-001"`      | Campo informativo                |
| 6        | Importe_Total      | Entero (céntimos; × 10.000 en 2025, se detecta) | `121000` | No es el total: solo se compara con la suma de las líneas y se anota en el log si difiere |
| 7        | Validado           | Booleano          | `True`           | Solo se importan los `True`     |
| 8        | Anulado            | Booleano          | `False`          | Se omiten los `True` si activo  |
| 9        | Clase_Apunte       | Texto             | `"R"`            | No se importa                   |

- Filas totales aprox.: **10.779**
- Solo se procesan las filas con `Validado=True` (y `Anulado=False` si el
  check `skip_anulados` está activado en el wizard).

---

### Hoja `Lineas_Apunte`

Contiene las **líneas** de cada asiento contable.

| Posición | Columna          | Tipo              | Ejemplo       | Notas                                       |
|----------|------------------|-------------------|---------------|---------------------------------------------|
| 0        | ID_Apunte        | Entero            | `12345`       | Clave de unión con Apuntes                  |
| 1        | ID_Linea         | Entero            | `1`           | No se importa                               |
| 2        | Cuenta_Contable  | Texto (9 dígitos) | `"610003495"` | 5 primeros + 0 = cuenta, 4 últimos = contacto |
| 3        | ID_Departamento  | Entero            | `0`           | No se importa                               |
| 4        | ID_Proyecto      | Entero            | `0`           | Cuenta analítica con ese código (0 = AICIA) |
| 5        | Descripcion      | Texto             | `"Cliente A"` | `name` de la línea del asiento              |
| 6        | Importe          | Entero (céntimos) | `21982`       | Se divide entre 100 → `219,82 €`            |
| 7        | Tipo_Contable    | Texto `D` o `H`   | `"D"`         | `D`=Debe (debit) / `H`=Haber (credit)       |

- Filas totales aprox.: **47.606**

---

## Cuenta y contacto de cada línea

Los códigos de cuenta tienen **9 dígitos** en el sistema legado y se dividen así:

| Dígitos              | Significado                               | Ejemplo `610003495`          |
|----------------------|-------------------------------------------|------------------------------|
| 5 primeros + un `0`  | Cuenta contable de Odoo                   | cuenta `610000`              |
| 4 últimos            | **Código AICIA** del contacto de la línea | contacto con el código `3495`|

- Proveedores (400, 401), acreedores (410) y clientes (430, 431, 436) usan una
  sola cuenta: `400000`, `410000` y `430000`. El socio sale del código AICIA o,
  si no hay, del nombre de la cuenta (hoja `Plan_Contable` o, si no está, la regla
  de recodificación). Si no hay un socio único con ese nombre, se crea con ese
  nombre y su código AICIA. Sin nombre ni socio elegido, el apunte no se importa.
- Las reglas de recodificación que llevan a una subcuenta por empleado
  (`460XXX`, `629XXX`, `640XXX`) se reducen a la cuenta principal: `460000`,
  `629000` y `640000`, con el empleado como socio. Esas subcuentas usaban solo
  las 3 últimas cifras del código de 4, así que juntaban a varias personas
  (`610000007` y `610002007` acababan en `640007`).
- **Análisis previo:** el botón **Analizar** lista las subcuentas que no existen
  en Odoo y los proveedores o clientes sin socio. Las subcuentas con nombre en
  las reglas de recodificación se crean solas; el resto pide el nombre al
  usuario (el tipo se propone). **Importar** no hace nada hasta que todas las
  subcuentas tienen nombre.
- **Subvenciones pendientes de imputar (grupo 135):** no van a `135000`, que en el
  PGC de Odoo son diferencias de conversión. Las líneas con `ID_Proyecto` distinto
  de 0 van a **132100** y el proyecto se registra en
  analítica. Las líneas del proyecto general de AICIA (`ID_Proyecto` 0, cuenta
  analítica propia) van a **137100** (Ingresos fiscales a distribuir). Decisión del
  contable.
- El código se define en el contacto, pestaña **Códigos AICIA**. Un contacto
  puede tener varios códigos. El código es **único por tipo de tercero**:
  el `495` de un empleado y el `495` de un proveedor son contactos distintos.
  Los ceros a la izquierda no cuentan (`0495` = `495`).
- El tipo se deduce del grupo de la cuenta (3 primeros dígitos):

  | Tipo      | Grupos de cuenta         |
  |-----------|--------------------------|
  | Personal  | 460, 465, 610, 611, 616, 618 |
  | Proveedor | 400, 401, 410            |
  | Cliente   | 430, 431, 436            |

  Se cambia en `PARTNER_TYPE_BY_ACCOUNT_GROUP` (`wizard/aicia_account_importer_wizard.py`).
  Las líneas de cualquier otro grupo (bancos 572, gastos, ingresos…) no llevan contacto.
- **Cuentas sin socio.** Por criterio contable algunas cuentas de los grupos de tercero
  no llevan contacto. Se definen en *Importación contable → Cuentas sin socio* (cuenta de
  9 dígitos o prefijo). Para esas líneas no se busca contacto ni se avisa. Por defecto hay
  11 reglas (pendientes de confirmar con el contable):
  - 7 cuentas generales con código 0, importadas con 6 dígitos: `430000000`, `401000000`,
    `400000000`, `436000000`, `616000000`, `610000000`, `465000000`.
  - 4 cuentas especiales que **no son un tercero**, importadas con los **9 dígitos** como
    cuenta de Odoo (se crean si no existen): `618000200`, `401000200`, `401000300`,
    `401000400`. Sin esta regla tomarían el contacto que casualmente tiene el código 200,
    300 o 400.
- Si no existe ningún contacto con ese código y tipo, la línea se importa sin
  contacto, el asiento queda en **borrador** y se lista en el log. No se crean contactos.
- El **Mapeo de cuentas** es opcional y está vacío por defecto: sirve para forzar
  que un código legado (exacto o por prefijo) vaya a otra cuenta de Odoo.

## Totales

El total de un asiento es **la suma de sus líneas**, calculada en céntimos
enteros (un céntimo de diferencia entre Debe y Haber ya es un descuadre).
`Importe_Total` de la cabecera no se usa como total: si no coincide con la suma
de las líneas, el asiento se importa igual (con la suma de sus líneas) y la
diferencia solo se anota en el apartado informativo "Total de cabecera distinto
de la suma de líneas" del log. El resumen muestra además el total Debe y Haber
importados.

## Uso del wizard

1. Ve a **Contabilidad → AICIA - Importación → Importar Apuntes Contables**.
2. Selecciona el diario contable destino.
3. Sube `Apuntes2025.xlsx` en el primer campo y `Lineas_Apunte2025.xlsx` en el segundo.
4. Elige si los asientos se crean en borrador o se confirman directamente.
5. Activa "Omitir asientos anulados" si lo deseas.
6. Pulsa **Importar**.

Antes de importar, carga los códigos AICIA (con su tipo) en los contactos.

El log HTML al final resume: asientos creados ✅, omitidos ⚠️, avisos (borrador) y errores ❌, con los totales Debe/Haber.

### Libros grandes: importación por lotes en segundo plano

Un libro con más de **300 asientos** (`IMPORT_INLINE_MAX_MOVES`) no cabe en una
petición web: Odoo corta el proceso al pasar `limit_time_cpu` (900 s en AICIA) y
deshace todo. Por eso, al pulsar **Importar**:

- El análisis, los proyectos, los códigos de personal, las subcuentas y los
  socios se hacen en la misma petición, como siempre.
- Los asientos los crea en segundo plano el cron **AICIA: importar apuntes
  contables por lotes**, de **100 en 100** (`IMPORT_BATCH_SIZE`), confirmando
  cada lote antes de seguir. El wizard muestra cuántos van; **Actualizar** lo
  refresca y se puede cerrar la ventana.
- Al terminar, quien lanzó la importación recibe un aviso con el resumen, y el
  wizard (si sigue abierto) muestra el log completo como antes.
- Si se corta por tiempo, la siguiente vuelta del cron sigue desde el último lote
  confirmado. Si falla por otro motivo, el wizard queda en **Fallida** con el
  error; lo importado se conserva y al volver a pulsar **Importar** los asientos
  ya existentes se omiten.
- Solo puede haber una importación en marcha a la vez.

Con 300 asientos o menos se importa todo en la misma petición, como antes.
