"""Las 6 pruebas que Claudio hace por WhatsApp, con la IA real entendiendo cada
mensaje (solo `-m conversacion` y con OPENAI_API_KEY; centavos). Se corren
antes de pedirle una prueba: si acá no sale bien, no se le pide nada."""
import os

import pytest

from bot import ai_agent, flujo_turno
from tests.test_flujo_turno import TEL_CLAUDIO, _turnos, consultorio  # noqa: F401
from tests.test_pedido_unificado_24_11 import clinica_completa  # noqa: F401

pytestmark = [pytest.mark.conversacion,
              pytest.mark.skipif(not os.getenv("OPENAI_API_KEY"), reason="Sin OPENAI_API_KEY")]


class Real:
    def __init__(self):
        self.history, self.estado, self.opciones, self.log = [], {}, [], []

    def dice(self, m):
        texto, op, self.estado = ai_agent.chat(m, self.history, TEL_CLAUDIO, self.estado)
        self.estado.pop("_guion", None)
        self.history += [{"role": "user", "content": m}, {"role": "assistant", "content": texto}]
        self.opciones = (op or {}).get("opciones") or []
        self.log.append(f"P: {m}\nB: {texto}  {self.opciones}")
        return texto

    def toca(self, pred):
        return self.dice(next(o for o in self.opciones if pred(o)))


def _ver(c):
    print("\n" + "\n".join(c.log))


def test_1_protesis(clinica_completa, paciente):
    c = Real()
    t = c.dice("Hola, quiero un turno"); assert "para vos, Claudio" in t
    t = c.dice("Para mí"); assert "particular" in t.lower()
    t = c.dice("Sí"); assert "¿Para qué sería el turno?" in t
    t = c.dice("para hacerme una prótesis"); assert "Silvestro" in t, t
    t = c.dice("prefiero a la tarde"); assert "Silvestro" in t
    t = c.toca(lambda o: ":" in o); _ver(c)
    assert t.startswith("¡Listo, Claudio!")
    (turno,) = _turnos(clinica_completa)
    assert turno.reason == "Prótesis" and turno.duration_minutes == 30


def test_2_ortodoncia_osep_a_particular(clinica_completa, paciente):
    from backend.models.insurance import Insurance
    if not clinica_completa.query(Insurance).filter(Insurance.name == "OSEP").first():
        clinica_completa.add(Insurance(name="OSEP", is_active=True))
        clinica_completa.commit()
    c = Real()
    c.dice("Hola, se me soltó un alambre de los aparatos, quiero turno con la doctora. Tengo OSEP")
    for _ in range(4):
        if flujo_turno.BOTON_SEGUNDA in c.opciones:
            c.toca(lambda o: o == flujo_turno.BOTON_SEGUNDA)
        elif "Para mí" in c.opciones:
            c.dice("Para mí")
        elif "Sí" in c.opciones:
            c.dice("Sí")
        else:
            break
    t = c.dice("hacelo sin obra social")
    assert "llamá" not in t.lower() and "Murad" in t, t
    t = c.toca(lambda o: ":" in o); _ver(c)
    assert t.startswith("¡Listo")
    (turno,) = _turnos(clinica_completa)
    assert turno.insurance_name == "Particular" and "Murad" in turno.professional.full_name


def test_3_firma_hc(clinica_completa, paciente):
    c = Real()
    t = c.dice("Hola, tengo que ir a firmar la historia clínica de la prótesis, ¿cuándo puedo pasar?")
    assert "no hace falta sacar turno" in t
    t = c.dice("¿puedo ir el miércoles a la mañana?"); _ver(c)
    assert "obra social" not in t.lower() and "para qué" not in t.lower()
    assert _turnos(clinica_completa) == []


def test_3_firma_hc_todo_pegado(clinica_completa, paciente):
    c = Real()
    t = c.dice("reset\nHola, tengo que ir a firmar la historia clínica de la prótesis, ¿cuándo puedo pasar?\n"
               "¿puedo ir el miércoles a la mañana?"); _ver(c)
    assert "no hace falta sacar turno" in t


def _sacar_turno(db):
    c = Real()
    c.dice("Hola, quiero un turno"); c.dice("Para mí"); c.dice("Sí")
    c.dice("para sacarme una muela"); c.toca(lambda o: ":" in o)
    (turno,) = _turnos(db)
    return turno


def test_4_ya_tenia_turno_y_lo_cambia(clinica_completa, paciente):
    turno = _sacar_turno(clinica_completa)
    antes = turno.start_time
    from backend.services.appointment_service import fecha_en_palabras
    dia = fecha_en_palabras(antes.date()).split(" de 20")[0]      # "miércoles 25 de noviembre"
    c = Real()
    t = c.dice("Hola, ya tenía turno"); assert "qué día" in t.lower(), t
    t = c.dice(f"el {dia}"); assert "encontré el turno" in t, t
    t = c.toca(lambda o: o == flujo_turno.BOTON_CAMBIAR)
    t = c.toca(lambda o: ":" in o and o != antes.strftime("%H:%M")); _ver(c)
    assert "Te pasé el turno" in t
    (movido,) = _turnos(clinica_completa)
    assert movido.id == turno.id and movido.start_time != antes


