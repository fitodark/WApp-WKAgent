# agent/brain_common.py — Lógica compartida entre proveedores de IA (Claude API / OpenRouter)
# Generado por AgentKit

"""
Todo lo que NO depende del SDK de un proveedor específico: definición de
herramientas (formato Anthropic, se convierte a formato OpenAI donde haga
falta), construcción del system prompt con datos de Wings Kings (menú,
sabores, horario, cliente) y ejecución de las herramientas de negocio.

agent/brain_claude.py y agent/brain_openrouter.py importan de aquí para no
duplicar reglas de negocio entre proveedores.
"""

import os
import re
import asyncio
import yaml
import logging
from agent.tools import (
    obtener_horario,
    obtener_horario_semanal_texto,
    obtener_tiempo_entrega,
    obtener_tiempo_express,
    consultar_tarifa_envio,
    detectar_colonia_en_direccion,
    obtener_menu_desde_db,
    registrar_pedido,
    registrar_cliente,
    obtener_telefono_sucursal,
    obtener_limite_pedido,
    obtener_catalogo_config,
    bloquear_numero,
    incrementar_contador_sin_intencion,
    incrementar_contador_indecision,
    reiniciar_contador_indecision,
    obtener_ultimo_pedido_agente,
    imprimir_orden_cocina,
)

logger = logging.getLogger("agentkit")

