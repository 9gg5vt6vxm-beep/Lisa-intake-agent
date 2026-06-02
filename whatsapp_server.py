#!/usr/bin/env python3
"""WhatsApp webhook server voor Lisa — ontvangt via Twilio, roept lisa.py aan."""

import os
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from flask import Flask, request
from flask_cors import CORS
from twilio.twiml.messaging_response import MessagingResponse
from dotenv import load_dotenv
import anthropic

from lisa import process_turn, append_consent_log

load_dotenv()

app = Flask(__name__)
CORS(app, expose_headers=["X-Session-Done"])

SESSIONS_DIR = Path(__file__).parent / "whatsapp_sessions"
SESSIONS_DIR.mkdir(exist_ok=True)


# ─── Serialisatie ─────────────────────────────────────────────────────────────

def _serialize_block(block):
    """Converteer een Anthropic SDK content block naar een JSON-serialiseerbaar dict."""
    if hasattr(block, "model_dump"):
        return block.model_dump()
    return block


def _serialize_messages(messages: list) -> list:
    result = []
    for msg in messages:
        content = msg["content"]
        if isinstance(content, list):
            content = [_serialize_block(b) for b in content]
        result.append({"role": msg["role"], "content": content})
    return result


# ─── Sessiebeheer (bestandsgebaseerd per telefoonnummer) ─────────────────────

def _session_path(phone: str) -> Path:
    safe = phone.replace("whatsapp:", "").replace("+", "").replace(":", "_")
    return SESSIONS_DIR / f"{safe}.json"


def _load_session(phone: str) -> Optional[dict]:
    path = _session_path(phone)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def _save_session(phone: str, session: dict):
    data = {**session, "messages": _serialize_messages(session["messages"])}
    _session_path(phone).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _delete_session(phone: str):
    path = _session_path(phone)
    if path.exists():
        path.unlink()


def _new_session(phone: str) -> dict:
    return {
        "session_id": str(uuid.uuid4()),
        "session_start": datetime.now().isoformat(),
        "phone": phone,
        "session_data": {
            "consent_timestamp": None,
            "voornaam": None,
            "geboortedatum": None,
            "gezinssituatie": None,
            "woonsituatie": None,
            "gewenste_verzekeringen": None,
            "huidige_verzekeringen": None,
            "risicobereidheid": None,
            "emailadres": None,
            "_dossier_path": None,
        },
        "messages": [],
        "is_done": False,
    }


# ─── Webhook ──────────────────────────────────────────────────────────────────

@app.route("/whatsapp", methods=["POST"])
def whatsapp_webhook():
    incoming_msg = request.form.get("Body", "").strip()
    from_number  = request.form.get("From", "")  # bijv. "whatsapp:+31612345678"

    twiml = MessagingResponse()

    if not incoming_msg or not from_number:
        twiml.message("Er is iets misgegaan. Probeer het opnieuw.")
        return str(twiml), 200, {"Content-Type": "text/xml"}

    # Stop-commando altijd afhandelen, ook midden in een sessie
    if incoming_msg.lower() in {"stop", "annuleer", "stoppen", "annuleren"}:
        _delete_session(from_number)
        append_consent_log(from_number, "stop_door_klant")
        twiml.message(
            "Begrepen! Ik heb alle gegevens van je verwijderd. "
            "Je kunt altijd opnieuw beginnen. Tot ziens! 👋"
        )
        return str(twiml), 200, {"Content-Type": "text/xml", "X-Session-Done": "true"}

    session = _load_session(from_number)
    is_new  = session is None or session.get("is_done")

    if is_new:
        session = _new_session(from_number)
        # Het eerste bericht van de gebruiker dient als wake-up trigger.
        # Lisa opent het gesprek zelf met de AVG-vraag.
        session["messages"].append({
            "role": "user",
            "content": "[SYSTEEM: Start het gesprek met je openingsgroet en de AVG-toestemmingsvraag.]",
        })
    else:
        session["messages"].append({"role": "user", "content": incoming_msg})

    client        = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
    session_start = datetime.fromisoformat(session["session_start"])

    try:
        lisa_text, is_done, _cancel_reason, _ = process_turn(
            client,
            session["messages"],
            session["session_data"],
            session["session_id"],
            session_start,
        )
    except anthropic.APIError as exc:
        app.logger.error("Claude API-fout: %s", exc)
        twiml.message("Sorry, er is even een technisch probleem. Probeer het zo nog eens.")
        return str(twiml), 200, {"Content-Type": "text/xml"}

    session["is_done"] = is_done

    if is_done:
        _delete_session(from_number)
    else:
        _save_session(from_number, session)

    if lisa_text:
        twiml.message(lisa_text)

    headers = {"Content-Type": "text/xml"}
    if is_done:
        headers["X-Session-Done"] = "true"
    return str(twiml), 200, headers


# ─── Start ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise SystemExit("Fout: ANTHROPIC_API_KEY niet gevonden in .env")
    app.run(host="0.0.0.0", port=5001, debug=False)