def test_4_ya_tenia_turno_dia_equivocado_y_pegado(clinica_completa, paciente):
    turno = _sacar_turno(clinica_completa)
    c = Real()
    t = c.dice("reset\nHola, ya tenía turno\nel 15 de diciembre")
    assert "El único que tenés" in t and "llam" not in t.lower(), t
    t = c.dice("Sí"); _ver(c)
    assert "encontré el turno" in t


def test_5_dia_que_no_existe(clinica_completa, paciente):
    c = Real()
    t = c.dice("Hola, mi turno del 15 de diciembre")
    assert "nombre y apellido" in t
    t = c.dice("Claudio Luna")
    assert "le paso tu consulta a la secretaria" in t and "2604" not in t
    t = c.dice("sí, el 15 de diciembre"); _ver(c)
    assert "secretaria" in t and "para vos" not in t and _turnos(clinica_completa) == []


def test_6_pedido_trabado(clinica_completa, paciente):
    c = Real()
    c.dice("quiero un turno"); c.dice("mmm")
    t = c.dice("Hola, quiero un turno"); _ver(c)
    assert "llam" not in t.lower() and not t.startswith("Perdón")


def test_7_elige_por_numero(clinica_completa, paciente):
    c = Real()
    c.dice("Hola, quiero un turno para mí"); c.dice("Sí")
    c.dice("para sacarme una muela")
    slots = c.estado["turno"]["oferta"]["slots"]
    t = c.dice("3"); _ver(c)
    assert t.startswith("¡Listo") and slots[2] in t, t


# ── Chats reales del 27-30/11 (sin nombres) ─────────────────────────────────

def test_8_reprogramar_turno_no_cargado_pasa_a_secretaria(clinica_completa, paciente):
    c = Real()
    t = c.dice("Buen día quería saber si puedo reprogramar mi turno con el dr silvestro. "
               "Tengo turno para el 2 de dic. Necesito reprogramar al menos una semana")
    assert "nombre y apellido" in t and "¿Qué día" not in t
    t = c.dice("Ana Gómez"); _ver(c)
    assert "le paso tu consulta a la secretaria" in t
    assert "2604" not in t and _turnos(clinica_completa) == []


def test_9_hoy_tengo_colocacion_no_es_turno_nuevo(clinica_completa, paciente):
    c = Real()
    t = c.dice("Hoy tengo colocación de brackets a las 10:30"); _ver(c)
    assert "para qué" not in t.lower() and "nombre y apellido" in t
    assert _turnos(clinica_completa) == []


def test_10_saludo_en_medio_del_pedido_no_es_obra_social(clinica_completa, paciente):
    c = Real()
    c.dice("Hola, quiero un turno"); c.dice("Para mí")
    t = c.dice("Buen dia"); _ver(c)
    assert "No trabajamos" not in t and "Sigamos con tu turno" in t


def test_11_turno_cargado_sin_telefono(clinica_completa, paciente):
    """Lo cargó la secretaria sin teléfono: se busca por día y nombre."""
    from tests.test_pedido_unificado_24_11 import _dia
    c0 = Real()
    c0.dice("Hola, quiero un turno"); c0.dice("Para mí"); c0.dice("Sí")
    c0.dice("para sacarme una muela"); c0.dice("1")
    (turno,) = _turnos(clinica_completa)
    turno.patient.phone = None
    clinica_completa.commit()
    import tests.test_pruebas_claudio_ia_real as m
    viejo = m.TEL_CLAUDIO
    m.TEL_CLAUDIO = "5492605550123"
    try:
        c = Real()
        t = c.dice(f"Hola, tengo turno el {_dia(turno)} a las {turno.start_time.strftime('%H:%M')} y lo quiero cancelar")
        assert "nombre y apellido" in t
        t = c.dice("Claudio Luna"); _ver(c)
        assert "cancelo" in t.lower()
    finally:
        m.TEL_CLAUDIO = viejo


def test_12_profesional_fuera_de_su_dia_no_se_confirma(clinica_completa, paciente, murad):
    from datetime import timedelta
    from backend.models.appointment import Appointment, AppointmentStatus
    from backend.services.appointment_service import get_clinic_now
    cuando = get_clinic_now().replace(hour=17, minute=30, second=0, microsecond=0) + timedelta(days=1)
    while cuando.weekday() != 3:
        cuando += timedelta(days=1)
    a = Appointment(patient_id=paciente.id, professional_id=murad.id, start_time=cuando,
                    duration_minutes=30, reason="Ortodoncia", insurance_name="Particular",
                    location="San Rafael", status=AppointmentStatus.pending)
    clinica_completa.add(a)
    clinica_completa.commit()
    c = Real()
    t = c.dice(f"Hola, quiero confirmar mi turno del {cuando.day}/{cuando.month} a las 17:30")
    assert "secretaria" in t and "encontré el turno" not in t, t
    t = c.dice("Lo confirmo"); _ver(c)
    assert "Queda confirmado" not in t and a.status == AppointmentStatus.pending


