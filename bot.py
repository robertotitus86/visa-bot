from fastapi import FastAPI, Request, HTTPException, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from typing import List
import pdfplumber
import io
from fastapi.responses import PlainTextResponse
import anthropic
import json
import os
import asyncio
import httpx
import hmac
import hashlib
import time
import re
from system_prompt import SYSTEM_PROMPT
from crm_lookup import buscar_caso_por_telefono, construir_contexto_crm
from analisis_cliente import analizar_sesion_completa
from sheets_integration import guardar_en_sheets, log_chat_message, cargar_chat_log, cargar_todos_recientes
from paypal_integration import crear_orden, verificar_webhook_signature
from onboarding_flow import (
    activar_onboarding_post_pago, activar_followup_lead, activar_followup_caliente,
    cancelar_followups_lead, notificacion_venta_admin,
    mensaje_confirmacion_expediente,
)
from followup_manager import marcar_formulario_completado
from recordatorios import enviar_recordatorios, enviar_email_simple
from lead_qualifier import (
    viene_de_anuncio, es_nuevo_lead, iniciar_calificacion
)
from ds160_flow import (
    esta_en_sesion_ds160, procesar_mensaje_ds160, obtener_reporte,
    cancelar_sesion, iniciar_sesion_ds160, obtener_datos_sesion,
)
from schengen_flow import (
    esta_en_sesion_schengen, procesar_mensaje_schengen, obtener_reporte_schengen,
    cancelar_sesion_schengen, iniciar_sesion_schengen, obtener_datos_sesion_schengen,
)
from uk_flow import (
    esta_en_sesion_uk, procesar_mensaje_uk, obtener_reporte_uk,
    cancelar_sesion_uk, iniciar_sesion_uk, obtener_datos_sesion_uk,
)

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://www.asesoriadevisadosglobal.com", "https://robertotitus86.github.io", "http://localhost", "http://127.0.0.1"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Admin-Pin"],
)

ANTHROPIC_KEY       = os.getenv("ANTHROPIC_API_KEY")
VERIFY_TOKEN        = os.getenv("VERIFY_TOKEN", "visaglobal2026")
FOLLOWUP_SECRET     = os.getenv("FOLLOWUP_SECRET", "")       # REQUERIDO en Render — vacío = todos los endpoints admin bloqueados
ADMIN_PIN           = os.getenv("ADMIN_PIN", "")             # mismo PIN del CRM; vacío = /extract-pdfs bloqueado
META_APP_SECRET     = os.getenv("META_APP_SECRET", "")       # firma webhook Meta; si vacío, sin verificación
ADMIN_PANEL_SECRET  = os.getenv("ADMIN_PANEL_SECRET", "")    # REQUERIDO en Render — vacío = panel /admin bloqueado
WA_TOKEN            = os.getenv("WA_TOKEN", "")
RENDER_URL          = os.getenv("RENDER_URL", "https://visa-global-bot.onrender.com")
ADMIN_PHONE         = os.getenv("PHONE_NUMBER", "593994442512")
PHONE_NUMBER_ID     = os.getenv("PHONE_NUMBER_ID", "1132483959957091")
PERSONAL_PHONE      = "593987846751"  # número personal Roberto — alertas de leads
TG_TOKEN            = os.getenv("TELEGRAM_TOKEN", "")
TG_API              = f"https://api.telegram.org/bot{TG_TOKEN}"
SITE_URL            = "https://www.asesoriadevisadosglobal.com"
GAS_URL             = "https://script.google.com/macros/s/AKfycbxAxCDZ5laDTvU-dfxvdAmyE0JmWfGrDbMDNIf3S_OVK1o-rEM9Gbvz0qkTsXj-vC4k/exec"
GEMINI_KEY          = os.getenv("GEMINI_API_KEY", "")
GEMINI_URL          = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={GEMINI_KEY}"
META_API_VERSION    = "v19.0"

client = anthropic.Anthropic(api_key=ANTHROPIC_KEY)

# ── VALIDACIÓN DE CLAVES AL STARTUP ──────────────────────────────────
if not ANTHROPIC_KEY:
    raise ValueError("❌ ERROR CRÍTICA: ANTHROPIC_API_KEY no está configurada en Render")
if not WA_TOKEN:
    raise ValueError("❌ ERROR CRÍTICA: WA_TOKEN no está configurada en Render")
if not GEMINI_KEY:
    print("⚠️ ADVERTENCIA: GEMINI_API_KEY no está configurada — recordatorios sin Gemini")
if not FOLLOWUP_SECRET:
    print("⚠️ ADVERTENCIA: FOLLOWUP_SECRET no configurado — endpoints admin bloqueados")
if not ADMIN_PANEL_SECRET:
    print("⚠️ ADVERTENCIA: ADMIN_PANEL_SECRET no configurado — panel /admin bloqueado")
if not META_APP_SECRET:
    print("⚠️ ADVERTENCIA: META_APP_SECRET no configurado — webhook Meta sin verificación")

print("✅ Bot iniciando — claves de entorno validadas")

# Estado en memoria
_tg_debug        = {"last_update": None, "last_send_result": None}  # diagnóstico
conversations    = {}   # phone → historial de mensajes
_chat_log        = {}   # phone → {nombre, mensajes:[{rol,texto,hora}], ultima_hora}
pending_payments = {}   # order_id → {phone, phone_number_id, nombre, tipo_visa, paquete, precio}
lead_tracking    = {}   # phone → {nombre, phone_number_id, followup_activado}
clientes_activos = set()  # phones que ya pagaron
_notified_phones = set()  # phones ya notificados a Roberto (primer contacto)
_cierre_intentos: dict = {}  # phone → nº de veces que el bot intentó cerrar sin éxito
_last_payment: dict = {}  # phone → {paquete, tipo_visa, nombre, precio} del último intento
_msg_buffer: dict = {}   # phone → {"texts": list[str], "phone_number_id": str}
_msg_timers: dict = {}   # phone → asyncio.Task (debounce 3s)

async def _log_chat_async(phone: str, user_msg: str, bot_reply: str) -> None:
    """Guarda un intercambio en Google Sheets sin bloquear el event loop."""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, log_chat_message, phone, user_msg, bot_reply)


# Rate limiting — protege la API key de Anthropic
_rate_limit: dict  = {}  # phone → {"count": int, "window_start": float}
RATE_LIMIT_MAX     = 20   # mensajes máximos por hora por teléfono
RATE_LIMIT_WINDOW  = 3600 # ventana: 1 hora

SENALES_FRUSTRACION = [
    "no entiendo", "no me queda claro", "no comprendo",
    "ya te pregunté", "ya te dije", "otra vez lo mismo",
    "no me ayudas", "no sirves", "inútil", "estoy harto",
    "hablar con alguien", "hablar con una persona", "atención humana",
    "quiero hablar con", "puedo hablar con", "necesito hablar",
]

SENALES_CALIENTE = [
    "precio", "cuánto", "cuanto", "costo", "vale", "cobran",
    "paquete", "esencial", "profesional", "vip",
    "quiero", "me interesa", "interesado", "interesada",
    "cómo empiezo", "como empiezo", "cuándo empezamos", "cuando empezamos",
    "reservar", "contratar", "pagar", "me anoto",
    "urgente", "necesito pronto", "viaje es en",
]

DS160_TRIGGERS = [
    "ds160", "ds-160", "ds 160", "formulario usa",
    "datos para visa usa", "formulario visa americana",
    "quiero llenar el ds", "datos para estados unidos",
]
SCHENGEN_TRIGGERS = [
    "schengen", "visa europa", "visa española", "visa spain",
    "visa españa", "formulario europa", "datos para europa",
    "datos schengen", "formulario schengen", "visa france",
    "visa francia", "visa italia", "visa alemania", "visa holanda",
    "datos para la visa", "llenar formulario", "recopilar datos",
    "formulario de visa", "empezar formulario", "quiero llenar",
    "ayuda con el formulario",
]
UK_TRIGGERS = [
    "reino unido", "uk", "united kingdom", "visa uk",
    "visa inglaterra", "visa london", "visa londres",
    "visa british", "formulario uk", "datos reino unido",
    "datos para reino unido", "standard visitor",
]


# ── IA RESPONSE ────────────────────────────────────────────────────────────────

# Cache de contexto CRM para no consultar Sheets en cada mensaje
_crm_cache: dict = {}  # phone -> {"contexto": str, "ref": str}

TRACKING_TRIGGERS = ["mi caso", "mi numero", "seguimiento", "estado de mi visa",
                     "como va mi caso", "como va mi visa", "vg-", "crm-", "ink-"]

