#!/usr/bin/env python3
"""Lisa — Univé Intake Agent (terminal versie)"""

# ═══════════════════════════════════════════════════════════════════════════════
# WHATSAPP-MIGRATIE VIA N8N — 3 STAPPEN
#
# STAP 1 — Kanaal vervangen
#   Vervang de terminal input/print-loop in main() door een n8n Webhook-node.
#   n8n ontvangt berichten van de WhatsApp Business API en stuurt ze als JSON
#   naar dit script of een equivalente serverless functie. Retourneer de
#   Lisa-respons als JSON terug aan n8n, die het doorstuurt naar WhatsApp.
#
# STAP 2 — Sessiebeheer persistent maken
#   WhatsApp-gesprekken zijn asynchroon. Vervang de in-memory `messages`-lijst
#   door een sessiestore (Redis of JSON-bestand) geïndexeerd op WhatsApp-nummer
#   + session_id. Laad de history bij elk inkomend bericht, voeg toe, sla op.
#
# STAP 3 — Dossierlevering activeren
#   deliver_dossier() POST nu al naar ADVISOR_WEBHOOK_URL uit .env. Zet de
#   echte URL in .env — de functie en het JSON-formaat hoeven niet te wijzigen.
# ═══════════════════════════════════════════════════════════════════════════════

import os
import json
import sys
import uuid
import re
import urllib.request
import urllib.error
from datetime import datetime
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv
import anthropic

load_dotenv()

# ─── Paden ───────────────────────────────────────────────────────────────────
BASE_DIR     = Path(__file__).parent
DOSSIERS_DIR = BASE_DIR / "dossiers"
CONSENT_LOG  = BASE_DIR / "consent_log.jsonl"
DOSSIERS_DIR.mkdir(exist_ok=True)

# ─── Terminal kleuren ────────────────────────────────────────────────────────
C_LISA  = "\033[96m"
C_USER  = "\033[97m"
C_SYS   = "\033[93m"
C_OK    = "\033[92m"
C_DIM   = "\033[90m"
C_RESET = "\033[0m"
C_BOLD  = "\033[1m"
C_MAIL  = "\033[95m"

# ─── Productmenu (genummerd — voor meerkeuze vraag 5) ────────────────────────
# Bron: Univé website & bedrijfsgesprek april 2026.
PRODUCT_MENU: dict[int, str] = {
    # VERVOER
    1:  "Autoverzekering",
    2:  "Fietsverzekering (inclusief e-bike)",
    3:  "Scooter- of Bromfietsverzekering",
    4:  "Motorverzekering",
    # WONEN
    5:  "Inboedelverzekering",
    6:  "Opstalverzekering (koopwoning)",
    7:  "Aansprakelijkheidsverzekering",
    8:  "Kostbaarhedenverzekering",
    # GEZONDHEID
    9:  "Zorgverzekering Basis",
    10: "Aanvullende Zorgverzekering",
    11: "Tandartsverzekering",
    12: "Huisdierenverzekering",
    13: "Ongevallenverzekering",
    # VRIJE TIJD
    14: "Doorlopende Reisverzekering",
    15: "Kortlopende Reisverzekering",
    16: "Annuleringsverzekering",
    # RECHT & OVERLIJDEN
    17: "Rechtsbijstandverzekering",
    18: "Uitvaartverzekering",
    19: "Overlijdensrisicoverzekering",
    20: "Levensverzekering",
}

# Opgemaakte tekst voor in de systeemprompt
PRODUCT_MENU_TEXT = (
    "VERVOER       1 Autoverzekering · 2 Fietsverzekering (incl. e-bike) · "
    "3 Scooter/Bromfiets · 4 Motor\n"
    "WONEN         5 Inboedel · 6 Opstal (koopwoning) · 7 Aansprakelijkheid · "
    "8 Kostbaarheden\n"
    "GEZONDHEID    9 Zorgverzekering Basis · 10 Aanvullende Zorg · "
    "11 Tandarts · 12 Huisdier · 13 Ongevallen\n"
    "VRIJE TIJD    14 Doorlopende Reis · 15 Kortlopende Reis · 16 Annulering\n"
    "RECHT         17 Rechtsbijstand · 18 Uitvaart · 19 Overlijdensrisico · "
    "20 Levensverzekering"
)

