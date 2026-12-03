import re
"""Bot-facing API routes - used by DentiBot tools to manage appointments."""
from uuid import UUID
from datetime import datetime, timedelta
from fastapi import Body, APIRouter, Depends, HTTPException, Header
from sqlalchemy.orm import Session
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel
from typing import Optional
import os
import logging

from backend.database import get_db
from backend.services.appointment_service import (
    sede_efectiva,
    create_appointment_logic, get_available_slots, route_professional,
    find_professionals_for_reason, motivo_no_agendable, duracion_para_motivo,
    get_clinic_now, profesional_libre,
)
from backend.models.patient import Patient
from backend.models.appointment import Appointment, AppointmentStatus, AppointmentChannel
from backend.models.professional import Professional
from backend.schemas.schemas import (
    BotAppointmentRequest, BotCancelRequest, BotRescheduleRequest, BotQueryRequest,
    BotAvailabilityRequest, AppointmentRead, PatientRead,
)

from backend.services.whatsapp import ofuscar_telefono as _ofuscar

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/bot", tags=["Bot"])

# BOT_API_KEY protege los endpoints que el bot usa para operar turnos.
# Sin un valor propio, cualquiera con la key de ejemplo podría agendar,
# cancelar o consultar datos de pacientes, así que la app no debe arrancar
# con el default inseguro.
_INSECURE_BOT_KEY_DEFAULT = "dev-bot-key-change-in-prod"
BOT_API_KEY = os.getenv("BOT_API_KEY")
if not BOT_API_KEY or BOT_API_KEY == _INSECURE_BOT_KEY_DEFAULT:
    raise RuntimeError(
        "BOT_API_KEY no está configurada (o usa el valor de ejemplo). "
        "Definí una BOT_API_KEY propia en las variables de entorno "
        "(debe coincidir en el servicio backend y en el bot)."
    )


def verify_bot_key(x_bot_key: str = Header(...)):
    if x_bot_key != BOT_API_KEY:
        raise HTTPException(403, "Bot API key inválida")


def _phones_match(stored: str | None, requester: str | None) -> bool:
    """Compara dos teléfonos tolerando distintos formatos argentinos.

    Devuelve True si coinciden por E.164 normalizado o por los últimos 8
    dígitos (cubre variantes como 549341..., 0341..., 341..., +54...).
    """
    from backend.services.whatsapp import normalize_to_e164

    if not stored or not requester:
        return False
    if normalize_to_e164(stored) == normalize_to_e164(requester):
        return True
    d_stored = "".join(filter(str.isdigit, stored))
    d_req = "".join(filter(str.isdigit, requester))
    # 10 digitos = caracteristica + numero (el numero nacional argentino). Con
    # 8 coincidian numeros distintos con el mismo final (otra area u otro pais)
    # y uno podia ver los turnos del otro. Datos de produccion 22/10: las fichas
    # con telefono tienen 10, 11 o 13 digitos, todas cubiertas.
    return len(d_stored) >= 10 and len(d_req) >= 10 and d_stored[-10:] == d_req[-10:]


# Mensaje uniforme cuando el DNI consultado no pertenece a quien escribe.
# No revela si el DNI existe o no, para no filtrar datos.
_OWNERSHIP_ERROR = (
    "Por tu seguridad no puedo gestionar turnos de ese DNI desde este número. "
    "Si es un error, comunicate con la clínica."
)


def _ensure_owns_dni(patient, requester_phone: str | None):
    """Exige que la ficha de ese DNI sea de quien escribe.

    El DNI no es un secreto: lo sabe la familia y está impreso en el documento.
    La única identidad verificada es el número de WhatsApp, así que sin él
    (Telegram) o con una ficha sin teléfono no se da acceso: el número lo
    registra la clínica desde el panel, nunca el bot.
    """
    if not requester_phone or not _phones_match(getattr(patient, "phone", None), requester_phone):
        raise HTTPException(403, _OWNERSHIP_ERROR)



def buscar_pacientes_por_telefono(db: Session, requester_phone: str | None) -> list:
    """Pacientes asociados a ese numero de WhatsApp.

    Puede devolver varios: una familia comparte el telefono y el modelo de
    datos lo permite (el DNI es unico, el telefono no). Es el caso real de
    "turno para mi mama Estela Pardo".

    Se busca primero por coincidencia exacta normalizada. Solo si eso no
    encuentra nada se prueba la comparacion flexible (ultimos 8 digitos), y
    unicamente si devuelve UNA persona: con mas de una no hay forma de saber
    cual es y seria peor confundir fichas que pedir el DNI.
    """
    from backend.services.whatsapp import normalize_to_e164

    if not requester_phone:
        return []

    objetivo = normalize_to_e164(requester_phone)
    activos = db.query(Patient).filter(Patient.is_deleted == False).all()  # noqa: E712

    exactos = [p for p in activos if p.phone and normalize_to_e164(p.phone) == objetivo]
    d_req = "".join(filter(str.isdigit, requester_phone))
    if exactos:
        # El mismo número escrito de otra forma ("2604590071" vs "+54 9 260
        # 459-0071") es el mismo contacto: característica + número = últimos 10
        # dígitos. Antes, con una ficha exacta, las otras quedaban afuera, y el
        # turno guardado en ellas no aparecía (prueba real 24/11: "ya tenía
        # turno" → "no lo encuentro").
        if len(d_req) >= 10:
            ids = {p.id for p in exactos}
            exactos += [p for p in activos if p.id not in ids and p.phone
                        and len("".join(filter(str.isdigit, p.phone))) >= 10
                        and "".join(filter(str.isdigit, p.phone))[-10:] == d_req[-10:]]
        return exactos

    if len(d_req) < 8:
        return []
    flexibles = [
        p for p in activos
        if p.phone and _phones_match(p.phone, requester_phone)
    ]
    return flexibles if len(flexibles) == 1 else []


def _franja_preferida(db: Session, paciente) -> str | None:
    """Si el paciente siempre saca turno en la misma franja, la devuelve.

    Sale de sus turnos anteriores: no hace falta preguntarle algo que ya
    demostro con sus elecciones. Se exige mayoria clara (>=70%) sobre al menos
    2 turnos, para no inventar una preferencia con un solo dato.
    """
    turnos = db.query(Appointment).filter(
        Appointment.patient_id == paciente.id,
        Appointment.is_deleted == False,  # noqa: E712
    ).order_by(Appointment.start_time.desc()).limit(10).all()
    if len(turnos) < 2:
        return None
    manana = sum(1 for t in turnos if t.start_time.hour < 13)
    tarde = len(turnos) - manana
    if manana / len(turnos) >= 0.7:
        return "mañana"
    if tarde / len(turnos) >= 0.7:
        return "tarde"
    return None


