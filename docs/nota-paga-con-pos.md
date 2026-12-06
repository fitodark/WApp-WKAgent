# Nota del POS: "paga con" (cantidad_recibida)

**Fecha:** 2026-12-05 · **Contraparte:** `wingskingslvl/docs/plan-paga-con.md`

**No requiere cambios en el agente.** Esta nota documenta un contrato del que ahora depende el POS.

El POS (rama `wingskings-2.5`) ya muestra el monto con el que el cliente dijo que paga: en la
bandeja, en el ticket que se lleva el repartidor (`PAGA CON` / `CAMBIO`) y llenando "Recibido"
en el modal Cobrar. Lo lee de lo que `crear_pedido` (`agent/tools.py`) ya escribe:

| Columna | Efectivo | Transferencia |
|---|---|---|
| `ventas.payment_type` | `1` | `2` |
| `ventas.cantidadRecibida` | monto con el que paga el cliente (= total si paga exacto) | = total |

**Mantener:**

- Seguir guardando `cantidad_recibida` en `ventas.cantidadRecibida` al insertar, siempre como número
  (`500`, no "billete de 500").
- En efectivo, nunca guardar `0` ni un monto menor al total; el POS no muestra montos ≤ 0.
- El monto se calcula sin el envío express, igual que hoy.

Si algún día se cambia dónde se guarda este dato (por ejemplo, una columna propia), avisar al POS
antes: `Venta::paga_con` lo lee de `cantidadRecibida`.
