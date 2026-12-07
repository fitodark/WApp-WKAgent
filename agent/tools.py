# agent/tools.py — Herramientas del agente Wings Kings
# Generado por AgentKit

import os
import re
import json
import yaml
import difflib
import secrets
import logging
import unicodedata
import aiomysql
import httpx
from datetime import datetime, timezone, timedelta

logger = logging.getLogger("agentkit")

# Zona horaria del negocio (Huajuapan de León, Oaxaca). Oaxaca ya no observa
# horario de verano, así que un offset fijo UTC-6 es correcto; usamos ZoneInfo
# si está disponible (Linux/prod) y caemos al offset fijo si no (Windows sin tzdata).
try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("America/Mexico_City")
except Exception:
    _TZ = timezone(timedelta(hours=-6))


def _ahora_local() -> datetime:
    """Hora actual en la zona horaria del negocio (México)."""
    return datetime.now(_TZ)


def _db_config() -> dict:
    """Lee la configuración de MariaDB desde variables de entorno."""
    return {
        "host": os.getenv("CLIENTS_DB_HOST", "localhost"),
        "port": int(os.getenv("CLIENTS_DB_PORT", 3307)),
        "user": os.getenv("CLIENTS_DB_USER", "root"),
        "password": os.getenv("CLIENTS_DB_PASSWORD", ""),
        "db": os.getenv("CLIENTS_DB_NAME", "wings_kings_prod_120526_1"),
    }


async def _numeros_propios() -> set[str]:
    """
    Últimos 10 dígitos de los números PROPIOS del negocio (no son clientes).
    Evita que, si la resolución del @lid falla y OpenWA devuelve el número del
    establecimiento, una venta se cuelgue del cliente "Establecimiento".
    """
    propios = set()
    for v in await obtener_catalogo_config("local_phone_number"):
        d = "".join(filter(str.isdigit, v or ""))
        if len(d) >= 10:
            propios.add(d[-10:])
    return propios


async def buscar_cliente_por_telefono(telefono: str) -> dict | None:
    """
    Busca un cliente en la base de datos de Wings Kings por número de teléfono.

    Args:
        telefono: Número de teléfono del cliente (puede incluir código de país)

    Returns:
        Dict con datos del cliente si existe y está activo, None si no se encuentra
    """
    # Normalizar: quedarse solo con los últimos 10 dígitos para comparar
    digitos = "".join(filter(str.isdigit, telefono))
    sufijo = digitos[-10:] if len(digitos) >= 10 else digitos

    # Un número propio del negocio NUNCA es un cliente (no casar con "Establecimiento")
    if not sufijo or sufijo in await _numeros_propios():
        return None

    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT id, name, address, colonia, reference, phone, active "
                "FROM clients "
                "WHERE phone LIKE %s AND active = 1 "
                "LIMIT 1",
                (f"%{sufijo}",),
            )
            row = await cur.fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"Error al consultar cliente en MariaDB: {e}")
        return None


_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
          "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


async def obtener_ultimo_pedido_agente(client_id: int) -> dict | None:
    """
    Último pedido que este cliente hizo por WhatsApp (venta_agente=1).

    Solo se usa para que el agente pueda MENCIONARLO (folio, fecha, monto) cuando el
    cliente vuelve a escribir en otra conversación — NUNCA para dar su estatus: el
    agente no sabe si ya se entregó o se canceló (eso lo ve la sucursal).

    Returns:
        {"folio", "fecha_texto", "monto"} o None si no tiene pedidos / hay error.
    """
    if not client_id:
        return None
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT ventaId, montoTotal, created_at FROM ventas "
                "WHERE client_id = %s AND venta_agente = 1 "
                "ORDER BY ventaId DESC LIMIT 1",
                (client_id,),
            )
            row = await cur.fetchone()
        conn.close()
    except Exception as e:
        logger.error(f"Error al consultar último pedido del cliente {client_id}: {e}")
        return None
    if not row:
        return None
    creado = row["created_at"]
    fecha_texto = (
        f"{_DIAS[creado.weekday()].lower()} {creado.day} de {_MESES[creado.month - 1]}"
        if creado else "fecha no disponible"
    )
    return {
        "folio": int(row["ventaId"]),
        "fecha_texto": fecha_texto,
        "monto": float(row["montoTotal"] or 0),
    }


async def guardar_ubicacion_cliente(telefono: str, lat: float, lng: float) -> bool:
    """
    Guarda la última ubicación (lat/lng) que el cliente compartió por WhatsApp, si ya
    está registrado. WhatsApp SOLO entrega coordenadas de un pin — nunca un texto de
    dirección, ni siquiera cuando el remitente comparte un lugar guardado con nombre
    (confirmado con una prueba real el 2026-08-16) — así que esto es un dato
    complementario para ubicar al repartidor, NUNCA sustituye la dirección escrita que
    el cliente debe dar (ver 'Cómo tomar un pedido' en el prompt).

    Returns:
        True si se guardó (el cliente ya estaba registrado), False si no se encontró.
    """
    cliente = await buscar_cliente_por_telefono(telefono)
    if not cliente:
        return False
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE clients SET location_lat = %s, location_lng = %s, updated_at = %s WHERE id = %s",
                (lat, lng, datetime.now(), cliente["id"]),
            )
            await conn.commit()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Error al guardar ubicación del cliente {telefono}: {e}")
        return False


async def cliente_registrado(telefono: str) -> bool:
    """Retorna True si el número de teléfono pertenece a un cliente registrado y activo."""
    cliente = await buscar_cliente_por_telefono(telefono)
    return cliente is not None


_TIPO_ETIQUETA = {
    1: "🍺 Bebidas",
    2: "🍗 Alitas y Boneless",
    3: "🍔 Cocina General",
}

_DETALLE_VACIO = {".", "..", "...", "...."}


async def obtener_menu_desde_db() -> str:
    """
    Obtiene el menú activo (active=1, type in 1,2,3) y lo formatea para el system prompt.

    Marca cada producto según promotion_type (clasificación de canal del POS,
    catálogo configs 'products_promotion_type', mantenido desde el POS Laravel):
      - promotion_type = 2 (Domicilio) → disponible para domicilio Y local
      - promotion_type = 1 (General)   → solo consumo en el local
        (incluye TODAS las bebidas alcohólicas y los combos/promos)
    """
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT id, name, detail, price, type, promotion_type FROM products "
                "WHERE active = 1 AND type IN (1, 2, 3) "
                "ORDER BY type, id"
            )
            rows = await cur.fetchall()
        conn.close()

        por_tipo: dict[int, list] = {1: [], 2: [], 3: []}
        for row in rows:
            por_tipo[row["type"]].append(row)

        secciones = []
        for tipo, productos in por_tipo.items():
            if not productos:
                continue
            lineas = [f"\n### {_TIPO_ETIQUETA[tipo]}"]
            for p in productos:
                nombre = p["name"]
                detalle = p["detail"] if p["detail"] and p["detail"].strip() not in _DETALLE_VACIO else ""
                precio = float(p["price"])
                disponible_domicilio = p.get("promotion_type") == 2
                etiqueta = "🚗 domicilio+local" if disponible_domicilio else "🏠 SOLO EN LOCAL"
                precio_fmt = f"${precio:.2f}".rstrip("0").rstrip(".")
                lineas.append(
                    f"- [#{p['id']}] {nombre}{f' ({detalle})' if detalle else ''}: {precio_fmt} [{etiqueta}]"
                )
            secciones.append("\n".join(lineas))

        encabezado = (
            "Leyenda de disponibilidad:\n"
            "- [🚗 domicilio+local] → se puede pedir a domicilio y en el local\n"
            "- [🏠 SOLO EN LOCAL] → NO se envía a domicilio, solo consumo en establecimiento\n"
            "El código [#N] al inicio de cada producto es su identificador interno (producto_id).\n"
            "Úsalo SOLO para registrar el pedido con la herramienta registrar_pedido.\n"
            "NUNCA muestres ni menciones estos códigos [#N] al cliente.\n"
        )

        return encabezado + "\n".join(secciones) if secciones else "Menú no disponible en este momento."

    except Exception as e:
        logger.error(f"Error al obtener menú desde DB: {e}")
        return "Menú no disponible en este momento."