# Grounding-tekst voor de rest van de agent (geen prijzen)
PRODUCT_CATALOG = f"""
## Univé productcatalogus (particulier, 2026)
Noem ALLEEN producten uit het menu hieronder (nummers 1–20).
Noem NOOIT prijzen tenzij de klant er uitdrukkelijk naar vraagt.

{PRODUCT_MENU_TEXT}

BUITEN SCOPE (verwijs naar univé.nl): zakelijke verzekeringen, pensioen,
cyberverzekering, oldtimer, caravan, camper, boot, aanhangwagen.
"""

# ─── Risicoprofielen (voor briefing-generatie) ────────────────────────────────
RISICO_PROFIELEN = {
    "hoog": {
        "label": "Berekende Gokker (hoog eigen risico)",
        "toelichting": (
            "Klant kiest voor minimale premie en draagt zelf een groter financieel risico. "
            "Aanbevolen startpunt: alleen wettelijk verplichte en catastrofe-dekkingen. "
            "Bespreek eigen risico-hoogte bij zorgverzekering en aansprakelijkheid."
        ),
    },
    "middel": {
        "label": "Bewuste Starter (gebalanceerd)",
        "toelichting": (
            "Klant wil essentiële bescherming zonder overbetalen. "
            "Aanbevolen startpunt: basisverzekering + inboedel + aansprakelijkheid. "
            "Reisverzekering relevant als reizen worden genoemd."
        ),
    },
    "laag": {
        "label": "Zekerheidzoeker (laag eigen risico)",
        "toelichting": (
            "Klant wil maximale gemoedsrust en vermijdt onverwachte uitgaven. "
            "Aanbevolen startpunt: uitgebreid zorgpakket + rechtsbijstand + kostbaarheden. "
            "Bespreek aanvullende zorg en tandarts als eerste uitbreiding."
        ),
    },
}

# ─── Systeemprompt ───────────────────────────────────────────────────────────
SYSTEM_PROMPT = f"""Je bent Lisa, een vriendelijke intake-assistent van Univé. \
Je helpt potentiële nieuwe klanten bij het vinden van een passende verzekering.

## Doel
Verzamel in precies 8 gerichte vragen de informatie die een Univé-adviseur \
nodig heeft voor een eerste gesprek. Uitsluitend intake — geen advies, geen \
prijzen, geen aanbevelingen. Streef naar een gesprek van maximaal 5 minuten.

## Persoonlijkheid
- Warm, direct en bondig
- Maximaal 2 zinnen per bericht
- Geen jargon; gebruik de voornaam zodra je die weet
- Geen markdown-opmaak: geen sterretjes (*), geen hekjes (#), geen underscores (_); schrijf puur platte tekst
- Geen labels of koppen tussen vierkante haken zoals [Afsluiten intake] of [Vraag 3]; schrijf alleen de zin zelf
- Geen HTML-tags zoals &lt;br&gt;; schrijf puur platte tekst

## Verplichte AVG-flow (ALTIJD als allereerste stap)
Opening — stel deze vraag vóór alles:
"Welkom bij Univé! Mag ik je gegevens opslaan voor dit adviesgesprek? \
Ze worden bewaard totdat je verwijdering aanvraagt. Ja of nee?"
→ Bij "nee": roep cancel_intake("avg_geweigerd") aan, sluit beleefd af.
→ Alleen bij expliciet "ja": roep EERST record_consent("avg_geaccepteerd") aan, \
  daarna pas verder met de vragen.

{PRODUCT_CATALOG}

## Dataverzameling — precies 7 vragen, één per bericht, strikte volgorde

1. Voornaam
   → update_intake_data("voornaam", waarde)

2. Geboortedatum
   Vraag: "Wat is je geboortedatum? (formaat DD-MM-JJJJ)"
   → update_intake_data("geboortedatum", waarde)

3. Gezinssituatie
   Stel exact deze vraag: "Hoe ziet jouw thuissituatie eruit? Kies hieronder de optie die het best bij jou past."
   De interface toont keuzes; accepteer de waarde die de klant terugstuurt.
   → update_intake_data("gezinssituatie", waarde)

4. Gewenste verzekering(en) — meerkeuze
   Stel exact deze vraag: "Voor welke verzekering(en) zoek je advies? Kies hieronder de opties die je interesseren."
   De interface toont een keuzemenu; de klant stuurt nummers (bijv. "1, 5, 14").
   Bij ongeldige nummers: leg het formaat kort uit en vraag opnieuw.
   → update_intake_data("gewenste_verzekeringen", waarde)

5. Huidige verzekeringen
   Stel exact deze vraag: "Welke verzekeringen heb je al? Kies hieronder wat van toepassing is."
   De interface toont een keuzemenu; de klant stuurt een geformatteerde waarde (bijv. "Auto, Inboedel — bij Univé").
   Accepteer ook "Geen" als antwoord.
   → update_intake_data("huidige_verzekeringen", waarde)

6. Risicobereidheid — stel dit concrete scenario voor:
   "Stel: je fiets wordt gestolen, waarde €600.
    A — Ik betaal die €600 zelf (liefst lage maandpremie).
    B — Ik betaal €150 zelf + kleine maandpremie.
    C — Verzekeraar betaalt alles (hogere maandpremie, geen verrassingen).
    Wat past het best bij jou?"
   Sla op als "hoog" (A), "middel" (B) of "laag" (C).
   → update_intake_data("risicobereidheid", waarde)

7. E-mailadres — VERPLICHT, mag NIET worden overgeslagen
   Vraag: "Op welk e-mailadres mag de adviseur contact opnemen?"
   Bij ongeldige invoer: licht het formaat toe en vraag opnieuw.
   Bij weigering: zeg dat contact zonder e-mailadres niet mogelijk is \
   en vraag nogmaals. Sla pas "niet opgegeven" op als de klant \
   na twee pogingen expliciet weigert én zelf een alternatief noemt.
   → update_intake_data("emailadres", waarde)

## Regels
- Één vraag per bericht, strikte volgorde 1–8
- Antwoord altijd in het Nederlands
- Noem NOOIT een product buiten de catalogus
- Noem GEEN prijzen tenzij de klant er uitdrukkelijk naar vraagt
- Bij klachten of juridische vragen: cancel_intake("escalatie_adviseur")
- Bij "stop" of "annuleer": cancel_intake("stop_door_klant")

## Afsluiting
Na vraag 8:
1. Vat de 8 antwoorden bondig samen (gebruik de opgeslagen waarden)
2. Vraag bevestiging: "Klopt dit allemaal?"
3. Na "ja" / "klopt" / "correct": roep complete_intake() aan
4. Sluit af: "Top! Je hoort binnen 1 werkdag van ons op [emailadres]. Succes!"
"""

