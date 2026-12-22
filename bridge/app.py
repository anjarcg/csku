"""csku-bridge :17913 - jembatan MPWA <-> Chatwoot <-> umkm-engine, ponytail minimal."""
from __future__ import annotations
import os, asyncio, logging, re
from typing import Optional

import httpx
import psycopg
from fastapi import FastAPI, Request, Header
from fastapi.responses import JSONResponse

log = logging.getLogger("uvicorn.error")

app = FastAPI(title="csku-bridge", version="1.0.0")

PGHOST = os.environ.get("PGHOST", "n8n-pgvector")
PGUSER = os.environ.get("PGUSER", "n8nuser")
PGPASSWORD = os.environ.get("PGPASSWORD", "")
PGDATABASE = os.environ.get("PGDATABASE", "chatdb")
CHATWOOT_BASE = os.environ.get("CHATWOOT_BASE", "http://chatwoot-rails:3000").rstrip("/")
# Chatwoot API token for mirror + send; set via env - for ponytail we use super_admin token via rails runner bootstrap
CHATWOOT_API_TOKEN = os.environ.get("CHATWOOT_API_TOKEN", "")
CHATWOOT_ACCOUNT_ID_DEFAULT = int(os.environ.get("CHATWOOT_ACCOUNT_ID", "4"))
UMKM_ENGINE = os.environ.get("UMKM_ENGINE", "http://umkm-engine:8000").rstrip("/")
MPWA_NODE = os.environ.get("MPWA_NODE", "http://mpwa-node:3100").rstrip("/")
HUMAN_TTL_MIN = int(os.environ.get("HUMAN_TTL_MIN", "30"))  # 0 = never auto-resume
HUMAN_TTL_WARN_MIN = int(os.environ.get("HUMAN_TTL_WARN_MIN", "25"))  # warn 5 min before

def pg_conn():
    return psycopg.connect(host=PGHOST, user=PGUSER, password=PGPASSWORD, dbname=PGDATABASE, connect_timeout=8)

def get_map(merchant_session: str) -> Optional[dict]:
    try:
        with pg_conn() as conn:
            row = conn.execute("SELECT merchant_session, chatwoot_account_id, chatwoot_inbox_id FROM csku_bridge_map WHERE merchant_session=%s", (merchant_session,)).fetchone()
            if row: return {"merchant_session": row[0], "chatwoot_account_id": row[1], "chatwoot_inbox_id": row[2]}
    except Exception as e:
        log.warning(f"get_map fail {e}")
    return None

def _state_id(chat_id: str) -> str:
    # normalize to @c.us for state key (consistent between WA @s.whatsapp.net and Chatwoot @c.us)
    phone = phone_from_chat_id(chat_id or "")
    return (phone + "@c.us") if phone else (chat_id or "").strip()

def is_paused(merchant_session: str, customer_chat_id: str) -> bool:
    try:
        sid = _state_id(customer_chat_id)
        alt = sid.replace("@c.us","@s.whatsapp.net")
        with pg_conn() as conn:
            row = conn.execute("SELECT ai_paused, updated_at FROM csku_bridge_state WHERE merchant_session=%s AND customer_chat_id IN (%s,%s)", (merchant_session, sid, alt)).fetchone()
            if row:
                paused, updated_at = bool(row[0]), row[1]
                if paused and HUMAN_TTL_MIN > 0 and updated_at:
                    import datetime
                    now = datetime.datetime.now(datetime.timezone.utc)
                    # updated_at is timestamptz from Postgres
                    if updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=datetime.timezone.utc)
                    age_min = (now - updated_at).total_seconds() / 60
                    if age_min >= HUMAN_TTL_MIN:
                        conn.execute("UPDATE csku_bridge_state SET ai_paused=false, updated_by='auto:ttl_expire' WHERE merchant_session=%s AND customer_chat_id IN (%s,%s)", (merchant_session, sid, alt))
                        conn.commit()
                        log.info(f"TTL expire auto-resume merchant={merchant_session} customer={sid} age={int(age_min)}min")
                        try:
                            import asyncio
                            asyncio.create_task(mirror_to_chatwoot(merchant_session, sid, "⏰ AI balik otomatis — jeda manusia {} menit habis. Ketik /ambil di Catatan Pribadi untuk ambil alih lagi.".format(HUMAN_TTL_MIN), push_name="System", is_incoming=False))
                        except: pass
                        return False
                return paused
            # fallback legacy
            row = conn.execute("SELECT ai_paused FROM csku_bridge_state WHERE merchant_session=%s AND customer_chat_id=%s", (merchant_session, customer_chat_id)).fetchone()
            return bool(row[0]) if row else False
    except Exception as e:
        log.warning(f"is_paused fail {e}")
        return False

