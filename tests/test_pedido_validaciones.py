# tests/test_pedido_validaciones.py — Validaciones de registrar_pedido contra la BD
#
# Correr con:  python -m pytest tests/test_pedido_validaciones.py -v
#
# Caso real (folio 68796, 2026-12-05): el cliente confirmó 10 Alitas A la Diabla ($125)
# + 20 Alitas Parmesano ($225) + 3 Refrescos ($90) = $440, pero el modelo mandó el producto
# de 8 piezas ($110) con desglose "10 Piezas" y se guardó $425.
#
# Usa la MariaDB del .env y se salta si no hay conexión. Ningún pedido se guarda: el
# COMMIT se reemplaza por ROLLBACK.

import os
import sys
import asyncio

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from agent import tools  # noqa: E402
from agent.tools import _piezas_de_producto, _piezas_de_desglose  # noqa: E402


def correr(coro):
    return asyncio.run(coro)


# ── Sin BD ────────────────────────────────────────────────────────

def test_piezas_de_producto():
    assert _piezas_de_producto("8 Piezas") == 8
    assert _piezas_de_producto("20 Boneless") == 20
    assert _piezas_de_producto("...") is None
    assert _piezas_de_producto(None) is None


def test_piezas_de_desglose():
    assert _piezas_de_desglose([{"piezas": "10 Piezas"}, {"piezas": "10 Piezas"}], 20) == 20
    assert _piezas_de_desglose([{"piezas": "Mitad"}, {"piezas": "Mitad"}], 15) == 15
    assert _piezas_de_desglose([{"piezas": "Todas"}], 8) == 8
    assert _piezas_de_desglose([{"piezas": "algo raro"}], 10) is None


# ── Con BD ────────────────────────────────────────────────────────

def _producto(detail: str, name: str = "Alitas") -> dict | None:
    async def buscar():
        conn = await tools.aiomysql.connect(**tools._db_config())
        async with conn.cursor(tools.aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT id, price FROM products WHERE active = 1 AND type = 2 "
                "AND promotion_type = 2 AND name = %s AND detail = %s ORDER BY id LIMIT 1",
                (name, detail))
            fila = await cur.fetchone()
        conn.close()
        return fila
    try:
        return correr(buscar())
    except Exception:
        return None


ALITAS_8, ALITAS_10, ALITAS_20 = _producto("8 Piezas"), _producto("10 Piezas"), _producto("20 Piezas")

requiere_bd = pytest.mark.skipif(
    not (ALITAS_8 and ALITAS_10 and ALITAS_20),
    reason="Sin conexión a MariaDB o sin Alitas de 8/10/20 piezas activas",
)


@pytest.fixture
def sin_guardar(monkeypatch):
    """Horario abierto y COMMIT -> ROLLBACK; captura las líneas insertadas."""
    async def abierto():
        return {"esta_abierto": True, "horario": "13:00–24:00"}
    monkeypatch.setattr(tools, "obtener_horario", abierto)

    capturado = {}
    conectar_original = tools.aiomysql.connect

    async def conectar(**kw):
        conn = await conectar_original(**kw)

        async def commit_y_deshacer():
            async with conn.cursor(tools.aiomysql.DictCursor) as cur:
                await cur.execute("SELECT ventaId, montoTotal FROM ventas ORDER BY ventaId DESC LIMIT 1")
                venta = await cur.fetchone()
                await cur.execute(
                    "SELECT IdProducto, cantidad, montoVenta FROM ventasproductos "
                    "WHERE IdVenta = %s", (venta["ventaId"],))
                capturado["venta"], capturado["lineas"] = venta, await cur.fetchall()
            await conn.rollback()

        conn.commit = commit_y_deshacer
        return conn

    monkeypatch.setattr(tools.aiomysql, "connect", conectar)
    return capturado


def _registrar(items, **extra):
    base = dict(
        items=items, tipo_entrega="recoger", cantidad_recibida=1000, metodo_pago="efectivo",
        telefono="0000000000",
    )
    base.update(extra)
    return correr(tools.registrar_pedido(**base))


def _alitas(producto, *desglose):
    return {"producto_id": producto["id"], "cantidad": 1,
            "desglose": [{"piezas": p, "sabor": s} for p, s in desglose]}


@requiere_bd
def test_caso_68796_producto_de_8_piezas_con_desglose_de_10_se_rechaza(sin_guardar):
    r = _registrar([_alitas(ALITAS_8, ("10 Piezas", "A la Diabla"))])
    assert not r["ok"]
    assert "8 piezas" in r["error"] and "suma 10 piezas" in r["error"]
    assert f"producto {ALITAS_10['id']}" in r["error"]  # sugiere el de 10 piezas
    assert "venta" not in sin_guardar