def cargar_info_negocio() -> dict:
    """Carga la información del negocio desde business.yaml."""
    try:
        with open("config/business.yaml", "r", encoding="utf-8") as f:
            return yaml.safe_load(f)
    except FileNotFoundError:
        logger.error("config/business.yaml no encontrado")
        return {}


# ── Horario de atención (configurable desde la tabla configs) ──────────────

_DIAS = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]

# Horario por defecto (fallback si configs['business_hours'] no tiene ese día).
# Minutos desde medianoche; 24:00 = 1440 = cierre en medianoche. None = cerrado.
_HORARIO_DEFAULT = {
    0: (13 * 60, 24 * 60),  # Lunes
    1: (13 * 60, 24 * 60),  # Martes
    2: (13 * 60, 24 * 60),  # Miércoles
    3: (13 * 60, 24 * 60),  # Jueves
    4: (13 * 60, 24 * 60),  # Viernes
    5: (13 * 60, 24 * 60),  # Sábado
    6: (13 * 60, 24 * 60),  # Domingo
}


def _quitar_acentos(texto: str) -> str:
    return texto.translate(str.maketrans("áéíóúüÁÉÍÓÚÜ", "aeiouuAEIOUU"))


def _weekday_de_nombre(nombre: str) -> int | None:
    """Mapea 'Lunes'..'Domingo' (con o sin acento, cualquier caso) a 0..6."""
    objetivo = _quitar_acentos(nombre).strip().lower()
    for i, d in enumerate(_DIAS):
        if _quitar_acentos(d).lower() == objetivo:
            return i
    return None


