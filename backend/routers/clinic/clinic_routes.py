"""Clinic-level routes: appointments, patients, odontogram, search."""
from uuid import UUID
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Body
from sqlalchemy.orm import Session
from sqlalchemy import func, or_

from backend.database import get_db
from backend.security import require_admin, require_clinic
from backend.models.patient import Patient
from backend.models.appointment import Appointment
from backend.models.odontogram import OdontogramEntry
from backend.models.professional import Professional
from backend.models.config import AppConfig
from backend.models.clinic_location import ClinicLocation
from backend.models.schedule import ClinicSchedule, ProfessionalTimeOff, ClinicHoliday
from backend.models.appointment import AppointmentStatus
from backend.models.insurance import Insurance
from backend.schemas.schemas import (
    PatientCreate, PatientRead, PatientUpdate,
    AppointmentCreate, AppointmentRead, AppointmentUpdate,
    OdontogramEntryCreate, OdontogramEntryRead, OdontogramEntryUpdate,
    ProfessionalRead, SearchResult,
    ScheduleBlock, ScheduleBlockRead, TimeOffCreate, TimeOffRead,
    InsuranceCreate, InsuranceUpdate, InsuranceRead,
    HolidayCreate, HolidayRead, LocationRead,
)

router = APIRouter(prefix="/api/clinic", tags=["Clínica"], dependencies=[Depends(require_clinic)])


# ═══════════════════════════════════════════════════════
# PATIENTS
# ═══════════════════════════════════════════════════════
# Tope duro de fichas por respuesta. La lista completa no se manda nunca: con
# la agenda de papel cargada son varios cientos de pacientes y el desplegable
# del modal se vuelve inusable. Quien busca, busca contra el servidor.
MAX_PACIENTES_POR_PAGINA = 200