def ficha_para_el_bot(db: Session, paciente) -> dict:
    """Lo que el bot deberia saber de un paciente conocido antes de hablarle.

    Todo esto ya estaba en la base y no se estaba usando: el bot reconocia al
    paciente por el telefono pero le hablaba como a un desconocido, volviendo a
    preguntar la obra social y sin mencionar su tratamiento en curso.
    """
    from backend.models.odontogram import OdontogramEntry

    # La ultima vez que VINO: tiene que ser un turno ya pasado. Sin el filtro de
    # fecha, un turno futuro confirmado se colaba como "ultima visita" y el bot
    # le hablaba al paciente de una consulta que todavia no ocurrio.
    ultimo = db.query(Appointment).filter(
        Appointment.patient_id == paciente.id,
        Appointment.is_deleted == False,  # noqa: E712
        Appointment.start_time < get_clinic_now(),
        Appointment.status.in_([AppointmentStatus.completed, AppointmentStatus.confirmed]),
    ).order_by(Appointment.start_time.desc()).first()

    # Las ultimas consultas, para poder decir "veniste por una limpieza y antes
    # por un conducto". El motivo estaba en la base y no se le pasaba al bot:
    # sabia QUIEN lo atendio y CUANDO, pero no DE QUE, que es lo que el paciente
    # espera que recuerden de el.
    historial = db.query(Appointment).filter(
        Appointment.patient_id == paciente.id,
        Appointment.is_deleted == False,  # noqa: E712
        Appointment.start_time < get_clinic_now(),
        Appointment.status.in_([AppointmentStatus.completed, AppointmentStatus.confirmed]),
        Appointment.reason.isnot(None),
    ).order_by(Appointment.start_time.desc()).limit(3).all()

    proximo = db.query(Appointment).filter(
        Appointment.patient_id == paciente.id,
        Appointment.is_deleted == False,  # noqa: E712
        # Ventana de gracia: un turno que empezó hace menos de 90 minutos
        # sigue contando como "el de hoy". Sin esto, a las 11:31 un turno de
        # las 11:30 ya no figuraba y el bot trataba el aviso de demora como
        # pedido de turno nuevo (caso Kiara 16/09).
        Appointment.start_time >= get_clinic_now() - timedelta(minutes=90),
        Appointment.status.in_([AppointmentStatus.pending, AppointmentStatus.confirmed]),
    ).order_by(Appointment.start_time).first()

    pendientes = db.query(OdontogramEntry).filter(
        OdontogramEntry.patient_id == paciente.id,
        OdontogramEntry.is_deleted == False,  # noqa: E712
        OdontogramEntry.category == "treatment",
    ).order_by(OdontogramEntry.created_at.desc()).limit(3).all()

    return {
        "nombre": paciente.first_name,
        "nombre_completo": f"{paciente.first_name} {paciente.last_name}".strip(),
        "obra_social": paciente.insurance_name or "Particular",
        "ultimo_profesional": (
            ultimo.professional.full_name if ultimo and ultimo.professional else None
        ),
        "ultima_visita": ultimo.start_time.strftime("%d/%m/%Y") if ultimo else None,
        "ultimo_motivo": ultimo.reason if ultimo else None,
        "consultas_previas": [
            {"fecha": a.start_time.strftime("%d/%m/%Y"), "motivo": a.reason}
            for a in historial
        ],
        "es_paciente_nuevo": ultimo is None,
        "proximo_turno": (
            {
                "fecha": proximo.start_time.strftime("%d/%m/%Y a las %H:%M"),
                "profesional": proximo.professional.full_name if proximo.professional else None,
                "motivo": proximo.reason,
            } if proximo else None
        ),
        "tratamientos_pendientes": [
            (e.description or f"pieza {e.tooth_number}") for e in pendientes
        ],
        "franja_preferida": _franja_preferida(db, paciente),
    }


@router.post("/identificar", dependencies=[Depends(verify_bot_key)])
def bot_identificar(data: dict = Body(...), db: Session = Depends(get_db)):
    """Quien es el que escribe, segun su numero de WhatsApp.

    Evita pedirle el DNI a alguien que ya es paciente. El telefono es ademas
    la credencial mas fuerte: WhatsApp lo verifica, un DNI lo puede saber
    cualquiera. De hecho el sistema ya confiaba mas en el telefono — pedia el
    DNI y despues lo validaba contra el numero.
    """
    pacientes = pacientes_del_numero(db, data.get("requester_phone"))
    return {
        "encontrados": len(pacientes),
        "pacientes": [dict(ficha_para_el_bot(db, p), dni=p.dni) for p in pacientes],
    }


def _clave_persona(p) -> str:
    """Identidad 'blanda' de un paciente, para detectar fichas duplicadas."""
    return f"{(p.first_name or '').strip().lower()}|{(p.last_name or '').strip().lower()}"


def deduplicar_pacientes(db: Session, pacientes: list) -> list:
    """Colapsa las fichas que son la MISMA persona cargada dos veces.

    En produccion aparecieron dos "Claudio Luna" con el mismo telefono y DNIs
    distintos. Preguntarle al paciente cual de los dos "Claudio Luna" es su
    turno es imposible de contestar: se quedaba en un loop sin salida.

    Cuando varias fichas comparten nombre y apellido se toma una sola, la que
    tenga turnos activos (y si empatan, la mas reciente). Solo se considera
    "familia" —y por lo tanto se pregunta— cuando los nombres son distintos.
    """
    if len(pacientes) <= 1:
        return pacientes

    def turnos_activos(p):
        return db.query(Appointment).filter(
            Appointment.patient_id == p.id,
            Appointment.is_deleted == False,  # noqa: E712
            Appointment.status.in_([AppointmentStatus.pending, AppointmentStatus.confirmed]),
        ).count()

    por_persona: dict[str, list] = {}
    for p in pacientes:
        por_persona.setdefault(_clave_persona(p), []).append(p)

    elegidos = []
    for clave, grupo in por_persona.items():
        if len(grupo) == 1:
            elegidos.append(grupo[0])
            continue
        mejor = max(grupo, key=lambda p: (turnos_activos(p), p.created_at or datetime.min))
        logger.info(
            f"Fichas duplicadas de '{clave}': {len(grupo)} registros, se usa DNI {mejor.dni}"
        )
        elegidos.append(mejor)
    return elegidos