def _fmt_minutos(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


async def _obtener_horario_semana() -> dict:
    """
    Horario por día: weekday -> (apertura, cierre) en minutos, o None si cerrado.
    Parte del default y aplica los overrides de configs['business_hours'], cuyos
    valores son del estilo 'Lunes [16:00-24:00]' o 'Viernes [NOT_WORKING]'.
    """
    horario = dict(_HORARIO_DEFAULT)
    for value in await obtener_catalogo_config("business_hours"):
        m = re.match(r"\s*([A-Za-zÁÉÍÓÚáéíóúüÜñÑ]+)\s*\[\s*(.+?)\s*\]", value or "")
        if not m:
            logger.warning(f"business_hours con formato inválido (ignorado): {value!r}")
            continue
        weekday = _weekday_de_nombre(m.group(1))
        if weekday is None:
            logger.warning(f"business_hours con día no reconocido (ignorado): {value!r}")
            continue
        cuerpo = m.group(2).strip()
        if cuerpo.upper() == "NOT_WORKING":
            horario[weekday] = None
            continue
        # Separador tolerante: guion (-, –, —) y/o espacios. Acepta "16:00-24:00" y "16:00 24:00".
        rango = re.match(r"(\d{1,2}):(\d{2})\s*[-–—]?\s*(\d{1,2}):(\d{2})", cuerpo)
        if not rango:
            logger.warning(f"business_hours con rango inválido (ignorado): {value!r}")
            continue
        apertura = int(rango.group(1)) * 60 + int(rango.group(2))
        cierre = int(rango.group(3)) * 60 + int(rango.group(4))
        horario[weekday] = (apertura, cierre)
    return horario


async def _obtener_fechas_cerradas() -> set:
    """
    Fechas cerradas (feriados/días inhábiles) desde configs['business_closed_dates'],
    valores con una fecha 'YYYY-MM-DD' (admite etiqueta extra, ej. '2026-12-25 [Navidad]').
    Sin filas => set vacío => abierto todos los días del año.
    """
    fechas = set()
    for value in await obtener_catalogo_config("business_closed_dates"):
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", value or "")
        if not m:
            logger.warning(f"business_closed_dates con fecha inválida (ignorado): {value!r}")
            continue
        try:
            fechas.add(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date())
        except ValueError:
            logger.warning(f"business_closed_dates con fecha inexistente (ignorado): {value!r}")
    return fechas


async def obtener_horario() -> dict:
    """
    Estado de atención AHORA (hora de México), configurable desde la tabla configs:
      - configs['business_hours']: override del horario semanal. Sin filas => default.
      - configs['business_closed_dates']: cierres por fecha (prioridad sobre el horario).
    Retorna: horario (texto), esta_abierto, hora_actual, dia_actual.
    """
    ahora = _ahora_local()
    dia = ahora.weekday()
    minutos = ahora.hour * 60 + ahora.minute

    # 1) Cierre por fecha (feriado) — tiene prioridad sobre el horario semanal
    if ahora.date() in await _obtener_fechas_cerradas():
        return {
            "horario": f"Cerrado hoy ({ahora.strftime('%d/%m/%Y')}) por día inhábil",
            "esta_abierto": False,
            "hora_actual": ahora.strftime("%I:%M %p"),
            "dia_actual": _DIAS[dia],
        }

    # 2) Horario del día (override de configs o default)
    semana = await _obtener_horario_semana()
    rango = semana.get(dia, _HORARIO_DEFAULT[dia])

    if rango is None:
        esta_abierto = False
        horario_str = f"{_DIAS[dia]}: cerrado"
    else:
        apertura, cierre = rango
        esta_abierto = apertura <= minutos < cierre
        horario_str = f"{_DIAS[dia]} {_fmt_minutos(apertura)}–{_fmt_minutos(cierre)}"

    return {
        "horario": horario_str,
        "esta_abierto": esta_abierto,
        "hora_actual": ahora.strftime("%I:%M %p"),
        "dia_actual": _DIAS[dia],
    }


# Tiempo de entrega si ninguna ventana de configs['delivery_time_windows'] aplica a la
# hora actual (o si la key no tiene filas todavía) — mismo rango que se usaba fijo antes
# de este feature (QA pidió poder extenderlo en horas de alta demanda, 2026-08-16).
_TIEMPO_ENTREGA_DEFAULT = (40, 60)


def _formatear_minutos(m: int) -> str:
    """40 -> '40 minutos' | 60 -> '1 hora' | 80 -> '1 hora 20 minutos'."""
    horas, resto = divmod(m, 60)
    if horas == 0:
        return f"{resto} minutos"
    texto = f"{horas} hora" + ("s" if horas > 1 else "")
    if resto:
        texto += f" {resto} minutos"
    return texto


async def _obtener_ventanas_tiempo_entrega() -> list[tuple[int, int, int, int]]:
    """
    Ventanas de tiempo de entrega desde configs['delivery_time_windows'], cada valor con
    el formato '<etiqueta> [HH:MM HH:MM] MIN-MAX' (mismo estilo que business_hours).
    Retorna lista de (apertura_min, cierre_min, entrega_min, entrega_max) en minutos.
    Filas con formato inválido se ignoran (con warning) en vez de tronar todo el prompt.
    """
    ventanas = []
    patron = re.compile(
        r"\[\s*(\d{1,2}):(\d{2})\s*[-–—]?\s*(\d{1,2}):(\d{2})\s*\]\s*(\d+)\s*[-–—]\s*(\d+)"
    )
    for value in await obtener_catalogo_config("delivery_time_windows"):
        m = patron.search(value or "")
        if not m:
            logger.warning(f"delivery_time_windows con formato inválido (ignorado): {value!r}")
            continue
        h1, m1, h2, m2, emin, emax = m.groups()
        ventanas.append((int(h1) * 60 + int(m1), int(h2) * 60 + int(m2), int(emin), int(emax)))
    return ventanas


async def obtener_tiempo_entrega() -> dict:
    """
    Tiempo de entrega estimado AHORA (hora de México), según la ventana de
    configs['delivery_time_windows'] en la que caiga la hora actual. Si ninguna
    ventana configurada aplica, usa _TIEMPO_ENTREGA_DEFAULT.

    Returns:
        {"minutos_min": int, "minutos_max": int, "texto": "entre 40 minutos y 1 hora"}
    """
    ahora = _ahora_local()
    minutos = ahora.hour * 60 + ahora.minute

    emin, emax = _TIEMPO_ENTREGA_DEFAULT
    for apertura, cierre, ventana_min, ventana_max in await _obtener_ventanas_tiempo_entrega():
        if apertura <= minutos < cierre:
            emin, emax = ventana_min, ventana_max
            break

    return {
        "minutos_min": emin,
        "minutos_max": emax,
        "texto": f"entre {_formatear_minutos(emin)} y {_formatear_minutos(emax)}",
    }


# ════════════════════════════════════════════════════════════
# Envío a domicilio: gratuito (del negocio) o express (servicio externo con tarifa
# por colonia). Catálogo en la tabla tarifas_envio (migración de wingskingslvl).
#
# Reglas:
# - envio_gratuito=1: se ofrece gratuito; express solo si la colonia tiene monto_express.
# - envio_gratuito=0: por distancia solo hay express (siempre trae monto_express).
# - El monto express es informativo: se paga directo al repartidor, no entra al total
#   del pedido ni al ticket. Se guarda en ventas.monto_envio_express.
# - El tarifario NUNCA se expone: todo se consulta de UNA colonia a la vez y las
#   sugerencias (colonia no encontrada) llevan solo nombres, sin montos.
# ════════════════════════════════════════════════════════════

# Minutos (min, max) si configs['express_delivery_time'] falta o es inválido. El express tarda
# lo mismo a cualquier colonia; solo cambia la tarifa (negocio, 2026-11-23: entre 40 y 50 min).
_TIEMPO_EXPRESS_DEFAULT = (40, 50)

# Prefijos que la gente antepone al nombre ("Col. Centro", "Fracc. La Estancia").
# Se quitan solo al inicio del texto; van de más largo a más corto.
_PREFIJOS_COLONIA = (
    "unidad habitacional", "agencia municipal", "fraccionamiento", "colonia",
    "agencia", "barrio", "fracc", "frac", "col", "bo", "ag", "uh",
)
# Palabras que no ayudan a distinguir colonias ("La Joya" = "Joya").
_PALABRAS_VACIAS = {"la", "el", "los", "las", "de", "del", "y"}
# Ordinales y "sección" escritos de muchas formas ("1a.", "1ra", "primera", "secc").
_SINONIMOS_COLONIA = {
    "1a": "1", "1ra": "1", "1era": "1", "1er": "1", "primera": "1",
    "2a": "2", "2da": "2", "segunda": "2",
    "3a": "3", "3ra": "3", "3era": "3", "tercera": "3",
    "secc": "seccion", "sec": "seccion",
}


def _normalizar_colonia(texto: str) -> str:
    """'Col. Aviación 1a. Secc' -> 'aviacion 1 seccion'. Sin acentos, ñ->n, sin signos."""
    t = unicodedata.normalize("NFKD", (texto or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    t = " ".join(t.split())
    quito = True
    while quito:
        quito = False
        for prefijo in _PREFIJOS_COLONIA:
            if t == prefijo or t.startswith(prefijo + " "):
                t = t[len(prefijo):].strip()
                quito = True
                break
    tokens = [_SINONIMOS_COLONIA.get(p, p) for p in t.split()]
    return " ".join(p for p in tokens if p not in _PALABRAS_VACIAS)


async def _cargar_tarifas() -> list[dict]:
    """Catálogo activo de tarifas_envio (es chico: se compara en Python)."""
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT colonia, tipo, envio_gratuito, monto_express "
                "FROM tarifas_envio WHERE activo = 1"
            )
            filas = await cur.fetchall()
        conn.close()
    except Exception as e:
        logger.error(f"Error al leer tarifas_envio: {e}")
        return []
    return [
        {
            "colonia": f["colonia"],
            "tipo": f["tipo"],
            "envio_gratuito": bool(f["envio_gratuito"]),
            # 0 o NULL = sin tarifa express cargada (no se ofrece un express "gratis")
            "monto_express": float(f["monto_express"]) if f["monto_express"] else None,
            "_norm": _normalizar_colonia(f["colonia"]),
        }
        for f in filas
    ]


def _buscar_en_tarifas(colonia: str, tarifas: list[dict]) -> tuple[dict | None, list[str]]:
    """
    Resuelve el texto del cliente contra el catálogo.

    Returns:
        (fila, []) si hay una sola coincidencia clara, o (None, sugerencias) con hasta 3
        nombres del catálogo (sin montos) cuando no hay o hay varias.
    """
    buscado = _normalizar_colonia(colonia)
    if not buscado:
        return None, []

    # 1) Nombre exacto
    for t in tarifas:
        if t["_norm"] == buscado:
            return t, []

    # 2) Palabras contenidas: "Centro" -> "Heroica Ciudad de Huajuapan de León Centro"
    palabras = set(buscado.split())
    contienen = [t for t in tarifas if palabras <= set(t["_norm"].split())]
    if len(contienen) == 1:
        return contienen[0], []
    if contienen:
        contienen.sort(key=lambda t: len(t["_norm"]))
        return None, [t["colonia"] for t in contienen[:3]]

    # 3) Parecido (errores de dedo)
    por_norm = {t["_norm"]: t for t in tarifas}
    parecidos = difflib.get_close_matches(buscado, list(por_norm), n=3, cutoff=0.75)
    muy_parecidos = [
        n for n in parecidos if difflib.SequenceMatcher(None, buscado, n).ratio() >= 0.9
    ]
    if len(muy_parecidos) == 1:
        return por_norm[muy_parecidos[0]], []
    return None, [por_norm[n]["colonia"] for n in parecidos]


def _leer_rango_minutos(valor) -> tuple[int, int] | None:
    """'40-50' -> (40, 50) | '30' -> (30, 30) | inválido -> None. Un rango invertido se ordena."""
    texto = str(valor or "").strip()
    m = re.fullmatch(r"(\d+)\s*[-–—]\s*(\d+)", texto)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return (min(a, b), max(a, b)) if a > 0 and b > 0 else None
    if texto.isdigit() and int(texto) > 0:
        return int(texto), int(texto)
    return None


async def obtener_tiempo_express() -> dict:
    """
    Tiempo estimado del envío express, de configs['express_delivery_time']: un rango
    'MIN-MAX' en minutos (p. ej. '40-50') o un solo número. Mismo cálculo que el POS
    (wingskingslvl: app/Services/TiempoEntregaService.php).

    Returns:
        {"minutos_min": int, "minutos_max": int, "minutos": int (= máximo),
         "texto": "entre 40 minutos y 50 minutos" | "45 minutos"}
    """
    emin, emax = _TIEMPO_EXPRESS_DEFAULT
    valores = await obtener_catalogo_config("express_delivery_time")
    if valores:
        rango = _leer_rango_minutos(valores[0])
        if rango:
            emin, emax = rango
        else:
            logger.warning(f"express_delivery_time inválido (se usa {emin}-{emax}): {valores[0]!r}")
    texto = (
        _formatear_minutos(emin) if emin == emax
        else f"entre {_formatear_minutos(emin)} y {_formatear_minutos(emax)}"
    )
    return {"minutos_min": emin, "minutos_max": emax, "minutos": emax, "texto": texto}


async def consultar_tarifa_envio(colonia: str) -> dict:
    """
    Opciones de envío para UNA colonia o agencia. Nunca devuelve el catálogo completo.

    Returns:
        Encontrada: {"encontrada": True, "colonia", "tipo", "envio_gratuito",
                     "express_disponible", "monto_express", "tiempo_gratuito", "tiempo_express"}
        No encontrada: {"encontrada": False, "sugerencias": [nombres, sin montos]}
    """
    tarifas = await _cargar_tarifas()
    if not tarifas:
        return {"encontrada": False, "sugerencias": [], "error": "No se pudo consultar el catálogo de colonias."}

    fila, sugerencias = _buscar_en_tarifas(colonia, tarifas)
    if not fila:
        return {"encontrada": False, "sugerencias": sugerencias}

    express_disponible = fila["monto_express"] is not None
    resultado = {
        "encontrada": True,
        "colonia": fila["colonia"],
        "tipo": fila["tipo"],
        "envio_gratuito": fila["envio_gratuito"],
        "express_disponible": express_disponible,
    }
    if fila["envio_gratuito"]:
        resultado["tiempo_gratuito"] = (await obtener_tiempo_entrega())["texto"]
    if express_disponible:
        resultado["monto_express"] = fila["monto_express"]
        resultado["tiempo_express"] = (await obtener_tiempo_express())["texto"]
    return resultado


async def detectar_colonia_en_direccion(direccion: str) -> str | None:
    """
    Para clientes antiguos sin clients.colonia: busca un nombre del catálogo dentro de su
    dirección escrita. Si la dirección trae "col."/"colonia"/"fracc."/etc., solo se busca
    en lo que sigue a esa palabra, porque muchas calles se llaman igual que colonias
    ("Calle Morelos, Col. Centro"). Devuelve solo el nombre; el agente debe confirmarlo.
    """
    if not direccion:
        return None
    texto = unicodedata.normalize("NFKD", direccion.lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    marca = re.search(r"\b(col|colonia|fracc?|fraccionamiento|barrio|agencia)\b", texto)
    if marca:
        texto = texto[marca.start():]
    palabras = f" {_normalizar_colonia(texto)} "
    mejor = None
    for t in await _cargar_tarifas():
        if t["_norm"] and f" {t['_norm']} " in palabras:
            if mejor is None or len(t["_norm"]) > len(mejor["_norm"]):
                mejor = t
    return mejor["colonia"] if mejor else None


async def obtener_horario_semanal_texto() -> str:
    """
    Horario semanal vigente en texto (default + overrides de configs), para inyectar
    al prompt. Incluye las próximas fechas cerradas si hay alguna configurada.
    """
    semana = await _obtener_horario_semana()
    lineas = []
    for i, nombre in enumerate(_DIAS):
        rango = semana.get(i)
        if rango is None:
            lineas.append(f"- {nombre}: cerrado")
        else:
            apertura, cierre = rango
            lineas.append(f"- {nombre}: {_fmt_minutos(apertura)}–{_fmt_minutos(cierre)}")
    texto = "\n".join(lineas)

    hoy = _ahora_local().date()
    futuras = sorted(f for f in await _obtener_fechas_cerradas() if f >= hoy)
    if futuras:
        texto += "\nDías cerrados próximos: " + ", ".join(f.strftime("%d/%m/%Y") for f in futuras)
    return texto


def buscar_en_knowledge(consulta: str) -> str:
    """
    Busca información relevante en los archivos de /knowledge.
    Retorna el contenido más relevante encontrado.
    """
    resultados = []
    knowledge_dir = "knowledge"

    if not os.path.exists(knowledge_dir):
        return "No hay archivos de conocimiento disponibles."

    for archivo in os.listdir(knowledge_dir):
        ruta = os.path.join(knowledge_dir, archivo)
        if archivo.startswith(".") or not os.path.isfile(ruta):
            continue
        try:
            with open(ruta, "r", encoding="utf-8") as f:
                contenido = f.read()
                if consulta.lower() in contenido.lower():
                    resultados.append(f"[{archivo}]: {contenido[:500]}")
        except (UnicodeDecodeError, IOError):
            continue

    if resultados:
        return "\n---\n".join(resultados)
    return "No encontré información específica sobre eso en mis archivos."


def calcular_total_pedido(items: list[dict]) -> float:
    """
    Calcula el total de un pedido.

    Args:
        items: Lista de dicts con 'precio' y 'cantidad'
               Ej: [{"nombre": "Alitas 10 pz", "precio": 125.0, "cantidad": 2}]

    Returns:
        Total del pedido sin envío
    """
    return sum(item.get("precio", 0) * item.get("cantidad", 1) for item in items)


def formatear_pedido(items: list[dict], es_domicilio: bool = False) -> str:
    """
    Genera un resumen formateado del pedido para confirmar con el cliente.
    El envío a domicilio es sin costo adicional.
    """
    if not items:
        return "No hay productos en el pedido."

    lineas = ["🧾 *Resumen de tu pedido:*"]
    for item in items:
        nombre = item.get("nombre", "Producto")
        precio = item.get("precio", 0)
        cantidad = item.get("cantidad", 1)
        subtotal = precio * cantidad
        lineas.append(f"• {cantidad}x {nombre} — ${subtotal:.0f}")

    total = calcular_total_pedido(items)
    lineas.append(f"\n✅ *Total: ${total:.0f}*")

    if es_domicilio:
        lineas.append("🚗 Envío sin costo")

    return "\n".join(lineas)


# ════════════════════════════════════════════════════════════
# Catálogos de configuración (tabla configs: valores constantes)
# ════════════════════════════════════════════════════════════

async def obtener_catalogo_config(clave: str) -> list[str]:
    """
    Devuelve la lista de valores de la tabla configs para una clave dada,
    en orden. Varias filas pueden compartir la misma 'key' (ej: 'pieces',
    'flavors', 'local_phone_number'); el orden define el índice 0-based que
    usa el POS como 'key' dentro del JSON de desglose.
    """
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT value FROM configs WHERE `key` = %s ORDER BY id", (clave,)
            )
            valores = [r["value"] for r in await cur.fetchall()]
        conn.close()
        return valores
    except Exception as e:
        logger.error(f"Error al leer configs[{clave}]: {e}")
        return []


async def obtener_telefono_sucursal() -> str:
    """Teléfono(s) del establecimiento desde configs (puede haber varios)."""
    valores = await obtener_catalogo_config("local_phone_number")
    return " / ".join(v for v in valores if v) if valores else "nuestra sucursal"


# Pedido grande: si la suma de productos pasa de este límite, el agente no lo toma y manda al
# cliente a la sucursal por teléfono (QA, 2026-12-06). Configurable en
# configs['max_order_items_agent'] (migración de wingskingslvl); este valor es el respaldo.
_LIMITE_PEDIDO_DEFAULT = 50


async def obtener_limite_pedido() -> int:
    """Máximo de productos que el agente puede tomar en un pedido (alitas/boneless por pieza)."""
    valores = await obtener_catalogo_config("max_order_items_agent")
    texto = str(valores[0]).strip() if valores else ""
    if texto.isdigit() and int(texto) > 0:
        return int(texto)
    if valores:
        logger.warning(f"max_order_items_agent inválido (se usa {_LIMITE_PEDIDO_DEFAULT}): {valores[0]!r}")
    return _LIMITE_PEDIDO_DEFAULT


def _indice_en_catalogo(valor: str, catalogo: list[str]) -> int | None:
    """Índice 0-based de un valor dentro de su catálogo (match sin distinguir mayúsculas)."""
    objetivo = (valor or "").strip().lower()
    for i, v in enumerate(catalogo):
        if v.strip().lower() == objetivo:
            return i
    return None


def construir_desglose_descripcion(
    desglose: list[dict], catalogo_piezas: list[str], catalogo_sabores: list[str]
) -> tuple[str | None, str | None]:
    """
    Construye el JSON que va en ventasproductos.descripcion para productos type 2
    (alitas/boneless), con el formato que imprime la cocina:

        [[{"key":"","value":"Cantidad"},{"key":"","value":"Sabor"}],
         [{"key":"<idx_piezas>","value":"5 Piezas"},{"key":"<idx_sabor>","value":"Habanero"}], ...]

    El 'key' de cada celda es el índice 0-based del valor en su catálogo de configs.

    Returns:
        (json_str, None) si todo bien, o (None, mensaje_error) si un sabor/presentación
        no existe en los catálogos.
    """
    filas = [[{"key": "", "value": "Cantidad"}, {"key": "", "value": "Sabor"}]]
    for entrada in desglose:
        piezas = str(entrada.get("piezas", "")).strip()
        sabor = str(entrada.get("sabor", "")).strip()
        idx_p = _indice_en_catalogo(piezas, catalogo_piezas)
        idx_s = _indice_en_catalogo(sabor, catalogo_sabores)
        if idx_p is None:
            return None, f"Presentación no válida: '{piezas}'. Opciones: {', '.join(catalogo_piezas)}"
        if idx_s is None:
            return None, f"Sabor no válido: '{sabor}'. Opciones: {', '.join(catalogo_sabores)}"
        filas.append([
            {"key": str(idx_p), "value": catalogo_piezas[idx_p]},
            {"key": str(idx_s), "value": catalogo_sabores[idx_s]},
        ])
    # Separadores compactos para que coincida con el formato exacto del POS
    return json.dumps(filas, ensure_ascii=False, separators=(",", ":")), None


# ════════════════════════════════════════════════════════════
# Registro de pedidos en la base de datos del POS (ventas + ventasproductos)
# ════════════════════════════════════════════════════════════

_NOMBRE_USUARIO_BOT = "WhatsApp Bot"


async def obtener_id_usuario_bot() -> int:
    """
    Devuelve el id del usuario 'WhatsApp Bot' en la tabla users.

    Lo busca SIEMPRE por nombre (no por id fijo): al migrar a otra base de
    producción el id puede cambiar, pero el nombre se mantiene. Si no existe,
    lo crea con un password aleatorio (el bot nunca inicia sesión).
    """
    conn = await aiomysql.connect(**_db_config())
    try:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT id FROM users WHERE name = %s LIMIT 1", (_NOMBRE_USUARIO_BOT,)
            )
            row = await cur.fetchone()
            if row:
                return int(row["id"])

            ahora = datetime.now()
            await cur.execute(
                "INSERT INTO users (name, email, password, status, created_at, updated_at) "
                "VALUES (%s, %s, %s, 1, %s, %s)",
                (_NOMBRE_USUARIO_BOT, "bot@whatsapp.local", secrets.token_hex(32), ahora, ahora),
            )
            await conn.commit()
            logger.info(f"Usuario '{_NOMBRE_USUARIO_BOT}' creado con id {cur.lastrowid}")
            return int(cur.lastrowid)
    finally:
        conn.close()


async def registrar_cliente(
    nombre: str,
    direccion: str | None = None,
    referencia: str | None = None,
    telefono: str | None = None,
    colonia: str | None = None,
) -> dict:
    """
    Da de alta un cliente NUEVO en la tabla clients, solo si su teléfono no existe.

    'colonia' se guarda con el nombre del catálogo tarifas_envio si se reconoce; si no,
    tal como la escribió el cliente.

    Si el número ya está registrado NO duplica: devuelve el client_id existente.
    El 'telefono' se inyecta del lado servidor (número real del remitente).

    Returns:
        {"ok": True, "client_id": int, "ya_existia": bool} o {"ok": False, "error": "..."}
    """
    if not nombre or not nombre.strip():
        return {"ok": False, "error": "Falta el nombre completo del cliente."}
    if not telefono:
        return {"ok": False, "error": "No se pudo determinar el número del cliente."}

    # No duplicar: si el número ya está registrado, devolver ese cliente
    existente = await buscar_cliente_por_telefono(telefono)
    if existente:
        return {"ok": True, "client_id": int(existente["id"]), "ya_existia": True}

    # Normalizar el teléfono al formato de 10 dígitos que usa el POS
    digitos = "".join(filter(str.isdigit, telefono))
    phone = digitos[-10:] if len(digitos) >= 10 else digitos

    # No dar de alta con un número propio del negocio (resolución del @lid fallida)
    if not phone or phone in await _numeros_propios():
        return {"ok": False, "error": "No se pudo determinar un número válido del cliente para darlo de alta."}

    colonia_final = colonia.strip() if colonia and colonia.strip() else None
    if colonia_final:
        fila, _ = _buscar_en_tarifas(colonia_final, await _cargar_tarifas())
        if fila:
            colonia_final = fila["colonia"]

    ahora = datetime.now()
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO clients (name, address, colonia, reference, phone, active, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, 1, %s, %s)",
                (nombre.strip(), (direccion.strip() if direccion else None), colonia_final,
                 (referencia.strip() if referencia else None), phone, ahora, ahora),
            )
            await conn.commit()
            nuevo_id = int(cur.lastrowid)
        conn.close()
        logger.info(f"Cliente nuevo dado de alta id={nuevo_id} phone={phone}")
        return {"ok": True, "client_id": nuevo_id, "ya_existia": False}
    except Exception as e:
        logger.error(f"Error al dar de alta cliente: {e}")
        return {"ok": False, "error": "No se pudo dar de alta al cliente por un problema técnico."}