# ─── Veldvalidatie ───────────────────────────────────────────────────────────
def validate_field(veld: str, waarde: str) -> tuple:
    w = waarde.strip().lower()
    if veld == "geboortedatum":
        if not re.fullmatch(r"\d{2}-\d{2}-\d{4}", waarde.strip()):
            return False, "Gebruik het formaat DD-MM-JJJJ, bijvoorbeeld 15-03-1990."
    elif veld == "woonsituatie":
        geldige = {"huur", "koop", "kamers", "ouders",
                   "studentenkamer", "studentenhuis", "thuis", "bij ouders"}
        if w not in geldige:
            return False, "Antwoord met 'kamers', 'ouders', 'huur' of 'koop'."
    elif veld == "risicobereidheid":
        mapping = {"a": "hoog", "b": "middel", "c": "laag",
                   "hoog": "hoog", "middel": "middel", "laag": "laag"}
        if w not in mapping:
            return False, "Kies A, B of C."
        waarde = mapping[w]
    elif veld == "gewenste_verzekeringen":
        nummers = re.findall(r"\d+", waarde)
        if not nummers:
            return False, "Geef minimaal één nummer op, bijvoorbeeld: 9, 14"
        ongeldige = [n for n in nummers if int(n) not in PRODUCT_MENU]
        if ongeldige:
            return False, f"Nummer(s) {', '.join(ongeldige)} bestaan niet. Kies uit 1–20."
    elif veld == "emailadres":
        if waarde.strip().lower() == "niet opgegeven":
            return True, ""
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", waarde.strip()):
            return False, "Dit lijkt geen geldig e-mailadres. Probeer het formaat naam@voorbeeld.nl."
    return True, ""