async def get_ai_response(phone: str, user_message: str) -> tuple[str, dict | None]:
    """
    Devuelve (texto_respuesta, cierre_info | None).
    Busca el caso del cliente en el CRM antes de responder.
    """
    if phone not in conversations:
        conversations[phone] = []
        # Restaurar historial desde Google Sheets (máx 4s para no bloquear)
        try:
            loop = asyncio.get_event_loop()
            historial = await asyncio.wait_for(
                loop.run_in_executor(None, cargar_chat_log, phone, 20),
                timeout=4.0,
            )
            for par in historial:
                conversations[phone].append({"role": "user",      "content": par["user"]})
                conversations[phone].append({"role": "assistant", "content": par["bot"]})
            if historial:
                from datetime import datetime as _dt2
                _h2    = _dt2.now().strftime("%H:%M")
                _nom2  = _crm_cache.get(phone, {}).get("nombre", "") or phone
                _msgs2 = []
                for par in historial:
                    _msgs2.append({"rol": "cliente", "texto": par["user"], "hora": "—"})
                    _msgs2.append({"rol": "bot",     "texto": par["bot"],  "hora": "—"})
                _chat_log[phone] = {
                    "nombre": _nom2,
                    "mensajes": _msgs2[-50:],
                    "ultima_hora": _h2,
                }
        except Exception:
            pass  # continúa sin historial si Sheets no responde

    # ── Lookup CRM ──────────────────────────────────────────────
    contexto_crm = ""
    msg_lower = user_message.lower()

    # Buscar por telefono si no tenemos cache o si pregunta por su caso
    es_consulta_seguimiento = any(t in msg_lower for t in TRACKING_TRIGGERS)
    tiene_cache = phone in _crm_cache

    if not tiene_cache or es_consulta_seguimiento:
        resultado = await buscar_caso_por_telefono(phone)
        if resultado:
            contexto_crm = construir_contexto_crm(resultado)
            _crm_cache[phone] = {
                "contexto": contexto_crm,
                "ref": resultado["caso"].get("Ref ID", ""),
                "nombre": resultado["caso"].get("Nombre Principal", "")
            }
            # (notificación de primer contacto se gestiona en _process_wa_ia)
    elif tiene_cache and _crm_cache[phone]["contexto"]:
        contexto_crm = _crm_cache[phone]["contexto"]

    # ── System prompt dinamico ───────────────────────────────────
    system = SYSTEM_PROMPT
    if contexto_crm:
        system = contexto_crm + "\n\n" + SYSTEM_PROMPT

    # ── Llamada a Claude ─────────────────────────────────────────
    conversations[phone].append({"role": "user", "content": user_message})
    history = conversations[phone][-30:]

    try:
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=700,
            system=system,
            messages=history,
        )
        bot_reply = response.content[0].text
    except Exception as e:
        print(f"[ANTHROPIC] ❌ Error API Claude: {e}")
        # Alerta inmediata a Roberto
        send_whatsapp_message(
            PERSONAL_PHONE,
            f"🚨 ALERTA CRÍTICA — API Anthropic falló\n"
            f"Error: {str(e)[:200]}\n"
            f"Lead afectado: {phone}\n\n"
            f"El bot respondió con mensaje de respaldo.\n"
            f"Interviene si es un lead caliente.",
            PHONE_NUMBER_ID,
        )
        # Mensaje de respaldo al cliente (no pierde la conversación)
        conversations[phone].pop()  # sacar el mensaje que no pudo procesarse
        raise RuntimeError(f"anthropic_error: {e}")

    conversations[phone].append({"role": "assistant", "content": bot_reply})

    # ── PDFs GRATUITOS PARA TODOS LOS CLIENTES ────────────────────
    msg_l = user_message.lower()
    SITE = "https://www.asesoriadevisadosglobal.com"

    if any(p in msg_l for p in ["checklist","check list","lista de documentos","que documentos","que necesito","que llevar","lista de cosas","27 punto","documentos para la entrevista"]):
        send_whatsapp_document(
            phone,
            f"{SITE}/checklist-entrevista.pdf",
            "Checklist_Entrevista_Consular.pdf",
            "Tu checklist gratuito de 27 puntos para la entrevista consular. Revisa que tienes todo antes de presentarte.",
            phone_number_id
        )
    elif any(p in msg_l for p in ["guia","guía","proceso visa","como es el proceso","pasos para la visa","cómo funciona","como funciona"]):
        send_whatsapp_document(
            phone,
            f"{SITE}/guia-proceso-visa-usa.pdf",
            "Guia_Proceso_Visa_USA.pdf",
            "Guía completa del proceso de visa USA para ecuatorianos. Gratis de Asesoría Visa Global.",
            phone_number_id
        )

    # Registrar en log del admin
    from datetime import datetime as _dt
    _hora = _dt.now().strftime("%H:%M")
    _nombre = _crm_cache.get(phone, {}).get("nombre", "") or phone
    if phone not in _chat_log:
        _chat_log[phone] = {"nombre": _nombre, "mensajes": [], "ultima_hora": _hora}
    _chat_log[phone]["nombre"] = _nombre
    _chat_log[phone]["ultima_hora"] = _hora
    _chat_log[phone]["mensajes"].append({"rol": "cliente", "texto": user_message, "hora": _hora})
    _chat_log[phone]["mensajes"].append({"rol": "bot", "texto": bot_reply, "hora": _hora})
    # Mantener solo últimos 50 mensajes por chat
    _chat_log[phone]["mensajes"] = _chat_log[phone]["mensajes"][-50:]

    # Persistir en Google Sheets (fire-and-forget — no bloquea)
    asyncio.create_task(_log_chat_async(phone, user_message, bot_reply))

    # Detectar cierre de venta
    cierre_info = None
    if "[CERRAR:" in bot_reply:
        try:
            tag_start = bot_reply.index("[CERRAR:") + 8
            tag_end   = bot_reply.index("]", tag_start)
            parts        = bot_reply[tag_start:tag_end].split(":")
            paquete      = parts[0].strip()
            tipo_visa    = parts[1].strip() if len(parts) > 1 else "Visa"
            nombre       = parts[2].strip() if len(parts) > 2 else "Cliente"
            precio_total = int(parts[3].strip()) if len(parts) > 3 and parts[3].strip().isdigit() else None
            cierre_info  = {"paquete": paquete, "tipo_visa": tipo_visa, "nombre": nombre, "precio_total": precio_total}
            tag_full_start = bot_reply.index("[CERRAR:")
            bot_reply = bot_reply[:tag_full_start].strip()
        except Exception:
            pass

    # Detectar solicitud de pago de diagnóstico
    if "[DIAGNOSTICO]" in bot_reply:
        if not cierre_info:
            cierre_info = {"paquete": "DIAGNOSTICO"}
        bot_reply = bot_reply.replace("[DIAGNOSTICO]", "").strip()

    return bot_reply, cierre_info


async def get_gemini_response(session_id: str, user_message: str) -> str:
    """Respuesta de IA usando Gemini (gratis). Usado por el bot de Telegram."""
    if session_id not in conversations:
        conversations[session_id] = []

    conversations[session_id].append({"role": "user", "content": user_message})
    history = conversations[session_id][-20:]

    # Convertir historial al formato de Gemini
    contents = []
    for msg in history:
        role = "model" if msg["role"] == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": msg["content"]}]})

    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": contents,
        "generationConfig": {"maxOutputTokens": 700, "temperature": 0.75},
    }

    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(GEMINI_URL, json=payload)
        r.raise_for_status()
        reply = r.json()["candidates"][0]["content"]["parts"][0]["text"]

    conversations[session_id].append({"role": "assistant", "content": reply})
    return reply


# ── WHATSAPP ───────────────────────────────────────────────────────────────────

def mark_whatsapp_read(message_id: str, phone_number_id: str):
    if not WA_TOKEN or not phone_number_id or not message_id:
        return
    import requests as req
    url = f"https://graph.facebook.com/{META_API_VERSION}/{phone_number_id}/messages"
    headers = {"Authorization": f"Bearer {WA_TOKEN}", "Content-Type": "application/json"}
    payload = {"messaging_product": "whatsapp", "status": "read", "message_id": message_id}
    try:
        req.post(url, headers=headers, json=payload, timeout=5)
    except Exception:
        pass


def send_whatsapp_document(to: str, doc_url: str, filename: str, caption: str, phone_number_id: str = ""):
    """Envía un documento PDF por WhatsApp."""
    if not WA_TOKEN or not phone_number_id:
        return
    import requests as req
    url = f"https://graph.facebook.com/{META_API_VERSION}/{phone_number_id}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "document",
        "document": {
            "link": doc_url,
            "filename": filename,
            "caption": caption[:1024]
        }
    }
    try:
        r = req.post(url, headers={"Authorization": f"Bearer {WA_TOKEN}", "Content-Type": "application/json"},
                     json=payload, timeout=10)
        if r.status_code != 200:
            print(f"[WA-DOC] Error {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"[WA-DOC] Excepcion: {e}")


_PALABRAS_PROHIBIDAS = [
    (r'\bresend[aáo]r?(lo|la|le|se|me|te|les|los|las)?\b', 'reenviar'),
    (r'\bresend(i[eé]ndolo|ando|ado)\b', 'reenviando'),
    (r'\bresend\b', 'reenvío'),
    (r'\bincludes?\b', 'incluye'),
    (r'\bincluded\b', 'incluido'),
    (r'\bsend(ar|ando|ado)\b', 'enviar'),
    (r'\bpackage\b', 'paquete'),
]

def limpiar_palabras(texto: str) -> str:
    for patron, reemplazo in _PALABRAS_PROHIBIDAS:
        texto = re.sub(patron, reemplazo, texto, flags=re.IGNORECASE)
    return texto


def send_whatsapp_message(to: str, message: str, phone_number_id: str = "") -> bool:
    """Envía mensaje WhatsApp. Retorna True si exitoso, False si falla."""
    if not WA_TOKEN or not phone_number_id:
        print(f"[WA] Sin WA_TOKEN o phone_number_id — mensaje no enviado a {to}")
        return False
    import requests as req
    url = f"https://graph.facebook.com/{META_API_VERSION}/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {WA_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": message[:4096]},
    }
    try:
        r = req.post(url, headers=headers, json=payload, timeout=10)
        if r.status_code != 200:
            print(f"[WA] Error {r.status_code}: {r.text[:200]}")
            return False
        return True
    except Exception as e:
        print(f"[WA] Excepción enviando mensaje: {e}")
        return False


# ── RESUMEN DIARIO DE CONVERSACIONES (8 PM hora Ecuador) ──────────────────────

def _resumen_temperatura(pares: list) -> tuple[str, str]:
    """pares: lista de {"user":..., "bot":...}. Devuelve (icono, etiqueta)."""
    n = len(pares)
    texto_cliente = " ".join(p.get("user", "").lower() for p in pares)
    texto_bot     = " ".join(p.get("bot", "") for p in pares)
    if "[CERRAR:" in texto_bot:
        return ("✅", "VENTA")
    if any(s in texto_cliente for s in SENALES_CALIENTE):
        return ("🔴", "CALIENTE")
    if n >= 3:
        return ("🟡", "TIBIA")
    return ("⚪", "FRÍA")


