"""Tres turnos consecutivos reales, elección inequívoca y paginación."""
from datetime import datetime, time

from backend.models.schedule import ProfessionalSchedule
from backend.services import appointment_service as svc
from tests.test_flujo_turno import Charla, TEL_CLAUDIO, consultorio, _turnos  # noqa: F401


def _fijar(monkeypatch):
    monkeypatch.setattr(svc, 'get_clinic_now', lambda: datetime(2026, 12, 3, 8))
    from backend.routers import bot_routes
    monkeypatch.setattr(bot_routes, 'get_clinic_now', svc.get_clinic_now)


def _tres_dias(db, prof):
    db.query(ProfessionalSchedule).filter(ProfessionalSchedule.professional_id == prof.id).delete()
    for wd in (2, 3):
        db.add(ProfessionalSchedule(professional_id=prof.id, weekday=wd,
                                    start_time=time(9), end_time=time(9, 30)))
    db.commit()


def test_son_los_primeros_tres_no_una_muestra_repartida(consultorio, silvestro, monkeypatch):
    _fijar(monkeypatch)
    r = svc.get_next_available_slots(consultorio, '2026-12-03', 'San Rafael', 'Extracción')
    assert [x['hora'] for x in r['next_slots']] == ['09:00', '09:30', '10:00']
    assert all(x['profesional'] == silvestro.full_name for x in r['next_slots'])


def test_completa_tres_cruzando_dias(consultorio, silvestro, monkeypatch):
    _fijar(monkeypatch)
    _tres_dias(consultorio, silvestro)
    r = svc.get_next_available_slots(consultorio, '2026-12-03', 'San Rafael', 'Extracción')
    assert [x['fecha'] for x in r['next_slots']] == ['2026-12-03', '2026-12-09', '2026-12-10']
    assert all(x['hora'] == '09:00' for x in r['next_slots'])


def _ofrecer(consultorio, paciente, monkeypatch):
    c = Charla(monkeypatch, TEL_CLAUDIO)
    c.dice('quiero sacarme una muela', intencion='sacar_turno', motivo='Extracción')
    c.dice('Para mí')
    t = c.dice('Sí')
    assert 'El próximo turno libre es' in t and '¿Te sirve?' in t
    return c


def test_elige_otro_dia_con_su_fecha_y_profesional(consultorio, paciente, silvestro, monkeypatch):
    _fijar(monkeypatch)
    _tres_dias(consultorio, silvestro)
    c = _ofrecer(consultorio, paciente, monkeypatch)
    assert len(c.opciones) == 4 and c.opciones[-1] == 'Ver más turnos'
    c.dice(c.opciones[1])
    (turno,) = _turnos(consultorio)
    assert turno.start_time == datetime(2026, 12, 9, 9)
    assert turno.professional_id == silvestro.id


def test_hora_repetida_no_reserva_sin_elegir_fecha(consultorio, paciente, silvestro, monkeypatch):
    _fijar(monkeypatch)
    _tres_dias(consultorio, silvestro)
    c = _ofrecer(consultorio, paciente, monkeypatch)
    t = c.dice('09:00')
    assert 'más de un día' in t
    assert not _turnos(consultorio)


def test_si_acepta_el_primero_sin_otras_preguntas(consultorio, paciente, monkeypatch):
    _fijar(monkeypatch)
    c = _ofrecer(consultorio, paciente, monkeypatch)
    t = c.dice('Sí')
    assert t.startswith('¡Listo')
    (turno,) = _turnos(consultorio)
    assert turno.start_time == datetime(2026, 12, 3, 9)


def test_ver_mas_no_repite_y_no_pregunta_fecha(consultorio, paciente, monkeypatch):
    _fijar(monkeypatch)
    c = _ofrecer(consultorio, paciente, monkeypatch)
    antes = c.opciones[:3]
    t = c.dice('Ver más turnos')
    assert c.opciones[:3] == ['10:30', '11:00', '11:30']
    assert not set(antes) & set(c.opciones[:3])
    assert '¿Qué día' not in t and not _turnos(consultorio)


def test_no_reserva_otro_dia_sin_que_acepte(consultorio, paciente, monkeypatch):
    _fijar(monkeypatch)
    c = Charla(monkeypatch, TEL_CLAUDIO)
    c.dice('quiero sacarme una muela el lunes 7/12 a las 09:00',
           intencion='sacar_turno', motivo='Extracción', dia='7/12', hora='09:00')
    c.dice('Para mí')
    t = c.dice('Sí')
    assert '¿Te sirve?' in t
    assert c.estado['turno']['oferta']['fecha'] != '2026-12-07'
    assert not _turnos(consultorio)