def test_13_varios_dias_no_pierde_las_franjas(clinica_completa, paciente):
    c = Real()
    c.dice("Hola, quiero sacarme una muela. Si puede ser algún lunes por la tarde o martes, miércoles después de las 18 hs")
    if "Para mí" in c.opciones:
        c.dice("Para mí")
    if "Sí" in c.opciones:
        c.dice("Sí")
    _ver(c)
    t = c.estado.get("turno") or {}
    preferencias = t.get("preferencia_horaria") or ""
    assert "lunes" in preferencias and "martes" in preferencias and "18" in preferencias
    assert not any(":" in o for o in c.opciones), "Ninguna franja pedida coincide con ese profesional"
    assert not _turnos(clinica_completa)


def test_14_de_particular_a_mutual_sin_repreguntar(clinica_completa, paciente):
    c = Real()
    c.dice("Hola, quiero sacarme una muela")
    c.dice("Para mí")
    t = c.dice("Cambió")
    assert "Elegí tu obra social" in t and "obra social o particular" not in t, t
    assert "PAMI" in c.opciones
    c.dice("PAMI")
    t = c.toca(lambda o: ":" in o); _ver(c)
    assert t.startswith("¡Listo")
    (turno,) = _turnos(clinica_completa)
    assert turno.insurance_name == "PAMI"


def test_15_consulta_elegida_tocando(clinica_completa, paciente):
    c = Real()
    c.dice("Hola, quiero un turno")
    c.dice("Para mí")
    t = c.dice("Sí")
    assert "Elegir consulta" in t and c.opciones[-1] == "Otra consulta"
    t = c.toca(lambda o: o == "Extracción")
    assert "Silvestro" in t
    t = c.toca(lambda o: ":" in o); _ver(c)
    assert t.startswith("¡Listo")
    (turno,) = _turnos(clinica_completa)
    assert turno.reason == "Extracción"


def test_16_otra_consulta_permite_explicar(clinica_completa, paciente):
    c = Real()
    c.dice("Hola, quiero un turno")
    c.dice("Para mí")
    c.dice("Sí")
    t = c.toca(lambda o: o == "Otra consulta")
    assert "Contame qué necesitás" in t and not c.opciones
    c.dice("me tienen que sacar una muela")
    t = c.toca(lambda o: ":" in o); _ver(c)
    assert t.startswith("¡Listo")
    (turno,) = _turnos(clinica_completa)
    assert turno.reason == "Extracción"


def test_17_conducto_sin_cupo_otro_dia_tarde_y_humano(clinica_completa, paciente):
    from datetime import timedelta
    from backend.models.schedule import ClinicHoliday
    from backend.services.appointment_service import get_clinic_now
    paciente.insurance_name = "PAMI"
    desde = get_clinic_now().date()
    # Agenda sin cupo real: prueba que el bot no invente y ofrezca alternativas.
    for i in range(180):
        clinica_completa.add(ClinicHoliday(date=desde + timedelta(days=i), description="Prueba"))
    clinica_completa.commit()
    from backend.services.appointment_service import TEXTO_SIN_CONSULTA_PREVIA
    c = Real()
    c.estado = {"turno": {"activo": True, "identificado": True, "para_quien": "listo",
        "nombre": paciente.first_name, "apellido": paciente.last_name,
        "obra_social": "PAMI", "esperando": "conducto"}}
    c.history = [{"role": "user", "content": "quiero un turno para conducto, ya hice la consulta"},
                 {"role": "assistant", "content": TEXTO_SIN_CONSULTA_PREVIA}]
    c.dice("sí, dame para esa consulta")
    assert "Otro día" in c.opciones and "Hablar con alguien" not in c.opciones
    t = c.dice("Otro día")
    assert "¿Qué día" not in t
    t = c.dice("tarde")
    assert "¿Qué día" not in t and "Hablar con alguien" in c.opciones
    t = c.dice("Hablar con alguien"); _ver(c)
    assert "le paso tu consulta a la secretaria" in t and "¿" not in t
    assert not c.opciones and not _turnos(clinica_completa)


def test_18_proximos_tres_ver_mas_y_aceptar(clinica_completa, paciente):
    from datetime import datetime
    c = Real()
    c.dice("Hola, quiero un turno para sacarme una muela")
    c.dice("Para mí")
    t = c.dice("Sí")
    assert "El próximo turno libre es" in t and "¿Te sirve?" in t, t
    primeros = c.estado['turno']['oferta']['turnos']
    assert len(primeros) == 3
    c.dice("Ver más turnos")
    siguientes = c.estado['turno']['oferta']['turnos']
    assert len(siguientes) == 3
    assert (siguientes[0]['fecha'], siguientes[0]['hora']) > (primeros[-1]['fecha'], primeros[-1]['hora'])
    elegido = siguientes[0]
    t = c.dice("Sí"); _ver(c)
    assert t.startswith("¡Listo")
    (turno,) = _turnos(clinica_completa)
    assert turno.start_time == datetime.fromisoformat(elegido['fecha'] + 'T' + elegido['hora'])
    assert turno.professional.full_name == elegido['profesional']