def pacientes_del_numero(db: Session, requester_phone: str | None) -> list:
    """Todos los pacientes de ese numero, ya sin duplicados."""
    return deduplicar_pacientes(db, buscar_pacientes_por_telefono(db, requester_phone))


def resolver_paciente(db: Session, dni: str | None, requester_phone: str | None):
    """Encuentra al paciente sin obligarlo a tipear el DNI.

    Orden: (1) si vino DNI explicito, ese manda —cubre a quien cambio de
    numero—; (2) si no, el telefono. Si el telefono tiene varios pacientes
    asociados, se devuelve la lista para que el bot pregunte de quien se trata,
    en vez de adivinar y tocar la ficha equivocada.

    Devuelve (paciente, opciones). Si paciente es None y opciones tiene varios,
    hay que preguntar; si ambos vienen vacios, no se lo pudo identificar.
    """
    if dni and dni.strip():
        d = "".join(filter(str.isdigit, dni))
        paciente = db.query(Patient).filter(
            Patient.dni == d, Patient.is_deleted == False,  # noqa: E712
        ).first()
        if paciente:
            if not requester_phone or not (paciente.phone or "").strip():
                # Ficha sin telefono (cargada desde el panel) o canal sin numero
                # verificado: adoptar el numero entregaba la ficha entera a
                # cualquiera que supiera el DNI.
                raise HTTPException(403, _OWNERSHIP_ERROR)
            if not _phones_match(paciente.phone, requester_phone):
                # El DNI NO es un secreto: esta impreso en el documento y lo
                # sabe la familia. Dejar que un DNI solo de acceso a los turnos
                # de otro desde un numero desconocido seria un agujero de
                # privacidad en una clinica. El cambio de numero lo hace la
                # clinica desde el panel, no el bot.
                raise HTTPException(403, (
                    "Ese DNI está registrado con otro número de teléfono. "
                    "Por seguridad no puedo mostrar esos turnos desde acá. "
                    "Escribinos desde el número de siempre o llamá a la clínica "
                    "para que actualicen tu contacto."
                ))
        return paciente, []

    candidatos = pacientes_del_numero(db, requester_phone)
    if len(candidatos) == 1:
        return candidatos[0], []
    return None, candidatos


_NO_IDENTIFICADO = (
    "No encuentro turnos asociados a este número. "
    "¿Me pasás tu DNI así te busco?"
)


def _elegir_entre(candidatos) -> str:
    nombres = ", ".join(f"{p.first_name} {p.last_name}".strip() for p in candidatos)
    return f"Hay varias personas registradas con este número ({nombres}). ¿Para quién es?"


# ── Agendar Turno ──────────────────────────────────────
def _solo_digitos(valor):
    return "".join(c for c in (valor or "") if c.isdigit())


def _validar_dni_y_telefono(dni, phone, requester_phone):
    """Valida los datos y devuelve el DNI normalizado a solo digitos.

    Evita que se guarde un telefono en el campo DNI y viceversa.

    El modelo asignaba cada numero al campo que estaba pidiendo en ese momento,
    sin mirar que era: un paciente escribio "Claudio Luna 2604844952" y esos 10
    digitos (un telefono) quedaron como DNI; despues su DNI de 8 digitos quedo
    como telefono. Ademas de ensuciar la ficha, rompe la verificacion de
    identidad para cancelar o reprogramar, que busca al paciente por DNI.

    Un DNI argentino tiene 7 u 8 digitos; un celular con caracteristica, 10.
    """
    d = _solo_digitos(dni)
    t = _solo_digitos(phone)

    parece_telefono = len(d) >= 10
    parece_dni = 7 <= len(t) <= 8

    if parece_telefono and parece_dni:
        raise HTTPException(400, (
            f"El DNI y el telefono parecen estar invertidos: '{dni}' tiene {len(d)} digitos "
            f"(es un telefono) y '{phone}' tiene {len(t)} (es un DNI). "
            "Volve a preguntarle al paciente cual es cada uno y confirmalo antes de agendar."
        ))

    if not 7 <= len(d) <= 8:
        detalle = " (parece un telefono)" if parece_telefono else ""
        raise HTTPException(400, (
            f"El DNI '{dni}' no es valido{detalle}: un DNI argentino tiene 7 u 8 digitos "
            f"y este tiene {len(d)}. Pediselo de nuevo al paciente, solo numeros."
        ))

    # El telefono puede venir vacio: en WhatsApp usamos el numero del remitente.
    if t and not 8 <= len(t) <= 13:
        raise HTTPException(400, (
            f"El telefono '{phone}' no es valido: tiene {len(t)} digitos. "
            "Pediselo de nuevo con caracteristica, por ejemplo 2604123456."
        ))
    if not t and not requester_phone:
        raise HTTPException(400, "Falta el telefono del paciente. Pediselo antes de agendar.")

    # Se devuelve normalizado: "29.759.464" y "29759464" son la misma persona, y
    # sin esto quedaban como dos pacientes distintos en la base.
    return d


def _es_la_misma_persona(ficha, nombre: str | None, apellido: str | None) -> bool:
    """Si el nombre que paso el bot es el de esa ficha (o no vino ninguno).

    Sin nombre, el turno es para quien ya usa el telefono: es el caso normal.
    Con un nombre distinto, es otra persona aunque comparta el numero.
    """
    from backend.services.appointment_service import _nombre_normalizado

    pedido = _nombre_normalizado(nombre, apellido)
    if not pedido:
        return True
    return pedido == _nombre_normalizado(ficha.first_name, ficha.last_name)


# Lo que el modelo escribe cuando no sabe el nombre. Simulacion 22/10: quedo
# un turno a nombre de "Tu nombre Tu apellido" y otro de "Tu esposa".
_NOMBRES_DE_RELLENO = {
    "tu nombre", "tu apellido", "nombre", "apellido", "paciente", "nombre del paciente",
    "apellido del paciente", "tu esposa", "tu esposo", "tu hijo", "tu hija", "tu mama",
    "tu papa", "mi esposa", "mi esposo", "mi hijo", "mi hija", "desconocido", "sin nombre",
    "n/a", "xxx", "test",
}


