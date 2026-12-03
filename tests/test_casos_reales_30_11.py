"""Chats reales del 25 al 30/11/2026 (sin nombres: el repo es público).

Lo que mostraron:
- "Llamá al consultorio al 2604-590071" es el mismo WhatsApp del bot; un
  paciente: "me salta que está apagado". No hay otro teléfono.
- "Tengo turno para el 2 de dic" → "¿Qué día lo tenías?" (ya lo dijo) y en el
  mismo minuto "no lo identifico, llamá". Dos respuestas contradictorias.
- "Buen dia" buscado como obra social.
- "Hoy tengo colocación de brackets" tratado como pedido de turno nuevo.
- Un aviso de "no puedo ver imágenes" frío, que mandaba a "la clínica".

Ahora: todo lo que el bot no resuelve pasa a la bandeja "Necesita atención"
del panel y la secretaria contesta por el mismo chat desde WhatsApp Web.
"""
import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.models.chat_session import ChatMessage, MessageRole
from backend.models.derivacion import Derivacion, EstadoDerivacion, MotivoDerivacion
from backend.routers import whatsapp_router as er
from backend.services.derivaciones import crear_derivacion, pendientes
from bot import flujo_turno
from tests.test_flujo_turno import (  # noqa: F401  (fixtures)
    Charla, TEL_CLAUDIO, TEL_NUEVO, consultorio,
)

JID = "5492605550997@s.whatsapp.net"


# ── Guion: "ya tenía turno" sin repreguntar ni mandar a llamar ──────────────

def test_dijo_el_dia_y_no_esta_cargado_pasa_a_la_secretaria_en_una_sola_respuesta(consultorio, monkeypatch):
    """Caso real: "Tengo turno para el 2 de dic / necesito reprogramar al menos una semana"."""
    c = Charla(monkeypatch, TEL_NUEVO)
    t = c.dice("Tengo turno para el 2 de dic. Necesito reprogramar al menos una semana",
               intencion="reprogramar_turno", dia="2 de dic")
    assert "¿Qué día" not in t, "Ya dijo el día: no se le vuelve a preguntar"
    assert "nombre y apellido" in t
    t = c.dice("Ana Gómez", nombre="Ana", apellido="Gómez")
    assert "le paso tu consulta a la secretaria" in t
    assert "2 de dic" in t
    assert "2604" not in t and "llam" not in t.lower()


def test_no_dijo_el_dia_se_pregunta_una_vez_y_despues_pasa(consultorio, monkeypatch):
    c = Charla(monkeypatch, TEL_NUEVO)
    t = c.dice("ya tenía turno", intencion="ya_tengo_turno")
    assert "¿Qué día y a qué hora" in t
    t = c.dice("el 01/12 a las 11", dia="01/12", hora="11:00")
    assert "nombre y apellido" in t
    t = c.dice("Ana Gómez")
    assert "le paso tu consulta a la secretaria" in t and "01/12" in t


def test_hoy_tengo_colocacion_no_es_un_pedido_nuevo(consultorio, monkeypatch):
    """Caso real: "Hoy tengo colocación de brackets" → "¿para qué querés el turno?"."""
    c = Charla(monkeypatch, TEL_NUEVO)
    t = c.dice("Hoy tengo colocación de brackets a las 10:30", dia="hoy", hora="10:30")
    assert "para qué" not in t.lower()
    assert "nombre y apellido" in t


@pytest.mark.parametrize("dicho,esperado_mes,esperado_dia", [
    ("2 de dic", 12, 2), ("1 de dic.", 12, 1), ("el 15 de sept", 9, 15), ("01/12", 12, 1),
])
def test_fechas_abreviadas(dicho, esperado_mes, esperado_dia):
    iso = flujo_turno._fecha_iso(dicho)
    assert iso and int(iso[5:7]) == esperado_mes and int(iso[8:10]) == esperado_dia


