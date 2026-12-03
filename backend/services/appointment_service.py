
import re
from datetime import date, datetime, timedelta, timezone, time as py_time
import logging
from sqlalchemy.orm import Session
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from backend.models.patient import Patient
from backend.models.appointment import Appointment, AppointmentStatus, AppointmentChannel
from backend.models.professional import Professional
from backend.models.schedule import ClinicSchedule, ProfessionalSchedule, ProfessionalTimeOff, ClinicHoliday
from backend.models.config import AppConfig

logger = logging.getLogger(__name__)

# El ruteo por motivo sale de las especialidades que cada profesional tiene
# cargadas en su ficha (Profesionales -> Especialidades), no de un mapa fijo en
# el codigo. Asi la clinica lo cambia sola sin tocar el backend.
_STOPWORDS = {"de", "del", "la", "el", "y", "e", "los", "las", "un", "una",
              "en", "para", "por", "con", "al", "a"}


def _sin_acentos(texto: str) -> str:
    import unicodedata
    return "".join(
        c for c in unicodedata.normalize("NFD", texto or "")
        if unicodedata.category(c) != "Mn"
    ).lower()


def _palabras(texto: str) -> list[str]:
    limpio = "".join(c if c.isalnum() else " " for c in _sin_acentos(texto))
    return [p for p in limpio.split() if p not in _STOPWORDS and len(p) >= 3]


def _distancia(a: str, b: str, tope: int = 2) -> int:
    """Distancia de edicion acotada (cuantas letras hay que cambiar)."""
    if abs(len(a) - len(b)) > tope:
        return tope + 1
    previa = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        actual = [i]
        for j, cb in enumerate(b, 1):
            actual.append(min(
                previa[j] + 1,          # borrar
                actual[j - 1] + 1,      # insertar
                previa[j - 1] + (ca != cb),  # sustituir
            ))
        if min(actual) > tope:
            return tope + 1
        previa = actual
    return previa[-1]


def _misma_palabra(a: str, b: str) -> bool:
    """True si son la misma palabra, tolerando plural y errores de tipeo.

    Los pacientes escriben "estraccion", "extraciones" o "limpiesa" y antes
    ninguna de esas coincidia, asi que el turno se ruteaba a cualquiera. Se
    aceptan hasta 1-2 letras de diferencia segun el largo, que cubre los typos
    comunes sin confundir palabras realmente distintas.
    """
    if a == b:
        return True
    # Prefijo comun largo: cubre singular/plural (extraccion / extracciones).
    n = min(len(a), len(b))
    if n >= 5 and a[:n] == b[:n]:
        return True
    # Errores de tipeo: 1 letra en palabras cortas, 2 en las largas.
    if n < 5:
        return False
    tope = 1 if n <= 7 else 2
    return _distancia(a, b, tope) <= tope


# Como dice el paciente lo que necesita, vs. como esta cargada la especialidad.
# Es texto libre en WhatsApp: nadie escribe "Extraccion", escriben "sacar una
# muela". Se puede ampliar sin tocar nada mas.
SINONIMOS = {
    "extraccion": ["sacar", "sacarme", "muela", "cordal", "extraer", "extraigan", "quitar"],
    "limpieza": ["limpiar", "limpieza", "sarro", "profilaxis", "higiene", "blanquear"],
    "arreglos": ["arreglo", "arreglar", "caries", "tapar", "empaste", "roto", "rotura"],
    "conducto": ["conducto", "endodoncia", "nervio", "matar el nervio"],
    "ortodoncia": ["ortodoncia", "brackets", "aparato", "alinear", "invisalign"],
    "protesis": ["protesis", "placa", "dentadura", "puente", "implante"],
    "control": ["control", "revision", "chequeo", "consulta", "ver", "duele", "dolor"],
}


def _expandir_con_sinonimos(palabras: list[str]) -> set[str]:
    """Agrega el termino "canonico" cuando el paciente uso una forma coloquial."""
    ampliado = set(palabras)
    for canonico, variantes in SINONIMOS.items():
        for v in variantes:
            if any(_misma_palabra(_sin_acentos(v), p) for p in palabras):
                ampliado.add(canonico)
                break
    return ampliado


def _especialidad_coincide(especialidad: str, palabras_motivo: list[str]) -> bool:
    """True si todas las palabras significativas de la especialidad estan en el motivo.

    Se exigen todas para evitar falsos positivos: "tratamiento de conducto" no
    matchea con "tratamiento de caries" porque falta "conducto".
    """
    requeridas = _palabras(especialidad)
    if not requeridas:
        return False
    disponibles = _expandir_con_sinonimos(palabras_motivo)
    return all(
        any(_misma_palabra(req, pal) for pal in disponibles)
        for req in requeridas
    )


def match_insurance(nombre: str, db: Session):
    """Busca la obra social entre las activas. Devuelve el registro o None.

    La comparacion la hacia el modelo contra una lista dentro del prompt, y se
    le escapaban casos: aceptaba obras sociales que la clinica no atiende. Aca
    es deterministico. Tolera mayusculas, acentos y variantes como "OSDE 210",
    pero no confunde nombres parecidos: "osep" y "osde" no matchean entre si.
    """
    from backend.models.insurance import Insurance

    buscado = " ".join(_sin_acentos(nombre or "").split())
    if not buscado:
        return None

    # Se compara por palabras completas, no por substring: "OSPE" es una obra
    # social distinta de "OSPELSYM" y no debe darse por cubierta. Ante la duda
    # conviene devolver None: el bot avisa que no esta cubierta y el paciente
    # corrige, que es mejor que agendar con una cobertura que no se atiende.
    palabras_buscado = _palabras_distintivas(buscado)

    activas = db.query(Insurance).filter(Insurance.is_active == True).all()

    # Primero el nombre (o el codigo) exacto, contra TODAS. Antes se cortaba en
    # la primera que coincidiera por palabras, y el orden de la tabla decidia.
    for ins in activas:
        if buscado == " ".join(_sin_acentos(ins.name).split()):
            return ins
        if ins.code and _sin_acentos(ins.code).strip() == buscado:
            return ins

    # Despues por palabras, sin las genericas. "tv salud" se quedaba solo con
    # "salud" ("tv" es corta) y esa palabra esta en Jerarquicos Salud, SanCor
    # Salud, Federada Salud...: todas se guardaban como "tv salud".
    if not palabras_buscado:
        return None
    candidatos = []
    for ins in activas:
        palabras_candidato = _palabras_distintivas(" ".join(_sin_acentos(ins.name).split()))
        if not palabras_candidato:
            continue
        # "OSDE 210" contiene a "OSDE"; "Swiss" es parte de "Swiss Medical".
        if palabras_candidato <= palabras_buscado or palabras_buscado <= palabras_candidato:
            candidatos.append((len(palabras_candidato & palabras_buscado), ins))
    if not candidatos:
        return None
    candidatos.sort(key=lambda c: -c[0])
    # Dos igual de buenas: ante la duda no se adivina (ver arriba).
    if len(candidatos) > 1 and candidatos[0][0] == candidatos[1][0]:
        return None
    return candidatos[0][1]


# Palabras que comparten muchas obras sociales y no identifican a ninguna.
_PALABRAS_GENERICAS = {
    "salud", "obra", "social", "medical", "medica", "medico", "servicios",
    "prepaga", "plan", "the", "del", "los", "las",
}


def _palabras_distintivas(texto: str) -> set[str]:
    return {p for p in texto.split() if len(p) >= 3 and p not in _PALABRAS_GENERICAS}


def obras_sociales_frecuentes(db: Session, limite: int = 8) -> list[str]:
    """Las obras sociales que mas aparecen en los turnos ya agendados.

    Con 45 cargadas no entran en una lista de WhatsApp (el tope son 10 filas),
    pero en la practica un puñado cubre a casi todos los pacientes. Se ordenan
    por uso real en vez de alfabeticamente, asi el que busca la suya la
    encuentra de una y el resto usa el buscador.
    """
    from backend.models.insurance import Insurance
    from sqlalchemy import func

    activas = {
        _sin_acentos(i.name): i.name
        for i in db.query(Insurance).filter(Insurance.is_active == True).all()  # noqa: E712
        if i.name.lower() != "particular"
    }
    if not activas:
        return []

    usos = (
        db.query(Appointment.insurance_name, func.count(Appointment.id).label("n"))
        .filter(Appointment.insurance_name.isnot(None),
                Appointment.is_deleted == False)  # noqa: E712
        .group_by(Appointment.insurance_name)
        .order_by(func.count(Appointment.id).desc())
        .all()
    )

    ordenadas, vistas = [], set()
    for nombre, _ in usos:
        clave = _sin_acentos(nombre or "")
        if clave in activas and clave not in vistas:
            ordenadas.append(activas[clave])
            vistas.add(clave)
        if len(ordenadas) >= limite:
            return ordenadas

    # Se completa con el resto, alfabetico, hasta llegar al limite.
    for clave, nombre in sorted(activas.items()):
        if clave not in vistas:
            ordenadas.append(nombre)
            if len(ordenadas) >= limite:
                break
    return ordenadas


def _puntaje_obra_social(buscado: str, candidato: str) -> int:
    """Que tan bien matchea lo que escribio el paciente. 0 = no matchea.

    El ranking privilegia el prefijo por sobre la distancia de edicion, porque
    los errores reales no son de una letra: alguien escribe "ospeysin" buscando
    "OSPELSYM" (tres sustituciones), pero acierta las primeras cuatro. Corregir
    tipeos ahi no sirve; buscar por como empieza, si.
    """
    if not buscado or not candidato:
        return 0
    if buscado == candidato:
        return 100
    if candidato.startswith(buscado) or buscado.startswith(candidato):
        return 90
    if buscado in candidato or candidato in buscado:
        return 70
    # Alguna palabra del candidato empieza como lo buscado ("swiss" -> "Swiss Medical").
    if any(p.startswith(buscado) or buscado.startswith(p)
           for p in candidato.split() if len(p) >= 3):
        return 60
    # Prefijo compartido de al menos 4 letras: "ospe" une "ospeysin" y "ospelsym".
    comun = 0
    for a, b in zip(buscado, candidato):
        if a != b:
            break
        comun += 1
    if comun >= 4:
        return 40 + comun
    # Recien al final, un tipeo corto de verdad.
    if len(buscado) >= 5 and _distancia(buscado, candidato, 2) <= 2:
        return 30
    return 0