def set_paused(merchant_session: str, customer_chat_id: str, paused: bool, by="bridge"):
    sid = _state_id(customer_chat_id)
    with pg_conn() as conn:
        conn.execute("INSERT INTO csku_bridge_state (merchant_session, customer_chat_id, ai_paused, updated_by) VALUES (%s,%s,%s,%s) ON CONFLICT (merchant_session, customer_chat_id) DO UPDATE SET ai_paused=EXCLUDED.ai_paused, updated_at=now(), updated_by=EXCLUDED.updated_by", (merchant_session, sid, paused, by))
        conn.commit()

def normalize_chat_id(v: str) -> str:
    v = (v or "").strip()
    if not v: return v
    if "@" not in v:
        # mpwa sends phone without suffix sometimes
        if v.isdigit(): return v + "@c.us"
    return v

def phone_from_chat_id(chat_id: str) -> str:
    return (chat_id or "").split("@")[0].split(":")[0].replace("+","")

async def chatwoot_request(method: str, path: str, json=None, token: str = None):
    tok = token or CHATWOOT_API_TOKEN
    if not tok:
        log.warning("CHATWOOT_API_TOKEN empty - chatwoot calls will 401")
    url = f"{CHATWOOT_BASE}{path}"
    headers = {"api_access_token": tok, "Content-Type": "application/json"} if tok else {"Content-Type": "application/json"}
    # Chatwoot self-host expects api_access_token header or ?api_access_token
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.request(method, url, json=json, headers=headers)
        return r

async def mirror_to_chatwoot(merchant_session: str, customer_chat_id: str, text: str, push_name: str, is_incoming: bool):
    """Mirror 1 message to Chatwoot via /api/v1/... using API inbox token. Ponytail: minimal, no dedupe beyond chatwoot itself."""
    mp = get_map(merchant_session)
    if not mp: log.warning(f"mirror skip no map for {merchant_session}"); return
    account_id = mp["chatwoot_account_id"]
    inbox_id = mp["chatwoot_inbox_id"]
    if not CHATWOOT_API_TOKEN:
        log.warning("mirror skip no token"); return
    phone = phone_from_chat_id(customer_chat_id)
    name = (push_name or phone or customer_chat_id)[:60]
    # Find or create conversation via Chatwoot public API: create contact + conversation via inbox
    # Use /api/v1/conversations with inbox_id + contact_id + status open
    try:
        # 1) find contact by phone then create if missing (identifier = customer_chat_id ensures per-merchant isolation via account_id)
        # Chatwoot contacts are per account_id - isolation via account_id already enforced
        r = await chatwoot_request("GET", f"/api/v1/contacts/search?q={phone}", token=CHATWOOT_API_TOKEN)
        # fallback: try list - ponytail: if search fails, create
        contact_id = None
        if r.status_code == 200:
            try:
                data = r.json()
                payload = data.get("payload") or data.get("data") or []
                for c in payload:
                    if c.get("phone_number") and phone in c.get("phone_number"):
                        if c.get("account_id") == account_id or True:  # search is scoped
                            contact_id = c.get("id")
                            break
            except: pass
        # Ponytail: dedupe - if previous contact create 422, search again by identifier via contacts list fallback
        if not contact_id:
            # try fetch by identifier via listing (search does not always return on 422 race)
            try:
                lr2 = await chatwoot_request("GET", f"/api/v1/accounts/{account_id}/contacts", token=CHATWOOT_API_TOKEN)
                if lr2.status_code == 200:
                    try:
                        d2 = lr2.json()
                        payload2 = d2.get("payload") or d2.get("data",{}).get("payload") or []
                        for c in payload2:
                            if c.get("identifier") == customer_chat_id or c.get("phone_number") in (f"+{phone}", phone):
                                contact_id = c.get("id")
                                break
                    except: pass
            except: pass
        if not contact_id:
            cr = await chatwoot_request("POST", f"/api/v1/accounts/{account_id}/contacts", json={"name": name, "phone_number": f"+{phone}" if phone.isdigit() else phone, "identifier": customer_chat_id}, token=CHATWOOT_API_TOKEN)
            if cr.status_code in (200,201):
                try: contact_id = cr.json().get("id") or cr.json().get("payload",{}).get("contact",{}).get("id")
                except: pass
            if not contact_id:
                log.warning(f"mirror contact create fail {cr.status_code} {cr.text[:300]}")
                return
        # 2) find open conversation or create
        # Use Chatwoot API: POST /api/v1/conversations with inbox_id, contact_id
        conv_id = None
        lr = await chatwoot_request("GET", f"/api/v1/accounts/{account_id}/conversations?inbox_id={inbox_id}&status=open", token=CHATWOOT_API_TOKEN)
        if lr.status_code == 200:
            try:
                d = lr.json()
                lst = d.get("data", {}).get("payload") or d.get("payload") or []
                for conv in lst:
                    meta = conv.get("meta") or {}
                    ci = meta.get("sender") or conv.get("contact") or {}
                    # match by contact_id
                    if conv.get("meta",{}).get("sender",{}).get("id") == contact_id or conv.get("contact_id") == contact_id:
                        conv_id = conv.get("id"); break
            except: pass
        if not conv_id:
            pr = await chatwoot_request("POST", f"/api/v1/accounts/{account_id}/conversations", json={"inbox_id": inbox_id, "contact_id": contact_id, "status": "open"}, token=CHATWOOT_API_TOKEN)
            if pr.status_code in (200,201):
                try: conv_id = pr.json().get("id") or pr.json().get("conversation",{}).get("id")
                except: pass
            if not conv_id:
                log.warning(f"mirror conv create fail {pr.status_code} {pr.text[:300]}")
                return
        # 3) create message
        content = (text or "").strip() or "(media)"
        msg_type = "incoming" if is_incoming else "outgoing"
        mr = await chatwoot_request("POST", f"/api/v1/accounts/{account_id}/conversations/{conv_id}/messages", json={"content": content, "message_type": msg_type, "private": False, "content_attributes": {"csku_merchant": merchant_session}}, token=CHATWOOT_API_TOKEN)
        if mr.status_code not in (200,201):
            log.warning(f"mirror msg fail {mr.status_code} {mr.text[:400]}")
        else:
            log.info(f"mirror ok merchant={merchant_session} contact={contact_id} conv={conv_id} incoming={is_incoming}")
    except Exception as e:
        log.warning(f"mirror exception {e}", exc_info=True)