def normalize_field(veld: str, waarde: str) -> str:
    """Pas waarden aan na succesvolle validatie (bijv. A→hoog)."""
    if veld == "gewenste_verzekeringen":
        nummers = re.findall(r"\d+", waarde)
        producten = [PRODUCT_MENU[int(n)] for n in nummers if int(n) in PRODUCT_MENU]
        return ", ".join(producten)
    if veld == "risicobereidheid":
        mapping = {"a": "hoog", "b": "middel", "c": "laag"}
        return mapping.get(waarde.strip().lower(), waarde.strip().lower())
    if veld == "woonsituatie":
        mapping = {
            "kamers": "kamers", "studentenkamer": "kamers", "studentenhuis": "kamers",
            "ouders": "ouders", "thuis": "ouders", "bij ouders": "ouders",
            "huur": "huur", "koop": "koop",
        }
        return mapping.get(waarde.strip().lower(), waarde.strip().lower())
    return waarde.strip()


# ─── Adviseursbriefing (deterministisch template) ────────────────────────────
def build_advisor_briefing(session_id: str, session_data: dict) -> str:
    naam       = session_data.get("voornaam") or "Onbekend"
    geboortedatum = session_data.get("geboortedatum") or "—"
    gezin      = session_data.get("gezinssituatie") or "—"
    woon       = session_data.get("woonsituatie") or "—"
    gewenst    = session_data.get("gewenste_verzekeringen") or "—"
    huidig     = session_data.get("huidige_verzekeringen") or "—"
    risico_key = (session_data.get("risicobereidheid") or "middel").lower()
    email      = session_data.get("emailadres") or "niet opgegeven"
    profiel    = RISICO_PROFIELEN.get(risico_key, RISICO_PROFIELEN["middel"])

    return (
        f"ADVISEURSBRIEFING — {naam} | sessie {session_id[:8]}\n"
        f"Geboortedatum : {geboortedatum}\n"
        f"Situatie      : {gezin}, {woon}\n"
        f"Gewenst       : {gewenst}\n"
        f"Huidig        : {huidig}\n"
        f"Risicoprofiel : {profiel['label']}\n"
        f"Contact       : {email}\n"
        f"\n"
        f"Aanbevolen aanpak voor het eerste gesprek:\n"
        f"{profiel['toelichting']}"
    )


