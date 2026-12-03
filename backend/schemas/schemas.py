from pydantic import BaseModel, EmailStr, Field, field_validator
from uuid import UUID
from datetime import datetime, date, time
from typing import Optional
from backend.models.user import UserRole
from backend.models.appointment import AppointmentStatus, AppointmentChannel
from backend.models.odontogram import ToothFace, EntryCategory, ToothSymbol


# ═══════════════════════════════════════════════════════
# AUTH
# ═══════════════════════════════════════════════════════
class LoginRequest(BaseModel):
    email: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: "UserRead"


# ═══════════════════════════════════════════════════════
# USER
# ═══════════════════════════════════════════════════════
class UserCreate(BaseModel):
    email: str
    password: str = Field(min_length=6)
    full_name: str
    role: UserRole = UserRole.receptionist


class UserRead(BaseModel):
    id: UUID
    email: str
    full_name: str
    role: UserRole
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}


class UserUpdate(BaseModel):
    full_name: Optional[str] = None
    role: Optional[UserRole] = None
    is_active: Optional[bool] = None


# ═══════════════════════════════════════════════════════
# PATIENT
# ═══════════════════════════════════════════════════════
class PatientCreate(BaseModel):
    first_name: str
    last_name: str
    # Solo nombre y apellido son obligatorios. DNI y telefono los completa
    # recepcion cuando el paciente llega.
    dni: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    date_of_birth: Optional[date] = None
    address: Optional[str] = None
    city: Optional[str] = None
    insurance_name: Optional[str] = None
    insurance_number: Optional[str] = None
    medical_notes: Optional[str] = None
    # Crear la ficha aunque ya haya otra con el mismo nombre. Por default eso se
    # rechaza con 409 para que quien carga decida: son dos personas distintas
    # que se llaman igual, o es la misma y hay que usar la ficha que ya existe.
    force: bool = False


class PatientRead(BaseModel):
    id: UUID
    first_name: str
    last_name: str
    # Puede faltar: el bot da de alta con nombre + teléfono, y recepción
    # completa el DNI cuando el paciente llega con el documento.
    dni: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    date_of_birth: Optional[date] = None
    address: Optional[str] = None
    city: Optional[str] = None
    insurance_name: Optional[str] = None
    insurance_number: Optional[str] = None
    medical_notes: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class PatientUpdate(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    dni: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    date_of_birth: Optional[date] = None
    address: Optional[str] = None
    city: Optional[str] = None
    insurance_name: Optional[str] = None
    insurance_number: Optional[str] = None
    medical_notes: Optional[str] = None


# ═══════════════════════════════════════════════════════
# PROFESSIONAL
# ═══════════════════════════════════════════════════════
class ProfessionalCreate(BaseModel):
    full_name: str
    license_number: str
    specialties: list[str] = []
    phone: Optional[str] = None
    email: Optional[str] = None
    locations: list[str] = []
    notes: Optional[str] = None


class ProfessionalRead(BaseModel):
    id: UUID
    full_name: str
    license_number: str
    specialties: list[str]
    phone: Optional[str] = None
    email: Optional[str] = None
    locations: list[str]
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}


class ProfessionalUpdate(BaseModel):
    full_name: Optional[str] = None
    license_number: Optional[str] = None
    specialties: Optional[list[str]] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    locations: Optional[list[str]] = None
    is_active: Optional[bool] = None
    notes: Optional[str] = None


# ═══════════════════════════════════════════════════════
# APPOINTMENT
# ═══════════════════════════════════════════════════════
class AppointmentCreate(BaseModel):
    patient_id: UUID
    professional_id: UUID
    start_time: datetime
    duration_minutes: int = 30
    reason: Optional[str] = None
    # Confirmado por default: el loop de recordatorios solo notifica los
    # confirmados, asi que un turno "pendiente" nunca disparaba el aviso.
    status: AppointmentStatus = AppointmentStatus.confirmed
    channel: AppointmentChannel = AppointmentChannel.web
    location: Optional[str] = None
    notes: Optional[str] = None
    # Permite crear un sobreturno deliberado (dos turnos superpuestos) desde el
    # panel. Por default el horario ocupado se rechaza con 409; con force=True
    # se crea igual. Es una decisión humana explícita, no algo que el bot deba
    # poder hacer nunca: create_appointment_logic (el flujo del bot) no expone
    # este campo.
    force: bool = False