def buscar_obras_sociales(db: Session, texto: str, limite: int = 10) -> list[str]:
    """Las obras sociales activas que se parecen a lo que escribio el paciente."""
    from backend.models.insurance import Insurance

    buscado = " ".join(_sin_acentos(texto or "").split())
    if not buscado:
        return []

    puntuadas = []
    for ins in db.query(Insurance).filter(Insurance.is_active == True).all():  # noqa: E712
        if ins.name.lower() == "particular":
            continue
        puntaje = _puntaje_obra_social(buscado, " ".join(_sin_acentos(ins.name).split()))
        if ins.code:
            puntaje = max(puntaje, _puntaje_obra_social(buscado, _sin_acentos(ins.code).strip()))
        if puntaje:
            puntuadas.append((puntaje, ins.name))

    # Si alguna EMPIEZA con lo que escribio, se devuelven solo esas. Cada letra
    # que agrega el paciente tiene que acotar la lista, no dejarla igual: con
    # "ospel" buscando OSPELSYM, el ranking suelto devolvia tambien OSPE,
    # OSPRERA y OSPACA, y la busqueda no servia para nada.
    prefijo = [n for p, n in puntuadas if p >= 90 and
               " ".join(_sin_acentos(n).split()).startswith(buscado)]
    if prefijo:
        return sorted(prefijo)[:limite]

    puntuadas.sort(key=lambda x: (-x[0], x[1]))
    return [nombre for _, nombre in puntuadas[:limite]]


def find_professionals_for_reason(reason: str, db: Session) -> list[Professional]:
    """Profesionales que atienden ese motivo, segun sus especialidades cargadas.

    Si ninguno matchea (motivo vacio, generico o especialidad no cargada) se
    devuelven todos los activos: es preferible ofrecer turno con cualquiera
    antes que dejar al paciente sin respuesta.
    """
    activos = db.query(Professional).filter(
        Professional.is_deleted == False,
        Professional.is_active == True,
    ).order_by(Professional.full_name).all()

    palabras = _palabras(reason or "")
    if not palabras:
        return activos

    # Primero por la tabla de tipos: si el paciente dijo "sacar una muela", eso
    # lleva a "Extraccion" y de ahi a quien tenga esa especialidad cargada. Es
    # el puente que la clinica configura desde el panel.
    tipo = _tipo_para_motivo(db, reason)
    if tipo and tipo.especialidad:
        del_tipo = [
            p for p in activos
            if any(_especialidad_coincide(e, _palabras(tipo.especialidad))
                   for e in (p.specialties or []))
        ]
        if del_tipo:
            return del_tipo

    coinciden = [
        p for p in activos
        if any(_especialidad_coincide(e, palabras) for e in (p.specialties or []))
    ]
    return coinciden or activos


def route_professional(reason: str, db: Session) -> Professional | None:
    """El profesional asignado a un motivo. Si lo atienden varios, el primero."""
    candidatos = find_professionals_for_reason(reason, db)
    return candidatos[0] if candidatos else None


import httpx
from zoneinfo import ZoneInfo

CLINIC_TZ = ZoneInfo("America/Argentina/Buenos_Aires")


def get_clinic_now() -> datetime:
    """Hora actual de la clinica (Argentina), naive, desde el reloj del sistema.

    Antes se consultaba worldtimeapi.org con timeout de 3s y cache de 10'. Un
    HTTP en el camino de cada mensaje solo para saber la hora: si el servicio
    tardaba, el paciente esperaba; si fallaba, caia a un offset fijo. El reloj
    del contenedor (UTC, sincronizado) mas la zona horaria es determinista y
    no depende de nadie.
    """
    return datetime.now(CLINIC_TZ).replace(tzinfo=None)

def get_chairs_per_location(db: Session) -> int:
    """Cuantos turnos pueden solaparse en una misma sede (sillones disponibles).

    Configurable desde el panel con la clave CHAIRS_PER_LOCATION. El default es 1
    (un solo sillon: cualquier solapamiento ocupa el horario), pero una clinica
    con varios sillones puede subirlo sin tocar codigo.
    """
    cfg = db.query(AppConfig).filter(AppConfig.key == "CHAIRS_PER_LOCATION").first()
    try:
        return max(1, int((cfg.value if cfg and cfg.value else "1").strip()))
    except (TypeError, ValueError):
        return 1


def sede_por_defecto(db: Session) -> str | None:
    """El nombre de la unica sede activa, o None si hay varias.

    El consultorio tiene una sola sede. El bot, sin embargo, traia
    "San Rafael" escrito a mano en cuatro lugares, mientras la agenda real se
    cargaba como "Silprodent": dos nombres para el mismo lugar, dos agendas
    separadas, y el bot ofreciendo como libres horarios ya tomados.

    Con una sola sede activa el backend la resuelve solo y el bot no puede
    equivocarse. Si algun dia hay dos, esto devuelve None y el parametro vuelve
    a mandar.
    """
    from backend.models.clinic_location import ClinicLocation

    activas = db.query(ClinicLocation).filter(
        ClinicLocation.is_active == True,   # noqa: E712
        ClinicLocation.is_deleted == False,  # noqa: E712
    ).all()
    return activas[0].name if len(activas) == 1 else None


def sede_efectiva(db: Session, pedida: str | None) -> str | None:
    """La sede que corresponde usar, mande lo que mande quien llama.

    Con una sola sede activa, esa gana siempre: es la unica que existe, y
    aceptar otro nombre solo sirve para volver a partir la agenda.
    """
    unica = sede_por_defecto(db)
    if unica:
        return unica
    return pedida


def misma_sede(a: str | None, b: str | None) -> bool:
    """Si dos nombres de sede se refieren al mismo lugar.

    La comparacion era `location == location` a secas, y eso partio la agenda
    en dos: la misma sede esta cargada como "San Rafael" (382 turnos),
    "Silprodent" (194) y "Silproden" (16, con la 't' faltante). El bot agenda
    siempre en "San Rafael", asi que no veia el 87% de los turnos futuros y
    ofrecia como libres horarios ya tomados. Paso de verdad: el turno del
    01/09 a las 11:00 se agendo encima de uno de 10:30 a 11:30 cargado como
    "Silprodent".

    Una sede en NULL cuenta como cualquiera: son los turnos que se cargaron
    antes de que el formulario pidiera sede, y contarlos como ocupados es lo
    conservador.

    Esto NO unifica sedes distintas de verdad: solo hace que una diferencia de
    mayusculas, acentos, espacios o un typo deje de crear una agenda paralela.
    """
    if a is None or b is None:
        return True
    return _sin_acentos(" ".join(a.split())).lower() == _sin_acentos(" ".join(b.split())).lower()


def get_day_appointments(db: Session, day, location: str | None):
    """Turnos activos de una sede en un dia, para calcular ocupacion.

    El filtro por sede se hace en Python y no en SQL para poder normalizar el
    nombre: ver misma_sede(). Un dia tiene pocas decenas de turnos, asi que
    traerlos y filtrarlos no cambia nada en la practica.
    """
    start_of_day = datetime.combine(day, py_time(0, 0))
    end_of_day = datetime.combine(day, py_time(23, 59, 59))
    del_dia = db.query(Appointment).filter(
        Appointment.is_deleted == False,
        Appointment.status.in_([AppointmentStatus.pending, AppointmentStatus.confirmed]),
        Appointment.start_time >= start_of_day,
        Appointment.start_time <= end_of_day,
    ).all()
    return [a for a in del_dia if misma_sede(a.location, location)]


def overlapping_appointments(appointments, start: datetime, duration_minutes: int, exclude_id=None):
    """De una lista ya cargada, los que se pisan con el rango dado."""
    end = start + timedelta(minutes=duration_minutes)
    return [
        a for a in appointments
        if a.id != exclude_id
        and start < a.start_time + timedelta(minutes=a.duration_minutes or 30)
        and a.start_time < end
    ]


def slot_conflict(appointments, start: datetime, duration_minutes: int, chairs: int,
                  professional_ids=None, exclude_id=None, de_todas_las_sedes=None) -> str | None:
    """Motivo por el que el horario no esta libre, o None si se puede agendar.

    professional_ids son los profesionales que podrian tomar ese turno. Si el
    motivo lo atienden varios (por ejemplo Limpieza, que hacen los dos), el
    horario recien se considera ocupado cuando estan todos ocupados.
    """
    solapan = overlapping_appointments(appointments, start, duration_minutes, exclude_id)

    # El limite de sillones manda: es fisico, no depende de quien atienda.
    if len(solapan) >= chairs:
        if chairs == 1:
            return "Ya hay un turno agendado en ese horario."
        return f"No hay sillones libres en ese horario (hay {chairs})."

    if professional_ids:
        # Un profesional no está en dos lugares: sus turnos cuentan aunque la
        # sede esté escrita de otra forma ("Silproden"). Si no, se ofrecía un
        # horario que la base después rechazaba ("se acaba de ocupar", 24/11).
        propios = overlapping_appointments(de_todas_las_sedes, start, duration_minutes, exclude_id) \
            if de_todas_las_sedes is not None else solapan
        ocupados = {a.professional_id for a in propios}
        if all(pid in ocupados for pid in professional_ids):
            return "El profesional ya tiene otro turno en ese horario."
    return None


def _nombre_normalizado(nombre: str, apellido: str) -> str:
    """'Claudio  LUNA' y 'claudio luna' son la misma persona."""
    return " ".join(sorted(_palabras(f"{nombre or ''} {apellido or ''}")))


def _misma_persona_ya_cargada(db: Session, telefono: str | None,
                              nombre: str, apellido: str):
    """La ficha existente que corresponde a esta persona, si la hay.

    Se usa justo antes de crear una ficha nueva. Exige que coincidan el telefono
    normalizado Y el nombre: en una familia el numero es el mismo, asi que
    buscar solo por telefono uniria a la madre con el hijo.
    """
    from backend.services.whatsapp import normalize_to_e164

    buscado = _nombre_normalizado(nombre, apellido)
    if not telefono or not buscado:
        return None

    objetivo = normalize_to_e164(telefono)
    if not objetivo:
        return None

    for p in db.query(Patient).filter(Patient.is_deleted == False).all():  # noqa: E712
        if not p.phone or normalize_to_e164(p.phone) != objetivo:
            continue
        if _nombre_normalizado(p.first_name, p.last_name) == buscado:
            return p
    return None