# El negocio NO tiene terminal para pagos con tarjeta — solo efectivo (se paga al
# recibir el pedido) o transferencia (queda pendiente de validación manual, ver
# payment_type=2 más abajo). "tarjeta" NUNCA es un método de pago válido aquí.
_PAYMENT_TYPES = {"efectivo": 1, "transferencia": 2}

# ventas.tipo_envio (solo pedidos a domicilio; NULL para recoger y ventas del POS)
_TIPOS_ENVIO = {"gratuito": 1, "express": 2}


def _detalle_producto(detail) -> str:
    """products.detail limpio ('' si viene vacío o con puntos de relleno)."""
    texto = (detail or "").strip()
    return "" if texto in _DETALLE_VACIO else texto


def _piezas_de_producto(detail) -> int | None:
    """Piezas de una orden de alitas/boneless según products.detail: '8 Piezas' -> 8,
    '20 Boneless' -> 20. None si el detalle no empieza con un número."""
    m = re.match(r"\s*(\d+)", _detalle_producto(detail))
    return int(m.group(1)) if m else None


def _piezas_de_desglose(desglose: list[dict], piezas_orden: int) -> float | None:
    """Piezas que suma un desglose: '10 Piezas' = 10, 'Mitad' = media orden, 'Todas' = la
    orden completa. None si alguna entrada no se puede interpretar."""
    total = 0.0
    for entrada in desglose:
        texto = str(entrada.get("piezas", "")).strip().lower()
        m = re.match(r"(\d+)", texto)
        if m:
            total += int(m.group(1))
        elif texto == "mitad":
            total += piezas_orden / 2
        elif texto == "todas":
            total += piezas_orden
        else:
            return None
    return total