@router.get("/patients", response_model=list[PatientRead])
def list_patients(
    q: Optional[str] = None,
    skip: int = 0,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    """Lista de pacientes, ordenada y paginada.

    El orden importa: sin ORDER BY, PostgreSQL devuelve las filas en el orden
    que le conviene, asi que "los primeros 50" era un conjunto arbitrario que
    ademas cambiaba entre llamadas. Los buscadores del panel filtraban sobre
    ese recorte y el paciente casi nunca estaba: se tipeaba el apellido y el
    desplegable quedaba vacio. Ahora la pagina es alfabetica y la busqueda la
    resuelve esta query, no el navegador.

    `q` busca por nombre, apellido o DNI, y tambien por "apellido nombre"
    escrito de corrido, que es como lo tipea recepcion.
    """
    query = db.query(Patient).filter(Patient.is_deleted == False)
    if q:
        entero = func.concat(Patient.last_name, " ", Patient.first_name)
        invertido = func.concat(Patient.first_name, " ", Patient.last_name)
        for palabra in q.split():
            patron = f"%{palabra}%"
            query = query.filter(
                or_(
                    Patient.first_name.ilike(patron),
                    Patient.last_name.ilike(patron),
                    Patient.dni.ilike(patron),
                    entero.ilike(patron),
                    invertido.ilike(patron),
                )
            )
    query = query.order_by(Patient.last_name, Patient.first_name)
    limit = max(1, min(limit, MAX_PACIENTES_POR_PAGINA))
    return query.offset(max(0, skip)).limit(limit).all()


@router.get("/patients/count")
def contar_patients(q: Optional[str] = None, db: Session = Depends(get_db)):
    """Cuantos pacientes hay. El dashboard mostraba el largo de la primera
    pagina —50— como si fuera el total, con 475 fichas cargadas.

    Va declarada ANTES que /patients/{patient_id}: FastAPI resuelve por orden y
    "count" entraria como patient_id, que espera un UUID.
    """
    query = db.query(Patient).filter(Patient.is_deleted == False)  # noqa: E712
    if q:
        query = query.filter(or_(
            Patient.first_name.ilike(f"%{q}%"),
            Patient.last_name.ilike(f"%{q}%"),
            Patient.dni.ilike(f"%{q}%"),
        ))
    return {"total": query.count()}


@router.get("/patients/{patient_id}", response_model=PatientRead)
def get_patient(patient_id: UUID, db: Session = Depends(get_db)):
    p = db.query(Patient).filter(Patient.id == patient_id, Patient.is_deleted == False).first()
    if not p:
        raise HTTPException(404, "Paciente no encontrado")
    return p


def _fichas_con_el_mismo_nombre(db: Session, nombre: str, apellido: str) -> list[Patient]:
    """Fichas activas que se llaman igual. Vacio si no hay ninguna.

    Usa la misma normalizacion que el bot (_nombre_normalizado): ignora
    mayusculas, acentos y el orden, asi que "Juan Rodriguez" y "RODRIGUEZ, juan"
    son la misma persona. Lo del orden importa: la agenda de papel viene escrita
    de las dos formas.
    """
    from backend.services.appointment_service import _nombre_normalizado

    buscado = _nombre_normalizado(nombre, apellido)
    if not buscado:
        return []
    return [
        p for p in db.query(Patient).filter(Patient.is_deleted == False).all()  # noqa: E712
        if _nombre_normalizado(p.first_name, p.last_name) == buscado
    ]


def _ya_existe(fichas: list[Patient], db: Session) -> HTTPException:
    """El 409 de "ya hay alguien con ese nombre", con las fichas que hay.

    Van los datos para que quien esta cargando pueda decidir: si es la misma
    persona usa la ficha que existe, y si de verdad es otra, crea igual. Una
    ficha duplicada parte la historia clinica en dos y despues hay que
    unificarla a mano (scripts/unificar_pacientes_duplicados.py).
    """
    detalle = []
    for p in fichas:
        detalle.append({
            "id": str(p.id),
            "first_name": p.first_name,
            "last_name": p.last_name,
            "dni": p.dni,
            "phone": p.phone,
            "insurance_name": p.insurance_name,
            "turnos": db.query(Appointment).filter(
                Appointment.patient_id == p.id,
                Appointment.is_deleted == False,  # noqa: E712
            ).count(),
        })
    quien = f"{fichas[0].last_name}, {fichas[0].first_name}"
    return HTTPException(409, {
        "message": (f"Ya existe una ficha de {quien}."
                    if len(fichas) == 1 else
                    f"Ya existen {len(fichas)} fichas de {quien}."),
        "puede_duplicar": True,
        "ya_existen": detalle,
    })


@router.post("/patients", response_model=PatientRead, status_code=201)
def create_patient(data: PatientCreate, db: Session = Depends(get_db)):
    # El chequeo de duplicado corre SOLO si vino un DNI. Con `data.dni` en None
    # el filtro se traducia a "dni IS NULL", asi que la primera ficha sin DNI
    # hacia rebotar a todas las siguientes con "DNI ya registrado" -- justo las
    # fichas que recepcion carga desde la agenda de papel.
    dni = (data.dni or "").strip() or None
    if dni and db.query(Patient).filter(
        Patient.dni == dni, Patient.is_deleted == False
    ).first():
        raise HTTPException(400, "DNI ya registrado")

    # Alguien con ese nombre ya cargado: se corta y se pregunta, en vez de
    # crear el duplicado en silencio. Es la otra mitad del problema que
    # scripts/unificar_pacientes_duplicados.py limpia despues; ahi hay 61
    # nombres repetidos que salieron de cargar sin mirar.
    if not data.force:
        repetidas = _fichas_con_el_mismo_nombre(db, data.first_name, data.last_name)
        if repetidas:
            raise _ya_existe(repetidas, db)

    campos = data.model_dump()
    campos.pop("force", None)  # es una bandera del request, no una columna
    # '' no es un dato: se guarda como NULL. Con el DNI ademas es obligatorio,
    # porque la columna es UNIQUE y varios '' chocarian entre si (varios NULL no).
    campos["dni"] = dni
    campos["phone"] = (campos.get("phone") or "").strip() or None
    patient = Patient(**campos)
    db.add(patient)
    db.commit()
    db.refresh(patient)
    return patient


@router.put("/patients/{patient_id}", response_model=PatientRead)
def update_patient(patient_id: UUID, data: PatientUpdate, db: Session = Depends(get_db)):
    p = db.query(Patient).filter(Patient.id == patient_id, Patient.is_deleted == False).first()
    if not p:
        raise HTTPException(404, "Paciente no encontrado")

    payload = data.model_dump(exclude_unset=True)

    # Vaciar un campo opcional lo deja en NULL, no en ''. Importa para el DNI:
    # la columna es UNIQUE y varios '' chocarian entre si, mientras que varios
    # NULL conviven. Ademas es la unica forma de limpiar los "TMP-xxxx" que el
    # alta rapida inventaba cuando el DNI era obligatorio.
    for campo in ("dni", "phone"):
        if campo in payload and not (payload[campo] or "").strip():
            payload[campo] = None

    # El DNI es único: si viene y cambia, verificar que no lo tenga otro paciente
    new_dni = payload.get("dni")
    if new_dni is not None:
        new_dni = new_dni.strip()
        if not new_dni:
            payload.pop("dni")
        elif new_dni != p.dni:
            existe = db.query(Patient).filter(
                Patient.dni == new_dni,
                Patient.id != patient_id,
                Patient.is_deleted == False,
            ).first()
            if existe:
                raise HTTPException(400, f"Ya existe otro paciente con el DNI {new_dni}")
            payload["dni"] = new_dni

    for key, val in payload.items():
        setattr(p, key, val)
    db.commit()
    db.refresh(p)
    return p


@router.delete("/patients/{patient_id}")
def soft_delete_patient(patient_id: UUID, db: Session = Depends(get_db)):
    p = db.query(Patient).filter(Patient.id == patient_id).first()
    if not p:
        raise HTTPException(404, "Paciente no encontrado")
    p.is_deleted = True
    db.commit()
    return {"detail": "Paciente eliminado (soft-delete)"}


# ═══════════════════════════════════════════════════════
# DERIVACIONES (lo que espera a una persona)
# ═══════════════════════════════════════════════════════
@router.get("/derivaciones")
def listar_derivaciones(incluir_resueltas: bool = False, db: Session = Depends(get_db)):
    """Bandeja "Necesita atención": lo que el bot no pudo resolver solo.

    Por cada caso se dice también si el bot está callado en ese chat y si la
    secretaria ya escribió en WhatsApp después de que se abrió el caso.
    """
    from backend.models.derivacion import Derivacion, EstadoDerivacion
    from backend.models.chat_session import ChatSession, ChatMessage, MessageRole
    from backend.routers.bot_routes import buscar_pacientes_por_telefono

    query = db.query(Derivacion).filter(Derivacion.is_deleted == False)  # noqa: E712
    if not incluir_resueltas:
        query = query.filter(Derivacion.estado == EstadoDerivacion.pendiente)

    ahora = datetime.utcnow()
    filas, nombres = [], {}
    for d in query.order_by(Derivacion.created_at.desc()).limit(200).all():
        sesion = db.query(ChatSession).filter(ChatSession.platform_user_id == d.remote_jid).first()
        pausado = sesion.paused_until if sesion and sesion.paused_until and sesion.paused_until > ahora else None
        respondida = False
        if sesion and d.created_at:
            respondida = db.query(ChatMessage).filter(
                ChatMessage.session_id == sesion.id,
                ChatMessage.role == MessageRole.system,
                ChatMessage.content == "[gestion_humana]",
                ChatMessage.created_at >= d.created_at,
            ).first() is not None
        # Solo para los pendientes (lo que se mira), una vez por teléfono.
        if d.estado == EstadoDerivacion.pendiente and d.telefono not in nombres:
            try:
                pacientes = buscar_pacientes_por_telefono(db, d.telefono)
                nombres[d.telefono] = " / ".join(
                    f"{p.first_name} {p.last_name}".strip() for p in pacientes[:2]) or None
            except Exception:
                nombres[d.telefono] = None
        nombre = nombres.get(d.telefono)
        filas.append({
            "id": str(d.id),
            "telefono": d.telefono,
            "paciente": nombre,
            "motivo": d.motivo.value,
            "resumen": d.resumen,
            "datos_aportados": d.datos_aportados,
            "estado": d.estado.value,
            "created_at": d.created_at.isoformat() if d.created_at else None,
            "resuelta_por": d.resuelta_por,
            "nota_de_cierre": d.nota_de_cierre,
            "bot_en_atencion_humana": d.estado == EstadoDerivacion.pendiente,
            "bot_pausado_hasta": pausado.isoformat() if pausado else None,
            "respondida_en_whatsapp": respondida,
        })
    return filas


def _sesion_de_derivacion(db: Session, derivacion_id: UUID):
    from backend.models.derivacion import Derivacion
    from backend.models.chat_session import ChatSession
    d = db.query(Derivacion).filter(Derivacion.id == derivacion_id).first()
    if not d:
        raise HTTPException(404, "Derivación no encontrada")
    sesion = db.query(ChatSession).filter(ChatSession.platform_user_id == d.remote_jid).first()
    return d, sesion


@router.post("/derivaciones/{derivacion_id}/tomar")
def tomar_derivacion(derivacion_id: UUID, datos: dict = Body(default={}),
                     db: Session = Depends(get_db)):
    """La secretaria toma el chat: el bot se calla hasta que toque Listo."""
    from datetime import timedelta
    from backend.services.config import get_config
    d, sesion = _sesion_de_derivacion(db, derivacion_id)
    if not sesion:
        # Sin conversación guardada todavía: se crea para poder callar al bot.
        from backend.routers.whatsapp_router import get_or_create_session
        sesion = get_or_create_session(db, d.remote_jid)
    try:
        minutos = max(1, int((get_config("MINUTOS_PAUSA_HUMANA", "480") or "480").strip()))
    except (TypeError, ValueError):
        minutos = 480
    sesion.paused_until = datetime.utcnow() + timedelta(minutes=minutos)
    db.commit()
    return {"status": "ok", "bot_pausado_hasta": sesion.paused_until.isoformat()}


@router.post("/derivaciones/{derivacion_id}/resolver")
def resolver_derivacion(derivacion_id: UUID, datos: dict = Body(default={}),
                        db: Session = Depends(get_db)):
    """Listo. Con `devolver_al_bot` (por defecto sí) el bot vuelve a contestar
    en ese chat y arranca limpio, sin el pedido viejo a medias."""
    from backend.services.derivaciones import resolver

    _d, sesion = _sesion_de_derivacion(db, derivacion_id)
    d = resolver(db, derivacion_id, por=datos.get("por"), nota=datos.get("nota"))
    if not d:
        raise HTTPException(404, "Derivación no encontrada")
    if sesion and datos.get("devolver_al_bot", True):
        from backend.routers.whatsapp_router import save_message, MARCA_DEVUELTO_AL_BOT
        from backend.models.chat_session import MessageRole
        save_message(db, sesion.id, MessageRole.system, MARCA_DEVUELTO_AL_BOT)
        sesion.paused_until = None
        sesion.context_data = None
        db.commit()
    return {"status": "ok"}


# ═══════════════════════════════════════════════════════
# APPOINTMENTS (AGENDA)
# ═══════════════════════════════════════════════════════
@router.get("/appointments", response_model=list[AppointmentRead])
def list_appointments(
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    professional_id: Optional[UUID] = None,
    patient_id: Optional[UUID] = None,
    status: Optional[str] = None,
    location: Optional[str] = None,
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
):
    query = db.query(Appointment).filter(Appointment.is_deleted == False)
    if date_from:
        query = query.filter(Appointment.start_time >= date_from)
    if date_to:
        query = query.filter(Appointment.start_time <= date_to)
    if professional_id:
        query = query.filter(Appointment.professional_id == professional_id)
    if patient_id:
        query = query.filter(Appointment.patient_id == patient_id)
    if status:
        query = query.filter(Appointment.status == status)
    if location:
        query = query.filter(Appointment.location == location)
    return query.order_by(Appointment.start_time).offset(skip).limit(limit).all()


@router.get("/appointments/{appt_id}", response_model=AppointmentRead)
def get_appointment(appt_id: UUID, db: Session = Depends(get_db)):
    a = db.query(Appointment).filter(Appointment.id == appt_id, Appointment.is_deleted == False).first()
    if not a:
        raise HTTPException(404, "Turno no encontrado")
    return a


def _assert_not_holiday(db: Session, when: datetime) -> None:
    """Corta el alta/reprogramacion si la fecha es feriado.

    El chequeo de feriados vivia solo en get_available_slots (el flujo del bot),
    asi que desde el panel se podian cargar turnos igual. Va aca, en el endpoint,
    para que valga para cualquier origen: agenda, dashboard o bot.
    """
    holiday = db.query(ClinicHoliday).filter(ClinicHoliday.date == when.date()).first()
    if holiday:
        detalle = f" ({holiday.description})" if holiday.description else ""
        raise HTTPException(
            400,
            f"El {when.strftime('%d/%m/%Y')} es feriado{detalle}. "
            "La clínica está cerrada, no se pueden agendar turnos.",
        )


def _motivo_de_conflicto(db: Session, start: datetime, duration_minutes: int,
                        location: str | None, professional_id,
                        exclude_id=None) -> str | None:
    """Por que ese horario esta ocupado, o None si esta libre.

    Misma regla que usa el bot para ofrecer horarios, para que el panel y el bot
    no se contradigan: la cantidad de turnos simultaneos permitidos sale de
    CHAIRS_PER_LOCATION (default 1) y ademas nunca se duplica un profesional.
    """
    from backend.services.appointment_service import (
        get_day_appointments, get_chairs_per_location, slot_conflict,
    )
    del_dia = get_day_appointments(db, start.date(), location)
    return slot_conflict(
        del_dia, start, duration_minutes or 30, get_chairs_per_location(db),
        [professional_id] if professional_id else None, exclude_id,
    )


def _assert_slot_free(db: Session, start: datetime, duration_minutes: int,
                      location: str | None, professional_id, exclude_id=None) -> None:
    """Corta el alta/reprogramacion si el horario ya esta ocupado."""
    motivo = _motivo_de_conflicto(db, start, duration_minutes, location,
                                  professional_id, exclude_id)
    if motivo:
        raise _ocupado(start, motivo)


def _quien_autoriza(usuario) -> str:
    """Con que nombre queda registrado el sobreturno.

    Sale de la sesion del panel, no de nada que venga en el request: es lo que
    hace que un sobreturno tenga siempre una persona identificable detras.
    """
    return (getattr(usuario, "email", None)
            or getattr(usuario, "full_name", None)
            or "panel")


def _ocupado(start: datetime, motivo: str) -> HTTPException:
    """El 409 de horario ocupado, en un formato que el panel sabe leer.

    `puede_sobreturno` es lo que le permite al panel ofrecer "cargalo igual como
    sobreturno" en vez de dejar a recepcion sin salida. Se manda como dato y no
    dentro del texto para no depender de como este redactado el mensaje.
    """
    return HTTPException(409, {
        "message": f"{start.strftime('%d/%m/%Y %H:%M')}: {motivo}",
        "puede_sobreturno": True,
    })


def _guardar_turno(db: Session, appt: Appointment) -> Appointment:
    """Guarda el turno traduciendo el rechazo de la base a un 409 legible.

    La restriccion EXCLUDE es la ultima barrera contra la doble reserva, y salta
    cuando dos altas simultaneas pasan las dos la validacion previa. Sin esto el
    usuario veia un 500 y un turno que no se creo sin explicacion.
    """
    from sqlalchemy.exc import IntegrityError
    db.add(appt)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _ocupado(appt.start_time, "ese horario se ocupó recién, mientras cargabas este turno")
    db.refresh(appt)
    return appt


@router.post("/appointments", response_model=AppointmentRead, status_code=201)
def create_appointment(data: AppointmentCreate, db: Session = Depends(get_db),
                       usuario=Depends(require_clinic)):
    # Validate patient and professional exist
    if not db.query(Patient).filter(Patient.id == data.patient_id, Patient.is_deleted == False).first():
        raise HTTPException(404, "Paciente no encontrado")
    if not db.query(Professional).filter(Professional.id == data.professional_id, Professional.is_deleted == False).first():
        raise HTTPException(404, "Profesional no encontrado")

    _assert_not_holiday(db, data.start_time)

    # El horario ocupado se rechaza, salvo que quien carga el turno insista:
    # ahi es un sobreturno deliberado y queda marcado como tal. Marcarlo importa
    # tanto como permitirlo — es lo que despues distingue "el consultorio decidio
    # doblar ese horario" de "se colo una doble reserva".
    conflicto = _motivo_de_conflicto(db, data.start_time, data.duration_minutes,
                                     data.location, data.professional_id)
    if conflicto and not data.force:
        raise _ocupado(data.start_time, conflicto)

    campos = data.model_dump()
    campos.pop("force", None)  # no es una columna del modelo, solo una bandera del request
    # Forzar un horario que estaba libre no crea ningun sobreturno: la marca
    # sale de que HAYA habido un conflicto, no de que se haya mandado force.
    campos["is_overbooking"] = bool(conflicto)
    # Y queda registrado quien lo autorizo. La base lo exige para que
    # is_overbooking pueda ser true, asi que un sobreturno sin una persona
    # detras no puede existir — y el bot no tiene como escribir este dato.
    campos["overbooking_autorizado_por"] = _quien_autoriza(usuario) if conflicto else None
    return _guardar_turno(db, Appointment(**campos))


def _turno_futuro(a) -> bool:
    """Avisar la cancelacion de un turno que ya paso es un mensaje cobrado que
    no le sirve a nadie: pasaba al limpiar turnos viejos desde el panel."""
    from backend.services.appointment_service import get_clinic_now
    return bool(a.start_time) and a.start_time > get_clinic_now()


@router.put("/appointments/{appt_id}", response_model=AppointmentRead)
async def update_appointment(appt_id: UUID, data: AppointmentUpdate,
                             db: Session = Depends(get_db),
                             usuario=Depends(require_clinic)):
    a = db.query(Appointment).filter(Appointment.id == appt_id, Appointment.is_deleted == False).first()
    if not a:
        raise HTTPException(404, "Turno no encontrado")
    
    was_cancelled = False
    if getattr(data, "status", None) == "cancelled" and a.status != "cancelled":
        was_cancelled = True

    # Reprogramar hacia un feriado tampoco se permite (salvo que se cancele).
    campos = data.model_dump(exclude_unset=True)
    campos.pop("force", None)  # no es una columna del modelo, solo una bandera del request
    if campos.get("start_time") and not was_cancelled:
        _assert_not_holiday(db, campos["start_time"])
        conflicto = _motivo_de_conflicto(
            db,
            campos["start_time"],
            campos.get("duration_minutes", a.duration_minutes),
            campos.get("location", a.location),
            campos.get("professional_id", a.professional_id),
            exclude_id=a.id,   # el propio turno no se cuenta como conflicto
        )
        if conflicto and not data.force:
            raise _ocupado(campos["start_time"], conflicto)
        # Se recalcula en cada movida: un sobreturno que se corre a un horario
        # libre deja de ser un sobreturno, y al reves. Si no, la marca quedaba
        # pegada al turno para siempre.
        #
        # Recepcion puede mover a un horario ocupado un turno que creo el bot:
        # la decision es suya, no del canal por el que se cargo el turno. Por
        # eso lo que se registra es quien autoriza, no de donde vino el turno.
        campos["is_overbooking"] = bool(conflicto)
        campos["overbooking_autorizado_por"] = _quien_autoriza(usuario) if conflicto else None

    for key, val in campos.items():
        setattr(a, key, val)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(a)

    if was_cancelled and _turno_futuro(a) and a.patient and a.patient.phone:
        try:
            from backend.services.whatsapp import send_whatsapp_message
            msg_text = f"Hola {a.patient.first_name}, te informamos que tu turno del {a.start_time.strftime('%Y-%m-%d %H:%M')} en la sede {a.location} ha sido cancelado desde la clínica. Por favor, contactate con nosotros si deseas reprogramarlo."
            await send_whatsapp_message(a.patient.phone, msg_text)
        except Exception as e:
            print(f"Error notifying patient of cancellation: {e}")

    return a


@router.delete("/appointments/{appt_id}")
async def soft_delete_appointment(appt_id: UUID, db: Session = Depends(get_db)):
    a = db.query(Appointment).filter(Appointment.id == appt_id).first()
    if not a:
        raise HTTPException(404, "Turno no encontrado")
    avisar = a.status != "cancelled" and _turno_futuro(a)
    a.is_deleted = True
    a.status = "cancelled"
    db.commit()

    if avisar and a.patient and a.patient.phone:
        try:
            from backend.services.whatsapp import send_whatsapp_message
            msg_text = f"Hola {a.patient.first_name}, te informamos que tu turno del {a.start_time.strftime('%Y-%m-%d %H:%M')} en la sede {a.location} ha sido cancelado desde la clínica. Por favor, contactate con nosotros si deseas reprogramarlo."
            await send_whatsapp_message(a.patient.phone, msg_text)
        except Exception as e:
            print(f"Error notifying patient of cancellation: {e}")

    return {"detail": "Turno eliminado (soft-delete)"}


@router.delete("/appointments/{appt_id}/permanente", dependencies=[Depends(require_admin)])
def hard_delete_appointment(appt_id: UUID, db: Session = Depends(get_db)):
    """Borra el turno de la base para siempre. No es lo mismo que cancelar.

    Cancelar (o el soft-delete de arriba) deja el registro: sirve para
    historial y para no perder el rastro de por qué el paciente no vino. Esto
    es para lo que no debería haber quedado ahí ni como cancelado: turnos de
    prueba, duplicados por un doble clic, datos cargados mal. No hay vuelta
    atrás, así que queda restringido a admin.
    """
    a = db.query(Appointment).filter(Appointment.id == appt_id).first()
    if not a:
        raise HTTPException(404, "Turno no encontrado")
    db.delete(a)
    db.commit()
    return {"detail": "Turno borrado definitivamente"}


# ═══════════════════════════════════════════════════════
# ODONTOGRAM
# ═══════════════════════════════════════════════════════
@router.get("/odontogram/{patient_id}", response_model=list[OdontogramEntryRead])
def get_odontogram(patient_id: UUID, db: Session = Depends(get_db)):
    return db.query(OdontogramEntry).filter(
        OdontogramEntry.patient_id == patient_id,
        OdontogramEntry.is_deleted == False,
    ).order_by(OdontogramEntry.created_at).all()


@router.post("/odontogram", response_model=OdontogramEntryRead, status_code=201)
def create_odontogram_entry(data: OdontogramEntryCreate, db: Session = Depends(get_db)):
    entry = OdontogramEntry(**data.model_dump())
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return entry


@router.post("/odontogram/bulk", response_model=list[OdontogramEntryRead], status_code=201)
def create_odontogram_entries_bulk(data: list[OdontogramEntryCreate], db: Session = Depends(get_db)):
    entries = []
    for item in data:
        entry = OdontogramEntry(**item.model_dump())
        db.add(entry)
        entries.append(entry)
    db.commit()
    for entry in entries:
        db.refresh(entry)
    return entries


@router.put("/odontogram/{entry_id}", response_model=OdontogramEntryRead)
def update_odontogram_entry(entry_id: UUID, data: OdontogramEntryUpdate, db: Session = Depends(get_db)):
    e = db.query(OdontogramEntry).filter(OdontogramEntry.id == entry_id, OdontogramEntry.is_deleted == False).first()
    if not e:
        raise HTTPException(404, "Entrada no encontrada")
    
    for key, val in data.model_dump(exclude_unset=True).items():
        setattr(e, key, val)
        
    db.commit()
    db.refresh(e)
    return e


@router.delete("/odontogram/{entry_id}")
def soft_delete_odontogram_entry(entry_id: UUID, db: Session = Depends(get_db)):
    e = db.query(OdontogramEntry).filter(OdontogramEntry.id == entry_id).first()
    if not e:
        raise HTTPException(404, "Entrada no encontrada")
    e.is_deleted = True
    db.commit()
    return {"detail": "Entrada eliminada (soft-delete)"}


# ═══════════════════════════════════════════════════════
# PROFESSIONALS (READ for clinic staff)
# ═══════════════════════════════════════════════════════
@router.get("/professionals", response_model=list[ProfessionalRead])
def list_professionals_clinic(db: Session = Depends(get_db)):
    return db.query(Professional).filter(Professional.is_deleted == False, Professional.is_active == True).all()


# ═══════════════════════════════════════════════════════
# BOT SETTINGS (subconjunto de configs editable por el personal de clínica)
# Solo estas claves NO sensibles. Las API keys y demás quedan en /admin.
# ═══════════════════════════════════════════════════════
CLINIC_EDITABLE_CONFIGS = [
    "BOT_IS_ACTIVE",
    "ADMIN_NOTIFY_NUMBERS",
    "REMINDER_HOURS_BEFORE",
    "TELEFONO_CONSULTORIO",
    "MINUTOS_PAUSA_HUMANA",
    "EXCEPCIONES_TRAMITES",
]


@router.get("/bot-settings")
def get_bot_settings(db: Session = Depends(get_db)):
    rows = db.query(AppConfig).filter(AppConfig.key.in_(CLINIC_EDITABLE_CONFIGS)).all()
    values = {r.key: r.value for r in rows}
    return {k: values.get(k, "") for k in CLINIC_EDITABLE_CONFIGS}


@router.post("/bot-settings")
def set_bot_settings(data: dict = Body(...), db: Session = Depends(get_db)):
    # Solo se aceptan las claves de la lista blanca; el resto se ignora.
    for key in CLINIC_EDITABLE_CONFIGS:
        if key not in data:
            continue
        val = str(data[key])
        conf = db.query(AppConfig).filter(AppConfig.key == key).first()
        if conf:
            conf.value = val
        else:
            db.add(AppConfig(key=key, value=val))
    db.commit()
    return {"status": "ok"}


# ═══════════════════════════════════════════════════════
# HORARIOS (schedule) Y AUSENCIAS (time-off)
# ═══════════════════════════════════════════════════════
@router.get("/schedule", response_model=list[ScheduleBlockRead])
def get_schedule(db: Session = Depends(get_db)):
    return db.query(ClinicSchedule).filter(ClinicSchedule.is_active == True).order_by(
        ClinicSchedule.weekday, ClinicSchedule.start_time
    ).all()


@router.put("/schedule", response_model=list[ScheduleBlockRead])
def replace_schedule(blocks: list[ScheduleBlock], db: Session = Depends(get_db)):
    """Reemplaza toda la grilla horaria por la lista recibida."""
    for b in blocks:
        if b.end_time <= b.start_time:
            raise HTTPException(400, f"El horario de fin debe ser mayor al de inicio (día {b.weekday}).")
    db.query(ClinicSchedule).delete()
    for b in blocks:
        db.add(ClinicSchedule(weekday=b.weekday, start_time=b.start_time, end_time=b.end_time))
    db.commit()
    return db.query(ClinicSchedule).order_by(ClinicSchedule.weekday, ClinicSchedule.start_time).all()


@router.get("/time-off", response_model=list[TimeOffRead])
def list_time_off(db: Session = Depends(get_db)):
    from datetime import date as _date
    return db.query(ProfessionalTimeOff).filter(
        ProfessionalTimeOff.date >= _date.today()
    ).order_by(ProfessionalTimeOff.date).all()


@router.post("/time-off", response_model=TimeOffRead, status_code=201)
def create_time_off(data: TimeOffCreate, db: Session = Depends(get_db)):
    existing = db.query(ProfessionalTimeOff).filter(
        ProfessionalTimeOff.professional_id == data.professional_id,
        ProfessionalTimeOff.date == data.date,
    ).first()
    if existing:
        return existing
    off = ProfessionalTimeOff(professional_id=data.professional_id, date=data.date, reason=data.reason)
    db.add(off)
    db.commit()
    db.refresh(off)
    return off


@router.delete("/time-off/{off_id}")
def delete_time_off(off_id: UUID, db: Session = Depends(get_db)):
    off = db.query(ProfessionalTimeOff).filter(ProfessionalTimeOff.id == off_id).first()
    if not off:
        raise HTTPException(404, "Ausencia no encontrada")
    db.delete(off)
    db.commit()
    return {"detail": "Ausencia eliminada"}


@router.get("/agenda-config")
def get_agenda_config(db: Session = Depends(get_db)):
    """Parametros de agenda que el frontend necesita para pintar conflictos.

    CHAIRS_PER_LOCATION vive en AppConfig, que es admin-only (/api/admin/configs).
    La agenda la usa cualquier rol de la clinica para saber si dos turnos
    superpuestos son un problema real (mas turnos que sillones) o algo que la
    sede puede absorber, asi que necesita un endpoint no restringido a admin.
    """
    from backend.services.appointment_service import get_chairs_per_location
    return {"chairs_per_location": get_chairs_per_location(db)}


# ═══════════════════════════════════════════════════════
# FERIADOS (días feriados de la clínica, aplica a TODOS los profesionales)
# ═══════════════════════════════════════════════════════
@router.get("/locations", response_model=list[LocationRead])
def list_clinic_locations(db: Session = Depends(get_db)):
    """Sedes activas. El endpoint de /admin/locations es admin-only y la agenda
    la usa tambien recepcion, que necesita elegir sede al cargar un turno."""
    return db.query(ClinicLocation).filter(
        ClinicLocation.is_active == True,
        ClinicLocation.is_deleted == False,
    ).order_by(ClinicLocation.name).all()


@router.get("/holidays", response_model=list[HolidayRead])
def list_holidays(db: Session = Depends(get_db)):
    from datetime import date as _date
    return db.query(ClinicHoliday).filter(
        ClinicHoliday.date >= _date.today()
    ).order_by(ClinicHoliday.date).all()


@router.post("/holidays", response_model=HolidayRead, status_code=201)
def create_holiday(data: HolidayCreate, db: Session = Depends(get_db)):
    existing = db.query(ClinicHoliday).filter(ClinicHoliday.date == data.date).first()
    if existing:
        return existing
    holiday = ClinicHoliday(date=data.date, description=data.description)
    db.add(holiday)
    db.commit()
    db.refresh(holiday)
    return holiday


@router.delete("/holidays/{holiday_id}")
def delete_holiday(holiday_id: UUID, db: Session = Depends(get_db)):
    holiday = db.query(ClinicHoliday).filter(ClinicHoliday.id == holiday_id).first()
    if not holiday:
        raise HTTPException(404, "Feriado no encontrado")
    db.delete(holiday)
    db.commit()
    return {"detail": "Feriado eliminado"}


@router.get("/reschedule-list", response_model=list[AppointmentRead])
def reschedule_list(db: Session = Depends(get_db)):
    """Turnos afectados por ausencias: mismo profesional y fecha, aún activos."""
    from datetime import date as _date, datetime as _dt, time as _time
    offs = db.query(ProfessionalTimeOff).filter(ProfessionalTimeOff.date >= _date.today()).all()
    result = []
    for off in offs:
        day_start = _dt.combine(off.date, _time(0, 0))
        day_end = _dt.combine(off.date, _time(23, 59, 59))
        appts = db.query(Appointment).filter(
            Appointment.professional_id == off.professional_id,
            Appointment.is_deleted == False,
            Appointment.status.in_([AppointmentStatus.pending, AppointmentStatus.confirmed]),
            Appointment.start_time >= day_start,
            Appointment.start_time <= day_end,
        ).all()
        result.extend(appts)
    result.sort(key=lambda a: a.start_time)
    return result


# ═══════════════════════════════════════════════════════
# OBRAS SOCIALES / MUTUALES (gestionables por el personal de clínica)
# ═══════════════════════════════════════════════════════
@router.get("/insurances", response_model=list[InsuranceRead])
def clinic_list_insurances(db: Session = Depends(get_db)):
    return db.query(Insurance).filter(Insurance.is_deleted == False).all()


@router.post("/insurances", response_model=InsuranceRead, status_code=201)
def clinic_create_insurance(data: InsuranceCreate, db: Session = Depends(get_db)):
    existing = db.query(Insurance).filter(Insurance.name.ilike(data.name)).first()
    if existing:
        if existing.is_deleted:
            existing.is_deleted = False
            existing.is_active = True
            existing.code = data.code
            db.commit()
            db.refresh(existing)
            return existing
        raise HTTPException(400, "Ya existe una obra social con ese nombre")
    ins = Insurance(**data.model_dump())
    db.add(ins)
    db.commit()
    db.refresh(ins)
    return ins


@router.put("/insurances/{ins_id}", response_model=InsuranceRead)
def clinic_update_insurance(ins_id: UUID, data: InsuranceUpdate, db: Session = Depends(get_db)):
    ins = db.query(Insurance).filter(Insurance.id == ins_id, Insurance.is_deleted == False).first()
    if not ins:
        raise HTTPException(404, "Obra social no encontrada")
    if data.name is not None and data.name.lower() != ins.name.lower():
        dup = db.query(Insurance).filter(Insurance.name.ilike(data.name)).first()
        if dup and not dup.is_deleted:
            raise HTTPException(400, "Ya existe una obra social con ese nombre")
    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(ins, key, value)
    db.commit()
    db.refresh(ins)
    return ins


@router.delete("/insurances/{ins_id}")
def clinic_delete_insurance(ins_id: UUID, db: Session = Depends(get_db)):
    ins = db.query(Insurance).filter(Insurance.id == ins_id).first()
    if ins:
        ins.is_deleted = True
        db.commit()
    return {"detail": "Obra social eliminada"}


# ═══════════════════════════════════════════════════════
# OMNIBOX SEARCH
# ═══════════════════════════════════════════════════════
@router.get("/search", response_model=list[SearchResult])
def omnibox_search(q: str = Query(min_length=2), db: Session = Depends(get_db)):
    from backend.services.appointment_service import get_clinic_now

    results: list[SearchResult] = []
    pattern = f"%{q}%"
    ahora = get_clinic_now()

    # Search patients — también por "apellido nombre" de corrido, como la lista.
    entero = func.concat(Patient.last_name, " ", Patient.first_name)
    invertido = func.concat(Patient.first_name, " ", Patient.last_name)
    patients = db.query(Patient).filter(
        Patient.is_deleted == False,  # noqa: E712
        or_(
            Patient.first_name.ilike(pattern),
            Patient.last_name.ilike(pattern),
            Patient.dni.ilike(pattern),
            entero.ilike(pattern),
            invertido.ilike(pattern),
        )
    ).order_by(Patient.last_name, Patient.first_name).limit(10).all()

    for p in patients:
        # 380 de las 446 fichas activas vienen de la agenda de papel y no tienen
        # DNI: el detalle del resultado decia literalmente "DNI: None".
        base = f"DNI: {p.dni}" if p.dni else (p.phone or "sin DNI ni teléfono")
        prox = (
            db.query(Appointment)
            .filter(
                Appointment.patient_id == p.id,
                Appointment.is_deleted == False,  # noqa: E712
                Appointment.start_time >= ahora,
                Appointment.status != AppointmentStatus.cancelled,
            )
            .order_by(Appointment.start_time)
            .first()
        )
        if prox:
            cuando = prox.start_time.strftime("%d/%m %H:%M")
            quien = prox.professional.full_name if prox.professional else ""
            motivo = (prox.reason or "").strip()
            partes = [f"próximo: {cuando}"]
            if quien:
                partes.append(quien)
            if motivo:
                partes.append(motivo)
            detail = " · ".join(partes)
        else:
            detail = f"{base} · sin turnos futuros"

        results.append(SearchResult(
            type="patient", id=p.id,
            label=f"{p.last_name}, {p.first_name}",
            detail=detail,
        ))

    # Search professionals
    profs = db.query(Professional).filter(
        Professional.is_deleted == False,  # noqa: E712
        Professional.full_name.ilike(pattern),
    ).limit(5).all()
    for pr in profs:
        results.append(SearchResult(
            type="professional", id=pr.id,
            label=pr.full_name,
            detail=", ".join(pr.specialties or []),
        ))

    return results