def _enviar_resumen_email(texto: str):
    """Envía el resumen diario por email como respaldo."""
    html = f"<pre style='font-family:sans-serif;white-space:pre-wrap;font-size:14px'>{texto}</pre>"
    ok = enviar_email_simple("📊 Resumen del día — Asesoría Visa Global", html)
    if ok:
        print("[Resumen] Email enviado correctamente")
    else:
        print("[Resumen] ⚠️  Falló el email de respaldo")


def _resumen_practica_simuladores() -> list:
    """Consulta el Apps Script por aperturas/practica del simulador en las ultimas 24h.
    Best-effort — si falla, no rompe el resumen diario."""
    try:
        from crm_lookup import SHEETS_WEBHOOK
        r = httpx.get(SHEETS_WEBHOOK, params={"action": "resumenPractica", "horas": 24, "secret": FOLLOWUP_SECRET},
                      timeout=8, follow_redirects=True)
        data = r.json()
        if data.get("status") != "ok":
            return ["🧑‍🎓 *Práctica del simulador:* ⚠️ no pude consultar el registro (revisar despliegue del Apps Script)."]
        clientes = data.get("clientes", {})
        lineas = ["🧑‍🎓 *Práctica del simulador (24h):*"]
        vistos = set()
        for nombre, c in clientes.items():
            if c["aperturas"] == 0 and c["respuestas"] == 0 and not c.get("emails"):
                continue
            vistos.add(nombre.lower())
            estado = ("abrió pero no practicó" if c["aperturas"] else "solo abrió el correo") if c["respuestas"] == 0 else f"{c['respuestas']} respuestas ({c['bien']} bien, {c['mejorar']} mejorar, {c['riesgo']} riesgo)"
            lineas.append(f"• {nombre}: {estado}")
        # Seguimiento: clientes activos (con cita futura) que NO abrieron el simulador
        from recordatorios import FAMILIAS
        from datetime import date as _d
        for f in FAMILIAS:
            if not f["cita"] or f["cita"] < _d.today():
                continue
            for d in f["destinatarios"]:
                clave = d["nombre"].lower().replace("í", "i")
                if not any(clave in v.replace("í", "i") for v in vistos):
                    lineas.append(f"• ❗ {d['nombre']}: NO abrió el simulador (cita {f['cita'].strftime('%d/%m')}) — escribirle")
        return lineas
    except Exception as e:
        print(f"[Resumen] Práctica simulador no disponible: {e}")
        return []


def generar_resumen_diario():
    """Envía a Roberto (PERSONAL_PHONE) un resumen de las conversaciones de las últimas 24h.
    Canal primario: WhatsApp. Canal de respaldo: email vía Resend (siempre se envía).
    """
    if not FOLLOWUP_SECRET or not WA_TOKEN:
        print("[Resumen] Credenciales incompletas — omitiendo resumen")
        return
    try:
        recientes = cargar_todos_recientes(24)
    except Exception as e:
        print(f"[Resumen] Error cargando conversaciones: {e}")
        _enviar_resumen_email(f"⚠️ Error cargando conversaciones: {e}")
        return

    if not recientes:
        texto = "📊 *Resumen del día — Asesoría Visa Global*\n\nNo hubo conversaciones en las últimas 24h."
        wa_ok = send_whatsapp_message(PERSONAL_PHONE, texto, PHONE_NUMBER_ID)
        if not wa_ok:
            print("[Resumen] ⚠️  WhatsApp falló (ventana 24h cerrada) — enviando por email")
        _enviar_resumen_email(texto)
        return

    ventas, calientes, tibias, frias = [], [], [], []
    for phone, pares in recientes.items():
        if not pares:
            continue
        icono, etiqueta = _resumen_temperatura(pares)
        ultimo = pares[-1].get("user", "")[:80]
        item = (phone, len(pares), ultimo)
        if etiqueta == "VENTA":      ventas.append(item)
        elif etiqueta == "CALIENTE": calientes.append(item)
        elif etiqueta == "TIBIA":    tibias.append(item)
        else:                        frias.append(item)

    lineas = ["📊 *Resumen del día — Asesoría Visa Global*\n"]

    if ventas:
        lineas.append(f"✅ *{len(ventas)} venta(s) cerrada(s):*")
        for ph, n, _ in ventas:
            lineas.append(f"• {ph} — {n} mensajes")
        lineas.append("")

    if calientes:
        lineas.append(f"🔴 *{len(calientes)} lead(s) CALIENTE(S) — recupéralos hoy:*")
        for ph, n, ultimo in calientes:
            lineas.append(f"• {ph} ({n} msj) — \"{ultimo}\"")
            lineas.append(f"  👉 wa.me/{ph}")
        lineas.append("")
    else:
        lineas.append("🔴 Calientes: 0\n")

    if tibias:
        lineas.append(f"🟡 *{len(tibias)} conversación(es) tibia(s):*")
        for ph, n, ultimo in tibias:
            lineas.append(f"• {ph} ({n} msj) — \"{ultimo}\"")
        lineas.append("")

    lineas.append(f"⚪ Frías (1-2 mensajes): {len(frias)}")

    practica_lineas = _resumen_practica_simuladores()
    if practica_lineas:
        lineas.append("")
        lineas.extend(practica_lineas)

    lineas.append(f"\n📋 Panel completo: {RENDER_URL}/admin?clave={ADMIN_PANEL_SECRET}")

    mensaje = "\n".join(lineas)
    wa_ok = send_whatsapp_message(PERSONAL_PHONE, mensaje, PHONE_NUMBER_ID)
    if not wa_ok:
        print("[Resumen] ⚠️  WhatsApp falló (ventana 24h cerrada) — enviando por email")
    _enviar_resumen_email(mensaje)
    print("[Resumen] Procesado — WA:", "✅" if wa_ok else "❌", "| Email: siempre")


# ── COMPLETAR FORMULARIO (post-pago) ──────────────────────────────────────────

async def completar_formulario(from_number: str, phone_number_id: str,
                               personas: list, datos: list, tipo_visa: str,
                               bloques_reporte: list):
    """Se activa cuando el cliente completa el formulario de datos."""
    # Cancelar recordatorios de formulario (ya lo completó)
    marcar_formulario_completado(from_number)

    # 1. Reporte al admin
    for bloque in bloques_reporte:
        send_whatsapp_message(ADMIN_PHONE, bloque, phone_number_id)

    # 2. Análisis IA
    try:
        analisis_list = analizar_sesion_completa(personas, datos, tipo_visa)
        for analisis in analisis_list:
            send_whatsapp_message(ADMIN_PHONE, analisis, phone_number_id)
    except Exception as e:
        print(f"Error análisis IA: {e}")
        analisis_list = []

    # 3. Guardar en Google Sheets
    try:
        guardar_en_sheets(personas, datos, tipo_visa, from_number, analisis_list)
    except Exception as e:
        print(f"Error Sheets: {e}")

    # 4. Confirmar al cliente
    nombre = personas[0] if personas else "Cliente"
    send_whatsapp_message(from_number, mensaje_confirmacion_expediente(nombre), phone_number_id)


# ── GENERAR LINK PAYPHONE ─────────────────────────────────────────────────────

async def generar_link_payphone(ref: str, amount: int = 37, paquete: str = "DIAGNOSTICO", nombre: str = "Cliente") -> str | None:
    """Llama GAS servidor a servidor, obtiene URL PayPhone, la envuelve en pagar.html."""
    import urllib.parse
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
            r = await c.get(
                f"{GAS_URL}?action=payphone_prepare"
                f"&ref={urllib.parse.quote(ref)}&amount={amount}"
                f"&paquete={paquete}&nombre={urllib.parse.quote(nombre)}"
            )
            data = r.json()
            print(f"[PayPhone] GAS response: {data}")
            payphone_url = data.get("url")
            if payphone_url:
                return f"{SITE_URL}/pagar.html?url={urllib.parse.quote(payphone_url, safe='')}"
            print(f"[PayPhone] Sin URL — error GAS: {data.get('error', 'respuesta sin url ni error')}")
    except Exception as e:
        print(f"[PayPhone] Error: {e}")
    return None


PRECIOS_PAQUETES = {
    "BASICO": 100, "ESENCIAL": 147, "PROFESIONAL": 197, "VIP": 265,
    "DIAGNOSTICO": 37, "MEXICO": 59, "RENOVACION": 59, "REVISION": 37,
    "URGENTE_BASICO": 140, "URGENTE_ESENCIAL": 187, "URGENTE_PROFESIONAL": 237, "URGENTE_VIP": 305,
}

# ── CERRAR VENTA CON PAYPHONE ──────────────────────────────────────────────────

async def cerrar_venta(from_number: str, phone_number_id: str,
                       paquete: str, tipo_visa: str, nombre: str,
                       precio_total: int = None):
    """Genera link de pago PayPhone y lo envía al cliente."""
    paquete_upper = paquete.upper()
    precio = precio_total if precio_total else PRECIOS_PAQUETES.get(paquete_upper, 250)
    ref = f"{paquete_upper}-{from_number[-6:]}-{int(time.time() * 1000)}"
    _last_payment[from_number] = {"paquete": paquete_upper, "tipo_visa": tipo_visa, "nombre": nombre, "precio": precio}

    try:
        url_pago = await generar_link_payphone(ref, precio, paquete_upper, nombre)

        if url_pago:
            pending_payments[ref] = {
                "phone": from_number,
                "phone_number_id": phone_number_id,
                "nombre": nombre,
                "tipo_visa": tipo_visa,
                "paquete": paquete_upper,
                "precio": precio,
            }
            send_whatsapp_message(
                from_number,
                f"Perfecto {nombre.split()[0]} 🎯 Aquí tienes el link para confirmar tu lugar:\n\n"
                f"{url_pago}\n\n"
                f"Paquete {paquete.capitalize()}: ${precio} USD — puedes pagar con tarjeta de crédito o débito.\n\n"
                f"En cuanto se confirme el pago arrancamos con tu caso.",
                phone_number_id,
            )
        else:
            raise Exception("Sin URL de pago — ver logs [PayPhone]")

    except Exception as e:
        print(f"[PayPhone] Error cerrar_venta: {e}")
        send_whatsapp_message(
            from_number,
            f"Para confirmar tu lugar en el Paquete {paquete.capitalize()} (${precio} USD), "
            f"puedes transferir a:\n\nBanco Pichincha — Cuenta Ahorros\nTitular: Roberto Acosta\n"
            f"Número: 2200449871\n\nEnvía el comprobante aquí mismo y arrancamos.",
            phone_number_id,
        )