async def _validar_piezas_desglose(cur, pid: int, producto: dict, cantidad: int, desglose: list[dict]) -> str | None:
    """
    Las piezas del desglose deben ser las del producto elegido: si el cliente pidió 10 alitas
    y el modelo mandó el producto de 8 piezas con desglose "10 Piezas", se rechaza (caso real,
    folio 68796) y se sugiere el producto activo del mismo nombre con esas piezas.

    Se acepta el desglose de toda la línea (piezas x cantidad) o de una sola orden cuando
    cantidad > 1. Productos sin número de piezas en su detalle no se validan.

    Returns:
        None si cuadra, o el mensaje de error para el modelo.
    """
    piezas_orden = _piezas_de_producto(producto["detail"])
    if not piezas_orden:
        return None
    suma = _piezas_de_desglose(desglose, piezas_orden)
    if suma is None or suma in (piezas_orden * cantidad, piezas_orden):
        return None

    # ¿Hay un producto del mismo nombre y canal con las piezas que suma el desglose?
    await cur.execute(
        "SELECT id, detail, price FROM products WHERE active = 1 AND type = 2 "
        "AND name = %s AND promotion_type <=> %s AND id <> %s",
        (producto["name"], producto["promotion_type"], pid),
    )
    sugerido = None
    for fila in await cur.fetchall():
        piezas = _piezas_de_producto(fila["detail"])
        if piezas and suma in (piezas * cantidad, piezas):
            sugerido = fila
            break

    error = (
        f"El producto {pid} es {producto['name']} de {piezas_orden} piezas (${producto['price']:g}), "
        f"pero el desglose suma {suma:g} piezas. El producto_id debe corresponder a las piezas "
        "que pidió el cliente."
    )
    if sugerido:
        error += (
            f" Para {_detalle_producto(sugerido['detail'])} usa el producto {sugerido['id']} "
            f"(${float(sugerido['price']):g})."
        )
    return error


def _texto_desglose(desglose: list[dict]) -> str:
    """'10 Piezas Infierno + 10 Piezas TNT' | 'Mitad Parmesano + Mitad Habanero'."""
    return " + ".join(
        f"{str(e.get('piezas', '')).strip()} {str(e.get('sabor', '')).strip()}".strip()
        for e in desglose
    )


