"""Profesional, franja y comienzos a :00/:30, también para turnos existentes."""
import asyncio
from datetime import datetime, time

import pytest
from fastapi import HTTPException

from backend.models.appointment import Appointment, AppointmentChannel, AppointmentStatus
from backend.models.schedule import ProfessionalSchedule
from backend.routers.bot_routes import (
    bot_turno_del_dia, BotTurnoDelDiaRequest, bot_confirm_appointment, BotConfirmRequest,
)
from backend.schemas.schemas import BotCancelRequest
from backend.services import appointment_service as svc
from bot import flujo_turno
from bot.tools.appointment_tools import tomar_opciones_ofrecidas
from tests.test_flujo_turno import consultorio  # noqa: F401


def _turno(db, paciente, profesional, when):
    a = Appointment(patient_id=paciente.id, professional_id=profesional.id,
                    start_time=when, duration_minutes=30, reason="Control",
                    insurance_name="Particular", location="San Rafael",
                    channel=AppointmentChannel.web, status=AppointmentStatus.pending)
    db.add(a)
    db.commit()
    return a


@pytest.mark.parametrize("hora", ["17:40", "17:30"])
def test_no_asocia_murad_un_jueves(consultorio, paciente, murad, monkeypatch, hora):
    monkeypatch.setattr(svc, "get_clinic_now", lambda: datetime(2026, 12, 3, 8))
    paciente.phone = None
    a = _turno(consultorio, paciente, murad, datetime.fromisoformat("2026-12-03T" + hora))
    r = bot_turno_del_dia(BotTurnoDelDiaRequest(
        fecha="2026-12-03", nombre=f"{paciente.first_name} {paciente.last_name}",
        requester_phone="+5492605550997"), consultorio)
    assert r == {"estado": "requiere_revision"}
    consultorio.refresh(paciente)
    consultorio.refresh(a)
    assert paciente.phone is None and a.status == AppointmentStatus.pending


@pytest.mark.parametrize("prof,hora,aceptar", [
    ("murad", "17:30", False), ("silvestro", "17:40", False),
    ("silvestro", "17:30", True),
])
def test_confirmar_revalida_profesional_y_horario(consultorio, paciente, murad, silvestro,
                                                monkeypatch, prof, hora, aceptar):
    monkeypatch.setattr(svc, "get_clinic_now", lambda: datetime(2026, 12, 3, 8))
    from backend.routers import bot_routes
    monkeypatch.setattr(bot_routes, "get_clinic_now", svc.get_clinic_now)
    a = _turno(consultorio, paciente, murad if prof == "murad" else silvestro,
               datetime.fromisoformat("2026-12-03T" + hora))
    data = BotConfirmRequest(appointment_id=a.id, requester_phone=paciente.phone,
                             expected_start_time=a.start_time,
                             expected_professional=a.professional.full_name)
    if aceptar:
        assert bot_confirm_appointment(data, consultorio)["status"] == "ok"
        assert a.status == AppointmentStatus.confirmed
    else:
        with pytest.raises(HTTPException) as exc:
            bot_confirm_appointment(data, consultorio)
        assert exc.value.status_code == 409
        assert a.status == AppointmentStatus.pending


@pytest.mark.parametrize("minuto", [10, 15, 20, 40, 45])
def test_alta_y_reprogramacion_rechazan_minutos_fuera_de_grilla(db, minuto):
    assert "media" in svc.motivo_no_agendable(
        db, datetime(2026, 12, 3, 17, minuto), 30, "San Rafael", "Particular")


def test_sin_grilla_no_se_asume_horario_clinica(db, clinica, murad):
    assert not svc._atiende_en(db, murad, datetime(2026, 12, 3, 17, 30), 30)


def test_duracion_20_no_genera_1740(consultorio, silvestro, monkeypatch):
    monkeypatch.setattr(svc, "get_clinic_now", lambda: datetime(2026, 12, 3, 8))
    monkeypatch.setattr(svc, "duracion_para_motivo", lambda *a: 20)
    r = svc.get_available_slots(consultorio, "2026-12-03", "San Rafael", "Extracción",
                                profesional_pedido=silvestro.full_name)
    assert r["available_slots"] and all(h.endswith((":00", ":30")) for h in r["available_slots"])


def test_franja_entre_dos_profesionales_no_inventa_slot(db, clinica, silvestro, murad, monkeypatch):
    # La unión cubre 9-10 pero ninguno puede atender 9:30-10:00 completo.
    db.add_all([
        ProfessionalSchedule(professional_id=silvestro.id, weekday=3,
                             start_time=time(9), end_time=time(9, 40)),
        ProfessionalSchedule(professional_id=murad.id, weekday=3,
                             start_time=time(9, 40), end_time=time(10)),
    ])
    db.commit()
    monkeypatch.setattr(svc, "get_clinic_now", lambda: datetime(2026, 12, 3, 8))
    monkeypatch.setattr(svc, "find_professionals_for_reason", lambda *a: [silvestro, murad])
    r = svc.get_available_slots(db, "2026-12-03", "San Rafael", "Control")
    assert "09:30" not in r["available_slots"]