# ── MESSAGE BUFFER (debounce para ser más humano) ──────────────────────────────

async def _flush_buffer(from_number: str):
    """Espera 3s; si no llega otro mensaje, procesa todos los acumulados juntos."""
    try:
        await asyncio.sleep(3)
    except asyncio.CancelledError:
        return
    buf = _msg_buffer.pop(from_number, None)
    _msg_timers.pop(from_number, None)
    if not buf:
        return
    combined = "\n".join(buf["texts"])
    await _process_wa_ia(from_number, buf["phone_number_id"], combined)


def _check_rate_limit(phone: str) -> bool:
    """True = dentro del límite. False = excedió, bloquear."""
    now = time.time()
    entry = _rate_limit.get(phone)
    if not entry or now - entry["window_start"] > RATE_LIMIT_WINDOW:
        _rate_limit[phone] = {"count": 1, "window_start": now}
        return True
    entry["count"] += 1
    return entry["count"] <= RATE_LIMIT_MAX


async def _process_wa_ia(from_number: str, phone_number_id: str, text: str):
    """Procesa un mensaje (o mensajes combinados) con IA y envía respuesta WA."""
    text_lower = text.lower()

    # Notificar a Roberto en el primer mensaje de cada lead
    if from_number not in _notified_phones and from_number not in (ADMIN_PHONE, PERSONAL_PHONE):
        _notified_phones.add(from_number)
        es_caliente_flag = any(s in text_lower for s in SENALES_CALIENTE)
        emoji = "🔥 LEAD CALIENTE" if es_caliente_flag else "💬 Nuevo lead"
        aviso = (
            f"{emoji} en el bot\n"
            f"📞 {from_number}\n"
            f"✉️ \"{text[:200]}\"\n\n"
            f"Ver conversación:\n{RENDER_URL}/admin?clave={ADMIN_PANEL_SECRET}"
        )
        send_whatsapp_message(PERSONAL_PHONE, aviso, phone_number_id)

    # Activar follow-up en primer contacto
    if from_number not in clientes_activos and from_number not in lead_tracking:
        lead_tracking[from_number] = {"phone_number_id": phone_number_id, "followup_activado": False}

    # Detectar solicitud de reenvío de link de pago sin pasar por IA
    REENVIO_TRIGGERS = [
        "reenvía", "reenviar", "manda el link", "el link de pago", "link de tarjeta",
        "link de pago", "no me llegó el link", "no llego el link", "otra vez el link",
        "vuelve a mandar", "mándame el link", "mandame el link", "link otra vez",
        "reenvíame", "reenviame", "el link de nuevo", "link de nuevo",
    ]
    if any(t in text_lower for t in REENVIO_TRIGGERS) and from_number in _last_payment:
        lp = _last_payment[from_number]
        await cerrar_venta(from_number, phone_number_id, lp["paquete"], lp["tipo_visa"], lp["nombre"], lp["precio"])
        return

    try:
        reply, cierre_info = await get_ai_response(from_number, text)
    except RuntimeError as e:
        if "anthropic_error" in str(e):
            send_whatsapp_message(
                from_number,
                "Disculpa, tuve un problema técnico momentáneo. Escríbeme en un minuto y te atiendo 🙏",
                phone_number_id,
            )
            return
        raise
    if reply and reply.strip():
        send_whatsapp_message(from_number, limpiar_palabras(reply), phone_number_id)

    # Reenviar conversación al número personal de Roberto
    if from_number not in (ADMIN_PHONE, PERSONAL_PHONE):
        nombre_lead = _crm_cache.get(from_number, {}).get("nombre", "") or from_number
        hilo = (
            f"👤 *{nombre_lead}*\n"
            f"✉️ {text[:300]}\n\n"
            f"🤖 {reply[:400]}"
        )
        send_whatsapp_message(PERSONAL_PHONE, hilo, phone_number_id)

    # ── Alerta 1: lead caliente sin cerrar ───────────────────────────────
    if cierre_info and from_number not in clientes_activos:
        _cierre_intentos[from_number] = _cierre_intentos.get(from_number, 0) + 1
        if _cierre_intentos[from_number] == 2:
            ultimos = conversations.get(from_number, [])[-6:]
            resumen = "\n".join(
                f"{'👤' if m['role'] == 'user' else '🤖'} {m['content'][:120]}"
                for m in ultimos
            )
            send_whatsapp_message(
                PERSONAL_PHONE,
                f"🔥 RESCATA ESTE LEAD — bot lleva 2 cierres sin éxito\n"
                f"📞 wa.me/{from_number}\n\n"
                f"{resumen[:700]}\n\n"
                f"Ver chat: {RENDER_URL}/admin?clave={ADMIN_PANEL_SECRET}",
                phone_number_id,
            )
            # Ofrecer al cliente una llamada directa con Roberto
            nombre_lead = _crm_cache.get(from_number, {}).get("nombre", "").split()[0] or "hola"
            send_whatsapp_message(
                from_number,
                f"Oye {nombre_lead}, quiero asegurarme de que no te quedes con ninguna duda. "
                f"Roberto, nuestro asesor senior, te va a escribir en los próximos minutos "
                f"para repasar tu caso contigo directamente. "
                f"Si prefieres escribirle ya, aquí tienes su contacto: wa.me/593987846751",
                phone_number_id,
            )

    # ── Alerta 2: cliente frustrado ───────────────────────────────────────
    es_frustrado = (
        any(s in text_lower for s in SENALES_FRUSTRACION)
        or len(text) > 420
    )
    if es_frustrado and from_number not in clientes_activos:
        nombre_lead = _crm_cache.get(from_number, {}).get("nombre", "") or from_number
        send_whatsapp_message(
            PERSONAL_PHONE,
            f"⚠️ Cliente frustrado — intervén antes de que se vaya\n"
            f"📞 wa.me/{from_number} ({nombre_lead})\n"
            f"✉️ \"{text[:250]}\"\n\n"
            f"Ver chat: {RENDER_URL}/admin?clave={ADMIN_PANEL_SECRET}",
            phone_number_id,
        )

    lead = lead_tracking.get(from_number, {})
    es_caliente = any(s in text_lower for s in SENALES_CALIENTE) or bool(cierre_info)

    if from_number not in clientes_activos:
        if es_caliente and not lead.get("caliente_activado"):
            activar_followup_caliente(from_number, lead.get("nombre", ""), phone_number_id)
            lead_tracking[from_number].update({"followup_activado": True, "caliente_activado": True})
        elif not lead.get("followup_activado"):
            activar_followup_lead(from_number, lead.get("nombre", ""), phone_number_id)
            lead_tracking[from_number]["followup_activado"] = True

    if cierre_info:
        if cierre_info.get("paquete") == "DIAGNOSTICO":
            pay_url = await generar_link_payphone(from_number)
            if pay_url:
                msg_diag = (
                    "El Diagnóstico evalúa tu perfil con los criterios reales del consulado. "
                    "Resultado en 5 minutos — $37 precio de lanzamiento.\n\n"
                    f"Paga aquí directamente:\n{pay_url}\n\n"
                    "Y si decides seguir con nosotros, esos $37 se descuentan del plan que elijas."
                )
            else:
                msg_diag = (
                    "El Diagnóstico evalúa tu perfil con los criterios reales del consulado. "
                    f"Resultado en 5 minutos — $37 precio de lanzamiento.\n\n{SITE_URL}/diagnostico.html\n\n"
                    "Y si decides seguir con nosotros, esos $37 se descuentan del plan que elijas."
                )
            send_whatsapp_message(from_number, msg_diag, phone_number_id)
        else:
            await cerrar_venta(
                from_number, phone_number_id,
                cierre_info["paquete"], cierre_info["tipo_visa"], cierre_info["nombre"],
                cierre_info.get("precio_total"),
            )


# ── HELPERS ───────────────────────────────────────────────────────────────────

def is_ds160_trigger(text: str) -> bool:
    return any(t in text.lower() for t in DS160_TRIGGERS)

def is_schengen_trigger(text: str) -> bool:
    return any(t in text.lower() for t in SCHENGEN_TRIGGERS)

def is_uk_trigger(text: str) -> bool:
    return any(t in text.lower() for t in UK_TRIGGERS)


# ── KEEP ALIVE ────────────────────────────────────────────────────────────────

async def keep_alive():
    await asyncio.sleep(30)
    while True:
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                await c.get(f"{RENDER_URL}/ping")
        except Exception:
            pass
        await asyncio.sleep(240)  # cada 4 minutos — Render duerme a los 15 min


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(keep_alive())

    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger
    import pytz

    scheduler = AsyncIOScheduler(timezone=pytz.timezone("America/Guayaquil"))
    scheduler.add_job(enviar_recordatorios, CronTrigger(hour=9, minute=0))
    scheduler.add_job(generar_resumen_diario, CronTrigger(hour=21, minute=0))
    scheduler.start()
    print("[✅ SCHEDULER ACTIVO] — Recordatorios 9:00 AM · Resumen de conversaciones 9:00 PM (Ecuador)")


# ── ENDPOINTS ─────────────────────────────────────────────────────────────────

@app.get("/ping")
async def ping():
    return {"status": "ok"}


@app.get("/send-recordatorios")
async def send_recordatorios_manual(request: Request):
    """Disparo manual de recordatorios. Requiere X-Admin-Secret."""
    _require_admin(request)
    import threading
    threading.Thread(target=enviar_recordatorios, daemon=True).start()
    return {"status": "enviando"}