# Herramientas que el agente puede invocar (formato nativo Anthropic tool-use;
# cada proveedor las adapta a su propio formato si lo requiere — ver
# brain_openrouter.py para la conversión a formato OpenAI function-calling).
HERRAMIENTAS = [
    {
        "name": "registrar_pedido",
        "description": (
            "Registra en el sistema un pedido YA CONFIRMADO por el cliente y devuelve el "
            "folio de seguimiento. Úsala SOLO cuando el cliente haya confirmado explícitamente: "
            "los productos y cantidades, el total, el tipo de entrega, y (si paga en efectivo) "
            "con cuánto paga. NO la uses para cotizar ni para pedidos tentativos. "
            "Una vez generado el folio el pedido NO se puede modificar."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tipo_entrega": {
                    "type": "string",
                    "enum": ["domicilio", "recoger"],
                    "description": "domicilio = se envía a la dirección; recoger = el cliente pasa al local por él",
                },
                "items": {
                    "type": "array",
                    "description": "Líneas del pedido. Usa el código [#N] del menú como producto_id.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "producto_id": {"type": "integer", "description": "El número N del código [#N] en el menú"},
                            "cantidad": {"type": "integer"},
                            "descripcion": {"type": "string", "description": "Notas de esta línea (opcional). NO usar para alitas/boneless; ahí usa 'desglose'."},
                            "desglose": {
                                "type": "array",
                                "description": (
                                    "OBLIGATORIO para productos de la sección 'Alitas y Boneless'. "
                                    "Desglose por sabor; cada entrada es una porción del pedido."
                                ),
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "piezas": {"type": "string", "description": "Una de las presentaciones disponibles (ej: '5 Piezas', '10 Piezas', 'Mitad')"},
                                        "sabor": {"type": "string", "description": "Uno de los sabores disponibles"},
                                    },
                                    "required": ["piezas", "sabor"],
                                },
                            },
                        },
                        "required": ["producto_id", "cantidad"],
                    },
                },
                "cantidad_recibida": {
                    "type": "number",
                    "description": (
                        "Si metodo_pago='efectivo': monto con el que paga el cliente (para "
                        "calcular el cambio); si paga exacto, es igual al total. Si metodo_pago="
                        "'transferencia' no hay cambio, así que debe ser igual al total. Se calcula "
                        "SOLO sobre el total del pedido: el costo del envío express NO se incluye "
                        "(se paga aparte, directo al repartidor)."
                    ),
                },
                "total_confirmado": {
                    "type": "number",
                    "description": (
                        "El total del pedido (sin envío express) que le mostraste al cliente en el "
                        "resumen y que él confirmó. El sistema lo compara con los precios reales: "
                        "si no coincide, el pedido NO se registra."
                    ),
                },
                "tipo_envio": {
                    "type": "string",
                    "enum": ["gratuito", "express"],
                    "description": (
                        "OBLIGATORIO si tipo_entrega='domicilio'. La opción que eligió el cliente "
                        "entre las que devolvió consultar_envio para su colonia."
                    ),
                },
                "colonia": {
                    "type": "string",
                    "description": (
                        "OBLIGATORIO si tipo_entrega='domicilio'. Nombre de la colonia tal como lo "
                        "devolvió consultar_envio."
                    ),
                },
                "metodo_pago": {
                    "type": "string",
                    "enum": ["efectivo", "transferencia"],
                    "description": (
                        "Cómo va a pagar el cliente. Solo existen estas dos opciones — NO existe "
                        "pago con tarjeta/terminal, el negocio no cuenta con una. 'efectivo' se "
                        "paga al recibir el pedido. 'transferencia' queda pendiente de validación "
                        "manual por el equipo (ver reglas de pago del prompt)."
                    ),
                },
                "direccion": {
                    "type": "string",
                    "description": "Dirección de entrega indicada por el cliente (obligatoria si es a domicilio)",
                },
            },
            "required": ["tipo_entrega", "items", "cantidad_recibida", "metodo_pago", "total_confirmado"],
        },
    },
    {
        "name": "compartir_datos_transferencia",
        "description": (
            "Envía la imagen con los datos bancarios para pagar por transferencia (CLABE, banco, "
            "titular). Úsala SOLO cuando el cliente pida explícitamente que le compartas esos "
            "datos — nunca la ofrezcas tú primero ni la uses solo porque el cliente ya dijo que "
            "va a pagar por transferencia. La imagen se envía aparte de tu respuesta de texto; tu "
            "respuesta debe simplemente indicar que ahí le compartes los datos."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "registrar_cliente",
        "description": (
            "Da de alta a un cliente NUEVO con su nombre completo y dirección. Úsala SOLO cuando "
            "en 'Cliente actual' diga que NO está registrado y el cliente vaya a hacer un pedido. "
            "Si el número ya existiera, no duplica. No pidas estos datos si el cliente ya está registrado."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "nombre": {"type": "string", "description": "Nombre completo del cliente"},
                "direccion": {"type": "string", "description": "Dirección completa (para domicilio)"},
                "referencia": {"type": "string", "description": "Referencias o indicaciones de ubicación (opcional)"},
                "colonia": {"type": "string", "description": "Colonia o agencia del domicilio (para domicilio)"},
            },
            "required": ["nombre"],
        },
    },
    {
        "name": "consultar_envio",
        "description": (
            "Consulta las opciones de envío a domicilio para UNA colonia o agencia: si tiene "
            "envío gratuito, si hay envío express y su costo adicional, y el tiempo de cada uno. "
            "Úsala cuando ya conozcas la colonia del cliente y ANTES de mostrar el resumen del "
            "pedido. Si no encuentra la colonia, devuelve sugerencias de nombres parecidos. "
            "NUNCA la uses para armar o compartir una lista de colonias o de tarifas."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "colonia": {"type": "string", "description": "Colonia o agencia tal como la dijo el cliente"},
            },
            "required": ["colonia"],
        },
    },
    {
        "name": "marcar_sin_intencion",
        "description": (
            "Marca que el mensaje ACTUAL del cliente NO mostró ninguna intención de compra ni de "
            "pedir información de productos (charla sin rumbo, temas ajenos al negocio, preguntas "
            "sin relación). Llámala SOLO cuando el prompt te indique evaluar esto (después de 1+ "
            "mensajes seguidos así). El resultado te dice el conteo actual y si ya se bloqueó la "
            "conversación automáticamente (al llegar a 3) — redacta tu respuesta según ese resultado. "
            "NO la llames si el cliente SÍ muestra intención de compra en su mensaje."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "marcar_indecision",
        "description": (
            "Marca que el cliente ESQUIVÓ la pregunta de cierre que le hiciste en tu mensaje "
            "anterior (cambió de tema, inventó un producto que no existe, se contradijo) en "
            "vez de contestarla. Úsala SOLO cuando el prompt te indique evaluar esto: tu ÚLTIMO "
            "mensaje debe haber terminado en una pregunta de cierre concreta (sabor, "
            "domicilio/recoger, forma de pago, confirmar el pedido). El resultado te dice el "
            "conteo actual y si ya toca dejar la conversación en stand-by (al llegar a 4) — "
            "redacta tu respuesta según ese resultado. NO la llames si el cliente SÍ respondió "
            "la pregunta (aunque cambie de opinión) o si su pregunta de seguimiento acerca a una "
            "decisión de compra — eso es exploración normal, no indecisión."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "bloquear_cliente",
        "description": (
            "Bloquea la conversación de este número por incumplir las políticas de uso del servicio "
            "(ej. 3 mensajes seguidos sin ninguna intención de compra, spam, mal uso evidente). "
            "Úsala SOLO cuando la regla correspondiente del prompt indique bloquear — no la uses por "
            "iniciativa propia. Después de llamarla, el cliente ya NO va a recibir más respuestas hasta "
            "que un humano lo desbloquee manualmente, así que responde su despedida ANTES o en el mismo "
            "turno en que la invocas, nunca después."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "motivo": {"type": "string", "description": "Motivo breve y concreto del bloqueo"},
            },
            "required": ["motivo"],
        },
    },
]