@requiere_bd
def test_total_confirmado_distinto_no_registra(sin_guardar):
    # Producto y desglose coherentes, pero el cliente aceptó otro total
    precio = float(ALITAS_10["price"])
    r = _registrar([_alitas(ALITAS_10, ("10 Piezas", "A la Diabla"))], total_confirmado=precio + 15)
    assert not r["ok"] and "NO se registró" in r["error"]
    assert f"${precio:g}" in r["error"]
    assert "venta" not in sin_guardar


@requiere_bd
def test_pedido_correcto_devuelve_el_detalle_guardado(sin_guardar):
    p10, p20 = float(ALITAS_10["price"]), float(ALITAS_20["price"])
    r = _registrar(
        [_alitas(ALITAS_10, ("10 Piezas", "A la Diabla")),
         _alitas(ALITAS_20, ("10 Piezas", "Infierno"), ("10 Piezas", "TNT"))],
        total_confirmado=p10 + p20,
    )
    assert r["ok"], r
    assert r["total"] == p10 + p20
    assert r["detalle"] == [
        {"producto": "Alitas (10 Piezas)", "cantidad": 1, "sabores": "10 Piezas A la Diabla", "subtotal": p10},
        {"producto": "Alitas (20 Piezas)", "cantidad": 1,
         "sabores": "10 Piezas Infierno + 10 Piezas TNT", "subtotal": p20},
    ]
    assert sorted(l["IdProducto"] for l in sin_guardar["lineas"]) == sorted([ALITAS_10["id"], ALITAS_20["id"]])
    assert float(sin_guardar["venta"]["montoTotal"]) == p10 + p20


@requiere_bd
def test_mitad_y_mitad_y_cantidad_mayor_a_uno_pasan(sin_guardar):
    r = _registrar([_alitas(ALITAS_10, ("Mitad", "Habanero"), ("Mitad", "Parmesano"))])
    assert r["ok"], r
    # 2 órdenes de 10: desglose de toda la línea (20) o de una sola orden (10)
    for desglose in ([("10 Piezas", "TNT"), ("10 Piezas", "Infierno")], [("10 Piezas", "TNT")]):
        item = _alitas(ALITAS_10, *desglose)
        item["cantidad"] = 2
        r = _registrar([item])
        assert r["ok"], r


# ── Pedido grande (límite configs['max_order_items_agent'], 50 por defecto) ──

def test_limite_pedido_desde_config(monkeypatch):
    async def config(valor):
        async def leer(clave):
            assert clave == "max_order_items_agent"
            return valor
        return leer
    for valor, esperado in ((["60"], 60), ([], 50), (["abc"], 50), (["0"], 50)):
        monkeypatch.setattr(tools, "obtener_catalogo_config", correr(config(valor)))
        assert correr(tools.obtener_limite_pedido()) == esperado


@pytest.fixture
def limite_50(monkeypatch):
    async def cincuenta():
        return 50
    monkeypatch.setattr(tools, "obtener_limite_pedido", cincuenta)


def _otro_producto() -> dict:
    async def buscar():
        conn = await tools.aiomysql.connect(**tools._db_config())
        async with conn.cursor(tools.aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT id, price FROM products WHERE active = 1 AND type <> 2 "
                "AND promotion_type = 2 ORDER BY id LIMIT 1")
            fila = await cur.fetchone()
        conn.close()
        return fila
    return correr(buscar())


@requiere_bd
def test_pedido_de_mas_de_50_piezas_no_se_registra(sin_guardar, limite_50):
    # 3 órdenes de 20 alitas = 60 piezas
    item = _alitas(ALITAS_20, ("10 Piezas", "TNT"), ("10 Piezas", "Infierno"))
    item["cantidad"] = 3
    r = _registrar([item])
    assert not r["ok"] and r["pedido_grande"]
    assert "suma 60 productos" in r["error"] and "máximo por WhatsApp es 50" in r["error"]
    assert "venta" not in sin_guardar


@requiere_bd
def test_suma_mezclada_de_productos_cuenta_para_el_limite(sin_guardar, limite_50):
    # 2 x 20 alitas (40 piezas) + 11 unidades de otro producto = 51
    otro = _otro_producto()
    item = _alitas(ALITAS_20, ("10 Piezas", "TNT"), ("10 Piezas", "Infierno"))
    item["cantidad"] = 2
    r = _registrar([item, {"producto_id": otro["id"], "cantidad": 11}])
    assert not r["ok"] and r["pedido_grande"] and "suma 51 productos" in r["error"]


@requiere_bd
def test_pedido_de_exactamente_50_si_se_registra(sin_guardar, limite_50):
    # 2 x 20 alitas (40) + 10 unidades de otro producto = 50
    otro = _otro_producto()
    item = _alitas(ALITAS_20, ("10 Piezas", "TNT"), ("10 Piezas", "Infierno"))
    item["cantidad"] = 2
    r = _registrar([item, {"producto_id": otro["id"], "cantidad": 10}])
    assert r["ok"], r