@app.get("/send-resumen")
async def send_resumen_manual(request: Request):
    """Disparo manual del resumen diario de conversaciones. Requiere X-Admin-Secret."""
    _require_admin(request)
    import threading
    threading.Thread(target=generar_resumen_diario, daemon=True).start()
    return {"status": "enviando", "destino": PERSONAL_PHONE}


@app.get("/webhook")
async def verify_webhook(request: Request):
    mode      = request.query_params.get("hub.mode")
    token     = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        return PlainTextResponse(challenge)
    raise HTTPException(status_code=403, detail="Token inválido")


@app.post("/webhook")
async def receive_message(request: Request):
    body = await request.body()

    # Verificar firma HMAC de Meta si META_APP_SECRET está configurado
    if META_APP_SECRET:
        sig = request.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(META_APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise HTTPException(status_code=403, detail="Firma inválida")

    data = json.loads(body)

    # Meta WhatsApp Business API — ignorar lo que no sean mensajes
    if data.get("object") != "whatsapp_business_account":
        return {"status": "ok"}

    try:
        for entry in data.get("entry", []):
            for change in entry.get("changes", []):
                if change.get("field") != "messages":
                    continue

                value           = change.get("value", {})
                phone_number_id = value.get("metadata", {}).get("phone_number_id", "")

                for msg in value.get("messages", []):
                    msg_type    = msg.get("type", "")
                    from_number = msg.get("from", "")
                    message_id  = msg.get("id", "")
                    mark_whatsapp_read(message_id, phone_number_id)

                    if msg_type == "text":
                        text = msg.get("text", {}).get("body", "").strip()
                    elif msg_type == "interactive":
                        interactive = msg.get("interactive", {})
                        itype = interactive.get("type", "")
                        if itype == "button_reply":
                            text = interactive.get("button_reply", {}).get("title", "").strip()
                        elif itype == "list_reply":
                            text = interactive.get("list_reply", {}).get("title", "").strip()
                        else:
                            continue
                    else:
                        continue

                    if not text or not from_number:
                        continue

                    # Rate limiting — protege Anthropic API
                    if from_number not in (ADMIN_PHONE, PERSONAL_PHONE) and not _check_rate_limit(from_number):
                        print(f"[RATE] {from_number} excedió {RATE_LIMIT_MAX} mensajes/hora — descartado")
                        send_whatsapp_message(
                            from_number,
                            "Has enviado muchos mensajes en poco tiempo. Espera unos minutos e intenta de nuevo.",
                            phone_number_id,
                        )
                        continue

                    text_lower = text.lower()

                    # Modo admin: número personal de Roberto — no procesar como cliente
                    if from_number == PERSONAL_PHONE:
                        # Si escribes "STATUS", recibe resumen de alertas
                        if text_lower == "status":
                            leads_activos = len([p for p in lead_tracking if p not in clientes_activos])
                            clientes = len(clientes_activos)
                            send_whatsapp_message(
                                PERSONAL_PHONE,
                                f"✅ Alerta activa — te llegan notificaciones por 24h\n\n"
                                f"📊 Estado actual:\n"
                                f"• Leads activos: {leads_activos}\n"
                                f"• Clientes con pago: {clientes}\n"
                                f"• Conversaciones abiertas: {len(conversations)}\n\n"
                                f"Escribe aquí cada día para mantener las alertas activas.",
                                phone_number_id,
                            )
                            continue
                        # Cualquier otro mensaje: procesa normalmente (TEST MODE)
                        # Roberto puede testear el bot como cliente normal

                    # Opt-out obligatorio por política de Meta
                    if text_lower == "stop":
                        send_whatsapp_message(
                            from_number,
                            "Has cancelado los mensajes de Asesoría Visa Global. Si deseas reactivar, escribe HOLA.",
                            phone_number_id,
                        )
                        continue

                    # Solicitud de atención humana
                    if text_lower == "humano":
                        nombre_lead = _crm_cache.get(from_number, {}).get("nombre", "") or from_number
                        send_whatsapp_message(
                            from_number,
                            "Perfecto, te paso con Roberto ahora mismo 👇\n\n"
                            "https://wa.me/593987846751\n\n"
                            "Escríbele ahí y dile que ya hablamos — él te atiende directamente.",
                            phone_number_id,
                        )
                        send_whatsapp_message(
                            PERSONAL_PHONE,
                            f"🙋 Cliente pide hablar contigo\n"
                            f"📞 {from_number}\n"
                            f"👤 {nombre_lead}\n\n"
                            f"Le di tu link. Espera tu mensaje.",
                            phone_number_id,
                        )
                        continue

                    # Aviso de privacidad en primer contacto (exigido por Meta)
                    es_primer_mensaje = from_number not in conversations
                    if es_primer_mensaje:
                        send_whatsapp_message(
                            from_number,
                            "Hola, bienvenido a Asesoría Visa Global. "
                            "Soy el asesor virtual — tu información se usa solo para gestionar tu caso. "
                            "Escribe STOP si no deseas recibir más mensajes.\n\n"
                            "Un momento, estoy revisando tu consulta...",
                            phone_number_id,
                        )

                    # ── DETECCIÓN DE LEADS DE ANUNCIO ────────────────────────
                    # Detecta silenciosamente si el mensaje viene de un anuncio.
                    # El bot conversa con normalidad — solo registra el origen.
                    total_msgs = len(conversations.get(from_number, []))
                    if (viene_de_anuncio(text) and es_nuevo_lead(from_number, total_msgs)
                            and from_number not in [ADMIN_PHONE]):
                        iniciar_calificacion(from_number)
                        print(f"[LEAD] Lead de anuncio detectado: {from_number}")

                    # ── Cancelar sesiones activas (inmediato, sin buffer) ──
                    if text_lower in ("cancelar", "cancel", "salir", "exit"):
                        for cancelar_fn, esta_fn, msg_cancelar in [
                            (cancelar_sesion, esta_en_sesion_ds160, "Formulario cancelado. Escribe DS-160 cuando quieras retomarlo."),
                            (cancelar_sesion_schengen, esta_en_sesion_schengen, "Formulario cancelado. Escribe 'Europa' cuando quieras retomarlo."),
                            (cancelar_sesion_uk, esta_en_sesion_uk, "Formulario cancelado. Escribe 'Reino Unido' cuando quieras retomarlo."),
                        ]:
                            if esta_fn(from_number):
                                cancelar_fn(from_number)
                                send_whatsapp_message(from_number, msg_cancelar, phone_number_id)
                                break
                        continue

                    # ── Flujos de formulario activos (inmediato, sin buffer) ──
                    if esta_en_sesion_ds160(from_number):
                        respuestas = procesar_mensaje_ds160(from_number, text)
                        if respuestas is None:
                            bloques = obtener_reporte(from_number) or []
                            personas, datos = obtener_datos_sesion(from_number)
                            await completar_formulario(from_number, phone_number_id, personas, datos, "USA DS-160", bloques)
                        else:
                            for r in respuestas:
                                if r: send_whatsapp_message(from_number, r, phone_number_id)
                        continue

                    if esta_en_sesion_uk(from_number):
                        respuestas = procesar_mensaje_uk(from_number, text)
                        if respuestas is None:
                            bloques = obtener_reporte_uk(from_number) or []
                            personas, datos = obtener_datos_sesion_uk(from_number)
                            await completar_formulario(from_number, phone_number_id, personas, datos, "Reino Unido", bloques)
                        else:
                            for r in respuestas:
                                if r: send_whatsapp_message(from_number, r, phone_number_id)
                        continue

                    if esta_en_sesion_schengen(from_number):
                        respuestas = procesar_mensaje_schengen(from_number, text)
                        if respuestas is None:
                            bloques = obtener_reporte_schengen(from_number) or []
                            personas, datos = obtener_datos_sesion_schengen(from_number)
                            await completar_formulario(from_number, phone_number_id, personas, datos, "Schengen", bloques)
                        else:
                            for r in respuestas:
                                if r: send_whatsapp_message(from_number, r, phone_number_id)
                        continue

                    # ── Triggers de formularios — SOLO si ya pagó ───────────
                    if is_ds160_trigger(text_lower) or is_uk_trigger(text_lower) or is_schengen_trigger(text_lower):
                        if from_number in clientes_activos:
                            if is_ds160_trigger(text_lower):
                                send_whatsapp_message(from_number, iniciar_sesion_ds160(from_number), phone_number_id)
                            elif is_uk_trigger(text_lower):
                                send_whatsapp_message(from_number, iniciar_sesion_uk(from_number), phone_number_id)
                            elif is_schengen_trigger(text_lower):
                                send_whatsapp_message(from_number, iniciar_sesion_schengen(from_number), phone_number_id)
                        else:
                            # No ha pagado — ignorar trigger y dejar que la IA continúe la venta
                            pass
                        continue

                    # ── Conversación IA: buffer 3s para acumular mensajes ────
                    if from_number in _msg_timers and not _msg_timers[from_number].done():
                        _msg_timers[from_number].cancel()
                    if from_number not in _msg_buffer:
                        _msg_buffer[from_number] = {"texts": [], "phone_number_id": phone_number_id}
                    _msg_buffer[from_number]["texts"].append(text)
                    _msg_timers[from_number] = asyncio.create_task(_flush_buffer(from_number))

    except Exception as e:
        print(f"Error webhook: {e}")
    return {"status": "ok"}


@app.post("/paypal-webhook")
async def paypal_webhook(request: Request):
    """Recibe notificaciones de pago confirmado desde PayPal."""
    body    = await request.body()
    headers = dict(request.headers)
    data    = json.loads(body)

    if not verificar_webhook_signature(headers, body):
        raise HTTPException(status_code=400, detail="Firma invalida")

    event_type = data.get("event_type", "")

    if event_type == "PAYMENT.CAPTURE.COMPLETED":
        try:
            resource      = data["resource"]
            order_id      = resource.get("supplementary_data", {}).get("related_ids", {}).get("order_id", "")
            custom_id     = resource.get("custom_id", "")  # teléfono del cliente

            # Buscar la orden por order_id o por custom_id (teléfono)
            pago = None
            for oid, info in list(pending_payments.items()):
                if oid == order_id or info["phone"] == custom_id:
                    pago = info
                    del pending_payments[oid]
                    break

            if pago:
                phone          = pago["phone"]
                phone_id       = pago["phone_number_id"]
                nombre         = pago["nombre"]
                paquete        = pago["paquete"]
                precio         = pago["precio"]
                tipo_visa      = pago["tipo_visa"]

                # Marcar como cliente activo (cancela follow-ups de lead)
                clientes_activos.add(phone)
                cancelar_followups_lead(phone)

                # Notificar a Roberto
                send_whatsapp_message(
                    ADMIN_PHONE,
                    notificacion_venta_admin(nombre, phone, paquete, precio, tipo_visa),
                    phone_id,
                )

                # Activar onboarding automático para el cliente
                mensajes = activar_onboarding_post_pago(
                    phone, nombre, paquete, precio, tipo_visa, phone_id
                )
                for m in mensajes:
                    await asyncio.sleep(1.5)
                    send_whatsapp_message(phone, m, phone_id)

        except Exception as e:
            print(f"Error procesando pago PayPal: {e}")

    return {"status": "ok"}


@app.post("/send-followup")
async def send_followup(request: Request):
    """Llamado por Google Apps Script. Envía follow-ups programados."""
    data           = await request.json()

    if not FOLLOWUP_SECRET or data.get("secret") != FOLLOWUP_SECRET:
        raise HTTPException(status_code=403, detail="No autorizado")

    telefono        = data.get("telefono", "")
    mensaje         = data.get("mensaje", "")
    phone_number_id = data.get("phone_number_id", "")

    if not all([telefono, mensaje, phone_number_id]):
        return {"status": "error", "detail": "Faltan campos"}

    # No enviar si ya es cliente activo y el mensaje es de lead follow-up
    tipo = data.get("tipo", "")
    if telefono in clientes_activos and tipo.startswith("lead_followup"):
        return {"status": "skip", "detail": "Ya es cliente activo"}

    send_whatsapp_message(telefono, mensaje, phone_number_id)
    return {"status": "sent"}


@app.get("/")
async def root():
    return {"status": "Asesoria Visa Global Bot v7.0 — Sistema automatizado completo"}


@app.post("/web-chat")
async def web_chat(request: Request):
    """Endpoint para el widget de chat en la web. Sin dependencia de WhatsApp."""
    client_ip  = request.headers.get("x-forwarded-for", request.client.host or "unknown").split(",")[0].strip()
    if not _check_rate_limit("web-" + client_ip):
        return {"reply": "Has enviado muchos mensajes. Espera unos minutos.", "quick_replies": []}

    data       = await request.json()
    session_id = data.get("session_id", "web-anonymous")
    message    = data.get("message", "")
    if not message.strip():
        return {"reply": "No entendi tu mensaje. Puedes escribirlo de nuevo.", "quick_replies": []}

    reply, _ = await get_ai_response("web-" + session_id, message)

    # Sugerir respuestas rapidas segun contexto
    msg_lower = reply.lower()
    quick = []
    if any(w in msg_lower for w in ["precio", "paquete", "cuesta", "cobran"]):
        quick = ["Ver paquetes", "Quiero el diagnostico", "Hablar con Roberto"]
    elif any(w in msg_lower for w in ["rechazo", "negaron", "rechazado"]):
        quick = ["Si, me rechazaron", "No, es primera vez", "Ver Paquete VIP"]
    elif any(w in msg_lower for w in ["diagnostico", "$37", "37 dolares"]):
        quick = ["Obtener diagnostico $37", "Primero tengo preguntas"]
    elif any(w in msg_lower for w in ["hola", "buenos", "buenas", "bienvenido"]):
        quick = ["Visa USA", "Visa España/Schengen", "Tengo rechazo previo"]
    else:
        quick = ["Cuanto cuesta", "Como funciona", "Hablar con Roberto"]

    return {"reply": reply, "quick_replies": quick}


def _check_admin_secret(data: dict):
    """Verifica FOLLOWUP_SECRET en body. Falla cerrado si no está configurado."""
    if not FOLLOWUP_SECRET or data.get("secret") != FOLLOWUP_SECRET:
        raise HTTPException(status_code=403, detail="No autorizado")


@app.post("/test")
async def test_bot(request: Request):
    data    = await request.json()
    _check_admin_secret(data)
    message = data.get("message", "Hola")
    phone   = data.get("phone", "test_user")
    reply, cierre = await get_ai_response(phone, message)
    return {"reply": reply, "cierre_detectado": cierre}


@app.delete("/reset/{phone}")
async def reset_conversation(phone: str, request: Request):
    data = {}
    try:
        data = await request.json()
    except Exception:
        pass
    _check_admin_secret(data)
    for d in [conversations, pending_payments, lead_tracking]:
        d.pop(phone, None)
    clientes_activos.discard(phone)
    cancelar_sesion(phone)
    return {"status": "reiniciado", "phone": phone}


# ── Endpoint: extracción de texto desde PDFs (DS-160 anteriores) ──
MAX_PDF_BYTES = 10 * 1024 * 1024

@app.post("/extract-pdfs")
async def extract_pdfs(request: Request, files: List[UploadFile] = File(...)):
    """
    Recibe hasta 5 archivos PDF, extrae el texto de cada uno con pdfplumber
    y lo devuelve como JSON. Usado desde admin.html para analizar DS-160 anteriores.
    """
    ip = request.headers.get("x-forwarded-for", request.client.host or "unknown").split(",")[0].strip()
    if not _check_rate_limit("pdf-" + ip):
        raise HTTPException(status_code=429, detail="Demasiadas solicitudes")
    if not ADMIN_PIN:
        raise HTTPException(status_code=503, detail="ADMIN_PIN no configurado en Render")
    if not hmac.compare_digest(request.headers.get("X-Admin-Pin", "").encode(), ADMIN_PIN.encode()):
        raise HTTPException(status_code=403, detail="No autorizado")
    if len(files) > 5:
        raise HTTPException(status_code=400, detail="Maximo 5 archivos por solicitud")

    resultados = []
    for f in files:
        contenido = await f.read(MAX_PDF_BYTES + 1)
        if len(contenido) > MAX_PDF_BYTES:
            raise HTTPException(status_code=413, detail="Cada PDF debe pesar menos de 10 MB")
        texto = ""
        try:
            with pdfplumber.open(io.BytesIO(contenido)) as pdf:
                texto = "\n".join(p.extract_text() or "" for p in pdf.pages).strip()
        except Exception as e:
            texto = f"(error al extraer: {str(e)})"

        resultados.append({
            "nombre": f.filename,
            "caracteres": len(texto),
            "texto": texto[:8000]  # max 8000 chars por PDF para no saturar la IA
        })

    return {
        "ok": True,
        "total_archivos": len(resultados),
        "archivos": resultados
    }


# ══════════════════════════════════════════════════════════════════════════════
# TELEGRAM BOT
# ══════════════════════════════════════════════════════════════════════════════

async def tg_typing(chat_id: int):
    """Muestra indicador 'escribiendo...' en Telegram por ~2s."""
    if not TG_TOKEN:
        return
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            await c.post(f"{TG_API}/sendChatAction", json={"chat_id": chat_id, "action": "typing"})
        await asyncio.sleep(1.5)
    except Exception:
        pass


async def tg_send(chat_id: int, text: str, buttons: list = None, parse_mode: str = None):
    """Envía mensaje de Telegram con botones opcionales."""
    if not TG_TOKEN:
        return
    text = text[:4096]
    payload = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(f"{TG_API}/sendMessage", json=payload)
            _tg_debug["last_send_result"] = {"status": r.status_code, "body": r.text[:500]}
            if r.status_code != 200:
                print(f"[TG] sendMessage error {r.status_code}: {r.text[:300]}")
    except Exception as e:
        _tg_debug["last_send_result"] = {"error": str(e)}
        print(f"[TG] send exception: {e}")


async def tg_notify_admin(text: str):
    """Notifica al admin (Roberto) en Telegram."""
    if not TG_TOKEN or not os.getenv("TELEGRAM_ADMIN_CHAT_ID"):
        return
    admin_id = int(os.getenv("TELEGRAM_ADMIN_CHAT_ID"))
    await tg_send(admin_id, text)


def tg_quick_buttons(quick_replies: list) -> list:
    """Convierte quick_replies en filas de botones Telegram."""
    rows = []
    for i in range(0, len(quick_replies), 2):
        row = [{"text": qr, "callback_data": qr[:64]} for qr in quick_replies[i:i+2]]
        rows.append(row)
    return rows


@app.post("/telegram-webhook")
async def telegram_webhook(request: Request):
    """Webhook principal de Telegram."""
    if not TG_TOKEN:
        return {"ok": True}

    data = await request.json()
    _tg_debug["last_update"] = data  # guardar para diagnóstico

    # ── Callback de botón inline ──────────────────────────────────────────
    if "callback_query" in data:
        cb       = data["callback_query"]
        chat_id  = cb["message"]["chat"]["id"]
        cb_text  = cb.get("data", "")
        cb_id    = cb["id"]
        # Acusar recibo del callback
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                await c.post(f"{TG_API}/answerCallbackQuery", json={"callback_query_id": cb_id})
        except Exception:
            pass
        # Tratar el texto del botón como mensaje con IA
        try:
            await tg_typing(chat_id)
            reply, cierre_cb = await get_ai_response(f"tg-{chat_id}", cb_text)
            btns = None
            if cierre_cb and cierre_cb.get("paquete") == "DIAGNOSTICO":
                pay_url = await generar_link_payphone(str(chat_id))
                url_btn = pay_url or f"{SITE_URL}/diagnostico.html"
                btns = [[{"text": "Hacer mi Diagnóstico — $37", "url": url_btn}]]
            elif any(w in reply.lower() for w in ["diagnostico", "$37"]):
                btns = [[{"text": "Hacer mi Diagnóstico — $37", "url": f"{SITE_URL}/diagnostico.html"}]]
            await tg_send(chat_id, reply, btns)
        except Exception as e:
            print(f"[TG] Error callback IA: {e}")
            await tg_send(chat_id, "Disculpa, escríbeme al WhatsApp +593 99 444 2512.")
        return {"ok": True}

    # ── Mensaje normal ────────────────────────────────────────────────────
    if "message" not in data:
        return {"ok": True}

    msg        = data["message"]
    chat_id    = msg["chat"]["id"]
    text       = msg.get("text", "").strip()
    first_name = msg.get("from", {}).get("first_name", "")

    if not text:
        return {"ok": True}

    # ── Comandos simples — respuesta directa sin menú ────────────────────
    if text == "/start":
        nombre = f", {first_name}" if first_name else ""
        saludo = (
            f"Hola{nombre}. Soy el asesor de Asesoria Visa Global. "
            "Primera consulta completamente gratis.\n\n"
            "Cuentame: a donde quieres viajar y cual es tu situacion?"
        )
        await tg_send(chat_id, saludo)
        return {"ok": True}

    if text in ("/diagnostico", "/diagnostico@VisaGlobalEC_bot"):
        await tg_send(chat_id,
            "El Diagnostico evalua tu perfil con los criterios reales del consulado — "
            "te dice exactamente que tan solido esta tu caso antes de gastar $185 en la cita. "
            "Resultado en 5 minutos, $37 precio de lanzamiento. "
            "Y si decides seguir con nosotros, esos $37 se descuentan del plan que elijas.",
            [[{"text": "Hacer mi Diagnóstico — $37", "url": f"{SITE_URL}/diagnostico.html"}]])
        return {"ok": True}

    if text in ("/precios", "/paquetes"):
        await tg_send(chat_id,
            "Precios de lanzamiento (primeros clientes):\n\n"
            "Diagnostico $37 — evaluacion del perfil en 5 minutos\n"
            "Esencial $147 — revision completa + guia de entrevista\n"
            "Profesional $197 — el mas solicitado, expediente completo + simulacro\n"
            "VIP $265 — para rechazos previos, estrategia completa\n\n"
            "La evaluacion inicial es gratis. Cuentame tu caso.")
        return {"ok": True}

    # ── Cualquier mensaje → IA ────────────────────────────────────────────
    session_id = f"tg-{chat_id}"
    try:
        await tg_typing(chat_id)
        reply, cierre_tg = await get_ai_response(session_id, text)
        btns = None
        if cierre_tg and cierre_tg.get("paquete") == "DIAGNOSTICO":
            pay_url = await generar_link_payphone(str(chat_id))
            url_btn = pay_url or f"{SITE_URL}/diagnostico.html"
            btns = [[{"text": "Hacer mi Diagnóstico — $37", "url": url_btn}]]
        elif any(w in reply.lower() for w in ["diagnostico", "$37", "37 dolares"]):
            btns = [[{"text": "Hacer mi Diagnóstico — $37", "url": f"{SITE_URL}/diagnostico.html"}]]
        await tg_send(chat_id, reply, btns)
    except Exception as e:
        _tg_debug["last_send_result"] = {"ai_error": str(e)}
        print(f"[TG] Error IA: {e}")
        await tg_send(chat_id,
            "Disculpa, tuve un problema tecnico. "
            "Escribeme al WhatsApp +593 99 444 2512 y te atiendo de inmediato.")

    # Notificar al admin si es lead caliente
    msg_lower = text.lower()
    if any(s in msg_lower for s in ["quiero", "me interesa", "pagar", "contratar", "cuándo empezamos"]):
        await tg_notify_admin(
            f"Lead caliente en Telegram\n"
            f"Nombre: {first_name} | Chat ID: {chat_id}\n"
            f"Mensaje: {text[:200]}"
        )

    return {"ok": True}


def _require_admin(request: Request):
    """Verifica X-Admin-Secret header. Falla cerrado: bloquea si FOLLOWUP_SECRET no está configurado."""
    if not FOLLOWUP_SECRET:
        raise HTTPException(status_code=503, detail="FOLLOWUP_SECRET no configurado en Render")
    if request.headers.get("X-Admin-Secret") != FOLLOWUP_SECRET:
        raise HTTPException(status_code=403, detail="No autorizado")


@app.get("/telegram-set-webhook")
async def telegram_set_webhook(request: Request):
    _require_admin(request)
    if not TG_TOKEN:
        return {"error": "TELEGRAM_TOKEN no configurado en Render"}
    webhook_url = f"{RENDER_URL}/telegram-webhook"
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(f"{TG_API}/setWebhook", json={
            "url": webhook_url,
            "allowed_updates": ["message", "callback_query"]
        })
        return r.json()


@app.get("/telegram-info")
async def telegram_info(request: Request):
    _require_admin(request)
    if not TG_TOKEN:
        return {"error": "TELEGRAM_TOKEN no configurado"}
    async with httpx.AsyncClient(timeout=10) as c:
        me = await c.get(f"{TG_API}/getMe")
        wh = await c.get(f"{TG_API}/getWebhookInfo")
        return {"bot": me.json(), "webhook": wh.json()}


@app.get("/telegram-debug")
async def telegram_debug_endpoint(request: Request):
    _require_admin(request)
    return _tg_debug


@app.get("/test-ai")
async def test_ai(request: Request):
    _require_admin(request)
    try:
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=50,
            messages=[{"role": "user", "content": "di hola"}],
        )
        return {"ok": True, "respuesta": resp.content[0].text}
    except Exception as e:
        return {"ok": False, "error": str(e), "tipo": type(e).__name__}


