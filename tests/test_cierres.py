"""Que "gracias" y "ok" cierren la conversación en vez de reabrirla.

N01, N02, N03 y N08 del plan de QA. Casos reales del 08/09/2026:

    bot:      Hola Marta, te recordamos tu turno el 09/09 a las 12:00...
    paciente: Ok
    bot:      ¿En qué puedo ayudarte hoy?

    paciente: Gracias!! Que tengas un lindo día!!! ☺️
    bot:      ¡De nada! 😊 Si necesitás algo más, no dudes en decírmelo...

Un acuse no es un pedido nuevo. Pero "gracias, ¿me pasás el alias?" sí lo es.
"""
import pytest

from backend.routers.whatsapp_router import es_solo_un_cierre


@pytest.mark.parametrize("mensaje", [
    "Gracias!!",
    "gracias",
    "Muchas gracias",
    "Ok",
    "ok",
    "okey",
    "Listo",
    "Perfecto",
    "Bárbaro",
    "Dale gracias",
    "👍",
    "🙏",
    "Gracias 😊",
    "graciasss",
    "Buenísimo!",
])
def test_reconoce_un_cierre(mensaje):
    assert es_solo_un_cierre(mensaje) is True, f"No lo tomó como cierre: {mensaje!r}"


@pytest.mark.parametrize("mensaje", [
    "Gracias, ¿me pasás el alias?",
    "Ok, y para el jueves tenés?",
    "gracias necesito otro turno",
    "listo, quiero cancelar el de mañana",
    "perfecto, cuanto sale?",
    "ok dale pero cambiame el horario",
])
def test_un_cierre_con_pedido_no_es_un_cierre(mensaje):
    assert es_solo_un_cierre(mensaje) is False, (
        f"Lo tomó como cierre y se iba a perder el pedido: {mensaje!r}"
    )


@pytest.mark.parametrize("mensaje", [
    "",
    "   ",
    "Hola",
    "Necesito un turno",
    "11:00",
    "Sí",
    # Un texto largo no es un acuse aunque empiece con "gracias".
    "Gracias por atenderme la vez pasada, la verdad que muy bien todo, "
    "quería contarte que sigo con la molestia en la muela de arriba",
])
def test_no_confunde_otras_cosas_con_un_cierre(mensaje):
    assert es_solo_un_cierre(mensaje) is False


# ── Aviso de demora (caso Kiara 16/09) ──────────────────────────────────────

from backend.routers.whatsapp_router import es_aviso_de_demora


@pytest.mark.parametrize("mensaje", [
    "Llegamos un poquito más tarde, pero vamos",
    "Buenos días!! Llegamos un poquito más tarde,pero vamos",
    "voy un poco tarde",
    "estamos en camino",
    "ya vamos",
    "me atrasé un toque",
])
def test_reconoce_aviso_de_demora(mensaje):
    assert es_aviso_de_demora(mensaje) is True, f"No lo tomó como demora: {mensaje!r}"


@pytest.mark.parametrize("mensaje", [
    "quiero un turno",
    "necesito cancelar",
    "llegamos tarde, ¿me podés cambiar el turno?",
    "Hola",
    "Ok",
])
def test_no_confunde_pedido_con_demora(mensaje):
    assert es_aviso_de_demora(mensaje) is False


def test_pasar_a_secretaria_no_da_telefono(monkeypatch):
    """30/11: el único teléfono es el mismo WhatsApp del bot. La salida deja
    el caso en la bandeja y nunca manda a llamar."""
    from bot.tools import appointment_tools as at

    class _R:
        status_code = 200

    llamadas = []
    monkeypatch.setattr(at.httpx, "post", lambda url, **kw: llamadas.append((url, kw)) or _R())
    r = at.indicar_llamar_consultorio("clinico", "le duele una muela")
    assert r.startswith("✅")
    assert llamadas and llamadas[0][0].endswith("/api/bot/derivar")
    assert at.FRASE_PASO_SECRETARIA in r
    assert "2604" not in r


# ── Simulación con IA real, 22/10: despedidas con fórmulas de cortesía ──────

import pytest as _pytest


@_pytest.mark.parametrize("texto", [
    "Gracias, quedo atento. ¡Nos vemos!", "Gracias! Ahí estaré. Saludos!",
    "Perfecto, muchas gracias. Nos vemos el lunes. ¡Saludos!", "Nos vemos!",
    "listo, gracias, ahi estaremos",
])
def test_despedidas_son_cierre(texto):
    from backend.routers.whatsapp_router import es_solo_un_cierre
    assert es_solo_un_cierre(texto)


@_pytest.mark.parametrize("texto", [
    "Hola, buenas tardes", "Gracias, quiero otro turno", "Gracias, ¿me pasás el alias?",
    "nos vemos el lunes, ¿a qué hora era?",
])
def test_saludos_o_pedidos_no_son_cierre(texto):
    from backend.routers.whatsapp_router import es_solo_un_cierre
    assert not es_solo_un_cierre(texto)
