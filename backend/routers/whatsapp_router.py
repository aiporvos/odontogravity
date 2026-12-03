"""Webhook y conversacion de WhatsApp (YCloud)."""
import os
import re
import json
import hmac
import time
import hashlib
import logging
import httpx
import asyncio
from datetime import datetime, timedelta
from fastapi import APIRouter, Request, Depends, BackgroundTasks, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from bot.ai_agent import chat
from backend.database import get_db, SessionLocal
from backend.models.chat_session import ChatSession, ChatMessage, ChatPlatform, MessageRole
from backend.models.config import AppConfig
from backend.services.whatsapp import (
    send_whatsapp_message, send_whatsapp_list, send_whatsapp_buttons,
    normalize_to_e164, ofuscar_telefono,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/whatsapp", tags=["WhatsApp"])

# Global locks to prevent race conditions per user
user_locks = {}

from backend.services.config import get_config

def get_or_create_session(db: Session, platform_user_id: str):
    session = db.query(ChatSession).filter(
        ChatSession.platform == ChatPlatform.whatsapp,
        ChatSession.platform_user_id == platform_user_id,
        ChatSession.is_active == True,
    ).first()
    if not session:
        session = ChatSession(
            platform=ChatPlatform.whatsapp,
            platform_user_id=platform_user_id,
        )
        db.add(session)
        db.commit()
        db.refresh(session)
    return session

# Cantidad de mensajes previos que se le pasan al LLM como contexto.
# Cada mensaje se reenvía en cada llamada, así que subirlo encarece tokens.
# 20 cubre una conversación completa de agendado (~10 intercambios) sin
# perder contexto de la obra social o el motivo que se dijo al principio.
HISTORY_LIMIT = 20


# Los mensajes de hace muchas horas no son la misma conversación. Antes se
# cargaban los últimos 20 sin mirar la fecha, así que el bot podía retomar a
# mitad de camino una charla de hace semanas, como si el paciente nunca se
# hubiera ido. La ficha del paciente (quien_me_escribe) da la continuidad que
# de verdad importa; el hilo textual viejo solo confunde.
VENTANA_CONVERSACION = timedelta(hours=6)


def load_history(db: Session, session_id) -> list[dict]:
    # Fetch LATEST N messages, ordered oldest-to-newest for the LLM
    corte = datetime.utcnow() - VENTANA_CONVERSACION
    subquery = db.query(ChatMessage).filter(
        ChatMessage.session_id == session_id,
        ChatMessage.created_at >= corte,
        # Los de sistema son marcas internas (gestión humana), no charla.
        ChatMessage.role != MessageRole.system,
    ).order_by(ChatMessage.created_at.desc()).limit(HISTORY_LIMIT).all()
    
    # Reverse them to be in chronological order
    subquery.reverse()
    
    # Antes esto hacia print() del contenido de cada mensaje: la conversacion
    # entera del paciente quedaba en stdout del contenedor.
    logger.debug("Historial de %s: %d mensajes", session_id, len(subquery))

    return [{"role": m.role.value, "content": m.content} for m in subquery]

# Marca interna: alguien de la clínica escribió a mano en este chat. Sirve para
# que, vencida la pausa, el bot no pise una gestión de turno que sigue abierta
# (chat real 24/11: la secretaria negociaba un turno "provisorio"
# y días después el bot le contestaba "no encuentro turnos asociados").
MARCA_GESTION_HUMANA = "[gestion_humana]"
MARCA_DEVUELTO_AL_BOT = "[devuelto_al_bot]"
MARCA_CONTROL_HUMANO = "[control_humano]"


def marcar_gestion_humana(db: Session, session_id):
    save_message(db, session_id, MessageRole.system, MARCA_GESTION_HUMANA)
    save_message(db, session_id, MessageRole.system, MARCA_CONTROL_HUMANO)


def gestion_humana_reciente(db: Session, session_id) -> bool:
    """Listo también termina la marca reciente; no reabrir el pase por historial."""
    ultima = db.query(ChatMessage).filter(
        ChatMessage.session_id == session_id,
        ChatMessage.role == MessageRole.system,
        ChatMessage.content.in_([MARCA_GESTION_HUMANA, MARCA_CONTROL_HUMANO, MARCA_DEVUELTO_AL_BOT]),
    ).order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc()).first()
    if not ultima or ultima.content == MARCA_DEVUELTO_AL_BOT:
        return False
    return (ultima.content == MARCA_CONTROL_HUMANO
            or ultima.created_at >= datetime.utcnow() - timedelta(hours=72))


def control_humano_activo(db: Session, session_id) -> bool:
    """Las nuevas tomas de control terminan con Listo; las marcas antiguas no se reinterpretan."""
    ultima = db.query(ChatMessage).filter(
        ChatMessage.session_id == session_id,
        ChatMessage.role == MessageRole.system,
        ChatMessage.content.in_([MARCA_CONTROL_HUMANO, MARCA_DEVUELTO_AL_BOT]),
    ).order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc()).first()
    return bool(ultima and ultima.content == MARCA_CONTROL_HUMANO)


def atencion_humana_activa(db: Session, session) -> bool:
    from backend.services.derivaciones import hay_pendiente
    return control_humano_activo(db, session.id) or hay_pendiente(db, session.platform_user_id)


def save_message(db: Session, session_id, role: MessageRole, content: str):
    import time
    msg = ChatMessage(session_id=session_id, role=role, content=content)
    db.add(msg)
    db.commit()
    time.sleep(0.02) # Ensure next message has a different timestamp

MAX_BYTES_AUDIO = 16 * 1024 * 1024


async def transcribe_audio_url(url: str) -> str:
    """Transcribe audio from URL using OpenAI Whisper."""
    openai_key = get_config("OPENAI_API_KEY")
    if not openai_key:
        logger.warning("⚠️ OpenAI API Key missing! Cannot transcribe audio.")
        return ""
    
    async with httpx.AsyncClient() as client:
        # Check if URL is from YCloud, requiring API key authorization
        headers = {}
        if "ycloud.com" in url:
            api_key = get_config("YCLOUD_API_KEY")
            if api_key:
                headers["X-API-Key"] = api_key
        
        # Download file
        try:
            logger.info(f"📥 Downloading audio from {url}...")
            audio_resp = await client.get(url, headers=headers)
            if audio_resp.status_code != 200:
                logger.error(f"❌ Failed to download audio: status {audio_resp.status_code}")
                return ""
        except Exception as e:
            logger.error(f"❌ Exception downloading audio: {e}")
            return ""
        
        # WhatsApp no manda audios de mas de 16 MB: algo mas grande no es un
        # audio de un paciente y no se escribe a disco ni se manda a transcribir.
        if len(audio_resp.content) > MAX_BYTES_AUDIO:
            logger.warning("⚠️ Audio descartado: %d bytes (tope %d)", len(audio_resp.content), MAX_BYTES_AUDIO)
            return ""

        file_path = f"/tmp/wa_audio_{datetime.now().timestamp()}.ogg"
        with open(file_path, "wb") as f:
            f.write(audio_resp.content)
            
        try:
            # Transcribe
            logger.info("🎙️ Sending audio file to Whisper for transcription...")
            openai_headers = {"Authorization": f"Bearer {openai_key}"}
            with open(file_path, "rb") as f:
                trans_files = {"file": ("audio.ogg", f, "audio/ogg"), "model": (None, "whisper-1")}
                trans_url = "https://api.openai.com/v1/audio/transcriptions"
                r = await client.post(trans_url, headers=openai_headers, files=trans_files, timeout=60)
                r.raise_for_status()
                transcribed_text = r.json()["text"]
                logger.info(f"✅ Audio transcripto ({len(transcribed_text)} caracteres)")
                return transcribed_text
        except Exception as e:
            logger.error(f"❌ WhatsApp transcription error: {e}")
            return ""
        finally:
            if os.path.exists(file_path):
                os.remove(file_path)
    return ""

# ── Autenticacion del webhook ────────────────────────────────────────────────
# Sin esto el endpoint aceptaba cualquier POST y creia el numero que viniera en
# el campo "from". Todo el modelo de identidad del bot (que un paciente solo
# pueda ver y cancelar SUS turnos) se apoya en ese dato, asi que cualquiera que
# conociera la URL podia hacerse pasar por otro paciente.
#
# YCloud firma cada evento con HMAC-SHA256 sobre "{timestamp}.{body}" y lo manda
# en el header YCloud-Signature con el formato "t=<unix>,s=<hex>".
TOLERANCIA_FIRMA = 300  # segundos; descarta reenvios viejos (replay)