@app.get("/test-gemini")
async def test_gemini(request: Request):
    _require_admin(request)
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(GEMINI_URL, json={
                "contents": [{"role": "user", "parts": [{"text": "di hola en espanol"}]}],
                "generationConfig": {"maxOutputTokens": 50},
            })
            if r.status_code != 200:
                return {"ok": False, "status": r.status_code, "error": r.text[:500]}
            data = r.json()
            reply = data["candidates"][0]["content"]["parts"][0]["text"]
            return {"ok": True, "respuesta": reply}
    except Exception as e:
        return {"ok": False, "error": str(e), "tipo": type(e).__name__}


@app.get("/telegram-test/{chat_id}")
async def telegram_test(chat_id: int, request: Request):
    _require_admin(request)
    if not TG_TOKEN:
        return {"error": "TELEGRAM_TOKEN no configurado"}
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(f"{TG_API}/sendMessage", json={
            "chat_id": chat_id,
            "text": "Test bot Visa Global: si ves esto, el bot funciona correctamente.",
        })
    return {"status": r.status_code, "response": r.json()}


@app.post("/telegram-webhook-echo")
async def telegram_webhook_echo(request: Request):
    _require_admin(request)
    body = await request.body()
    print(f"[TG-ECHO] {body.decode()[:500]}")
    return {"ok": True, "received": body.decode()[:200]}