# Cuanto dura un turno cuyo motivo no matchea ningun tipo cargado. Es el mismo
# valor que tenia el codigo para lo generico (una consulta o control).
DURACION_POR_DEFECTO = 15


def tipos_consulta_activos(db: Session):
    """Los tipos de consulta cargados en el panel, o [] si la tabla no existe.

    Tolera que la tabla no este todavia (base vieja sin migrar): en ese caso el
    codigo cae en los valores hardcodeados de siempre y nada se rompe.
    """
    from backend.models.tipo_consulta import TipoConsulta
    try:
        return db.query(TipoConsulta).filter(
            TipoConsulta.is_deleted == False,  # noqa: E712
            TipoConsulta.is_active == True,    # noqa: E712
        ).all()
    except Exception:
        return []


# Sinónimos anatómicos débiles: solos apuntan a Extracción ("sacarme una muela"),
# pero si el paciente también nombró un tratamiento ("conducto muela") no pueden
# ganar. Caso real 16/09: "tratamiento de conducto muela" caía en Extracción
# porque "muela" aparece antes que Conducto en la tabla.
_SINONIMOS_DEBILES_MOTIVO = {
    "muela", "muelas", "cordal", "cordales", "diente", "dientes", "pieza", "piezas",
}


def _tipo_para_motivo(db: Session, reason: str):
    """El tipo de consulta que corresponde a lo que dijo el paciente.

    Si varios tipos matchean (ej. Conducto por "conducto" y Extracción por
    "muela"), gana el de mayor puntaje: una palabra de tratamiento pesa más
    que un sinónimo anatómico débil.
    """
    palabras = _palabras(reason or "")
    if not palabras:
        return None

    # El nombre exacto de un tipo gana siempre. Sin esto, "Consulta por
    # conducto" podia caer en "Conducto" (60') por el sinonimo "conducto",
    # segun como estuvieran cargados los sinonimos en el panel.
    for tipo in tipos_consulta_activos(db):
        if _sin_acentos(tipo.nombre) == _sin_acentos(reason or ""):
            return tipo

    mejores: list[tuple[int, object]] = []
    for tipo in tipos_consulta_activos(db):
        candidatos = [tipo.nombre] + list(tipo.sinonimos or [])
        score = 0
        matcheo = False
        for c in candidatos:
            c_norm = _sin_acentos(c)
            # Un sinonimo de varias palabras ("consulta por conducto") cuenta
            # solo si estan TODAS. Comparado entero por prefijo, cualquier
            # "consulta" le sumaba: "una consulta para que lo revisen" a un
            # chico de 8 años quedo como Consulta por conducto (simulacion 22/10).
            partes = _palabras(c_norm)
            if len(partes) > 1:
                if all(any(_misma_palabra(w, p) for p in palabras) for w in partes):
                    matcheo = True
                    score += 10
                continue
            for p in palabras:
                if not _misma_palabra(c_norm, p):
                    continue
                matcheo = True
                if p in _SINONIMOS_DEBILES_MOTIVO or c_norm in _SINONIMOS_DEBILES_MOTIVO:
                    score += 1
                else:
                    score += 10
        if not matcheo:
            continue
        nombre_norm = _sin_acentos(tipo.nombre or "")
        if any(_misma_palabra(nombre_norm, p) for p in palabras):
            score += 5
        mejores.append((score, tipo))

    if not mejores:
        return None
    # Empate: gana el tipo con especialidad. "Control de ortodoncia" empataba
    # entre Control y Ortodoncia, y por orden alfabetico quedaba Control, que
    # puede atender cualquiera: el turno se le dio a quien no hace ortodoncia.
    mejores.sort(key=lambda x: (-x[0], 0 if x[1].especialidad else 1, x[1].nombre or ""))
    return mejores[0][1]


def duracion_para_motivo(reason: str, db: Session | None = None) -> int:
    """Cuanto dura un turno segun el motivo.

    Sale de la tabla tipos_consulta, que la clinica edita desde el panel. Si no
    se pasa `db` (o la tabla todavia no existe) se usan los valores que estaban
    hardcodeados, para no cambiar el comportamiento de golpe.
    """
    if db is not None:
        cargados = tipos_consulta_activos(db)
        if cargados:
            # La tabla manda: si la clinica cargo sus tipos, el codigo no puede
            # contradecirla. Sin esto, desactivar un tipo desde el panel no
            # tenia efecto —el respaldo hardcodeado devolvia la duracion vieja—
            # y la configuracion del panel era decorativa.
            tipo = _tipo_para_motivo(db, reason)
            return tipo.duracion_minutos if tipo else DURACION_POR_DEFECTO
    return _duracion_hardcodeada(reason)


def _duracion_hardcodeada(reason: str) -> int:
    """Respaldo por si la tabla tipos_consulta todavia no existe o no matchea.

    Son los valores que vivieron en el codigo hasta que se hicieron
    configurables. Se conservan para que una base sin migrar siga funcionando.
    """
    reason_lower = (reason or "").lower()
    if any(x in reason_lower for x in ["extracc", "ortodoncia", "implante", "prótesis", "protesis"]):
        return 30
    # Consulta de evaluación por conducto (derivado) ≠ realizar el tratamiento.
    if "consulta" in reason_lower and any(
        x in reason_lower for x in ["conducto", "endodoncia"]
    ):
        return 30
    if any(x in reason_lower for x in ["conducto", "endodoncia"]):
        return 60
    return 15


# Pedido del consultorio: el tratamiento de conducto (60') SIEMPRE va despues
# de una consulta por conducto (30'), venga derivado o no. En esa consulta se
# hace el odontograma y se pide la autorizacion a la obra social (10/11/2026:
# "tiene que ser la consulta si o si, ya venga derivado o no").
# Por eso el turno de 1 hora solo se da si el sistema registra esa consulta.
MOTIVO_CONSULTA_CONDUCTO = "Consulta por conducto"
MOTIVO_TRATAMIENTO_CONDUCTO = "Conducto"

# Lo que ve el paciente. Si el modelo la parafrasea y pierde los tiempos, el
# codigo la repone textual (arnes 21/09: "¿Vení derivado o es para realizar el
# tratamiento directamente?", sin 30' ni 1 hora).
PREGUNTA_CONDUCTO_PACIENTE = (
    "Para el tratamiento de conducto primero hay que hacer una consulta de "
    "30 minutos, aunque vengas derivado: ahí se hace el odontograma y se pide "
    "la autorización a la obra social. Después, el tratamiento se agenda con "
    "1 hora. ¿Ya hiciste esa consulta con nosotros?"
)

PREGUNTA_CONDUCTO = (
    "Antes de ofrecer horarios, decile exactamente esto: "
    f"«{PREGUNTA_CONDUCTO_PACIENTE}» "
    "Si todavía no la hizo, registrá motivo='Consulta por conducto' (30'). "
    "Si dice que ya la hizo, registrá motivo='Conducto' (60'): el sistema "
    "verifica que la consulta figure. "
    "🚫 PROHIBIDO asumir ni registrar 'Conducto' / 'tratamiento de conducto' a secas."
)

# Cuando dice que ya hizo la consulta pero el sistema no la tiene.
TEXTO_SIN_CONSULTA_PREVIA = (
    "No encuentro registrada una consulta por conducto a tu nombre, y el "
    "tratamiento solo se puede agendar después de esa consulta de 30 minutos. "
    "Te doy un turno para la consulta de 30 minutos. Si ya la hiciste, avisame "
    "para revisar ese registro por este mismo chat."
)
RAZON_SIN_CONSULTA_PREVIA = (
    "El paciente dice que ya hizo la consulta por conducto, pero NO figura en "
    "el sistema, así que NO se puede dar el turno de 1 hora. Decile exactamente: "
    f"«{TEXTO_SIN_CONSULTA_PREVIA}» "
    "Si quiere la consulta, registrá motivo='Consulta por conducto' (30')."
)

_MARCAS_CONSULTA_CONDUCTO = (
    "consulta", "evaluacion", "evaluar", "evaluarlo", "derivado", "derivada",
    "derivaron", "derivacion", "me deriv", "me mando", "me mandaron",
    "que me vean", "para verlo", "para evaluarlo",
)

# Ojo: NO incluir "tratamiento" solo — "tratamiento de conducto" es la frase
# ambigua que usa casi todo el mundo y no alcanza para decidir 30 vs 60.
_MARCAS_TRATAMIENTO_CONDUCTO = (
    "realizar", "realizarmelo", "realizarse", "hacerme", "hacermelo",
    "hacerlo", "ya me dijeron", "ya me indicaron", "ya me confirmaron",
    "ya para el", "para hacerme", "para realizar", "completar el conducto",
    "matar el nervio", "matarme el nervio", "matarle el nervio",
)


# Los botones que el bot muestra con la pregunta. El texto que vuelve al tocar
# uno es exactamente este, y se resuelve sin pasar por el modelo.
BOTON_CONSULTA_CONDUCTO = "Necesito la consulta"
BOTON_TRATAMIENTO_CONDUCTO = "Ya hice la consulta"

# Respuestas CORTAS a la pregunta ("¿ya hiciste la consulta?"). Solo valen
# cuando el ultimo dicho es breve: "tratamiento" a secas contesta la pregunta,
# pero "quiero un tratamiento de conducto" es la frase ambigua inicial.
# Las afirmativas/negativas sueltas se comparan enteras: "si" o "no" como
# subcadena aparecen dentro de cualquier palabra.
_RESPUESTA_SI = {"si", "si ya", "si la hice", "si ya la hice", "ya", "ya la hice", "ya hice"}
_RESPUESTA_NO = {"no", "no todavia", "todavia no", "aun no", "no la hice", "no aun", "nop"}
_RESPUESTA_CORTA_TRATAMIENTO = (
    "tratamiento", "1 hora", "una hora", "1 hs", "1hs", "60", "hacerme",
    "hacermelo", "realizar", "realizarlo", "el conducto", "ya hice",
    "ya la hice", "ya tuve", "ya me la hice", "ya fui",
)
_RESPUESTA_CORTA_CONSULTA = (
    "consulta", "evaluacion", "derivad", "30", "media hora", "revision",
    "que me vean", "control", "necesito",
)
_MAX_PALABRAS_RESPUESTA_CORTA = 4


def _menciona_conducto(texto: str) -> bool:
    t = _sin_acentos(texto or "")
    return any(p in t for p in ("conducto", "endodoncia", "nervio"))