def _firma_valida(raw: bytes, header: str | None, secreto: str) -> bool:
    if not header:
        return False
    try:
        partes = dict(p.split("=", 1) for p in header.split(","))
        ts, firma = partes["t"], partes["s"]
    except (ValueError, KeyError):
        return False

    try:
        if abs(time.time() - int(ts)) > TOLERANCIA_FIRMA:
            logger.warning("🔒 Webhook con timestamp fuera de tolerancia (posible replay).")
            return False
    except ValueError:
        return False

    esperada = hmac.new(
        secreto.encode(), f"{ts}.".encode() + raw, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(firma, esperada)


def _autenticar_webhook(raw: bytes, header: str | None):
    """Corta el request si no viene firmado por YCloud.

    Secreto y ENFORCE salen SOLO del entorno (Dokploy), nunca de app_configs:
    desde el panel un admin (o quien le robe la sesion) podia apagar la
    verificacion. Sin secreto no se puede verificar nada, asi que se rechaza:
    antes se dejaba pasar y cualquiera que conociera la URL se hacia pasar por
    cualquier paciente.
    """
    secreto = os.getenv("YCLOUD_WEBHOOK_SECRET", "").strip()
    if not secreto:
        logger.error(
            "🔒 Webhook rechazado: YCLOUD_WEBHOOK_SECRET sin configurar. Cargalo "
            "en el Environment de Dokploy y en el panel de YCloud."
        )
        raise HTTPException(503, "Webhook not configured")
    valida = _firma_valida(raw, header, secreto)

    if os.getenv("YCLOUD_WEBHOOK_ENFORCE", "true").strip().lower() == "false":
        # Modo ensayo: no rechaza nada, pero deja dicho en el log si la firma
        # HABRIA pasado. Sirve para activar la verificacion sin arriesgarse a
        # dejar el bot mudo: se despliega asi, se manda un WhatsApp de prueba,
        # se mira el log y recien despues se pone ENFORCE en true.
        if valida:
            logger.warning(
                "🧪 Verificación en modo ENSAYO (ENFORCE=false). La firma de este "
                "mensaje es VÁLIDA ✅ — el secreto es correcto y ya podés poner "
                "YCLOUD_WEBHOOK_ENFORCE=true."
            )
        else:
            logger.error(
                "🧪 Verificación en modo ENSAYO (ENFORCE=false). La firma de este "
                "mensaje NO valida ❌ — si activaras ENFORCE ahora, el bot dejaría "
                "de responder. Revisá que YCLOUD_WEBHOOK_SECRET sea el secreto del "
                "endpoint en YCloud."
            )
        return

    if not valida:
        logger.error(
            "🔒 Webhook rechazado: firma inválida o ausente. Si el bot dejó de "
            "responder, poné YCLOUD_WEBHOOK_ENFORCE=false para volver al aire "
            "mientras revisás el secreto."
        )
        raise HTTPException(401, "Invalid signature")


# YCloud reintenta el webhook si no recibe 2xx a tiempo. Sin esto, cada
# reintento generaba otra respuesta completa: un mensaje cobrado de mas.
# Vive en la base (no en memoria) para sobrevivir reinicios y servir con mas de
# un proceso. Se guardan 2 dias: YCloud no reintenta despues de eso.
DIAS_DUPLICADOS = 2


def ya_procesado(id_mensaje: str | None) -> bool:
    if not id_mensaje:
        return False
    db = SessionLocal()
    try:
        # Primero se olvidan los viejos: si no, un id de hace dias contaria
        # como duplicado.
        db.execute(
            text("DELETE FROM mensajes_procesados WHERE recibido < now() - make_interval(days => :d)"),
            {"d": DIAS_DUPLICADOS},
        )
        nuevo = db.execute(
            text("INSERT INTO mensajes_procesados (wamid) VALUES (:w) "
                 "ON CONFLICT DO NOTHING RETURNING wamid"),
            {"w": id_mensaje},
        ).first()
        db.commit()
        return nuevo is None
    except Exception as e:
        # Ante la duda se procesa: un duplicado cuesta un mensaje de mas,
        # perder un mensaje del paciente cuesta mucho mas.
        db.rollback()
        logger.error("No se pudo registrar el mensaje como procesado: %s", e)
        return False
    finally:
        db.close()


@router.post("/webhook")
async def ycloud_webhook(request: Request, background_tasks: BackgroundTasks):
    """YCloud WhatsApp Webhook handler."""
    raw = await request.body()
    _autenticar_webhook(raw, request.headers.get("YCloud-Signature"))

    try:
        payload = json.loads(raw)
        # El payload trae el telefono y el texto del paciente. En INFO eso deja
        # datos de salud en los logs del contenedor, asi que solo va el tipo de
        # evento; el detalle completo queda en DEBUG.
        logger.info(f"📩 Webhook de YCloud: {payload.get('type')}")
        logger.debug(f"Payload completo: {json.dumps(payload, indent=2)}")
    except Exception:
        logger.error("❌ Error al parsear JSON del webhook")
        return {"status": "error", "message": "Invalid JSON"}

    event_type = payload.get("type")

    # La secretaria contestando desde el WhatsApp de la clínica. Este evento
    # llega SOLO cuando el mensaje se escribió a mano desde la app (lo que sale
    # por la API no lo dispara), asi que todo eco es una persona real tomando la
    # conversacion y el bot tiene que correrse.
    #
    # Sin esto el bot no se enteraba y seguia respondiendo en paralelo: paso en
    # vivo con pacientes, con la secretaria teniendo que aclarar "ESTA
    # CONTESTANDO EL ASISTENTE VIRTUAL TAMBIEN JAJA".
    if event_type == "whatsapp.smb.message.echoes":
        eco = payload.get("whatsappMessage", {})
        paciente = "".join(filter(str.isdigit, eco.get("to") or ""))
        texto_humano = (eco.get("text", {}) or {}).get("body", "") or ""
        if paciente:
            background_tasks.add_task(
                _pausar_por_intervencion_humana,
                f"{paciente}@s.whatsapp.net",
                texto_humano,
            )
        return {"status": "human_takeover"}

    if event_type != "whatsapp.inbound_message.received":
        logger.info(f"⏭️ Evento ignorado (no es inbound message): {event_type}")
        return {"status": "ignored"}

    msg_data = payload.get("whatsappInboundMessage", {})
    if not msg_data:
        logger.warning("⚠️ No se encontró whatsappInboundMessage en el payload")
        return {"status": "ignored_no_message_data"}

    if ya_procesado(msg_data.get("wamid") or msg_data.get("id")):
        logger.info("⏭️ Webhook repetido para el mismo mensaje: ignorado")
        return {"status": "ignored_duplicate"}

    from_number = msg_data.get("from")
    to_number = msg_data.get("to")
    
    if not from_number:
        logger.warning("⚠️ Mensaje sin número de origen ('from')")
        return {"status": "ignored_no_sender"}

    # Evitar bucles: Ignorar si el mensaje proviene de nuestro propio número
    from_phone_norm = normalize_to_e164(get_config("YCLOUD_FROM_PHONE"))
    if from_phone_norm and normalize_to_e164(from_number) == from_phone_norm:
        # Un mensaje "propio" puede ser el eco del bot o una respuesta que el
        # personal tipeó a mano desde el WhatsApp de la clínica. En el segundo
        # caso el bot no se enteraba y le seguía respondiendo al paciente por
        # su cuenta, pisándose con lo que la persona ya le había dicho.
        #
        # Se distingue comparando con lo último que mandó el bot: si el texto
        # no coincide, lo escribió una persona y el bot se calla un rato en esa
        # conversación. Sin palabras clave que nadie tenga que recordar.
        texto_propio = ""
        if msg_data.get("type") == "text":
            texto_propio = (msg_data.get("text", {}).get("body") or "").strip()
        elif msg_data.get("type") in ("image", "video", "document", "audio", "sticker"):
            # El bot nunca manda archivos ni audios: si salió uno desde el
            # número de la clínica, lo mandó la secretaria a mano.
            texto_propio = f"[La secretaria mandó un {msg_data.get('type')}]"
        clean_to = "".join(filter(str.isdigit, to_number or ""))
        if texto_propio and clean_to:
            background_tasks.add_task(
                _quizas_pausar_por_intervencion_humana,
                f"{clean_to}@s.whatsapp.net",
                texto_propio,
            )
        logger.info("⏭️ Mensaje enviado por nosotros mismos (ignorado)")
        return {"status": "ignored_self"}

    # Formato JID para compatibilidad hacia atrás en la base de datos (ej: 549341xxxxxxx@s.whatsapp.net)
    clean_from = "".join(filter(str.isdigit, from_number))
    remote_jid = f"{clean_from}@s.whatsapp.net"

    text = ""
    message_type = msg_data.get("type")
    logger.info(f"📝 Tipo de mensaje: {message_type} de {remote_jid}")

    if message_type == "text":
        text = msg_data.get("text", {}).get("body", "")
    elif message_type == "audio":
        audio_url = msg_data.get("audio", {}).get("link")
        if audio_url:
            logger.info("🎙️ Procesando mensaje de audio...")
            background_tasks.add_task(handle_audio_message, remote_jid, audio_url)
            return {"status": "processing_audio"}
    elif message_type == "interactive":
        # Manejar respuestas interactivas de botones o listas
        interactive = msg_data.get("interactive", {})
        interactive_type = interactive.get("type")
        if interactive_type == "button_reply":
            text = interactive.get("button_reply", {}).get("title", "")
        elif interactive_type == "list_reply":
            text = interactive.get("list_reply", {}).get("title", "")
    elif message_type == "reaction":
        # Reacciones (👍 a un mensaje) — ignorar silenciosamente
        logger.info(f"⏭️ Reacción recibida de {remote_jid}, ignorada")
        return {"status": "ignored_reaction"}
    elif message_type in ("image", "video", "document"):
        # Imágenes, videos, documentos: el bot no los lee, la secretaria sí.
        logger.info(f"📎 Archivo {message_type} recibido de {ofuscar_telefono(remote_jid)}")
        if bot_silenciado(remote_jid):
            return {"status": "silenciado"}
        # Un aviso por tanda, no uno por archivo. Mandar cuatro fotos seguidas
        # devolvia cuatro veces el mismo texto: paso en vivo.
        if not _corresponde_avisar(remote_jid):
            return {"status": "aviso_ya_enviado"}
        epigrafe = (msg_data.get(message_type) or {}).get("caption") or ""
        background_tasks.add_task(_avisar_archivo, remote_jid, message_type, epigrafe)
        return {"status": "replied_unsupported_media"}
    elif message_type == "sticker":
        # Stickers — ignorar silenciosamente (no aportan info)
        logger.info(f"⏭️ Sticker recibido de {ofuscar_telefono(remote_jid)}, ignorado")
        return {"status": "ignored_sticker"}
    elif message_type in ("location", "contacts"):
        logger.info(f"⏭️ {message_type} recibido de {ofuscar_telefono(remote_jid)}")
        if bot_silenciado(remote_jid):
            return {"status": "silenciado"}
        if not _corresponde_avisar(remote_jid):
            return {"status": "aviso_ya_enviado"}
        background_tasks.add_task(
            send_whatsapp_message,
            remote_jid,
            "Gracias, pero no puedo procesar ese tipo de mensaje. "
            "¿Puedo ayudarte a agendar, cancelar o consultar un turno? 😊",
        )
        return {"status": "replied_unsupported_type"}

    if text:
        logger.info(f"🤖 Procesando texto ({len(text)} caracteres)")
        background_tasks.add_task(encolar_texto, remote_jid, text)
        return {"status": "processing_text"}

    logger.warning(f"⚠️ Tipo de mensaje no soportado: {message_type}")
    return {"status": "ignored_unsupported_type"}

_NOMBRE_ARCHIVO = {"image": "una foto", "video": "un video", "document": "un documento"}

AVISO_ARCHIVO = (
    "¡Gracias! 😊 Por acá no puedo ver fotos, videos ni documentos (audios y mensajes sí). "
    "Puedo ayudarte a *sacar, confirmar, cambiar o cancelar un turno* y con dudas de obras "
    "sociales, horarios y dirección. Si lo que mandaste es un estudio, una orden o una receta, "
    "le paso tu consulta a la secretaria para que lo vea y te responde por este mismo chat 🙏"
)
HORAS_ENTRE_AVISOS_DE_ARCHIVO = 12


async def _avisar_archivo(remote_jid: str, tipo: str, epigrafe: str = ""):
    """Foto, video o documento del paciente.

    Chats reales 30/11: el aviso viejo ("comunicate directamente con la
    clínica") salía solo, sin contexto y a veces dos veces seguidas. Ahora:
    - el archivo queda como caso en la bandeja para que la secretaria lo vea;
    - el aviso sale una sola vez cada 12 h por chat y queda en el historial
      (así su eco tampoco se confunde con una persona escribiendo);
    - si la secretaria atendió este chat hace poco, no se avisa nada: el
      archivo seguramente es para ella.
    """
    from backend.models.derivacion import MotivoDerivacion
    from backend.services.derivaciones import crear_derivacion
    db = SessionLocal()
    try:
        session = get_or_create_session(db, remote_jid)
        que = _NOMBRE_ARCHIVO.get(tipo, "un archivo")
        resumen = f"Mandó {que}" + (f" con el texto: «{epigrafe.strip()[:300]}»" if epigrafe.strip() else " (sin texto)")
        save_message(db, session.id, MessageRole.user, f"[{resumen}]")
        crear_derivacion(db, remote_jid, MotivoDerivacion.otro,
                         resumen + ". Mirá el archivo en WhatsApp.")
        if gestion_humana_reciente(db, session.id):
            logger.info("📎 Archivo en un chat que atiende la secretaria: sin aviso automático.")
            return
        corte = datetime.utcnow() - timedelta(hours=HORAS_ENTRE_AVISOS_DE_ARCHIVO)
        ya_avisado = db.query(ChatMessage).filter(
            ChatMessage.session_id == session.id,
            ChatMessage.role == MessageRole.assistant,
            ChatMessage.content == AVISO_ARCHIVO,
            ChatMessage.created_at >= corte,
        ).first()
        if ya_avisado:
            return
        save_message(db, session.id, MessageRole.assistant, AVISO_ARCHIVO)
        await send_whatsapp_message(remote_jid, AVISO_ARCHIVO)
    except Exception as e:
        logger.error(f"Error avisando archivo: {e}", exc_info=True)
    finally:
        db.close()


def _cargar_estado(session) -> dict:
    """Datos que el paciente ya dio en esta conversación.

    Se guardan en context_data (que ya existía en el modelo para esto) para que
    el modelo no tenga que re-deducirlos leyendo el historial en cada mensaje.
    """
    if not session.context_data:
        return {}
    try:
        datos = json.loads(session.context_data)
        return datos if isinstance(datos, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _guardar_estado(db: Session, session, estado: dict | None):
    if estado is None:
        return
    try:
        session.context_data = json.dumps(estado, ensure_ascii=False)
        db.commit()
    except Exception as e:
        logger.error(f"No se pudo guardar el estado de la conversación: {e}")


# Cuánto se calla el bot cuando una persona toma la conversación.
# El valor efectivo sale de MINUTOS_PAUSA_HUMANA (default 480 = 8 h).
PAUSA_INTERVENCION_HUMANA = timedelta(minutes=480)


def bot_silenciado(remote_jid: str) -> bool:
    """Si el bot NO debe responder nada en esa conversacion, ni siquiera un aviso.

    La pausa se verificaba solo dentro de handle_text_message, asi que las
    respuestas automaticas a archivos, ubicaciones y contactos se disparaban
    igual desde el webhook. Un paciente mando un PDF con el bot pausado y le
    contesto "solo puedo procesar texto y audio", pisandose con la secretaria
    que estaba atendiendo esa conversacion a mano.

    Cubre las dos formas de silencio: el interruptor global del panel y la pausa
    por intervencion humana en esta conversacion puntual.
    """
    if (get_config("BOT_IS_ACTIVE", "true") or "true").strip().lower() == "false":
        logger.info("⏸️ Bot pausado (global): no se responde a %s.",
                    ofuscar_telefono(remote_jid))
        return True

    db = SessionLocal()
    try:
        session = get_or_create_session(db, remote_jid)
        if session.paused_until and session.paused_until > datetime.utcnow():
            logger.info(
                "⏸️ Conversación atendida por una persona hasta %s: no se responde a %s.",
                session.paused_until, ofuscar_telefono(remote_jid),
            )
            return True

        return atencion_humana_activa(db, session)
    except Exception as e:
        logger.error(f"Error verificando si el bot está pausado: {e}", exc_info=True)
        return True  # No hablar encima de una persona si no se pudo verificar el control.
    finally:
        db.close()


def _minutos_de_pausa() -> int:
    """Cuanto se calla el bot cuando alguien de la clinica toma la conversacion.

    Default 8 horas: con 30 minutos (caso Collado 16/09) recepción escribía a
    la mañana y el bot retomaba al mediodía pisando una gestión humana
    (firmar historia clínica / PAMI). Configurable desde el panel.
    """
    try:
        return max(1, int((get_config("MINUTOS_PAUSA_HUMANA", "480") or "480").strip()))
    except (TypeError, ValueError):
        return 480


async def _pausar_por_intervencion_humana(remote_jid: str, texto: str):
    """Silencia el bot en esa conversacion y guarda lo que dijo la persona.

    El texto se guarda como parte del historial para que, si el bot vuelve a
    responder cuando venza la pausa, sepa lo que ya le dijeron al paciente en
    vez de arrancar de cero y contradecir a la secretaria.
    """
    # Recepcion tiene prioridad: lo que el bot este por decir queda invalidado
    # en el acto. Sin esto, una respuesta ya generada salia igual encima de la
    # secretaria, y un lote todavia en espera se contestaba despues.
    nueva_version(remote_jid)
    lote = _lotes.pop(remote_jid, None)
    if lote and lote.get("tarea") and not lote["tarea"].done():
        lote["tarea"].cancel()

    db = SessionLocal()
    try:
        session = get_or_create_session(db, remote_jid)
        minutos = _minutos_de_pausa()
        session.paused_until = datetime.utcnow() + timedelta(minutes=minutos)
        db.commit()
        marcar_gestion_humana(db, session.id)
        from backend.services.derivaciones import crear_derivacion
        from backend.models.derivacion import MotivoDerivacion
        crear_derivacion(db, remote_jid, MotivoDerivacion.otro,
                         "La secretaria está atendiendo este chat desde WhatsApp.")
        if texto.strip():
            save_message(db, session.id, MessageRole.assistant, texto.strip())
        logger.info(
            "🔕 Alguien de la clínica contestó a mano en %s: el bot se calla %d minutos.",
            ofuscar_telefono(remote_jid), minutos,
        )
    except Exception as e:
        logger.error(f"Error pausando por intervención humana: {e}", exc_info=True)
    finally:
        db.close()


async def _quizas_pausar_por_intervencion_humana(remote_jid: str, texto: str):
    """Pausa el bot si el mensaje propio NO fue del bot, sino de una persona."""
    db = SessionLocal()
    try:
        session = get_or_create_session(db, remote_jid)
        ultimo_bot = (
            db.query(ChatMessage)
            .filter(ChatMessage.session_id == session.id,
                    ChatMessage.role == MessageRole.assistant)
            .order_by(ChatMessage.created_at.desc())
            .first()
        )
        # Si coincide con lo último que dijo el bot, es su propio eco.
        if ultimo_bot and ultimo_bot.content.strip()[:120] == texto[:120]:
            return
        await _pausar_por_intervencion_humana(remote_jid, texto)
    except Exception as e:
        logger.error(f"Error evaluando intervención humana: {e}")
    finally:
        db.close()


# Frases con las que el paciente pide hablar con una persona.
_PEDIDOS_DE_HUMANO = (
    "hablar con una persona", "hablar con alguien", "atencion humana",
    "atención humana", "con un humano", "operador", "una persona real",
    "no quiero el bot", "hablar con la clinica", "hablar con la clínica",
    "quiero hablar con", "comunicarme con alguien",
)


def _pide_humano(texto: str) -> bool:
    t = (texto or "").lower()
    return any(f in t for f in _PEDIDOS_DE_HUMANO)


# ── Paso a la secretaria (bandeja "Necesita atención") ───────────────────────
# 30/11/2026: el único teléfono del consultorio es este mismo WhatsApp, así que
# "llamá al consultorio" no tenía salida. Toda respuesta que diga la frase de
# paso deja (o actualiza) un caso en la bandeja del panel: la promesa siempre
# tiene una fila detrás, la arme el guion, el agente o este archivo.

TEXTO_YA_PASADO = (
    "Ya le pasé tu consulta a la secretaria 😊 Te responde por este mismo chat apenas "
    "pueda. Si mientras tanto necesitás otra cosa (sacar, cambiar o cancelar un turno), decime."
)


def _motivo_del_paso(textos: list[str], respuesta: str):
    from backend.models.derivacion import MotivoDerivacion
    t = " ".join(textos).lower()
    if _pide_humano(t):
        return MotivoDerivacion.pedido_de_persona
    if re.search(r"urgen|dolor|hinchad|sangr|no aguanto|flem", t):
        return MotivoDerivacion.clinico
    if re.search(r"\bturno\b", t + " " + respuesta.lower()) and re.search(r"ten[ií]a|tengo|reprogram|cambiar|cancel|mover", t):
        return MotivoDerivacion.identidad
    if re.search(r"precio|cuanto sale|cuánto sale|cuesta|valor|presupuesto", t):
        return MotivoDerivacion.dato_faltante
    return MotivoDerivacion.otro


def _resumen_para_secretaria(textos: list[str]) -> str:
    """Lo que dijo el paciente en sus palabras (las últimas partes)."""
    limpios = [x.replace("[Audio Transcrito]: ", "🎙️ ").strip() for x in textos if x and x.strip()]
    return " / ".join(limpios[-4:])[:600] or "Escribió y el asistente no pudo resolverlo."


def registrar_paso_a_secretaria(db: Session, remote_jid: str, textos: list[str],
                                respuesta: str, desde: datetime | None = None,
                                motivo=None, resumen: str | None = None) -> str:
    """Asegura el caso en la bandeja y devuelve el texto final a mandar.

    Si ya había un caso abierto de ANTES de este mensaje, no se repite el
    párrafo entero: se le recuerda que ya está pasado (chat real 30/11: el
    paciente recibía dos respuestas distintas seguidas).
    """
    from backend.services.derivaciones import crear_derivacion, pendiente_de
    try:
        previa = pendiente_de(db, remote_jid)
        repetida = bool(previa and desde and previa.created_at and previa.created_at < desde)
        crear_derivacion(db, remote_jid, motivo or _motivo_del_paso(textos, respuesta),
                         resumen or _resumen_para_secretaria(textos))
        return TEXTO_YA_PASADO if repetida else respuesta
    except Exception as e:
        logger.error("No se pudo registrar el paso a la secretaria: %s", e, exc_info=True)
        return respuesta


# Cualquier forma de prometer el pase, no solo la frase fija: la respuesta a
# preguntas sueltas (precios, 30/11) la redacta la IA y decía "Te paso tu
# consulta a la secretaria…" sin que quedara nada en la bandeja.
_PROMETE_PASO = re.compile(
    r"\b(te|le|se (la|lo))\s+(paso|pas[eé])\b[^.!?\n]{0,40}\b(a|con) (la )?secretari[ao]"
    r"|\b(la )?secretari[ao] te (va a )?(responde|contesta|escribe|avisa)",
    re.IGNORECASE,
)


def es_paso_a_secretaria(texto: str) -> bool:
    from bot.tools.appointment_tools import FRASE_PASO_SECRETARIA
    t = texto or ""
    return FRASE_PASO_SECRETARIA in t.lower() or bool(_PROMETE_PASO.search(t))


# ── Garantías por código sobre lo que responde el modelo ─────────────────────
# El prompt le pide al modelo que no se repita y que no se presente dos veces.
# En producción no lo cumple: se presentaba en CADA mensaje ("¡Buenas noches!
# Soy DentiBot...") y repetía la misma pregunta palabra por palabra cuando la
# respuesta del paciente no le servía. Un prompt es un pedido; esto es una
# garantía.

_PRESENTACION = re.compile(
    r"^[¡!]*\s*(hola|buen[oa]?s?\s+(d[ií]as?|tardes|noches))?[!¡.,\s]*"
    r"soy\s+dentibot[^.!?\n]*[.!?\n]+\s*",
    re.IGNORECASE,
)

# Saludo suelto al principio, con o sin el nombre del paciente detrás:
# "¡Buenas noches, Claudio! 😊", "Hola Claudio,", "Buen día!".
# El modelo lo repetía en cada mensaje de la misma conversación, y la regex
# anterior solo cazaba el caso que además decía "soy DentiBot".
_SALUDO_SUELTO = re.compile(
    r"^[¡!]*\s*(hola|buen[oa]?s?\s+(d[ií]as?|tardes|noches))"
    r"[^.!?\n]{0,40}?[!¡.,]+[\s\U0001F300-\U0001FAFF☀-➿]*",
    re.IGNORECASE,
)


# ── Cierres de conversación ─────────────────────────────────────────────────
# "Gracias" después de un turno ya reservado, y "Ok" después de un recordatorio,
# no son pedidos nuevos. El bot contestaba "¿En qué puedo ayudarte hoy?" y
# arrancaba otra admisión, perdiendo el contexto de lo que acababa de pasar.

_AGRADECE = re.compile(
    r"^\s*(muchas\s+)?(gracias|graciasss*|mil\s+gracias|dale\s+gracias|"
    r"ok+|ok(ay|ey|is)|listo|perfecto|barbaro|buenisimo|genial|de\s+una|"
    r"joya|excelente|👍+|🙏+|😊+|✅+)"
    r"[\s!\.,¡👍🙏😊🥰❤️✅]*$",
    re.IGNORECASE,
)

# "Perfecto, muchas gracias": varias juntas, sin nada mas, tambien cierran.
_PALABRAS_DE_CIERRE = {
    "gracias", "muchas", "mil", "perfecto", "perfecta", "listo", "lista", "genial", "ok",
    "dale", "barbaro", "buenisimo", "joya", "excelente", "bueno", "buenisimo", "igualmente",
    "de", "una", "re", "graciass", "graciasss",
}

_CORTESIA = re.compile(
    r"\b(nos\s+vemos(\s+el\s+\w+)?|ahi\s+estar(e|emos)|alli\s+estar(e|emos)|"
    r"quedo\s+atent[oa]|saludos?|que\s+tengas?\s+(un\s+)?(lindo|buen|excelente|hermoso)\s+"
    r"(dia|tarde|noche|finde|fin\s+de\s+semana)|buen\s+(dia|finde)|buenas\s+(tardes|noches)|"
    r"hasta\s+(luego|pronto|manana|el\s+\w+)|chau|un\s+abrazo|besos?|bendiciones)\b",
    re.IGNORECASE,
)

_PIDE_ALGO_MAS = re.compile(
    r"[?¿]|\b(turno|cancel|reprogram|cambiar|precio|cuanto|alias|direccion|"
    r"donde|horario|necesito|quiero|puedo|me\s+pas|consulta)\b",
    re.IGNORECASE,
)


def es_solo_un_cierre(texto: str) -> bool:
    """Si el mensaje es solo un agradecimiento o un acuse, sin pedido nuevo.

    "Gracias!! Que tengas un lindo día!!! ☺️" cierra la conversación.
    "Gracias, ¿me pasás el alias?" NO: trae un pedido y hay que resolverlo.
    """
    limpio = _sin_acentos_simple(texto or "").strip()
    if not limpio or len(limpio) > 80:
        return False
    if _PIDE_ALGO_MAS.search(limpio):
        return False
    # Sin las despedidas tiene que quedar un agradecimiento (o nada). Simulacion
    # 22/10: "Gracias, quedo atento. ¡Nos vemos!" despues de agendar no se
    # reconocia como cierre y el bot volvia a ofrecer horarios.
    resto = _CORTESIA.sub(" ", limpio)
    resto = re.sub(r"[\s!\.,¡☺️😊🙏👍❤️]+", " ", resto).strip()
    return not resto or bool(_AGRADECE.match(resto)) or set(resto.lower().split()) <= _PALABRAS_DE_CIERRE


# Aviso de demora / "vamos en camino" sobre un turno que ya tiene.
# Caso real 16/09 (Kiara): "Llegamos un poquito más tarde, pero vamos" y el bot
# abrió una admisión nueva buscando turnos de inflamación.
_AVISO_DEMORA = re.compile(
    r"\b("
    r"llegamos?\s+(un\s+)?(poquito\s+|poco\s+)?(mas\s+)?tarde|"
    r"voy\s+(un\s+)?(poquito\s+|poco\s+)?(mas\s+)?tarde|"
    r"me\s+atras[eo]|nos\s+atrasamos|"
    r"estamos?\s+en\s+camino|voy\s+en\s+camino|"
    r"ya\s+(voy|vamos|salgo|salimos)|"
    r"(pero\s+)?vamos\b|"
    r"demor(o|amos|ando)"
    r")\b",
    re.IGNORECASE,
)

_PIDE_TURNO_NUEVO = re.compile(
    r"\b(turno|cancel|reprogram|cambiar|precio|cuanto|alias|"
    r"necesito|quiero\s+(un\s+)?turno|sacar\s+turno)\b",
    re.IGNORECASE,
)


def es_aviso_de_demora(texto: str) -> bool:
    """True si el paciente avisa que llega tarde / va en camino, sin pedido nuevo."""
    limpio = _sin_acentos_simple(texto or "").strip()
    if not limpio or len(limpio) > 160:
        return False
    if _PIDE_TURNO_NUEVO.search(limpio):
        return False
    return bool(_AVISO_DEMORA.search(limpio))


RESPUESTA_DEMORA = "Dale, te esperamos. ¡Gracias por avisar! 😊"


def _sin_acentos_simple(texto: str) -> str:
    import unicodedata
    return "".join(
        c for c in unicodedata.normalize("NFD", texto or "")
        if unicodedata.category(c) != "Mn"
    )


def quitar_presentacion(texto: str) -> str:
    """Saca el saludo inicial cuando la charla ya venía empezada.

    Primero el "Soy DentiBot...", después un saludo suelto si quedó. Se hace por
    código y no por prompt porque el prompt ya lo pedía y el modelo igual
    saludaba de nuevo: pedir no es garantizar.
    """
    limpio = _PRESENTACION.sub("", texto, count=1).lstrip()
    if limpio == texto:
        limpio = _SALUDO_SUELTO.sub("", texto, count=1).lstrip()
    # Si al sacarlo no queda nada útil, se deja el original.
    return limpio if len(limpio) > 15 else texto



# Muletillas con las que el modelo arranca una respuesta "distinta" que es la
# misma: "No, el Dr. X…" vs "El Dr. X…". Charla 21/09.
_MULETILLAS = re.compile(
    r"^(no|s[ií]|bueno|dale|perfecto|claro|ok|entiendo|entendido|lamentablemente|"
    r"perd[oó]n|disculp[aá])[,.!:]?\s+",
    re.IGNORECASE,
)

# Cuantas respuestas hacia atras se mira. Con 2, "A, B, A" se escapaba.
RESPUESTAS_A_MIRAR = 4


def _normalizar(texto: str) -> str:
    t = " ".join((texto or "").lower().split())
    # Dos pasadas: "no, bueno, el dr…"
    for _ in range(2):
        t = _MULETILLAS.sub("", t)
    return t


def es_repeticion(nueva: str, anteriores: list[str]) -> bool:
    """True si el bot está por decir casi lo mismo que ya dijo.

    Compara contra sus últimas respuestas. Sin esto, si el paciente contesta
    algo que el modelo no logra interpretar, se queda haciendo la misma
    pregunta indefinidamente.
    """
    from difflib import SequenceMatcher

    n = _normalizar(nueva)
    if len(n) < 20:
        return False
    for previa in anteriores[-RESPUESTAS_A_MIRAR:]:
        pv = _normalizar(previa)
        if not pv:
            continue
        if n == pv:
            return True
        # Casi iguales: mismo arranque largo (reformulaciones mínimas).
        corto = min(len(n), len(pv))
        if corto > 60 and n[:60] == pv[:60]:
            return True
        # O casi todo el texto igual con alguna palabra cambiada.
        if corto > 40 and SequenceMatcher(None, n, pv).ratio() >= 0.9:
            return True
    return False


# Que opciones se le ofrecieron en el mensaje anterior. Sirve para distinguir
# "el bot se trabo repitiendo lo mismo" de "el bot repite la frase pero le esta
# mostrando otra cosa", que es progreso legitimo.
CLAVE_ULTIMAS_OPCIONES = "ultimas_opciones"


def _firma_opciones(publicadas: dict | None) -> str:
    if not publicadas:
        return ""
    return "|".join(str(o) for o in (publicadas.get("opciones") or []))


def debe_derivar_por_loop(respuesta: str, anteriores: list[str],
                          opciones: dict | None, estado_previo: dict | None) -> bool:
    """Si el bot esta realmente trabado y conviene pasarle la charla a alguien.

    Repetir el texto no alcanza como sintoma. Si ademas esta ofreciendo opciones
    distintas de las del mensaje anterior, la conversacion avanzo aunque la
    frase se parezca: es lo que pasa al buscar una obra social, donde primero se
    muestran las frecuentes y despues las que matchean las letras que escribio
    el paciente.
    """
    if not es_repeticion(respuesta, anteriores):
        return False
    firma = _firma_opciones(opciones)
    if firma and firma != (estado_previo or {}).get(CLAVE_ULTIMAS_OPCIONES):
        return False
    return True


# Ya se intento un rescate por codigo en esta conversacion. La segunda vez
# que se traba, se deriva.
CLAVE_RESCATE_HECHO = "loop_rescatado"


def _mensaje_de_rescate(estado: dict, dichos: list[str]) -> tuple[str, dict] | None:
    """La pregunta determinística de lo que falta, con botones.

    Antes de derivar al telefono, un intento por codigo: si al estado le falta
    la cobertura o el motivo, se pregunta eso directamente. El modelo se trabo
    redactando; el codigo sabe exactamente que falta.
    """
    from bot.tools.appointment_tools import pregunta_por_lo_que_falta
    return pregunta_por_lo_que_falta(estado, dichos)


def _rescate_por_horarios(estado: dict, dichos: list[str]) -> tuple[str, dict | None] | None:
    """Con motivo y cobertura, consulta la agenda y arma la oferta.

    Caso real 23/09: el paciente dijo «qué días tenés / puede ser un lunes» con
    Extracción + Swiss Medical ya registrados. El modelo se repitió y el
    anti-loop mandó a llamar. Eso no: hay que mirar la agenda y decir «el lunes
    no atiende, tengo el miércoles a las…».
    """
    motivo = (estado.get("motivo") or "").strip()
    if not motivo or not (estado.get("obra_social") or "").strip():
        return None

    from bot.tools.appointment_tools import (
        set_estado_conversacion, set_dichos_por_el_paciente, set_ultimo_mensaje,
        consultar_disponibilidad, reiniciar_disponibilidad,
        disponibilidad_consultada, tomar_opciones_ofrecidas,
    )

    set_estado_conversacion(dict(estado))
    set_dichos_por_el_paciente(list(dichos or []))
    set_ultimo_mensaje((dichos or [""])[-1] if dichos else "")
    reiniciar_disponibilidad()

    try:
        bruto = consultar_disponibilidad(motivo_confirmado_por_paciente=motivo)
    except Exception as e:
        logger.error("🔁 No se pudo rescatar con disponibilidad: %s", e, exc_info=True)
        return None

    consultado = disponibilidad_consultada()
    if consultado:
        ultimo = consultado[-1]
        slots = ultimo.get("slots") or []
        if slots:
            quien = ultimo.get("profesional") or ""
            con_quien = (
                f" con {quien}"
                if quien and "cualquier" not in quien.lower()
                else ""
            )
            horarios = (
                slots[0] if len(slots) == 1
                else ", ".join(slots[:-1]) + f" o {slots[-1]}"
            )
            aclaracion = ""
            motivo_salto = (ultimo.get("motivo") or "").strip()
            if motivo_salto:
                aclaracion = motivo_salto.rstrip(".") + ". "
            texto = (
                f"{aclaracion}Tengo turno{con_quien} el {ultimo.get('fecha_texto')} "
                f"a las {horarios}. ¿Cuál te sirve?"
            )
            return texto, tomar_opciones_ofrecidas()

    # Sin slots: el backend a veces deja un mensaje usable para el paciente.
    # Las instrucciones al modelo (🚫 / PROHIBIDO / ❌) no se mandan tal cual.
    if bruto and not any(m in bruto for m in ("🚫", "PROHIBIDO", "❌", "`")):
        return bruto.strip(), None
    return None


def resolver_loop(respuesta: str, anteriores: list[str], opciones: dict | None,
                  estado_previo: dict | None, dichos: list[str] | None = None,
                  ) -> tuple[str | None, str | None, dict | None]:
    """Que hacer si el bot esta repitiendose.

    Devuelve (accion, texto, opciones):
      (None, None, None)          no es loop
      ("rescate", texto, botones) primera vez: pregunta lo que falta O consulta
                                  horarios si el estado ya alcanza
      ("derivar", None, None)     segunda vez: al telefono
    """
    if not debe_derivar_por_loop(respuesta, anteriores, opciones, estado_previo):
        return None, None, None
    estado = estado_previo or {}
    if not estado.get(CLAVE_RESCATE_HECHO):
        rescate = _mensaje_de_rescate(estado, dichos or [])
        if rescate:
            return "rescate", rescate[0], rescate[1]
        horarios = _rescate_por_horarios(estado, dichos or [])
        if horarios:
            return "rescate", horarios[0], horarios[1]
    return "derivar", None, None


SALIDA_DE_LOOP = None  # se arma al enviar, con el teléfono actual


def _mensaje_llamar(motivo_corto: str = "") -> str:
    from bot.tools.appointment_tools import texto_paso_secretaria
    if motivo_corto:
        return texto_paso_secretaria("Perdón, me parece que no nos estamos entendiendo 🙏")
    return texto_paso_secretaria()


def _mensaje_pide_humano() -> str:
    from bot.tools.appointment_tools import texto_paso_secretaria
    return texto_paso_secretaria("¡Dale! 😊")


def _respuesta_a_saludo() -> str:
    from backend.services.appointment_service import get_clinic_now
    from bot.ai_agent import saludo_segun_hora
    saludo = saludo_segun_hora(get_clinic_now().hour)[0]
    return (f"¡{saludo.capitalize()}! 😊 Soy el asistente de Silprodent. Te puedo ayudar a "
            "*sacar, confirmar, cambiar o cancelar un turno*, y con dudas de obras sociales, "
            "horarios y dirección. ¿Qué necesitás?")


def _respuesta_ofrece(texto: str, opciones: list) -> list:
    """Las opciones que la respuesta realmente esta ofreciendo.

    La tool publica los horarios que encontro, pero el modelo puede haberlos
    consultado y despues decir otra cosa (pedir un dato, aclarar algo). Mandar
    una lista que no se corresponde con el texto seria peor que no mandarla,
    asi que solo se ofrecen las opciones que aparecen mencionadas.
    """
    if not opciones:
        return []
    return [o for o in opciones if str(o) in texto]


async def _responder(remote_jid: str, texto: str, publicadas: dict | None):
    """Manda la respuesta como lista tocable si corresponde, o como texto."""
    if not publicadas:
        await send_whatsapp_message(remote_jid, texto)
        return

    opciones = publicadas.get("opciones") or []
    # Las obras sociales se ofrecen siempre: la gracia es que el paciente no
    # tenga que escribirlas. Los horarios, solo si el texto los menciona.
    ofrecidas = opciones if publicadas.get("siempre") else _respuesta_ofrece(texto, opciones)

    # Eleccion binaria (obra social / particular): botones, que se tocan sin
    # abrir ningun menu.
    # send_whatsapp_* ya cae a texto por su cuenta si el interactivo falla, y
    # devuelve False solo cuando no se pudo entregar NADA. Reenviar aca el
    # texto ante un False producia dos mensajes identicos.
    if publicadas.get("tipo") == "botones" and 2 <= len(ofrecidas) <= 3:
        return await send_whatsapp_buttons(remote_jid, texto, ofrecidas)

    # Con una sola opcion una lista es mas incomoda que el texto.
    if len(ofrecidas) >= 2:
        descripciones = None
        if publicadas.get("descripciones") and ofrecidas == opciones:
            descripciones = publicadas["descripciones"]
        return await send_whatsapp_list(
            remote_jid, texto, ofrecidas,
            boton=publicadas.get("boton") or "Elegir horario",
            titulo=publicadas.get("titulo") or "Horarios disponibles",
            descripciones=descripciones,
        )
    return await send_whatsapp_message(remote_jid, texto)


# ── Agrupamiento de ráfagas ─────────────────────────────────────────────────
# La gente escribe por partes: "Hola Mimi" / "Cómo estás?" / "Para cuándo tenés
# turno?". Cada mensaje disparaba una respuesta completa e independiente, así
# que llegaban tres, cruzadas entre sí —la respuesta a "cómo estás" DESPUÉS de
# la del turno— y a veces repitiendo la misma pregunta.
#
# Ahora se espera un silencio corto y se contesta al conjunto. El tope existe
# para que alguien que escribe sin parar reciba respuesta igual.

# 3 segundos resultaron cortos con gente real: "si quiero un turno" y "para
# silverte" llegaron separados y recibieron dos respuestas, una de ellas
# contradiciendo a la otra. Alguien que escribe dos ideas seguidas tarda más que
# eso en tipear la segunda. 8 segundos cubre ese caso sin que la espera se note
# como demora; el tope evita que quien escribe sin parar quede sin respuesta.
#
# Configurables desde el panel: cuánto tarda en escribir la gente es algo que se
# mide en uso, no se adivina desde acá.
SILENCIO_ANTES_DE_RESPONDER = 3.0   # segundos sin escribir (era 8: se sentía lento)
ESPERA_MAXIMA = 25.0                # desde la primera parte del lote

_lotes: dict[str, dict] = {}
# Cada parte nueva y cada intervención humana suben la versión. Una respuesta
# que se generó para una versión vieja ya no corresponde: quedó contestando algo
# que la persona corrigió.
_version_conversacion: dict[str, int] = {}


def version_actual(remote_jid: str) -> int:
    return _version_conversacion.get(remote_jid, 0)


def nueva_version(remote_jid: str) -> int:
    v = version_actual(remote_jid) + 1
    _version_conversacion[remote_jid] = v
    return v


# Cuando se aviso por ultima vez que no se puede leer un archivo. Un mensaje
# repetido cuatro veces es peor que no contestar.
VENTANA_DE_AVISO = 60.0   # segundos
_ultimo_aviso: dict[str, float] = {}


def _corresponde_avisar(remote_jid: str) -> bool:
    ahora = time.monotonic()
    if ahora - _ultimo_aviso.get(remote_jid, -VENTANA_DE_AVISO) < VENTANA_DE_AVISO:
        return False
    _ultimo_aviso[remote_jid] = ahora
    return True


async def encolar_texto(remote_jid: str, text: str):
    """Suma una parte al lote y reinicia la espera."""
    nueva_version(remote_jid)
    lote = _lotes.get(remote_jid)
    if lote is None:
        lote = _lotes[remote_jid] = {"partes": [], "desde": time.monotonic(), "tarea": None}
    lote["partes"].append(text)

    if lote["tarea"] and not lote["tarea"].done():
        lote["tarea"].cancel()
    lote["tarea"] = asyncio.create_task(_responder_al_lote(remote_jid))


def _segundos_de_silencio() -> float:
    try:
        return float(get_config("SEGUNDOS_ANTES_DE_RESPONDER", "") or SILENCIO_ANTES_DE_RESPONDER)
    except (TypeError, ValueError):
        return SILENCIO_ANTES_DE_RESPONDER


async def _responder_al_lote(remote_jid: str):
    lote = _lotes.get(remote_jid)
    if lote is None:
        return
    transcurrido = time.monotonic() - lote["desde"]
    espera = max(0.0, min(_segundos_de_silencio(), ESPERA_MAXIMA - transcurrido))
    try:
        await asyncio.sleep(espera)
    except asyncio.CancelledError:
        return  # llegó otra parte: la responde el lote nuevo

    lote = _lotes.pop(remote_jid, None)
    if not lote or not lote["partes"]:
        return
    partes = lote["partes"]
    if len(partes) > 1:
        logger.info("🧵 %s mensajes de %s agrupados en uno",
                    len(partes), ofuscar_telefono(remote_jid))
    await handle_text_message(remote_jid, "\n".join(partes), partes=partes)


async def handle_text_message(remote_jid: str, text: str, partes: list[str] | None = None):
    # Acquire lock for this user
    if remote_jid not in user_locks:
        user_locks[remote_jid] = asyncio.Lock()
    
    async with user_locks[remote_jid]:
        db = SessionLocal()
        inicio_turno = datetime.utcnow()
        try:
            session = get_or_create_session(db, remote_jid)
            if atencion_humana_activa(db, session):
                for parte in (partes or [text]):
                    save_message(db, session.id, MessageRole.user, parte)
                logger.info("Chat en atención humana: mensaje guardado, sin respuesta automática.")
                return

            # Con barra o sin barra: cualquiera escribe "/reset" por
            # costumbre de Telegram, y antes eso se procesaba como un mensaje
            # normal y no reseteaba nada.
            # "reset" también vale como primera línea de un lote: en la prueba
            # del 24/11 llegó pegado a los mensajes siguientes ("reset\nHola,
            # ya tenía turno") y no se reseteaba nada.
            # Cada parte puede traer varias líneas ("reset\ntengo dolor..." en un
            # solo mensaje, prueba real 25/11): se mira línea por línea.
            lineas = [l for parte in (partes or [text]) for l in parte.split("\n") if l.strip()]
            if lineas and lineas[0].strip().lower().lstrip("/") == "reset":
                # Limpia TODO lo que arrastra la conversación, no solo los
                # mensajes: si quedara el estado (obra social, motivo) el bot
                # seguiría "recordando" datos y no sería un arranque de cero;
                # y si quedara la pausa, no volvería a responder.
                db.query(ChatMessage).filter(ChatMessage.session_id == session.id).delete()
                session.context_data = None
                session.paused_until = None
                db.commit()
                resto = lineas[1:]
                if not resto:
                    await send_whatsapp_message(
                        remote_jid,
                        "✅ Listo, empezamos de cero: borré el historial, los datos que "
                        "habías dado y reactivé el bot.",
                    )
                    return
                partes, text = resto, "\n".join(resto)

            history = load_history(db, session.id)

            # Sin mensajes en la ventana es otra conversación: los datos de la
            # anterior (motivo, día, para quién, un turno a medio sacar) no se
            # arrastran. Antes el historial vencía a las 6 h y el estado nunca,
            # así que el paciente volvía a la semana y el bot seguía el pedido viejo.
            if not history and session.context_data:
                session.context_data = None

            # El historial guarda cada parte tal como la escribió la persona;
            # al modelo se le pasa el conjunto. Si se guardara solo el texto
            # unido, la conversación quedaría registrada distinto de como pasó.
            for parte in (partes or [text]):
                save_message(db, session.id, MessageRole.user, parte)

            version = version_actual(remote_jid)
            
            if get_config("BOT_IS_ACTIVE", "true") == "false":
                logger.info(f"⏸️ Bot pausado (global). Mensaje de {remote_jid} guardado, sin responder.")
                return

            # Alguien de la clínica está atendiendo esta conversación a mano.
            if session.paused_until and session.paused_until > datetime.utcnow():
                logger.info(
                    f"⏸️ Conversación atendida por una persona hasta {session.paused_until}. "
                    f"Mensaje de {remote_jid} guardado, sin responder."
                )
                return

            # El paciente pide hablar con alguien: el bot se corre e indica llamar.
            # No hay bandeja ni promesa de que alguien escriba de vuelta.
            if _pide_humano(text):
                from backend.models.derivacion import MotivoDerivacion
                respuesta = registrar_paso_a_secretaria(
                    db, remote_jid, [m["content"] for m in history if m["role"] == "user"] + (partes or [text]),
                    _mensaje_pide_humano(), desde=inicio_turno,
                    motivo=MotivoDerivacion.pedido_de_persona)
                session.paused_until = datetime.utcnow() + timedelta(minutes=_minutos_de_pausa())
                db.commit()
                logger.info(f"🙋 {remote_jid} pidió hablar con una persona.")
                save_message(db, session.id, MessageRole.assistant, respuesta)
                await send_whatsapp_message(remote_jid, respuesta)
                return

            # Aviso de demora / "vamos en camino": no abrir una admisión nueva.
            if es_aviso_de_demora(text):
                logger.info(f"🚶 {remote_jid} avisó demora/llegada: acuse corto.")
                response, opciones, estado_nuevo = RESPUESTA_DEMORA, None, _cargar_estado(session)
                save_message(db, session.id, MessageRole.assistant, response)
                await send_whatsapp_message(remote_jid, response)
                return

            # Un cierre no reabre nada ni llama a la IA. Pero "ok" o "dale"
            # también son la respuesta a una pregunta del bot: ahí NO es un
            # cierre. Antes se llamaba igual al modelo (que podía agendar) y
            # después se tapaba la respuesta con "¡De nada!": la confirmación
            # del turno se perdía.
            estado_previo = _cargar_estado(session)
            ultima_del_bot = next(
                (m["content"] for m in reversed(history) if m["role"] == "assistant"), "")
            from bot.flujo_turno import CLAVE as _CLAVE_TURNO
            if history and es_solo_un_cierre(text) and (
                "graci" in text.lower()
                or (_CLAVE_TURNO not in estado_previo and "?" not in ultima_del_bot)
            ):
                response = "¡De nada! Cualquier cosa, escribime. 😊"
                save_message(db, session.id, MessageRole.assistant, response)
                await send_whatsapp_message(remote_jid, response)
                return

            # Solo un saludo y ningún pedido abierto: se contesta por código.
            # Chat real 30/11: "Buen dia" llegó a la IA y lo buscó como obra
            # social ("No trabajamos con una obra social que empiece así").
            from bot.flujo_turno import CLAVE_PREVIO as _CLAVE_PREVIO, es_solo_saludo
            if es_solo_saludo(text) and _CLAVE_TURNO not in estado_previo \
                    and _CLAVE_PREVIO not in estado_previo:
                response = _respuesta_a_saludo()
                save_message(db, session.id, MessageRole.assistant, response)
                await send_whatsapp_message(remote_jid, response)
                return

            logger.info(f"🧠 Consultando a la IA para {remote_jid}...")
            # Identidad de la conversación: número real de WhatsApp del remitente.
            # Sirve para que el backend verifique que el DNI pertenece a quien escribe.
            requester_phone = normalize_to_e164(remote_jid)
            # chat is sync, run in executor to not block event loop
            if gestion_humana_reciente(db, session.id):
                estado_previo = {**estado_previo, "gestion_humana": True}
            loop = asyncio.get_event_loop()
            response, opciones, estado_nuevo = await loop.run_in_executor(
                None, chat, text, history, requester_phone, estado_previo
            )
            estado_previo.pop("gestion_humana", None)
            logger.info(f"🤖 IA respondió ({len(response)} caracteres)")

            # 1) Si la charla ya venía empezada, no se vuelve a presentar.
            if history:
                response = quitar_presentacion(response)

            # 2) Si está por repetir lo mismo que ya dijo, se corta y deriva.
            #
            # Salvo que esté ofreciendo opciones DISTINTAS: ahí el texto se
            # parece pero la conversación sí avanzó. Es el caso de las obras
            # sociales, donde el bot primero muestra las frecuentes y después
            # las filtradas por las letras que pasó el paciente: dos mensajes
            # casi iguales con listas diferentes. Sin esta excepción, escribir
            # "sw" para buscar Swiss Medical hacía que el bot se disculpara y
            # se derivara solo a una persona.
            #
            # Y antes de derivar, un rescate por código: si al estado le falta
            # la cobertura o el motivo, se pregunta eso con botones. Si ya
            # están, se consulta la agenda y se ofrecen horarios. Recién si se
            # vuelve a trabar, teléfono.
            ultimas = [m["content"] for m in history if m["role"] == "assistant"][-RESPUESTAS_A_MIRAR:]
            dichos = [m["content"] for m in history if m["role"] == "user"] + [text]
            estado_nuevo = dict(estado_nuevo or {})
            # En un hilo: el rescate puede consultar la agenda, y esa
            # herramienta le pega por HTTP a este mismo servidor. Llamada desde
            # el event loop lo bloqueaba: el servidor no podia atenderse a si
            # mismo, el pedido vencia a los 30 s y el paciente recibia
            # "Error consultando disponibilidad: timed out" mientras todos los
            # demas pacientes y el panel quedaban congelados.
            # Con el guion de turnos activo no se aplica: el guion sabe en que
            # paso esta y tiene su propio limite de intentos. El rescate
            # cambiaba la respuesta por detras y lo dejaba desincronizado
            # (simulacion 16/11: "Tengo obra social" terminaba buscado como OS).
            # Respuesta del guion (también "ya tenía turno" o un trámite): el
            # rescate viejo la pisaba cuando repetía a propósito "llamá al
            # consultorio" (prueba 24/11).
            del_guion = bool(estado_nuevo.pop("_guion", False))
            if del_guion or _CLAVE_TURNO in estado_nuevo or _CLAVE_TURNO in (estado_previo or {}):
                accion, rescate, botones = None, None, None
            else:
                accion, rescate, botones = await asyncio.to_thread(
                    resolver_loop, response, ultimas, opciones, estado_previo, dichos,
                )
            estado_nuevo.pop("gestion_humana", None)
            # El guion dejó la gestión a la secretaria: el bot se vuelve a callar.
            pausar_despues_de_enviar = bool(estado_nuevo.pop("pausar", False))
            if accion == "rescate":
                logger.warning(f"🔁 Respuesta repetida para {remote_jid}: rescate por código.")
                response, opciones = rescate, botones
                estado_nuevo[CLAVE_RESCATE_HECHO] = True
            elif accion == "derivar":
                logger.warning(f"🔁 Respuesta repetida para {remote_jid}: se indica llamar.")
                # La pausa se aplica DESPUÉS de mandar el mensaje. Si se setea
                # acá, el chequeo de abajo (¿tomó el chat un humano?) ve la
                # pausa propia y no envía nada: el paciente queda sin respuesta
                # (caso 23/09, Claudio).
                response, opciones = _mensaje_llamar("loop"), None
                pausar_despues_de_enviar = True

            # Si en esta vuelta se agendó, canceló o movió un turno, la
            # respuesta sale sí o sí (ver el chequeo de versión más abajo).
            accion_hecha = estado_nuevo.pop("accion_hecha", False)
            estado_nuevo[CLAVE_ULTIMAS_OPCIONES] = _firma_opciones(opciones)
            _guardar_estado(db, session, estado_nuevo)

            # La pausa se chequeo al entrar, pero la llamada al modelo tarda
            # segundos: en ese rato la secretaria puede haber tomado el chat.
            # Con un solo chequeo al principio, su intervencion no evitaba que
            # despues saliera la respuesta del bot encima. Se vuelve a mirar
            # aca, contra la base, antes de guardar y enviar.
            db.refresh(session)
            if bot_silenciado(remote_jid) or (
                session.paused_until and session.paused_until > datetime.utcnow()
            ):
                logger.info(
                    "⏸️ La conversación %s pasó a atención humana mientras se "
                    "generaba la respuesta: no se envía.", remote_jid,
                )
                return

            # Llegó otro mensaje mientras se generaba: esta respuesta contesta
            # algo que la persona ya corrigió ("11" / "perdón, 12"). La descarta
            # el lote nuevo, que sí tiene el mensaje completo.
            # Salvo que ya se haya hecho algo en la agenda: esa confirmación no
            # se puede perder, el turno existe.
            if version_actual(remote_jid) != version and not accion_hecha:
                logger.info(
                    "↩️ %s escribió de nuevo mientras se generaba la respuesta: "
                    "se descarta la vieja.", ofuscar_telefono(remote_jid),
                )
                return

            if es_paso_a_secretaria(response):
                dichos_ahora = [m["content"] for m in history if m["role"] == "user"][-3:] + (partes or [text])
                response = registrar_paso_a_secretaria(db, remote_jid, dichos_ahora, response,
                                                       desde=inicio_turno)
                if response == TEXTO_YA_PASADO:
                    opciones = None

            save_message(db, session.id, MessageRole.assistant, response)
            await _responder(remote_jid, response, opciones)

            if pausar_despues_de_enviar:
                session.paused_until = datetime.utcnow() + timedelta(minutes=_minutos_de_pausa())
                db.commit()
                logger.info(
                    "⏸️ Conversación %s pausada tras indicar llamar (anti-loop).",
                    ofuscar_telefono(remote_jid),
                )
        except Exception as e:
            logger.error(f"Error handling WA text: {e}", exc_info=True)
            # El aviso de error tambien es una respuesta del bot: si algo fallo
            # ANTES de llegar al chequeo de pausa, este mensaje se colaba igual
            # con el bot apagado.
            if not bot_silenciado(remote_jid):
                from bot.tools.appointment_tools import texto_paso_secretaria
                aviso = texto_paso_secretaria("Perdón, tuve un problema para procesar tu mensaje 🙏")
                try:
                    aviso = registrar_paso_a_secretaria(db, remote_jid, partes or [text], aviso)
                except Exception:
                    pass
                await send_whatsapp_message(remote_jid, aviso)
        finally:
            db.close()

async def handle_audio_message(remote_jid: str, url: str):
    # Con el bot pausado el audio no se descarga, no va a OpenAI ni se guarda.
    if (get_config("BOT_IS_ACTIVE", "true") or "true").strip().lower() == "false":
        logger.info("⏸️ Bot pausado (global): audio de %s sin procesar.",
                    ofuscar_telefono(remote_jid))
        return

    text = await transcribe_audio_url(url)
    if text:
        # Tambien por el agrupador: un audio seguido de un texto que lo
        # corrige tienen que contestarse juntos.
        await encolar_texto(remote_jid, f"[Audio Transcrito]: {text}")
    elif not bot_silenciado(remote_jid):
        # El aviso de "no pude procesar tu audio" tambien es una respuesta del
        # bot: si esta pausado, tampoco corresponde mandarlo.
        await send_whatsapp_message(
            remote_jid, "No pude procesar tu audio. ¿Podrías escribir o intentar de nuevo?"
        )