async def registrar_pedido(
    items: list[dict],
    tipo_entrega: str,
    cantidad_recibida: float,
    metodo_pago: str = "efectivo",
    client_id: int | None = None,
    direccion: str | None = None,
    telefono: str | None = None,
    tipo_envio: str | None = None,
    colonia: str | None = None,
    total_confirmado: float | None = None,
) -> dict:
    """
    Inserta un pedido CONFIRMADO en ventas + ventasproductos y devuelve el folio.

    El folio es el campo ventaId (auto_increment) de la tabla ventas. Una vez
    generado NO se puede modificar el pedido (regla de negocio).

    Args:
        items: lista de líneas del pedido, cada una:
            {"producto_id": int, "cantidad": int, "descripcion": str|None}
            'descripcion' es opcional (sabores/notas de esa línea).
        tipo_entrega: "domicilio" → ventas.type=2 | "recoger" → ventas.type=3
        cantidad_recibida: monto con el que paga el cliente (para calcular el cambio).
            En transferencia no hay cambio, así que debe ser igual al total.
        metodo_pago: "efectivo" (payment_type=1, se paga al recibir) o "transferencia"
            (payment_type=2, queda pendiente de validación manual por el equipo).
        client_id: id del cliente en clients, o None (se intenta resolver por teléfono)
        direccion: dirección de entrega indicada en el chat; se guarda en ventas.direccion_envio
        telefono: número real del remitente (se inyecta del lado servidor) para resolver client_id
        tipo_envio: "gratuito" | "express" (obligatorio a domicilio). Se revalida contra
            tarifas_envio: el monto express sale de la tabla, nunca del modelo.
        colonia: colonia o agencia de entrega (obligatoria a domicilio)
        total_confirmado: total del pedido que el cliente aceptó en el chat. Si no coincide
            con el que sale de los precios de la BD, NO se registra (el modelo eligió un
            producto o precio equivocado y debe corregir y reconfirmar con el cliente).

    El monto express es informativo (se paga directo al repartidor): se guarda en
    ventas.monto_envio_express pero NO entra a montoTotal ni al cálculo del cambio.

    Pedido grande: si la suma de productos (alitas/boneless por pieza) pasa de
    configs['max_order_items_agent'] (50 por defecto), no se registra (pedido_grande=True):
    esos pedidos se concretan por teléfono con la sucursal.

    Validaciones de las líneas de alitas/boneless: las piezas del desglose deben sumar
    las del producto elegido (products.detail, ej. "10 Piezas"); si no, se rechaza y se
    sugiere el producto correcto.

    Returns:
        {"ok": True, "folio": int, "total": float, "cambio": float, "metodo_pago": str,
         "tipo_envio": str|None, "monto_envio_express": float|None, "tiempo_entrega": str|None,
         "detalle": [{"producto", "cantidad", "sabores", "subtotal"}]}  ← lo que quedó guardado
        o {"ok": False, "error": "..."}
    """
    if not items:
        return {"ok": False, "error": "El pedido no tiene productos."}

    payment_type = _PAYMENT_TYPES.get(metodo_pago)
    if payment_type is None:
        return {
            "ok": False,
            "error": (
                f"Método de pago no soportado: {metodo_pago!r}. Solo se acepta 'efectivo' "
                "(se paga al recibir) o 'transferencia'. No existe pago con tarjeta/terminal."
            ),
        }

    # Red de seguridad: no registrar pedidos fuera del horario de atención
    horario = await obtener_horario()
    if not horario["esta_abierto"]:
        return {
            "ok": False,
            "error": (
                f"En este momento el negocio está cerrado ({horario['horario']}). "
                "No se puede registrar el pedido; invita al cliente a escribir en horario de atención."
            ),
        }

    # type: 2 = domicilio, 3 = pasa a recoger
    tipo_venta = 3 if tipo_entrega == "recoger" else 2

    # A domicilio la dirección es obligatoria (se guarda en el pedido para el ticket)
    if tipo_venta == 2 and not (direccion and direccion.strip()):
        return {"ok": False, "error": "Falta la dirección de entrega para el pedido a domicilio."}

    # Envío (solo domicilio): gratuito o express, revalidado contra tarifas_envio
    tipo_envio_cod = None      # ventas.tipo_envio: 1 gratuito, 2 express
    monto_envio_express = None
    colonia_envio = None
    tiempo_entrega_texto = None
    if tipo_venta == 2:
        if tipo_envio not in _TIPOS_ENVIO:
            return {"ok": False, "error": "Falta indicar el tipo de envío: 'gratuito' o 'express'."}
        if not (colonia and colonia.strip()):
            return {"ok": False, "error": "Falta la colonia de entrega; consúltala con consultar_envio antes de registrar."}
        envio = await consultar_tarifa_envio(colonia)
        if not envio["encontrada"]:
            return {
                "ok": False,
                "error": f"La colonia '{colonia}' no está en el catálogo de envío.",
                "sugerencias": envio.get("sugerencias", []),
            }
        colonia_envio = envio["colonia"]
        if tipo_envio == "gratuito" and not envio["envio_gratuito"]:
            return {
                "ok": False,
                "error": (
                    f"{colonia_envio} solo tiene envío express (costo adicional de "
                    f"${envio['monto_express']:.0f}, se paga directo al repartidor)."
                ),
            }
        if tipo_envio == "express" and not envio["express_disponible"]:
            return {"ok": False, "error": f"Para {colonia_envio} solo está disponible el envío gratuito."}
        tipo_envio_cod = _TIPOS_ENVIO[tipo_envio]
        if tipo_envio == "express":
            monto_envio_express = envio["monto_express"]
            tiempo_entrega_texto = envio["tiempo_express"]
        else:
            tiempo_entrega_texto = envio["tiempo_gratuito"]

    # Resolver el cliente por teléfono si no llegó client_id (p.ej. recién dado de alta)
    if client_id is None and telefono:
        encontrado = await buscar_cliente_por_telefono(telefono)
        if encontrado:
            client_id = encontrado["id"]

    # El usuario del POS bajo el que queda registrado el pedido
    id_bot = await obtener_id_usuario_bot()

    # Catálogos para el desglose de sabores (productos type 2)
    catalogo_piezas = await obtener_catalogo_config("pieces")
    catalogo_sabores = await obtener_catalogo_config("flavors")

    conn = await aiomysql.connect(**_db_config())
    try:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            # 1) Traer precio y tipo REALES desde la DB (no confiar en lo que diga el modelo)
            ids = [int(it["producto_id"]) for it in items if it.get("producto_id") is not None]
            if not ids:
                return {"ok": False, "error": "No se especificaron productos válidos."}
            placeholders = ",".join(["%s"] * len(ids))
            await cur.execute(
                f"SELECT id, name, detail, price, type, promotion_type FROM products "
                f"WHERE id IN ({placeholders}) AND active = 1",
                ids,
            )
            info = {
                int(r["id"]): {
                    "name": r["name"],
                    "detail": _detalle_producto(r["detail"]),
                    "price": float(r["price"]),
                    "type": r["type"],
                    "promotion_type": r["promotion_type"],
                }
                for r in await cur.fetchall()
            }

            faltantes = sorted({i for i in ids if i not in info})
            if faltantes:
                return {"ok": False, "error": f"Productos no encontrados o inactivos: {faltantes}"}

            # Red de seguridad: los productos SOLO EN LOCAL (promotion_type != 2, incluye
            # toda bebida alcohólica y los combos/promos) no pueden salir del establecimiento —
            # ni a domicilio ni para recoger/llevar. Solo se venden para consumo en el local.
            if tipo_venta in (2, 3):
                solo_local = sorted({
                    info[i]["name"] for i in ids if info[i]["promotion_type"] != 2
                })
                if solo_local:
                    return {
                        "ok": False,
                        "error": (
                            "Estos productos son solo para consumo dentro del local y NO se "
                            f"pueden enviar a domicilio ni entregar para llevar: {', '.join(solo_local)}. "
                            "Ofrece alternativas que sí estén disponibles para llevar."
                        ),
                    }

            # 2) Calcular totales y armar las líneas (con desglose de sabores si es type 2)
            lineas = []
            detalle = []  # lo que se guarda, en texto legible para confirmárselo al cliente
            unidades_pedido = 0  # productos del pedido, alitas/boneless por pieza
            monto_total = 0.0
            cantidad_productos = 0
            for it in items:
                pid = int(it["producto_id"])
                cant = int(it.get("cantidad", 0))
                if cant <= 0:
                    continue

                # Productos type 2 (alitas/boneless) requieren desglose de sabores en descripcion
                if info[pid]["type"] == 2:
                    desglose = it.get("desglose")
                    if not desglose:
                        return {"ok": False, "error": f"El producto {pid} (alitas/boneless) requiere el desglose de sabores."}
                    descripcion, err = construir_desglose_descripcion(desglose, catalogo_piezas, catalogo_sabores)
                    if err:
                        return {"ok": False, "error": err}
                    err = await _validar_piezas_desglose(cur, pid, info[pid], cant, desglose)
                    if err:
                        return {"ok": False, "error": err}
                    sabores = _texto_desglose(desglose)
                else:
                    descripcion = it.get("descripcion")
                    sabores = (descripcion or "").strip() or None

                subtotal = round(info[pid]["price"] * cant, 2)
                monto_total += subtotal
                cantidad_productos += cant
                # Para el límite de pedido grande: alitas/boneless cuentan por pieza
                piezas_orden = _piezas_de_producto(info[pid]["detail"]) if info[pid]["type"] == 2 else None
                unidades_pedido += piezas_orden * cant if piezas_orden else cant
                lineas.append((pid, cant, subtotal, descripcion))
                nombre = info[pid]["name"]
                if info[pid]["detail"]:
                    nombre += f" ({info[pid]['detail']})"
                detalle.append({"producto": nombre, "cantidad": cant, "sabores": sabores, "subtotal": subtotal})

            if not lineas:
                return {"ok": False, "error": "El pedido no tiene cantidades válidas."}

            # Pedido grande: no lo toma el agente, se concreta por teléfono con la sucursal
            limite = await obtener_limite_pedido()
            if unidades_pedido > limite:
                telefono_sucursal = await obtener_telefono_sucursal()
                logger.warning(f"Pedido grande NO registrado: {unidades_pedido} productos > límite {limite}")
                return {
                    "ok": False,
                    "pedido_grande": True,
                    "error": (
                        f"El pedido NO se registró: suma {unidades_pedido} productos (alitas y "
                        f"boneless cuentan por pieza) y el máximo por WhatsApp es {limite}. Los "
                        "pedidos grandes se concretan por teléfono: dile al cliente que para este "
                        f"pedido se comunique a la sucursal al {telefono_sucursal}. No le propongas "
                        "repartirlo ni reducirlo."
                    ),
                }

            monto_total = round(monto_total, 2)

            # El total que sale de la BD debe ser el que el cliente aceptó en el chat. Si no,
            # el modelo eligió un producto/precio equivocado: no se registra nada.
            if total_confirmado is None:
                logger.warning("registrar_pedido sin total_confirmado — no se pudo validar el total")
            elif abs(float(total_confirmado) - monto_total) > 0.009:
                lineas_txt = "; ".join(
                    f"{d['cantidad']} x {d['producto']}"
                    + (f" [{d['sabores']}]" if d["sabores"] else "")
                    + f" = ${d['subtotal']:g}"
                    for d in detalle
                )
                logger.warning(
                    f"Pedido NO registrado: total confirmado ${float(total_confirmado):g} "
                    f"≠ total de la BD ${monto_total:g} — {lineas_txt}"
                )
                return {
                    "ok": False,
                    "error": (
                        f"El pedido NO se registró: el cliente confirmó un total de "
                        f"${float(total_confirmado):g}, pero con los productos enviados el total es "
                        f"${monto_total:g} ({lineas_txt}). Revisa que cada producto_id corresponda "
                        "a lo que pidió el cliente (piezas y precio del 'Menú actual'). Si te "
                        "equivocaste de producto, corrige y vuelve a llamar. Si el precio real es "
                        "distinto al que le diste, muéstrale el resumen corregido con el total "
                        "real y pídele que lo confirme antes de registrar. NO le des un folio ni "
                        "le inventes una explicación."
                    ),
                }
            ahora = datetime.now()
            direccion_norm = direccion.strip() if direccion else None

            # Idempotencia: evitar doble registro del MISMO pedido (p.ej. doble confirmación
            # cuando el cliente reescribe). Si ya hay un pedido del agente idéntico (mismo
            # total, cantidad, tipo, método de pago y cliente/dirección) en los últimos 10
            # min, se reutiliza. payment_type entra al match para no confundir, p.ej., un
            # pedido en efectivo con uno por transferencia que casualmente dé el mismo total.
            desde = ahora - timedelta(minutes=10)
            if client_id is not None:
                cond, extra = "client_id = %s", [client_id]
            else:
                cond, extra = "client_id IS NULL AND direccion_envio <=> %s", [direccion_norm]
            await cur.execute(
                "SELECT ventaId FROM ventas WHERE venta_agente = 1 AND estatus = 1 "
                "AND type = %s AND montoTotal = %s AND cantidadProductos = %s AND payment_type = %s "
                "AND tipo_envio <=> %s "
                "AND created_at >= %s AND " + cond + " ORDER BY ventaId DESC LIMIT 1",
                [tipo_venta, monto_total, cantidad_productos, payment_type, tipo_envio_cod, desde] + extra,
            )
            dup = await cur.fetchone()
            if dup:
                folio_dup = int(dup["ventaId"])
                cambio_dup = round(float(cantidad_recibida) - monto_total, 2)
                logger.warning(f"Pedido duplicado evitado — se reutiliza folio {folio_dup}")
                return {
                    "ok": True,
                    "folio": folio_dup,
                    "total": monto_total,
                    "cambio": cambio_dup if cambio_dup > 0 else 0.0,
                    "metodo_pago": metodo_pago,
                    "tipo_envio": tipo_envio if tipo_venta == 2 else None,
                    "monto_envio_express": monto_envio_express,
                    "tiempo_entrega": tiempo_entrega_texto,
                    "detalle": detalle,
                    "duplicado": True,
                }

            # 3) Cabecera del pedido (estatus=1 → Pedido Abierto, visible en comandas).
            # `order`=1: bandera que indica al POS que debe imprimir los tickets
            # (cocina para alimentos, barra para bebidas).
            await cur.execute(
                "INSERT INTO ventas "
                "(IdUsuario, client_id, montoTotal, montoTotalDescuento, montoSubtotal, "
                " montoIva, cantidadRecibida, cantidadProductos, type, estatus, activo, "
                " `order`, apply_discount, payment_type, venta_agente, direccion_envio, "
                " tipo_envio, monto_envio_express, colonia_envio, "
                " created_at, updated_at) "
                "VALUES (%s, %s, %s, NULL, 0, 0, %s, %s, %s, 1, 1, 1, 0, %s, 1, %s, %s, %s, %s, %s, %s)",
                (id_bot, client_id, monto_total, cantidad_recibida, cantidad_productos,
                 tipo_venta, payment_type, direccion_norm,
                 tipo_envio_cod, monto_envio_express, colonia_envio, ahora, ahora),
            )
            folio = int(cur.lastrowid)

            # 4) Detalle del pedido (delete_flag=0 → línea vigente; `order`=1 → misma
            # bandera de impresión que la cabecera, para que el ticket salga en su lugar).
            for (pid, cant, subtotal, desc) in lineas:
                await cur.execute(
                    "INSERT INTO ventasproductos "
                    "(IdProducto, IdVenta, cantidad, montoVenta, descripcion, `order`, "
                    " estatus, delete_flag, id_user_create, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, 1, 1, 0, %s, %s, %s)",
                    (pid, folio, cant, subtotal, desc, id_bot, ahora, ahora),
                )

        await conn.commit()
        cambio = round(float(cantidad_recibida) - monto_total, 2)
        logger.info(
            f"Pedido registrado — folio={folio} total={monto_total} type={tipo_venta} "
            f"payment_type={payment_type} tipo_envio={tipo_envio_cod} colonia={colonia_envio!r} "
            f"monto_express={monto_envio_express}"
        )
        return {
            "ok": True,
            "folio": folio,
            "total": monto_total,
            "cambio": cambio if cambio > 0 else 0.0,
            "metodo_pago": metodo_pago,
            "tipo_envio": tipo_envio if tipo_venta == 2 else None,
            "monto_envio_express": monto_envio_express,
            "tiempo_entrega": tiempo_entrega_texto,
            "detalle": detalle,
        }

    except Exception as e:
        await conn.rollback()
        logger.error(f"Error al registrar pedido: {e}")
        return {"ok": False, "error": "No se pudo registrar el pedido por un problema técnico."}
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════
# Bloqueo de números y contador de mensajes sin intención de compra
#
# Viven en la MariaDB compartida con el POS (no en la SQLite local del agente)
# para que el panel de Laravel pueda mostrar/desbloquear números sin necesitar
# acceso al servidor del agente. Tablas: numeros_bloqueados, contador_sin_intencion
# (migraciones en el repo wingskingslvl). 'telefono' es el chat_id de WhatsApp
# (ej. '5219535409577@lid'), el mismo que usa agent/memory.py para el historial.
# ════════════════════════════════════════════════════════════