class AppointmentRead(BaseModel):
    id: UUID
    patient_id: UUID
    professional_id: UUID
    start_time: datetime
    duration_minutes: int
    reason: Optional[str] = None
    status: AppointmentStatus
    channel: AppointmentChannel
    location: Optional[str] = None
    insurance_name: Optional[str] = None
    notes: Optional[str] = None
    # Se cargo a proposito encima de otro turno. El panel lo muestra marcado.
    is_overbooking: bool = False
    created_at: datetime
    patient: Optional[PatientRead] = None
    professional: Optional[ProfessionalRead] = None
    treatment_priority: Optional[str] = None

    model_config = {"from_attributes": True}


class AppointmentUpdate(BaseModel):
    start_time: Optional[datetime] = None
    duration_minutes: Optional[int] = None
    reason: Optional[str] = None
    status: Optional[AppointmentStatus] = None
    location: Optional[str] = None
    insurance_name: Optional[str] = None
    notes: Optional[str] = None
    professional_id: Optional[UUID] = None
    force: bool = False  # ver AppointmentCreate.force


# ═══════════════════════════════════════════════════════
# ODONTOGRAM
# ═══════════════════════════════════════════════════════
class OdontogramEntryCreate(BaseModel):
    patient_id: UUID
    tooth_number: int = Field(ge=11, le=85)
    face: ToothFace
    symbol: ToothSymbol
    category: EntryCategory
    procedure_code: Optional[str] = None
    description: Optional[str] = None
    priority: Optional[str] = None
    professional_id: Optional[UUID] = None
    patient_consent: bool = False


class OdontogramEntryRead(BaseModel):
    id: UUID
    patient_id: UUID
    tooth_number: int
    face: ToothFace
    symbol: ToothSymbol
    category: EntryCategory
    procedure_code: Optional[str] = None
    description: Optional[str] = None
    priority: Optional[str] = None
    professional_id: Optional[UUID] = None
    patient_consent: bool
    created_at: datetime

    model_config = {"from_attributes": True}


class OdontogramEntryUpdate(BaseModel):
    procedure_code: Optional[str] = None
    description: Optional[str] = None
    priority: Optional[str] = None
    patient_consent: Optional[bool] = None



# ═══════════════════════════════════════════════════════
# ADMIN CONFIG / LOCATIONS / INSURANCES
# ═══════════════════════════════════════════════════════
class ConfigCreate(BaseModel):
    key: str
    value: str
    description: Optional[str] = None

class ConfigRead(BaseModel):
    key: str
    value: str
    description: Optional[str]
    model_config = {"from_attributes": True}

class LocationCreate(BaseModel):
    name: str
    address: Optional[str] = None
    phone: Optional[str] = None

class LocationRead(BaseModel):
    id: UUID
    name: str
    address: Optional[str]
    phone: Optional[str]
    is_active: bool
    model_config = {"from_attributes": True}

class InsuranceCreate(BaseModel):
    name: str
    code: Optional[str] = None

class InsuranceUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    is_active: Optional[bool] = None

class InsuranceRead(BaseModel):
    id: UUID
    name: str
    code: Optional[str]
    is_active: bool
    model_config = {"from_attributes": True}

# ═══════════════════════════════════════════════════════
# SEARCH / OMNIBOX
# ═══════════════════════════════════════════════════════
class SearchResult(BaseModel):
    type: str  # "patient" | "appointment" | "professional"
    id: UUID
    label: str
    detail: Optional[str] = None


# ═══════════════════════════════════════════════════════
# BOT SCHEMAS
# ═══════════════════════════════════════════════════════
class BotAppointmentRequest(BaseModel):
    # Todos opcionales: si el numero de WhatsApp ya identifica al paciente, el
    # bot no tiene que pedirle ningun dato. Solo hacen falta para dar de alta
    # a alguien nuevo.
    patient_name: Optional[str] = None
    patient_last_name: Optional[str] = None
    dni: Optional[str] = None
    phone: Optional[str] = None
    insurance_name: Optional[str] = None
    reason: str
    location: Optional[str] = "San Rafael"
    preferred_date: Optional[str] = None
    duration_minutes: int = 30
    # Número de WhatsApp real de la conversación (lo agrega el bot, no el paciente).
    # Se usa como identidad para verificar la propiedad de los turnos.
    requester_phone: Optional[str] = None
    # Profesional que pidió el paciente, tal como lo nombró ("Silvestro").
    # Si viene, el turno es con ese o no es.
    profesional_pedido: Optional[str] = None
    # Lo que pidió sobre día y horario, tal como lo dijo ("a la tarde, menos
    # martes y jueves"). Se revalida al crear, no solo al ofrecer.
    preferencia_horaria: Optional[str] = None
    # Aclaración para recepción que no cambia el tipo de turno (ej. ortodoncia:
    # "1ª consulta" o "2ª consulta o más"). Queda en las notas del turno.
    notes: Optional[str] = None

    # Lo dicta el paciente por WhatsApp y termina dibujado en el panel de
    # recepción: un "nombre" con etiquetas HTML era código ejecutándose ahí.
    @field_validator("patient_name", "patient_last_name", "reason", "insurance_name", "notes")
    @classmethod
    def _sin_etiquetas(cls, v):
        if v is not None and ("<" in v or ">" in v):
            raise ValueError("no puede contener < ni >")
        return v