def _tiene_marca(texto: str, marcas: tuple[str, ...]) -> bool:
    t = _sin_acentos(texto or "")
    return any(m in t for m in marcas)


def _respuesta_corta_a_la_pregunta(ultimo: str):
    """60 / 30 / None segun una respuesta breve a la pregunta de conducto."""
    t = " ".join(_sin_acentos(ultimo or "").split())
    if not t or len(t.split()) > _MAX_PALABRAS_RESPUESTA_CORTA:
        return None
    if t == _sin_acentos(BOTON_TRATAMIENTO_CONDUCTO):
        return 60
    if t == _sin_acentos(BOTON_CONSULTA_CONDUCTO):
        return 30
    sin_signos = t.strip(" .,!¡?¿")
    if sin_signos in _RESPUESTA_NO:
        return 30
    if sin_signos in _RESPUESTA_SI:
        return 60
    if _tiene_marca(t, _RESPUESTA_CORTA_TRATAMIENTO):
        return 60
    if _tiene_marca(t, _RESPUESTA_CORTA_CONSULTA):
        return 30
    return None


def resolver_ambiguiedad_conducto(propuesto: str, dichos: list[str] | None = None):
    """Si el motivo propuesto es de conducto, exige consulta (30') vs tratamiento (60').

    Devuelve None si el pedido no es de conducto (sigue el flujo normal).
    Si es conducto y ya aclaró, {"ok": True, "motivo", "duracion"}.
    Si es conducto y sigue ambiguo, {"ok": False, "razon": PREGUNTA_CONDUCTO}.
    """
    dichos = [d for d in (dichos or []) if d]
    # Solo cuando el modelo intenta registrar un motivo de conducto. Si el
    # paciente lo mencionó antes pero ahora agenda otra cosa, no interferimos.
    if not _menciona_conducto(propuesto or ""):
        return None

    # Lo ultimo que dijo, si es breve, contesta la pregunta y gana.
    corta = _respuesta_corta_a_la_pregunta(dichos[-1] if dichos else "")
    if corta == 60:
        return {"ok": True, "motivo": MOTIVO_TRATAMIENTO_CONDUCTO, "duracion": 60}
    if corta == 30:
        return {"ok": True, "motivo": MOTIVO_CONSULTA_CONDUCTO, "duracion": 30}

    junto = " ".join([propuesto or ""] + dichos)
    es_consulta = _tiene_marca(junto, _MARCAS_CONSULTA_CONDUCTO)
    es_tratamiento = _tiene_marca(junto, _MARCAS_TRATAMIENTO_CONDUCTO)

    # Si aparecen las dos, gana realizar el tratamiento: "me derivaron para
    # hacerme el conducto" es turno de 60', no de evaluación.
    if es_tratamiento:
        return {
            "ok": True,
            "motivo": MOTIVO_TRATAMIENTO_CONDUCTO,
            "duracion": 60,
        }
    if es_consulta:
        return {
            "ok": True,
            "motivo": MOTIVO_CONSULTA_CONDUCTO,
            "duracion": 30,
        }
    return {"ok": False, "motivo": None, "razon": PREGUNTA_CONDUCTO}


def tuvo_consulta_por_conducto(db: Session, pacientes: list) -> bool:
    """True si alguno de esos pacientes ya tuvo una consulta por conducto.

    Cuenta si el turno ya paso y no fue cancelado ni ausente. No se exige
    "completed": recepcion no siempre marca los turnos atendidos.
    """
    ids = [p.id for p in pacientes or []]
    if not ids:
        return False
    previos = (
        db.query(Appointment)
        .filter(
            Appointment.patient_id.in_(ids),
            Appointment.start_time <= datetime.now(),
            Appointment.status.notin_([AppointmentStatus.cancelled, AppointmentStatus.no_show]),
        )
        .all()
    )
    return any(
        _sin_acentos(a.reason or "") == _sin_acentos(MOTIVO_CONSULTA_CONDUCTO)
        for a in previos
    )


DIAS_DE_LA_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes",
                     "sábado", "domingo"]


def buscar_profesional(db: Session, texto: str):
    """La ficha del profesional que nombro el paciente, o None.

    El paciente escribe "el doctor Silvestro", "la Dra. Murad" o "silvestro" a
    secas. Se compara contra las palabras del nombre completo ignorando
    mayusculas, acentos y los tratamientos.

    También tolera un typo leve del apellido (caso real: "Silvestre" por
    "Silvestro"). Sin eso el bot decía que no existía o improvisaba.
    """
    if not (texto or "").strip():
        return None

    from difflib import SequenceMatcher

    tratamientos = {"dr", "dra", "doctor", "doctora", "el", "la", "con", "drama"}
    pedidas = [p for p in _palabras(texto) if p not in tratamientos]
    if not pedidas:
        return None

    activos = db.query(Professional).filter(
        Professional.is_deleted == False,  # noqa: E712
        Professional.is_active == True,    # noqa: E712
    ).all()

    def _cerca(pedida: str, suya: str) -> bool:
        if pedida == suya or pedida in suya or suya in pedida:
            return True
        if len(pedida) < 5 or len(suya) < 5:
            return False
        return SequenceMatcher(None, pedida, suya).ratio() >= 0.85

    for p in activos:
        suyas = set(_palabras(p.full_name)) - tratamientos
        # Alcanza con que coincida el apellido: nadie escribe el nombre completo.
        if any(_cerca(pedida, suya) for pedida in pedidas for suya in suyas):
            return p
    return None


def nombres_profesionales_activos(db: Session) -> str:
    """"Dr. X y Dra. Y": para decirle al paciente quienes atienden de verdad.

    Charla 21/09: pidio "el doctor Sosa", que no existe, y el bot le dijo que
    "no estaba disponible". El paciente se fue creyendo que Sosa atiende aca.
    """
    activos = db.query(Professional).filter(
        Professional.is_deleted == False,  # noqa: E712
        Professional.is_active == True,    # noqa: E712
    ).order_by(Professional.full_name).all()
    nombres = [p.full_name for p in activos]
    if not nombres:
        return ""
    if len(nombres) == 1:
        return nombres[0]
    return ", ".join(nombres[:-1]) + f" y {nombres[-1]}"


def mensaje_profesional_inexistente(db: Session, pedido: str) -> str:
    quienes = nombres_profesionales_activos(db)
    return (
        f"No hay ningún profesional llamado '{pedido}' en la clínica. "
        f"Atienden: {quienes}. Decíselo al paciente con esas palabras "
        f"(🚫 NO digas que 'no está disponible': no existe) y preguntale con "
        f"quién quiere."
    )


def dias_que_atiende(db: Session, profesional) -> list[str]:
    """Los dias de la semana en que trabaja, en palabras y sin repetir.

    Se usa para poder decirle al paciente "el Dr. Silvestro atiende miercoles,
    jueves y viernes" en vez de mandarlo a otro dia sin explicar por que.
    """
    filas = db.query(ProfessionalSchedule).filter(
        ProfessionalSchedule.professional_id == profesional.id,
        ProfessionalSchedule.is_active == True,  # noqa: E712
    ).all()
    dias = sorted({f.weekday for f in filas})
    return [DIAS_DE_LA_SEMANA[d] for d in dias if 0 <= d <= 6]


def franjas_del_dia(db: Session, day, candidatos):
    """Franjas horarias en las que hay alguien que pueda atender ese dia.

    Extraido de get_available_slots para que la validacion del alta use
    exactamente el mismo criterio con el que se ofrecieron los horarios.
    """
    weekday = day.weekday()
    schedule_rows = db.query(ClinicSchedule).filter(
        ClinicSchedule.weekday == weekday,
        ClinicSchedule.is_active == True,  # noqa: E712
    ).order_by(ClinicSchedule.start_time).all()
    clinic_shifts = [(r.start_time, r.end_time) for r in schedule_rows]

    if not candidatos:
        return clinic_shifts

    def _franjas_si_no_ausente(p):
        ausente = db.query(ProfessionalTimeOff).filter(
            ProfessionalTimeOff.professional_id == p.id,
            ProfessionalTimeOff.date == day,
        ).first()
        if ausente:
            return []
        return _franjas_del_profesional(db, p.id, weekday, clinic_shifts)

    return _unir_franjas([_franjas_si_no_ausente(p) for p in candidatos])


def _atiende_en(db: Session, profesional, start: datetime, duration_minutes: int) -> bool:
    """Si ese profesional efectivamente trabaja ese dia y a esa hora.

    Mira su grilla propia (ProfessionalSchedule) y sus ausencias puntuales, no
    el horario general de la clinica. La diferencia importa cuando cada uno
    tiene sus dias asignados y no atienden juntos: el dia figura como habil
    porque atiende ALGUNO, pero eso no significa que atienda cualquiera.
    """
    if not profesional or not profesional.is_active or profesional.is_deleted:
        return False
    ausente = db.query(ProfessionalTimeOff).filter(
        ProfessionalTimeOff.professional_id == profesional.id,
        ProfessionalTimeOff.date == start.date(),
    ).first()
    if ausente:
        return False

    weekday = start.weekday()
    clinic_shifts = [
        (r.start_time, r.end_time)
        for r in db.query(ClinicSchedule).filter(
            ClinicSchedule.weekday == weekday,
            ClinicSchedule.is_active == True,  # noqa: E712
        ).all()
    ]
    franjas = _franjas_del_profesional(db, profesional.id, weekday, clinic_shifts)
    if not franjas:
        return False

    fin = (start + timedelta(minutes=duration_minutes)).time()
    return any(
        desde <= start.time() and (fin <= hasta or fin == py_time(0, 0))
        for desde, hasta in franjas
    )