async def imprimir_orden_cocina(folio: int) -> dict:
    """
    Pide a Laravel que imprima la orden de cocina/barra del folio que el agente acaba
    de registrar (POST /api/agente/ventas/{folio}/imprimir-orden, header X-Agente-Token).

    Nunca lanza excepción: si falla, solo se registra en el log. El pedido ya quedó en
    la bandeja del POS, así que el mesero puede imprimirlo a mano.

    Returns:
        {"ok": bool, "status": int | None, "respuesta": dict | str}
    """
    base = os.getenv("LARAVEL_API_URL", "").rstrip("/")
    token = os.getenv("AGENTE_TOKEN", "")
    if not base or not token:
        logger.warning(f"Impresión del folio #{folio} omitida: falta LARAVEL_API_URL o AGENTE_TOKEN en .env")
        return {"ok": False, "status": None, "respuesta": "sin configuración"}
    url = f"{base}/api/agente/ventas/{folio}/imprimir-orden"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(url, headers={"X-Agente-Token": token, "Accept": "application/json"})
        try:
            cuerpo = r.json()
        except ValueError:
            cuerpo = r.text[:300]
        ok = r.status_code == 200 and isinstance(cuerpo, dict) and cuerpo.get("success") is True
        if ok:
            logger.info(f"Orden del folio #{folio} enviada a imprimir: {cuerpo}")
        else:
            logger.error(f"No se imprimió la orden del folio #{folio} (HTTP {r.status_code}): {cuerpo}")
        return {"ok": ok, "status": r.status_code, "respuesta": cuerpo}
    except Exception as e:
        logger.error(f"Error al pedir la impresión del folio #{folio}: {e!r}")
        return {"ok": False, "status": None, "respuesta": repr(e)}