class BotCancelRequest(BaseModel):
    # DNI opcional: si el numero de WhatsApp ya identifica al paciente no hace
    # falta pedirselo. Queda como respaldo para quien cambio de telefono.
    dni: Optional[str] = None
    appointment_id: Optional[UUID] = None
    requester_phone: Optional[str] = None


class BotRescheduleRequest(BaseModel):
    # Opcional, como al cancelar. Era obligatorio y el bot no pide DNI (lo
    # identifica el WhatsApp), asi que reprogramar devolvia 422 SIEMPRE: en la
    # simulacion del 22/10 ningun paciente pudo mover su turno por el bot.
    dni: Optional[str] = None
    appointment_id: UUID
    new_start_time: datetime
    requester_phone: Optional[str] = None


class BotQueryRequest(BaseModel):
    dni: Optional[str] = None  # ver BotCancelRequest.dni
    requester_phone: Optional[str] = None

class BotAvailabilityRequest(BaseModel):
    reason: str
    location: Optional[str] = "San Rafael"
    dni: Optional[str] = "ignore"
    date: Optional[str] = "" # YYYY-MM-DD or empty for today
    obra_social: Optional[str] = "Particular"
    # Franja que pidio el paciente: "manana", "tarde" o una hora ("18:45").
    # Sin esto el bot no tenia por donde pasar "necesito despues de las 18:45".
    preferencia_horaria: Optional[str] = None
    # Profesional que pidió el paciente. Sin esto la consulta devolvía los
    # horarios de cualquiera y el modelo los presentaba como si fueran de quien
    # se había pedido.
    profesional_pedido: Optional[str] = None
    despues_de: Optional[datetime] = None


# ═══════════════════════════════════════════════════════
# SCHEDULE & TIME-OFF
# ═══════════════════════════════════════════════════════
class ScheduleBlock(BaseModel):
    weekday: int          # 0=Lunes ... 6=Domingo
    start_time: time
    end_time: time


class ScheduleBlockRead(ScheduleBlock):
    id: UUID
    model_config = {"from_attributes": True}


class ProfessionalScheduleBlockRead(BaseModel):
    id: UUID
    weekday: int
    start_time: time
    end_time: time
    model_config = {"from_attributes": True}


class TimeOffCreate(BaseModel):
    professional_id: UUID
    date: date
    reason: Optional[str] = None


class TimeOffRead(BaseModel):
    id: UUID
    professional_id: UUID
    date: date
    reason: Optional[str] = None
    professional: Optional[ProfessionalRead] = None
    model_config = {"from_attributes": True}


class HolidayCreate(BaseModel):
    date: date
    description: Optional[str] = None


class HolidayRead(BaseModel):
    id: UUID
    date: date
    description: Optional[str] = None
    created_at: datetime
    model_config = {"from_attributes": True}


# ── Tipos de consulta ───────────────────────────────────────────────────────
# Motivo -> duracion -> especialidad. Antes la duracion y los sinonimos estaban
# hardcodeados: la clinica podia cargar profesionales pero no decir cuanto dura
# una endodoncia sin tocar el codigo.

class TipoConsultaCreate(BaseModel):
    nombre: str
    duracion_minutos: int = 15
    especialidad: str | None = None
    sinonimos: list[str] = []
    is_active: bool = True


class TipoConsultaUpdate(BaseModel):
    nombre: str | None = None
    duracion_minutos: int | None = None
    especialidad: str | None = None
    sinonimos: list[str] | None = None
    is_active: bool | None = None


class TipoConsultaRead(BaseModel):
    id: UUID
    nombre: str
    duracion_minutos: int
    especialidad: str | None = None
    sinonimos: list[str] = []
    is_active: bool

    model_config = {"from_attributes": True}