def cargar_config_prompts() -> dict:
    """Lee toda la configuración desde config/prompts.yaml."""
    try:
        with open("config/prompts.yaml", "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        logger.error("config/prompts.yaml no encontrado")
        return {}


def cargar_system_prompt() -> str:
    """Lee el system prompt desde config/prompts.yaml."""
    config = cargar_config_prompts()
    return config.get("system_prompt", "Eres un asistente útil. Responde en español.")


def obtener_mensaje_error() -> str:
    config = cargar_config_prompts()
    return config.get("error_message", "Lo siento, estoy teniendo problemas técnicos. Por favor intenta de nuevo en unos minutos.")


def obtener_mensaje_fallback() -> str:
    config = cargar_config_prompts()
    return config.get("fallback_message", "Disculpa, no entendí tu mensaje. ¿Podrías reformularlo?")


async def construir_system_prompt(
    historial: list[dict],
    cliente: dict | None,
    contador_sin_intencion: int = 0,
    contador_indecision: int = 0,
    ultimo_pedido: dict | None = None,
) -> tuple[str, str, str]:
    """
    Arma el system prompt del turno en dos bloques, para aprovechar prompt caching
    (ver agent/brain_claude.py y agent/brain_openrouter.py):

    - system_estable: base (prompts.yaml) + menú vigente + catálogos de sabores/piezas +
      horario semanal. Prácticamente el mismo texto en cada llamada (cambia solo si el
      menú/catálogos cambian en BD) — es el bloque que se marca con cache_control.
    - system_volatil: hora actual (cambia cada minuto), contadores de sin-intención/
      indecisión y contexto del cliente — cambia entre llamadas por diseño, por eso va
      SIN cache, en un bloque aparte al final. Si esto se mezclara con el bloque estable,
      cualquier cambio (ej. cruzar de minuto) invalidaría también la parte cacheable.

    Args:
        contador_sin_intencion: mensajes SEGUIDOS de este cliente, hasta antes de este turno,
            sin intención de compra (llevado en código — ver memory.py). Se inyecta al prompt
            para que el modelo sepa en qué número va, en vez de tener que contarlo él mismo
            leyendo el historial (poco confiable).
        contador_indecision: intercambios SEGUIDOS, hasta antes de este turno, en los que el
            cliente SÍ muestra intención de compra pero esquiva la pregunta de cierre que se
            le hizo (distinto de sin_intencion — ver marcar_indecision).
        ultimo_pedido: último pedido del cliente hecho en una conversación ANTERIOR (ver
            obtener_ultimo_pedido_previo). Se puede mencionar, pero nunca dar su estatus.

    Returns:
        (system_estable, system_volatil, telefono_sucursal) — telefono_sucursal es el
        teléfono configurado del negocio (tabla configs), usado para reemplazar el
        placeholder [TELÉFONO_SUCURSAL].
    """
    system_prompt = cargar_system_prompt()

    # Inyectar menú dinámico desde la base de datos
    menu = await obtener_menu_desde_db()
    system_prompt += f"\n\n## Menú actual (directo de base de datos — precios y productos vigentes)\n{menu}"

    # Inyectar catálogos de sabores y presentaciones (para pedidos de alitas/boneless, type 2)
    sabores = await obtener_catalogo_config("flavors")
    piezas = await obtener_catalogo_config("pieces")
    if sabores:
        system_prompt += (
            "\n\n## Sabores disponibles (alitas y boneless)\n"
            + ", ".join(sabores)
            + "\nCuando un cliente pida alitas o boneless, pregunta el/los sabor(es) y cómo reparte las piezas."
            "\nEsta lista es para validar el pedido: NO se la listes completa al cliente — si no conoce"
            " los sabores, recuérdale que están en el menú de nuestro perfil de WhatsApp."
            "\nAl registrar el pedido, los productos de la sección 'Alitas y Boneless' DEBEN incluir el campo"
            " 'desglose' con cada porción {piezas, sabor}, usando EXACTAMENTE estos nombres de sabor y presentación."
        )
    if piezas:
        system_prompt += "\n\n## Presentaciones de piezas\n" + ", ".join(piezas)

    # Reemplazar el placeholder del teléfono de sucursal por el valor real (tabla configs)
    telefono_sucursal = await obtener_telefono_sucursal()
    system_prompt = system_prompt.replace("[TELÉFONO_SUCURSAL]", telefono_sucursal)
    # Límite de pedido grande (configs['max_order_items_agent'])
    system_prompt = system_prompt.replace("[LIMITE_PEDIDO]", str(await obtener_limite_pedido()))

    # Inyectar el horario semanal vigente (desde configs) para que el modelo no use horarios de memoria
    horario_semanal = await obtener_horario_semanal_texto()
    system_prompt += f"\n\n## Horario de atención (vigente)\n{horario_semanal}"

    # ════════════════════════════════════════════════════════════
    # A partir de aquí es la parte VOLÁTIL (sin cache) — ver docstring.
    # ════════════════════════════════════════════════════════════
    system_estable = system_prompt
    system_volatil = ""

    # Inyectar hora actual y estado abierto/cerrado para que el modelo no adivine
    horario = await obtener_horario()
    estado = "ABIERTO" if horario["esta_abierto"] else "CERRADO"
    system_volatil += (
        f"\n\n## Estado actual del negocio"
        f"\n- Día: {horario['dia_actual']}"
        f"\n- Hora: {horario['hora_actual']}"
        f"\n- Estado: **{estado}**"
        f"\n- Horario hoy: {horario['horario']}"
        f"\nUsa esta información para determinar si debes atender el pedido o informar que estamos cerrados."
        f"\nESTE Estado (\"{estado}\") es la ÚNICA fuente de verdad sobre si el negocio está abierto AHORA —"
        " ignora cualquier ejemplo de texto sobre 'estamos cerrados' que hayas visto antes en este prompt,"
        " ese texto es solo un ejemplo de FORMATO para cuando el Estado sea CERRADO, no un hecho."
        + (
            "\nEl Estado es ABIERTO: bajo NINGUNA circunstancia le digas al cliente que están cerrados"
            " o que no puedes tomar su pedido por horario. Atiéndelo con normalidad."
            if horario["esta_abierto"]
            else ""
        )
    )

    # Tiempo de entrega vigente (varía por hora — QA pidió extenderlo en horas de alta
    # demanda, 2026-08-16). Igual que con el horario: SIEMPRE se inyecta el valor real
    # para que el modelo no use "40 min a 1 hora" de memoria fuera de esas horas.
    tiempo_entrega = await obtener_tiempo_entrega()
    tiempo_express = await obtener_tiempo_express()
    system_volatil += (
        f"\n\n## Tiempo de entrega estimado (vigente)"
        f"\n- Envío gratuito: en este momento llega en **{tiempo_entrega['texto']}**."
        f"\n- Envío express: llega en **{tiempo_express['texto']}**."
        "\nUsa EXACTAMENTE el tiempo del tipo de envío del cliente cuando pregunte cuánto tarda"
        " su pedido o cuando confirmes/registres un pedido — nunca uses '40 min a 1 hora' de"
        " memoria, ese es solo un ejemplo de formato de otras partes de este prompt, no el valor real."
    )

    # Guía sobre mensajes sin intención de compra — el conteo lo lleva el código (memory.py),
    # el modelo solo decide si ESTE mensaje muestra intención o no. SIEMPRE se inyecta (incluso
    # con contador=0): si esto solo apareciera cuando contador > 0, el contador nunca podría
    # pasar de 0 a 1 — el modelo jamás recibiría instrucción de llamar la tool la primera vez.
    system_volatil += (
        f"\n\n## Mensajes sin intención de compra"
        f"\nEste cliente lleva {contador_sin_intencion} mensaje(s) SEGUIDO(s) sin ninguna intención"
        " de compra ni de pedir información de productos (charla sin rumbo, temas ajenos al negocio)."
        "\nEvalúa ESTE mensaje: si TAMPOCO muestra intención de compra, DEBES llamar a la"
        " herramienta marcar_sin_intencion (incluso si el contador de arriba está en 0 — así se"
        " registra el primero). Su resultado te dice el conteo actualizado y si ya se bloqueó la"
        " conversación (al llegar a 3):"
        "\n- Si el conteo resultante es 1: NO menciones nada de strikes — en vez de eso, redirige"
        " ACTIVAMENTE al cliente hacia una compra: pregúntale qué se le antoja, recuérdale que el menú está en nuestro perfil de WhatsApp, o"
        " pregúntale en qué le puedes ayudar. El objetivo es darle una oportunidad clara de mostrar"
        " intención de compra antes de que un segundo mensaje sin intención cuente como strike visible."
        "\n- Si el conteo resultante es 2 y NO se bloqueó: avísale que se le aplicó un strike por"
        " infringir las políticas de uso del servicio (mensajes sin intención de compra) y que al"
        " 3er strike se le niega el servicio."
        "\n- Si SÍ se bloqueó (conteo 3): despídete indicando que se le aplicó el tercer strike, su"
        " conversación queda bloqueada por infringir las políticas de uso, y que para pedir más"
        f" adelante se comunique directamente a la sucursal al {telefono_sucursal}."
        "\nSi en cambio ESTE mensaje SÍ muestra intención de compra (pregunta por un producto,"
        " precio, menú, o quiere pedir), NO llames marcar_sin_intencion y atiéndelo con normalidad."
        "\nEXCEPCIÓN — un saludo simple (ej. 'hola', 'buenas tardes', 'buenas noches', 'qué tal')"
        " NUNCA cuenta como sin intención, aunque sea el único contenido del mensaje: es la forma"
        " normal de abrir la plática en WhatsApp antes de pedir. Ante un saludo, NO llames"
        " marcar_sin_intencion — respóndelo con normalidad y pregúntale en qué le ayudas."
        "\nMisma EXCEPCIÓN para una despedida simple (ej. 'gracias', 'ok gracias', 'hasta luego',"
        " 'nos vemos', 'bye', 'de nada'), sobre todo justo después de un pedido ya confirmado: es"
        " el cierre normal de la conversación, no cuenta como sin intención. NO llames"
        " marcar_sin_intencion — respóndela con algo breve y amable."
    )

    # Guía sobre indecisión — DISTINTO de "sin intención" de arriba: aquí el cliente SÍ
    # quiere comprar, solo que la charla no converge (esquiva la pregunta de cierre en vez
    # de contestarla). No bloquea, solo deja la charla en pausa. Igual que arriba, SIEMPRE
    # se inyecta (incluso con contador=0) para que el modelo pueda registrar el primer esquive.
    system_volatil += (
        f"\n\n## Indecisión / conversación que no converge"
        f"\nEste cliente lleva {contador_indecision} intercambio(s) SEGUIDO(s) esquivando la"
        " pregunta de cierre que le hiciste, en vez de contestarla."
        "\nEvalúa SOLO cuando tu ÚLTIMO mensaje en la conversación terminó en una pregunta de"
        " cierre concreta (qué sabor, domicilio o recoger, cómo paga, confirmar el pedido, etc.):"
        "\n- Si el mensaje del cliente SÍ responde esa pregunta (aunque cambie de opinión), o hace"
        " una pregunta de seguimiento que genuinamente acerca a una decisión de compra, NO llames"
        " marcar_indecision — es exploración normal, sigue el flujo con naturalidad."
        "\n- Si el mensaje del cliente ESQUIVA la pregunta — tema nuevo sin relación, un producto"
        " que ya le aclaraste que no existe, se contradice con algo que dijo antes (ej. 'ya no soy"
        " alérgico', cambia el número de personas o el presupuesto sin razón), o trivia sin intención"
        " real de cerrar — DEBES llamar marcar_indecision. Su resultado te dice el conteo"
        " actualizado y si ya toca dejar la conversación en stand-by (al llegar a 4)."
        "\n- Si tu último mensaje NO terminó en una pregunta de cierre (ej. es el inicio de la"
        " plática, ya diste un folio y el cliente no pidió nada nuevo, o lo mandaste al menú del perfil sin"
        " pedirle nada todavía), NO llames marcar_indecision."
        "\n- Si el resultado indica en_stand_by=true: despídete con calidez, algo como \"Veo que"
        " seguimos platicando pero no hemos cerrado nada 😅 lo dejamos en pausa por ahora,"
        " escríbeme cuando ya tengas claro qué se te antoja y con gusto seguimos 🍗\" — NO sigas"
        " ofreciendo más opciones ni contestando la tangente de ese mismo mensaje."
    )

    # Detectar si es el primer mensaje de la conversación (historial vacío)
    # para que el agente incluya la recomendación de políticas de uso en el saludo
    if not historial:
        system_volatil += (
            "\n\n## PRIMER_MENSAJE_CONVERSACION"
            "\nEste es el PRIMER mensaje de esta conversación. Sigue estrictamente las reglas"
            " de la sección 'Saludo inicial' e incluye al final de tu respuesta el recordatorio"
            " de leer las políticas de uso en nuestro perfil de WhatsApp (SIN ningún enlace)."
        )

    # Agregar contexto del cliente al system prompt si está registrado
    if cliente:
        nombre = cliente.get("name", "")
        direccion = cliente.get("address", "")
        referencia = cliente.get("reference", "")
        contexto_cliente = f"\n\n## Cliente actual\nEste cliente SÍ está registrado en Wings Kings."
        if nombre:
            contexto_cliente += f"\n- Nombre: {nombre}"
        if direccion:
            contexto_cliente += f"\n- Dirección registrada: {direccion}"
        colonia = cliente.get("colonia")
        if colonia:
            contexto_cliente += f"\n- Colonia registrada: {colonia}"
        elif direccion:
            colonia_detectada = await detectar_colonia_en_direccion(direccion)
            if colonia_detectada:
                contexto_cliente += f"\n- Colonia: {colonia_detectada} (detectada de la dirección, confírmala con el cliente)"
        if referencia:
            contexto_cliente += f"\n- Referencia: {referencia}"
        contexto_cliente += "\nTratalo por su nombre, salúdalo de vuelta si es la primera vez que escribe en la conversación."
        system_volatil += contexto_cliente
    else:
        system_volatil += "\n\n## Cliente actual\nEste cliente NO está registrado en Wings Kings. Atiéndelo con amabilidad, pero no asumas datos de dirección o preferencias previas."

    # Último pedido de una conversación anterior (el historial solo trae la conversación
    # actual — ver HISTORIAL_VENTANA_HORAS en memory.py). Se puede mencionar para que el
    # cliente se sienta reconocido, pero el agente NO conoce su estado real.
    if ultimo_pedido:
        system_volatil += (
            "\n\n## Último pedido del cliente (de una conversación anterior)"
            f"\n- Folio #{ultimo_pedido['folio']}, del {ultimo_pedido['fecha_texto']},"
            f" por ${ultimo_pedido['monto']:,.2f}"
            "\nEste pedido es de una conversación ANTERIOR, no de la actual. Puedes mencionarlo"
            " (folio y fecha) si el cliente pregunta por él o hace referencia a un pedido previo,"
            " pero NUNCA des su estatus: no sabes si está en preparación, en camino, entregado o"
            " cancelado, y NO debes suponerlo ni insinuarlo. Para cualquier detalle o seguimiento"
            " de ese folio (o de cualquier pedido anterior), indícale que se comunique directamente"
            f" a la sucursal al {telefono_sucursal}."
            "\nNo lo menciones por iniciativa propia si el cliente solo viene a hacer un pedido nuevo."
        )

    return system_estable, system_volatil, telefono_sucursal


# Tareas de impresión en curso (se guarda la referencia para que no las recoja el GC)
_impresiones_pendientes: set[asyncio.Task] = set()


def _programar_impresion(folio: int):
    """
    Lanza la impresión de la orden en segundo plano: la respuesta al cliente no espera
    a la impresora, y si la impresión falla solo queda en el log (ver imprimir_orden_cocina).
    """
    tarea = asyncio.create_task(imprimir_orden_cocina(folio))
    _impresiones_pendientes.add(tarea)
    tarea.add_done_callback(_impresiones_pendientes.discard)


async def ejecutar_herramienta(
    nombre: str, args: dict, client_id: int | None, telefono: str | None, chat_id: str | None = None
) -> dict:
    """
    Ejecuta la herramienta pedida por el modelo. client_id y telefono se inyectan del lado
    servidor. chat_id es el identificador de conversación de WhatsApp (el mismo que usa
    memory.py para historial/bloqueo — puede diferir de 'telefono', que es el número real
    del cliente resuelto para buscar en la BD de clientes).
    """
    if nombre == "registrar_pedido":
        resultado = await registrar_pedido(client_id=client_id, telefono=telefono, **args)
        # Folio nuevo → mandar la orden a cocina/barra. Un duplicado ya se imprimió antes.
        if resultado.get("ok") and resultado.get("folio") and not resultado.get("duplicado"):
            _programar_impresion(int(resultado["folio"]))
        return resultado
    if nombre == "compartir_datos_transferencia":
        ruta = os.path.join("knowledge", "transfer_data.jpeg")
        if not os.path.isfile(ruta):
            logger.error(f"compartir_datos_transferencia: no se encontró {ruta}")
            return {"ok": False, "error": "No se encontró la imagen de datos de transferencia."}
        return {"ok": True, "adjunto": ruta}
    if nombre == "registrar_cliente":
        return await registrar_cliente(telefono=telefono, **args)
    if nombre == "consultar_envio":
        return await consultar_tarifa_envio(args.get("colonia", ""))
    if nombre == "bloquear_cliente":
        if not chat_id:
            return {"ok": False, "error": "No se pudo determinar la conversación a bloquear."}
        motivo = args.get("motivo") or "Incumplimiento de políticas de uso"
        await bloquear_numero(chat_id, motivo)
        logger.warning(f"Número bloqueado por el agente ({chat_id}): {motivo}")
        return {"ok": True}
    if nombre == "marcar_sin_intencion":
        if not chat_id:
            return {"ok": False, "error": "No se pudo determinar la conversación."}
        conteo = await incrementar_contador_sin_intencion(chat_id)
        if conteo >= 3:
            motivo = "3 mensajes seguidos sin intención de compra"
            await bloquear_numero(chat_id, motivo)
            logger.warning(f"Número bloqueado automáticamente por 3 strikes ({chat_id})")
            return {"ok": True, "conteo": conteo, "bloqueado": True}
        logger.info(f"Strike sin intención de compra ({chat_id}): {conteo}/3")
        return {"ok": True, "conteo": conteo, "bloqueado": False}
    if nombre == "marcar_indecision":
        if not chat_id:
            return {"ok": False, "error": "No se pudo determinar la conversación."}
        conteo = await incrementar_contador_indecision(chat_id)
        if conteo >= 4:
            # No se bloquea (el cliente no violó ninguna política) — solo se deja en
            # stand-by y se reinicia el contador para no repetir el mensaje de pausa
            # en cada tangente nueva que mande después.
            await reiniciar_contador_indecision(chat_id)
            logger.info(f"Conversación dejada en stand-by por indecisión ({chat_id})")
            return {"ok": True, "conteo": conteo, "en_stand_by": True}
        logger.info(f"Esquive de cierre por indecisión ({chat_id}): {conteo}/4")
        return {"ok": True, "conteo": conteo, "en_stand_by": False}
    logger.warning(f"Herramienta desconocida solicitada: {nombre}")
    return {"ok": False, "error": f"Herramienta no soportada: {nombre}"}


# ════════════════════════════════════════════════════════════
# Guardrail anti-alucinación de folios
#
# Ningún modelo es 100% confiable en seguir "nunca inventes un folio" solo
# por instrucción de prompt (se confirmó con Haiku 4.5: le dio al cliente
# folios que nunca se insertaron en `ventas`). Esta validación es la última
# línea de defensa, a nivel de código: si el texto final menciona un folio
# que no vino de un INSERT real (`registrar_pedido` con ok=True) en este
# turno, ni de un folio ya confirmado antes en la misma conversación, la
# respuesta se descarta y se reemplaza por un mensaje seguro.
# ════════════════════════════════════════════════════════════

_PATRON_FOLIO = re.compile(r"folio[^\d]{0,20}(\d{4,7})", re.IGNORECASE | re.DOTALL)

MENSAJE_FOLIO_NO_VERIFICADO = (
    "Dame un momento para confirmar los datos exactos de tu pedido antes de darte el folio — "
    "en unos segundos te lo confirmo con el número correcto."
)


def extraer_folios_mencionados(texto: str) -> set[int]:
    """Extrae los números de folio que aparecen en un texto (patrón 'folio #NNNNN')."""
    return {int(m) for m in _PATRON_FOLIO.findall(texto or "")}


async def obtener_ultimo_pedido_previo(cliente: dict | None, historial: list[dict]) -> dict | None:
    """
    Último pedido del cliente por WhatsApp, solo si es de una conversación ANTERIOR
    (si su folio ya aparece en el historial actual, es de esta conversación y no aplica).
    """
    if not cliente or not cliente.get("id"):
        return None
    pedido = await obtener_ultimo_pedido_agente(cliente["id"])
    if not pedido or pedido["folio"] in folios_conocidos_en_historial(historial):
        return None
    return pedido


def folios_conocidos_en_historial(historial: list[dict]) -> set[int]:
    """
    Folios que el agente ya confirmó en turnos anteriores de esta conversación.
    Son de fiar porque, de aquí en adelante, todo folio que se le manda al
    cliente ya pasó por validar_folios_en_respuesta().
    """
    folios: set[int] = set()
    for msg in historial:
        if msg.get("role") == "assistant":
            folios |= extraer_folios_mencionados(msg.get("content", ""))
    return folios


def validar_folios_en_respuesta(texto: str, folios_reales_turno: set[int], folios_previos: set[int]) -> str:
    """
    Si el texto menciona un folio que no es ni uno recién obtenido de
    registrar_pedido en este turno, ni uno ya confirmado antes en la
    conversación, se considera una alucinación: se bloquea la respuesta.
    """
    mencionados = extraer_folios_mencionados(texto)
    conocidos = folios_reales_turno | folios_previos
    if mencionados and not mencionados.issubset(conocidos):
        logger.error(
            f"Folio no verificado en respuesta del modelo — mencionados={mencionados} "
            f"conocidos={conocidos}. Respuesta bloqueada: {texto!r}"
        )
        return MENSAJE_FOLIO_NO_VERIFICADO
    return texto