def test_martes_no_se_lee_como_marzo():
    assert flujo_turno._fecha_iso("el 10 martes")[5:7] != "03"


# ── Saludos ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("texto", ["Buen dia", "Hola buen día", "buenas", "Buenas tardes!", "Hola"])
def test_saludos(texto):
    assert flujo_turno.es_solo_saludo(texto)


@pytest.mark.parametrize("texto", ["bueno", "Bueno dale", "hola, quiero un turno", "Si buen día"])
def test_no_son_solo_saludo(texto):
    assert not flujo_turno.es_solo_saludo(texto)


def test_saludo_con_pedido_a_medias_retoma_sin_buscar_obra_social(consultorio, monkeypatch):
    c = Charla(monkeypatch, TEL_NUEVO)
    c.dice("quiero un turno", intencion="sacar_turno")
    t = c.dice("Buen dia")
    assert "Sigamos con tu turno" in t
    assert "No trabajamos" not in t and "obra social o particular" in t


def _router(monkeypatch, db, chat_falso=None):
    enviados = []

    async def enviar(jid, texto, *a, **k):
        enviados.append(texto)
        return True

    llamadas = []

    def chat_no_deberia(*a, **k):
        llamadas.append(a)
        return "respuesta de la IA", None, {}

    monkeypatch.setattr(er, "chat", chat_falso or chat_no_deberia)
    monkeypatch.setattr(er, "_responder", enviar)
    monkeypatch.setattr(er, "send_whatsapp_message", enviar)
    monkeypatch.setattr(er, "resolver_loop", lambda *a: (None, None, None))
    monkeypatch.setattr(er, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    return enviados, llamadas


def test_buen_dia_sin_pedido_se_contesta_por_codigo(db, monkeypatch):
    """Caso real: "Buen dia" → "No trabajamos con una obra social que empiece así"."""
    enviados, llamadas = _router(monkeypatch, db)
    asyncio.run(er.handle_text_message(JID, "Buen dia"))
    assert not llamadas, "Un saludo no tiene que llegar a la IA"
    assert "sacar, confirmar, cambiar o cancelar un turno" in enviados[-1]
    assert "obra social que" not in enviados[-1]


# ── Bandeja: toda salida deja un caso ───────────────────────────────────────

def test_el_paso_a_la_secretaria_deja_el_caso_en_la_bandeja(db, monkeypatch):
    def chat_falso(text, history, phone, estado):
        return flujo_turno._texto_llamar("No lo veo cargado."), None, {}

    enviados, _ = _router(monkeypatch, db, chat_falso)
    asyncio.run(er.handle_text_message(JID, "tengo turno el 2 de dic y lo quiero cambiar"))
    casos = pendientes(db)
    assert len(casos) == 1
    assert "2 de dic" in casos[0].resumen
    assert casos[0].motivo == MotivoDerivacion.identidad
    assert "le paso tu consulta a la secretaria" in enviados[-1]


def test_si_ya_estaba_pasado_no_repite_el_parrafo(db, monkeypatch):
    crear_derivacion(db, JID, MotivoDerivacion.otro, "Caso anterior")
    caso = pendientes(db)[0]
    caso.created_at = datetime.utcnow() - timedelta(minutes=10)
    db.commit()

    def chat_falso(text, history, phone, estado):
        return flujo_turno._texto_llamar(), None, {}

    enviados, _ = _router(monkeypatch, db, chat_falso)
    asyncio.run(er.handle_text_message(JID, "¿me contestan?"))
    assert not enviados, "El pase sigue abierto: el bot no debe volver a intervenir"
    assert len(pendientes(db)) == 1


def test_pedir_una_persona_deja_caso_y_no_da_telefono(db, monkeypatch):
    enviados, llamadas = _router(monkeypatch, db)
    asyncio.run(er.handle_text_message(JID, "quiero hablar con una persona"))
    assert not llamadas
    assert "2604" not in enviados[-1] and "secretaria" in enviados[-1]
    assert pendientes(db)[0].motivo == MotivoDerivacion.pedido_de_persona


# ── Archivos ─────────────────────────────────────────────────────────────────

def test_foto_avisa_una_vez_y_queda_en_la_bandeja(db, monkeypatch):
    enviados, _ = _router(monkeypatch, db)
    asyncio.run(er._avisar_archivo(JID, "image", ""))
    asyncio.run(er._avisar_archivo(JID, "image", "mi orden"))
    assert enviados == [er.AVISO_ARCHIVO], "El aviso sale una sola vez"
    assert "no puedo ver fotos" in er.AVISO_ARCHIVO and "2604" not in er.AVISO_ARCHIVO
    casos = pendientes(db)
    assert len(casos) == 1 and "mi orden" in casos[0].resumen


def test_foto_en_chat_que_atiende_la_secretaria_no_avisa(db, monkeypatch):
    enviados, _ = _router(monkeypatch, db)
    sesion = er.get_or_create_session(db, JID)
    er.marcar_gestion_humana(db, sesion.id)
    asyncio.run(er._avisar_archivo(JID, "document", ""))
    assert enviados == []
    assert len(pendientes(db)) == 1


# ── Panel: tomar y devolver al bot ──────────────────────────────────────────

@pytest.fixture
def panel(db, monkeypatch):
    from backend.main import app
    from backend.security import require_clinic
    app.dependency_overrides[require_clinic] = lambda: None
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.pop(require_clinic, None)


def test_tomar_calla_al_bot_y_listo_lo_devuelve(db, panel):
    sesion = er.get_or_create_session(db, JID)
    sesion.context_data = '{"turno": {"activo": true}}'
    db.commit()
    caso = crear_derivacion(db, JID, MotivoDerivacion.identidad, "Turno del 2/12 no cargado")

    filas = panel.get("/api/clinic/derivaciones").json()
    assert filas[0]["bot_pausado_hasta"] is None and filas[0]["respondida_en_whatsapp"] is False

    assert panel.post(f"/api/clinic/derivaciones/{caso.id}/tomar", json={}).status_code == 200
    db.refresh(sesion)
    assert sesion.paused_until and sesion.paused_until > datetime.utcnow()
    assert panel.get("/api/clinic/derivaciones").json()[0]["bot_pausado_hasta"]

    er.marcar_gestion_humana(db, sesion.id)
    assert panel.get("/api/clinic/derivaciones").json()[0]["respondida_en_whatsapp"] is True

    assert panel.post(f"/api/clinic/derivaciones/{caso.id}/resolver",
                      json={"por": "recepcion"}).status_code == 200
    db.expire_all()
    assert sesion.paused_until is None and sesion.context_data is None
    assert db.query(Derivacion).first().estado == EstadoDerivacion.resuelta


# ── Turno cargado sin teléfono: se busca por día y nombre (Claudio 30/11) ───

from tests.test_pedido_unificado_24_11 import (  # noqa: E402,F401
    _dia, _turno_existente, clinica_completa,
)


def _turno_sin_telefono(db, monkeypatch):
    """Como los que la secretaria carga desde la agenda de papel."""
    turno = _turno_existente(db, monkeypatch)
    turno.patient.phone = None
    db.commit()
    return turno


def test_turno_sin_telefono_se_encuentra_por_nombre_y_se_asocia(clinica_completa, paciente, monkeypatch):
    turno = _turno_sin_telefono(clinica_completa, monkeypatch)
    c = Charla(monkeypatch, TEL_NUEVO)
    t = c.dice(f"tengo turno el {_dia(turno)}", intencion="ya_tengo_turno", dia=_dia(turno))
    assert "nombre y apellido" in t
    assert "Luna" not in t, "El bot nunca dice el nombre de nadie antes de que lo diga el paciente"
    t = c.dice("Claudio Luna")
    assert "encontré el turno" in t and turno.start_time.strftime("%H:%M") in t
    clinica_completa.expire_all()
    assert turno.patient.phone, "Queda el número cargado en la ficha"
    t = c.dice(flujo_turno.BOTON_CONFIRMO)
    assert "Queda confirmado" in t


def test_turno_sin_telefono_se_puede_cancelar(clinica_completa, paciente, monkeypatch):
    turno = _turno_sin_telefono(clinica_completa, monkeypatch)
    c = Charla(monkeypatch, TEL_NUEVO)
    c.dice(f"quiero cancelar mi turno del {_dia(turno)}", intencion="cancelar_turno", dia=_dia(turno))
    t = c.dice("Luna Claudio", nombre="Claudio", apellido="Luna")
    assert "¿Confirmás que cancelo" in t
    t = c.dice(flujo_turno.BOTON_CANCELAR_SI)
    assert "cancelé el turno" in t


def test_nombre_que_no_coincide_pasa_a_la_secretaria(clinica_completa, paciente, monkeypatch):
    turno = _turno_sin_telefono(clinica_completa, monkeypatch)
    c = Charla(monkeypatch, TEL_NUEVO)
    c.dice(f"tengo turno el {_dia(turno)}", intencion="ya_tengo_turno", dia=_dia(turno))
    t = c.dice("Ana Gómez", nombre="Ana", apellido="Gómez")
    assert "le paso tu consulta a la secretaria" in t
    clinica_completa.expire_all()
    assert turno.patient.phone is None


def test_ficha_con_otro_telefono_no_se_toca(clinica_completa, paciente, monkeypatch):
    turno = _turno_existente(clinica_completa, monkeypatch)
    c = Charla(monkeypatch, TEL_NUEVO)
    c.dice(f"tengo turno el {_dia(turno)}", intencion="ya_tengo_turno", dia=_dia(turno))
    t = c.dice("Claudio Luna")
    assert "le paso tu consulta a la secretaria" in t and "encontré" not in t
    clinica_completa.expire_all()
    assert turno.patient.phone == "+5492604590071"


# ── Prueba de Claudio 30/11 12:26: precio de arreglos ───────────────────────

@pytest.mark.parametrize("texto", [
    "¡Buen día! 😊 Te paso tu consulta a la secretaria y te responde por este mismo chat con los precios de los arreglos.",
    "Se lo paso a la secretaria, que te contesta por acá.",
    "La secretaria te responde por este mismo chat.",
    "Ya le pasé tu consulta a la secretaria 😊",
])
def test_cualquier_promesa_de_pase_se_reconoce(texto):
    assert er.es_paso_a_secretaria(texto)


@pytest.mark.parametrize("texto", [
    "¿Tenés obra social o es particular?",
    "Los turnos los da la secretaria del consultorio en horario de atención.",
])
def test_lo_demas_no_es_pase(texto):
    assert not er.es_paso_a_secretaria(texto)


def test_precio_contestado_por_la_ia_deja_caso_en_la_bandeja(db, monkeypatch):
    def chat_falso(text, history, phone, estado):
        return ("¡Buen día! 😊 Te paso tu consulta a la secretaria y te responde por este "
                "mismo chat con los precios de los arreglos."), None, {}

    _router(monkeypatch, db, chat_falso)
    asyncio.run(er.handle_text_message(JID, "Hola quiero saber el precio de los arreglos"))
    casos = pendientes(db)
    assert len(casos) == 1 and casos[0].motivo == MotivoDerivacion.dato_faltante
    assert "precio de los arreglos" in casos[0].resumen


def test_tomar_un_caso_sin_conversacion_igual_calla_al_bot(db, panel):
    caso = crear_derivacion(db, "5492605550888@s.whatsapp.net", MotivoDerivacion.otro, "Mandó una foto")
    r = panel.post(f"/api/clinic/derivaciones/{caso.id}/tomar", json={})
    assert r.status_code == 200 and r.json()["bot_pausado_hasta"]