def _es_nombre_de_relleno(texto: str | None) -> bool:
    import unicodedata
    t = unicodedata.normalize("NFKD", (texto or "").strip().lower())
    t = " ".join("".join(c for c in t if not unicodedata.combining(c)).split())
    return t in _NOMBRES_DE_RELLENO


@router.post("/appointments", dependencies=[Depends(verify_bot_key)])
def bot_create_appointment(data: BotAppointmentRequest, db: Session = Depends(get_db)):
    # Paciente que ya existe: no hace falta que tipee nada. Si el numero de
    # WhatsApp identifica a una sola persona y no vino DNI, se usa el suyo.
    # Con varias personas en el mismo numero (familia) hay que preguntar.
    nombre = data.patient_name
    apellido = data.patient_last_name
    relleno = [x for x in (nombre, apellido) if _es_nombre_de_relleno(x)]
    if relleno:
        raise HTTPException(400, (
            f"'{relleno[0]}' no es un nombre real. Preguntale al paciente a nombre "
            "de quién va el turno (nombre y apellido) y volvé a agendar con eso."
        ))
    if not (data.dni or "").strip():
        conocido, opciones = resolver_paciente(db, None, data.requester_phone)
        # El DNI de la ficha del telefono se reutiliza SOLO si el turno es para
        # esa misma persona. Antes se tomaba siempre, aunque el bot hubiera
        # pasado otro nombre: como el alta busca primero por DNI, el turno del
        # familiar terminaba cargado en la ficha del dueño del telefono, y su
        # historia clinica se mezclaba con la de otro.
        #
        # Un telefono es un contacto, no un paciente: en una familia lo comparten.
        if conocido and _es_la_misma_persona(conocido, nombre, apellido):
            dni_normalizado = conocido.dni
            nombre = nombre or conocido.first_name
            apellido = apellido or conocido.last_name
        elif conocido and (nombre or "").strip() and (apellido or "").strip():
            # Turno para otra persona desde el mismo telefono: ficha propia, sin
            # heredar el DNI. Queda pendiente para que lo cargue recepcion.
            dni_normalizado = None
        elif conocido and (nombre or "").strip():
            # Simulacion 22/10: "Tomás" sin apellido recibia el mensaje de abajo,
            # que no dice que falta, y el bot terminaba mandando a llamar.
            raise HTTPException(400, (
                f"Falta el apellido de {nombre.strip()}. Es otra persona que la "
                "de este teléfono, así que necesita su propia ficha: preguntale "
                "solo el apellido y volvé a agendar."
            ))
        elif conocido:
            raise HTTPException(400, (
                "Este número ya tiene una ficha. Si el turno es para esa misma "
                "persona no hace falta nada más; si es para otra, preguntale "
                "UNA sola cosa: a nombre de quién agendás el turno."
            ))
        elif opciones:
            # Varias personas comparten el numero. Si el bot ya dijo de quien es
            # el turno, no hay nada que preguntar: se busca entre ellas.
            elegida = next(
                (o for o in opciones if _es_la_misma_persona(o, nombre, apellido)),
                None,
            ) if (nombre or "").strip() and (apellido or "").strip() else None
            if elegida is not None:
                dni_normalizado = elegida.dni
                nombre = nombre or elegida.first_name
                apellido = apellido or elegida.last_name
            elif (nombre or "").strip() and (apellido or "").strip():
                # Una tercera persona del mismo grupo familiar: ficha propia.
                dni_normalizado = None
            else:
                raise HTTPException(400, _elegir_entre(opciones))
        elif (nombre or "").strip() and (apellido or "").strip():
            # Paciente nuevo con nombre y apellido: alcanza para reservar. El
            # DNI queda pendiente y lo completa recepcion cuando llega, con el
            # documento en la mano. Pedirselo por chat era el mayor punto de
            # abandono del alta, por un dato que no hace falta para agendar.
            dni_normalizado = None
        else:
            raise HTTPException(400, (
                "Es la primera vez que este número saca turno. "
                "Preguntale UNA sola cosa: a nombre de quién agendás el turno "
                "(nombre y apellido). 🚫 NO le pidas DNI ni teléfono: no hacen "
                "falta para reservar."
            ))
    else:
        dni_normalizado = _validar_dni_y_telefono(data.dni, data.phone, data.requester_phone)
        ficha = db.query(Patient).filter(
            Patient.dni == dni_normalizado, Patient.is_deleted == False,  # noqa: E712
        ).first()
        if ficha:
            _ensure_owns_dni(ficha, data.requester_phone)

    result = create_appointment_logic(
        db=db,
        patient_name=nombre,
        patient_last_name=apellido,
        dni=dni_normalizado,
        phone=data.phone,
        reason=data.reason,
        location=sede_efectiva(db, data.location),
        insurance_name=data.insurance_name,
        preferred_date=data.preferred_date,
        duration_minutes=data.duration_minutes,
        channel=AppointmentChannel.bot_whatsapp,
        requester_phone=data.requester_phone,
        profesional_pedido=data.profesional_pedido,
        preferencia_horaria=data.preferencia_horaria,
    )
    if "error" in result:
        raise HTTPException(404, result["error"])
    if data.notes and result.get("appointment_id"):
        turno = db.get(Appointment, UUID(str(result["appointment_id"])))
        if turno:
            turno.notes = ((turno.notes + "\n") if turno.notes else "") + data.notes.strip()[:200]
            db.commit()

    # El link lo arma el backend, que es el unico que sabe el dominio publico.
    # La tool lo tenia escrito a mano y podia quedar desincronizado.
    from backend.services.urls import link_de_cancelacion
    result["cancel_url"] = link_de_cancelacion(db, result["appointment_id"])
    return result


# ── Cancelar Turno ─────────────────────────────────────
# Un turno pasado no se cancela ni figura como pendiente. Ni el endpoint de
# cancelar ni el de consultar filtraban por fecha: como nadie marca los turnos
# viejos como completados, se quedaban en "confirmed" para siempre y el bot
# ofrecia cancelar turnos de hace semanas. Le paso el 23/08 con uno del 18/08.
def _turnos_cancelables(db: Session, patient_ids: list):
    """Turnos vivos y todavia por venir de esos pacientes."""
    return db.query(Appointment).filter(
        Appointment.patient_id.in_(patient_ids),
        Appointment.is_deleted == False,  # noqa: E712
        Appointment.status.in_([AppointmentStatus.pending, AppointmentStatus.confirmed]),
        Appointment.start_time >= get_clinic_now(),
    )