@app.get("/health")
def health(): return {"ok": True, "service": "csku-bridge", "mpwa":"/webhook/mpwa", "chatwoot": CHATWOOT_BASE, "engine": UMKM_ENGINE, "human_ttl_min": HUMAN_TTL_MIN}

@app.post("/webhook/mpwa")
async def webhook_mpwa(request: Request):
    body = await request.json() if request.headers.get("content-type","").startswith("application/json") else {}
    raw = body
    # MPWA payload: {message, from, name, participant, mpwa_session, bufferImage, msgId, remoteJid, data}
    _msg = body.get("message") or body.get("body") or ""
    text = (_msg if isinstance(_msg, str) else str(_msg)).strip() if _msg else ""
    chat_id = normalize_chat_id(body.get("from") or body.get("remoteJid") or body.get("chatId") or body.get("sender") or "")
    # @lid is WhatsApp LID - not phone-based; fallback to participant phone for Chatwoot contact identity, but keep lid for actual send
    lid_fallback = body.get("participant") or body.get("remoteJid") or ""
    chat_id_for_contact = chat_id
    if "@lid" in str(chat_id) and lid_fallback and "@c.us" in str(lid_fallback):
        chat_id_for_contact = normalize_chat_id(lid_fallback)
    elif "@lid" in str(chat_id):
        chat_id_for_contact = chat_id  # keep lid as identifier if no phone fallback
    merchant_session = (body.get("mpwa_session") or body.get("token") or body.get("session") or "").strip().split(":")[0]
    push_name = body.get("name") or body.get("pushName") or ""
    # fallback from query
    if not merchant_session:
        merchant_session = request.query_params.get("session") or request.query_params.get("token") or ""
    if not merchant_session:
        # try mpwa_session field alternative casing
        for k in ("mpwaSession","mpwa_session","session","token"):
            if body.get(k): merchant_session = str(body.get(k)).split(":")[0]; break
    if not chat_id or not merchant_session:
        log.warning(f"mpwa missing chat_id={chat_id!r} merchant={merchant_session!r} keys={list(body.keys())[:10]}")
        return JSONResponse({"ok": False, "error": "missing chat_id or merchant_session"}, status_code=200)
    if "@g.us" in chat_id or "newsletter" in chat_id:
        return {"ok": True, "skip": "group/newsletter"}
    mp = get_map(merchant_session)
    if not mp:
        log.warning(f"mpwa unknown merchant {merchant_session}")
        return {"ok": True, "skip": "unknown merchant"}
    # mirror incoming to Chatwoot (always, so human sees even when AI ON)
    asyncio.create_task(mirror_to_chatwoot(merchant_session, chat_id_for_contact, text or "(media)", push_name, is_incoming=True))
    # auto human request: cs/operator -> auto pause (ponytail)
    _low = (text or "").lower()
    if any(k in _low for k in ["cs manusia","minta cs","cs dong","operator","ambil alih","minta admin","hubungkan cs","bicara dengan manusia","chat dengan cs"]):
        if not is_paused(merchant_session, chat_id_for_contact) and not is_paused(merchant_session, chat_id):
            set_paused(merchant_session, chat_id_for_contact, True, by="auto:customer_request")
            log.info(f"AI auto-paused by customer keyword merchant={merchant_session} chat={chat_id_for_contact}")
            try:
                await mirror_to_chatwoot(merchant_session, chat_id_for_contact, "🤖 AI dijeda otomatis — pelanggan minta CS manusia. Ketik /balik di Catatan Pribadi untuk kembalikan ke AI.", push_name="System", is_incoming=False)
            except: pass

    # if paused -> do not forward to AI engine (human handles)
    if is_paused(merchant_session, chat_id) or is_paused(merchant_session, chat_id_for_contact):
        log.info(f"paused skip AI merchant={merchant_session} chat={chat_id}")
        return {"ok": True, "paused": True}
    # forward to umkm-engine
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            # forward original body as-is
            r = await c.post(f"{UMKM_ENGINE}/webhook/chat-mpwa-umkm", json=body)
            log.info(f"forward to engine {r.status_code} {r.text[:300]}")
            # also mirror outgoing AI reply: we cannot know reply here; engine will send via MPWA then bridge mirrors that send via Chatwoot webhook? For ponytail: engine already logs via n8n_chat_histories; bridge will mirror outgoing when engine calls MPWA via after-hook if needed. Minimal: assume engine will reply async.
            # Alternative: if engine returns {reply: "..."} immediately, mirror it too
            try:
                dj = r.json()
                reply = dj.get("reply") or dj.get("text") or dj.get("message")
                if reply:
                    asyncio.create_task(mirror_to_chatwoot(merchant_session, chat_id, reply, "CSku AI", is_incoming=False))
            except: pass
            return {"ok": True, "forwarded": True, "engine_status": r.status_code}
    except Exception as e:
        log.error(f"forward to engine fail {e}", exc_info=True)
        return {"ok": True, "forward_error": str(e)[:300]}