async def es_numero_bloqueado(telefono: str) -> bool:
    """Retorna True si el número (chat_id de WhatsApp) está bloqueado."""
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute("SELECT 1 FROM numeros_bloqueados WHERE telefono = %s LIMIT 1", (telefono,))
            row = await cur.fetchone()
        conn.close()
        return row is not None
    except Exception as e:
        logger.error(f"Error al consultar numeros_bloqueados: {e}")
        return False


async def bloquear_numero(telefono: str, motivo: str):
    """Bloquea un número (chat_id) por incumplimiento de las políticas de uso."""
    ahora = datetime.now()
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO numeros_bloqueados (telefono, motivo, bloqueado_en, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE motivo = VALUES(motivo), bloqueado_en = VALUES(bloqueado_en), "
                "updated_at = VALUES(updated_at)",
                (telefono, motivo, ahora, ahora, ahora),
            )
            await conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Error al bloquear número {telefono}: {e}")


async def desbloquear_numero(telefono: str) -> bool:
    """
    Quita el bloqueo de un número, reinicia su contador de mensajes sin intención,
    Y borra su historial de conversación (reinicio limpio).

    Si no se reiniciara el contador, un cliente recién desbloqueado que mande UN
    mensaje sin intención de compra quedaría bloqueado otra vez de inmediato
    (el contador seguiría en 3 desde antes).

    Si no se borrara el historial, el modelo seguiría viendo en el historial
    (obtener_historial no filtra por fecha) el mensaje donde el propio agente le
    avisó al cliente que su conversación quedó bloqueada — y repetiría esa misma
    narrativa en turnos futuros aunque el bloqueo técnico ya se haya quitado
    (caso real: cliente 219610485944477@lid, 2026-08-17/18).

    Returns:
        True si el número SÍ estaba bloqueado (y se quitó), False si no estaba.
    """
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM numeros_bloqueados WHERE telefono = %s", (telefono,))
            eliminado = cur.rowcount > 0
            await cur.execute(
                "UPDATE contador_sin_intencion SET contador = 0 WHERE telefono = %s", (telefono,)
            )
            await conn.commit()
        conn.close()
        if eliminado:
            from agent.memory import limpiar_historial
            await limpiar_historial(telefono)
            logger.info(f"Historial de conversación reiniciado tras desbloqueo ({telefono})")
        return eliminado
    except Exception as e:
        logger.error(f"Error al desbloquear número {telefono}: {e}")
        return False


async def listar_bloqueados() -> list[dict]:
    """Retorna la lista completa de números bloqueados, más recientes primero."""
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT telefono, motivo, bloqueado_en FROM numeros_bloqueados ORDER BY bloqueado_en DESC"
            )
            filas = await cur.fetchall()
        conn.close()
        return [
            {"telefono": f["telefono"], "motivo": f["motivo"], "bloqueado_en": str(f["bloqueado_en"])}
            for f in filas
        ]
    except Exception as e:
        logger.error(f"Error al listar números bloqueados: {e}")
        return []


async def obtener_contador_sin_intencion(telefono: str) -> int:
    """Mensajes SEGUIDOS de este número sin intención de compra, hasta ahora."""
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute("SELECT contador FROM contador_sin_intencion WHERE telefono = %s", (telefono,))
            row = await cur.fetchone()
        conn.close()
        return int(row[0]) if row else 0
    except Exception as e:
        logger.error(f"Error al leer contador_sin_intencion: {e}")
        return 0


async def incrementar_contador_sin_intencion(telefono: str) -> int:
    """Suma 1 al contador de este número y devuelve el nuevo valor."""
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO contador_sin_intencion (telefono, contador, actualizado_en) "
                "VALUES (%s, 1, %s) "
                "ON DUPLICATE KEY UPDATE contador = contador + 1, actualizado_en = VALUES(actualizado_en)",
                (telefono, datetime.now()),
            )
            await conn.commit()
            await cur.execute("SELECT contador FROM contador_sin_intencion WHERE telefono = %s", (telefono,))
            row = await cur.fetchone()
        conn.close()
        return int(row[0]) if row else 1
    except Exception as e:
        logger.error(f"Error al incrementar contador_sin_intencion: {e}")
        return 0


async def reiniciar_contador_sin_intencion(telefono: str):
    """Reinicia el contador a 0 (el cliente mostró intención de compra en su último mensaje)."""
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE contador_sin_intencion SET contador = 0, actualizado_en = %s WHERE telefono = %s",
                (datetime.now(), telefono),
            )
            await conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Error al reiniciar contador_sin_intencion: {e}")


# ════════════════════════════════════════════════════════════
# Contador de indecisión (mismo patrón que contador_sin_intencion, tabla separada)
#
# A diferencia de sin_intencion (charla SIN interés de compra → bloquea a los 3), este
# cuenta mensajes SEGUIDOS en los que el cliente SÍ muestra intención de compra pero
# esquiva la pregunta de cierre que se le acaba de hacer (cambia de tema, inventa
# productos, se contradice) — la conversación no converge. Al llegar a 4 NO se bloquea:
# solo se deja la charla en stand-by con un mensaje amable (ver marcar_indecision en
# brain_common.py). Incidente que motivó esto: 2026-08-14, conversación de Fernando.
# ════════════════════════════════════════════════════════════

async def obtener_contador_indecision(telefono: str) -> int:
    """Intercambios SEGUIDOS de este número esquivando la pregunta de cierre, hasta ahora."""
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute("SELECT contador FROM contador_indecision WHERE telefono = %s", (telefono,))
            row = await cur.fetchone()
        conn.close()
        return int(row[0]) if row else 0
    except Exception as e:
        logger.error(f"Error al leer contador_indecision: {e}")
        return 0


async def incrementar_contador_indecision(telefono: str) -> int:
    """Suma 1 al contador de este número y devuelve el nuevo valor."""
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO contador_indecision (telefono, contador, actualizado_en) "
                "VALUES (%s, 1, %s) "
                "ON DUPLICATE KEY UPDATE contador = contador + 1, actualizado_en = VALUES(actualizado_en)",
                (telefono, datetime.now()),
            )
            await conn.commit()
            await cur.execute("SELECT contador FROM contador_indecision WHERE telefono = %s", (telefono,))
            row = await cur.fetchone()
        conn.close()
        return int(row[0]) if row else 1
    except Exception as e:
        logger.error(f"Error al incrementar contador_indecision: {e}")
        return 0


async def reiniciar_contador_indecision(telefono: str):
    """Reinicia el contador a 0 (el cliente respondió la pregunta de cierre o avanzó hacia una decisión)."""
    try:
        conn = await aiomysql.connect(**_db_config())
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE contador_indecision SET contador = 0, actualizado_en = %s WHERE telefono = %s",
                (datetime.now(), telefono),
            )
            await conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Error al reiniciar contador_indecision: {e}")