@router.post("/cancel", dependencies=[Depends(verify_bot_key)])
async def bot_cancel_appointment(data: BotCancelRequest, db: Session = Depends(get_db)):
    # Igual que al consultar: no se pregunta "¿de quién?". Se juntan los turnos
    # de todas las fichas del número y, si hay más de uno, se le pide al
    # paciente que elija EL TURNO (fecha y hora), que es algo que sí puede
    # contestar, en vez de elegir entre fichas que pueden ser idénticas.
    if (data.dni or "").strip():
        patient, _ = resolver_paciente(db, data.dni, data.requester_phone)
        if not patient:
            raise HTTPException(404, _NO_IDENTIFICADO)
        pacientes = [patient]
    else:
        pacientes = pacientes_del_numero(db, data.requester_phone)
        if not pacientes:
            raise HTTPException(404, _NO_IDENTIFICADO)

    ids = [p.id for p in pacientes]
    query = _turnos_cancelables(db, ids)

    if data.appointment_id:
        appt = query.filter(Appointment.id == data.appointment_id).first()
        if not appt:
            raise HTTPException(404, "No se encontró el turno especificado para cancelar")
    else:
        appts = query.order_by(Appointment.start_time).all()
        if not appts:
            raise HTTPException(404, "No se encontraron turnos activos para cancelar")
        if len(appts) > 1:
            detalle = "; ".join(
                f"{a.start_time.strftime('%d/%m a las %H:%M')} (id {a.id})" for a in appts
            )
            raise HTTPException(400, (
                f"Hay {len(appts)} turnos activos: {detalle}. "
                "Preguntale al paciente CUÁL quiere cancelar (por fecha y hora) "
                "y volvé a llamar pasando el appointment_id de ese turno."
            ))
        appt = appts[0]
    patient = appt.patient

    appt.status = AppointmentStatus.cancelled
    db.commit()

    # Notificar a los admins (cada número por separado para que un fallo no bloquee al resto)
    from backend.services.config import get_config
    from backend.services.whatsapp import send_whatsapp_message

    admin_numbers = get_config("ADMIN_NOTIFY_NUMBERS", db=db)
    if admin_numbers:
        numbers = [n.strip() for n in admin_numbers.split(",") if n.strip()]
        msg_text = (
            f"⚠️ Turno Cancelado por Bot:\n"
            f"Paciente: {patient.first_name} {patient.last_name} ({patient.dni})\n"
            f"Fecha original: {appt.start_time.strftime('%Y-%m-%d %H:%M')}\n"
            f"Sede: {appt.location}"
        )
        for number in numbers:
            try:
                await send_whatsapp_message(number, msg_text)
                logger.info(f"Admin notificado de cancelación: {_ofuscar(number)}")
            except Exception as e:
                logger.error(f"No se pudo notificar al admin {_ofuscar(number)}: {e}", exc_info=True)

    return {"status": "ok", "message": "Turno cancelado exitosamente", "appointment_id": str(appt.id)}


# ── Reprogramar Turno ──────────────────────────────────
@router.post("/reschedule", dependencies=[Depends(verify_bot_key)])
def bot_reschedule_appointment(data: BotRescheduleRequest, db: Session = Depends(get_db)):
    patient, opciones = resolver_paciente(db, data.dni, data.requester_phone)
    # Número con varias fichas (mamá e hijos): el turno ya viene identificado
    # por su id, así que alcanza con que sea de alguna ficha de ese número. Sin
    # esto, "ya tenía turno el jueves, quiero cambiarlo" no se podía mover.
    ids = [patient.id] if patient else [p.id for p in opciones]
    if not ids:
        raise HTTPException(404, _NO_IDENTIFICADO)

    appt = db.query(Appointment).filter(
        Appointment.id == data.appointment_id,
        Appointment.patient_id.in_(ids),
        Appointment.is_deleted == False,
    ).first()
    if not appt:
        raise HTTPException(404, "Turno no encontrado")

    # Mismas reglas que al agendar. Antes esto escribia la fecha nueva sin
    # mirar nada, asi que se podia reprogramar encima de otro turno, a un
    # feriado o a un horario fuera de atencion.
    candidatos = find_professionals_for_reason(appt.reason or "", db)
    duracion = appt.duration_minutes or duracion_para_motivo(appt.reason or "", db)
    motivo = motivo_no_agendable(
        db, data.new_start_time, duracion, appt.location, appt.insurance_name,
        candidatos,
        exclude_id=appt.id,   # el propio turno no se cuenta como conflicto
    )
    if motivo:
        raise HTTPException(409, f"{motivo} Ofrecele otro horario al paciente.")

    # Reprogramar mantiene al mismo profesional, asi que no alcanza con que
    # ALGUNO de los candidatos este libre: tiene que estarlo ESE. Sin esto se
    # podia mover un turno encima de otro del mismo profesional, que es la misma
    # asimetria que daba turnos encimados al agendar.
    libre = profesional_libre(
        db, [appt.professional], data.new_start_time, duracion, appt.location,
        exclude_id=appt.id,
    )
    if not libre:
        nombre = appt.professional.full_name if appt.professional else "el profesional"
        raise HTTPException(
            409, f"{nombre} ya tiene otro turno en ese horario. "
                 f"Ofrecele otro al paciente."
        )

    from backend.services.appointment_service import tomar_sillon
    if conflicto := tomar_sillon(db, appt.location, data.new_start_time, duracion,
                                 exclude_id=appt.id):
        raise HTTPException(409, f"{conflicto} Ofrecele otro horario al paciente.")

    appt.start_time = data.new_start_time
    # Se mantiene confirmado: si volvia a "pending" el recordatorio dejaba de
    # dispararse, porque el loop solo notifica turnos confirmados.
    appt.status = AppointmentStatus.confirmed
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Ese horario acaba de ser tomado. Ofrecele otro al paciente.")
    return {"status": "ok", "message": f"Turno reprogramado para {data.new_start_time}", "appointment_id": str(appt.id)}


# ── Consultar Turnos ───────────────────────────────────
def _motivo_revision_turno(db: Session, turno: Appointment) -> str | None:
    if not turno.professional:
        return "El turno no tiene un profesional válido."
    return motivo_no_agendable(
        db, turno.start_time, turno.duration_minutes or 30, turno.location,
        turno.insurance_name, [turno.professional], exclude_id=turno.id,
    )