def profesional_libre(db: Session, candidatos, start: datetime,
                      duration_minutes: int, location: str | None, exclude_id=None):
    """El profesional que puede tomar ese turno, o None si estan todos ocupados.

    Existe porque la asignacion y la validacion no se hacian la misma pregunta.
    slot_conflict pregunta "¿estan ocupados TODOS los que pueden atenderlo?",
    pero el alta despues hacia `prof = candidatos[0]`: siempre el primero de la
    lista, que podia ser justo el ocupado.

    Con un motivo que atienden los dos y mas de un sillon, eso daba turnos
    encimados: Martin ocupado a las 10:00 y Elena libre, la validacion pasaba
    —no estaban los dos ocupados— y el turno igual se le asignaba a Martin.

    Entre los que estan libres se elige el que menos turnos tiene ese dia, para
    no cargarle todo al primero alfabeticamente.
    """
    if not candidatos:
        return None

    # Primero: que ESE profesional trabaje ese dia y a esa hora. La validacion
    # previa mira la UNION de los horarios de todos los candidatos, asi que un
    # dia en el que solo atiende Elena figura como habil; sin este filtro el
    # turno se le podia asignar igual a Martin, que ese dia no esta.
    # En este consultorio no atienden nunca juntos: cada uno tiene sus dias.
    trabajan = [
        p for p in candidatos
        if _atiende_en(db, p, start, duration_minutes)
    ]
    if not trabajan:
        return None

    del_dia = get_day_appointments(db, start.date(), location)
    ocupados = {
        a.professional_id
        for a in overlapping_appointments(get_day_appointments(db, start.date(), None),
                                          start, duration_minutes, exclude_id)
    }

    libres = [p for p in trabajan if p.id not in ocupados]
    if not libres:
        return None

    carga = {}
    for a in del_dia:
        carga[a.professional_id] = carga.get(a.professional_id, 0) + 1
    return min(libres, key=lambda p: (carga.get(p.id, 0), p.full_name))


def motivo_regla_obra_social(obra_social: str | None, when: datetime) -> str | None:
    """La regla interna de PAMI, aplicada al momento de escribir.

    Es la contracara de lo que hace get_available_slots al ofrecer: PAMI se
    atiende solo los viernes y los viernes son exclusivos de PAMI. Se validaba
    al sugerir horarios pero no al guardarlos, asi que un turno con una fecha
    que el modelo hubiera armado por su cuenta entraba igual.
    """
    es_pami = bool(obra_social) and obra_social.strip().upper() == "PAMI"
    es_viernes = when.weekday() == 4
    if es_pami and not es_viernes:
        return "Ese dia no hay atencion para esa cobertura."
    if es_viernes and not es_pami:
        return "Ese dia no hay atencion para esa cobertura."
    return None


def motivo_no_agendable(db: Session, start: datetime, duration_minutes: int,
                        location: str | None, obra_social: str | None,
                        candidatos=None, exclude_id=None,
                        validar_pasado: bool = True) -> str | None:
    """Motivo por el que ese horario NO se puede agendar, o None si se puede.

    Es la misma regla con la que get_available_slots OFRECE horarios, aplicada
    ahora al momento de ESCRIBIR. Sin esto, entre que el bot ofrece un horario
    y el paciente termina de dar sus datos —varios mensajes de ida y vuelta—
    nadie verificaba que el hueco siguiera libre, y dos pacientes distintos
    podian quedar agendados en el mismo horario.
    """
    if start.minute not in (0, 30) or start.second or start.microsecond:
        return "Los turnos empiezan únicamente en punto o a y media."

    if motivo := motivo_regla_obra_social(obra_social, start):
        return motivo

    feriado = db.query(ClinicHoliday).filter(ClinicHoliday.date == start.date()).first()
    if feriado:
        detalle = f" ({feriado.description})" if feriado.description else ""
        return (f"El {start.strftime('%d/%m/%Y')} es feriado{detalle} y la clinica "
                f"esta cerrada.")

    if validar_pasado and start <= get_clinic_now():
        return "Ese horario ya paso. Hay que elegir uno futuro."

    # Dentro del horario de atencion (y de la grilla del profesional, si tiene).
    fin = (datetime.combine(start.date(), py_time(0, 0))
           + timedelta(minutes=start.hour * 60 + start.minute + duration_minutes)).time()
    franjas = franjas_del_dia(db, start.date(), candidatos or [])
    if not franjas:
        return "Ese dia no hay atencion."
    dentro = any(
        desde <= start.time() and (fin <= hasta or (fin == py_time(0, 0)))
        for desde, hasta in franjas
    )
    if not dentro:
        return "Ese horario esta fuera del horario de atencion."

    if candidatos and not any(_atiende_en(db, p, start, duration_minutes) for p in candidatos):
        return "El profesional no atiende en ese día y horario."

    del_dia = get_day_appointments(db, start.date(), location)
    return slot_conflict(
        del_dia, start, duration_minutes, get_chairs_per_location(db),
        [p.id for p in candidatos] if candidatos else None, exclude_id,
        de_todas_las_sedes=get_day_appointments(db, start.date(), None),
    )


def create_appointment_logic(
    db: Session,
    patient_name: str,
    patient_last_name: str,
    dni: str,
    phone: str,
    reason: str,
    location: str,
    insurance_name: str = None,
    preferred_date: str = None,
    channel: AppointmentChannel = AppointmentChannel.bot_whatsapp,
    duration_minutes: int = 30,
    requester_phone: str = None,
    profesional_pedido: str = None,
    preferencia_horaria: str = None,
):
    # Garantia dura: si la obra social no esta entre las activas, el turno se
    # agenda como Particular. El prompt le pide al modelo que lo verifique con
    # verificar_obra_social, pero un prompt no es una garantia: sin esto podia
    # quedar agendado con una cobertura que la clinica no atiende.
    if insurance_name:
        encontrada = match_insurance(insurance_name, db)
        insurance_name = encontrada.name if encontrada else "Particular"

    # ── Todo lo que puede fallar se valida ANTES de tocar la base ────────────
    # Antes se creaba el paciente primero y se validaba (poco) despues, asi que
    # un intento fallido dejaba una ficha a medio crear.
    if not preferred_date or not preferred_date.strip():
        return {"error": "Se requiere la fecha y hora del turno (preferred_date). El bot debe pasar la fecha exacta que eligió el paciente."}
    try:
        start = datetime.fromisoformat(preferred_date.strip())
    except Exception:
        return {"error": f"Formato de fecha inválido: '{preferred_date}'. Usar formato YYYY-MM-DD HH:MM."}

    # Las restricciones se verifican TAMBIEN al crear, no solo al ofrecer.
    # Validarlas en un solo lado deja pasar el turno si el modelo elige una
    # fecha por su cuenta: es lo que produjo el turno del martes que la
    # paciente habia descartado.
    excluidos = dias_excluidos(preferencia_horaria)
    if start.weekday() in excluidos:
        nombre = DIAS_SEMANA[start.weekday()] if start.weekday() < len(DIAS_SEMANA) else ""
        return {"error": f"El paciente pidió que no fuera {nombre}. "
                         f"Ofrecele un día que sí le sirva."}

    permitido, preferencia_dia = preferencia_del_dia(preferencia_horaria, start.weekday())
    rango = interpretar_preferencia(preferencia_dia)
    if not permitido or (rango and not rango[0] <= start.hour * 60 + start.minute < rango[1]):
        return {"error": "Ese horario no respeta los días y franjas que pidió el paciente."}

    candidatos = find_professionals_for_reason(reason, db)
    if not candidatos:
        return {"error": "No hay profesionales disponibles"}

    # La duracion real del motivo ANTES de validar al profesional: con el
    # default de 30' el ultimo turno de 15' de la tarde (20:15) "se pasaba" del
    # horario y el paciente recibia "problema del sistema" (25/11).
    duration_minutes = duracion_para_motivo(reason, db)

    # Si el paciente pidio un profesional, el turno es con ese o no es. Antes no
    # habia forma de pedirlo: el turno se asignaba a quien estuviera libre y el
    # modelo igual le decia al paciente que quedaba con el que habia nombrado.
    if profesional_pedido:
        pedido = buscar_profesional(db, profesional_pedido)
        if not pedido:
            return {"error": mensaje_profesional_inexistente(db, profesional_pedido)}
        if pedido.id not in [c.id for c in candidatos]:
            return {"error": f"{pedido.full_name} no atiende {reason}."}
        if not _atiende_en(db, pedido, start, duration_minutes):
            dias = dias_que_atiende(db, pedido)
            atiende = (" Atiende " + ", ".join(dias) + ".") if dias else ""
            return {"error": f"{pedido.full_name} no atiende ese día ni a esa hora."
                             f"{atiende} Ofrecele al paciente un día en que sí atienda."}
        candidatos = [pedido]

    # La duracion la decide el motivo, no el modelo: es la misma con la que se
    # calculo el hueco que se le ofrecio al paciente.
    duration_minutes = duracion_para_motivo(reason, db)

    motivo = motivo_no_agendable(
        db, start, duration_minutes, location, insurance_name, candidatos,
    )
    if motivo:
        return {"error": f"{motivo} Ofrecele otro horario al paciente.{_libres_ese_dia(db, start, reason, location, insurance_name)}"}

    # Quien lo atiende: uno que este LIBRE en ese horario, no el primero de la
    # lista. Antes se tomaba candidatos[0] aunque estuviera ocupado, y ese es el
    # origen de los turnos encimados.
    prof = profesional_libre(db, candidatos, start, duration_minutes, location)
    if not prof:
        return {"error": "Ese horario ya está ocupado. Ofrecele otro al paciente."
                         + _libres_ese_dia(db, start, reason, location, insurance_name)}

    # Find or create patient
    # Con DNI se busca por DNI. Sin DNI (paciente nuevo que solo dio su nombre)
    # NO se puede buscar por ese campo: en SQL `dni = NULL` no matchea nada, y
    # peor aun, matchear "el que tampoco tiene DNI" mezclaria pacientes
    # distintos. La identidad la resuelve _misma_persona_ya_cargada por
    # telefono + nombre.
    dni = (dni or "").strip() or None
    patient = (
        db.query(Patient).filter(
            Patient.dni == dni, Patient.is_deleted == False  # noqa: E712
        ).first()
        if dni else None
    )
    if not patient:
        # Antes de dar de alta una ficha nueva: ¿no sera la misma persona que ya
        # esta cargada, con el DNI escrito distinto? Ese es el origen de los
        # duplicados que limpia scripts/unificar_pacientes_duplicados.py: dos
        # fichas de "Claudio Luna" con el mismo telefono y el historial partido.
        # Se exige que coincidan telefono Y nombre: una familia comparte el
        # numero, asi que el telefono solo no alcanza para decidir.
        patient = _misma_persona_ya_cargada(
            db, requester_phone or phone, patient_name, patient_last_name
        )
        if patient:
            logger.warning(
                "Ficha reutilizada para evitar un duplicado: %s %s ya existe con "
                "DNI %s y se pidio dar de alta el DNI %s (mismo telefono y nombre).",
                patient.first_name, patient.last_name, patient.dni, dni,
            )
    if not patient:
        # Para pacientes nuevos preferimos el número real del canal (WhatsApp)
        # como teléfono: es la identidad verificada que luego usamos para
        # comprobar la propiedad de los turnos. Si no lo hay (ej. Telegram),
        # usamos el teléfono que declaró el paciente.
        patient = Patient(
            first_name=patient_name,
            last_name=patient_last_name,
            dni=dni,
            phone=requester_phone or phone,
            insurance_name=insurance_name,
        )
        db.add(patient)
        db.commit()
        db.refresh(patient)
    else:
        if channel in CANALES_DEL_BOT and (
            previo := turno_futuro_del_mismo_motivo(db, patient.id, reason)
        ):
            # Simulacion 21/10: una paciente quedo con tres limpiezas seguidas
            # el mismo viernes. Cada "mejor otro horario" generaba un alta
            # nueva en vez de mover la que ya tenia.
            return {
                "error": (
                    f"{patient.first_name} ya tiene un turno de {previo.reason} el "
                    f"{fecha_en_palabras(previo.start_time)} a las "
                    f"{previo.start_time.strftime('%H:%M')} (appointment_id={previo.id}). "
                    "No se agenda otro igual: preguntale si quiere cambiar ese turno "
                    "a este horario (reprogramar_turno) o dejarlo como está."
                ),
                "turno_existente": str(previo.id),
            }
        # Paciente existente: refrescar con los datos obligatorios que tomó el
        # bot. La obra social se actualiza siempre (el último dato es el más
        # vigente). El teléfono NUNCA: es la credencial que identifica al
        # paciente, y pisarlo le entregaba la ficha a quien supiera el DNI. Lo
        # cambia la clínica desde el panel. Nombre/Apellido solo si están
        # vacíos, para no pisar correcciones hechas por recepción.
        if insurance_name:
            patient.insurance_name = insurance_name
        if patient_name and not (patient.first_name or "").strip():
            patient.first_name = patient_name
        if patient_last_name and not (patient.last_name or "").strip():
            patient.last_name = patient_last_name
        db.commit()
        db.refresh(patient)

    if conflicto := tomar_sillon(db, location, start, duration_minutes):
        return {"error": f"{conflicto} Ofrecele otro horario al paciente."
                         + _libres_ese_dia(db, start, reason, location, insurance_name)}

    appt = Appointment(
        patient_id=patient.id,
        professional_id=prof.id,
        start_time=start,
        duration_minutes=duration_minutes,
        reason=reason,
        location=location,
        insurance_name=insurance_name,
        channel=channel,
        status=AppointmentStatus.confirmed,
        # Explicito, no por default: un sobreturno es una decision que se toma
        # desde el panel, mirando la agenda. Este es el camino del bot y nunca
        # puede producir uno. Si alguna vez alguien agrega un parametro para
        # forzarlo por aca, esta linea lo pisa igual, y la base tambien
        # (restriccion solo_el_panel_marca_sobreturnos).
        is_overbooking=False,
    )
    db.add(appt)
    try:
        db.commit()
    except IntegrityError:
        # Ultima barrera: el indice unico de la base. Si dos pacientes llegaron
        # al mismo hueco al mismo tiempo, la validacion de arriba pudo ver el
        # horario libre en ambos casos y aca gana uno solo.
        db.rollback()
        return {"error": "Ese horario acaba de ser tomado. Ofrecele otro al paciente."}
    db.refresh(appt)

    return {
        "status": "ok",
        "message": f"Turno agendado con {prof.full_name} en {location}",
        "appointment_id": str(appt.id),
        "professional": prof.full_name,
        "datetime": str(appt.start_time),
    }