def test_horarios_envian_lista_tocable_sin_pedir_numero(monkeypatch):
    from backend.routers import whatsapp_router
    enviadas = []
    async def lista(jid, texto, opciones, **kw):
        enviadas.append((texto, opciones, kw))
        return True
    monkeypatch.setattr(whatsapp_router, "send_whatsapp_list", lista)
    t = {"oferta": {"fecha": "2026-12-16", "fecha_texto": "miércoles 16 de diciembre",
                    "profesional": "Dr. Ejemplo", "slots": ["10:30", "11:00", "11:30", "12:00"]}}
    flujo_turno._botones_horarios(t)
    texto = flujo_turno._pocos_o_elegir(t)
    asyncio.run(whatsapp_router._responder("5492605550997", texto, tomar_opciones_ofrecidas()))
    assert len(enviadas) == 1
    cuerpo, opciones, kw = enviadas[0]
    assert kw["boton"] == "Ver horarios"
    assert opciones == ["10:30", "11:00", "11:30", "12:00", flujo_turno.BOTON_OTRO_DIA]
    assert "número" not in cuerpo and "1️⃣" not in cuerpo


@pytest.mark.parametrize("weekday,permitido,rango", [
    (0, True, (750, 1440)), (1, True, (1080, 1440)),
    (2, True, (1080, 1440)), (3, False, None),
])
def test_cada_alternativa_conserva_su_franja(weekday, permitido, rango):
    ok, texto = svc.preferencia_del_dia(
        "algún lunes por la tarde o martes, miércoles después de las 18 hs", weekday)
    assert ok == permitido
    assert svc.interpretar_preferencia(texto) == rango


def test_no_ofrece_manana_a_quien_pidio_lunes_tarde_o_miercoles_despues_18(
        consultorio, silvestro, monkeypatch):
    monkeypatch.setattr(svc, "get_clinic_now", lambda: datetime(2026, 12, 3, 8))
    r = svc.get_available_slots(consultorio, "2026-12-07", "San Rafael", "Extracción",
        preferencia_horaria="lunes por la tarde o martes, miércoles después de las 18 hs",
        profesional_pedido=silvestro.full_name)
    assert not r["available_slots"], "No atiende en ninguna de las alternativas: no inventar otra"


def test_secretaria_no_pierde_control_cuando_vence_pausa(db, monkeypatch):
    from datetime import timedelta
    from backend.routers import whatsapp_router as er
    from backend.routers.clinic.clinic_routes import resolver_derivacion
    from backend.services.derivaciones import pendientes
    from tests.test_casos_reales_30_11 import _router
    jid = "5492605550997@s.whatsapp.net"
    enviados, llamadas = _router(monkeypatch, db)
    asyncio.run(er._pausar_por_intervencion_humana(jid, "Venite hoy y lo resolvemos"))
    sesion = er.get_or_create_session(db, jid)
    sesion.paused_until = datetime.utcnow() - timedelta(hours=10)
    db.commit()
    asyncio.run(er.handle_text_message(jid, "gracias"))
    asyncio.run(er.handle_text_message(jid, "reset"))
    assert not enviados and not llamadas
    assert er.bot_silenciado(jid)
    caso = pendientes(db)[0]
    resolver_derivacion(caso.id, {"devolver_al_bot": True}, db)
    assert not er.bot_silenciado(jid)
    assert not er.gestion_humana_reciente(db, sesion.id)


def test_busca_fecha_anterior_no_la_fecha_nueva(consultorio, monkeypatch):
    from tests.test_flujo_turno import Charla, TEL_NUEVO
    c = Charla(monkeypatch, TEL_NUEVO)
    t = c.dice("reagendame el turno de mi novio de mañana para la semana q viene",
               intencion="reprogramar_turno", dia="la semana que viene")
    assert "nombre y apellido" in t
    p = c.estado[flujo_turno.CLAVE_PREVIO]
    assert p["dia_dicho"] == "mañana"
    assert p["dia_nuevo"] == "la semana que viene"


@pytest.mark.parametrize("mensaje", [
    "Ya tengo los estudios que pidió la doctora y necesito turno para empezar el tratamiento",
    "Ya puedo tomarme las medidas para la dentadura por PAMI, necesito un turno",
])
def test_continuidad_clinica_va_a_secretaria_sin_inventar_procedimiento(consultorio, monkeypatch, mensaje):
    from tests.test_flujo_turno import Charla, TEL_NUEVO
    c = Charla(monkeypatch, TEL_NUEVO)
    t = c.dice(mensaje, intencion="sacar_turno", motivo="Prótesis")
    assert "secretaria" in t and "obra social o particular" not in t
    assert "no hace falta sacar turno" not in t


def test_consulta_general_no_presenta_turno_invalido_como_confirmado(monkeypatch):
    from bot.tools import appointment_tools as tools
    class Respuesta:
        def raise_for_status(self):
            pass
        def json(self):
            return {"patient": "Persona de prueba", "appointments": [
                {"requiere_revision": True, "date": "2026-12-03 17:40:00"}]}
    monkeypatch.setattr(tools.httpx, "post", lambda *a, **k: Respuesta())
    texto = tools.consultar_mis_turnos()
    assert "secretaria" in texto and "17:40" not in texto