class BotConfirmRequest(BaseModel):
    appointment_id: UUID
    requester_phone: str
    expected_start_time: datetime
    expected_professional: str


@router.post("/confirm", dependencies=[Depends(verify_bot_key)])
def bot_confirm_appointment(data: BotConfirmRequest, db: Session = Depends(get_db)):
    pacientes = pacientes_del_numero(db, data.requester_phone)
    turno = _turnos_cancelables(db, [p.id for p in pacientes]).filter(
        Appointment.id == data.appointment_id).with_for_update().first()
    if not turno:
        raise HTTPException(404, "Turno no encontrado")
    if (turno.start_time != data.expected_start_time or not turno.professional
            or turno.professional.full_name != data.expected_professional):
        raise HTTPException(409, "La agenda cambió; la secretaria debe revisar el turno.")
    if motivo := _motivo_revision_turno(db, turno):
        raise HTTPException(409, motivo)
    turno.status = AppointmentStatus.confirmed
    db.commit()
    return {"status": "ok"}


@router.post("/my-appointments", dependencies=[Depends(verify_bot_key)])
def bot_query_appointments(data: BotQueryRequest, db: Session = Depends(get_db)):
    """Turnos de quien escribe. Nunca pregunta "¿para quién?".

    Antes, si el número tenía varias fichas, se le pedía al paciente que
    eligiera de cuál quería ver los turnos. Con fichas duplicadas eso era
    imposible de contestar ("¿Claudio Luna o Claudio Luna?") y la conversación
    entraba en un loop. No hay motivo para preguntar: se muestran los turnos de
    todos, aclarando de quién es cada uno cuando hay más de una persona.
    """
    if (data.dni or "").strip():
        patient, _ = resolver_paciente(db, data.dni, data.requester_phone)
        if not patient:
            raise HTTPException(404, _NO_IDENTIFICADO)
        pacientes = [patient]
    else:
        pacientes = pacientes_del_numero(db, data.requester_phone)
        if not pacientes:
            raise HTTPException(404, _NO_IDENTIFICADO)

    varios = len(pacientes) > 1
    turnos = []
    for p in pacientes:
        appts = _turnos_cancelables(db, [p.id]).order_by(
            Appointment.start_time).limit(10).all()
        for a in appts:
            turnos.append({
                "id": str(a.id),
                "date": str(a.start_time),
                "status": a.status.value,
                "reason": a.reason,
                "location": a.location,
                "professional": a.professional.full_name if a.professional else "?",
                "paciente": f"{p.first_name} {p.last_name}".strip(),
                "insurance": a.insurance_name or p.insurance_name or "Particular",
                "requiere_revision": bool(_motivo_revision_turno(db, a)),
            })
    turnos.sort(key=lambda t: t["date"])

    nombres = ", ".join(f"{p.first_name} {p.last_name}".strip() for p in pacientes)
    return {
        "patient": nombres,
        "varios_pacientes": varios,
        "appointments": turnos,
    }


@router.post("/resolver-motivo", dependencies=[Depends(verify_bot_key)])
def bot_resolver_motivo(data: dict = Body(...), db: Session = Depends(get_db)):
    """Verifica que el motivo salga del paciente, y lo devuelve normalizado.

    El motivo define la duracion del turno y a que profesional va, asi que no
    puede salir de una deduccion del modelo: "de eso nunca suponer, sino
    averiguar siempre primero que se va a tratar y luego le da el turno".

    Pero tampoco alcanza con buscar la palabra literal: el paciente dice
    "sacarme una muela" y el modelo lo registra como "Extraccion", que es lo
    correcto. Por eso la comparacion se hace contra los tipos de consulta y sus
    sinonimos, que la clinica edita desde el panel: los dos textos tienen que
    caer en el mismo tipo.
    """
    from backend.services.appointment_service import (
        _tipo_para_motivo, buscar_profesional, resolver_ambiguiedad_conducto,
    )

    propuesto = (data.get("motivo") or "").strip()
    dichos = [d for d in (data.get("dichos") or []) if d]
    if not propuesto:
        return {"ok": False, "motivo": None, "razon": "vacio"}

    # "Consulta / Control": el propio prompt le enseña esa forma al modelo
    # ("control → Consulta / Control"). Entera caia en otro tipo, se rechazaba
    # con "el paciente no lo dijo" y el bot pedia confirmar el motivo una y
    # otra vez (simulacion 21/10: cinco veces, y despues mando a llamar).
    if "/" in propuesto:
        for parte in (p.strip() for p in propuesto.split("/")):
            if parte:
                r = bot_resolver_motivo({"motivo": parte, "dichos": dichos}, db)
                if r.get("ok"):
                    return r

    # El nombre de un profesional NO es un motivo. Paso en produccion: el
    # paciente escribio "para silverte" —queria turno con el Dr. Silvestro— y
    # el bot contesto "Perfecto, ya tengo el motivo". Nunca supo para que era
    # la consulta, y de eso depende cuanto dura el turno.
    if buscar_profesional(db, propuesto) is not None:
        return {
            "ok": False,
            "motivo": None,
            "razon": (
                f"'{propuesto}' es el nombre de un profesional, no el motivo de "
                f"la consulta. Pasalo como `profesional` cuando consultes "
                f"disponibilidad, y preguntale aparte PARA QUÉ es el turno "
                f"(limpieza, control, extracción, conducto...)."
            ),
        }

    # Conducto: siempre aclarar consulta 30' vs tratamiento 60' (y si viene
    # derivado). "tratamiento de conducto" a secas no alcanza.
    aclaracion = resolver_ambiguiedad_conducto(propuesto, dichos)
    if aclaracion is not None:
        if not aclaracion.get("ok"):
            return aclaracion
        # El tratamiento (60') solo despues de la consulta por conducto (30'),
        # venga derivado o no: ahi se hace el odontograma y se pide la
        # autorizacion a la obra social. Se verifica en el sistema, no se le
        # cree al modelo ni a lo que diga el paciente.
        from backend.services.appointment_service import (
            MOTIVO_TRATAMIENTO_CONDUCTO, RAZON_SIN_CONSULTA_PREVIA,
            tuvo_consulta_por_conducto,
        )
        if aclaracion["motivo"] == MOTIVO_TRATAMIENTO_CONDUCTO:
            pacientes = buscar_pacientes_por_telefono(db, data.get("telefono"))
            if not tuvo_consulta_por_conducto(db, pacientes):
                return {"ok": False, "motivo": None, "razon": RAZON_SIN_CONSULTA_PREVIA}
        # Preferir el nombre canónico de la tabla si ya está sembrado.
        tipo_aclarado = _tipo_para_motivo(db, aclaracion["motivo"])
        return {
            "ok": True,
            "motivo": tipo_aclarado.nombre if tipo_aclarado else aclaracion["motivo"],
            "duracion": (
                tipo_aclarado.duracion_minutos if tipo_aclarado
                else aclaracion.get("duracion")
            ),
        }

    tipo_propuesto = _tipo_para_motivo(db, propuesto)

    # Sin nada dicho por el paciente no hay con que comparar (Telegram, o el
    # primer mensaje): se deja pasar, como hacia antes.
    if not dichos:
        return {
            "ok": True,
            "motivo": tipo_propuesto.nombre if tipo_propuesto else propuesto,
            "duracion": tipo_propuesto.duracion_minutos if tipo_propuesto else None,
        }

    for dicho in dichos:
        tipo_dicho = _tipo_para_motivo(db, dicho)
        coincide_por_tipo = (
            tipo_propuesto and tipo_dicho and tipo_dicho.id == tipo_propuesto.id
        )
        coincide_literal = _sin_acentos_simple(propuesto) in _sin_acentos_simple(dicho)
        # Dijo una palabra que el panel carga para ESE tipo ("mi hijo" para
        # Odontopediatría), aunque el texto completo caiga antes en otro
        # ("le duele" → Control). Simulación 24/11: el niño iba a Control.
        palabras = set(re.findall(r"\w+", _sin_acentos_simple(dicho)))
        coincide_por_sinonimo = bool(tipo_propuesto) and any(
            set(re.findall(r"\w+", _sin_acentos_simple(x))) <= palabras
            for x in (tipo_propuesto.sinonimos or []) if x and x.strip())
        if coincide_por_tipo or coincide_literal or coincide_por_sinonimo:
            nombre = tipo_propuesto.nombre if tipo_propuesto else propuesto
            return {
                "ok": True,
                "motivo": nombre,
                "duracion": tipo_propuesto.duracion_minutos if tipo_propuesto else None,
            }

    return {"ok": False, "motivo": None, "razon": "el paciente no lo dijo"}