def _libres_ese_dia(db: Session, start: datetime, reason: str, location, obra_social) -> str:
    """" Libres ese día: 18:45, 19:00." para sumar a un error de horario ocupado.

    Simulacion 22/10: una pareja pidio dos limpiezas seguidas. El turno de ella
    choco con el de el (recien agendado), la herramienta solo dijo "ya hay un
    turno en ese horario" y el modelo se perdio hasta mandar a llamar.
    """
    try:
        r = get_available_slots(db, start.date().isoformat(), location, reason, obra_social or "Particular")
    except Exception:
        return ""
    if r.get("date") != str(start.date()):
        return ""
    despues = [h for h in r.get("available_slots") or [] if h > start.strftime("%H:%M")]
    libres = (despues or r.get("available_slots") or [])[:4]
    return f" Libres ese día: {', '.join(libres)}." if libres else " Ese día no queda otro horario libre."


def tomar_sillon(db: Session, location: str | None, start: datetime, duration_minutes: int,
                 exclude_id=None) -> str | None:
    """Toma el candado de la agenda de ese día y sede, y re-verifica el sillón.

    Devuelve el motivo si ya no hay lugar, o None si se puede guardar. El
    candado vive hasta el commit de quien llama: dos reservas simultáneas se
    ponen en fila y la segunda ve el turno de la primera.

    La base ya impide que un MISMO profesional tenga dos turnos encimados
    (EXCLUDE por profesional), pero el sillón es uno para los dos: Murad a las
    10:00 (60') y Silvestro a las 10:30 entraban juntos si llegaban a la vez.
    """
    from sqlalchemy import text
    clave = f"agenda:{(location or '').strip().lower()}:{start.date().isoformat()}"
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": clave})
    del_dia = get_day_appointments(db, start.date(), location)
    conflicto = slot_conflict(del_dia, start, duration_minutes, get_chairs_per_location(db),
                              exclude_id=exclude_id)
    if conflicto:
        db.rollback()   # suelta el candado ya: no se va a escribir nada
    return conflicto


CANALES_DEL_BOT = (AppointmentChannel.bot_whatsapp, AppointmentChannel.bot_telegram)


def turno_futuro_del_mismo_motivo(db: Session, patient_id, reason: str):
    """El próximo turno activo del paciente con el mismo tipo de consulta, o None.

    El motivo se compara por tipo de consulta ("limpieza" y "Limpieza dental"
    son lo mismo); si no hay tipo, por el texto.
    """
    tipo = _tipo_para_motivo(db, reason)
    clave = tipo.nombre if tipo else (reason or "").strip().lower()
    futuros = db.query(Appointment).filter(
        Appointment.patient_id == patient_id,
        Appointment.is_deleted == False,  # noqa: E712
        Appointment.status.in_([AppointmentStatus.confirmed, AppointmentStatus.pending]),
        Appointment.start_time > get_clinic_now(),
    ).order_by(Appointment.start_time).all()
    for a in futuros:
        t = _tipo_para_motivo(db, a.reason or "")
        if (t.nombre if t else (a.reason or "").strip().lower()) == clave:
            return a
    return None


DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES =["enero", "febrero", "marzo", "abril", "mayo", "junio",
         "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def fecha_en_palabras(d) -> str:
    """'martes 18 de agosto de 2026'.

    Se calcula aca y no en el prompt: el modelo deducia el dia de la semana a
    partir de la fecha ISO y se equivocaba (llamo "lunes" al 18/08/2026, que es
    martes). Es aritmetica, no tiene por que hacerla un LLM.
    """
    return f"{DIAS_SEMANA[d.weekday()]} {d.day} de {MESES[d.month - 1]} de {d.year}"


def _intersectar_franjas(a, b):
    """Franjas horarias que estan en AMBAS listas a la vez. Cada franja es
    (start_time, end_time). Se usa para acotar el horario general de la
    clinica a lo que un profesional especifico realmente trabaja."""
    resultado = []
    for a_ini, a_fin in a:
        for b_ini, b_fin in b:
            ini = max(a_ini, b_ini)
            fin = min(a_fin, b_fin)
            if ini < fin:
                resultado.append((ini, fin))
    return resultado


def _unir_franjas(listas):
    """Union de varias listas de franjas horarias, fusionando las que se
    superponen o son contiguas. Sirve para cuando un motivo lo atienden varios
    profesionales: el dia esta disponible si CUALQUIERA de ellos trabaja esa
    hora, sin ofrecer el mismo horario duplicado."""
    todas = sorted((s for lista in listas for s in lista), key=lambda x: x[0])
    if not todas:
        return []
    fusionadas = [todas[0]]
    for ini, fin in todas[1:]:
        ult_ini, ult_fin = fusionadas[-1]
        if ini <= ult_fin:
            fusionadas[-1] = (ult_ini, max(ult_fin, fin))
        else:
            fusionadas.append((ini, fin))
    return fusionadas


def _franjas_del_profesional(db: Session, professional_id, weekday: int, clinic_shifts):
    """Franjas efectivas de un profesional puntual en un dia de la semana.

    Intersección de su grilla con el horario de la clínica. Sin grilla activa
    no se puede asegurar cuándo atiende: no se ofrecen ni reservan turnos.
    """
    propias = db.query(ProfessionalSchedule).filter(
        ProfessionalSchedule.professional_id == professional_id,
        ProfessionalSchedule.is_active == True,
    ).all()
    if not propias:
        return []
    del_dia = [(r.start_time, r.end_time) for r in propias if r.weekday == weekday]
    if not del_dia:
        return []  # tiene grilla cargada, pero no trabaja este dia
    return _intersectar_franjas(clinic_shifts, del_dia)


DIAS_POR_NOMBRE = {
    "lunes": 0, "martes": 1, "miercoles": 2, "jueves": 3,
    "viernes": 4, "sabado": 5, "domingo": 6,
}


def fecha_dicha_por_el_paciente(texto: str, desde=None):
    """La fecha que nombro el paciente, o None si no nombro ninguna.

    "el lunes" -> el proximo lunes. "hoy", "mañana", "pasado mañana", y una
    fecha explicita como "el 16" o "16/09" tambien.

    Existe porque el modelo escribia fechas por su cuenta: pidieron "el jueves"
    y contesto "no hay disponibilidad el martes 15", que no era ni el dia
    pedido ni ninguno relacionado. Con esto la fecha sale del texto del
    paciente, no de la aritmetica del modelo.
    """
    if not texto:
        return None
    hoy = (desde or get_clinic_now()).date()
    t = _sin_acentos(texto).lower()

    if "pasado manana" in t:
        return hoy + timedelta(days=2)
    # "manana" como dia solo cuenta si no viene como franja ("a la manana").
    if re.search(r"\bmanana\b", t) and not re.search(r"(a la|por la|de la)\s+manana", t):
        return hoy + timedelta(days=1)
    if re.search(r"\bhoy\b", t):
        return hoy

    for dia, numero in DIAS_POR_NOMBRE.items():
        if re.search(rf"\b{dia}\b", t):
            adelanto = (numero - hoy.weekday()) % 7 or 7
            return hoy + timedelta(days=adelanto)

    # "la semana que viene" sin dia concreto -> el lunes proximo. Sin esto el
    # modelo re-consultaba sin fecha y ofrecia horarios de HOY a alguien que
    # pidio explicitamente la semana siguiente (corrida del arnes, 15/09).
    # Va despues del loop de dias para que "el viernes de la semana que viene"
    # siga devolviendo el viernes.
    if re.search(r"semana\s+que\s+viene|proxima\s+semana|semana\s+proxima|semana\s+siguiente", t):
        return hoy + timedelta(days=(7 - hoy.weekday()))

    # "el 16", "el 16/09", "16 de septiembre"
    m = re.search(r"\b(?:el\s+)?([0-3]?\d)\s*(?:/|de\s+)([01]?\d|[a-z]{4,10})", t)
    if not m:
        m = re.search(r"\b(?:el|para el)\s+([0-3]?\d)\b", t)
    if m:
        try:
            dia = int(m.group(1))
            mes = hoy.month
            if m.lastindex and m.lastindex > 1:
                crudo = m.group(2)
                if crudo.isdigit():
                    mes = int(crudo)
                else:
                    for i, nombre in enumerate(MESES, start=1):
                        if _sin_acentos(nombre).lower().startswith(crudo[:4]):
                            mes = i
                            break
            anio = hoy.year + (1 if mes < hoy.month else 0)
            candidata = date(anio, mes, dia)
            return candidata if candidata >= hoy else None
        except (ValueError, TypeError):
            return None
    return None


def dias_excluidos(preferencia) -> set[int]:
    """Los dias de la semana que el paciente descarto explicitamente.

    "a la tarde, menos martes y jueves" -> {1, 3}

    Paso en produccion: una paciente pidio exactamente eso y el turno quedo el
    martes. La franja horaria si se respetaba —hay codigo para eso— pero la
    exclusion de dias no tenia por donde entrar, asi que se ignoraba entera.

    Es una restriccion DURA: se mantiene hasta que la persona la cambie. Solo
    cuenta lo que viene despues de "menos", "excepto", "salvo" o "sin"; en
    "martes o jueves" esos dias son lo que quiere, no lo que descarta.
    """
    if not preferencia:
        return set()
    texto = _sin_acentos(str(preferencia)).lower()

    marcas = ("menos ", "excepto ", "salvo ", "sin ", "que no sea ", "no puedo ")
    posiciones = [texto.find(m) + len(m) for m in marcas if m in texto]
    if not posiciones:
        return set()

    # Desde la primera marca de exclusion hasta el final: "menos martes y
    # jueves" descarta los dos, no solo el primero.
    cola = texto[min(posiciones):]
    return {n for dia, n in DIAS_POR_NOMBRE.items() if dia in cola}


def preferencia_del_dia(preferencia: str | None, weekday: int):
    """Conserva alternativas como lunes tarde o martes/miércoles después de 18."""
    texto = _sin_acentos(preferencia or "").lower()
    dias = list(re.finditer(r"\b(lunes|martes|miercoles|jueves|viernes|sabado|domingo)\b", texto))
    if len(dias) < 2 or dias_excluidos(texto):
        return True, preferencia
    for i, dia in enumerate(dias):
        if DIAS_POR_NOMBRE[dia.group()] != weekday:
            continue
        fin = dias[i + 1].start() if i + 1 < len(dias) else len(texto)
        franja = texto[dia.end():fin]
        # "martes, miércoles después de 18": la franja vale para ambos.
        j = i
        while not re.sub(r"[\s,;/oy]+", "", franja) and j + 1 < len(dias):
            j += 1
            fin = dias[j + 1].start() if j + 1 < len(dias) else len(texto)
            franja = texto[dias[j].end():fin]
        return True, franja
    return False, None


def interpretar_preferencia(preferencia):
    """Traduce lo que pidio el paciente a un rango (desde, hasta) en minutos.

    Acepta "manana"/"tarde" o una hora suelta ("18:45", "18"). Devuelve None
    si no hay preferencia o no se entiende, y en ese caso no se filtra nada.
    """
    if not preferencia:
        return None
    p = _sin_acentos(str(preferencia)).strip().lower()
    if not p:
        return None

    # "mañana a la tarde" son dos cosas distintas: el DIA de mañana y la franja
    # de la tarde. Sin esto, la palabra "manana" ganaba y se le ofrecia la
    # manana a alguien que habia pedido la tarde. El dia lo resuelve la fecha;
    # aca solo interesa la franja.
    if "tarde" in p or "noche" in p:
        return (12 * 60 + 30, 24 * 60)
    if "manana" in p or "temprano" in p:
        return (0, 12 * 60 + 30)

    # "despues de las 18:45", "18:45", "18hs", "a las 18"
    import re as _re
    # Una fecha ("despues del 16", "el 16 de septiembre") no es una hora. Se
    # descartan los numeros que vienen precedidos por "del"/"el" y los que
    # siguen a un dia del mes, salvo que traigan minutos o "hs"/":".
    m = _re.search(r"(?:a las?\s+)?(\d{1,2})[:.](\d{2})", p)
    if not m:
        # Exige "la/las" delante: eso distingue una hora ("de las 17") de una
        # fecha ("del 16"), que era justamente lo que se confundia.
        m = _re.search(r"\b(?:a|de|desde|hasta|antes de|despues de)\s+las?\s+(\d{1,2})\b", p)
    if not m:
        m = _re.search(r"\b(\d{1,2})\s*(?:hs|hrs|horas?)\b", p)
    if not m:
        return None
    hora = int(m.group(1))
    minuto = int(m.group(2) if m.lastindex and m.lastindex > 1 else 0)
    if hora > 23 or minuto > 59:
        return None
    desde = hora * 60 + minuto
    if "antes" in p:
        return (0, desde)
    return (desde, 24 * 60)


def _a_minutos(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def repartir_slots(slots, maximo=6):
    """Elige hasta `maximo` horarios repartidos a lo largo del dia.

    Antes se devolvian los primeros 4 (`available_slots[:4]`), que son siempre
    los mas tempranos: el bot nunca veia la franja de la tarde y terminaba
    afirmandole al paciente que no habia turnos que en realidad si existian.
    Ahora se toman de forma pareja entre manana y tarde.
    """
    if len(slots) <= maximo:
        return slots

    manana = [s for s in slots if _a_minutos(s) < 12 * 60 + 30]
    tarde = [s for s in slots if _a_minutos(s) >= 12 * 60 + 30]

    def muestrear(lista, cuantos):
        if cuantos <= 0 or not lista:
            return []
        if len(lista) <= cuantos:
            return lista
        paso = (len(lista) - 1) / (cuantos - 1) if cuantos > 1 else 0
        return [lista[round(i * paso)] for i in range(cuantos)]

    if manana and tarde:
        mitad = maximo // 2
        elegidos = muestrear(manana, mitad) + muestrear(tarde, maximo - mitad)
    else:
        elegidos = muestrear(manana or tarde, maximo)
    return sorted(set(elegidos), key=_a_minutos)


# Marca un salto de dia por una regla interna del consultorio (hoy, PAMI solo
# viernes). Se corre la fecha igual, pero al paciente se le ofrece el dia nuevo
# con naturalidad, sin explicarle la regla.
_MOTIVO_INTERNO = "__interno__"

# Cuántos días puede saltar la búsqueda hacia adelante buscando un hueco.
# 14 (≈2 semanas) no alcanza cuando el profesional atiende pocos días y el
# turno dura 60' (caso real 16/09: conducto OSPELSYM con Murad; el primer
# hueco era el 5/10, día 19, y el bot decía "sin disponibilidad").
MAX_DIAS_BUSQUEDA = 28


def get_available_slots(db: Session, target_date: str, location: str, reason: str,
                        obra_social: str = "Particular", recursive_depth=0,
                        fecha_pedida=None, motivo_salto=None, preferencia_horaria=None,
                        profesional_pedido=None, eligio_fecha=True, cronologico=False):
    """Calculate free slots for a given date and location based on clinic schedule.

    fecha_pedida y motivo_salto se arrastran entre llamadas recursivas para poder
    contarle al paciente que el dia que pidio no estaba y por que.

    eligio_fecha=False: el paciente no pidio ningun dia y se busca desde hoy.
    Ahi no hay "dia pedido" que explicar: se ofrece el primero con lugar. Sin
    esto, un domingo a la noche el bot decia "el domingo 15 no hay nadie
    disponible" a quien nunca habia pedido el domingo.
    """
    clinic_now = get_clinic_now()
    try:
        # If target_date is a full ISO string, we take the date part
        day_dt = datetime.fromisoformat(target_date)
        day = day_dt.date()
    except Exception:
        day = clinic_now.date()

    if fecha_pedida is None:
        fecha_pedida = day

    dia_permitido, preferencia_dia = preferencia_del_dia(preferencia_horaria, day.weekday())
    rango = interpretar_preferencia(preferencia_dia)

    def siguiente(motivo):
        """Prueba el dia siguiente, recordando por que se salteo el primero."""
        return get_available_slots(
            db, (day + timedelta(days=1)).isoformat(), location, reason, obra_social,
            recursive_depth + 1, fecha_pedida, motivo_salto or motivo, preferencia_horaria,
            profesional_pedido, eligio_fecha, cronologico,
        )

    def respuesta(slots, mensaje=None, profesional=None):
        movido = eligio_fecha and day != fecha_pedida
        return {
            "date": str(day),
            "fecha_texto": fecha_en_palabras(day),
            "fecha_pedida": str(fecha_pedida),
            "fecha_pedida_texto": fecha_en_palabras(fecha_pedida),
            "movido": movido,
            # Los motivos internos (la regla de PAMI) no se exponen: el paciente
            # no tiene por que enterarse de como se organiza la agenda, y al
            # obligar al modelo a justificar el cambio de dia terminaba
            # inventando cosas como "la clinica esta cerrada para PAMI".
            "motivo_salto": (motivo_salto if (movido and motivo_salto != _MOTIVO_INTERNO) else None),
            "salto_sin_explicar": movido and motivo_salto == _MOTIVO_INTERNO,
            "location": location,
            "professional": profesional,
            "available_slots": slots,
            "message": mensaje,
            "preferencia_horaria": preferencia_horaria,
            "preferencia_respetada": rango is None or bool(slots),
        }

    weekday = day.weekday() # 0=Mon, 2=Wed
    if not dia_permitido:
        if recursive_depth < MAX_DIAS_BUSQUEDA:
            return siguiente("ese día no está entre los que te sirven")
        return respuesta([], "No hay turnos en los días y franjas que pediste.")

    # Dias que el paciente descarto ("menos martes y jueves"). Es una
    # restriccion dura: no se afloja sola. Si no queda ningun dia, el que
    # llama se entera por el mensaje, no ofreciendole un dia que no queria.
    excluidos = dias_excluidos(preferencia_horaria)
    if weekday in excluidos:
        if recursive_depth < MAX_DIAS_BUSQUEDA:
            nombre = DIAS_SEMANA[weekday] if weekday < len(DIAS_SEMANA) else ""
            return siguiente(f"pediste que no fuera {nombre}")
        return respuesta([], "No hay turnos en los días que pediste.")

    # Regla PAMI: solo viernes
    if obra_social and obra_social.upper() == "PAMI" and weekday != 4:
        if recursive_depth < MAX_DIAS_BUSQUEDA:
            return siguiente(_MOTIVO_INTERNO)
        return respuesta([], "No hay turnos disponibles para PAMI en las próximas semanas.")

    # Viernes es al reves: exclusivo para PAMI. Es la contracara de la regla de
    # arriba (antes solo se restringia PAMI a viernes; no se restringia viernes
    # a PAMI, asi que un particular podia sacar turno un viernes igual).
    if weekday == 4 and (not obra_social or obra_social.upper() != "PAMI"):
        if recursive_depth < MAX_DIAS_BUSQUEDA:
            return siguiente(_MOTIVO_INTERNO)
        return respuesta([], "Sin disponibilidad en las próximas semanas.")

    # Profesionales que pueden atender este motivo. Puede ser mas de uno (ej.
    # "Limpieza" la hacen los dos): el dia esta disponible si CUALQUIERA de
    # ellos trabaja, y se ofrece la union de sus horarios, no solo el de uno.
    candidatos = find_professionals_for_reason(reason, db)

    # El paciente pidio un profesional por nombre. Sin esto la consulta devolvia
    # los horarios de CUALQUIERA y el modelo los presentaba como si fueran de
    # quien se habia pedido: asi se ofrecio un lunes con el Dr. Silvestro, que
    # los lunes no atiende.
    if profesional_pedido:
        pedido = buscar_profesional(db, profesional_pedido)
        if not pedido:
            return respuesta([], mensaje_profesional_inexistente(db, profesional_pedido))
        if pedido.id not in [c.id for c in candidatos]:
            # Decir quien SI lo hace: "Murad no atiende Extraccion" a secas deja
            # al paciente sin saber que hacer, y el modelo terminaba inventando
            # una respuesta. Paso en produccion: pidio extraccion con Murad y el
            # bot le ofrecio horarios de otro dia sin aclarar nada.
            quienes = [c.full_name for c in candidatos]
            if quienes:
                lo_hacen = quienes[0] if len(quienes) == 1 else \
                    ", ".join(quienes[:-1]) + f" o {quienes[-1]}"
                return respuesta([], (
                    f"{pedido.full_name} no hace {reason}. Eso lo atiende "
                    f"{lo_hacen}. Preguntale al paciente si quiere el turno con "
                    f"{lo_hacen}, y recien si dice que si volve a consultar "
                    f"disponibilidad pasando ese profesional. "
                    f"🚫 PROHIBIDO ofrecerle horarios sin que lo acepte."
                ))
            return respuesta([], f"{pedido.full_name} no hace {reason}.")
        candidatos = [pedido]

    prof = candidatos[0] if candidatos else None
    prof_name = prof.full_name if prof else "Cualquier profesional disponible"
    prof_ids = [p.id for p in candidatos]

    # ── Feriado: si el día es feriado, saltar directamente al siguiente ──
    is_holiday = db.query(ClinicHoliday).filter(ClinicHoliday.date == day).first()
    if is_holiday:
        detalle = f" ({is_holiday.description})" if is_holiday.description else ""
        if recursive_depth < MAX_DIAS_BUSQUEDA:
            return siguiente(f"el {fecha_en_palabras(day)} es feriado{detalle} y la clínica está cerrada")
        return respuesta([], "No hay turnos disponibles (feriados).")

    # Horario general de la clínica para ese día, acotado a la grilla de cada
    # candidato y descontando sus ausencias. Vive en franjas_del_dia para que la
    # validacion del alta use exactamente el mismo criterio.
    shifts = franjas_del_dia(db, day, candidatos)

    if not shifts:
        # Día cerrado, o ningún candidato trabaja/está disponible ese día.
        if profesional_pedido and recursive_depth < MAX_DIAS_BUSQUEDA:
            dias = dias_que_atiende(db, candidatos[0])
            atiende = (" Atiende " + ", ".join(dias) + ".") if dias else ""
            return siguiente(f"{candidatos[0].full_name} no atiende el "
                             f"{fecha_en_palabras(day)}.{atiende}")
        if recursive_depth < MAX_DIAS_BUSQUEDA:
            return siguiente(f"el {fecha_en_palabras(day)} no hay nadie disponible para {reason}")
        return respuesta([], "Sin disponibilidad en las próximas semanas.")

    # Turnos del dia en esa sede. Antes esta consulta filtraba tambien por
    # profesional, asi que un horario ocupado por el otro profesional se ofrecia
    # como libre aunque hubiera un solo sillon. Ahora se traen todos y la
    # decision la toma slot_conflict segun los sillones configurados.
    existing = get_day_appointments(db, day, location)
    todas_las_sedes = get_day_appointments(db, day, None)
    chairs = get_chairs_per_location(db)
    
    duration_minutes = duracion_para_motivo(reason, db)

    available_slots = []
    for shift_start_time, shift_end_time in shifts:
        current = datetime.combine(day, shift_start_time)
        # La duración ocupa sillón; los comienzos siempre van cada media hora.
        if current.minute % 30 or current.second or current.microsecond:
            current = current.replace(second=0, microsecond=0) + timedelta(
                minutes=30 - current.minute % 30)
        shift_end = datetime.combine(day, shift_end_time)
        
        while current + timedelta(minutes=duration_minutes) <= shift_end:
            conflicto = slot_conflict(existing, current, duration_minutes, chairs, prof_ids,
                                      de_todas_las_sedes=todas_las_sedes)

            if (not conflicto and current > clinic_now
                    and any(_atiende_en(db, p, current, duration_minutes) for p in candidatos)):
                available_slots.append(current.strftime("%H:%M"))
            
            current += timedelta(minutes=30)
    
    # Filtrar por la franja que pidio el paciente ("a la tarde", "despues de
    # las 18:45"). Si con el filtro no queda nada pero el dia SI tenia turnos,
    # se salta al dia siguiente aclarando el motivo, en vez de decirle al
    # paciente que no hay nada.
    habia_sin_filtrar = bool(available_slots)
    if rango:
        desde, hasta = rango
        available_slots = [h for h in available_slots if desde <= _a_minutos(h) < hasta]

    if not available_slots and recursive_depth < MAX_DIAS_BUSQUEDA:
        if habia_sin_filtrar and rango:
            motivo = (f"el {fecha_en_palabras(day)} no quedaban horarios en la franja "
                     f"que pediste ({preferencia_horaria})")
        else:
            motivo = f"el {fecha_en_palabras(day)} ya no quedaban horarios libres"
        return siguiente(motivo)

    # Se nombra a quien atiende ESE dia, no al primero de la lista. Simulacion
    # 22/10: un martes (solo atiende Murad) el bot ofrecia "con el Dr. Silvestro"
    # y despues el turno quedaba con Murad.
    trabajan = [c for c in candidatos if franjas_del_dia(db, day, [c])]
    if trabajan:
        prof_name = " o ".join(c.full_name for c in trabajan)
    return respuesta(sorted(set(available_slots)) if cronologico else repartir_slots(available_slots),
                     profesional=prof_name)


def get_next_available_slots(db: Session, target_date: str, location: str, reason: str,
                             obra_social: str = "Particular", preferencia_horaria=None,
                             profesional_pedido=None, despues_de: datetime | None = None):
    """Los próximos tres turnos reales, en orden; pueden cruzar días.

    Reusa las reglas de disponibilidad y la asignación del profesional. El límite
    de 90 días evita una búsqueda ilimitada si no existe cupo para esa práctica.
    """
    hoy = get_clinic_now().date()
    cursor = max(date.fromisoformat(target_date[:10]), hoy)
    if despues_de and despues_de.tzinfo:
        despues_de = despues_de.astimezone(timezone(timedelta(hours=-3))).replace(tzinfo=None)
    if despues_de:
        cursor = max(cursor, despues_de.date())
    limite = cursor + timedelta(days=90)
    candidatos = find_professionals_for_reason(reason, db)
    if profesional_pedido:
        pedido = buscar_profesional(db, profesional_pedido)
        candidatos = [p for p in candidatos if pedido and p.id == pedido.id]
    duracion = duracion_para_motivo(reason, db)
    turnos, primero = [], None
    while cursor <= limite and len(turnos) < 3:
        r = get_available_slots(db, cursor.isoformat(), location, reason, obra_social,
            preferencia_horaria=preferencia_horaria, profesional_pedido=profesional_pedido,
            eligio_fecha=bool(target_date), cronologico=True)
        if primero is None:
            primero = r
        # No cambiar de profesional cuando no hace esa práctica o no existe.
        if not candidatos:
            break
        dia = date.fromisoformat(r["date"])
        if dia > limite:
            break
        for hora in r.get("available_slots") or []:
            inicio = datetime.fromisoformat(f"{dia}T{hora}")
            if despues_de and inicio <= despues_de:
                continue
            prof = profesional_libre(db, candidatos, inicio, duracion, location)
            if not prof:
                continue
            if not turnos:
                primero = r
            turnos.append({"fecha": dia.isoformat(), "fecha_texto": fecha_en_palabras(dia),
                           "hora": hora, "profesional": prof.full_name})
            if len(turnos) == 3:
                break
        cursor = dia + timedelta(days=1)
    return {**(primero or {}), "next_slots": turnos,
            "available_slots": [t["hora"] for t in turnos]}