# ── ADMIN: VER CONVERSACIONES ──────────────────────────────────────────────────
from fastapi.responses import HTMLResponse

@app.get("/admin", response_class=HTMLResponse)
async def admin_panel(request: Request, clave: str = ""):
    """Panel admin para ver conversaciones activas del bot."""
    if not clave or not ADMIN_PANEL_SECRET or clave != ADMIN_PANEL_SECRET:
        return HTMLResponse("""
        <html><body style="font-family:sans-serif;background:#06101E;color:#CBD5E1;display:flex;align-items:center;justify-content:center;height:100vh;margin:0">
        <form method="get" style="text-align:center">
          <h2 style="color:#F5C842">Panel Admin · Asesoría Visa Global</h2>
          <input name="clave" type="password" placeholder="Contraseña" style="padding:12px;border-radius:8px;border:1px solid #333;background:#0d1a30;color:white;font-size:16px;margin:10px">
          <br><button type="submit" style="padding:12px 28px;background:#F5C842;color:#06101E;border:none;border-radius:100px;font-weight:800;cursor:pointer;margin-top:10px">Entrar</button>
        </form></body></html>""", status_code=200)

    # Siempre hacer merge con Sheets para mostrar todas las personas (no solo la sesión activa)
    fuente = "memoria (sesión actual)"
    if FOLLOWUP_SECRET:
        try:
            loop = asyncio.get_event_loop()
            recientes = await asyncio.wait_for(
                loop.run_in_executor(None, cargar_todos_recientes, 48),
                timeout=10.0,
            )
            for ph, pares in recientes.items():
                entry = _chat_log.setdefault(ph, {"nombre": ph, "mensajes": [], "ultima_hora": "—"})
                for par in pares:
                    entry["mensajes"].append({"rol": "cliente", "texto": par["user"], "hora": "—"})
                    entry["mensajes"].append({"rol": "bot", "texto": par["bot"], "hora": "—"})
                entry["mensajes"] = entry["mensajes"][-50:]
            if recientes:
                fuente = "Google Sheets (últimas 48h)"
        except Exception:
            pass

    # Clasificar temperatura
    def _temperatura(msgs: list) -> str:
        texto_cliente = " ".join(m["texto"].lower() for m in msgs if m["rol"] == "cliente")
        texto_bot     = " ".join(m["texto"] for m in msgs if m["rol"] == "bot")
        if "[CERRAR:" in texto_bot or any(s in texto_cliente for s in SENALES_CALIENTE):
            return "CALIENTE"
        if len(msgs) >= 6:
            return "TIBIA"
        return "FRIA"

    # Serializar chats a JSON para el frontend
    import json as _json
    chats_data = {}
    n_caliente = n_tibia = n_fria = 0
    chats_sorted = sorted(_chat_log.items(), key=lambda x: x[1].get("ultima_hora",""), reverse=True)
    for phone, data in chats_sorted:
        msgs  = data.get("mensajes", [])
        temp  = _temperatura(msgs)
        if temp == "CALIENTE": n_caliente += 1
        elif temp == "TIBIA":  n_tibia += 1
        else:                  n_fria += 1
        ultimo_texto = msgs[-1]["texto"][:60] + "…" if msgs else ""
        chats_data[phone] = {
            "nombre":   data.get("nombre") or phone,
            "phone":    phone,
            "ultima":   data.get("ultima_hora", ""),
            "temp":     temp,
            "preview":  ultimo_texto,
            "mensajes": [{"rol": m["rol"], "texto": m["texto"], "hora": m.get("hora","")} for m in msgs],
        }
    chats_json = _json.dumps(chats_data, ensure_ascii=False)
    total = len(chats_data)

    html = f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Admin · Bot Visa Global</title>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{font-family:'Segoe UI',system-ui,sans-serif;background:#06101E;color:#CBD5E1;height:100dvh;display:flex;flex-direction:column;overflow:hidden}}
/* ─ top bar ─ */
.topbar{{display:flex;align-items:center;justify-content:space-between;padding:12px 16px;border-bottom:1px solid rgba(255,255,255,.07);flex-shrink:0;background:#06101E}}
.topbar h1{{font-size:1rem;font-weight:700;color:#F1F5F9}}
.topbar small{{font-size:.68rem;color:rgba(255,255,255,.35)}}
.btn-refresh{{font-size:.72rem;color:rgba(245,200,66,.7);border:1px solid rgba(245,200,66,.2);padding:5px 12px;border-radius:99px;text-decoration:none;white-space:nowrap}}
.badges{{display:flex;gap:6px;padding:8px 16px;border-bottom:1px solid rgba(255,255,255,.06);flex-shrink:0}}
.badge{{font-size:.65rem;font-weight:700;padding:3px 10px;border-radius:99px}}
.b-hot{{background:rgba(239,68,68,.12);border:1px solid rgba(239,68,68,.3);color:#f87171}}
.b-warm{{background:rgba(245,200,66,.1);border:1px solid rgba(245,200,66,.3);color:#F5C842}}
.b-cold{{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.12);color:rgba(255,255,255,.45)}}
/* ─ layout ─ */
.layout{{display:flex;flex:1;overflow:hidden}}
/* ─ sidebar ─ */
.sidebar{{width:280px;flex-shrink:0;border-right:1px solid rgba(255,255,255,.07);overflow-y:auto;background:#06101E}}
@media(max-width:600px){{
  .sidebar{{width:100%;display:block}}
  .chat-panel{{display:none;position:fixed;inset:0;z-index:10;background:#06101E;flex-direction:column}}
  .chat-panel.open{{display:flex}}
}}
.contact{{display:flex;align-items:center;gap:10px;padding:12px 14px;cursor:pointer;border-bottom:1px solid rgba(255,255,255,.05);transition:background .15s}}
.contact:hover,.contact.active{{background:rgba(245,200,66,.07)}}
.avatar{{width:40px;height:40px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:.85rem;flex-shrink:0;background:rgba(245,200,66,.15);color:#F5C842}}
.c-name{{font-size:.85rem;font-weight:600;color:#F1F5F9;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.c-preview{{font-size:.7rem;color:rgba(255,255,255,.35);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}}
.c-meta{{display:flex;align-items:center;gap:5px;margin-left:auto;flex-shrink:0;flex-direction:column;align-items:flex-end}}
.c-time{{font-size:.6rem;color:rgba(255,255,255,.3)}}
.dot{{width:8px;height:8px;border-radius:50%}}
.dot-CALIENTE{{background:#ef4444}}
.dot-TIBIA{{background:#F5C842}}
.dot-FRIA{{background:rgba(255,255,255,.2)}}
/* ─ chat panel ─ */
.chat-panel{{flex:1;display:flex;flex-direction:column;overflow:hidden}}
.chat-header{{display:flex;align-items:center;gap:10px;padding:12px 16px;border-bottom:1px solid rgba(255,255,255,.07);flex-shrink:0}}
.ch-back{{display:none;background:none;border:none;color:#F5C842;font-size:1.2rem;cursor:pointer;padding:0 4px}}
@media(max-width:600px){{.ch-back{{display:block}}}}
.ch-name{{font-weight:700;font-size:.95rem;color:#F1F5F9}}
.ch-phone{{font-size:.7rem;color:rgba(255,255,255,.35)}}
.ch-temp{{font-size:.65rem;font-weight:700;padding:2px 8px;border-radius:99px;margin-left:6px}}
.temp-CALIENTE{{background:rgba(239,68,68,.15);color:#f87171}}
.temp-TIBIA{{background:rgba(245,200,66,.15);color:#F5C842}}
.temp-FRIA{{background:rgba(255,255,255,.07);color:rgba(255,255,255,.4)}}
.wa-btn{{margin-left:auto;font-size:.72rem;background:#25D366;color:#fff;padding:5px 12px;border-radius:99px;text-decoration:none;font-weight:600;white-space:nowrap}}
.messages{{flex:1;overflow-y:auto;padding:16px;display:flex;flex-direction:column;gap:8px}}
.bubble-wrap{{display:flex}}
.bubble-wrap.bot{{justify-content:flex-end}}
.bubble-wrap.cliente{{justify-content:flex-start}}
.bubble{{max-width:78%;padding:9px 13px;border-radius:12px;font-size:.83rem;line-height:1.55;color:#E2E8F0}}
.bubble.bot{{background:rgba(245,200,66,.09);border:1px solid rgba(245,200,66,.18);border-bottom-right-radius:3px}}
.bubble.cliente{{background:rgba(59,130,246,.09);border:1px solid rgba(59,130,246,.18);border-bottom-left-radius:3px}}
.bubble-label{{font-size:.58rem;color:rgba(255,255,255,.3);margin-bottom:3px}}
.empty-state{{flex:1;display:flex;align-items:center;justify-content:center;color:rgba(255,255,255,.2);font-size:.85rem;flex-direction:column;gap:8px}}
.empty-state svg{{opacity:.2}}
</style>
</head>
<body>
<div class="topbar">
  <div><h1>Bot Visa Global <small>· {total} chat(s)</small></h1><small>fuente: {fuente}</small></div>
  <a class="btn-refresh" href="/admin?clave={clave}">↻ Actualizar</a>
</div>
<div class="badges">
  <span class="badge b-hot">🔴 Calientes: {n_caliente}</span>
  <span class="badge b-warm">🟡 Tibias: {n_tibia}</span>
  <span class="badge b-cold">⚪ Frías: {n_fria}</span>
</div>
<div class="layout">
  <!-- SIDEBAR -->
  <div class="sidebar" id="sidebar">
    <div id="contact-list"></div>
  </div>
  <!-- CHAT -->
  <div class="chat-panel" id="chat-panel">
    <div class="chat-header" id="chat-header">
      <button class="ch-back" onclick="closeMobile()">‹</button>
      <div style="flex:1;min-width:0">
        <div class="ch-name" id="ch-name">Selecciona un chat</div>
        <div class="ch-phone" id="ch-phone"></div>
      </div>
      <span class="ch-temp" id="ch-temp" style="display:none"></span>
      <a class="wa-btn" id="ch-wa" href="#" target="_blank" style="display:none">💬 WhatsApp</a>
    </div>
    <div class="messages" id="messages">
      <div class="empty-state">
        <svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
        Selecciona una conversación
      </div>
    </div>
  </div>
</div>

<script>
const CHATS = {chats_json};

function initials(name) {{
  return name.split(' ').slice(0,2).map(w=>w[0]||'').join('').toUpperCase() || '?';
}}

// Render sidebar
const list = document.getElementById('contact-list');
Object.values(CHATS).forEach(c => {{
  const el = document.createElement('div');
  el.className = 'contact';
  el.dataset.phone = c.phone;
  el.innerHTML = `
    <div class="avatar">${{initials(c.nombre)}}</div>
    <div style="min-width:0;flex:1">
      <div class="c-name">${{esc(c.nombre)}}</div>
      <div class="c-preview">${{esc(c.preview)}}</div>
    </div>
    <div class="c-meta">
      <span class="c-time">${{esc(c.ultima)}}</span>
      <span class="dot dot-${{c.temp}}"></span>
    </div>`;
  el.addEventListener('click', () => openChat(c.phone));
  list.appendChild(el);
}});

function esc(s) {{
  return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}}

function openChat(phone) {{
  const c = CHATS[phone];
  if (!c) return;
  // sidebar active state
  document.querySelectorAll('.contact').forEach(el => el.classList.toggle('active', el.dataset.phone === phone));
  // header
  document.getElementById('ch-name').textContent  = c.nombre;
  document.getElementById('ch-phone').textContent = c.phone;
  const tempEl = document.getElementById('ch-temp');
  tempEl.textContent = c.temp === 'CALIENTE' ? '🔴 Caliente' : c.temp === 'TIBIA' ? '🟡 Tibia' : '⚪ Fría';
  tempEl.className = 'ch-temp temp-' + c.temp;
  tempEl.style.display = '';
  const waBtn = document.getElementById('ch-wa');
  waBtn.href = 'https://wa.me/' + c.phone;
  waBtn.style.display = '';
  // messages
  const box = document.getElementById('messages');
  if (!c.mensajes.length) {{
    box.innerHTML = '<div class="empty-state">Sin mensajes registrados</div>';
  }} else {{
    box.innerHTML = c.mensajes.map(m => `
      <div class="bubble-wrap ${{m.rol}}">
        <div class="bubble ${{m.rol}}">
          <div class="bubble-label">${{m.rol === 'bot' ? '🤖 Bot' : '👤 Cliente'}}${{m.hora ? ' · ' + esc(m.hora) : ''}}</div>
          ${{esc(m.texto).replace(/\\n/g,'<br>')}}
        </div>
      </div>`).join('');
    box.scrollTop = box.scrollHeight;
  }}
  // mobile: show panel
  document.getElementById('chat-panel').classList.add('open');
}}

function closeMobile() {{
  document.getElementById('chat-panel').classList.remove('open');
}}

// Auto-open first chat on desktop
if (window.innerWidth > 600 && Object.keys(CHATS).length) {{
  openChat(Object.keys(CHATS)[0]);
}}
</script>
</body></html>"""
    return HTMLResponse(html)