def _sin_acentos_simple(texto: str) -> str:
    import unicodedata
    return "".join(
        c for c in unicodedata.normalize("NFD", texto or "")
        if unicodedata.category(c) != "Mn"
    ).lower()


@router.get("/obras-sociales", dependencies=[Depends(verify_bot_key)])
def bot_listar_obras_sociales(q: str = "", db: Session = Depends(get_db)):
    """Obras sociales para ofrecerle al paciente como lista tocable.

    Escribir el nombre a mano es la peor forma de preguntar esto: son largos, se
    abrevian de mil maneras y se escriben mal. Un paciente que tipea "ospeysin"
    termina agendado como particular sin darse cuenta.

    Pero la clinica tiene ~45 cargadas y una lista de WhatsApp admite 10 filas.
    Por eso hay dos modos: sin `q` se devuelven las mas usadas (que en la
    practica cubren a casi todos), y con `q` se busca entre todas.
    """
    from backend.models.insurance import Insurance
    from backend.services.appointment_service import (
        buscar_obras_sociales, obras_sociales_frecuentes,
    )

    total = db.query(Insurance).filter(
        Insurance.is_active == True  # noqa: E712
    ).count()

    if (q or "").strip():
        # Se piden 11 para saber si hay mas de las que entran en una lista de
        # WhatsApp (tope 10). En esta clinica "os" da 12 coincidencias, asi que
        # el caso "hay mas" es el mas frecuente, no un borde.
        encontradas = buscar_obras_sociales(db, q, limite=11)
        hay_mas = len(encontradas) > 10
        # Si escribio el nombre completo (o toco una fila de la lista), la
        # cobertura esta decidida: el bot la registra sin pasar por el modelo.
        from backend.services.appointment_service import match_insurance
        exacta = match_insurance(q, db)
        return {
            "activas": encontradas[:10],
            "total": total,
            "hay_mas": hay_mas,
            "busqueda": q,
            "modo": "busqueda",
            "exacta": exacta.name if exacta and exacta.name.lower() != "particular" else None,
        }

    # 6 y no 8: deja lugar visual y empuja al buscador, que con ~45 cargadas es
    # el camino bueno. "Particular" ya no va mezclado aca: se elige antes, con
    # botones, en preguntar_cobertura.
    return {
        "activas": obras_sociales_frecuentes(db, limite=6),
        "total": total,
        "hay_mas": total > 6,
        "modo": "frecuentes",
        "exacta": None,
    }


@router.post("/verificar-obra-social", dependencies=[Depends(verify_bot_key)])
def bot_verificar_obra_social(data: dict = Body(...), db: Session = Depends(get_db)):
    """Dice si la clinica atiende esa obra social. Lo consulta el bot.

    Antes la comparacion la hacia el modelo contra una lista metida en el prompt
    y se le colaban obras sociales no cubiertas. Esto es deterministico.
    """
    from backend.services.appointment_service import match_insurance
    from backend.models.insurance import Insurance

    from backend.services.appointment_service import buscar_obras_sociales

    consultada = (data.get("obra_social") or "").strip()
    encontrada = match_insurance(consultada, db)
    # Las que se PARECEN a lo consultado. Sirve cuando el paciente escribio un
    # fragmento ("swi") o la escribio mal: en vez de decirle que no esta
    # cubierta, se le ofrecen las candidatas.
    parecidas = [] if encontrada else buscar_obras_sociales(db, consultada)
    activas = [
        i.name for i in db.query(Insurance).filter(Insurance.is_active == True).order_by(Insurance.name).all()
        if i.name.lower() != "particular"
    ]
    return {
        "consultada": consultada,
        "cubierta": bool(encontrada),
        "nombre": encontrada.name if encontrada else "Particular",
        "parecidas": parecidas,
        "activas": activas,
    }


class BotTurnoDelDiaRequest(BaseModel):
    fecha: str                      # YYYY-MM-DD
    hora: Optional[str] = None      # HH:MM
    nombre: str                     # nombre y apellido que dijo el paciente
    requester_phone: Optional[str] = None