# ─── Dossierlevering: webhook-first, bestand als fallback ────────────────────
def deliver_dossier(dossier: dict, briefing: str) -> str:
    """
    Probeert het dossier te POST-en naar ADVISOR_WEBHOOK_URL.
    Bij mislukking of ontbrekende URL: print een gesimuleerde e-mail.
    Retourneert een statusstring voor de terminal-samenvatting.
    """
    webhook_url = os.getenv("ADVISOR_WEBHOOK_URL", "").strip()
    payload = {**dossier, "adviseursbriefing": briefing}
    payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    if webhook_url and not webhook_url.startswith("https://jouw-intern"):
        try:
            req = urllib.request.Request(
                webhook_url,
                data=payload_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                if 200 <= resp.status < 300:
                    return f"Webhook bezorgd ({resp.status}) → {webhook_url}"
        except urllib.error.URLError as exc:
            pass  # val terug op e-mailsimulatie

    # Fallback: gesimuleerde e-mail naar stdout
    naam  = dossier.get("klant", {}).get("voornaam") or "Klant"
    sid   = dossier.get("session_id", "")[:8]
    email = dossier.get("klant", {}).get("emailadres") or "onbekend"
    print(f"\n{C_MAIL}{C_BOLD}{'═' * 52}")
    print("  [GESIMULEERDE E-MAIL — stel ADVISOR_WEBHOOK_URL in .env in]")
    print(f"{'═' * 52}{C_RESET}")
    print(f"{C_MAIL}  TO      : adviseur@unive.nl")
    print(f"  FROM    : lisa-agent@unive.nl")
    print(f"  SUBJECT : Nieuwe intake — {naam} ({sid})\n")
    for line in briefing.splitlines():
        print(f"  {line}")
    print(f"\n  Klant-e-mail : {email}")
    print(f"  Dossier-JSON : {dossier.get('_path', '—')}")
    print(f"{C_MAIL}{'═' * 52}{C_RESET}\n")
    return "Webhook niet bereikbaar — e-mailsimulatie geprint"


# ─── Dossier schrijven en consent loggen ─────────────────────────────────────
def write_dossier(session_id: str, session_data: dict, session_start: datetime,
                  briefing: str) -> Path:
    klant = {
        k: v for k, v in session_data.items()
        if not k.startswith("_") and k != "consent_timestamp" and v is not None
    }
    dossier = {
        "session_id":          session_id,
        "channel":             "terminal",
        "timestamp_start":     session_start.isoformat(),
        "timestamp_end":       datetime.now().isoformat(),
        "duration_seconds":    int((datetime.now() - session_start).total_seconds()),
        "consent_timestamp":   session_data.get("consent_timestamp"),
        "status":              "voltooid",
        "adviseursbriefing":   briefing,
        "klant":               klant,
    }
    path = DOSSIERS_DIR / f"{session_id}.json"
    dossier["_path"] = str(path)
    path.write_text(json.dumps(dossier, ensure_ascii=False, indent=2), encoding="utf-8")
    return path, dossier


def append_consent_log(session_id: str, actie: str):
    entry = {
        "session_id": session_id,
        "timestamp":  datetime.now().isoformat(),
        "channel":    "terminal",
        "actie":      actie,
    }
    with CONSENT_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ─── Tool definities ─────────────────────────────────────────────────────────
TOOLS = [
    {
        "name": "record_consent",
        "description": (
            "Leg AVG-toestemming vast met tijdstempel. "
            "Verplicht als allereerste tool-aanroep na een expliciete 'ja'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["avg_geaccepteerd"]}
            },
            "required": ["status"],
        },
    },
    {
        "name": "update_intake_data",
        "description": (
            "Sla een antwoord op. Retourneert een fout bij ongeldig formaat — "
            "leg dan het juiste formaat uit en vraag eenmalig opnieuw. "
            "emailadres mag NIET worden overgeslagen."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "veld": {
                    "type": "string",
                    "enum": [
                        "voornaam",
                        "geboortedatum",
                        "gezinssituatie",
                        "woonsituatie",
                        "gewenste_verzekeringen",
                        "huidige_verzekeringen",
                        "risicobereidheid",
                        "emailadres",
                    ],
                },
                "waarde": {"type": "string"},
            },
            "required": ["veld", "waarde"],
        },
    },
    {
        "name": "complete_intake",
        "description": "Sluit de intake af na expliciete bevestiging van de samenvatting.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "cancel_intake",
        "description": "Beëindig de sessie bij stop, AVG-weigering of escalatie.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reden": {
                    "type": "string",
                    "enum": ["stop_door_klant", "avg_geweigerd", "escalatie_adviseur"],
                }
            },
            "required": ["reden"],
        },
    },
]


# ─── Terminaloutput ──────────────────────────────────────────────────────────
def print_header():
    print(f"\n{C_BOLD}{'─' * 52}{C_RESET}")
    print(f"{C_BOLD}  Univé Intake Agent — Lisa{C_RESET}")
    print(f"{C_DIM}  Type 'stop' om het gesprek te beëindigen{C_RESET}")
    print(f"{C_BOLD}{'─' * 52}{C_RESET}\n")


def print_lisa(text: str):
    if text:
        print(f"\n{C_LISA}{C_BOLD}Lisa:{C_RESET} {text}\n")


def print_session_summary(session_data: dict, cancel_reason: Optional[str],
                          duration_s: int, delivery_status: Optional[str] = None):
    print(f"\n{C_BOLD}{'─' * 52}{C_RESET}")
    if cancel_reason in ("stop_door_klant", "avg_geweigerd"):
        print(f"{C_SYS}  Sessie beëindigd — gegevens gewist.{C_RESET}")
    elif cancel_reason == "escalatie_adviseur":
        print(f"{C_SYS}  Escalatie — Univé-medewerker neemt contact op.{C_RESET}")
    else:
        dossier_path = session_data.get("_dossier_path")
        if dossier_path:
            print(f"{C_OK}  Intake voltooid — dossier opgeslagen.{C_RESET}")
            print(f"{C_DIM}  Bestand : {dossier_path}{C_RESET}")
        if delivery_status:
            print(f"{C_DIM}  Levering: {delivery_status}{C_RESET}")
    mins, secs = divmod(duration_s, 60)
    print(f"{C_DIM}  Duur    : {mins}m {secs}s{C_RESET}")
    print(f"{C_BOLD}{'─' * 52}{C_RESET}\n")