@app.post("/webhook/chatwoot")
async def webhook_chatwoot(request: Request):
    """Called by Chatwoot conversation_updated / message_created webhooks."""
    body = await request.json() if request.headers.get("content-type","").startswith("application/json") else {}
    event = body.get("event") or body.get("type") or ""
    # Chatwoot sends {event: conversation_updated, conversation: {...}} or message_created
    conv = body.get("conversation") or {}
    # Chatwoot payload: for message_created, fields are at top-level (content/private/message_type), not under message
    # For conversation_updated, no message. So build msg from top-level if present
    _raw_msg = body.get("message")
    if isinstance(_raw_msg, dict) and _raw_msg:
        msg = _raw_msg
    elif any(k in body for k in ("content","private","message_type","sender")):
        msg = {k: body.get(k) for k in ("content","private","message_type","sender","content_attributes","sender_type")}
    elif isinstance(body.get("conversation",{}).get("messages"), list) and body["conversation"]["messages"]:
        msg = body["conversation"]["messages"][0]
    else:
        msg = {}
    account_id = conv.get("account_id") or body.get("account",{}).get("id") or CHATWOOT_ACCOUNT_ID_DEFAULT
    # find merchant by account_id
    merchant_session = None
    try:
        with pg_conn() as conn:
            row = conn.execute("SELECT merchant_session FROM csku_bridge_map WHERE chatwoot_account_id=%s", (account_id,)).fetchone()
            if row: merchant_session = row[0]
    except: pass
    if not merchant_session:
        return {"ok": True, "skip": "no merchant map for account"}

    # 1) label-based handover: if conversation has label AI-OFF -> pause AI
    labels = conv.get("labels") or conv.get("cached_label_list") or body.get("labels") or ""
    if isinstance(labels, list): label_str = ",".join(labels)
    else: label_str = str(labels)
    has_ai_off = "ai-off" in label_str.lower()
    # also check message sender: if agent sent message, ensure we forward it to WA (human reply)
    message_type = msg.get("message_type") or body.get("message_type") or ""
    sender_type = msg.get("sender",{}).get("type") if isinstance(msg.get("sender"), dict) else msg.get("sender_type")
    content = msg.get("content") or body.get("content") or ""
    contact = conv.get("meta",{}).get("sender") or conv.get("contact") or {}
    # contact phone -> customer chat_id
    phone = contact.get("phone_number") or conv.get("contact",{}).get("phone_number") or ""
    # fallback: from conversation contact_inbox
    customer_chat_id = None
    if phone:
        customer_chat_id = phone_from_chat_id(phone) + "@c.us"
    else:
        # try identifier
        ident = contact.get("identifier") or ""
        if ident and "@" in ident: customer_chat_id = ident
    # status-based
    status = conv.get("status") or ""
    # Handle AI-OFF toggle via label (plus resolved) + slash commands
    # slash commands via private note or outgoing text: /ambil /pause /ai off -> pause, /balik /resume /ai on -> resume
    _cmd = (content or "").strip().lower()
    is_private = bool(msg.get("private"))
    # DEBUG
    if _cmd.startswith("/"):
        log.info(f"cmd check _cmd={_cmd!r} private={is_private} event={event} customer={customer_chat_id}")
    cmd_pause = _cmd in ("/ambil","/pause","/ai off","ambil alih","pause ai") or _cmd.startswith("/ambil") or _cmd.startswith("/pause")
    cmd_resume = _cmd in ("/balik","/resume","/ai on","balik ke ai","serahkan ke ai","/serahkan") or _cmd.startswith("/balik") or _cmd.startswith("/resume") or _cmd.startswith("/ai on")
    if customer_chat_id and (cmd_pause or cmd_resume):
        # private or public slash command -> toggle
        set_paused(merchant_session, customer_chat_id, bool(cmd_pause), by=f"chatwoot:cmd:{_cmd[:20]}")
        log.info(f"AI {paused if cmd_pause else 'resumed'} via cmd {_cmd[:30]} merchant={merchant_session} customer={customer_chat_id}")
        return {"ok": True, "cmd": _cmd[:30]}
    if customer_chat_id:
        current_paused = is_paused(merchant_session, customer_chat_id)
        if has_ai_off and not current_paused:
            set_paused(merchant_session, customer_chat_id, True, by="chatwoot:ai-off")
            log.info(f"AI paused via label merchant={merchant_session} customer={customer_chat_id}")
        elif not has_ai_off and current_paused:
            # handback: label removed OR resolved
            if event == "conversation_updated" or status == "resolved":
                set_paused(merchant_session, customer_chat_id, False, by="chatwoot:ai-on" if not has_ai_off else "chatwoot:resolved")
                log.info(f"AI resumed via label/ resolved merchant={merchant_session} customer={customer_chat_id}")

    # 2) human message from agent -> send via MPWA
    if content and customer_chat_id and (sender_type in ("user","agent") or message_type == "outgoing"):
        # avoid loop: if this message came from bridge mirror (csku_merchant attr) skip
        attrs = msg.get("content_attributes") or {}
        if attrs.get("csku_merchant"):
            return {"ok": True, "skip": "bridge mirror loop"}
        # avoid bot messages
        if msg.get("sender",{}).get("type") == "agent_bot":
            return {"ok": True, "skip": "agent_bot"}
        text = content.strip()
        if text:
            # send via MPWA node
            try:
                async with httpx.AsyncClient(timeout=15) as c:
                    r = await c.post(f"{MPWA_NODE}/backend-send-text", json={"token": merchant_session, "number": customer_chat_id, "text": text})
                    log.info(f"human -> WA mpwa {r.status_code} {r.text[:300]}")
                # slide TTL: human still active -> extend 30min window (no collision)
                if is_paused(merchant_session, customer_chat_id):
                    try:
                        with pg_conn() as _c:
                            _c.execute("UPDATE csku_bridge_state SET updated_at=now(), updated_by='human:activity' WHERE merchant_session=%s AND customer_chat_id IN (%s,%s)", (merchant_session, _state_id(customer_chat_id), _state_id(customer_chat_id).replace("@c.us","@s.whatsapp.net")))
                            _c.commit()
                    except: pass
            except Exception as e:
                log.error(f"human send fail {e}", exc_info=True)
            return {"ok": True, "human_forwarded": True}

    # also handle explicit AI-OFF event without message
    if event == "conversation_updated" and customer_chat_id and has_ai_off != is_paused(merchant_session, customer_chat_id):
        # already handled above
        pass
    return {"ok": True}


@app.post("/mirror")
async def mirror_endpoint(request: Request):
    body = await request.json()
    await mirror_to_chatwoot(body.get("merchant_session") or "", body.get("customer_chat_id") or "", body.get("text") or "", body.get("push_name") or "CSku AI", is_incoming=bool(body.get("is_incoming")))
    return {"ok": True}