def _palabras_nombre(texto: str) -> set[str]:
    import unicodedata
    t = unicodedata.normalize("NFD", texto or "")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn").lower()
    return {w for w in re.findall(r"[a-zñ]+", t) if len(w) > 1}


def _mismo_nombre(dicho: str, paciente: Patient) -> bool:
    """Coincide el apellido y, si lo dijo, también el nombre."""
    dichas = _palabras_nombre(dicho)
    apellido = _palabras_nombre(paciente.last_name)
    nombre = _palabras_nombre(paciente.first_name)
    if not apellido or not (apellido & dichas):
        return False
    resto = dichas - apellido
    return not resto or bool(resto & nombre)


@router.post("/turno-del-dia", dependencies=[Depends(verify_bot_key)])
def bot_turno_del_dia(data: BotTurnoDelDiaRequest, db: Session = Depends(get_db)):
    """El paciente dice que tiene turno, pero no aparece con su número.

    Pedido de Claudio (30/11/2026): muchos turnos los carga la secretaria desde
    la agenda de papel, sin teléfono. Se busca en la agenda de ESE día (y hora)
    a la persona que dice ser, por apellido y nombre. Nunca se devuelven nombres
    ni turnos de otros: el paciente dice quién es y el sistema solo confirma si
    coincide.

    Si coincide uno solo y la ficha no tiene teléfono, se le carga este número
    (así puede confirmar, cambiar o cancelar). Si la ficha ya tiene OTRO
    teléfono, no se toca nada: lo resuelve la secretaria.
    """
    from datetime import date as _date
    from backend.services.whatsapp import normalize_to_e164
    try:
        dia = _date.fromisoformat(data.fecha[:10])
    except ValueError:
        return {"estado": "no_encontrado"}
    desde = datetime.combine(dia, datetime.min.time())
    q = db.query(Appointment).filter(
        Appointment.is_deleted == False,  # noqa: E712
        Appointment.status.in_([AppointmentStatus.pending, AppointmentStatus.confirmed]),
        Appointment.start_time >= desde,
        Appointment.start_time < desde + timedelta(days=1),
    )
    del_dia = q.all()
    if data.hora:
        a_esa_hora = [a for a in del_dia if a.start_time.strftime("%H:%M") == data.hora[:5]]
        del_dia = a_esa_hora or del_dia
    coinciden = [a for a in del_dia if a.patient and _mismo_nombre(data.nombre, a.patient)]
    if not coinciden:
        return {"estado": "no_encontrado"}
    if len({a.id for a in coinciden}) > 1:
        return {"estado": "varios"}
    a = coinciden[0]
    if _motivo_revision_turno(db, a):
        return {"estado": "requiere_revision"}
    p = a.patient
    tel = normalize_to_e164(data.requester_phone or "")
    d_req = "".join(filter(str.isdigit, tel))[-10:]
    d_ficha = "".join(filter(str.isdigit, p.phone or ""))[-10:]
    if d_ficha and d_req and d_ficha != d_req:
        logger.info("Turno del día: coincide el nombre pero la ficha tiene otro teléfono")
        return {"estado": "otro_telefono"}
    if not d_ficha and tel:
        p.phone = tel
        db.commit()
        logger.info("Turno del día: se cargó el teléfono en una ficha que no tenía (%s)", _ofuscar(tel))
    return {"estado": "asociado", "turno": {
        "id": str(a.id),
        "date": str(a.start_time),
        "status": a.status.value,
        "reason": a.reason,
        "location": a.location,
        "professional": a.professional.full_name if a.professional else "?",
        "paciente": f"{p.first_name} {p.last_name}".strip(),
    }}


class BotDerivarRequest(BaseModel):
    motivo: str
    resumen: str
    datos_aportados: Optional[str] = None
    requester_phone: Optional[str] = None


@router.post("/derivar", dependencies=[Depends(verify_bot_key)])
def bot_derivar(data: BotDerivarRequest, db: Session = Depends(get_db)):
    """Deja el caso para recepcion y devuelve si quedo registrado.

    El bot solo puede decirle al paciente que dejo la consulta si esto
    respondio ok. Antes "ya avisé" significaba nada mas que el bot se callaba.
    """
    from backend.models.derivacion import MotivoDerivacion
    from backend.services.derivaciones import crear_derivacion

    try:
        motivo = MotivoDerivacion(data.motivo)
    except ValueError:
        motivo = MotivoDerivacion.otro

    telefono = data.requester_phone or ""
    jid = telefono if "@" in telefono else f"{''.join(filter(str.isdigit, telefono))}@s.whatsapp.net"

    d = crear_derivacion(db, jid, motivo, data.resumen,
                         data.datos_aportados, telefono)
    if not d:
        raise HTTPException(500, "No se pudo registrar la consulta para recepción.")
    return {"status": "ok", "derivacion_id": str(d.id), "motivo": motivo.value}


@router.post("/availability", dependencies=[Depends(verify_bot_key)])
def bot_get_availability(data: BotAvailabilityRequest, db: Session = Depends(get_db)):
    # Always use Argentina timezone (UTC-3) as the reference date, never UTC
    from backend.services.appointment_service import get_clinic_now
    argentina_now = get_clinic_now()
    target_date = data.date if data.date else argentina_now.date().isoformat()
    # La sede la resuelve el backend: con una sola activa, lo que mande el bot
    # no puede partir la agenda en dos.
    from backend.services.appointment_service import sede_efectiva
    return get_available_slots(db, target_date, sede_efectiva(db, data.location), data.reason,
                              data.obra_social,
                              preferencia_horaria=data.preferencia_horaria,
                              profesional_pedido=data.profesional_pedido,
                              eligio_fecha=bool(data.date))


@router.post("/next-availability", dependencies=[Depends(verify_bot_key)])
def bot_next_availability(data: BotAvailabilityRequest, db: Session = Depends(get_db)):
    from backend.services.appointment_service import get_next_available_slots
    if data.date:
        try:
            datetime.fromisoformat(data.date[:10])
        except ValueError:
            raise HTTPException(422, "Fecha inválida: usar YYYY-MM-DD.")
    return get_next_available_slots(
        db, data.date or get_clinic_now().date().isoformat(), sede_efectiva(db, data.location),
        data.reason, data.obra_social or "Particular", data.preferencia_horaria,
        data.profesional_pedido, data.despues_de)