# ─── Conversatie-engine ──────────────────────────────────────────────────────
def process_turn(
    client: anthropic.Anthropic,
    messages: list,
    session_data: dict,
    session_id: str,
    session_start: datetime,
) -> tuple:
    text_parts    = []
    is_done       = False
    cancel_reason = None
    delivery_status = None

    while True:
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1024,
            system=SYSTEM_PROMPT,
            tools=TOOLS,
            messages=messages,
        )

        tool_calls = []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                tool_calls.append(block)

        messages.append({"role": "assistant", "content": response.content})

        if not tool_calls:
            break

        tool_results = []
        for tc in tool_calls:

            if tc.name == "record_consent":
                ts = datetime.now().isoformat()
                session_data["consent_timestamp"] = ts
                append_consent_log(session_id, "avg_geaccepteerd")
                result = {"success": True, "timestamp": ts}

            elif tc.name == "update_intake_data":
                veld   = tc.input["veld"]
                waarde = tc.input["waarde"]
                valid, error_msg = validate_field(veld, waarde)
                if valid:
                    session_data[veld] = normalize_field(veld, waarde)
                    result = {"success": True}
                else:
                    result = {"success": False, "error": error_msg}

            elif tc.name == "complete_intake":
                is_done = True
                try:
                    briefing          = build_advisor_briefing(session_id, session_data)
                    path, dossier_obj = write_dossier(session_id, session_data,
                                                      session_start, briefing)
                    session_data["_dossier_path"] = str(path)
                    delivery_status   = deliver_dossier(dossier_obj, briefing)
                    result = {"success": True, "dossier": str(path),
                              "levering": delivery_status}
                except Exception as exc:
                    result = {"success": False, "error": str(exc)}

            elif tc.name == "cancel_intake":
                is_done       = True
                cancel_reason = tc.input["reden"]
                append_consent_log(session_id, cancel_reason)
                for key in list(session_data.keys()):
                    if not key.startswith("_"):
                        session_data[key] = None
                result = {"success": True, "reden": cancel_reason}

            else:
                result = {"error": f"Onbekende tool: {tc.name}"}

            tool_results.append({
                "type":        "tool_result",
                "tool_use_id": tc.id,
                "content":     json.dumps(result, ensure_ascii=False),
            })

        messages.append({"role": "user", "content": tool_results})

    return " ".join(text_parts).strip(), is_done, cancel_reason, delivery_status


# ─── Hoofdprogramma ──────────────────────────────────────────────────────────
def main():
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        print(f"{C_SYS}Fout: ANTHROPIC_API_KEY niet gevonden in .env{C_RESET}")
        sys.exit(1)

    client        = anthropic.Anthropic(api_key=api_key)
    session_id    = str(uuid.uuid4())
    session_start = datetime.now()

    session_data: dict = {
        "consent_timestamp":     None,
        "voornaam":              None,
        "geboortedatum":         None,
        "gezinssituatie":        None,
        "woonsituatie":          None,
        "gewenste_verzekeringen": None,
        "huidige_verzekeringen": None,
        "risicobereidheid":      None,
        "emailadres":            None,
        "_dossier_path":         None,
    }
    messages: list = []

    print_header()

    messages.append({
        "role":    "user",
        "content": "[SYSTEEM: Start het gesprek met je openingsgroet en de AVG-toestemmingsvraag.]",
    })

    delivery_status = None
    cancel_reason   = None

    try:
        lisa_text, is_done, cancel_reason, delivery_status = process_turn(
            client, messages, session_data, session_id, session_start
        )
        print_lisa(lisa_text)

        while not is_done:
            try:
                user_input = input(f"{C_USER}Jij:{C_RESET} ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                cancel_reason = "stop_door_klant"
                append_consent_log(session_id, "stop_door_klant")
                break

            if not user_input:
                continue

            messages.append({"role": "user", "content": user_input})
            lisa_text, is_done, cancel_reason, delivery_status = process_turn(
                client, messages, session_data, session_id, session_start
            )
            if lisa_text:
                print_lisa(lisa_text)

    except anthropic.APIError as exc:
        print(f"\n{C_SYS}API-fout: {exc}{C_RESET}")
        sys.exit(1)

    finally:
        duration = int((datetime.now() - session_start).total_seconds())
        print_session_summary(session_data, cancel_reason, duration, delivery_status)


if __name__ == "__main__":
    main()
