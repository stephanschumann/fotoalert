"""
FotoAlert Backend – FastAPI Hauptanwendung (Cache-First Architektur)

Startup-Ablauf:
  1. JSON-Cache laden (< 100ms)        → App sofort nutzbar
  2. Wetter-Overlay für T+0..T+3       → nur wenige API-Calls, ~5–10s
  3. Fertig

Hintergrund (täglich 05:30):
  precompute.py läuft als Subprocess → schreibt neue JSON-Caches → Server lädt nach

Endpoints:
  GET  /health                   Server-Status
  GET  /locations                Alle Locations
  GET  /locations/{id}           Einzelne Location
  GET  /opportunities            Kommende Foto-Chancen (14 Tage, mit Wetter)
  GET  /opportunities/today      Chancen für heute
  GET  /daily-briefing           Tages-Briefing (top 10)
  GET  /calendar                 Jahreskalender (365 Tage, nur Astronomie)
  POST /register-device          Push-Token registrieren
  POST /preview-alignment        Alignment-Vorschau für zwei GPS-Punkte (US-05)
  POST /refresh                  Manueller Refresh (startet precompute.py)
"""

from __future__ import annotations

import asyncio
import heapq  # BUG-113: sortierungserhaltender Kalender-Austausch je Standort
import json
import logging
import copy as _copy
import math
import subprocess
import sys
import uuid as _uuid
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException, BackgroundTasks, Body, Depends, Response, Request, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# US-120: Beispielbild-Upload — Verkleinerung, Kompression, EXIF-Ausrichtungskorrektur
import io as _io
from PIL import Image, ImageOps, UnidentifiedImageError

# US-66: .env laden, damit Login-Passwörter & Auth-Secret aus backend/.env kommen
# (python-dotenv ist in requirements; load_dotenv überschreibt bereits gesetzte Env-Vars nicht).
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

import auth  # US-66: Login/Token/Rollen (Option B)
import rate_limit  # TASK-86: Haeufigkeits-Bremse + Login-Lockout + Token-Validierung

from calculations.astronomy import (
    calculate_subject_angular_profile,
    find_precise_alignment_times,
    calculate_haversine_distance,        # BUG-98 AK9
    DEGENERATE_SUBJECT_DISTANCE_M,        # BUG-98 AK9
)
from calculations.weather import fetch_weather_forecast, fetch_aerosol_forecast, RED_SKY_AOD_THRESHOLD, CLOUD_MOOD_PROJECTION_DISTANCE_M, RED_CLOUDS_PROJECTION_DISTANCE_M, calculate_photo_weather_score, wmo_code_to_description, calculate_golden_cloud_score, should_generate_golden_clouds_event, should_generate_red_sky_event, should_generate_red_clouds_event
from calculations import weather_grib  # US-112: DWD ICON + MET Norway → weicher PNG-Overlay
from calculations import sightline as sightline_calc  # US-09: Sichtachsen-Check (Raycast)
from calculations.ortszeit import is_england  # US-138 AK18: England-Chancen bei der Feed-Kappung zuerst
from discover.geometry import destination_point  # US-131: Projektion Wolken-/Dunstabfrage entlang Sichtachse
from data.locations import (
    LOCATIONS, get_location_by_id, PhotoLocation, LocationCategory, coerce_category_value,
    COORD_FIELDS, TEXT_FIELDS, NUMERIC_FIELDS, LIST_FIELDS, CATEGORY_FIELDS, DIFFICULTY_FIELDS, GEBIET_FIELDS,
    PATCHABLE_LOCATION_FIELDS, RECOMPUTE_TRIGGER_FIELDS, OVERRIDE_RELOAD_FIELDS,
)
from data.store import LocationStore, compute_geo_hash
from data import backup
from data import aktiv_regel, cache_io  # US-141/BUG-118: zentrale Aktiv-Regel, sicheres Schreiben der Zwischenspeicher
from data import wetter_speicher  # BUG-117: Zwischenspeicher + Tagesstand der Wetterabrufe
from data import gebiet_zustand as gz, gebiete as _gebiete_uebernahme, regionen as _regionen  # US-141 Baustein 2: Gebiets-Schalter
from data import qa_azimuth, qa_focal, qa_description  # TASK-45/46/47: Auto-QA (Azimut, Beschreibung, Brennweite)
from data.elevation import provider as _elevation_provider  # US-09: Höhenprofil für Sichtachsen-Check
import observability  # US-38: Fehlerklassifizierer (Timeout/APIError/DataError/SubprocessError/Unknown)
from models.schemas import (
    CameraHintOut,
    DailyBriefingOut,
    HealthOut,
    JobStatus,
    LocationOut,
    OpportunityOut,
    SubsystemStatus,
)

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# TASK-95: BACKEND_API_SCHEMA_VERSION ist die Backend-/API-Schemaversion, NICHT die
# App-Release-Version. Die App-Release-Version wird unabhaengig davon in
# web/index.html (APP_VERSION) gepflegt und von release.sh gebumpt; Backend- und
# Frontend-Releases laufen nachweislich nicht synchron. Wer den /health-Endpoint
# oder die OpenAPI-Metadaten (title/description/version oben) als Nachweis fuer
# eine bestimmte App-Release-Version heranzieht, verwechselt beide Versionsbegriffe.
BACKEND_API_SCHEMA_VERSION = "2.0.0"

app = FastAPI(
    title="FotoAlert API",
    description="Intelligente Foto-Chancen",
    version=BACKEND_API_SCHEMA_VERSION,
)

# TASK-83: explizite Origin-Liste statt Wildcard — Voraussetzung für allow_credentials=True
# (Wildcard + Credentials ist per Fetch-Spec verboten, der Browser würde jede Cookie-Antwort
# verwerfen). Prod-Domain + lokaler Dev-Server, siehe deploy/setup_server.sh (DOMAIN).
_ALLOWED_ORIGINS = [
    "https://fotoalert.stephanschumann.com",
    "http://localhost:8000",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# TASK-86: Haeufigkeits-Bremsen + Login-Lockout (In-Memory, ein Serverprozess,
# siehe backend/rate_limit.py). Schwellen bewusst konservativ ueber normaler
# Einzelnutzung gewaehlt (Weg-Gate-Entscheidungen im Ticket bestaetigt).
_preview_alignment_limiter = rate_limit.SlidingWindowRateLimiter(max_calls=20, window_seconds=60)
_login_lockout = rate_limit.LoginLockout(max_failures=5, window_seconds=15 * 60)
_register_device_limiter = rate_limit.SlidingWindowRateLimiter(max_calls=10, window_seconds=60)
# US-137 (AK11): dieselbe Häufigkeits-Bremse wie bei /preview-alignment (20/60s) —
# /plan ist ebenfalls ein rechenintensiver, stateless On-Demand-Endpunkt.
_plan_limiter = rate_limit.SlidingWindowRateLimiter(max_calls=20, window_seconds=60)

# ---------------------------------------------------------------------------
# Cache-Pfade
# ---------------------------------------------------------------------------

_CACHE_DIR          = Path(__file__).parent / "data" / "cache"
_OPP_CACHE          = _CACHE_DIR / "opportunities.json"
_CAL_CACHE          = _CACHE_DIR / "calendar.json"
_ELEV_CACHE         = _CACHE_DIR / "elevations.json"
_DISCOVER_CACHE     = _CACHE_DIR / "discover.json"

# TASK-54: Festplatten-Cache für die Wetterkarten-PNGs (Option A, Weg-Gate
# Stephan 2026-08-16). Metadaten (bounds/hourly_times/sources/attribution/
# Bau-Zeitstempel) in einer JSON-Datei, die PNGs je Feld/Stunde als einzelne
# Dateien darunter — analog zum bestehenden `_load_caches()`/`_load_discover_
# cache()`-Muster, aber mit eigenem Unterordner statt einer einzigen JSON-Datei
# (die PNG-Bytes würden als Base64 ~33% größer, siehe Ticket-Option-B-Vergleich).
_WEATHER_MAP_CACHE_DIR  = _CACHE_DIR / "weather_map"
_WEATHER_MAP_CACHE_META = _WEATHER_MAP_CACHE_DIR / "meta.json"

# US-120: Beispielbild-Verzeichnis (Host-Upload pro Location, ein Bild, ersetzt beim erneuten Upload)
_IMAGE_DIR          = Path(__file__).parent / "data" / "location_images"
_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
_IMAGE_MAX_UPLOAD_BYTES = 1 * 1024 * 1024        # 1 MB: bis hier angenommen, automatisch komprimiert
_IMAGE_HARD_LIMIT_BYTES = 20 * 1024 * 1024       # 20 MB: darüber klare Ablehnung ohne Verarbeitung
_IMAGE_UPLOAD_CHUNK_BYTES = 1 * 1024 * 1024      # TASK-102: Chunk-Größe für Streaming-Größenprüfung beim Upload
_IMAGE_TARGET_BYTES     = 500 * 1024             # ~500 KB Zielgröße nach Kompression
_IMAGE_MAX_DIMENSION_PX = 2000                   # lange Kante nach Verkleinerung

# TASK-17: Zentraler SQLite-Store für nutzereditierbare Daten
_store = LocationStore()
# US-141 Baustein 2: die zentrale Regel „ist dieser Ort aktiv?“ liest den Zustand der Gebiets-Schalter
# bei JEDER Frage frisch aus dem Store (so wirkt ein Umschalten sofort überall).
gz.registriere_quelle(lambda: _store.load_area_states())


def _load_elevation_cache() -> None:
    """Lädt gecachte Geländehöhen und patcht alle Location-Objekte."""
    if not _ELEV_CACHE.exists():
        return
    try:
        elevations: dict = json.loads(_ELEV_CACHE.read_text(encoding="utf-8")).get("elevations", {})
        loc_map = {loc.id: loc for loc in LOCATIONS}
        patched = 0
        for loc_id, data in elevations.items():
            loc = loc_map.get(loc_id)
            if loc:
                loc.elevation_difference_m = data["elevation_difference_m"]
                patched += 1
        if patched:
            logger.info("Geländehöhen geladen: %d Locations aus elevations.json", patched)
    except Exception as exc:
        logger.warning("Fehler beim Laden von elevations.json: %s", exc)


def _load_custom_locations() -> None:
    """Lädt gespeicherte Custom-Locations aus SQLite und hängt sie an LOCATIONS.
    TASK-17: ersetzt JSON-basiertes Laden.
    Fallback: falls DB leer und JSON noch vorhanden, migriert automatisch.

    TASK-94: Kategorie wird ueber coerce_category_value() gelesen (statt direktem
    LocationCategory[...]-Zugriff) UND jeder Eintrag ist einzeln try/except-
    abgesichert -- ein einzelner beschaedigter Eintrag (z.B. aus einer Zeit vor
    BUG-84s Patch-Validierung) darf die uebrigen Eintraege im selben Batch nicht
    am Laden hindern. Spiegelt bewusst precompute.py:_load_custom_locations()
    (BUG-33-Referenzimplementierung fuer die Pro-Eintrag-Absicherung), damit
    Server-Prozess und Recompute-Subprozess denselben robusten Ladepfad nutzen.
    """
    try:
        entries = _store.load_all_custom()

        # Fallback: wenn DB leer ist und JSON noch vorhanden → automatisch migrieren
        if not entries:
            _json_file = Path(__file__).parent / "data" / "custom_locations.json"
            if _json_file.exists():
                import json as _json
                raw = _json.loads(_json_file.read_text(encoding="utf-8"))
                for e in raw:
                    _store.create_custom_if_not_exists(e)
                entries = _store.load_all_custom()
                if entries:
                    logger.info("Custom Locations auto-migriert aus JSON: %d Einträge", len(entries))
    except Exception as exc:
        logger.warning("Fehler beim Laden der Custom Locations: %s", exc)
        return

    ids_existing = {loc.id for loc in LOCATIONS}
    added = 0
    for e in entries:
        if e.get("id") in ids_existing:
            continue
        try:
            loc = PhotoLocation(
                id=e["id"], name=e["name"], description=e.get("description", ""),
                category=coerce_category_value(e.get("category", "SKYLINE")),
                observer_lat=e["observer_lat"], observer_lon=e["observer_lon"],
                subject_lat=e["subject_lat"], subject_lon=e["subject_lon"],
                subject_name=e.get("subject_name", ""), subject_height_m=e.get("subject_height_m", 0),
                subject_width_m=e.get("subject_width_m", 0), distance_m=e.get("distance_m", 0),
                focal_length_suggestions=e.get("focal_length_suggestions", []),
                special_notes=e.get("special_notes", ""), difficulty=e.get("difficulty", 1),
                observer_floor_height_m=float(e.get("observer_floor_height_m", 0.0)),
                land=e.get("land"), region=e.get("region"),   # US-141 (kommt sonst aus den Korrekturen)
                image_filename=e.get("image_filename"),
                image_focus_x=e.get("image_focus_x"),
                image_focus_y=e.get("image_focus_y"),
            )
            LOCATIONS.append(loc)
            ids_existing.add(loc.id)
            added += 1
        except Exception as exc:
            logger.warning("Custom Location '%s' übersprungen (%s)", e.get("id"), exc)
    if added:
        logger.info("Custom Locations geladen: %d Einträge aus SQLite", added)


def _save_custom_location(loc: PhotoLocation) -> None:
    """Persistiert eine neue Custom-Location in SQLite (TASK-17: ersetzt JSON-Write)."""
    _store.create_custom({
        "id": loc.id, "name": loc.name, "description": loc.description,
        "category": loc.category.name,
        "observer_lat": loc.observer_lat, "observer_lon": loc.observer_lon,
        "subject_lat": loc.subject_lat, "subject_lon": loc.subject_lon,
        "subject_name": loc.subject_name, "subject_height_m": loc.subject_height_m,
        "subject_width_m": loc.subject_width_m, "distance_m": loc.distance_m,
        "focal_length_suggestions": loc.focal_length_suggestions,
        "special_notes": loc.special_notes, "difficulty": loc.difficulty,
        "observer_floor_height_m": loc.observer_floor_height_m,
    })

async def _reverse_geocode(lat: float, lon: float) -> str:
    """Gibt einen kurzen Ortsnamen via Nominatim zurück (leer bei Fehler)."""
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={"format": "jsonv2", "lat": lat, "lon": lon, "zoom": 16},
                headers={"User-Agent": "FotoAlert/1.3 (personal)"},
                timeout=5.0,
            )
            data = r.json()
            addr = data.get("address", {})
            for key in ("suburb", "neighbourhood", "quarter", "village", "hamlet", "town", "city_district", "city"):
                if addr.get(key):
                    return addr[key]
            return data.get("name", "")
    except Exception as exc:
        logger.debug("Reverse Geocoding fehlgeschlagen: %s", exc)
        return ""


def _update_custom_location_file(loc_id: str, **fields) -> bool:
    """Aktualisiert Felder einer Custom-Location in SQLite (TASK-17: ersetzt JSON-Write)."""
    return _store.update_custom(loc_id, **fields)


# ---------------------------------------------------------------------------
# In-Memory State
# ---------------------------------------------------------------------------

# Flache Listen von dicts (aus JSON geladen, Wetter-Felder werden überschrieben)
_feed_cache:     list[dict] = []   # 14-Tage Feed
_calendar_cache: list[dict] = []   # 365-Tage Kalender
# BUG-114: Berechnungszeitpunkt ("computed_at") des Kalenders im Arbeitsspeicher —
# wird beim Laden bzw. Einzel-Austausch gesetzt, damit get_calendar() die große
# calendar.json nicht bei jedem Abruf erneut einlesen muss.
_calendar_computed_at: Optional[str] = None
_discover_cache: dict       = {}   # Scout-Tab (Mond-Alignment-Chancen)

_cache_loaded_at:   Optional[datetime] = None
_weather_updated_at: Optional[datetime] = None

# US-112: Wetter-Karten-Overlay (DWD ICON-D2/-EU + MET Norway → PNG je Stunde).
# Prozess-Cache: Metadaten (bounds, hourly_times, Quellen) + PNG-Bytes je Stunde
# pro Feld. Wird vom Hintergrund-Job gefüllt; /weather-map liefert Metadaten,
# /weather-map/png/{field}/{idx} die einzelnen Bilder. TTL via _weather_map_updated_at.
_weather_map_cache: Optional[dict] = None           # {bounds, hourly_times, sources, attribution, n_points}
_weather_map_png:   dict = {"cloud": [], "precip": []}  # Listen Optional[bytes] je Stunde
_weather_map_updated_at: Optional[datetime] = None
_weather_map_building: bool = False
_WEATHER_MAP_TTL = timedelta(hours=1)               # Modell-Overlay 1 h gültig
_precompute_running: bool = False
_recompute_pending:  set  = set()   # BUG-35: IDs mit laufendem/ausstehendem Recompute

# TASK-48: Single-Flight-Guard für den nächtlichen QA-Lauf (Azimut/Brennweite
# auto-verbessern). Analog zu _precompute_running; verhindert Doppelläufe und
# Überlappung mit dem großen Recompute.
_qa_pass_running: bool = False
# TASK-48: Drosselungs-Parameter (Pause zwischen Spots, Schutz externer Dienste).
_QA_PASS_THROTTLE_S: float = 1.0

# US-106 Teil 2: Scout-Volllauf nach Location-Änderung entprellt anstoßen.
_scout_running: bool = False              # Single-Flight-Guard (kein Doppellauf)
_scout_dirty:   bool = False             # Nachlauf-Flag (während Lauf erneut geändert)
_scout_debounce_task: Optional["asyncio.Task"] = None
_SCOUT_DEBOUNCE_S: float = 90.0          # Fenster für mehrere schnelle Edits (Zielzeit < 2–3 Min)

# Job-Status-Tracking (US-34, um "discover"+"error_class"/"spec" erweitert in US-38)
_job_status: dict = {
    "weather":  {"status": "idle", "last_run": None, "last_error": None, "duration_s": None, "error_class": None, "spec": None},
    "feed":     {"status": "idle", "last_run": None, "last_error": None, "duration_s": None, "error_class": None, "spec": None},
    "calendar": {"status": "idle", "last_run": None, "last_error": None, "duration_s": None, "error_class": None, "spec": None},
    "weather-map": {"status": "idle", "last_run": None, "last_error": None, "duration_s": None, "error_class": None, "spec": None},  # US-112
    "sightlines": {"status": "idle", "last_run": None, "last_error": None, "duration_s": None, "error_class": None, "spec": None},  # US-09
    "discover": {"status": "idle", "last_run": None, "last_error": None, "duration_s": None, "error_class": None, "spec": None},  # US-38
}

# US-38: Debounce für Alarm-Mails — pro Job der Zeitpunkt des letzten
# tatsächlich ausgelösten Alarms. Nur begrenzter Alarm pro Stunde, auch bei
# wiederholtem Fehlschlag in kurzer Folge (AK9). Der strukturierte
# logger.critical()-Log-Eintrag selbst ist NICHT debounced — nur der
# Mail-Versand.
_last_alert: dict = {}
_ALERT_DEBOUNCE = timedelta(hours=1)

# US-09: Single-Flight-Guard für den manuellen Sichtachsen-Refresh (analog zu
# _precompute_running/_qa_pass_running — verhindert parallele Läufe).
_sightline_refresh_running: bool = False

def _job_start(job: str) -> float:
    """Markiert Job als laufend, gibt Startzeit zurück."""
    import time as _time
    _job_status[job]["status"] = "running"
    _job_status[job]["last_error"] = None
    _job_status[job]["error_class"] = None
    _job_status[job]["spec"] = None
    return _time.monotonic()

def _record_job_run(
    job: str,
    status: str,
    duration_s: Optional[float],
    error_class: Optional[str],
    error_msg: Optional[str],
    spec_suggestion: Optional[str],
) -> None:
    """US-38: Schreibt einen Job-Lauf in die SQLite-`job_runs`-Tabelle.

    Edge Case (AK14): Schlägt der Insert selbst fehl (z.B. DB kurzzeitig
    gesperrt), bricht dadurch NICHT der eigentliche Job ab — nur ein
    logger.warning()-Fallback.
    """
    try:
        _store.insert_job_run(
            job=job,
            status=status,
            duration_s=duration_s,
            error_class=error_class,
            error_msg=error_msg,
            spec_suggestion=spec_suggestion,
        )
    except Exception as exc:
        logger.warning("US-38: job_runs-Insert fehlgeschlagen (Job='%s'): %s", job, exc)

def _job_done(job: str, t0: float) -> None:
    """Markiert Job als fertig."""
    import time as _time
    ts = datetime.now(timezone.utc).isoformat()
    duration_s = round(_time.monotonic() - t0, 1)
    _job_status[job]["status"] = "done"
    _job_status[job]["last_run"] = ts
    _job_status[job]["duration_s"] = duration_s
    _job_status[job]["last_error"] = None
    _job_status[job]["error_class"] = None
    _job_status[job]["spec"] = None

    # AK5: strukturierter Log-Eintrag je Job-Lauf (Zeitstempel, Jobname, Dauer, Status).
    logger.info(json.dumps({
        "event": "job_run", "job": job, "status": "done",
        "ts": ts, "duration_s": duration_s,
    }))
    _record_job_run(job, "done", duration_s, None, None, None)

def _maybe_alert(job: str, error_class: str, msg: str, spec: dict, now: Optional[datetime] = None) -> None:
    """US-38 (AK9): Sendet höchstens einen Alarm pro Stunde und Job.

    Bei genau 1h (60min) Abstand bleibt der Job noch debounced — erst ein
    Abstand STRIKT größer als eine Stunde löst einen erneuten Alarm aus
    (Implementation Spec Schritt 4: "now - _last_alert[job] > timedelta(hours=1)").

    `now` ist optional und dient ausschließlich Tests, die den Debounce-
    Grenzfall exakt bei 1h ohne echten Zeitverzug prüfen wollen (US-38
    Grenzfall-Test); alle regulären Aufrufer (z.B. `_job_error()`) lassen den
    Parameter weg und erhalten unverändert die aktuelle Uhrzeit.
    """
    now = now or datetime.now(timezone.utc)
    last = _last_alert.get(job)
    if last is not None and (now - last) <= _ALERT_DEBOUNCE:
        return
    _last_alert[job] = now
    _send_alert_email(job, error_class, msg, spec)

def _send_alert_email(job: str, error_class: str, msg: str, spec: dict) -> None:
    """US-38 Schritt 7: Optionaler E-Mail-Alarm, nur wenn FOTOALERT_ALERT_EMAIL
    gesetzt ist — sonst No-Op (AK10: Log-Eintrag funktioniert trotzdem normal
    weiter, kein Absturz). FOTOALERT_SMTP_PASS wird NIEMALS geloggt, auch nicht
    im Fehlerfall eines fehlgeschlagenen SMTP-Versands (deshalb hier eine
    generische Fehlermeldung ohne die ursprüngliche Exception-Message)."""
    alert_to = _os.getenv("FOTOALERT_ALERT_EMAIL")
    if not alert_to:
        return
    try:
        import smtplib
        from email.mime.text import MIMEText

        smtp_host = _os.getenv("FOTOALERT_SMTP_HOST", "localhost")
        smtp_port = int(_os.getenv("FOTOALERT_SMTP_PORT", "587"))
        smtp_user = _os.getenv("FOTOALERT_SMTP_USER")
        smtp_pass = _os.getenv("FOTOALERT_SMTP_PASS")

        body = (
            f"Job '{job}' fehlgeschlagen.\n\n"
            f"Fehlerklasse: {error_class}\n"
            f"Meldung: {msg}\n"
            f"Betroffene Dateien: {', '.join(spec.get('files', []))}\n"
            f"Vorschlag: {spec.get('suggestion', '')}\n"
        )
        mail = MIMEText(body, _charset="utf-8")
        mail["Subject"] = f"[FotoAlert] Job-Alarm: {job} ({error_class})"
        mail["From"] = smtp_user or alert_to
        mail["To"] = alert_to

        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as smtp:
            smtp.starttls()
            if smtp_user and smtp_pass:
                smtp.login(smtp_user, smtp_pass)
            smtp.send_message(mail)
        logger.info("US-38: Alarm-Mail versendet (Job='%s').", job)
    except Exception:
        # Bewusst OHNE Exception-Details geloggt — FOTOALERT_SMTP_PASS darf
        # unter keinen Umständen im Log landen, auch nicht indirekt über eine
        # SMTP-Fehlermeldung.
        logger.error("US-38: Alarm-Mail konnte nicht versendet werden (Job='%s').", job)

def _job_error(job: str, t0: float, msg: str) -> None:
    """Markiert Job als fehlgeschlagen, klassifiziert den Fehler (US-38),
    schreibt den Lauf in job_runs und löst einen (debounced) Alarm aus."""
    import time as _time
    error_class, affected_files, suggestion = observability.classify_error(msg)
    spec = {"files": affected_files, "suggestion": suggestion}
    ts = datetime.now(timezone.utc).isoformat()
    duration_s = round(_time.monotonic() - t0, 1)

    _job_status[job]["status"] = "error"
    _job_status[job]["last_run"] = ts
    _job_status[job]["duration_s"] = duration_s
    _job_status[job]["last_error"] = msg
    _job_status[job]["error_class"] = error_class
    _job_status[job]["spec"] = spec

    # AK5/AK6: strukturierter Log-Eintrag, IMMER (nicht debounced) — nur der
    # Alarm-Mailversand unten ist debounced (AK9).
    logger.critical(json.dumps({
        "event": "job_error", "job": job, "status": "error",
        "ts": ts, "duration_s": duration_s,
        "error_class": error_class, "error_msg": msg, "spec": spec,
    }))

    _record_job_run(job, "error", duration_s, error_class, msg, suggestion)
    _maybe_alert(job, error_class, msg, spec)

# Scheduler
scheduler = AsyncIOScheduler(timezone="Europe/Berlin")

# Test-/Sandbox-Modus (Test-Harness, PIPELINE.md Schritt 3): Wenn FOTOALERT_NO_BACKGROUND=1
# gesetzt ist, startet der App-Startup ohne Scheduler, Precompute und Netzwerk-Tasks.
# Damit lässt sich die App im Sandbox deterministisch und offline hochfahren (TestClient).
# Prod-Verhalten bleibt unverändert, solange das Flag nicht gesetzt ist.
import os as _os
_NO_BACKGROUND = _os.getenv("FOTOALERT_NO_BACKGROUND") == "1"


# ---------------------------------------------------------------------------
# Cache laden
# ---------------------------------------------------------------------------

def _backfill_coords(events: list[dict]) -> None:
    """Ergänzt subject_lat/lon aus LOCATIONS falls im Cache noch nicht vorhanden.

    US-09: Ergänzt zusätzlich sightline_status/-angle, falls der Cache aus einem
    Stand vor diesem Ticket geladen wird (Feld fehlt komplett im JSON) — sonst
    würde ein alter Cache-Eintrag ohne das Feld fälschlich als "nicht_geprueft"
    im Frontend interpretiert werden erst NACH dem nächsten Precompute-Lauf.
    """
    loc_map = {loc.id: loc for loc in LOCATIONS}
    for e in events:
        if "subject_lat" not in e:
            loc = loc_map.get(e.get("location_id", ""))
            if loc:
                e["subject_lat"] = loc.subject_lat
                e["subject_lon"] = loc.subject_lon
        if "sightline_status" not in e:
            loc = loc_map.get(e.get("location_id", ""))
            e["sightline_status"] = getattr(loc, "sightline_status", None) or "nicht_geprueft" if loc else "nicht_geprueft"
            e["sightline_angle_deg"] = getattr(loc, "sightline_angle_deg", None) if loc else None


# BUG-113: Übergabedatei zwischen precompute.py (Einzel-Kalenderlauf) und dem
# laufenden Server. Sie enthält ausschließlich die Kalender-Ereignisse des zuletzt
# einzeln nachgerechneten Standorts — genau eine Datei, die bei jedem Einzellauf
# überschrieben wird (kein Zuwachs je Standort). Der Server tauscht daraus nur
# diesen einen Standort im Arbeitsspeicher aus, statt die große calendar.json
# (aktuell ~1,1 GB) erneut komplett einzulesen.
_CAL_SINGLE_DELTA_NAME = "calendar_single_last.json"


def _geloeschte_ids() -> set:
    """BUG-118: Nummern aller Orte mit Lösch-Markierung (Tombstone). Die Frage „gelöscht?“
    beantwortet die zentrale Regel (data/aktiv_regel.py). Ist die Datenbank nicht lesbar, gilt
    „keine bekannt“ (Einlesen darf daran nicht scheitern)."""
    try:
        return aktiv_regel.geloeschte_ids(_store.load_all_overrides())
    except Exception as exc:
        logger.warning("Lösch-Markierungen nicht lesbar (%s) – Einlesen ohne Bereinigung", exc)
        return set()


# ---------------------------------------------------------------------------
# US-141 Baustein 2: pausierte Gebiete
# ---------------------------------------------------------------------------

# Wird bei jedem Umschalten (und Umhängen eines Orts) erhöht. Eine laufende Monatsberechnung
# merkt sich den Stand beim Start und speichert ihr Ergebnis nur, wenn er unverändert ist
# (sonst würde sie nach dem Leeren des Speichers einen alten Stand wieder auffüllen).
_gebiets_version = 0


def _pausierte_ort_ids(z: Optional[dict] = None) -> set:
    """Nummern aller Orte, deren Land oder Region ausgeschaltet ist (zentrale Regel, data/aktiv_regel.py)."""
    try:
        return gz.pausierte_ids(list(LOCATIONS), z)
    except Exception as exc:
        logger.warning("US-141: Gebiets-Zustand nicht lesbar (%s) – es gilt: nichts pausiert", exc)
        return set()


def _ohne_pausierte(termine: list, pausiert: Optional[set] = None) -> list:
    """Entfernt die Termine pausierter Orte (Gruppe B). Ohne pausierte Orte kommt dieselbe Liste zurück."""
    if pausiert is None:
        pausiert = _pausierte_ort_ids()
    if not pausiert:
        return termine
    return [e for e in termine if e.get("location_id") not in pausiert]


def _feed_datei_lesen() -> dict:
    """Liest die Feed-Datei (rund 30 MB) vollständig. Fehlt sie oder ist sie nicht lesbar, kommt ein leeres Wörterbuch
    zurück (bei unlesbarer Datei mit Warnung). Reine Lese-Arbeit ohne Zugriff auf den Speicher des Servers, deshalb
    darf sie in einem Hintergrund-Thread laufen (US-141 M2: nicht im Haupt-Thread der Ereignisschleife)."""
    if not _OPP_CACHE.exists():
        return {}
    try:
        daten = json.loads(_OPP_CACHE.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("US-141: Feed-Datei beim Einschalten nicht lesbar: %s", exc)
        return {}
    return daten if isinstance(daten, dict) else {}


def _feed_wieder_einlesen(ids: set, daten: Optional[dict] = None) -> int:
    """Holt die Feed-Termine wieder eingeschalteter Orte aus der Feed-Datei in den Speicher
    (nur diese Orte; Wetterwerte der übrigen Termine im Speicher bleiben unberührt).
    `daten`: schon (z. B. im Hintergrund-Thread) gelesener Inhalt der Feed-Datei; ohne Angabe wird sie hier gelesen.
    Gibt die Zahl der ergänzten Termine zurück."""
    global _feed_cache
    if not ids:
        return 0
    if daten is None:
        daten = _feed_datei_lesen()
    vorhanden = {e.get("id") for e in _feed_cache}
    neu = [e for e in daten.get("opportunities", [])
           if e.get("location_id") in ids and e.get("id") not in vorhanden]
    if neu:
        _backfill_coords(neu)
        _feed_cache = list(_feed_cache) + neu
    return len(neu)


def _nach_gebietsaenderung(vorher_pausiert: set, feed_daten: Optional[dict] = None) -> None:
    """Nach jedem Umschalten oder Umhängen: Speicher bereinigen, damit pausierte Chancen sofort
    verschwinden und eingeschaltete wieder da sind (Frage 22: bereits berechnete Chancen
    pausierter Gebiete verschwinden sofort). Der Kalender-Speicher (sehr groß) wird nicht
    angefasst, sondern beim Ausliefern gefiltert; der Monatsspeicher des Kalenders wird geleert.
    `feed_daten`: schon gelesener Inhalt der Feed-Datei (siehe `_schalte_gebiet`); ohne Angabe liest die Funktion
    die Datei bei Bedarf selbst."""
    global _gebiets_version, _feed_cache
    _gebiets_version += 1
    _ondemand_month_cache.clear()
    jetzt = _pausierte_ort_ids()
    _feed_cache = _ohne_pausierte(_feed_cache, jetzt)
    wieder_aktiv = set(vorher_pausiert) - jetzt
    if wieder_aktiv:
        n = _feed_wieder_einlesen(wieder_aktiv, feed_daten)
        logger.info("US-141: %d Orte wieder aktiv, %d Feed-Termine aus der Datei übernommen", len(wieder_aktiv), n)


def _entdecken_sichtbar(ergebnisse: list) -> list:
    """Scout-Ergebnisse (Entdecken): ein Ergebnis wird ausgeblendet, wenn es zu Orten gehört
    (Motiv innerhalb des Zusammenlege-Radius), die ALLE pausiert sind. Gehört es zu keinem Ort
    oder zu mindestens einem aktiven, bleibt es."""
    pausiert = _pausierte_ort_ids()
    if not pausiert or not ergebnisse:
        return ergebnisse
    kandidaten = [(l.id, l.subject_lat, l.subject_lon) for l in LOCATIONS
                  if getattr(l, "subject_lat", None) is not None and getattr(l, "subject_lon", None) is not None]
    gemerkt: dict = {}
    sichtbar = []
    for o in ergebnisse:
        la, lo = o.get("subject_lat"), o.get("subject_lon")
        if la is None or lo is None:
            sichtbar.append(o)
            continue
        key = (round(float(la), 5), round(float(lo), 5))
        if key not in gemerkt:
            ids = [i for (i, sla, slo) in kandidaten
                   if abs(sla - la) < 0.01 and abs(slo - lo) < 0.02
                   and calculate_haversine_distance(sla, slo, la, lo) < 200.0]
            gemerkt[key] = (not ids) or any(i not in pausiert for i in ids)
        if gemerkt[key]:
            sichtbar.append(o)
    return sichtbar


def _load_feed_cache() -> bool:
    """BUG-113: Lädt NUR den (kleinen) Feed-Cache opportunities.json.

    Aus `_load_caches()` herausgelöst, damit die Nacharbeit nach dem Speichern
    eines Standorts den Feed auffrischen kann, ohne dafür die sehr große
    calendar.json mitzulesen.

    BUG-118: Termine gelöschter Orte (Lösch-Markierung) werden beim Einlesen
    aussortiert — auch wenn eine Vorberechnung sie noch in die Datei geschrieben hat.

    BUG-119: Die Feed-Datei enthält nie Wetter. Früher setzte das Neuladen deshalb alle Wetterwerte zurück, bis
    der nächste Wetterlauf fertig war (zu hohe Werte, Tage verschwanden aus dem Feed). Jetzt wird das zuletzt
    gespeicherte Wetter (Zwischenspeicher auf der Platte, ohne Netzabruf) auf der NEUEN Liste aufgelegt, danach
    werden die Besonderen Ereignisse neu erzeugt — und erst dann ersetzt die fertige Liste den alten Stand. So
    sieht eine gleichzeitige Feed-Abfrage nie einen Zwischenstand ohne Wetter. Der Auslöser (Start,
    Vorberechnung, Einzel-Ort, Sichtachsen) kommt über `_feed_ausloeser_var` und dient nur dem Log.
    """
    global _feed_cache

    if _OPP_CACHE.exists():
        try:
            data = json.loads(_OPP_CACHE.read_text(encoding="utf-8"))
            termine = data.get("opportunities", [])
            geloescht = _geloeschte_ids()
            if geloescht:
                termine = [e for e in termine if e.get("location_id") not in geloescht]
            # US-141: Termine pausierter Orte werden nicht in den Speicher übernommen (Gruppe B).
            termine = _ohne_pausierte(termine)
            _backfill_coords(termine)
            # BUG-119: gespeichertes Wetter auf der neuen Liste auflegen, BEVOR sie den alten Stand ersetzt.
            # Ein Fehler hier darf das Einlesen nie scheitern lassen: dann gilt der Zustand wie früher (ohne Wetter).
            try:
                aufgelegt = _gespeichertes_wetter_auflegen(termine, _feed_ausloeser_var.get())
                if aufgelegt:
                    termine = _cloud_mood_events_neu_erzeugen(termine)
            except Exception as exc:
                logger.warning("BUG-119: Gespeichertes Wetter konnte nicht aufgelegt werden (%s) – Feed ohne Wetter bis zum Wetterlauf", exc)
            _feed_cache = termine
            logger.info("Feed-Cache geladen: %d Events (berechnet: %s)",
                        len(_feed_cache), data.get("computed_at", "?")[:16])
            return True
        except Exception as e:
            logger.error("Fehler beim Laden von opportunities.json: %s", e)
    else:
        logger.warning("opportunities.json nicht gefunden – Cache leer")
    return False


def _load_calendar_cache() -> None:
    """BUG-113: Lädt NUR den Kalender-Cache calendar.json (Vollaufnahme).

    Aus `_load_caches()` herausgelöst. Dieser Weg liest die gesamte Datei in
    einem einzigen `json.loads()`-Aufruf und hält dabei den Python-Sperr-
    mechanismus (GIL) über die volle Lesezeit — er bleibt deshalb den Stellen
    vorbehalten, an denen der Server ohnehin niemandem antwortet (Serverstart)
    bzw. an denen der komplette Kalender neu berechnet wurde (Volllauf,
    Kalenderlauf). Der manuelle Sichtachsen-Check lädt ihn seit TASK-106 nicht
    mehr neu. Die Einzel-Neuberechnung nach dem Speichern
    nutzt stattdessen `_apply_calendar_delta()`.
    """
    global _calendar_cache, _calendar_computed_at

    if _CAL_CACHE.exists():
        try:
            data = json.loads(_CAL_CACHE.read_text(encoding="utf-8"))
            _calendar_cache = data.get("events", [])
            # BUG-118: Kalender-Termine gelöschter Orte nicht übernehmen (siehe _load_feed_cache).
            geloescht = _geloeschte_ids()
            if geloescht:
                _calendar_cache = [e for e in _calendar_cache if e.get("location_id") not in geloescht]
            # BUG-114: Zeitpunkt nur zusammen mit erfolgreich geladenen Einträgen
            # übernehmen (fehlt er in der Datei → None). Scheitert das Laden, bleiben
            # Einträge UND Zeitpunkt auf dem zuletzt bekannten Stand.
            _calendar_computed_at = data.get("computed_at")
            logger.info("Kalender-Cache geladen: %d Events", len(_calendar_cache))
        except Exception as e:
            logger.error("Fehler beim Laden von calendar.json: %s", e)


def _calendar_sort_key(e: dict) -> tuple:
    """BUG-113: Sortierschlüssel des Kalenders — identisch zu der Reihenfolge,
    die precompute.py in calendar.json schreibt (shoot_time aufsteigend,
    overall_score absteigend)."""
    try:
        score = float(e.get("overall_score") or 0.0)
    except (TypeError, ValueError):
        score = 0.0
    return (e.get("shoot_time", ""), -score)


def _swap_calendar_events(loc_id: str, neue_events: list) -> int:
    """BUG-113: Tauscht im Arbeitsspeicher die Kalender-Ereignisse genau eines
    Standorts aus, ohne die große calendar.json erneut einzulesen.

    Bewusst als reine Python-Schleife (Listen-Komprehension + `heapq.merge`)
    formuliert statt als ein einziger C-Aufruf: so gibt ein Worker-Thread den
    GIL regelmäßig ab und der Server bleibt währenddessen antwortbereit — genau
    das, was ein `json.loads()` über die ganze Datei NICHT tut (BUG-113 AK3).
    Die Sortierung bleibt dabei erhalten.
    """
    return _swap_calendar_events_many([loc_id], neue_events)


async def _apply_calendar_delta(loc_id: str, min_mtime: float = 0.0) -> bool:
    """BUG-113 (Weg B, Schritt 2): Übernimmt das Ergebnis einer Einzel-Kalender-
    berechnung in den laufenden Server, ohne die große calendar.json komplett
    neu einzulesen.

    Vorher las `_recompute_one()` dafür die ganze Datei neu (`_load_caches()`) —
    ein einziger `json.loads()`-Aufruf, der den Server über die gesamte Lesezeit
    anhielt (gemessen 1,3–1,7 s bei 150–200 MB, hochgerechnet ~7 s bei 1,1 GB).
    Jetzt liest der Server nur die kleine Übergabedatei dieses einen Standorts.

    `min_mtime` schützt davor, eine ältere Übergabedatei eines früheren Laufs
    anzuwenden (Aufrufer setzt den Startzeitpunkt des Kalenderlaufs ein).

    Fehlt die Übergabedatei, ist sie veraltet oder gehört sie zu einem anderen
    Standort, bleibt der Kalender im Arbeitsspeicher unverändert — bewusst:
    ein Vollneuladen an dieser Stelle würde genau die Blockade zurückholen, die
    dieses Ticket beseitigt. Der nächste Volllauf bzw. Serverstart liest den
    Kalender ohnehin wieder vollständig ein.
    """
    global _calendar_computed_at

    pfad = _CAL_CACHE.parent / _CAL_SINGLE_DELTA_NAME
    try:
        if not pfad.exists():
            logger.warning("BUG-113: Kalender-Übergabedatei %s fehlt – Kalender im "
                           "Arbeitsspeicher bleibt für %s unverändert.", pfad.name, loc_id)
            return False
        if min_mtime and pfad.stat().st_mtime < min_mtime:
            logger.warning("BUG-113: Kalender-Übergabedatei %s ist älter als der gerade "
                           "gelaufene Kalenderlauf – für %s ignoriert.", pfad.name, loc_id)
            return False

        def _lesen() -> dict:
            return json.loads(pfad.read_text(encoding="utf-8"))

        data = await asyncio.to_thread(_lesen)
        if data.get("location_id") != loc_id:
            logger.warning("BUG-113: Kalender-Übergabedatei gehört zu '%s', erwartet '%s' – "
                           "ignoriert.", data.get("location_id"), loc_id)
            return False

        if not _calendar_cache:
            # BUG-113 Nachbesserung (gate-auditor 2026-09-19, Punkt 2): Ist der
            # Kalender im Arbeitsspeicher leer (z. B. weil das Einlesen beim
            # Serverstart scheiterte), würde der Austausch danach NUR die Termine
            # dieses einen Standorts enthalten und trotzdem "ok" melden — alle
            # übrigen Standorte fehlten stillschweigend. Stattdessen einmalig den
            # Voll-Ladeweg nehmen: precompute.py hat calendar.json in diesem Lauf
            # bereits vollständig (inkl. dieses Standorts) geschrieben, das
            # Ergebnis ist also korrekt und heilt den leeren Zustand. Bewusst in
            # Kauf genommen: dieser seltene Fehlerpfad kann — wie der Serverstart —
            # den Server für die Einlesezeit anhalten (json.loads hält den GIL);
            # der Normalfall (Kalender geladen) bleibt der kleine Austausch.
            logger.warning("BUG-113: Kalender im Arbeitsspeicher ist leer – statt des "
                           "Austauschs für %s wird calendar.json vollständig neu geladen.",
                           loc_id)
            await asyncio.to_thread(_load_calendar_cache)
            if not _calendar_cache:
                logger.error("BUG-113: Kalender nach Vollneuladen weiterhin leer – "
                             "Austausch für %s nicht angewendet.", loc_id)
                return False
            logger.info("BUG-113: Kalender vollständig neu geladen (%d Events gesamt).",
                        len(_calendar_cache))
            return True

        anzahl = await asyncio.to_thread(_swap_calendar_events, loc_id, data.get("events", []))
        # BUG-114: Berechnungszeitpunkt aus der Übergabedatei übernehmen (derselbe
        # Wert, den der Einzellauf in calendar.json schreibt). Fehlt er dort, bleibt
        # der zuletzt bekannte Zeitpunkt stehen.
        if data.get("computed_at"):
            _calendar_computed_at = data["computed_at"]
        logger.info("BUG-113: Kalender für %s ausgetauscht (%d Events dieses Standorts, "
                    "%d gesamt) – ohne Vollneuladen der Kalenderdatei.",
                    loc_id, anzahl, len(_calendar_cache))
        return True
    except Exception as e:
        logger.error("BUG-113: Kalender-Austausch für %s fehlgeschlagen: %s", loc_id, e)
        return False


def _swap_calendar_events_many(ids, neue_events: list) -> int:
    """US-141 (Kalender beim Einschalten): wie _swap_calendar_events, aber für mehrere Orte in einem Schritt —
    die Termine dieser Orte im Arbeitsspeicher werden ersetzt, alle anderen bleiben, die Sortierung bleibt erhalten."""
    global _calendar_cache

    ids = set(ids)
    rest = [e for e in _calendar_cache if e.get("location_id") not in ids]
    neu = sorted(neue_events, key=_calendar_sort_key)
    _calendar_cache = list(heapq.merge(rest, neu, key=_calendar_sort_key))
    return len(neu)


_CAL_NACHLADEN_POSTFACH_NAME = "calendar_nachladen_last.jsonl"


def _kalender_postfach_lesen(pfad: Path, pid) -> tuple:
    """Liest das Postfach des Nachlade-Prozesses Zeile für Zeile (jede Zeile ist ein Ort; so hält kein einzelnes
    Einlesen den Server an). Gibt (Kopfzeile, {Ort: [Termine]}) zurück; gehört die Datei zu einem anderen Prozess
    (veraltet), wird ein Fehler geworfen."""
    with open(pfad, "r", encoding="utf-8") as f:
        kopf = json.loads(f.readline())
        if pid is not None and kopf.get("pid") != pid:
            raise ValueError("Postfach gehört zu Prozess %s, erwartet %s" % (kopf.get("pid"), pid))
        je_ort: dict = {}
        for zeile in f:
            zeile = zeile.strip()
            if not zeile:
                continue
            eintrag = json.loads(zeile)
            je_ort[eintrag["location_id"]] = eintrag.get("events", [])
    return kopf, je_ort


async def _apply_calendar_nachladen(ids, pid) -> bool:
    """US-141 (Kalender beim Einschalten): übernimmt die vom Nachlade-Prozess in calendar.json eingemischten
    Kalendereinträge in den Arbeitsspeicher, ohne die große Datei neu einzulesen (Postfach, siehe
    precompute._schreibe_kalender_postfach). Ist der Kalender im Arbeitsspeicher leer, wird bewusst NICHT die ganze
    Datei geladen (das hielte den Server an): der nächste Start liest sie ohnehin vollständig ein."""
    global _calendar_computed_at
    pfad = _CAL_CACHE.parent / _CAL_NACHLADEN_POSTFACH_NAME
    ids = set(ids)
    try:
        if not pfad.exists():
            logger.warning("US-141: Kalender-Postfach %s fehlt – Kalender im Arbeitsspeicher bleibt unverändert.", pfad.name)
            return False
        kopf, je_ort = await asyncio.to_thread(_kalender_postfach_lesen, pfad, pid)
        je_ort = {i: ev for i, ev in je_ort.items() if i in ids}
        if not _calendar_cache:
            logger.info("US-141: Kalender im Arbeitsspeicher ist leer – die eingemischten Orte erscheinen nach dem nächsten Start.")
            return False
        alle = [e for ev in je_ort.values() for e in ev]
        anzahl = await asyncio.to_thread(_swap_calendar_events_many, je_ort.keys(), alle)
        if kopf.get("computed_at"):
            _calendar_computed_at = kopf["computed_at"]
        logger.info("US-141: Kalender für %d nachgeladene Orte übernommen (%d Termine, %d gesamt) – ohne Vollneuladen.",
                    len(je_ort), anzahl, len(_calendar_cache))
        return True
    except Exception as exc:
        logger.error("US-141: Kalender-Postfach nicht übernommen: %s", exc)
        return False


def _load_caches() -> bool:
    """
    Lädt die vorberechneten JSON-Caches von Disk.
    Gibt True zurück wenn mindestens der Feed-Cache gefunden wurde.

    BUG-113: Der Rumpf steckt jetzt in `_load_feed_cache()` und
    `_load_calendar_cache()`. Diese Funktion bleibt der Voll-Ladeweg
    (Serverstart, Volllauf) und ist damit unverändert in ihrem Verhalten.
    TASK-106: Der manuelle Sichtachsen-Check nutzt sie nicht mehr, sondern lädt
    nur `_load_feed_cache()` im Nebenstrang.
    """
    global _cache_loaded_at

    found = _load_feed_cache()
    _load_calendar_cache()

    _cache_loaded_at = datetime.now(timezone.utc)

    # US-106: Pending NICHT mehr hier freigeben.
    # Früher (BUG-35) wurde eine ID aus _recompute_pending entfernt, sobald sie
    # nach dem Feed-Write im Feed-Cache auftauchte — also BEVOR das Wetter für
    # die Location nachgeladen war. Dadurch verschwand das "wird aktualisiert"-
    # Banner zu früh (lügendes Banner). Die Freigabe passiert jetzt erst in
    # _finalize_pending(), wenn Feed UND Wetter für die Location stehen.

    return found


def _load_discover_cache() -> None:
    """Lädt Scout-Cache (discover.json) von Disk falls vorhanden."""
    global _discover_cache
    if not _DISCOVER_CACHE.exists():
        return
    try:
        _discover_cache = json.loads(_DISCOVER_CACHE.read_text(encoding="utf-8"))
        logger.info("Scout-Cache geladen: %d Chancen (berechnet: %s)",
                    _discover_cache.get("count", 0),
                    str(_discover_cache.get("generated_at", "?"))[:16])
    except Exception as e:
        logger.error("Fehler beim Laden von discover.json: %s", e)


def _load_weather_map_cache_from_disk() -> bool:
    """TASK-54 (AK1/AK2/AK4): Lädt den zuletzt persistierten Wetterkarten-Cache
    von Disk beim Start, analog zu `_load_caches()`/`_load_discover_cache()`.

    Füllt `_weather_map_cache`/`_weather_map_png`/`_weather_map_updated_at` mit
    dem zuletzt erfolgreich gebauten Stand, falls eine gültige Ablage existiert
    (AK1: sofortige Anzeige nach Neustart, ohne auf den nächsten Hintergrund-Bau
    zu warten). Gibt es noch keine Ablage (frischer Server, AK2) oder ist sie
    beschädigt/unvollständig/unlesbar (AK4), bleiben die Modul-Globals
    unverändert (None/leer) — der Server verhält sich dann exakt wie ohne
    Disk-Cache, kein Absturz, nur ein Log-Hinweis im Fehlerfall. Ein einzelnes
    fehlendes PNG (z.B. durch einen Absturz mitten im vorherigen Schreibvorgang)
    lässt nur diese eine Stunde als `None` erscheinen (identisch zum bestehenden
    Lücken-Verhalten des Prozess-Caches selbst) statt die gesamte Ablage zu
    verwerfen.
    """
    global _weather_map_cache, _weather_map_png, _weather_map_updated_at

    if not _WEATHER_MAP_CACHE_META.exists():
        logger.info("TASK-54 Kein Wetterkarten-Disk-Cache vorhanden — Ist-Zustand (leer bis zum ersten Bau).")
        return False

    try:
        meta = json.loads(_WEATHER_MAP_CACHE_META.read_text(encoding="utf-8"))
        field_counts = meta.get("field_counts", {})

        png_data: dict = {}
        for field in ("cloud", "precip"):
            n = int(field_counts.get(field, 0))
            field_dir = _WEATHER_MAP_CACHE_DIR / field
            frames: list = []
            for idx in range(n):
                path = field_dir / f"{idx}.png"
                frames.append(path.read_bytes() if path.exists() else None)
            png_data[field] = frames

        updated_at_raw = meta.get("updated_at")
        updated_at = datetime.fromisoformat(updated_at_raw) if updated_at_raw else None

        _weather_map_cache = {
            "bounds": meta["bounds"],
            "hourly_times": meta["hourly_times"],
            "sources": meta["sources"],
            "n_points": meta.get("n_points", 0),
            "attribution": meta["attribution"],
            "attribution_url": meta["attribution_url"],
        }
        _weather_map_png = png_data
        _weather_map_updated_at = updated_at
        logger.info("TASK-54 Wetterkarten-Cache von Disk geladen (Bau: %s)", updated_at_raw or "?")
        return True
    except Exception as e:
        logger.warning("TASK-54 Wetterkarten-Disk-Cache konnte nicht geladen werden "
                        "(beschädigt/unvollständig?) — Server startet wie ohne Cache: %s", e)
        return False


async def _refresh_discover() -> None:
    """
    Führt die Scout-Pipeline (Volllauf) aus und aktualisiert _discover_cache.

    US-106 Teil 2: Single-Flight + Dirty-Nachlauf. Der Scout existiert NUR als
    Volllauf (keine location_id-Unterstützung). Damit eine Location-Änderung den
    Scout zeitnah aktualisiert, ohne bei mehreren schnellen Edits mehrere teure
    parallele Läufe zu starten:
      - läuft bereits ein Scout-Lauf → nur das Dirty-Flag setzen (Nachlauf),
        statt einen zweiten Lauf parallel zu starten;
      - nach jedem Lauf wird geprüft, ob währenddessen etwas dirty wurde, und
        genau EIN Nachlauf gemacht.
    """
    global _discover_cache, _scout_running, _scout_dirty
    from discover.pipeline import refresh_discover_cache

    if _scout_running:
        # Single-Flight: kein zweiter paralleler Volllauf. Nachlauf vormerken.
        _scout_dirty = True
        logger.info("Scout-Pipeline läuft bereits – Nachlauf vorgemerkt (dirty).")
        return

    _scout_running = True
    # US-38: Job-Status-Tracking für den Scout-/Discover-Job (vorher unsichtbar
    # in /health und /job-status). Ein einzelner _job_start/_job_done/_job_error-
    # Zyklus deckt den gesamten Aufruf ab, auch wenn intern per Dirty-Flag mehrere
    # Pipeline-Pässe laufen — von außen ist das EIN "discover"-Lauf.
    t0 = _job_start("discover")
    last_error: Optional[str] = None
    try:
        while True:
            _scout_dirty = False
            try:
                logger.info("Scout-Pipeline startet (Volllauf)...")
                await refresh_discover_cache(_DISCOVER_CACHE)
                _load_discover_cache()
                last_error = None
            except Exception as e:
                logger.error("Scout-Pipeline fehlgeschlagen: %s", e)
                last_error = str(e)
            _wetter_scout_buchen()      # BUG-117: Scout-Verbrauch auf den Tagesstand beim Wetterdienst buchen
            # US-106: Wurde während des Laufs erneut eine Änderung gemeldet → genau
            # ein Nachlauf, dann fertig.
            if not _scout_dirty:
                break
            logger.info("Scout-Pipeline: Dirty-Flag gesetzt → genau ein Nachlauf.")
    finally:
        _scout_running = False
        if last_error is not None:
            _job_error("discover", t0, last_error)
        else:
            _job_done("discover", t0)


def _trigger_discover_debounced() -> None:
    """
    US-106 Teil 2: Entprellter Trigger für den Scout-Volllauf nach einer
    Location-Änderung. Mehrere schnelle Edits werden zu EINEM Lauf zusammengefasst
    (Debounce-Fenster _SCOUT_DEBOUNCE_S). Der eigentliche Lauf ist durch
    _refresh_discover Single-Flight-geschützt.
    """
    global _scout_debounce_task, _scout_dirty
    if _NO_BACKGROUND:
        return

    # Läuft gerade ein Scout-Lauf, reicht das Dirty-Flag (Nachlauf nach Lauf-Ende).
    if _scout_running:
        _scout_dirty = True
        logger.info("Scout-Trigger während laufendem Lauf → dirty (Nachlauf).")
        return

    # Bestehenden Debounce-Timer zurücksetzen (Edits zusammenfassen).
    if _scout_debounce_task and not _scout_debounce_task.done():
        _scout_debounce_task.cancel()

    async def _delayed() -> None:
        try:
            await asyncio.sleep(_SCOUT_DEBOUNCE_S)
        except asyncio.CancelledError:
            return
        await _refresh_discover()

    _scout_debounce_task = asyncio.create_task(_delayed())
    logger.info("Scout-Refresh in %.0fs angestoßen (debounced).", _SCOUT_DEBOUNCE_S)


# ---------------------------------------------------------------------------
# Wetter-Overlay
# ---------------------------------------------------------------------------

def _apply_weather_to_event(
    e: dict,
    forecast: object,
    now_utc: datetime,
    cutoff: datetime,
    aerosol_forecast: object = None,
    sun_dir_forecast: object = None,
    antisolar_dir_forecast: object = None,
    red_clouds_dir_forecast: object = None,
) -> bool:
    """
    US-106: Wetter-Anwendung für GENAU EIN Feed-Event (DRY-Helfer für Voll- und
    Single-Overlay). Setzt zusätzlich e["weather_status"]:
      - "none": Event außerhalb T+3 → planmäßig kein Wetter (nicht "lädt ewig").
      - "ok":   echtes Wetter aufgespielt.
    Bei "none" und fehlendem Forecast bleibt weather_status unverändert "lädt"
    (kein Status → Frontend zeigt "wird nachgeladen", solange Location pending ist).
    Gibt True zurück, wenn echtes Wetter ("ok") gesetzt wurde.

    US-130: aerosol_forecast ist optional (Default None), repräsentiert seit US-131 den
    Dunstwert am GEGENRICHTUNGS-/Antisolar-projizierten Punkt (nicht mehr am
    Fotografen-Standort) — fehlt er (Aerosol-Abruf nicht verfügbar/fehlgeschlagen, AK-5),
    bleibt weather_details["aerosol_optical_depth"] None und should_generate_red_sky_event()
    fällt sauber auf den reinen Wolken-Check zurück, ohne dass diese Funktion hier einen
    Fehler wirft.

    US-131 (Option B, Weg-Gate 2026-07-13): sun_dir_forecast/antisolar_dir_forecast sind
    optional (Default None) — Wetter-Forecasts an den beiden entlang der Sichtachse
    projizierten Punkten (Sonnenrichtung bzw. Gegenrichtung/Antisolarpunkt, jeweils
    CLOUD_MOOD_PROJECTION_DISTANCE_M hinter dem Motiv). Daraus werden zwei GETRENNTE
    golden_cloud_score/cl/cm-Werte berechnet (entkoppelt die bisher geteilte Berechnung,
    Pre-Mortem Szenario 2): e["golden_cloud_score_sun_dir"]/e["cl_sun_dir"]/e["cm_sun_dir"]
    füttert künftig GOLDEN_CLOUDS, e["golden_cloud_score_antisolar_dir"]/
    e["cl_antisolar_dir"]/e["cm_antisolar_dir"] füttert künftig RED_SKY. Schlägt einer der
    beiden Fetches fehl (Forecast None oder kein Datenpunkt), bleibt das jeweilige Tripel
    None — kein Fallback auf den Fotografen-Standort-Wert (AK-11).

    Der bestehende e["golden_cloud_score"] (Fotografen-Standort, aus `forecast`/`w_at`)
    bleibt UNVERÄNDERT bestehen — er wird weiterhin für den weather_score-Bonus (unten)
    und für das bestehende, von diesem Ticket nicht berührte US-07-Wolkenstimmungs-Filter
    im Frontend (`o.golden_cloud_score`) benötigt (AK-2: allgemeine Wetteranzeige bleibt
    am Fotografen-Standort verankert).

    BUG-108: red_clouds_dir_forecast ist optional (Default None) — Wetter-Forecast am
    EINEN für RED_CLOUDS projizierten Punkt (Sonnenrichtung/celestial_azimuth,
    RED_CLOUDS_PROJECTION_DISTANCE_M = 100 km hinter dem Motiv, eigenständig von
    sun_dir_forecast/antisolar_dir_forecast — andere Distanz, anderer Azimut). Liefert
    e["ch_red_clouds_dir"]/e["cl_red_clouds_dir"]; bleiben None, wenn der Fetch fehlschlägt
    oder das Event kein qualifizierendes Blaue-Stunde-Event ist — kein Fallback auf
    weather_details/Fotografen-Standort (Weg-Gate-Entscheidung 2026-08-23).
    """
    shoot_dt = datetime.fromisoformat(e["shoot_time"])
    if shoot_dt > cutoff or shoot_dt < now_utc - timedelta(hours=1):
        # Außerhalb T+3: planmäßig kein Wetter (Forecast reicht nur ~7 Tage).
        e["weather_score"]  = 0.0
        e["overall_score"]  = e["astronomy_score"]
        e["weather_status"] = "none"
        return False

    if not forecast:
        return False

    w_at = forecast.get_at(shoot_dt)
    if not w_at:
        return False

    w_score, gcs = _weather_score_with_golden_bonus(e.get("event_type", ""), w_at)

    e["weather_score"]     = round(w_score, 3)
    e["overall_score"]     = round(e["astronomy_score"] * 0.65 + w_score * 0.35, 3)
    e["golden_cloud_score"] = round(gcs, 3) if gcs is not None else None
    e["weather_description"] = wmo_code_to_description(w_at.weather_code) if hasattr(w_at, "weather_code") else ""
    e["weather_details"] = _build_weather_details_dict(w_at, aerosol_forecast, shoot_dt)

    # US-131 (AK-8/9/11): entkoppelte Wolkenwerte GOLDEN_CLOUDS/RED_SKY — je eigener
    # Forecast-Parameter, keine geteilten Zwischenvariablen (Pre-Mortem TASK-76).
    # BUG-108: _directional_cloud_values() gibt seit diesem Ticket zusaetzlich ch
    # zurueck (4-Tupel) — hier fuer GOLDEN_CLOUDS/RED_SKY unveraendert ignoriert.
    gcs_sun_dir, cl_sun_dir, cm_sun_dir, _ch_sun_dir = _directional_cloud_values(sun_dir_forecast, shoot_dt)
    gcs_antisolar_dir, cl_antisolar_dir, cm_antisolar_dir, _ch_antisolar_dir = _directional_cloud_values(antisolar_dir_forecast, shoot_dt)

    e["golden_cloud_score_sun_dir"] = gcs_sun_dir
    e["cl_sun_dir"] = cl_sun_dir
    e["cm_sun_dir"] = cm_sun_dir
    e["golden_cloud_score_antisolar_dir"] = gcs_antisolar_dir
    e["cl_antisolar_dir"] = cl_antisolar_dir
    e["cm_antisolar_dir"] = cm_antisolar_dir

    # BUG-108: RED_CLOUDS-Wolkenwerte (ch/cl) vom eigenen, unabhaengigen
    # Projektionspunkt (Sonnenrichtung/celestial_azimuth, 100 km) — kein Fallback auf
    # den Fotografen-Standort-Wert, wenn red_clouds_dir_forecast None ist (Fetch
    # fehlgeschlagen ODER kein qualifizierendes Blaue-Stunde-Event).
    _gcs_red_clouds_dir, cl_red_clouds_dir, _cm_red_clouds_dir, ch_red_clouds_dir = _directional_cloud_values(
        red_clouds_dir_forecast, shoot_dt
    )
    e["ch_red_clouds_dir"] = ch_red_clouds_dir
    e["cl_red_clouds_dir"] = cl_red_clouds_dir

    e["weather_status"] = "ok"
    return True


def _weather_score_with_golden_bonus(event_type: str, w_at) -> tuple:
    """
    TASK-76 (aus _apply_weather_to_event extrahiert): Foto-Wetter-Score plus
    optionaler Golden-Cloud-Score-Bonus für die Goldene Stunde (Fotografen-
    Standort-Werte aus `w_at`) — unverändert von den Sonnenrichtungs-/
    Gegenrichtungs-Werten aus _directional_cloud_values().

    US-07: Bonus auf weather_score wenn gcs >= 0.7 (+5 Pp, gedeckelt bei 1.0).
    Nur +5 (nicht +10) wegen Cirrus-Doppelbewertung mit calculate_photo_weather_score.
    gcs bleibt None außerhalb der Goldenen Stunde.

    Gibt zurück: (w_score, gcs)
    """
    w_score = calculate_photo_weather_score(w_at)
    if event_type in _GOLDEN_HOUR_TYPES:
        gcs = calculate_golden_cloud_score(
            w_at.cloud_cover_low_pct,
            w_at.cloud_cover_mid_pct,
            w_at.cloud_cover_high_pct,
        )
        if gcs >= 0.7:
            w_score = min(1.0, w_score + 0.05)
    else:
        gcs = None
    return w_score, gcs


def _build_weather_details_dict(w_at, aerosol_forecast: object, shoot_dt: datetime) -> dict:
    """
    TASK-76 (aus _apply_weather_to_event extrahiert): Baut das weather_details-Dict
    für ein Event (Fotografen-Standort-Wetterwerte aus `w_at`) inkl.
    aerosol_optical_depth.

    US-130: Aerosol-Optische-Dicke (Dunst-Signal) — None wenn kein Abruf/kein
    Datenpunkt verfügbar (AK-5, kein Fehler dadurch). US-131: seit Option B am
    Gegenrichtungs-/Antisolar-projizierten Punkt abgefragt (`aerosol_forecast`),
    nicht mehr am Fotografen-Standort.
    """
    details = {
        "temperature_c":        round(w_at.temperature_c, 1),
        "precipitation_prob_pct": round(w_at.precipitation_prob_pct),
        "precipitation_mm":     round(w_at.precipitation_mm, 1),
        "cloud_cover_pct":      round(w_at.cloud_cover_pct),
        "cloud_cover_low_pct":  round(w_at.cloud_cover_low_pct),
        "cloud_cover_mid_pct":  round(w_at.cloud_cover_mid_pct),
        "cloud_cover_high_pct": round(w_at.cloud_cover_high_pct),
        "wind_speed_kmh":       round(w_at.wind_speed_kmh),
        "wind_direction_deg":   round(w_at.wind_direction_deg),
        "visibility_m":         round(w_at.visibility_m),
    }
    aod_value = None
    if aerosol_forecast is not None:
        a_at = aerosol_forecast.get_at(shoot_dt)
        if a_at is not None and a_at.aerosol_optical_depth is not None:
            aod_value = round(a_at.aerosol_optical_depth, 3)
    details["aerosol_optical_depth"] = aod_value
    return details


def _directional_cloud_values(dir_forecast: object, shoot_dt: datetime) -> tuple:
    """
    TASK-76 (aus _apply_weather_to_event extrahiert): Berechnet
    (golden_cloud_score, cl, cm) für EINEN projizierten Punkt (Sonnenrichtung ODER
    Gegenrichtung/Antisolarpunkt) — für beide Richtungen separat mit jeweils
    eigenem `dir_forecast`-Parameter aufgerufen (US-131 AK-11: keine geteilten
    Zwischenvariablen zwischen den beiden Aufrufen, siehe Pre-Mortem TASK-76).

    BUG-108: Gibt zusätzlich cloud_cover_high_pct (ch) als viertes Tupel-Element
    zurück — wird von RED_CLOUDS benötigt (should_generate_red_clouds_event()
    braucht ch, das hier zuvor nicht extrahiert wurde). Die beiden bestehenden
    GOLDEN_CLOUDS-/RED_SKY-Aufrufer ignorieren den vierten Wert unverändert
    (kein Verhaltensunterschied für diese beiden Typen, s. test_us131.py).

    Gibt (None, None, None, None) zurück, wenn kein Forecast vorhanden ist oder
    kein Datenpunkt zum Aufnahmezeitpunkt existiert — kein Fallback auf einen
    anderen Wert.
    """
    if dir_forecast is None:
        return None, None, None, None
    w = dir_forecast.get_at(shoot_dt)
    if w is None:
        return None, None, None, None
    gcs = calculate_golden_cloud_score(
        w.cloud_cover_low_pct, w.cloud_cover_mid_pct, w.cloud_cover_high_pct,
    )
    return (
        round(gcs, 3), round(w.cloud_cover_low_pct), round(w.cloud_cover_mid_pct),
        round(w.cloud_cover_high_pct),
    )


_GOLDEN_HOUR_TYPES = {"Goldene Stunde Morgen", "Goldene Stunde Abend"}
_BLUE_HOUR_TYPES = {"Blaue Stunde Morgen", "Blaue Stunde"}
"""US-132: Blaue-Stunde-Event-Typen, aus denen RED_CLOUDS-Events erzeugt werden
können (Sonne bereits unter dem Horizont) — Pendant zu _GOLDEN_HOUR_TYPES."""

PROJECTED_POINT_CACHE_PRECISION = 2
"""BUG-104 (Option A, 2026-08-09): Rundungsgenauigkeit (Nachkommastellen) für die
Cache-Keys der richtungsspezifischen Projektionspunkte (sun_dir/antisolar_dir/aerosol)
in _plan_weather_fetch_tasks() UND _lookup_projected_forecasts() — beide Stellen
MÜSSEN denselben Wert verwenden, sonst greift der Fetch beim Lookup ins Leere (Plan
und Lookup laufen auseinander). Von 3 auf 2 Dezimalstellen vergröbert: Bei 3
Nachkommastellen dedupliziert _plan_weather_fetch_tasks() die projizierten Punkte kaum
(bis zu 6x mehr Einzel-Tasks pro Location als die 1x pro Location deduplizierten
regulären Wetter-Fetches), was bei ~315-319 Locations zu 1176-1580 Einzel-Requests
führt und das harte WEATHER_OVERLAY_MAX_TOTAL_SECONDS-Zeitbudget (BUG-99) sprengt,
bevor die direktionalen Werte je gesetzt werden (live bestätigt, BUG-104 AK1: alle
golden_cloud_score_sun_dir/_antisolar_dir blieben null). 2 Dezimalstellen bedeuten
einen Rundungsfehler von maximal ±0.005° je Achse (≈0.79 km Worst-Case-Versatz am
Äquator) — deutlich unter der AK8-Toleranz von <2 km."""


def _projected_point_cache_key(lat: float, lon: float) -> str:
    """BUG-104 (Refactor, 2026-08-10): Gemeinsamer Helfer für den auf
    PROJECTED_POINT_CACHE_PRECISION Nachkommastellen gerundeten Cache-Key
    eines projizierten Punkts — von _plan_weather_fetch_tasks() (Planung)
    UND _lookup_projected_forecasts() (Lookup) verwendet, damit beide
    Stellen strukturell nicht mehr auseinanderlaufen können (der
    BUG-104-Kernfehlermodus). Reine Formatierung, keine Verhaltensänderung
    gegenüber der vorherigen, an beiden Stellen wiederholten Inline-Bildung.
    """
    return f"{lat:.{PROJECTED_POINT_CACHE_PRECISION}f},{lon:.{PROJECTED_POINT_CACHE_PRECISION}f}"


def _cloud_mood_projection_points(e):
    """
    US-131 (Option B, Weg-Gate 2026-07-13): Berechnet die beiden entlang der Sichtachse
    projizierten Punkte, an denen Wolken-/Dunstwerte statt am Fotografen-Standort
    abgefragt werden — Sonnenrichtung (füttert GOLDEN_CLOUDS) und Gegenrichtung/
    Antisolarpunkt (füttert RED_SKY), jeweils CLOUD_MOOD_PROJECTION_DISTANCE_M (30 km)
    hinter dem Motiv (subject_lat/subject_lon als Ursprung, destination_point()
    unverändert aus discover.geometry wiederverwendet).

    Gemeinsamer Helfer für _fetch_weather_and_aerosol() (Cronlauf, _weather_overlay())
    und _weather_overlay_single() (Fast-Path) — beide Pfade rufen exakt diese Funktion
    auf, damit sie für dieselbe Location/denselben Event-Zeitpunkt denselben
    projizierten Punkt berechnen (AK-4/AK-10, TASK-73-Analog, Pre-Mortem Szenario 3).

    Gibt None zurück, wenn das Event kein qualifizierendes Goldene-Stunde-Event ist
    oder subject_lat/subject_lon/subject_azimuth/sunrise_azimuth/sunset_azimuth fehlen
    (AK-6: kein Fehler, die Projektion wird in diesem Fall gar nicht erst berechnet).

    Gibt bei Erfolg zurück: ((sun_dir_lat, sun_dir_lon), (antisolar_dir_lat, antisolar_dir_lon))
    """
    if e.get("event_type") not in _GOLDEN_HOUR_TYPES:
        return None

    subject_lat = e.get("subject_lat")
    subject_lon = e.get("subject_lon")
    subject_az = e.get("subject_azimuth")
    if subject_lat is None or subject_lon is None or subject_az is None:
        return None

    # Sonnen-Azimut: Morgen → sunrise_azimuth, Abend → sunset_azimuth
    if e.get("event_type") == "Goldene Stunde Morgen":
        sun_az = e.get("sunrise_azimuth")
    else:
        sun_az = e.get("sunset_azimuth")
    if sun_az is None:
        return None

    antisolar_az = (sun_az + 180) % 360
    sun_dir_point = destination_point(subject_lat, subject_lon, sun_az, CLOUD_MOOD_PROJECTION_DISTANCE_M)
    antisolar_dir_point = destination_point(subject_lat, subject_lon, antisolar_az, CLOUD_MOOD_PROJECTION_DISTANCE_M)
    return sun_dir_point, antisolar_dir_point


def _red_clouds_projection_point(e):
    """
    BUG-108: Berechnet den EINEN entlang der Sichtachse projizierten Punkt, an dem
    Wolkendaten für RED_CLOUDS ("Rote Wolken") statt am Fotografen-Standort abgefragt
    werden — Sonnenrichtung (celestial_azimuth, Blaue-Stunde-Sonnenposition),
    RED_CLOUDS_PROJECTION_DISTANCE_M (100 km) hinter dem Motiv.

    Bewusst KEIN gemeinsamer Task mit _cloud_mood_projection_points(): GOLDEN_CLOUDS/
    RED_SKY projizieren mit sunrise_azimuth/sunset_azimuth, RED_CLOUDS braucht dagegen
    celestial_azimuth (ein zeitlich anderer Azimut, da die Sonne zur Blauen Stunde
    bereits unter dem Horizont steht) — ein gemeinsamer Task wäre laut BUG-108-Analyse
    nicht automatisch korrekt gewesen.

    Gemeinsamer Helfer für _plan_weather_fetch_tasks()/_lookup_red_clouds_forecast()
    (Cronlauf, _weather_overlay()) und _weather_overlay_single() (Fast-Path) — beide
    Pfade rufen exakt diese Funktion auf, damit sie für dieselbe Location/denselben
    Event-Zeitpunkt denselben projizierten Punkt berechnen (analog AK-4/AK-10-
    Konsistenzmuster aus US-131).

    Gibt None zurück, wenn das Event kein qualifizierendes Blaue-Stunde-Event ist
    oder subject_lat/subject_lon/subject_azimuth/celestial_azimuth fehlen (kein
    Fehler — die Projektion wird in diesem Fall gar nicht erst berechnet, analog
    AK-6 aus US-131).

    Gibt bei Erfolg (lat, lon) zurück.
    """
    if e.get("event_type") not in _BLUE_HOUR_TYPES:
        return None

    subject_lat = e.get("subject_lat")
    subject_lon = e.get("subject_lon")
    subject_az = e.get("subject_azimuth")
    if subject_lat is None or subject_lon is None or subject_az is None:
        return None

    # BUG-108: Sonnen-Azimut zur Blauen Stunde — celestial_azimuth, NICHT
    # sunrise_azimuth/sunset_azimuth (das sind GOLDEN_CLOUDS-Felder eines zeitlich
    # anderen Sonnenstands, s. Docstring oben).
    sun_az = e.get("celestial_azimuth")
    if sun_az is None:
        return None

    return destination_point(subject_lat, subject_lon, sun_az, RED_CLOUDS_PROJECTION_DISTANCE_M)


def _lookup_projected_forecasts(e, sun_dir_forecasts, antisolar_dir_forecasts, aerosol_forecasts):
    """
    US-131 (Refactor-Check 2026-07-14): gemeinsamer Helfer für _weather_overlay() und
    _weather_overlay_single() — beide schlugen bislang identisch (Copy-Paste) den
    projizierten Sonnenrichtungs-/Gegenrichtungspunkt eines Events in den bereits über
    _fetch_weather_and_aerosol() abgerufenen Forecast-Dicts nach. Reines Nachschlagen,
    keine Verhaltensänderung (AK-4/AK-10 bleiben durch den gemeinsamen Helfer erhalten).

    Gibt (sun_fc, anti_fc, aero_fc) zurück; alle drei None, wenn das Event kein
    qualifizierendes Goldene-Stunde-Event ist (_cloud_mood_projection_points() gibt
    dann None zurück) oder der jeweilige Fetch fehlgeschlagen ist.
    """
    proj = _cloud_mood_projection_points(e)
    if proj is None:
        return None, None, None
    (sun_lat, sun_lon), (anti_lat, anti_lon) = proj
    sun_key = _projected_point_cache_key(sun_lat, sun_lon)
    anti_key = _projected_point_cache_key(anti_lat, anti_lon)
    sun_fc = sun_dir_forecasts.get(sun_key)
    anti_fc = antisolar_dir_forecasts.get(anti_key)
    aero_fc = aerosol_forecasts.get(anti_key)
    return sun_fc, anti_fc, aero_fc


def _red_clouds_grid_key(lat: float, lon: float) -> str:
    """BUG-117 (Weg-Gate 2026-10-18, Stephan: Rote-Wolken-Punkte dürfen gröber werden, Schrittweite 0,05 Grad):
    Schlüssel, unter dem ein Rote-Wolken-Punkt zusammengefasst wird: Rasterzelle der Größe
    WEATHER_RED_CLOUDS_GRID_STEP_DEG (ganzzahlige Zellnummern, keine Fließkomma-Randfehler). Zwei Termine in
    derselben Zelle teilen sich EINEN Abruf; abgefragt wird (wie bisher) die Koordinate des ersten Termins der
    Zelle, der Versatz ist also höchstens eine Zellendiagonale (gemessen an der lokalen Kopie: höchstens 4,5 km
    bei 0,05 Grad).
    NUR für Rote Wolken: Ortswetter, Sonnenrichtung, Gegenrichtung und Luftdunst bleiben bei
    _projected_point_cache_key(). Planung und Nachschlagen MÜSSEN beide diese Funktion benutzen (BUG-104-Muster)."""
    step = WEATHER_RED_CLOUDS_GRID_STEP_DEG
    return f"rc:{int(round(lat / step))},{int(round(lon / step))}"


def _lookup_red_clouds_forecast(e, red_clouds_dir_forecasts):
    """
    BUG-108: Analog zu _lookup_projected_forecasts(), aber für den EINEN
    RED_CLOUDS-Projektionspunkt (_red_clouds_projection_point()) — gemeinsamer
    Helfer für _weather_overlay() und _weather_overlay_single(), reines
    Nachschlagen im bereits über _fetch_weather_and_aerosol() abgerufenen
    Forecast-Dict.

    Gibt None zurück, wenn das Event kein qualifizierendes Blaue-Stunde-Event ist
    (_red_clouds_projection_point() gibt dann None zurück) oder der Fetch für
    diesen Punkt fehlgeschlagen ist — kein Fallback (BUG-108 Weg-Gate-Entscheidung
    2026-08-23).
    """
    point = _red_clouds_projection_point(e)
    if point is None:
        return None
    lat, lon = point
    key = _red_clouds_grid_key(lat, lon)   # BUG-117: gröberes Raster nur für Rote Wolken
    return red_clouds_dir_forecasts.get(key)


def _cloud_mood_inputs(e):
    """
    TASK-74/US-131: Prüft Eligibility eines Events für Cloud-Mood-Generierung (US-109)
    und extrahiert die Eingangswerte für die RED_SKY-Prüfung (GOLDEN_CLOUDS liest seine
    Eingangswerte seit US-131 direkt in _build_golden_clouds_event, s.u.).
    Gibt None zurück, wenn das Event nicht eligible ist (kein Goldene-Stunde-Event,
    kein echtes Wetter-Overlay oder fehlende Wetterdetails).

    US-131 (Option B): liest den entkoppelten, in Gegenrichtung/Antisolarpunkt
    projizierten Wolkenwert (golden_cloud_score_antisolar_dir/cl_antisolar_dir/
    cm_antisolar_dir) statt des bisherigen, am Fotografen-Standort geteilten
    golden_cloud_score/cl/cm. Anders als zuvor wird NICHT mehr auf "gcs is None"
    gegated — schlägt der Fetch am Gegenrichtungspunkt fehl, bleibt
    golden_cloud_score_antisolar_dir None und _build_red_sky_event() gibt dafür
    selbst None zurück (AK-11, kein Absturz).

    Gibt bei Eligibility das Tupel (gcs, wd, cl, cm, aod, sun_az, subject_az) zurück
    — gcs/cl/cm beziehen sich jetzt auf den Antisolar-/Gegenrichtungspunkt (RED_SKY).
    """
    if e.get("event_type") not in _GOLDEN_HOUR_TYPES:
        return None
    if e.get("weather_status") != "ok":
        return None

    wd = e.get("weather_details")
    if not wd:
        return None

    gcs = e.get("golden_cloud_score_antisolar_dir")  # US-131: Gegenrichtung statt Fotografen-Standort
    cl = e.get("cl_antisolar_dir")
    cm = e.get("cm_antisolar_dir")
    aod = wd.get("aerosol_optical_depth")  # US-130/US-131: None wenn nicht verfügbar (AK-5)

    # Sonnen-Azimut: Morgen → sunrise_azimuth, Abend → sunset_azimuth
    if e.get("event_type") == "Goldene Stunde Morgen":
        sun_az = e.get("sunrise_azimuth")
    else:
        sun_az = e.get("sunset_azimuth")

    subject_az = e.get("subject_azimuth")

    return gcs, wd, cl, cm, aod, sun_az, subject_az


def _build_opportunity_title(event_type_label: str, location_id) -> str:
    """
    BUG-94: Zentraler, für ALLE Chancenarten-Builder verbindlicher Baustein zur
    Titel-Bildung -- ersetzt das früher pro Builder hartcodierte Titel-Literal
    (Ursache von BUG-94: drei Wolkenstimmungs-Builder duplizierten denselben Fehler,
    kein Motiv-/Ortsbezug im Titel). Ein Chancenart-Builder liefert ab jetzt nur noch
    Event-Typ-Label + location_id, NICHT mehr den fertigen Titel-String -- diese
    Funktion baut daraus den Titel nach dem etablierten Muster "{Event-Typ} über
    {Motiv}" (analog zum Mond-Alignment-Muster, calculations/opportunity.py Z. 519).

    Architektur-Pflicht (BUG-94, Weg-Gate 2026-07-31): JEDER Builder für eine neue
    oder bestehende Chancenart MUSS new_event["title"] über diese Funktion setzen,
    niemals über einen eigenen Literal-String. Der Konsistenz-Wächter-Test
    (backend/tests/test_bug-94.py) durchsucht main.py automatisch nach allen
    Funktionen im Namensmuster `_build_*_event`, die new_event["title"] setzen, und
    lässt die Suite rot laufen, falls ein (auch künftig neu hinzugefügter) Builder
    diese Funktion nicht verwendet bzw. weiterhin einen Literal-String zuweist --
    ohne dass dafür manuell ein neuer Einzeltest ergänzt werden muss.

    Fallback (Pre-Mortem/AK Edge Case): kein Location-Treffer für location_id oder
    Location ohne subject_name -> bisheriger reiner Event-Typ-Titel statt
    "... über None"/"... über undefined".
    """
    location = get_location_by_id(location_id) if location_id else None
    subject_name = getattr(location, "subject_name", None) if location else None
    if not subject_name:
        # BUG-95: Diagnose-Logging NUR im Fallback-Zweig (kein Logging bei jedem
        # normalen Aufruf, sonst zu viel Rauschen) — Location-Kennung + Event-Typ auf
        # INFO-Level, damit ein künftiger Einzelfall (leerer Motivname zur Laufzeit) in
        # Minuten statt tagelanger Recherche geklärt werden kann.
        logger.info(
            "BUG-95 Diagnose: kein Motivname für Titel-Fallback (location_id=%s, event_type=%s)",
            location_id, event_type_label,
        )
        return event_type_label
    return f"{event_type_label} über {subject_name}"


def _build_golden_clouds_event(e):
    """
    TASK-74 (aus _generate_cloud_mood_events extrahiert): Baut das GOLDEN_CLOUDS-
    Event-Dict (AK-1, AK-12), oder gibt None zurück wenn die Bedingung nicht erfüllt ist.

    US-131 (Option B, AK-8): nutzt den in Sonnenrichtung projizierten
    golden_cloud_score_sun_dir statt des bisherigen, am Fotografen-Standort geteilten
    golden_cloud_score. Fehlt er (Fetch fehlgeschlagen/nicht berechnet), gibt es analog
    zum bestehenden sun_az/subject_az-Guard kein GOLDEN_CLOUDS-Event (AK-11).
    """
    gcs = e.get("golden_cloud_score_sun_dir")  # US-131: Sonnenrichtung statt Fotografen-Standort
    if e.get("event_type") == "Goldene Stunde Morgen":
        sun_az = e.get("sunrise_azimuth")
    else:
        sun_az = e.get("sunset_azimuth")
    subject_az = e.get("subject_azimuth")

    if gcs is None or sun_az is None or subject_az is None:
        return None
    if not should_generate_golden_clouds_event(gcs, sun_az, subject_az):
        return None

    new_event = _copy.deepcopy(e)
    new_event["id"] = "gc_" + _uuid.uuid4().hex[:12]
    new_event["event_type"] = "Goldene Wolken"
    new_event["title"] = _build_opportunity_title(new_event["event_type"], e.get("location_id"))
    new_event["description"] = (
        "Die Sonne geht in Motivrichtung auf oder unter und trifft auf "
        "Wolkenschichten, die das Licht warm-golden einfärben. "
        "Ideal für dramatische Himmelsstimmungen direkt über dem Motiv."
    )
    new_event["alert_priority"] = 2
    return new_event


def _build_red_sky_event(e, aod, cl, cm, sun_az, subject_az):
    """
    TASK-74 (aus _generate_cloud_mood_events extrahiert): Baut das RED_SKY-Event-Dict
    inkl. US-130-Text-Verzweigung (AK-4, US-113: Sichtachsen-Filter, US-130:
    ODER-Verknüpfung mit Aerosol-/Dunst-Signal) — unabhängig von GOLDEN_CLOUDS.
    Gibt None zurück wenn die Bedingung nicht erfüllt ist.

    US-131 (Option B, AK-9): gcs/cl/cm (via _cloud_mood_inputs übergeben) und aod
    stammen jetzt vom Gegenrichtungs-/Antisolarpunkt (getrennt von der
    GOLDEN_CLOUDS-Sonnenrichtungsprojektion, Entkopplung Pre-Mortem Szenario 2).
    gcs=None (Fetch fehlgeschlagen) → kein RED_SKY-Event (AK-11, kein Absturz — cl/cm
    stammen aus derselben Quelle wie gcs und sind dann ebenfalls None).
    """
    gcs = e.get("golden_cloud_score_antisolar_dir")  # US-131: Gegenrichtung statt Fotografen-Standort
    if gcs is None:
        return None
    if not should_generate_red_sky_event(gcs, cl, cm, sun_az, subject_az, aerosol_optical_depth=aod):
        return None

    new_event = _copy.deepcopy(e)
    new_event["id"] = "rs_" + _uuid.uuid4().hex[:12]
    new_event["event_type"] = "Himmelsröte"
    new_event["title"] = _build_opportunity_title(new_event["event_type"], e.get("location_id"))
    # US-130 AK-2: Dunst nur dann als Auslöser benennen, wenn die Wolkenbedingung
    # selbst NICHT ausgereicht hätte (sonst bleibt der bisherige Wolken-Text
    # unverändert — Regression/Rule 3, Wolkenbedingung hat immer Vorrang im Text).
    aerosol_war_ausloeser = (
        aod is not None
        and aod >= RED_SKY_AOD_THRESHOLD
        and (cl + cm) < 60
    )
    if aerosol_war_ausloeser:
        new_event["description"] = (
            "Die Sonne geht auf oder unter, und am Himmel gegenüber der Sonne — in "
            "Motivrichtung — sorgt ein hoher Dunst-/Aerosolanteil in der Atmosphäre "
            "(Gegendämmerung) für eine intensive rot-orange Einfärbung — auch ohne "
            "ausreichende Wolkendecke. Ideal für dramatische Himmelsstimmungen direkt "
            "über dem Motiv."
        )
    else:
        new_event["description"] = (
            "Die Sonne geht auf oder unter, und am Himmel gegenüber der Sonne — in "
            "Motivrichtung — trifft das gestreute Licht (Gegendämmerung) auf tiefe und "
            "mittlere Wolkenschichten, die intensiv rot-orange eingefärbt werden. Ideal "
            "für dramatische Himmelsstimmungen direkt über dem Motiv."
        )
    new_event["alert_priority"] = 2
    return new_event


def _red_clouds_inputs(e):
    """
    US-132/BUG-108: Prüft Eligibility eines Events für RED_CLOUDS-Generierung und
    extrahiert die Eingangswerte. Gibt None zurück, wenn das Event nicht eligible
    ist (kein Blaue-Stunde-Event, kein echtes Wetter-Overlay, fehlende
    Wetterdetails).

    BUG-108: ch/cl stammen jetzt vom eigenständigen RED_CLOUDS-Projektionspunkt
    (_red_clouds_projection_point(), Sonnenrichtung/celestial_azimuth,
    RED_CLOUDS_PROJECTION_DISTANCE_M = 100 km) statt wie zuvor aus
    weather_details (Fotografen-Standort). Schlägt der Fetch am projizierten Punkt
    fehl oder ist das Event kein qualifizierendes Blaue-Stunde-Event, bleiben
    ch_red_clouds_dir/cl_red_clouds_dir None — kein Fallback auf den
    Fotografen-Standort-Wert (Weg-Gate-Entscheidung 2026-08-23, konsistent zum
    AK-11-Muster von GOLDEN_CLOUDS/RED_SKY aus US-131). Das allgemein angezeigte
    Wetter am eigenen Standort (weather_details) bleibt davon unberührt (AK-Rule 3).

    Gibt bei Eligibility das Tupel (ch, cl, sun_alt, sun_az, subject_az) zurück
    (ch/cl können dabei None sein, s.o. — die Prüfung dafür liegt in
    _build_red_clouds_event()).
    """
    if e.get("event_type") not in _BLUE_HOUR_TYPES:
        return None
    if e.get("weather_status") != "ok":
        return None

    wd = e.get("weather_details")
    if not wd:
        return None

    ch = e.get("ch_red_clouds_dir")  # BUG-108: RED_CLOUDS-Projektionspunkt statt Fotografen-Standort
    cl = e.get("cl_red_clouds_dir")

    # US-132/Pre-Mortem Szenario 2: Sonnenazimut/-höhe kommen aus celestial_azimuth/
    # celestial_altitude (opportunity.py-Ergänzung Blaue-Stunde-Block Morgen+Abend),
    # NICHT aus sunrise_azimuth/sunset_azimuth (das sind GOLDEN_CLOUDS-Felder).
    sun_alt = e.get("celestial_altitude")
    sun_az = e.get("celestial_azimuth")
    subject_az = e.get("subject_azimuth")

    return ch, cl, sun_alt, sun_az, subject_az


def _build_red_clouds_event(e, ch, cl, sun_alt, sun_az, subject_az):
    """
    US-132: Baut das RED_CLOUDS-Event-Dict ("Rote Wolken"), oder gibt None zurück
    wenn die Bedingung nicht erfüllt ist (siehe BACKLOG.md US-132 Rules 1-4).

    Pre-Mortem Szenario 1: sun_altitude wird explizit geprüft (nicht nur über den
    Event-Typ-Namen abgeleitet) — should_generate_red_clouds_event() macht diesen
    Check selbst hart (sun_altitude >= 0 → False), zusätzlich zur Eligibility-Prüfung
    über _BLUE_HOUR_TYPES.

    BUG-108: ch/cl werden hier zusätzlich explizit auf None geprüft (Fetch am
    RED_CLOUDS-Projektionspunkt fehlgeschlagen) — should_generate_red_clouds_event()
    selbst bleibt unverändert (Pre-Mortem Szenario 4) und erwartet float, kein
    Optional; der Guard hier verhindert sowohl einen TypeError beim Vergleich als
    auch einen stillen Fallback (kein Kandidat statt Absturz oder falscher Wert).
    """
    if sun_alt is None or sun_az is None or subject_az is None or ch is None or cl is None:
        return None
    if not should_generate_red_clouds_event(
        sun_altitude=sun_alt, ch=ch, cl=cl, sun_azimuth=sun_az, subject_azimuth=subject_az
    ):
        return None

    new_event = _copy.deepcopy(e)
    new_event["id"] = "rc_" + _uuid.uuid4().hex[:12]
    new_event["event_type"] = "Rote Wolken"
    new_event["title"] = _build_opportunity_title(new_event["event_type"], e.get("location_id"))
    new_event["description"] = (
        "Die Sonne steht bereits unter dem Horizont, doch hohe Wolken (Cirrus) in "
        "Motivrichtung werden noch direkt angestrahlt und färben sich kräftig "
        "rot-purpurn. Anders als Himmelsröte (Blick gegenüber der Sonne) liegt der "
        "Blick hier in Sonnenrichtung — wie bei Goldener Stunde, nur nachdem die "
        "Sonne bereits untergegangen ist."
    )
    new_event["alert_priority"] = 2
    return new_event


def _generate_cloud_mood_events(feed_cache):
    """
    US-109/US-132: Erzeugt GOLDEN_CLOUDS-, RED_SKY- und RED_CLOUDS-Events aus
    Goldene-Stunde- bzw. Blaue-Stunde-Events mit echtem Wetter-Overlay
    (weather_status == "ok").

    Gibt ein Tupel zurück:
      - neue_events: Liste neuer Event-Dicts (Goldene Wolken / Himmelsröte /
        Rote Wolken)
      - zu_entfernende_ids: Set von Event-IDs der unterdrückten Goldene-Stunde-Events
        (AK-10: wenn GOLDEN_CLOUDS erzeugt wird, fliegt das Original raus). Das
        "Blaue Stunde"-Original wird bei RED_CLOUDS bewusst NICHT unterdrückt —
        analog zu RED_SKY, das ebenfalls additiv zur Goldene-Stunde-Karte auftritt.
    """
    neue_events = []
    zu_entfernende_ids = set()

    for e in feed_cache:
        inputs = _cloud_mood_inputs(e)
        if inputs is not None:
            gcs, wd, cl, cm, aod, sun_az, subject_az = inputs

            # GOLDEN_CLOUDS prüfen (AK-1, AK-12)
            golden_event = _build_golden_clouds_event(e)
            if golden_event is not None:
                neue_events.append(golden_event)
                # AK-10: Original-Goldene-Stunde-Karte unterdrücken
                zu_entfernende_ids.add(e["id"])

            # RED_SKY prüfen — unabhängig von GOLDEN_CLOUDS
            red_sky_event = _build_red_sky_event(e, aod, cl, cm, sun_az, subject_az)
            if red_sky_event is not None:
                neue_events.append(red_sky_event)
            continue

        # US-132: Blaue-Stunde-Events separat prüfen (eigener Eligibility-Pfad,
        # da golden_cloud_score für diese Events immer None ist, Pre-Mortem Szenario 3)
        red_clouds_inputs = _red_clouds_inputs(e)
        if red_clouds_inputs is None:
            continue
        ch, cl, sun_alt, sun_az, subject_az = red_clouds_inputs
        red_clouds_event = _build_red_clouds_event(e, ch, cl, sun_alt, sun_az, subject_az)
        if red_clouds_event is not None:
            neue_events.append(red_clouds_event)

    return neue_events, zu_entfernende_ids


def _inject_cloud_mood_events() -> None:
    """
    US-109/US-132: Liest _feed_cache, generiert GOLDEN_CLOUDS-/Himmelsröte-/
    RED_CLOUDS-Events und schreibt das Ergebnis zurück in _feed_cache (in-place).
    Entfernt zuvor alle bereits injizierten Cloud-Mood-Events (id-Präfix gc_/rs_/rc_),
    damit wiederholte Wetter-Overlay-Läufe keine Duplikate erzeugen.
    """
    global _feed_cache
    _feed_cache = _cloud_mood_events_neu_erzeugen(_feed_cache)


def _cloud_mood_events_neu_erzeugen(termine: list) -> list:
    """
    BUG-119 (aus _inject_cloud_mood_events herausgelöst, Verhalten unverändert): Gibt eine NEUE Liste zurück, in
    der alle bisherigen Besonderen Ereignisse (gc_/rs_/rc_) entfernt und frisch erzeugt sind. Die übergebene Liste
    wird nicht ersetzt — so kann das Neuladen des Feeds die fertige Liste in einem Schritt austauschen.
    """
    # Alte Cloud-Mood-Events aus vorherigen Wetter-Overlay-Läufen entfernen
    liste = [
        e for e in termine
        if not (
            e.get("id", "").startswith("gc_")
            or e.get("id", "").startswith("rs_")
            or e.get("id", "").startswith("rc_")
        )
    ]
    neue_events, zu_entfernende_ids = _generate_cloud_mood_events(liste)
    if zu_entfernende_ids:
        liste = [e for e in liste if e["id"] not in zu_entfernende_ids]
    liste.extend(neue_events)
    if neue_events:
        logger.info(
            "US-109 Cloud-Mood: %d neue Events erzeugt, %d Goldene-Stunde-Events unterdrückt",
            len(neue_events), len(zu_entfernende_ids),
        )
    return liste


WEATHER_API_MAX_CONCURRENT_REQUESTS = 4
"""
US-131 Nachtrag (Weg-Gate 2026-07-13, gemessener Befund): Ein einzelner
/weather-refresh-Lauf auf dem lokalen Dev-Server erzeugte 339 parallele Requests an
api.open-meteo.com/v1/forecast, von denen 106 (~31%) mit HTTP 429 (Too Many Requests)
abgelehnt wurden — exakt das im Pre-Mortem (Szenario 4 "Netzwerk-Explosion bei vollem
Umfang") vorhergesagte Risiko, weil Option B die externen API-Aufrufe pro Location auf
bis zu 8 erhöht (Wetter am Fotografen-Standort + bis zu drei weitere Wetter-/
Aerosol-Abfragen pro qualifizierendem Goldene-Stunde-Event).

Begrenzt die Anzahl GLEICHZEITIG tatsächlich laufender Requests an fetch_weather_forecast()/
fetch_aerosol_forecast() über ein asyncio.Semaphore (s. u.) — asyncio.gather() plant
weiterhin ALLE Calls ein, aber es laufen nie mehr als dieser Wert parallel. Konservativ
gewählter, konkreter Wert 5 statt eines vermuteten exakten Open-Meteo-Limits (keine
verifizierbare Rate-Limit-Doku ohne Internetzugriff verfügbar) — deutlich unter der
Größenordnung, die die 31%-Fehlerquote produziert hat, und leicht nach oben/unten
anpassbar, falls der Live-Smoke-Test (Stephan, gegen die echte API) noch Anpassungsbedarf
zeigt. Gilt für BEIDE Pfade (Cronlauf _weather_overlay() UND Fast-Path
_weather_overlay_single()), da beide ausschließlich über _fetch_weather_and_aerosol()
laufen (AK-4/AK-10-Konsistenzmuster).

US-131 2. Nachtrag (2. Live-Messung, gemessener Befund): Mit der Semaphore allein
(WEATHER_API_MAX_CONCURRENT_REQUESTS=5, aber ohne zeitliches Pacing) blieb die
429-Quote bei einem zweiten realen Lauf gegen api.open-meteo.com weiterhin hoch:
1186 Requests, davon 253 mit HTTP 429 (~21%) — Verbesserung gegenüber den 31% ohne
jede Drosselung, aber nicht ausreichend. Erklärung: Die Semaphore begrenzt nur, WIE
VIELE Requests gleichzeitig laufen, nicht WIE SCHNELL ein frei gewordener Slot sofort
wieder einen neuen Request abfeuert — bei einem kurzen Zeitfenster-Limit (z. B. pro
Sekunde) reicht reine Nebenläufigkeits-Begrenzung ohne Pacing nicht. Siehe
WEATHER_API_REQUEST_PACING_SECONDS für das ergänzte zeitliche Pacing.

BUG-83-Nachtrag (2026-07-21, Weg-Gate Option A, NICHT live nachgetestet — kein
Internetzugriff aus der Sandbox): TASK-75s dritte Live-Messung mit der bisherigen
Kombination (5 Slots / 0.15s Pacing) zeigte zwar eine niedrige AGGREGIERTE
429-Quote (~4,8%), aber BUG-83 deckte auf, dass diese aggregierte Zahl einen
extremen Unterschied zwischen den Abruf-Arten überdeckt: Der "Wetter"-Anteil (nur
1x pro Location, häuft sich am Anfang des Laufs) kommt fast immer durch, während
"Sonnenrichtung"/"Gegenrichtung" (bis zu 6x pro Location, über die GESAMTE Laufzeit
verteilt) zu >95% fehlschlagen — ein Hinweis darauf, dass Open-Meteo mit
anhaltender Last zunehmend härter drosselt, nicht nur mit einer konstanten
Fehlerquote pro Request. Deshalb hier bewusst eine Stufe konservativer als die
bisherige, schon gemessene (5/0.15s)-Kombination: 5 → 4 Slots, siehe
WEATHER_API_REQUEST_PACING_SECONDS für die zugehörige Pacing-Anpassung. Beide
Werte zusammen senken den gedeckelten Maximaldurchsatz spürbar (s. dort) und sollen
gerade den über die GESAMTE Laufzeit verteilten Sonnenrichtung/Gegenrichtung-Anteil
entlasten. Zusätzlich abgesichert durch einen Retry-mit-Backoff bei HTTP 429 (s.
WEATHER_API_MAX_RETRIES_ON_429/WEATHER_API_RETRY_BACKOFF_BASE_SECONDS unten,
_run_one_weather_fetch()) — beide Maßnahmen zusammen, nicht als Alternative
zueinander (Pattern 18/Pre-Mortem Szenario 3). Muss nach dem nächsten echten
Live-Lauf (Stephan) anhand der dann nach Abruf-Art aufgeschlüsselten Fehlerquote
ggf. weiter nachjustiert werden.
"""


WEATHER_API_REQUEST_PACING_SECONDS = 0.5
"""
US-131 2. Nachtrag: Zusätzlich zur Nebenläufigkeits-Begrenzung (s.
WEATHER_API_MAX_CONCURRENT_REQUESTS) erzwingt dieser Wert einen Mindestabstand
zwischen zwei tatsächlichen API-Calls in DEMSELBEN Semaphore-Slot: Nach jedem
Abschluss (Erfolg ODER Fehler) von fetch_weather_forecast()/fetch_aerosol_forecast()
wartet _run_one_weather_fetch() diese Zeit, BEVOR die Semaphore wieder freigegeben wird — so kann
ein frei gewordener Slot nicht sofort wieder feuern.

Konservativer Startwert (KEIN verifiziertes exaktes Open-Meteo-Rate-Limit, da ohne
Internetzugriff aus der Sandbox nicht nachschlagbar) — 0.15s, begründet über
Überschlagsrechnung: Bei WEATHER_API_MAX_CONCURRENT_REQUESTS=5 parallelen Slots liegt
der durch das Pacing allein gedeckelte Maximaldurchsatz bei
5 Slots × (1 Request / 0.15s) = ca. 33,3 Requests/Sekunde. Das ist deutlich unter der
Größenordnung, die zur 21%-Fehlerquote im 2. Live-Lauf geführt hat, verlangsamt den
Wetter-Overlay-Lauf (2869 Events im letzten Lauf) aber nicht übermäßig, da die Pacing-
Wartezeit parallel über alle 5 Slots anfällt statt seriell über alle Requests. Muss
ggf. nach dem 3. Live-Smoke-Test (Stephan, gegen die echte API) noch angepasst werden.

BUG-83-Nachtrag (2026-07-21, Weg-Gate Option A, NICHT live nachgetestet): Zusammen
mit der Reduktion von WEATHER_API_MAX_CONCURRENT_REQUESTS auf 4 (s. dort) auf 0.25s
angehoben (von 0.15s) — auf Basis der historischen Messwerte (31%/21%/4,8%
Fehlerquote bei 0/5-ohne-Pacing/5-mit-0,15s-Pacing), OHNE neuen Live-Smoke-Test
(aus der Sandbox nicht möglich, kein Internetzugriff). Neuer gedeckelter
Maximaldurchsatz: 4 Slots × (1 Request / 0.25s) = 16 Requests/Sekunde (vorher:
33,3 Requests/Sekunde, ca. -52%). Für einen Vollauf mit ~1186 Requests (TASK-75-
Referenzmessung) ergibt das rechnerisch statt ~35,6s ca. ~74s reine
Pacing-Untergrenze — spürbar mehr in absoluten Sekunden, aber immer noch weit
unter dem 3-Stunden-Cronzyklus und für den manuellen Button noch im Bereich
"kurz warten", nicht "eingefroren". Ziel: den über die GESAMTE Laufzeit
verteilten Sonnenrichtung/Gegenrichtung-Anteil (der laut BUG-83-Analyse
überproportional von einer mit anhaltender Last härter werdenden Drosselung
getroffen wird) durch einen niedrigeren Dauerdurchsatz zu entlasten. Muss nach
dem nächsten Live-Lauf (Stephan) ggf. weiter nachjustiert werden — insbesondere,
falls die dann nach Abruf-Art aufgeschlüsselte Fehlerquote zeigt, dass diese
Kalibrierung allein noch nicht ausreicht (siehe Retry-Mechanismus als zweite,
unabhängige Absicherung).

BUG-99-Nachtrag (2026-08-04, Weg-Gate Stephan — empfohlener Weg): Von 0.25s auf
0.35s angehoben — ⚠️ Annahme, konservativ moderat gewählt (kein neuer
Live-Smoke-Test, aus der Sandbox weiterhin nicht möglich), als eine weitere
Stufe entlang des bereits dokumentierten Trends 31% → 21% → 4,8% 429-Fehlerquote
bei zunehmender Drosselung (s. oben) — mehr Pacing-Abstand senkt tendenziell die
429-Quote weiter, auf Kosten etwas längerer Gesamtlaufzeit. Neuer gedeckelter
Maximaldurchsatz: 4 Slots × (1 Request / 0.35s) ≈ 11,4 Requests/Sekunde (vorher:
16 Requests/Sekunde, ca. -29%). Bewusst NICHT verdoppelt/drastisch erhöht, um die
Gesamtlaufzeit im Normalfall nicht unnötig zu verlängern — das eigentliche
Hänger-Risiko (unbegrenzte Gesamtdauer bei durchgehend nicht antwortenden
Locations) wird primär über WEATHER_OVERLAY_MAX_TOTAL_SECONDS (s. u.) als
Sicherheitsnetz behoben, nicht allein über das Pacing. Muss nach dem nächsten
Live-Lauf (Stephan) ggf. weiter nachjustiert werden.

BUG-111-Nachtrag (2026-08-28): Von 0.35s auf 0.5s angehoben
(WEATHER_API_MAX_CONCURRENT_REQUESTS unverändert bei 4). Neuer gedeckelter
Maximaldurchsatz: 4 Slots × (1 Request / 0.5s) = 8 Requests/Sekunde (vorher:
≈11,4 Requests/Sekunde, ca. -30%). Details siehe BUG-111.
"""


WEATHER_OVERLAY_MAX_TOTAL_SECONDS = 1500.0  # BUG-108: dauerhafter Wert (2026-08-25)
# Gemessene Baseline (voller Lauf, 167 Locations, BUG-108-Zeitmessung 2026-08-25): 833.6s,
# Budget bei dieser Messung testweise auf 900s gesetzt und NICHT erreicht (kein Abbruch).
# Dauerhafter Wert mit Sicherheitsmarge nach BUG-99-Vorbild (Faktor ca. 1,73 auf die
# gemessene Baseline) gesetzt, damit der seit BUG-108 zusaetzliche 4. Abruf-Typ
# "red_clouds_dir" pro Location nicht mehr reihenweise per Timeout abgebrochen wird.
"""
BUG-99 (2026-08-04, Weg-Gate Stephan — empfohlener Weg + Sicherheitsnetz):
Gesamtzeit-Obergrenze für EINEN Lauf von _fetch_weather_and_aerosol(). Semaphore
(WEATHER_API_MAX_CONCURRENT_REQUESTS) und Retry-Cap (WEATHER_API_MAX_RETRIES_ON_429)
begrenzen nur Nebenläufigkeit bzw. Wiederholungen — bei durchgehend nicht (rechtzeitig)
antwortenden Locations (Timeout statt HTTP 429, wird NICHT wiederholt) wuchs die
Gesamtdauer bisher unbegrenzt mit der Anzahl betroffener Locations, ohne Kurzschluss.
Dieser Wert ist die Notbremse dagegen (Spike-Nachweis vor der Implementierung:
siehe BACKLOG.md BUG-99-Ticket „Spike bereits durchgeführt und bestätigt" —
Baseline wuchs mit der Anzahl stummer Orte, mit dieser Obergrenze blieb die
Laufzeit konstant).

⚠️ Korrektur (2026-08-04, Verifikationsfund nach Implementierung): Der ursprüngliche
Startwert 60s war zu niedrig — bei der ECHTEN Location-Zahl (~315-319, aus
`data_dev/fotoalert.db`: 60 statische Locations + 259 `custom_locations`, NICHT die
eingefrorenen 9 aus der alten Prod-Kopie) hätte bereits ein völlig FEHLERFREIER Lauf
rechnerisch ≈104s benötigt und wäre an der alten 60s-Grenze fälschlich abgebrochen
worden (s. Regressionstest in `backend/tests/test_bug-99.py`). Neuer, von Stephan
bestätigter Wert: 180s (3 Min) = ≈104s fehlerfreie Grundzeit + ≈30s Retry-Puffer
(HTTP-429-Retries, s. WEATHER_API_MAX_RETRIES_ON_429/WEATHER_API_RETRY_BACKOFF_BASE_SECONDS)
+ ≈25% Sicherheitsmarge, gerundet auf 180s. Deutlich über der für einen normalen,
nicht überlasteten Wetterdienst UND der aktuellen realen Location-Zahl erwarteten
Laufzeit, aber weiterhin klar unter dem 3-Stunden-Cronzyklus und weit unter einem
echten Server-„Hänger" im Sinne des Tickets. Muss nach dem nächsten realen Lauf
(Stephan, insbesondere bei einer echten Open-Meteo-Drosselung oder einem deutlichen
Anstieg der Location-Zahl) ggf. nachjustiert werden.

Bei Erreichen der Obergrenze (Weg-Gate-Entscheidung Stephan, BUG-99): Teilergebnis
wird verwendet — bereits erfolgreich abgeschlossene Fetches behalten ihr Ergebnis,
nur die zum Abbruchzeitpunkt noch offenen Fetches werden abgebrochen und laufen in
denselben BUG-77-failed_*-Sammelpfad wie ein regulärer Fehlschlag (kein separater
Fehlerpfad, kein stiller Datenverlust bereits erfolgreicher Ergebnisse — s.
_fetch_weather_and_aerosol()).

BUG-108-Nachtrag (2026-08-23, Pre-Mortem Szenario 1, Kernrisiko des Tickets): Der
neue RED_CLOUDS-Projektionstask ("red_clouds_dir") erhöht das Abfragevolumen
zusätzlich zu den bereits bestehenden drei Projektions-Abrufen (sun_dir/
antisolar_dir/aerosol, US-131) — Blaue-Stunde-Events kommen wie Goldene-Stunde-
Events zweimal täglich pro Location vor. Bewusst NICHT durch eine Erhöhung dieser
Konstante adressiert, sondern durch drei strukturelle Maßnahmen, die den neuen Task
in die bereits bestehende Härtung einordnen statt einen eigenen Pfad zu öffnen:
(1) derselbe _projected_point_cache_key()/PROJECTED_POINT_CACHE_PRECISION-Dedup wie
bei sun_dir/antisolar_dir/aerosol (BUG-104-Lehre: unterschiedliche Rundung an
Planungs- und Lookup-Stelle lässt Fetches ins Leere laufen — _red_clouds_projection_point()
wird deshalb an BEIDEN Stellen als derselbe gemeinsame Helfer verwendet, analog
_cloud_mood_projection_points()), (2) derselbe Semaphore-/Retry-/Pacing-Mechanismus
(_run_one_weather_fetch(), WEATHER_API_MAX_CONCURRENT_REQUESTS/
WEATHER_API_REQUEST_PACING_SECONDS) ohne separaten Codepfad, (3) derselbe
WEATHER_OVERLAY_MAX_TOTAL_SECONDS-Kurzschluss als gemeinsames Sicherheitsnetz für
ALLE Task-Arten inkl. der neuen. Ob diese drei Maßnahmen bei der realen, aktuellen
Location-Zahl ausreichen, ist NICHT synthetisch nachgebaut (siehe BUG-104-Präzedenzfall:
ein Unit-Test kann externe Netzwerklatenz/Rate-Limit-Verhalten nicht realistisch
reproduzieren) — bleibt daher ein offener Live-Nachweis-Punkt für einen echten Lauf
nach diesem Ticket (s. Rückgabe-Vertrag/Testplan).

Zusammenspiel-Check (BUG-99, Pflicht vor Implementierung): _fetch_weather_and_aerosol()
wird identisch von DREI Aufrufern genutzt — dem periodischen 3h-Cron
(_weather_overlay(), main.py Z. ~2177), dem Abschluss der täglichen/vollen
Feed-Vorberechnung (_run_precompute(mode="full"/"feed") → _weather_overlay(),
main.py Z. ~1644-1645) UND dem Fast-Path für eine einzelne Location
(_weather_overlay_single(), US-106). Verifiziert: Alle drei filtern ihre
near_events identisch auf denselben T+3-Tage-Ausschnitt des _feed_cache
(_weather_overlay()) bzw. auf die Events GENAU EINER Location
(_weather_overlay_single(), strukturell immer klein) — es gibt aktuell KEINEN
Aufrufer, der strukturell absehbar mehr Locations auf einmal verarbeitet als ein
anderer. Ein einzelner gemeinsamer Default ist damit für alle drei heutigen
Aufrufer korrekt; trotzdem ist die Obergrenze als Funktionsparameter (s.
max_total_seconds in _fetch_weather_and_aerosol()) parametrisierbar gehalten,
nicht hart auf diese Konstante verdrahtet, damit ein künftiger Aufrufer mit
einer strukturell anderen Location-Menge einen eigenen Wert übergeben kann, ohne
diese gemeinsam genutzte Funktion zu verzweigen.
"""


WEATHER_API_MAX_RETRIES_ON_429 = 2
"""
BUG-83 (Option B, Weg-Gate 2026-07-21): Maximale Anzahl zusätzlicher Versuche in
_run_one_weather_fetch(), wenn Open-Meteo mit HTTP 429 (Too Many Requests)
antwortet — gilt einheitlich für ALLE Abruf-Arten (weather/aerosol/sun_dir/
antisolar_dir), da alle denselben Helfer nutzen (Pre-Mortem Szenario 3: keine
zwei unterschiedlich robusten Pfade in derselben Funktion). Andere Fehler (Timeout,
Verbindungsfehler, sonstige HTTP-Status) werden NICHT wiederholt — dafür bleibt das
bestehende BUG-77-Sichtbarkeits-Verhalten (sofortiger, sichtbarer Fehlschlag)
unverändert erhalten.
"""


WEATHER_API_RETRY_BACKOFF_BASE_SECONDS = 1.0
"""
BUG-83 (Option B): Steigende Wartezeit vor jedem Retry-Versuch, in ganzen
Vielfachen dieses Basiswerts (1. Retry nach 1,0s, 2. Retry nach 2,0s) — bewusst
grob gewählt (kein exaktes Rate-Limit-Zeitfenster bekannt), soll dem externen
Dienst spürbar Zeit geben, sich von der auslösenden Lastspitze zu erholen, bevor
derselbe Slot erneut anfragt. Läuft NACH dem Fehlschlag und VOR dem nächsten
Versuch, zusätzlich zum unveränderten WEATHER_API_REQUEST_PACING_SECONDS-Pacing
im finally-Block (das weiterhin bei jedem Abschluss — Erfolg, endgültiger
Fehlschlag oder letzter Retry — läuft, s. _run_one_weather_fetch()).

Worst-Case-Laufzeit-Abschätzung (für Stephan, zur Einordnung beim Live-Test):
Falls ALLE Sonnenrichtung/Gegenrichtung-Requests eines Laufs (BUG-83-Beispiel:
~165+168=333 von ~172 Locations) jeweils beide Retries ausschöpfen (1,0s+2,0s=3,0s
zusätzliche Wartezeit pro Request, während dieser Slot blockiert bleibt), addiert
das im ungünstigsten Fall 333 × 3,0s = 999s Slot-Wartezeit, verteilt auf
WEATHER_API_MAX_CONCURRENT_REQUESTS=4 parallele Slots ≈ 999s / 4 ≈ 250s (~4,2 Min)
zusätzliche Wall-Clock-Zeit. Zusammen mit der Option-A-Anpassung (~74s statt
~35,6s reine Pacing-Untergrenze) ergäbe das im absoluten Worst Case einen Vollauf
von ca. 74s + 250s ≈ 324s (~5,4 Min) statt ~35,6s — das WÄRE "spürbar länger"
und widerspräche dem Laufzeit-Akzeptanzkriterium. Wichtig: Dieser Worst Case tritt
nur ein, wenn die Option-A-Kalibrierung NICHT greift und weiterhin praktisch jeder
Sonnenrichtung/Gegenrichtung-Request einen 429 samt beider Retries produziert —
genau das Szenario, das die Kalibrierung verhindern soll. Trifft der Live-Test
diesen Worst Case an, ist das ein Signal, dass Option A allein nicht ausreicht und
weiter nachjustiert werden muss (z. B. noch geringere Parallelität/noch mehr
Pacing) — nicht, dass der Retry-Mechanismus selbst das Problem ist.
"""


# ---------------------------------------------------------------------------
# BUG-117 (2026-10-18, Weg-Gate Stephan: Weg B + gröbere Rote-Wolken-Punkte)
# Der kostenlose Zugang von Open-Meteo erlaubt 10.000 Abrufe pro Tag (Preisseite, gelesen 2026-10-18); der
# Wetterlauf stellte rechnerisch mehr. Alle Stellschrauben stehen hier an einer Stelle und sind leicht änderbar.
# Offen (Stephan, Frage 5, Option C): Fenster, Takte, Gültigkeiten und das 70-%-Ziel werden ERST NACH DER
# SERVER-MESSUNG (Ticket AK-16) neu bewertet. Bis dahin unverändert lassen.
# ---------------------------------------------------------------------------
WEATHER_NEAR_WINDOW_HOURS = 36
"""Termine, die in den nächsten so vielen Stunden liegen, gelten als "nah" (heute/morgen)."""
WEATHER_CACHE_VALID_NEAR_S = 2 * 3600
"""Wetter für nahe Termine gilt im Zwischenspeicher 2 Stunden als frisch (Takt: alle 3 Stunden neu)."""
WEATHER_CACHE_VALID_FAR_S = 12 * 3600
"""Wetter für spätere Termine gilt 12 Stunden als frisch (also nur jeder vierte 3-Stunden-Lauf holt neu)."""
WEATHER_DAILY_TARGET_SHARE = 0.70
"""Ziel: höchstens 70 % des Tageslimits (Reserve). Wird nur ausgewiesen, nicht erzwungen."""
WEATHER_RED_CLOUDS_GRID_STEP_DEG = 0.05
"""Schrittweite des Rasters für die Rote-Wolken-Punkte (Stephan, 2026-10-18: Option A, höchstens 4,5 km Versatz)."""
WEATHER_ABORT_AFTER_CONSECUTIVE_FAILURES = 6
"""Notbremse: Nach so vielen endgültig fehlgeschlagenen Abrufen IN FOLGE (Limit 429, Dienst nicht verfügbar,
Verbindung abgelehnt, Zeitüberschreitung) bricht der Lauf ab. Ein einziger Erfolg setzt den Zähler zurück."""
WEATHER_CRON_MINUTE = 19
"""BUG-117 Nachbesserung / TASK-127: Minute, zu der der planmäßige Wetterlauf startet (alle 3 Stunden, Berliner Zeit).
Bewusst NICHT die volle Stunde: zur vollen Stunde wurden 7 von 9 Läufen nach 2-6 s von der Notbremse beendet.
TASK-127: von :07 auf :19 verschoben (Gegenprobe, ob die Notbremsen an der Minute liegen)."""
WEATHER_MAP_CRON_MINUTE = WEATHER_CRON_MINUTE + 20
"""TASK-127: Minute der planmäßigen Wetterkarte (alle 3 Stunden): immer 20 Minuten nach dem Wetterlauf (BUG-106), also :39."""
WEATHER_CRON_HOUR = "*/3"
"""Stunden des planmäßigen Wetterlaufs (alle 3 Stunden: 00, 03, 06, ... Berliner Zeit)."""
WEATHER_NOTBREMSE_RETRY_DELAY_S = 720
"""BUG-117 Nachbesserung: So viele Sekunden (12 Minuten) nach einem Lauf, den die Notbremse beendet hat, wird
GENAU EIN Wiederholungsversuch angesetzt (Auslöser "notbremse-retry")."""
WEATHER_NOTBREMSE_RETRY_SKIP_IF_NEXT_RUN_WITHIN_S = 1200
"""Steht ohnehin innerhalb dieser Zeit (20 Minuten, gerechnet ab Ende des Laufs) ein planmäßiger Wetterlauf an,
wird kein Wiederholungsversuch angesetzt."""
WEATHER_NOTBREMSE_RETRY_TRIGGER = "notbremse-retry"
_WETTER_SPEICHER_STANDARDORDNER = _CACHE_DIR
# Im Test-Modus (FOTOALERT_NO_BACKGROUND=1) wird dieser echte Cache-Ordner nie beschrieben
# (siehe _wetter_speicher_erlaubt()).

_weather_run_active = False
"""BUG-117 AK-6: True, solange ein Wetterlauf läuft: ein zweiter Auslöser startet keinen zweiten Lauf."""
_weather_run_pending = False
_weather_retry_verbraucht = False
"""BUG-117 Nachbesserung: True, sobald für den aktuellen planmäßigen Lauf ein Wiederholungsversuch angesetzt wurde.
Zurückgesetzt, wenn ein planmäßiger Lauf (Auslöser "cron") beginnt oder ein Lauf ohne Notbremse endet."""
_WEATHER_RETRY_JOB_ID = "weather-notbremse-retry"


def _wetter_speicher_erlaubt() -> bool:
    """Zwischenspeicher und Tagesstand liegen im Cache-Ordner. Im Test-Modus werden sie nur benutzt, wenn der
    Cache-Ordner auf einen eigenen (Wegwerf-)Ordner umgelenkt wurde: die echten lokalen Caches bleiben unberührt
    und ein Zwischenspeicher aus einem früheren Test kann keinen späteren Test beeinflussen."""
    return not (_NO_BACKGROUND and _CACHE_DIR == _WETTER_SPEICHER_STANDARDORDNER)


def _wetter_termin_zeit(e) -> datetime:
    """Aufnahmezeit eines Termins als zeitzonenbehaftete Zeit; fehlt sie oder ist sie unlesbar, gilt der Termin als
    "weit weg" (kein Schaden: dann gilt die längere Gültigkeit)."""
    try:
        t = datetime.fromisoformat(e["shoot_time"])
        return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.max.replace(tzinfo=timezone.utc)


async def _fetch_weather_and_aerosol(
    near_events, max_total_seconds: float | None = None
) -> tuple[dict, dict, dict, dict, dict, list, list, list, list, list]:
    """
    TASK-74 (aus _weather_overlay extrahiert): Holt für jede unique Location aus
    near_events Wetter- und Aerosol-Forecast parallel via asyncio.gather.

    US-130 (Pre-Mortem Szenario 4): Wetter- und Aerosol-Abruf parallelisieren statt
    seriell, damit der zusätzliche Aerosol-Call nicht die Latenz des ohnehin
    migränosen Wetter-Overlay-Pfads verdoppelt.

    US-131 (Option B, Weg-Gate 2026-07-13): Zusätzlich zum bestehenden, am
    Fotografen-Standort verankerten Wetter-Abruf (unverändert, füttert
    weather_score/weather_details, AK-2) werden pro qualifizierendem
    Goldene-Stunde-Event (_cloud_mood_projection_points(), gemeinsamer Helfer mit
    _weather_overlay_single() für AK-4/AK-10-Konsistenz) bis zu drei weitere Abfragen
    an den beiden projizierten Punkten eingeplant: Wetter (cl/cm/ch) in Sonnenrichtung
    (füttert GOLDEN_CLOUDS) und Wetter + Aerosol/Dunst in Gegenrichtung/Antisolarpunkt
    (füttert RED_SKY). Der bisher am Fotografen-Standort abgefragte Dunstwert (US-130)
    entfällt — die Aerosolabfrage läuft seit US-131 ausschließlich am
    Gegenrichtungspunkt. Alle Abfragen laufen in EINEM gemeinsamen asyncio.gather,
    dedupliziert nach der jeweils abgefragten (gerundeten) Koordinate.

    US-131 Nachtrag (gemessener 429-Befund, s. WEATHER_API_MAX_CONCURRENT_REQUESTS):
    asyncio.gather() plant weiterhin ALLE Calls gleichzeitig ein, aber ein
    asyncio.Semaphore begrenzt, wie viele davon tatsächlich parallel gegen die externe
    API laufen — drosselt die externen HTTP-Requests, ohne die Gesamtlogik/Reihenfolge
    zu ändern.

    Gibt zurück: (loc_forecasts, aerosol_forecasts, sun_dir_forecasts,
    antisolar_dir_forecasts, red_clouds_dir_forecasts, failed_locations,
    failed_aerosol_locations, failed_sun_dir_locations,
    failed_antisolar_dir_locations, failed_red_clouds_dir_locations)

    BUG-108: Zusätzlich zu den drei bestehenden Projektions-Abrufen (sun_dir/
    antisolar_dir/aerosol, US-131) plant _plan_weather_fetch_tasks() jetzt pro
    qualifizierendem Blaue-Stunde-Event einen vierten, eigenständigen
    Projektions-Task ("red_clouds_dir", eigene Distanz RED_CLOUDS_PROJECTION_DISTANCE_M
    = 100 km, eigener Azimut celestial_azimuth) für RED_CLOUDS. Läuft durch
    dieselbe Semaphore-/Retry-/Timeout-Härtung wie alle anderen Abruf-Arten (kein
    separater, ungehärteter Pfad, Pre-Mortem Szenario 1) — erhöht aber das
    Gesamt-Abfragevolumen zusätzlich, s. WEATHER_OVERLAY_MAX_TOTAL_SECONDS-Docstring
    für die Zeitbudget-Einordnung.

    BUG-99 (2026-08-04, Weg-Gate Stephan — empfohlener Weg + Sicherheitsnetz): Zusätzlich
    zur bestehenden Nebenläufigkeits-/Retry-Härtung (US-131/BUG-83) begrenzt diese Funktion
    jetzt auch die GESAMTdauer eines Laufs — vorher konnte ein Lauf bei durchgehend nicht
    (rechtzeitig) antwortenden Locations (Timeout statt HTTP 429, wird NICHT wiederholt)
    unbegrenzt lange sequenziell durch alle Semaphore-Runden warten. `max_total_seconds`
    ist bewusst PARAMETRISIERBAR (Default None → liest WEATHER_OVERLAY_MAX_TOTAL_SECONDS
    zur Aufrufzeit, nicht als gebundener Default-Parameterwert — damit ein Monkeypatch der
    Modulkonstante in Tests wirkt): Diese eine Funktion wird identisch von mehreren
    Aufrufern genutzt (3h-Cron, täglicher Feed-/Voll-Precompute-Abschluss,
    Einzel-Location-Fast-Path _weather_overlay_single()) — siehe Zusammenspiel-Check im
    Docstring von WEATHER_OVERLAY_MAX_TOTAL_SECONDS für die Begründung, warum ein
    gemeinsamer Default für alle heutigen Aufrufer korrekt ist, der Parameter aber trotzdem
    existiert.

    TASK-100 (aus dieser Funktion extrahiert): Der eigentliche Zeitbudget-/Cancel-
    Mechanismus (asyncio.wait_for()+Timeout+Cancel+Re-Gather, inkl. Teilergebnis-
    Verhalten bei Erreichen der Obergrenze) lebt seit TASK-100 in
    _run_weather_fetch_tasks_with_ceiling() — siehe dessen Docstring für die
    vollständige BUG-99-Begründung (unverändert übernommen, nicht neu hergeleitet,
    nur an den neuen Aufbewahrungsort verschoben).
    """
    zeiten: dict = {}
    tasks_meta = _plan_weather_fetch_tasks(near_events, zeiten)

    # BUG-117: Nur der reguläre Wetterlauf (er legt einen Lauf-Zustand an) nutzt den Zwischenspeicher; der
    # schnelle Einzelort-Pfad (_weather_overlay_single) und direkte Aufrufe holen weiter immer frisch.
    if _wetter_lauf_var.get() is not None and _wetter_speicher_erlaubt():
        results = await _fetch_mit_zwischenspeicher(tasks_meta, zeiten, max_total_seconds)
    else:
        results = await _run_weather_fetch_tasks_with_ceiling(tasks_meta, max_total_seconds)

    return _collect_weather_fetch_results(tasks_meta, results)


async def _fetch_mit_zwischenspeicher(tasks_meta, zeiten, max_total_seconds) -> list:
    """BUG-117 (Weg B): Holt nur die Abrufe, die im Zwischenspeicher fehlen oder nicht mehr frisch sind.
    Nahe Termine (WEATHER_NEAR_WINDOW_HOURS) gelten WEATHER_CACHE_VALID_NEAR_S als frisch, spätere
    WEATHER_CACHE_VALID_FAR_S. Erfolgreich Geholtes wird gespeichert (auch bei vorzeitigem Abbruch der
    Notbremse). Die Ergebnisliste hat dieselbe Reihenfolge wie `tasks_meta`."""
    ordner = _CACHE_DIR
    speicher = await asyncio.to_thread(wetter_speicher.speicher_laden, ordner)
    jetzt = _time.time()
    grenze = datetime.now(timezone.utc) + timedelta(hours=WEATHER_NEAR_WINDOW_HOURS)
    results: list = [None] * len(tasks_meta)
    offen: list = []
    for i, (kind, key, _lat, _lon, _name) in enumerate(tasks_meta):
        erster = zeiten.get((kind, key))
        nah = erster is not None and erster <= grenze
        max_alter = WEATHER_CACHE_VALID_NEAR_S if nah else WEATHER_CACHE_VALID_FAR_S
        eintrag = speicher.get(f"{kind}|{key}")
        if wetter_speicher.ist_frisch(eintrag, max_alter, jetzt):
            try:
                results[i] = wetter_speicher.forecast_aus_json(eintrag["f"])
                continue
            except Exception:
                pass          # kaputter Eintrag zählt als "nicht im Zwischenspeicher"
        offen.append(i)
    logger.info("BUG-117: Wetter-Zwischenspeicher: %d von %d Abrufen frisch vorhanden, %d werden geholt",
                len(tasks_meta) - len(offen), len(tasks_meta), len(offen))
    if offen:
        sub = [tasks_meta[i] for i in offen]
        sub_results = await _run_weather_fetch_tasks_with_ceiling(sub, max_total_seconds)
        neu = 0
        for i, r in zip(offen, sub_results):
            results[i] = r
            if not isinstance(r, BaseException):
                speicher[f"{tasks_meta[i][0]}|{tasks_meta[i][1]}"] = wetter_speicher.eintrag_aus_forecast(r)
                neu += 1
        if neu:
            try:
                await asyncio.to_thread(wetter_speicher.speicher_speichern, ordner, speicher)
            except Exception as exc:
                logger.warning("BUG-117: Wetter-Zwischenspeicher konnte nicht gespeichert werden: %s", exc)
    return results


WEATHER_BRIDGE_MAX_AGE_S = 24 * 3600
"""BUG-119: Beim Neuladen des Feeds darf gespeichertes Wetter bis zu 24 Stunden alt sein (reine Überbrückung bis
zum nächsten Wetterlauf). Bewusst getrennt von WEATHER_CACHE_VALID_NEAR_S/-FAR_S (2 h / 12 h): diese bestimmen
weiter, wann der reguläre Wetterlauf frisch abruft, und bleiben unverändert."""
WEATHER_BRIDGE_COVER_TOLERANCE = timedelta(minutes=30)
"""BUG-119: Eine gespeicherte Vorhersage gilt nur dann für einen Termin, wenn sie dessen Zeitpunkt abdeckt (erste bis
letzte Stunde, mit halber Stunde Toleranz). `WeatherForecast.get_at` nimmt sonst still die nächstgelegene Stunde."""

def _gespeichertes_wetter_auflegen(termine: list, ausloeser: str = "unbekannt") -> int:
    """
    BUG-119 (Option A): Legt das zuletzt gespeicherte Wetter (Zwischenspeicher auf der Platte) auf die Termine der
    nächsten 3 Tage der übergebenen NEUEN Liste. Kein Netzabruf, kein Schreiben in den Zwischenspeicher. Verändert
    nur die Termine dieser Liste (frisch aus der Feed-Datei gelesen, noch nicht im Umlauf).

    Verwendet wird derselbe Planer (`_plan_weather_fetch_tasks`) und dieselbe Auswertung (`_apply_weather_to_event`,
    `_lookup_*`) wie der reguläre Wetterlauf — nur dass die Vorhersagen aus dem Zwischenspeicher kommen, bis zu
    WEATHER_BRIDGE_MAX_AGE_S alt. Eine Vorhersage wird nur genutzt, wenn sie den Termin zeitlich abdeckt; sonst
    bleibt der Termin ohne Wetter (wie heute). Termine jenseits von 3 Tagen bleiben unberührt. Im Test-Modus ist
    der echte Cache-Ordner gesperrt (`_wetter_speicher_erlaubt`).

    Gibt die Zahl der Termine zurück, auf die Wetter aufgelegt wurde.
    """
    if not _wetter_speicher_erlaubt():
        return 0
    t0 = _time.monotonic()
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc + timedelta(days=3)
    untergrenze = now_utc - timedelta(hours=1)
    nah = [e for e in termine if untergrenze <= _wetter_termin_zeit(e) <= cutoff]

    speicher = wetter_speicher.speicher_laden(_CACHE_DIR) if nah else {}
    prognosen: dict = {"weather": {}, "aerosol": {}, "sun_dir": {}, "antisolar_dir": {}, "red_clouds_dir": {}}
    if speicher:
        jetzt = _time.time()
        for kind, key, _lat, _lon, _name in _plan_weather_fetch_tasks(nah):
            eintrag = speicher.get(f"{kind}|{key}")
            if not wetter_speicher.ist_frisch(eintrag, WEATHER_BRIDGE_MAX_AGE_S, jetzt):
                continue
            try:
                prognosen[kind][key] = wetter_speicher.forecast_aus_json(eintrag["f"])
            except Exception:
                continue            # kaputter Eintrag zählt als "nicht im Zwischenspeicher"

    spannen: dict = {}              # id(Vorhersage) -> (erste Stunde, letzte Stunde)

    def deckt(fc, zeit) -> bool:
        if fc is None or not fc.hourly:
            return False
        if id(fc) not in spannen:
            zeiten = [h.time for h in fc.hourly]
            spannen[id(fc)] = (min(zeiten), max(zeiten))
        erste, letzte = spannen[id(fc)]
        return erste - WEATHER_BRIDGE_COVER_TOLERANCE <= zeit <= letzte + WEATHER_BRIDGE_COVER_TOLERANCE

    mit = 0
    for e in nah:
        zeit = _wetter_termin_zeit(e)
        fc = prognosen["weather"].get(f"{e['observer_lat']:.3f},{e['observer_lon']:.3f}")
        if not deckt(fc, zeit):
            continue
        sun_fc, anti_fc, aero_fc = _lookup_projected_forecasts(
            e, prognosen["sun_dir"], prognosen["antisolar_dir"], prognosen["aerosol"])
        rc_fc = _lookup_red_clouds_forecast(e, prognosen["red_clouds_dir"])
        # Richtungswerte, die den Termin nicht abdecken, gelten als "nicht verfügbar" (kein Fallback)
        sun_fc, anti_fc, aero_fc, rc_fc = (f if deckt(f, zeit) else None for f in (sun_fc, anti_fc, aero_fc, rc_fc))
        if _apply_weather_to_event(e, fc, now_utc, cutoff, aero_fc, sun_fc, anti_fc, rc_fc):
            mit += 1
    dauer = _time.monotonic() - t0
    # Ohne Ortsnamen (AK-13)
    logger.info("BUG-119: Wetter wieder aufgelegt (Auslöser: %s): %d Termine mit gespeichertem Wetter, %d ohne · Dauer %s s",
                ausloeser, mit, len(nah) - mit, ("%.1f" % dauer).replace(".", ","))
    return mit


async def _run_weather_fetch_tasks_with_ceiling(tasks_meta, max_total_seconds: float | None) -> list:
    """
    TASK-100 (aus _fetch_weather_and_aerosol extrahiert, Option A): Baut aus
    `tasks_meta` die parallelen Abruf-Tasks (US-131 Nachtrag: Semaphore-Drosselung),
    löst die effektive Gesamtzeit-Obergrenze auf und führt den BUG-99-Härtungsblock
    aus (asyncio.wait_for()+Timeout+Cancel+Re-Gather). Gibt die rohe `results`-Liste
    zurück, wie sie vorher direkt in _fetch_weather_and_aerosol() vorlag — die
    Umwandlung in die Rückgabetupel bleibt weiterhin Aufgabe von
    _collect_weather_fetch_results() (unverändert, TASK-76).

    BUG-99: Die effektive Obergrenze wird HIER, bei JEDEM Aufruf dieser Funktion,
    aus `max_total_seconds` bzw. (falls None) aus der Modulkonstante
    WEATHER_OVERLAY_MAX_TOTAL_SECONDS aufgelöst — bewusst NICHT als gebundener
    Default-Parameterwert dieser oder der aufrufenden Funktion (Python bindet
    Default-Parameterwerte einmalig beim Modul-Import), damit ein Monkeypatch von
    WEATHER_OVERLAY_MAX_TOTAL_SECONDS (z. B. in Tests wie
    backend/tests/test_bug-99.py) auch weiterhin greift, wenn kein
    max_total_seconds übergeben wird (s. Docstring von
    WEATHER_OVERLAY_MAX_TOTAL_SECONDS für die vollständige Begründung).

    Bei Erreichen der Obergrenze (Weg-Gate-Entscheidung Stephan, BUG-99): Teilergebnis
    wird verwendet — bereits erfolgreich abgeschlossene Fetches behalten ihr Ergebnis,
    nur die zum Abbruchzeitpunkt noch offenen Fetches werden abgebrochen
    (Task.cancel()) und laufen über denselben BaseException-Zweig in
    _collect_weather_fetch_results() in denselben BUG-77-failed_*-Sammelpfad wie ein
    regulärer Fehlschlag (kein separater Fehlerpfad, kein stiller Datenverlust
    bereits erfolgreicher Ergebnisse — Pre-Mortem Szenario 3/4 im BUG-99-Ticket).
    Bewusst NICHT `asyncio.wait_for()` direkt um `asyncio.gather()` OHNE
    Nachbearbeitung: Ein durch `wait_for` bei Zeitüberschreitung abgebrochenes
    `gather()` cancelt zwar automatisch alle noch offenen Kind-Tasks, bereits
    fertige Tasks bleiben dabei aber mit ihrem Ergebnis erhalten — genau dieses
    Verhalten wird unten per erneutem `asyncio.gather(*tasks,
    return_exceptions=True)` nach dem Cancel explizit eingesammelt, damit die
    bereits fertigen Ergebnisse tatsächlich zurückgegeben werden (nicht nur
    theoretisch erhalten bleiben, sondern auch abgefragt werden — vermeidet
    zusätzlich "Task exception was never retrieved"-Warnungen). Dieses Muster
    wurde vorab isoliert per Spike bestätigt (Ticket-Historie BUG-99).
    """
    # US-131 Nachtrag: Drosselt die Anzahl GLEICHZEITIG laufender externer Requests
    # (s. WEATHER_API_MAX_CONCURRENT_REQUESTS) — asyncio.gather() plant weiterhin
    # ALLE Calls ein, das Semaphore lässt aber nie mehr als die konfigurierte
    # Obergrenze tatsächlich parallel gegen die Open-Meteo-API laufen. Zusätzliches
    # zeitliches Pacing (s. _run_one_weather_fetch()) erzwingt einen Mindestabstand
    # zwischen zwei Calls in DEMSELBEN Slot (WEATHER_API_REQUEST_PACING_SECONDS).
    semaphore = asyncio.Semaphore(WEATHER_API_MAX_CONCURRENT_REQUESTS)

    # BUG-99: effektive Obergrenze zur AUFRUFZEIT auflösen (nicht als gebundener
    # Default-Parameterwert), damit ein Monkeypatch von WEATHER_OVERLAY_MAX_TOTAL_SECONDS
    # (z. B. in Tests) tatsächlich greift, auch wenn kein max_total_seconds übergeben wird.
    effective_ceiling = (
        WEATHER_OVERLAY_MAX_TOTAL_SECONDS if max_total_seconds is None else max_total_seconds
    )

    tasks = [
        asyncio.ensure_future(_run_one_weather_fetch(kind, lat, lon, semaphore))
        for (kind, _key, lat, lon, _name) in tasks_meta
    ]
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=effective_ceiling
        )
    except asyncio.TimeoutError:
        still_open = sum(1 for t in tasks if not t.done())
        logger.warning(
            "BUG-99: Wetter-Overlay-Gesamtzeit-Obergrenze (%.1fs) erreicht — %d von %d "
            "Abrufen noch offen, werden abgebrochen. Bereits erfolgreiche Ergebnisse "
            "bleiben erhalten.",
            effective_ceiling, still_open, len(tasks),
        )
        for t in tasks:
            if not t.done():
                t.cancel()
        # Bereits fertige Tasks behalten ihr Ergebnis; abgebrochene Tasks liefern
        # asyncio.CancelledError als "Ergebnis" (return_exceptions=True) — s.
        # _collect_weather_fetch_results() (BaseException-Zweig, nicht nur Exception).
        results = await asyncio.gather(*tasks, return_exceptions=True)

    return results


def _sortiere_wetter_aufgaben(tasks_meta: list, zeiten: dict) -> list:
    """
    BUG-117 (aus _plan_weather_fetch_tasks herausgelöst, rein strukturell): Dringlichkeit: Termine der nächsten
    Stunden zuerst, Standortwert vor den Richtungswerten. list.sort ist stabil: innerhalb gleicher Dringlichkeit
    bleibt die bisherige Reihenfolge erhalten. Sortiert in place und gibt dieselbe Liste zurück.
    """
    grenze = datetime.now(timezone.utc) + timedelta(hours=WEATHER_NEAR_WINDOW_HOURS)
    tasks_meta.sort(key=lambda m: (
        0 if zeiten[(m[0], m[1])] <= grenze else 1,
        0 if m[0] == "weather" else 1,
        zeiten[(m[0], m[1])],
    ))
    return tasks_meta


def _plan_weather_fetch_tasks(near_events, fruehester: Optional[dict] = None) -> list:
    """
    TASK-76 (aus _fetch_weather_and_aerosol extrahiert): Plant die abzurufenden
    Wetter-/Aerosol-/Richtungs-Tasks für `near_events`, dedupliziert pro
    Art+Koordinate.

    Gibt tasks_meta zurück: Liste aus (kind, key, lat, lon, location_name) je
    geplantem Abruf.

    BUG-117: (1) Die Liste ist nach Dringlichkeit sortiert: zuerst Abrufe für Termine der nächsten
    WEATHER_NEAR_WINDOW_HOURS Stunden (heute/morgen), davon zuerst der Standortwert vor den Richtungswerten,
    danach die späteren Tage. Reicht das Zeitbudget nicht, fallen so die spätesten Termine weg.
    (2) Rote-Wolken-Punkte werden auf ein gröberes Raster zusammengefasst (_red_clouds_grid_key()).
    (3) Optional füllt `fruehester` {(Art, Schlüssel): frühester Termin} für den Zwischenspeicher/die Staffelung.
    """
    tasks_meta: list = []
    zeiten: dict = fruehester if fruehester is not None else {}

    def _merke(kind: str, key: str, e) -> None:
        t = _wetter_termin_zeit(e)
        alt = zeiten.get((kind, key))
        if alt is None or t < alt:
            zeiten[(kind, key)] = t

    seen: dict = {
        "weather": set(), "aerosol": set(), "sun_dir": set(), "antisolar_dir": set(),
        "red_clouds_dir": set(),  # BUG-108
    }

    for e in near_events:
        obs_key = f"{e['observer_lat']:.3f},{e['observer_lon']:.3f}"
        _merke("weather", obs_key, e)
        if obs_key not in seen["weather"]:
            seen["weather"].add(obs_key)
            tasks_meta.append(("weather", obs_key, e["observer_lat"], e["observer_lon"], e["location_name"]))

        # US-131: Goldene-Stunde-Projektion (sun_dir/antisolar_dir/aerosol) — gibt
        # None zurück für Blaue-Stunde-Events (RED_CLOUDS), bewusst kein `continue`
        # mehr davor (BUG-108): der RED_CLOUDS-Zweig unten muss für genau diese
        # Events trotzdem laufen.
        proj = _cloud_mood_projection_points(e)
        if proj is not None:
            (sun_lat, sun_lon), (anti_lat, anti_lon) = proj
            sun_key = _projected_point_cache_key(sun_lat, sun_lon)
            anti_key = _projected_point_cache_key(anti_lat, anti_lon)
            _merke("sun_dir", sun_key, e)
            _merke("antisolar_dir", anti_key, e)
            _merke("aerosol", anti_key, e)
            if sun_key not in seen["sun_dir"]:
                seen["sun_dir"].add(sun_key)
                tasks_meta.append(("sun_dir", sun_key, sun_lat, sun_lon, e["location_name"]))
            if anti_key not in seen["antisolar_dir"]:
                seen["antisolar_dir"].add(anti_key)
                tasks_meta.append(("antisolar_dir", anti_key, anti_lat, anti_lon, e["location_name"]))
            if anti_key not in seen["aerosol"]:
                seen["aerosol"].add(anti_key)
                tasks_meta.append(("aerosol", anti_key, anti_lat, anti_lon, e["location_name"]))

        # BUG-108: eigener RED_CLOUDS-Projektionspunkt (Sonnenrichtung/
        # celestial_azimuth, 100 km) — unabhängig vom Goldene-Stunde-Zweig oben, da
        # nur Blaue-Stunde-Events qualifizieren (_GOLDEN_HOUR_TYPES/_BLUE_HOUR_TYPES
        # sind disjunkt, beide Zweige können pro Event nie gleichzeitig Tasks
        # liefern). Nutzt denselben _projected_point_cache_key()-Dedup-Mechanismus
        # wie die Goldene-Stunde-Projektion (Pre-Mortem Szenario 1: kein neuer,
        # ungehärteter Pfad).
        rc_point = _red_clouds_projection_point(e)
        if rc_point is not None:
            # BUG-117: gröberes Raster NUR für Rote Wolken (Zusammenfassen über die Rasterzelle)
            rc_lat, rc_lon = rc_point
            rc_key = _red_clouds_grid_key(rc_lat, rc_lon)
            _merke("red_clouds_dir", rc_key, e)
            if rc_key not in seen["red_clouds_dir"]:
                seen["red_clouds_dir"].add(rc_key)
                tasks_meta.append(("red_clouds_dir", rc_key, rc_lat, rc_lon, e["location_name"]))

    return _sortiere_wetter_aufgaben(tasks_meta, zeiten)


import contextvars as _contextvars
import time as _time

_feed_ausloeser_var: "_contextvars.ContextVar" = _contextvars.ContextVar("feed_ausloeser", default="unbekannt")
"""BUG-119: Wer den Feed neu lädt ("start" | "vorberechnung" | "einzel-ort" | "sichtachsen"). Nur für die Log-Zeile;
Aufrufer setzen es vor dem Neuladen (Kontextvariablen werden an Worker-Threads weitergegeben)."""


class _WetterZaehler:
    """US-141 Baustein 3 (AK-104): zählt die Anfragen EINES Wetterlaufs (jede Anfrage, auch Wiederholungen nach
    429 und fehlgeschlagene), die abgelehnten (HTTP 429) und die Anfragen je Art (weather/aerosol/...).
    Wird über eine Kontextvariable an die Abruf-Aufgaben weitergereicht (kostet nichts und braucht keine
    Parameter in den bestehenden Funktionen). Enthält keine Ortsnamen."""

    def __init__(self) -> None:
        self.anfragen = 0
        self.abgelehnt = 0
        self.je_art: Dict[str, int] = {}
        self.t0 = _time.monotonic()

    def anfrage(self, art: str) -> None:
        self.anfragen += 1
        self.je_art[art] = self.je_art.get(art, 0) + 1

    def zeile(self, name: str) -> str:
        anteil = (100.0 * self.abgelehnt / self.anfragen) if self.anfragen else 0.0
        arten = ", ".join("%s %d" % (k, v) for k, v in sorted(self.je_art.items())) or "–"
        return "Wetterlauf %s: %d Anfragen, davon %d abgelehnt (429), Anteil %s %% · Dauer %s s · nach Art: %s" % (
            name, self.anfragen, self.abgelehnt, ("%.1f" % anteil).replace(".", ","),
            ("%.1f" % (_time.monotonic() - self.t0)).replace(".", ","), arten)


_wetter_zaehler_var: "_contextvars.ContextVar" = _contextvars.ContextVar("wetter_zaehler", default=None)


class _WetterLaufAbgebrochen(Exception):
    """BUG-117: Dieser Abruf wurde gar nicht erst gestellt, weil die Notbremse den Lauf beendet hat."""


def _wetter_fehlerart(exc: BaseException) -> tuple[str, bool]:
    """BUG-117: Ordnet einen endgültig fehlgeschlagenen Abruf in Klartext ein. Gibt (Bezeichnung, systemisch)
    zurück; "systemisch" heißt: spricht für ein Problem des Dienstes bzw. der Verbindung insgesamt (nicht für einen
    einzelnen kaputten Ort) und zählt für die Notbremse."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code if exc.response is not None else None
        if code == 429:
            return "Zu viele Anfragen (429)", True
        if code in (502, 503, 504):
            return "Dienst nicht verfügbar (%d)" % code, True
        return "HTTP-Fehler %s" % code, False
    if isinstance(exc, httpx.TimeoutException):
        return "Zeitüberschreitung", True
    if isinstance(exc, httpx.TransportError):
        return "Verbindung abgelehnt oder nicht erreichbar", True
    return "Sonstiger Fehler", False


class _WetterLaufZustand:
    """BUG-117: Zustand EINES Wetterlaufs (über eine Kontextvariable an die Abruf-Aufgaben weitergereicht, wie der
    Zähler). Führt die Notbremse (Fehlschläge in Folge) und sammelt die Ursachen für die Statusmeldung."""

    def __init__(self) -> None:
        self.in_folge = 0
        self.abgebrochen = False
        self.abbruch_grund: Optional[str] = None
        self.fehlgeschlagen = 0
        self.ursachen: Dict[str, int] = {}
        self.ausloeser = "cron"                 # BUG-117 Nachbesserung: Auslöser des Laufs (für den Wiederholungsversuch)
        self.retry_zeit_berechnet = False
        self.retry_zeit: Optional[datetime] = None

    def erfolg(self) -> None:
        self.in_folge = 0

    def fehler(self, exc: BaseException) -> None:
        art, systemisch = _wetter_fehlerart(exc)
        self.fehlgeschlagen += 1
        self.ursachen[art] = self.ursachen.get(art, 0) + 1
        self.in_folge = self.in_folge + 1 if systemisch else 0
        if not self.abgebrochen and self.in_folge >= WEATHER_ABORT_AFTER_CONSECUTIVE_FAILURES:
            self.abgebrochen = True
            self.abbruch_grund = art
            logger.warning("BUG-117: Notbremse: %d Abrufe in Folge fehlgeschlagen (%s); der Wetterlauf wird "
                           "vorzeitig beendet.", self.in_folge, art)


_wetter_lauf_var: "_contextvars.ContextVar" = _contextvars.ContextVar("wetter_lauf", default=None)


def _naechster_planlauf(jetzt: datetime) -> datetime:
    """Nächster planmäßiger Wetterlauf nach `jetzt` (Berliner Zeit): alle 3 Stunden zur Minute WEATHER_CRON_MINUTE
    (Stunden 0, 3, 6, ...), passend zum Planer-Eintrag in _startup_setup_scheduler()."""
    n = jetzt.replace(minute=WEATHER_CRON_MINUTE, second=0, microsecond=0)
    while n <= jetzt or n.hour % 3 != 0:
        n = n + timedelta(hours=1)
    return n


def _notbremse_retry_zeit(lauf: "_WetterLaufZustand") -> Optional[datetime]:
    """BUG-117 Nachbesserung: Zeitpunkt des Wiederholungsversuchs nach einer Notbremse oder None, wenn keiner
    vorgesehen ist. Regeln: nur wenn der Planer läuft; höchstens einer je planmäßigem Lauf (kein Retry nach einem
    Retry, nicht noch einer, wenn schon einer angesetzt wurde); keiner, wenn innerhalb von
    WEATHER_NOTBREMSE_RETRY_SKIP_IF_NEXT_RUN_WITHIN_S ohnehin ein planmäßiger Lauf ansteht. Das Ergebnis wird
    einmal je Lauf berechnet, damit Statustext und tatsächlich angesetzter Lauf übereinstimmen."""
    if lauf.retry_zeit_berechnet:
        return lauf.retry_zeit
    lauf.retry_zeit_berechnet = True
    lauf.retry_zeit = None
    if not lauf.abgebrochen or lauf.ausloeser == WEATHER_NOTBREMSE_RETRY_TRIGGER or _weather_retry_verbraucht:
        return None
    try:
        if not scheduler.running:
            return None
        from zoneinfo import ZoneInfo
        jetzt = datetime.now(ZoneInfo("Europe/Berlin"))
        if (_naechster_planlauf(jetzt) - jetzt).total_seconds() <= WEATHER_NOTBREMSE_RETRY_SKIP_IF_NEXT_RUN_WITHIN_S:
            return None
        lauf.retry_zeit = jetzt + timedelta(seconds=WEATHER_NOTBREMSE_RETRY_DELAY_S)
    except Exception:
        lauf.retry_zeit = None
    return lauf.retry_zeit


def _notbremse_retry_ansetzen(lauf: "_WetterLaufZustand") -> bool:
    """BUG-117 Nachbesserung: Setzt den Wiederholungsversuch über den vorhandenen Planer (APScheduler, einmaliger
    "date"-Eintrag) an. Der Lauf selbst geht wie jeder andere durch _weather_overlay() und damit durch die
    bestehende Lauf-Sperre (nie zwei Wetterläufe gleichzeitig)."""
    global _weather_retry_verbraucht
    zeit = _notbremse_retry_zeit(lauf)
    if zeit is None or _weather_retry_verbraucht:
        return False
    try:
        scheduler.add_job(_weather_overlay, "date", run_date=zeit, kwargs={"triggered_by": WEATHER_NOTBREMSE_RETRY_TRIGGER},
                          id=_WEATHER_RETRY_JOB_ID, replace_existing=True, misfire_grace_time=600)
    except Exception as exc:
        logger.warning("BUG-117: Wiederholungsversuch konnte nicht angesetzt werden: %s", exc)
        return False
    _weather_retry_verbraucht = True
    logger.info("BUG-117: Notbremse - Wiederholungsversuch des Wetterlaufs für %s angesetzt.", zeit.strftime("%H:%M:%S"))
    return True


def _naechster_wetterlauf_text(lauf: Optional["_WetterLaufZustand"] = None) -> str:
    """Uhrzeit des nächsten Versuchs für die Statusmeldung: der Wiederholungsversuch nach der Notbremse, falls
    einer vorgesehen ist, sonst der nächste reguläre Wetterlauf (alle 3 Stunden zur Minute WEATHER_CRON_MINUTE,
    Berliner Zeit)."""
    try:
        from zoneinfo import ZoneInfo
        if lauf is not None:
            zeit = _notbremse_retry_zeit(lauf)
            if zeit is not None:
                return "ca. %s Uhr (Berliner Zeit, Wiederholungsversuch)" % zeit.strftime("%H:%M")
        n = _naechster_planlauf(datetime.now(ZoneInfo("Europe/Berlin")))
        return "ca. %s Uhr (Berliner Zeit)" % n.strftime("%H:%M")
    except Exception:
        return "beim nächsten 3-Stunden-Lauf"


def _wetter_fehlertext(error_msg: str, lauf: "_WetterLaufZustand") -> str:
    """BUG-117 AK-5/AK-7: Ergänzt die Fehlermeldung um die Hauptursache in Klartext (mit Anteil) und, bei
    vorzeitigem Abbruch, um den Grund und die Uhrzeit des nächsten Versuchs."""
    text = error_msg
    if lauf.abgebrochen:
        limit = lauf.abbruch_grund and lauf.abbruch_grund.startswith("Zu viele")
        kopf = ("Wetter: Wetterdienst-Limit erreicht" if limit
                else "Wetter: Wetterdienst nicht erreichbar oder überlastet")
        text = "%s. Lauf nach %d Fehlschlägen in Folge vorzeitig beendet (%s). Nächster Versuch %s. | %s" % (
            kopf, WEATHER_ABORT_AFTER_CONSECUTIVE_FAILURES, lauf.abbruch_grund, _naechster_wetterlauf_text(lauf),
            error_msg.replace("Wetter: ", "", 1))
    if lauf.ursachen and lauf.fehlgeschlagen:
        haupt, n = max(lauf.ursachen.items(), key=lambda kv: kv[1])
        text += "; Hauptursache: %s (%d von %d fehlgeschlagenen Abrufen, %s %%)" % (
            haupt, n, lauf.fehlgeschlagen, ("%.0f" % (100.0 * n / lauf.fehlgeschlagen)))
    return text


def _wetter_tagesstand_buchen(zaehler: "_WetterZaehler") -> Optional[dict]:
    """BUG-117 AK-3/AK-8/AK-12: Bucht die Anfragen dieses Laufs auf den Tagesstand (Datei im Cache-Ordner)."""
    if not _wetter_speicher_erlaubt():
        return None
    try:
        return wetter_speicher.tagesstand_buchen(
            _CACHE_DIR, "ortswetter", zaehler.anfragen, zaehler.abgelehnt, wetter_speicher.gewichtet(zaehler.je_art))
    except Exception as exc:
        logger.warning("BUG-117: Tagesstand konnte nicht gespeichert werden: %s", exc)
        return None


def _wetter_scout_buchen() -> None:
    """BUG-117: Bucht die Wetteranfragen des Scouts (Entdecken) auf den Tagesstand: sie zählen gegen dasselbe
    Tageslimit. Der Scout-Zähler wird hier am Ende entnommen (gelesen und auf null gesetzt)."""
    if not _wetter_speicher_erlaubt():
        return
    try:
        from discover import pipeline_base
        # BUG-117 Nachfund 2: lesen UND zurücksetzen in einem Schritt: jede Anfrage wird genau einmal gebucht
        n, a = pipeline_base.zaehler_entnehmen()
        d = wetter_speicher.tagesstand_buchen(_CACHE_DIR, "scout", n, a, n * wetter_speicher.GEWICHT_WETTER)
        logger.info("%s", wetter_speicher.tagesstand_text(d))
    except Exception as exc:
        logger.warning("BUG-117: Scout-Verbrauch konnte nicht gebucht werden: %s", exc)


async def _run_one_weather_fetch(kind: str, lat: float, lon: float, semaphore: "asyncio.Semaphore"):
    """
    TASK-76 (aus _fetch_weather_and_aerosol._run_one extrahiert): Führt EINEN
    Wetter-/Aerosol-Fetch gedrosselt über `semaphore` aus (explizit als Parameter,
    nicht als Closure — Pre-Mortem TASK-76: die try/finally-Pacing-Struktur bleibt
    dabei unverändert 1:1 erhalten).

    US-131 2. Nachtrag: Der `finally`-Block pausiert IMMER um
    WEATHER_API_REQUEST_PACING_SECONDS — bei Erfolg UND bei Fehlschlag — bevor die
    Semaphore wieder freigegeben wird, damit ein frei gewordener Slot nicht sofort
    wieder feuert. Ein fehlgeschlagener Call zählt bei der externen API ebenfalls
    als Request.

    BUG-83 (Option B, Weg-Gate 2026-07-21): Bei HTTP 429 (Too Many Requests) wird
    derselbe Fetch bis zu WEATHER_API_MAX_RETRIES_ON_429-mal automatisch mit
    steigender Wartezeit (WEATHER_API_RETRY_BACKOFF_BASE_SECONDS × Versuchsnummer)
    wiederholt, BEVOR der Task endgültig als fehlgeschlagen gilt — einheitlich für
    ALLE Abruf-Arten (weather/aerosol/sun_dir/antisolar_dir), da alle diesen einen
    Helfer nutzen (Pre-Mortem Szenario 3). Andere Fehler (Timeout, Verbindungsfehler,
    sonstige HTTP-Status) werden weiterhin NICHT wiederholt — das bestehende
    BUG-77-Sichtbarkeits-Verhalten (sofortiger, sichtbarer Fehlschlag im UI) bleibt
    für diese Fälle unverändert erhalten (Regressions-Schutz, s. Akzeptanzkriterium).
    """
    async with semaphore:
        # BUG-117: Hat die Notbremse den Lauf beendet, wird gar nicht erst angefragt (kein Abruf, kein Pacing).
        lauf = _wetter_lauf_var.get()
        if lauf is not None and lauf.abgebrochen:
            raise _WetterLaufAbgebrochen("Wetterlauf vorzeitig beendet (Notbremse)")
        attempt = 0
        try:
            while True:
                zaehler = _wetter_zaehler_var.get()
                if zaehler is not None:
                    zaehler.anfrage(kind)            # US-141 AK-104: jede Anfrage zählt, auch Wiederholungen
                try:
                    if kind == "aerosol":
                        ergebnis = await fetch_aerosol_forecast(lat, lon, days=7)
                    else:
                        ergebnis = await fetch_weather_forecast(lat, lon, days=7)
                    if lauf is not None:
                        lauf.erfolg()                # BUG-117: ein Erfolg setzt die Fehler-in-Folge-Zählung zurück
                    return ergebnis
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code if exc.response is not None else None
                    if status_code == 429 and zaehler is not None:
                        zaehler.abgelehnt += 1
                    if (status_code == 429 and attempt < WEATHER_API_MAX_RETRIES_ON_429
                            and not (lauf is not None and lauf.abgebrochen)):
                        attempt += 1
                        backoff = WEATHER_API_RETRY_BACKOFF_BASE_SECONDS * attempt
                        logger.warning(
                            "  %s: HTTP 429 (Too Many Requests), Retry %d/%d nach %.1fs",
                            kind, attempt, WEATHER_API_MAX_RETRIES_ON_429, backoff,
                        )
                        await asyncio.sleep(backoff)
                        continue
                    raise
        except Exception as exc:
            if lauf is not None:
                lauf.fehler(exc)                     # BUG-117: Ursache merken, Notbremse prüfen
            raise
        finally:
            await asyncio.sleep(WEATHER_API_REQUEST_PACING_SECONDS)


def _collect_weather_fetch_results(tasks_meta, results) -> tuple:
    """
    TASK-76 (aus _fetch_weather_and_aerosol extrahiert): Ordnet die
    asyncio.gather-Ergebnisse `results` anhand von `tasks_meta` (per zip, gleiche
    Reihenfolge/Liste wie beim gather-Aufruf — Pre-Mortem TASK-76: sonst werden
    Ergebnisse falschen Locations/Kinds zugeordnet) den passenden
    Forecast-Dicts/Fehl-Listen zu.

    Gibt zurück: (loc_forecasts, aerosol_forecasts, sun_dir_forecasts,
    antisolar_dir_forecasts, red_clouds_dir_forecasts, failed_locations,
    failed_aerosol_locations, failed_sun_dir_locations,
    failed_antisolar_dir_locations, failed_red_clouds_dir_locations)

    BUG-108: red_clouds_dir_forecasts/failed_red_clouds_dir_locations neu — RED_CLOUDS-
    Projektionspunkt (eigene Kind "red_clouds_dir"), läuft durch denselben
    BaseException-/BUG-77-Sammelpfad wie die drei bestehenden Abruf-Arten (kein
    separater, ungehärteter Fehlerpfad).
    """
    loc_forecasts: dict = {}  # Fotografen-Standort-Wetter
    aerosol_forecasts: dict = {}  # US-130/US-131: am Gegenrichtungs-/Antisolarpunkt
    sun_dir_forecasts: dict = {}  # US-131: Wetter in Sonnenrichtung (GOLDEN_CLOUDS)
    antisolar_dir_forecasts: dict = {}  # US-131: Wetter in Gegenrichtung (RED_SKY)
    red_clouds_dir_forecasts: dict = {}  # BUG-108: Wetter in Sonnenrichtung, 100 km (RED_CLOUDS)
    failed_locations: list = []  # BUG-77: fehlgeschlagener Wetter-Abruf
    failed_aerosol_locations: list = []  # US-130: fehlgeschlagener Aerosol-Abruf
    failed_sun_dir_locations: list = []  # US-131: fehlgeschlagener Wolken-Abruf Sonnenrichtung
    failed_antisolar_dir_locations: list = []  # US-131: fehlgeschlagener Wolken-Abruf Gegenrichtung
    failed_red_clouds_dir_locations: list = []  # BUG-108: fehlgeschlagener Wolken-Abruf RED_CLOUDS-Punkt

    for (kind, key, _lat, _lon, name), result in zip(tasks_meta, results):
        # BUG-99: BaseException statt Exception — asyncio.CancelledError (das ein per
        # Task.cancel() abgebrochener Fetch bei Erreichen der Gesamtzeit-Obergrenze als
        # "Ergebnis" liefert, s. _fetch_weather_and_aerosol()) erbt in Python 3.8+ von
        # BaseException, NICHT von Exception — mit dem alten isinstance(..., Exception)-
        # Check wäre ein abgebrochener Fetch hier durchgerutscht und das CancelledError-
        # Objekt selbst als "Forecast-Ergebnis" in loc_forecasts/... gelandet, statt in
        # denselben BUG-77-failed_*-Sammelpfad wie ein regulärer Fehlschlag zu laufen.
        if isinstance(result, BaseException):
            logger.warning("  %s für %s fehlgeschlagen: %s", kind, name, result)
            if kind == "weather":
                failed_locations.append(name)
            elif kind == "aerosol":
                # US-130 AK-5: Ein fehlgeschlagener Aerosol-Abruf ist NICHT fatal — RED_SKY
                # fällt für diese Location sauber auf den reinen Wolken-Check zurück.
                failed_aerosol_locations.append(name)
            elif kind == "sun_dir":
                # US-131 AK-11: Fehlgeschlagener Wolken-Abruf in Sonnenrichtung ist NICHT
                # fatal — GOLDEN_CLOUDS gilt für dieses Event als "Signal nicht verfügbar",
                # kein Fallback auf den Fotografen-Standort-Wert.
                failed_sun_dir_locations.append(name)
            elif kind == "antisolar_dir":
                failed_antisolar_dir_locations.append(name)
            else:  # red_clouds_dir (BUG-108) — analog: RED_CLOUDS gilt für dieses
                # Event als "Signal nicht verfügbar", kein Fallback (Weg-Gate 2026-08-23).
                failed_red_clouds_dir_locations.append(name)
            continue

        if kind == "weather":
            loc_forecasts[key] = result
            logger.info("  Wetter für %s: OK", name)
        elif kind == "aerosol":
            aerosol_forecasts[key] = result
        elif kind == "sun_dir":
            sun_dir_forecasts[key] = result
        elif kind == "antisolar_dir":
            antisolar_dir_forecasts[key] = result
        else:  # red_clouds_dir (BUG-108)
            red_clouds_dir_forecasts[key] = result

    return (
        loc_forecasts, aerosol_forecasts, sun_dir_forecasts, antisolar_dir_forecasts,
        red_clouds_dir_forecasts,
        failed_locations, failed_aerosol_locations, failed_sun_dir_locations,
        failed_antisolar_dir_locations, failed_red_clouds_dir_locations,
    )


def _build_weather_error_message(
    failed_locations, failed_aerosol_locations,
    failed_sun_dir_locations=None, failed_antisolar_dir_locations=None,
    failed_red_clouds_dir_locations=None,
) -> str | None:
    """
    TASK-74 (aus _weather_overlay extrahiert): Baut die BUG-77/US-130/US-131/BUG-108-
    Fehlermeldung für Teil-/Totalausfall des Wetter-, Aerosol- und/oder
    Wolken-Projektions-Abrufs. Gibt None zurück, wenn alle Listen leer sind (kein
    Fehler).

    US-131: failed_sun_dir_locations/failed_antisolar_dir_locations sind optional
    (Default None → wie leere Liste behandelt), damit bestehende Aufrufer mit der
    alten 2-Parameter-Signatur (BUG-77/US-130) unverändert weiterlaufen. BUG-108:
    failed_red_clouds_dir_locations ebenso optional, aus demselben Grund.
    """
    failed_sun_dir_locations = failed_sun_dir_locations or []
    failed_antisolar_dir_locations = failed_antisolar_dir_locations or []
    failed_red_clouds_dir_locations = failed_red_clouds_dir_locations or []
    if (
        not failed_locations
        and not failed_aerosol_locations
        and not failed_sun_dir_locations
        and not failed_antisolar_dir_locations
        and not failed_red_clouds_dir_locations
    ):
        return None
    parts = []
    if failed_locations:
        names = ", ".join(failed_locations[:5])
        if len(failed_locations) > 5:
            names += f" …und {len(failed_locations) - 5} weitere"
        parts.append(f"Wetterdaten fehlgeschlagen für: {names}")
    if failed_aerosol_locations:
        names = ", ".join(failed_aerosol_locations[:5])
        if len(failed_aerosol_locations) > 5:
            names += f" …und {len(failed_aerosol_locations) - 5} weitere"
        parts.append(f"Aerosoldaten fehlgeschlagen für: {names}")
    if failed_sun_dir_locations:
        names = ", ".join(failed_sun_dir_locations[:5])
        if len(failed_sun_dir_locations) > 5:
            names += f" …und {len(failed_sun_dir_locations) - 5} weitere"
        parts.append(f"Wolkenwert Sonnenrichtung fehlgeschlagen für: {names}")
    if failed_antisolar_dir_locations:
        names = ", ".join(failed_antisolar_dir_locations[:5])
        if len(failed_antisolar_dir_locations) > 5:
            names += f" …und {len(failed_antisolar_dir_locations) - 5} weitere"
        parts.append(f"Wolkenwert Gegenrichtung fehlgeschlagen für: {names}")
    if failed_red_clouds_dir_locations:
        names = ", ".join(failed_red_clouds_dir_locations[:5])
        if len(failed_red_clouds_dir_locations) > 5:
            names += f" …und {len(failed_red_clouds_dir_locations) - 5} weitere"
        parts.append(f"Wolkenwert Rote-Wolken-Projektionspunkt fehlgeschlagen für: {names}")
    return "Wetter: Fehler — " + "; ".join(parts)


async def _weather_overlay(triggered_by: str = "cron") -> None:
    """US-141 AK-104: Hülle um den eigentlichen Wetterlauf. Zählt alle Wetter-Anfragen des Laufs und schreibt am
    Ende genau EINE Zählzeile (Anfragen, abgelehnt/429, Anteil, Dauer) — auch bei Abbruch oder Fehler.

    BUG-117: (1) Es läuft nie mehr als ein Wetterlauf gleichzeitig (AK-6). Ein zweiter Auslöser (Start,
    Vorberechnung, Takt) legt sich dahinter: nach dem laufenden Lauf folgt höchstens EIN Nachlauf (der dank
    Zwischenspeicher kaum Abrufe kostet), außer die Notbremse hat den Lauf beendet. (2) Die Zählzeile nennt
    zusätzlich den Tagesstand beim Wetterdienst (AK-12)."""
    global _weather_run_active, _weather_run_pending, _weather_retry_verbraucht
    if _weather_run_active:
        _weather_run_pending = True
        logger.info("BUG-117: Wetterlauf läuft bereits, Auslöser '%s' wird zusammengelegt (höchstens ein Nachlauf).",
                    triggered_by)
        return
    _weather_run_active = True
    if triggered_by == "cron":
        _weather_retry_verbraucht = False      # neuer planmäßiger Lauf: wieder ein Wiederholungsversuch möglich
    try:
        while True:
            _weather_run_pending = False
            zaehler = _WetterZaehler()
            lauf = _WetterLaufZustand()
            lauf.ausloeser = triggered_by
            token = _wetter_zaehler_var.set(zaehler)
            token_lauf = _wetter_lauf_var.set(lauf)
            try:
                await _weather_overlay_lauf(triggered_by)
            finally:
                _wetter_lauf_var.reset(token_lauf)
                _wetter_zaehler_var.reset(token)
                zeile = zaehler.zeile("Ortswetter (Auslöser: %s)" % triggered_by)
                tag = _wetter_tagesstand_buchen(zaehler)
                if tag is not None:
                    zeile += " · " + wetter_speicher.tagesstand_text(tag)
                logger.info("%s", zeile)
            # BUG-117 Nachfund 1: auch nach einer Notbremse folgt der vorgemerkte Nachlauf (ein neu geladener Feed
            # wäre sonst bis zum nächsten 3-Stunden-Takt ohne Wetter). Er läuft nacheinander, nie parallel (AK-6);
            # endet er wieder mit Notbremse und ist nichts Neues vorgemerkt, ist Schluss.
            if not _weather_run_pending:
                # BUG-117 Nachbesserung: Endet der letzte Lauf mit Notbremse, folgt (höchstens) ein Wiederholungsversuch
                # über den Planer; ein Lauf ohne Notbremse hebt die Sperre für den nächsten Fall wieder auf.
                if lauf.abgebrochen:
                    _notbremse_retry_ansetzen(lauf)
                else:
                    _weather_retry_verbraucht = False
                break
            triggered_by = "nachlauf"
    finally:
        _weather_run_active = False
        _weather_run_pending = False


async def _weather_overlay_lauf(triggered_by: str = "cron") -> None:
    """
    Holt Wetter-Daten für Events in den nächsten 3 Tagen und
    aktualisiert weather_score + overall_score in _feed_cache.
    Schnell: nur wenige Locations, nur 7-Tage-Forecast.

    triggered_by: BUG-106 (AK4) — Herkunft des Laufs fürs Log ("startup" |
    "cron", Default "cron" für Cron-/Precompute-Läufe), damit ein Abbruch kurz
    nach einem Deploy im Log nicht mit einem echten API-Ausfall verwechselt wird.
    """
    global _weather_updated_at

    logger.info("Wetter-Overlay-Lauf gestartet (Auslöser: %s)", triggered_by)

    t0 = _job_start("weather")
    if not _feed_cache:
        _job_done("weather", t0)
        return

    now_utc = datetime.now(timezone.utc)
    cutoff  = now_utc + timedelta(days=3)

    # Relevante Events: nächste 3 Tage
    # US-141 (Gruppe B): Wetter wird nur für aktive Orte abgerufen.
    pausiert = _pausierte_ort_ids()
    near_events = [
        e for e in _feed_cache
        if datetime.fromisoformat(e["shoot_time"]) <= cutoff
        and datetime.fromisoformat(e["shoot_time"]) >= now_utc - timedelta(hours=1)
        and e.get("location_id") not in pausiert
    ]

    if not near_events:
        logger.info("Wetter-Overlay: keine Events in T+3, übersprungen")
        _weather_updated_at = now_utc
        _job_done("weather", t0)
        return

    (
        loc_forecasts, aerosol_forecasts, sun_dir_forecasts, antisolar_dir_forecasts,
        red_clouds_dir_forecasts,
        failed_locations, failed_aerosol_locations, failed_sun_dir_locations,
        failed_antisolar_dir_locations, failed_red_clouds_dir_locations,
    ) = await _fetch_weather_and_aerosol(near_events)
    # Anzahl unique Locations: jede unique Location landet entweder in loc_forecasts
    # (Wetter-Abruf erfolgreich) oder in failed_locations (fehlgeschlagen) — disjunkt.
    unique_location_count = len(loc_forecasts) + len(failed_locations)

    # Scores in _feed_cache aktualisieren
    updated = 0
    for e in _feed_cache:
        if e.get("location_id") in pausiert:
            continue
        key = f"{e['observer_lat']:.3f},{e['observer_lon']:.3f}"
        # US-131: pro Event den projizierten Sonnenrichtungs-/Gegenrichtungspunkt
        # nachschlagen (gemeinsamer Helfer mit _weather_overlay_single(), AK-4/AK-10;
        # Refactor-Check 2026-07-14: vorher hier dupliziert).
        sun_fc, anti_fc, aero_fc = _lookup_projected_forecasts(
            e, sun_dir_forecasts, antisolar_dir_forecasts, aerosol_forecasts
        )
        # BUG-108: eigenständiger RED_CLOUDS-Projektionspunkt (Sonnenrichtung, 100 km)
        red_clouds_fc = _lookup_red_clouds_forecast(e, red_clouds_dir_forecasts)
        if _apply_weather_to_event(
            e, loc_forecasts.get(key), now_utc, cutoff, aero_fc, sun_fc, anti_fc, red_clouds_fc
        ):
            updated += 1

    # US-109: GOLDEN_CLOUDS- und Himmelsröte-Events erzeugen
    _inject_cloud_mood_events()

    _weather_updated_at = now_utc
    logger.info("Wetter-Overlay: %d Events aktualisiert (%d unique Locations)", updated, unique_location_count)

    # BUG-77: Teil- oder Totalausfall des Wetter-Abrufs sichtbar machen, statt
    # unbedingt "done" zu melden — bestehenden Statuswert "error" wiederverwenden.
    # US-130/US-131: Aerosol- und Wolken-Projektions-Ausfälle laufen über denselben
    # Sichtbarkeits-Mechanismus mit, damit ein Ausfall der Wetter-/Air-Quality-API an
    # den projizierten Punkten nicht denselben stillen Fehler reproduziert, den BUG-77
    # für den Wetter-Abruf behoben hat.
    error_msg = _build_weather_error_message(
        failed_locations, failed_aerosol_locations, failed_sun_dir_locations, failed_antisolar_dir_locations,
        failed_red_clouds_dir_locations,
    )
    if error_msg is not None:
        lauf = _wetter_lauf_var.get()
        if lauf is not None:
            error_msg = _wetter_fehlertext(error_msg, lauf)    # BUG-117 AK-5/AK-7: Klartext statt "Unknown"
        _job_error("weather", t0, error_msg)
    else:
        _job_done("weather", t0)


async def _weather_overlay_single(loc_id: str) -> bool:
    """
    US-106 Teil 1: Gezieltes Wetter-Nachladen für GENAU EINE Location.
    Holt den 7-Tage-Forecast für die Koordinaten dieser Location und spielt das
    Wetter nur auf deren Feed-Events auf (alle anderen Locations unberührt).
    So steht das Wetter Sekunden nach einer Standort-Änderung, ohne einen teuren
    Voll-Overlay über alle Locations und ohne doppelte Fremd-Fetches.
    TASK-73: holt den Aerosol-Forecast parallel dazu ab; schlägt nur der
    Aerosol-Abruf fehl, bleibt das Wetter-Ergebnis trotzdem gültig.

    US-131 (Option B, AK-4/AK-10): nutzt seit dieser Änderung denselben
    _fetch_weather_and_aerosol()-Helfer wie der Cronlauf (_weather_overlay()) für
    Wetter-, Aerosol- UND die beiden neuen Wolken-Projektions-Abrufe — garantiert,
    dass Fast-Path und Cronlauf für dieselbe Location/denselben Event-Zeitpunkt
    identische projizierte Punkte und Ergebnisse liefern (kein TASK-73-artiges
    Auseinanderlaufen).

    Gibt True zurück, wenn für die Location nichts mehr offen ist (alle ihre
    Events in T+3 haben echtes Wetter ODER es gibt keine Events in T+3).
    """
    own_events = [e for e in _feed_cache if e.get("location_id") == loc_id]
    # US-141: für einen pausierten Ort wird kein Wetter abgerufen; es gibt nichts nachzuladen.
    if loc_id in _pausierte_ort_ids():
        return True
    if not own_events:
        # Keine Events → es gibt nichts nachzuladen; Location gilt als fertig.
        return True

    now_utc = datetime.now(timezone.utc)
    cutoff  = now_utc + timedelta(days=3)

    near_events = [
        e for e in own_events
        if now_utc - timedelta(hours=1) <= datetime.fromisoformat(e["shoot_time"]) <= cutoff
    ]

    # Events außerhalb T+3 sauber als "noch kein Wetter" markieren. Wir nutzen den
    # DRY-Helfer (forecast=None): für Out-of-Window-Events setzt er exakt
    # weather_score=0 / overall_score=astronomy_score / weather_status="none" und
    # kehrt sofort zurück, ohne das (hier noch nicht geladene) Wetter zu brauchen.
    for e in own_events:
        shoot_dt = datetime.fromisoformat(e["shoot_time"])
        if shoot_dt > cutoff or shoot_dt < now_utc - timedelta(hours=1):
            _apply_weather_to_event(e, None, now_utc, cutoff)

    if not near_events:
        # Alle Events liegen außerhalb des Forecast-Fensters → fertig, kein Fetch.
        return True

    (
        loc_forecasts, aerosol_forecasts, sun_dir_forecasts, antisolar_dir_forecasts,
        red_clouds_dir_forecasts,
        failed_locations, _failed_aerosol_locations, _failed_sun_dir_locations,
        _failed_antisolar_dir_locations, _failed_red_clouds_dir_locations,
    ) = await _fetch_weather_and_aerosol(near_events)

    ref = near_events[0]
    ref_key = f"{ref['observer_lat']:.3f},{ref['observer_lon']:.3f}"
    fc = loc_forecasts.get(ref_key)
    if fc is None:
        logger.warning("US-106 Single-Wetter für %s fehlgeschlagen: %s", loc_id, failed_locations)
        return False

    all_ok = True
    for e in near_events:
        # US-131: pro Event den projizierten Sonnenrichtungs-/Gegenrichtungspunkt
        # nachschlagen (gemeinsamer Helfer mit _weather_overlay(), AK-4/AK-10;
        # Refactor-Check 2026-07-14: vorher hier dupliziert).
        sun_fc, anti_fc, aero_fc = _lookup_projected_forecasts(
            e, sun_dir_forecasts, antisolar_dir_forecasts, aerosol_forecasts
        )
        # BUG-108: eigenständiger RED_CLOUDS-Projektionspunkt (Sonnenrichtung, 100 km)
        red_clouds_fc = _lookup_red_clouds_forecast(e, red_clouds_dir_forecasts)
        if not _apply_weather_to_event(
            e, fc, now_utc, cutoff, aero_fc, sun_fc, anti_fc, red_clouds_fc
        ):
            all_ok = False
    logger.info("US-106 Single-Wetter für %s: %d/%d Events in T+3 aktualisiert",
                loc_id, sum(1 for e in near_events if e.get("weather_status") == "ok"), len(near_events))
    # US-109: Cloud-Mood-Events nach Einzel-Wetter ebenfalls aktualisieren
    _inject_cloud_mood_events()
    return all_ok


def _persist_weather_map_cache() -> None:
    """TASK-54 (AK1/AK5): Schreibt den aktuellen Prozess-Cache der Wetterkarte
    atomar auf die Festplatte (`backend/data/cache/weather_map/`), damit ein
    Server-Neustart die zuletzt erfolgreich berechnete Karte sofort wieder
    anzeigen kann (`_load_weather_map_cache_from_disk()`), statt bis zum
    nächsten Hintergrund-Bau leer zu bleiben. Wird direkt im Erfolgspfad von
    `_build_weather_map()` aufgerufen, nach dem Setzen der In-Memory-Variablen.

    Atomares Schreiben (tmp-Datei + `os.replace()`, Pre-Mortem-Szenario 1):
    verhindert eine halb geschriebene, korrupte Cache-Datei, falls der Prozess
    exakt während des Schreibens abstürzt. Feste Overwrite-Semantik (AK5,
    Pre-Mortem-Szenario 5): alte Bilder eines vorherigen Baus werden vor dem
    Schreiben der neuen entfernt, keine Historie/Rotation — der Speicherbedarf
    bleibt dadurch konstant (~144 Bilder, niedriger einstelliger MB-Bereich).
    Kein zusätzlicher Lock nötig (Pre-Mortem-Szenario 3): der bestehende
    Single-Flight-Guard `_weather_map_building` verhindert bereits, dass zwei
    Bauläufe gleichzeitig hier ankommen. Rein additiv zum laufenden Server:
    schlägt das Schreiben fehl, bleibt der Prozess-Cache unberührt — nur ein
    geloggter Fehler, kein Raise (der Kartenbau selbst darf daran nie scheitern).
    """
    if _weather_map_cache is None:
        return
    try:
        _WEATHER_MAP_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        field_counts = {}
        for field in ("cloud", "precip"):
            field_dir = _WEATHER_MAP_CACHE_DIR / field
            field_dir.mkdir(parents=True, exist_ok=True)
            # Alte Bilder eines vorherigen Baus entfernen (feste Overwrite-
            # Semantik, AK5) — sonst wüchse die Ablage über mehrere Bauläufe
            # mit unterschiedlicher Stundenzahl unbegrenzt an.
            for old in field_dir.glob("*.png"):
                try:
                    old.unlink()
                except OSError:
                    pass

            frames = _weather_map_png.get(field, [])
            field_counts[field] = len(frames)
            for idx, png_bytes in enumerate(frames):
                if not png_bytes:
                    continue
                target = field_dir / f"{idx}.png"
                tmp = field_dir / f".{idx}.png.tmp"
                tmp.write_bytes(png_bytes)
                _os.replace(tmp, target)

        meta = {
            "bounds": _weather_map_cache["bounds"],
            "hourly_times": _weather_map_cache["hourly_times"],
            "sources": _weather_map_cache["sources"],
            "n_points": _weather_map_cache.get("n_points", 0),
            "attribution": _weather_map_cache["attribution"],
            "attribution_url": _weather_map_cache["attribution_url"],
            "updated_at": _weather_map_updated_at.isoformat() if _weather_map_updated_at else None,
            "field_counts": field_counts,
        }
        meta_tmp = _WEATHER_MAP_CACHE_DIR / ".meta.json.tmp"
        meta_tmp.write_text(json.dumps(meta), encoding="utf-8")
        _os.replace(meta_tmp, _WEATHER_MAP_CACHE_META)
        logger.info("TASK-54 Wetterkarten-Cache persistiert: %d Bilder (cloud) / %d Bilder (precip)",
                    sum(1 for b in _weather_map_png.get("cloud", []) if b),
                    sum(1 for b in _weather_map_png.get("precip", []) if b))
    except Exception as e:
        logger.warning("TASK-54 Wetterkarten-Cache konnte nicht auf Disk persistiert werden "
                        "(Prozess-Cache bleibt unberührt): %s", e)


async def _build_weather_map() -> None:
    """US-112: Baut das Wetter-Karten-Overlay (weicher Verlauf) im Hintergrund.

    Lädt DWD ICON-D2 (0–48 h) + ICON-EU (48–72 h) + MET Norway (Norwegen),
    interpoliert je Stunde zu einem PNG (Wolken + Niederschlag) und legt alles im
    Prozess-Cache ab. Robust: fällt eine Quelle aus, bleiben die anderen gültig.
    Wird nie aus dem Request-Pfad direkt awaited (kann ~Sekunden bis Minuten dauern).

    TASK-54: Nach erfolgreichem Bau wird der neue Stand zusätzlich per
    `_persist_weather_map_cache()` auf Disk gesichert (AK1/AK5) — rein additiv,
    ändert nichts am bisherigen Prozess-Cache-Verhalten.
    """
    global _weather_map_cache, _weather_map_png, _weather_map_updated_at, _weather_map_building

    if _weather_map_building:
        return
    _weather_map_building = True
    t0 = _job_start("weather-map")
    try:
        ua = "FotoAlert/%s (https://github.com/  kontakt: stephanschumann@me.com)" % app.version
        async with httpx.AsyncClient(follow_redirects=True) as client:
            overlay = await weather_grib.build_weather_overlay(client, n_hours=72, user_agent=ua)

        # PNGs je Feld/Stunde rendern (CPU-lastig → in Thread auslagern)
        cloud_pngs = await asyncio.to_thread(weather_grib.render_all_pngs, overlay, "cloud")
        precip_pngs = await asyncio.to_thread(weather_grib.render_all_pngs, overlay, "precip")

        _weather_map_png = {"cloud": cloud_pngs, "precip": precip_pngs}
        _weather_map_cache = {
            "bounds": weather_grib.overlay_bounds(),
            "hourly_times": overlay["hourly_times"],
            "sources": overlay["sources"],
            "n_points": overlay["n_points"],
            "attribution": "Daten: DWD · MET Norway (CC BY 4.0)",
            "attribution_url": "https://www.met.no/en/free-meteorological-data",
        }
        _weather_map_updated_at = datetime.now(timezone.utc)
        logger.info("US-112 Wetter-Karte gebaut: %d Stützpunkte, Quellen=%s",
                    overlay["n_points"], overlay["sources"])
        _persist_weather_map_cache()
        _job_done("weather-map", t0)
    except Exception as exc:
        logger.warning("US-112 Wetter-Karten-Bau fehlgeschlagen: %s", exc)
        _job_done("weather-map", t0)
    finally:
        _weather_map_building = False


_STARTUP_WEATHER_MAP_DELAY_S = 30.0
"""
BUG-106 (2026-08-16, Weg-Gate Stephan — Option B): Beim Server-Start liefen
_weather_overlay() und _build_weather_map() bisher zeitgleich als zwei parallele
Hintergrund-Tasks und konkurrierten um Ressourcen — code-verifiziert der Grund,
warum ausgerechnet der Start-Lauf eher an das bestehende 180s-Zeitbudget
(WEATHER_OVERLAY_MAX_TOTAL_SECONDS, BUG-99) stieß (BACKLOG.md BUG-106). Analog zum
bereits etablierten 20-Minuten-Abstand im eingeschwungenen 3h-Cron (siehe
_startup_setup_scheduler, Minute 19 vs. Minute 39) wird der Karten-Bau beim Start
um eine kurze Verzögerung nach hinten verschoben statt sofort parallel zu laufen.
Bewusst deutlich kürzer als 20 Minuten (kein 3h-Rhythmus-Grund hier einschlägig,
siehe Pre-Mortem) — lang genug, dass _weather_overlay() seine Netzwerk-Abrufe
bereits gestartet hat, bevor der zusätzliche, CPU-lastige Karten-Bau einsetzt.
"""


async def _delayed_build_weather_map() -> None:
    """BUG-106: Verzögerter Start-Wrapper für _build_weather_map(), s.o.

    Nur für den Start-Pfad relevant — der 3h-Cron ruft _build_weather_map()
    weiterhin direkt über den Scheduler auf (eigener, dort bereits bestehender
    Abstand: Minute 39 gegenüber Minute 19 des Wetterlaufs, d. h. 20 Minuten).
    """
    await asyncio.sleep(_STARTUP_WEATHER_MAP_DELAY_S)
    await _build_weather_map()


def _finalize_pending(loc_id: str) -> None:
    """
    US-106 Teil 3: Eine Location erst dann aus _recompute_pending freigeben, wenn
    Feed UND Wetter für sie stehen. Wird nach dem gezielten Wetter-Nachladen
    aufgerufen. Damit verschwindet das "wird aktualisiert"-Banner im Frontend
    erst, wenn die Location wirklich vollständig fertig ist.
    """
    _recompute_pending.discard(loc_id)
    logger.info("US-106 Pending freigegeben (Feed+Wetter fertig): %s", loc_id)


# ---------------------------------------------------------------------------
# Vorberechnung (precompute.py als Subprocess)
# ---------------------------------------------------------------------------

async def _run_precompute(mode: str = "full") -> None:
    """
    Startet precompute.py als Subprocess (ohne Event-Loop-Blocking).
    mode: "full" (feed+calendar) | "feed" (nur 14-Tage) | "calendar" (nur Jahreskalender)
    Nach Abschluss werden die JSON-Caches neu geladen.
    """
    global _precompute_running
    if _precompute_running:
        logger.info("Vorberechnung läuft bereits, übersprungen")
        return

    # Job-Keys für Status-Tracking
    job_keys = ["feed", "calendar"] if mode == "full" else [mode]
    t0s = {j: _job_start(j) for j in job_keys}

    _precompute_running = True
    backend_dir = Path(__file__).parent
    logger.info("Starte Vorberechnung (precompute.py, mode=%s)...", mode)

    args = [sys.executable, str(backend_dir / "precompute.py")]
    if mode == "feed":
        args.append("--feed-only")
    elif mode == "calendar":
        args.append("--calendar-only")

    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(backend_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await proc.communicate()
        if stdout:
            for line in stdout.decode(errors="replace").splitlines():
                logger.info("  [precompute] %s", line)
        if proc.returncode == 0:
            logger.info("Vorberechnung abgeschlossen (mode=%s). Lade Caches neu...", mode)
            # TASK-102: synchrone JSON-Parses (kann bei sehr grossem calendar.json
            # den Event-Loop mehrere Sekunden bis Minuten blockieren) in Thread auslagern,
            # damit /health und /job-status waehrenddessen weiter antworten.
            await asyncio.to_thread(_load_elevation_cache)
            _feed_ausloeser_var.set("vorberechnung")   # BUG-119: nur für die Log-Zeile
            await asyncio.to_thread(_load_caches)
            if mode in ("full", "feed"):
                await _weather_overlay()
            for j, t0 in t0s.items():
                _job_done(j, t0)
        else:
            msg = f"exit {proc.returncode}"
            logger.error("Vorberechnung fehlgeschlagen (%s)", msg)
            for j, t0 in t0s.items():
                _job_error(j, t0, msg)
    except Exception as e:
        # TASK-102: Voller Exception-Text nur ins Server-Log (logger.error), NICHT in
        # den Job-Status, weil GET /job-status unauthentifiziert ist und last_error
        # sonst rohe interne Fehlerdetails öffentlich preisgäbe.
        logger.error("Fehler beim Starten von precompute.py: %s", e)
        for j, t0 in t0s.items():
            _job_error(j, t0, "Interner Fehler bei der Vorberechnung — Details siehe Server-Log.")
    finally:
        _precompute_running = False
        # US-106 Teil 3: Offene Einzel-Neuberechnungen, die während dieses
        # Großlaufs per Single-Flight-Guard übersprungen wurden, jetzt am
        # Lauf-Ende nachholen — keine still verlorene Änderung.
        await _drain_recompute_pending()


async def _drain_recompute_pending() -> None:
    """
    US-106 Teil 3: Arbeitet offene _recompute_pending-IDs sequenziell ab.
    Wird am Ende jedes großen Laufs UND am Ende eines Einzel-Laufs aufgerufen.
    Single-Flight: läuft gerade schon eine Berechnung (z.B. ein neuer Großlauf
    startete), brechen wir ab — der jeweils laufende Prozess holt die offenen
    IDs an seinem eigenen Lauf-Ende nach. Schutz gegen Endlos-Rekursion durch
    das _precompute_running-Gate in _run_precompute_single (übersprungene IDs
    bleiben pending und werden beim nächsten Drain erneut versucht).
    """
    if _NO_BACKGROUND:
        return
    # Snapshot, damit parallele Änderungen die Iteration nicht stören.
    for loc_id in list(_recompute_pending):
        if _precompute_running:
            logger.info("US-106 Drain pausiert – Berechnung läuft bereits; offene IDs: %s",
                        list(_recompute_pending))
            return
        if loc_id not in _recompute_pending:
            continue  # zwischenzeitlich fertig geworden
        if loc_id in _nachladen_stat["phase"]:
            continue  # US-141: dieser Ort gehört zum direkten Nachladen (eigener Arbeiter)
        logger.info("US-106 Nachhol-Lauf für ausstehende Location: %s", loc_id)
        await _run_precompute_single(loc_id, _allow_drain=False)


# ---------------------------------------------------------------------------
# TASK-48 — Nächtlicher QA-Lauf: Änderungen erkennen + Auto-Verbesserungen anstoßen
# ---------------------------------------------------------------------------

def _qa_geo_hash_for(loc) -> str:
    """Aktueller Geo-Fingerabdruck einer Location aus ihren 7 Geo-Kernfeldern.

    Identische Feldauswahl wie compute_geo_hash (store.py). getattr mit Default
    None, damit fehlende Felder (z.B. ältere Custom-Locations) nicht crashen.
    """
    return compute_geo_hash(
        getattr(loc, "observer_lat", None),
        getattr(loc, "observer_lon", None),
        getattr(loc, "subject_lat", None),
        getattr(loc, "subject_lon", None),
        getattr(loc, "subject_height_m", None),
        getattr(loc, "subject_width_m", None),
        getattr(loc, "distance_m", None),
    )


def _qa_select_due(locations, store) -> list:
    """Wählt die Spots aus, die einen QA-Lauf brauchen (Change-Detection).

    Ein Spot fällt an, wenn er noch nie geprüft wurde (kein QA-State bzw. kein
    gespeicherter geo_hash) ODER wenn sein aktueller Geo-Hash vom gespeicherten
    abweicht. Unveränderte, bereits geprüfte Spots werden übersprungen.

    Rückgabe: Liste von (loc, current_hash)-Tupeln.
    """
    due = []
    for loc in locations:
        current = _qa_geo_hash_for(loc)
        try:
            state = store.get_qa_state(loc.id)
        except Exception as exc:
            logger.warning("QA-State für %s nicht lesbar (%s) – Spot fällt an", loc.id, exc)
            state = None
        stored = state.get("geo_hash") if state else None
        if stored is None or stored != current:
            due.append((loc, current))
    return due


def _qa_improve_one(loc, store) -> bool:
    """Stößt die fertigen Auto-Verbesserungen für GENAU EINEN Spot an (synchron).

    Wird über asyncio.to_thread aus dem Job aufgerufen, damit die (potenziell
    blockierende) Rechen-/Netzarbeit nicht im Event-Loop läuft.

    Stößt Azimut (TASK-45) + Brennweite (TASK-47) + Beschreibung (TASK-46) an. Alle respektieren ihre
    eigenen Locks und werfen nie aus reinem "nichts zu tun"-Grund (Lock gesetzt,
    keine Daten, bereits kuratiert) — das gilt weiterhin trotzdem als geprüft.

    TASK-78 (Option B): Ein einzelner Teilschritt kann trotzdem an einem echten
    Datenbank-Fehler scheitern (Exception aus store.set_qa_values()). Damit ein
    bereits erfolgreich geschriebener Teilwert eines anderen Schritts nie ohne
    zugehörigen Prüf-Eintrag zurückbleibt (verwaiste location_qa_values-Zeile),
    gilt: Der Lauf für diesen Ort gilt als "abzuschließen" (Prüf-Eintrag setzen),
    sobald mindestens ein Teilwert tatsächlich geschrieben wurde oder gar kein
    Teilschritt einen echten Fehler hatte. Nur wenn KEIN einziger Wert geschrieben
    wurde UND mindestens ein Teilschritt an einer Exception gescheitert ist,
    bleibt der Fortschritt aus — der Ort bleibt vollständig unverändert und fällt
    beim nächsten Lauf erneut an (Regel 2 im Ticket). Die Beschreibungs-Funktion
    fängt Exceptions bereits intern vollständig ab (gibt None zurück, wirft nie);
    sie kann also nie selbst als "gescheitert" gezählt werden — nur Azimut und
    Brennweite können hier eine echte Exception auslösen.

    Rückgabe: True, wenn der Prüf-Eintrag für den Ort gesetzt werden soll,
    False wenn der Ort komplett unverändert bleiben und erneut anfallen soll.
    """
    azimuth_ok = True
    focal_ok = True
    wrote_value = False
    try:
        azimuth_result = qa_azimuth.update_location_azimuth(
            store, loc.id,
            getattr(loc, "observer_lat", None),
            getattr(loc, "observer_lon", None),
            getattr(loc, "subject_lat", None),
            getattr(loc, "subject_lon", None),
        )
        if azimuth_result is not None:
            wrote_value = True
    except Exception as exc:
        logger.warning("QA-Azimut für %s fehlgeschlagen: %s", loc.id, exc)
        azimuth_ok = False
    try:
        focal_result = qa_focal.update_location_focal(
            store, loc.id,
            getattr(loc, "subject_height_m", None),
            getattr(loc, "distance_m", None),
        )
        if focal_result is not None:
            wrote_value = True
    except Exception as exc:
        logger.warning("QA-Brennweite für %s fehlgeschlagen: %s", loc.id, exc)
        focal_ok = False
    try:
        result = qa_description.update_location_description(
            store, loc.id,
            getattr(loc, "name", "") or "",
            getattr(loc, "subject_name", "") or "",
            getattr(loc, "category", "") or "",
            getattr(loc, "observer_lat", None),
            getattr(loc, "observer_lon", None),
        )
        if result is not None:
            wrote_value = True
            logger.info("QA-Beschreibung für %s erzeugt", loc.id)
    except Exception as exc:
        # Praktisch unerreichbar (update_location_description faengt intern
        # bereits alles ab) — als Sicherheitsnetz dennoch abgesichert.
        logger.warning("QA-Beschreibung für %s fehlgeschlagen: %s", loc.id, exc)
    return wrote_value or (azimuth_ok and focal_ok)


async def _run_qa_pass() -> Optional[dict]:
    """TASK-48: Nächtlicher QA-Lauf.

    Verbessert nur die Spots, deren Geo-Fingerabdruck sich geändert hat oder die
    noch nie geprüft wurden (Change-Detection über persistierten Geo-Hash).
    Schwere Arbeit pro Spot wird via asyncio.to_thread aus dem Event-Loop
    ausgelagert; zwischen den Spots eine kurze Pause (Drosselung externer
    Dienste). Single-Flight + Respekt vor laufendem Recompute.

    Nach einem abgeschlossenen Spot: qa_checked_at + geo_hash fortschreiben,
    sobald _qa_improve_one() True liefert — das ist laut TASK-78 (Option B)
    bereits der Fall, wenn mindestens ein Teilwert geschrieben wurde, auch wenn
    ein anderer Teilschritt an einem DB-Fehler gescheitert ist (kein Wert bleibt
    ohne Prüf-Eintrag zurück). Nur wenn gar kein Wert geschrieben wurde UND
    mindestens ein Teilschritt echt fehlgeschlagen ist, bleibt der Fortschritt
    aus → der Spot fällt beim nächsten Lauf erneut an.
    Ein Ausfall bei einem Spot bricht den Lauf nicht ab (try/except pro Spot).

    Rückgabe (TASK-48 On-Demand): eine kompakte Zusammenfassung als dict
    {"status", "checked", "improved", "failed"}. Der Scheduler ruft die Funktion
    weiterhin ohne Argumente auf und ignoriert den Rückgabewert — das bestehende
    Verhalten (Logs/Flags) bleibt unverändert; die Rückgabe ist rein additiv.
    """
    global _qa_pass_running

    # AK-6: nicht überlappen — weder mit einem zweiten QA-Lauf noch mit dem Recompute.
    if _qa_pass_running:
        logger.info("QA-Lauf läuft bereits, übersprungen")
        return {"status": "skipped", "reason": "qa_pass_running",
                "checked": 0, "improved": 0, "failed": 0}
    if _precompute_running:
        logger.info("QA-Lauf übersprungen — Neuberechnung läuft (wird nächste Nacht nachgeholt)")
        return {"status": "skipped", "reason": "precompute_running",
                "checked": 0, "improved": 0, "failed": 0}

    _qa_pass_running = True
    logger.info("Starte QA-Lauf (TASK-48)...")
    checked = 0
    improved = 0
    failed = 0
    try:
        due = _qa_select_due(LOCATIONS, _store)
        logger.info("QA-Lauf: %d von %d Spots fällig (geändert/neu)", len(due), len(LOCATIONS))
        for loc, current_hash in due:
            # AK-6: Falls inzwischen ein großer Recompute angelaufen ist, sauber
            # abbrechen — die offenen Spots fallen beim nächsten QA-Lauf erneut an
            # (kein verlorener Stand, da Hash nur bei Erfolg fortgeschrieben wird).
            if _precompute_running:
                logger.info("QA-Lauf pausiert — Neuberechnung gestartet; Rest fällt nächste Nacht an")
                break
            try:
                ok = await asyncio.to_thread(_qa_improve_one, loc, _store)
                if ok:
                    # AK-1/AK-3/AK-8: Erfolg → Hash + Zeitstempel fortschreiben,
                    # auch wenn nur ein Lock-Spot „nichts geschrieben" hat.
                    _store.update_qa_checked(loc.id, current_hash)
                    checked += 1
                    improved += 1
                else:
                    # AK-5: harter Fehler → NICHT fortschreiben, erneut versuchen.
                    failed += 1
            except Exception as exc:
                # Fehlerisolierung pro Spot (Lauf bricht nie ganz ab).
                logger.warning("QA-Lauf: Spot %s übersprungen (%s)", loc.id, exc)
                failed += 1
            # AK-7: Drosselung — kurze Pause zwischen Spots.
            if _QA_PASS_THROTTLE_S > 0:
                await asyncio.sleep(_QA_PASS_THROTTLE_S)
        logger.info("QA-Lauf fertig: %d geprüft, %d verbessert, %d fehlgeschlagen", checked, improved, failed)
    except Exception as exc:
        logger.error("QA-Lauf abgebrochen (unerwartet): %s", exc)
    finally:
        _qa_pass_running = False
    return {"status": "completed", "checked": checked, "improved": improved, "failed": failed}


async def _run_precompute_single_subproc(loc_id: str, flag: str, tag: str) -> int:
    """
    US-106 (Nachbesserung): Startet precompute.py --location-id <loc_id> mit genau
    EINEM Teil-Flag (--feed-only oder --calendar-only) als Subprozess.
    Gibt den Exit-Code zurück (oder -1 bei Start-Fehler). Loggt die Subprozess-
    Ausgabe mit dem Tag, damit Feed- und Kalender-Schritt im Log unterscheidbar sind.
    """
    backend_dir = Path(__file__).parent
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(backend_dir / "precompute.py"),
            "--location-id", loc_id, flag,
            cwd=str(backend_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await proc.communicate()
        if stdout:
            for line in stdout.decode(errors="replace").splitlines():
                logger.info("  [%s] %s", tag, line)
        return proc.returncode if proc.returncode is not None else -1
    except Exception as e:
        logger.error("Fehler beim Start von precompute.py (%s) für %s: %s", tag, loc_id, e)
        return -1


async def _recompute_one(loc_id: str) -> None:
    """
    US-106 (Nachbesserung): Kern der Einzel-Neuberechnung OHNE Single-Flight-Guard/Drain.

    Reihenfolge nach Stephans Entscheidung „Feed + Wetter sofort, Kalender im
    Hintergrund":
      1. Einzel-FEED schnell rechnen (precompute.py --location-id --feed-only),
         Caches laden, gezieltes Wetter für genau diese Location aufspielen.
         Sobald Feed UND Wetter stehen → _finalize_pending → Banner verschwindet
         in Sekunden (vorher hing es ~10 Min am 365-Tage-Kalender).
      2. DANACH den 365-Tage-KALENDER für genau diese Location nachziehen
         (precompute.py --location-id --calendar-only). Dieser Schritt läuft noch
         innerhalb desselben _precompute_running-Gates (kein zweiter schwerer
         Kalenderlauf parallel), hält aber die bereits erfolgte Freigabe/das
         Banner NICHT mehr auf. Kalender-Fehler nehmen die Feed/Wetter-Freigabe
         NICHT zurück.

    Schlägt das gezielte Wetter fehl → Location bleibt pending (Banner bleibt
    ehrlich), nächster Drain/Cron versucht es erneut. Der Kalender wird trotzdem
    nachgezogen (er hängt nicht am Wetter), die FREIGABE erfolgt aber erst, wenn
    das Wetter steht.
    """
    logger.info("Starte Single-Location Recompute: %s", loc_id)

    # US-141: Ist der Ort pausiert (Land oder Region aus), werden nur seine Ortsdaten (Höhe, Sichtachse;
    # Gruppe A) neu gerechnet — kein Feed, kein Kalender, kein Wetter (Gruppe B).
    _ort = next((l for l in LOCATIONS if l.id == loc_id), None)
    if _ort is not None and gz.ist_pausiert(_ort):
        rc_ortsdaten = await _run_precompute_single_subproc(loc_id, "--ortsdaten-only", "recompute-ortsdaten")
        if rc_ortsdaten != 0:
            logger.error("Single-Location ORTSDATEN fehlgeschlagen (exit %d) für %s", rc_ortsdaten, loc_id)
        else:
            await asyncio.to_thread(_load_elevation_cache)
            logger.info("US-141: %s ist pausiert – Ortsdaten aufgefrischt, kein Feed/Kalender/Wetter.", loc_id)
        _recompute_pending.discard(loc_id)
        return

    # --- Schritt 1: Feed schnell + gezieltes Wetter + Freigabe -----------------
    rc_feed = await _run_precompute_single_subproc(loc_id, "--feed-only", "recompute-feed")
    if rc_feed != 0:
        logger.error("Single-Location FEED fehlgeschlagen (exit %d) für %s", rc_feed, loc_id)
        _recompute_pending.discard(loc_id)
        return

    logger.info("Single-Location FEED abgeschlossen (%s). Lade Feed-Cache neu.", loc_id)
    # BUG-113 (Weg B, Schritt 2): nur den kleinen Feed neu einlesen — die große
    # calendar.json wird hier gar nicht mehr angefasst (sie wurde in diesem
    # Schritt auch nicht neu berechnet). Beide Ladevorgänge laufen zusätzlich im
    # Worker-Thread statt im Server-Hauptstrang.
    await asyncio.to_thread(_load_elevation_cache)
    _feed_ausloeser_var.set("einzel-ort")        # BUG-119: nur für die Log-Zeile
    await asyncio.to_thread(_load_feed_cache)

    # US-106 Teil 1: gezielt Wetter für genau diese Location nachladen.
    weather_ready = await _weather_overlay_single(loc_id)
    if weather_ready:
        # US-106 Teil 3: jetzt freigeben (Feed UND Wetter stehen) – Banner weg in Sekunden.
        _finalize_pending(loc_id)
    else:
        # Wetter (noch) nicht aufspielbar → Location bleibt pending; ehrliches
        # Banner bleibt sichtbar, nächster Drain/Cron versucht es erneut.
        logger.info("US-106 %s bleibt pending – Wetter noch nicht vollständig.", loc_id)

    # --- Schritt 2: 365-Tage-Kalender im Hintergrund nachziehen ----------------
    # Hält die Freigabe oben NICHT auf. Ein Fehler hier nimmt die bereits
    # erfolgte Feed/Wetter-Freigabe NICHT zurück (kein _recompute_pending-Eingriff).
    logger.info("US-106 Ziehe 365-Tage-Kalender für %s im Hintergrund nach …", loc_id)
    import time as _time
    _cal_started_at = _time.time()
    rc_cal = await _run_precompute_single_subproc(loc_id, "--calendar-only", "recompute-calendar")
    if rc_cal != 0:
        logger.error("Single-Location KALENDER fehlgeschlagen (exit %d) für %s – "
                     "Feed/Wetter bleiben freigegeben, Kalender zeigt vorerst den alten Stand.",
                     rc_cal, loc_id)
        return
    logger.info("Single-Location KALENDER abgeschlossen (%s). Tausche die Events dieses "
                "Standorts im Kalender aus.", loc_id)
    # BUG-113 (Weg B, Schritt 2): nur die Ereignisse dieses einen Standorts
    # austauschen statt die komplette Kalenderdatei erneut einzulesen.
    await _apply_calendar_delta(loc_id, min_mtime=_cal_started_at)


async def _run_precompute_single(loc_id: str, _allow_drain: bool = True) -> None:
    """
    TASK-12 / BUG-29: Startet precompute.py --location-id <loc_id> im Hintergrund.
    Wird automatisch nach PATCH /locations/{id} mit Koordinaten-Änderung aufgerufen.
    Hält den PATCH-Response nicht auf – läuft vollständig asynchron.

    BUG-29: Ohne --feed-only regeneriert der Single-Flow jetzt sowohl den Feed
    (opportunities.json) ALS AUCH den Kalender (calendar.json) für genau diese
    Location.

    US-106 Teil 3: Wird die Berechnung wegen eines laufenden Großlaufs
    übersprungen, geht die Änderung NICHT verloren — die ID bleibt in
    _recompute_pending und wird am Ende des laufenden Laufs nachgeholt
    (siehe _drain_recompute_pending). Nach erfolgreicher Einzel-Berechnung
    arbeitet dieser Lauf selbst noch offene Pending-IDs ab (_allow_drain).
    """
    global _precompute_running
    if _NO_BACKGROUND:
        logger.info("FOTOALERT_NO_BACKGROUND=1 → Single-Location Recompute für '%s' übersprungen (Test-Modus).", loc_id)
        return
    if _precompute_running:
        # US-106: NICHT mehr stillschweigend verwerfen. ID bleibt pending und
        # wird am Lauf-Ende des aktuell laufenden Prozesses nachgeholt.
        _recompute_pending.add(loc_id)
        logger.info("Single-Location Recompute für '%s' verschoben – Berechnung läuft bereits (bleibt pending)", loc_id)
        return

    _precompute_running = True
    try:
        await _recompute_one(loc_id)
    finally:
        _precompute_running = False
        if _allow_drain:
            await _drain_recompute_pending()


# ---------------------------------------------------------------------------
# US-141 Baustein 3: Direktes Nachladen beim Einschalten eines Landes / einer Region
# ---------------------------------------------------------------------------
# Ablauf (Entscheidung 2, Regel 3): Schaltet der Host ein Gebiet ein, werden seine Orte SOFORT in eine
# Warteschlange gestellt; genau EIN Hintergrundarbeiter holt sie ab und startet EINEN Rechenprozess
# (precompute.py --feed-only --location-ids a,b,c) für alle Orte. Der Prozess schreibt alle paar Orte eine
# Fortschrittsdatei; der Server gibt fertige Orte häppchenweise frei. Danach folgt das Wetter Ort für Ort
# (gedrosselt wie jeder Wetterlauf: 4 gleichzeitig, 0,5 s Pause). Der Lauf wartet nicht hinter anderen Aufträgen
# (_precompute_running) — Kollisionen mit dem Nachtlauf löst die Dateisperre in cache_io.

NACHLADEN_FEED_S_JE_ORT = 10.0      # Richtwert aus dem Ticket, bis der Lauf eigene Messwerte hat
NACHLADEN_WETTER_S_JE_ORT = 5.0
NACHLADEN_KALENDER_S_JE_ORT = 25.0  # gemessen: etwa 25 s je Ort für 365 Tage (Fenster-Rechnung), bis es eigene Messwerte gibt
NACHLADEN_KALENDER_SCHREIBEN_S = 120.0   # Richtwert: die große Kalenderdatei einmal lesen und atomar zurückschreiben
NACHLADEN_ABFRAGE_S = 2.0           # so oft liest der Server die Fortschrittsdatei
NACHLADEN_BEENDEN_WARTE_S = 10.0    # so lange wartet der Server auf einen beendeten Rechenprozess, bevor er ihn hart abbricht
NACHLADEN_MAX_ARGUMENT_ZEICHEN = 60000   # Länge der Ort-Liste je Prozess (Betriebssystem-Grenze der Befehlszeile)
_NACHLADEN_FORTSCHRITT = _CACHE_DIR / "nachladen_fortschritt.json"


def _nachladen_mit_kalender() -> bool:
    """US-141 (Entscheidung 2026-10-17): Beim Nachladen eines Gebiets wird der Kalender-Schritt nur LOKAL (ohne Live-Modus)
    mitgerechnet. Im Live-Modus (FOTOALERT_ONDEMAND == "1") wird er übersprungen: Der Server rechnet /calendar dort
    selbst live und liest calendar.json nicht (siehe /calendar, `if os.getenv("FOTOALERT_ONDEMAND", "0") == "1"`, und
    `_ondemand` im Start); das Einmischen in die große Datei wäre auf dem Server riskant (Arbeitsspeicher).
    Dieselbe Prüfung wie dort: Umgebungsvariable zur Laufzeit, nach load_dotenv() am Dateianfang (also .env UND Dienst-Umgebung)."""
    return os.getenv("FOTOALERT_ONDEMAND", "0") != "1"

_nachladen_queue: "OrderedDict[str, str]" = OrderedDict()    # wartende Orte -> Modus ("alles" | "kalender"), geordnet, ohne Doppelte
_nachladen_worker: Any = None                                  # der eine Arbeiter (asyncio.Task)
_nachladen_lauf: dict = {}                                     # der gerade laufende Prozess
_nachladen_stat: dict = {"phase": {}, "t0": None, "feed_s": None, "wetter_s": [], "lauf_fertig": 0, "lauf_ids": set(),
                         "kalender": {"ids": set(), "fertig": 0, "status": None, "s_je_ort": None, "t_start": None}}
_nachladen_letzter_fehler: Optional[dict] = None


def _nachladen_noetig(loc_id: str) -> bool:
    """Ort existiert noch, ist nicht gelöscht und nicht (wieder) pausiert."""
    if loc_id in _pausierte_ort_ids():
        return False
    return any(l.id == loc_id for l in LOCATIONS)


def _nachladen_vergessen(ids) -> None:
    """Orte aus Warteschlange, Anzeige, „wird aktualisiert“ und gespeichertem Zustand entfernen."""
    ids = set(ids)
    for i in ids:
        _nachladen_queue.pop(i, None)
        _nachladen_stat["phase"].pop(i, None)
        _recompute_pending.discard(i)
    kal = _nachladen_stat["kalender"]
    kal["ids"] -= ids
    try:
        _store.vergiss_nachladen(ids)
        _store.vergiss_nachladen_kalender(ids)
    except Exception as exc:
        logger.warning("US-141: Nachlade-Zustand nicht gelöscht: %s", exc)


def _nachladen_anstossen(ids, quelle: str = "Einschalten", modus: str = "alles") -> None:
    """Stellt Orte in die Warteschlange und sorgt dafür, dass der eine Arbeiter läuft. Kehrt sofort zurück.
    `modus` "alles" = Chancen, Wetter und Kalender; "kalender" = nur noch der Kalender (Fortsetzen nach Neustart,
    wenn die Chancen schon stehen)."""
    global _nachladen_worker, _nachladen_letzter_fehler
    if _NO_BACKGROUND:
        return
    mit_kalender = _nachladen_mit_kalender()
    if modus == "kalender" and not mit_kalender:
        # Live-Modus: es gibt keine Kalender-Nacharbeit; ein früher gemerkter offener Kalender wird verworfen (kein Endlos-Fortsetzen)
        try:
            _store.vergiss_nachladen_kalender(list(ids))
        except Exception as exc:
            logger.warning("US-141: Kalender-Zustand nicht gelöscht: %s", exc)
        logger.info("US-141: Live-Modus – Kalender-Nacharbeit für %d Orte entfällt", len(list(ids)))
        return
    ids = [i for i in ids if _nachladen_noetig(i)]
    if not ids:
        return
    try:
        schleife = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("US-141: Nachladen ohne laufende Ereignisschleife – übersprungen")
        return
    if _nachladen_worker is not None and (_nachladen_worker.done() or _nachladen_worker.get_loop() is not schleife):
        _nachladen_worker = None            # Überbleibsel einer beendeten Schleife
    _nachladen_letzter_fehler = None
    laufend = _nachladen_lauf.get("ids", set()) if _nachladen_worker is not None and not _nachladen_lauf.get("abgebrochen") else set()
    neu = [i for i in ids if i not in laufend]
    for i in neu:
        if modus == "kalender" and _nachladen_queue.get(i) != "alles":
            _nachladen_queue[i] = "kalender"
            _nachladen_stat["phase"][i] = "fertig"          # Chancen und Wetter stehen schon
        else:
            _nachladen_queue[i] = "alles"
            _nachladen_stat["phase"][i] = "wartet"
            _recompute_pending.add(i)        # sofort „wird aktualisiert“
    try:
        if modus != "kalender":
            _store.merke_nachladen(neu)
        if mit_kalender:
            _store.merke_nachladen_kalender(neu)
    except Exception as exc:
        logger.warning("US-141: Nachlade-Zustand nicht gespeichert: %s", exc)
    logger.info("US-141: Nachladen (%s) – %d Orte eingereiht", quelle, len(neu))
    if _nachladen_worker is None:
        if _nachladen_stat["t0"] is None:
            _nachladen_stat["t0"] = _time.monotonic()
        _nachladen_worker = asyncio.ensure_future(_nachladen_arbeiter())


def _nachladen_abbrechen(ids) -> None:
    """Gebiet wurde (wieder) ausgeschaltet: Orte aus Warteschlange/Anzeige/Zustand nehmen; läuft der Prozess nur
    noch für ausgeschaltete Orte, wird er beendet (kein weiterer Rechenschritt, Ergebnis verworfen)."""
    ids = set(ids)
    if not ids:
        return
    _nachladen_vergessen(ids)
    lauf = _nachladen_lauf
    if lauf and not lauf.get("abgebrochen"):
        pausiert = _pausierte_ort_ids()
        if not (set(lauf.get("ids", ())) - pausiert):
            lauf["abgebrochen"] = True
            proc = lauf.get("proc")
            if proc is not None and getattr(proc, "returncode", None) is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                except Exception as exc:
                    logger.warning("US-141: Nachladen-Prozess nicht beendet: %s", exc)
            logger.info("US-141: Nachladen abgebrochen – Gebiet wurde ausgeschaltet")


def _feed_orte_ersetzen(ids) -> int:
    """Übernimmt die Feed-Termine genau dieser Orte aus der Feed-Datei in den Speicher und ersetzt dabei deren
    bisherige Termine; alles andere (auch schon aufgespieltes Wetter anderer Orte) bleibt unberührt.
    Pausierte oder gelöschte Orte werden nie übernommen. Gibt die Zahl der übernommenen Termine zurück."""
    global _feed_cache
    ids = set(ids) - _pausierte_ort_ids() - _geloeschte_ids()
    if not ids or not _OPP_CACHE.exists():
        return 0
    try:
        daten = json.loads(_OPP_CACHE.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("US-141: Feed-Datei beim Nachladen nicht lesbar: %s", exc)
        return 0
    neu = [e for e in daten.get("opportunities", []) if e.get("location_id") in ids]
    _backfill_coords(neu)
    _feed_cache = [e for e in _feed_cache if e.get("location_id") not in ids] + neu
    return len(neu)


def _nachladen_lies_fortschritt(pid) -> list:
    """Fertige Orte laut Fortschrittsdatei des laufenden Prozesses (leer, wenn nicht lesbar oder fremd)."""
    return list(_nachladen_lies_fortschritt_voll(pid).get("fertig", []))


def _nachladen_lies_fortschritt_voll(pid) -> dict:
    """Die ganze Fortschrittsdatei des laufenden Prozesses (leer, wenn nicht lesbar oder fremd)."""
    try:
        daten = json.loads(_NACHLADEN_FORTSCHRITT.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if pid is not None and daten.get("pid") != pid:
        return {}
    return daten if isinstance(daten, dict) else {}


def _nachladen_freigeben(fertige) -> None:
    """Fertig berechnete (und noch gewünschte) Orte in den Speicher übernehmen und als „Chancen bereit“ führen."""
    fertige = {i for i in fertige if _nachladen_stat["phase"].get(i) == "rechnet"}
    if not fertige:
        return
    n = _feed_orte_ersetzen(fertige)
    for i in fertige:
        if _nachladen_stat["phase"].get(i) == "rechnet":
            _nachladen_stat["phase"][i] = "chancen"
    logger.info("US-141: Nachladen – %d Orte freigegeben (%d Termine)", len(fertige), n)
    try:
        # fertig berechnet: bei einem Neustart müssen diese Orte nicht noch einmal gerechnet werden
        _store.vergiss_nachladen(fertige)
    except Exception as exc:
        logger.warning("US-141: Nachlade-Zustand nicht gelöscht: %s", exc)


async def _nachladen_kalender_stand(kal, pid, ids: list) -> None:
    """US-141 (Kalender beim Einschalten): übernimmt den Stand des Kalender-Schritts aus der Fortschrittsdatei —
    Zähler und Restzeit für die Anzeige; bei „fertig“ die eingemischten Orte in den Arbeitsspeicher; bei einem
    Ende (fertig, übersprungen, Fehler) wird der gemerkte offene Kalender dieser Orte gelöscht."""
    global _nachladen_letzter_fehler
    if not kal:
        return
    st = _nachladen_stat["kalender"]
    status = kal.get("status")
    st["fertig"] = len(kal.get("fertig", []))
    if st["t_start"] is None:
        st["t_start"] = _time.monotonic()
    if st["fertig"]:
        st["s_je_ort"] = (_time.monotonic() - st["t_start"]) / st["fertig"]
    if status in ("rechnet", "schreibt"):
        st["status"] = "rechnet"
        return
    if st.get("beendet"):
        return
    st["beendet"] = True
    if status == "fertig":
        if kal.get("postfach"):
            await _apply_calendar_nachladen(kal.get("fertig", []), pid)
        st["status"] = "fertig"
        if kal.get("fehler") and _nachladen_letzter_fehler is None:
            _nachladen_letzter_fehler = {"orte": len(kal["fehler"]), "text":
                "Für %d Orte konnte der Kalender nicht berechnet werden – er kommt mit dem nächsten Nachtlauf bzw. wird live berechnet" % len(kal["fehler"])}
    else:
        st["status"] = "fehler" if status == "fehler" else "uebersprungen"
        if status == "fehler" and _nachladen_letzter_fehler is None:
            _nachladen_letzter_fehler = {"orte": len(ids), "text":
                "Der Kalender konnte nicht ergänzt werden (%s) – er kommt mit dem nächsten Nachtlauf bzw. wird live berechnet"
                % (kal.get("text") or "unbekannter Grund")}
        logger.warning("US-141: Kalender beim Nachladen nicht eingemischt (%s): %s", status, kal.get("text"))
    try:
        _store.vergiss_nachladen_kalender(ids)
    except Exception as exc:
        logger.warning("US-141: Kalender-Zustand nicht gelöscht: %s", exc)


async def _prozess_sicher_beenden(proc, warte_s: Optional[float] = None) -> bool:
    """US-141 M1: Beendet einen Rechenprozess und wartet, bis er wirklich weg ist: erst höflich (terminate), nach
    `warte_s` Sekunden hart (kill). Gibt True zurück, wenn der Prozess beendet ist. Wirft nie eine Ausnahme."""
    if proc is None or getattr(proc, "returncode", None) is not None:
        return True
    if warte_s is None:
        warte_s = NACHLADEN_BEENDEN_WARTE_S
    for schritt, beende in (("terminate", proc.terminate), ("kill", proc.kill)):
        try:
            beende()
        except ProcessLookupError:
            return True                      # schon weg
        except Exception as exc:
            logger.warning("US-141: Rechenprozess nicht beendet (%s): %s", schritt, exc)
        try:
            await asyncio.wait_for(proc.wait(), warte_s)
            return True
        except asyncio.TimeoutError:
            logger.warning("US-141: Rechenprozess reagiert nach %s nicht (%.0f s) – nächster Schritt", schritt, warte_s)
        except Exception as exc:
            logger.warning("US-141: Warten auf den Rechenprozess fehlgeschlagen: %s", exc)
            return getattr(proc, "returncode", None) is not None
    logger.error("US-141: Rechenprozess lässt sich nicht beenden")
    return False


async def _nachladen_prozess(ids: list, modus: str = "alles") -> int:
    """Startet EINEN Rechenprozess für die Orte und liest währenddessen den Fortschritt. Gibt den Rückgabewert
    zurück (-1 bei Abbruch durch den Host).

    `modus` "alles": Chancen, danach (im selben Prozess, also mit einer einzigen Sicherung) der Kalender dieser Orte;
    sobald die Chancen stehen, holt der Server währenddessen das Wetter. `modus` "kalender": nur noch der Kalender
    (Fortsetzen nach einem Neustart). Das Ergebnis (Stand der Chancen und des Kalenders) steht in
    `_nachladen_lauf["ergebnis"]`, bis der Arbeiter es abgeholt hat."""
    backend_dir = Path(__file__).parent
    mit_kalender = _nachladen_mit_kalender()
    args = [sys.executable, str(backend_dir / "precompute.py")]
    if modus == "kalender":
        args += ["--location-ids", ",".join(ids), "--nur-kalender"]
    else:
        args += ["--feed-only", "--location-ids", ",".join(ids)]
        if mit_kalender:
            args += ["--mit-kalender"]      # Live-Modus: nur Chancen (+ Wetter durch den Server), kein Kalender
    lauf = {"ids": set(ids), "proc": None, "abgebrochen": False, "modus": modus, "ergebnis": {}}
    _nachladen_lauf.clear()
    _nachladen_lauf.update(lauf)
    if modus != "kalender":
        for i in ids:
            _nachladen_stat["phase"][i] = "rechnet"
    _nachladen_stat["lauf_ids"] = set(ids)
    _nachladen_stat["kalender"].update(ids=(set(ids) if mit_kalender else set()), fertig=0,
                                       status=("rechnet" if modus == "kalender" else "wartet" if mit_kalender else None),
                                       s_je_ort=None, t_start=(_time.monotonic() if modus == "kalender" else None),
                                       beendet=False)
    try:
        _NACHLADEN_FORTSCHRITT.unlink()      # alte Datei eines früheren Laufs
    except OSError:
        pass
    logger.info("US-141: Nachladen startet Rechenprozess für %d Orte (%s, %s)", len(ids), modus,
                "mit Kalender" if mit_kalender else "ohne Kalender – Live-Modus FOTOALERT_ONDEMAND=1")
    t_lauf = _time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=str(backend_dir), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    _nachladen_lauf["proc"] = proc
    if _nachladen_lauf.get("abgebrochen"):
        try:
            proc.terminate()
        except Exception:
            pass
    zu = asyncio.ensure_future(proc.communicate())
    gesehen = 0
    wetter_task = None
    daten: dict = {}
    pid = getattr(proc, "pid", None)

    async def _stand_lesen() -> None:
        nonlocal gesehen, wetter_task, daten
        d = _nachladen_lies_fortschritt_voll(pid)
        if not d:
            return
        daten = d
        if modus != "kalender":
            fertig = list(d.get("fertig", []))
            if len(fertig) != gesehen:
                gesehen = len(fertig)
                _nachladen_stat["lauf_fertig"] = gesehen
                _nachladen_stat["feed_s"] = (_time.monotonic() - t_lauf) / max(gesehen, 1)
                _nachladen_freigeben(fertig)
            if d.get("feed_fertig") and wetter_task is None and not _nachladen_lauf.get("abgebrochen"):
                # Chancen aller Orte stehen: das Wetter wird jetzt geholt, während der Prozess den Kalender rechnet
                _nachladen_freigeben(fertig)
                if _nachladen_stat["kalender"]["t_start"] is None:
                    _nachladen_stat["kalender"]["t_start"] = _time.monotonic()
                wetter_task = asyncio.ensure_future(_nachladen_wetter(ids))
        if d.get("kalender") and not _nachladen_lauf.get("abgebrochen"):
            await _nachladen_kalender_stand(d["kalender"], pid, ids)

    try:
        while not zu.done():
            await asyncio.wait({zu}, timeout=NACHLADEN_ABFRAGE_S)
            if _nachladen_lauf.get("abgebrochen"):
                continue
            await _stand_lesen()
        stdout, _ = zu.result()
        if not _nachladen_lauf.get("abgebrochen"):
            await _stand_lesen()                 # letzter Stand nach dem Ende des Prozesses
    except asyncio.CancelledError:
        zu.cancel()
        if wetter_task is not None:
            wetter_task.cancel()
        try:
            proc.terminate()
        except Exception:
            pass
        raise
    except Exception:
        # US-141 M1: jede andere Ausnahme (Fortschritt/Kalender-Stand lesen, ...) beendet den Lauf als fehlgeschlagen.
        # Der Rechenprozess wird sicher beendet, BEVOR die Funktion zurückkehrt – sonst könnte der Arbeiter einen
        # zweiten Prozess starten, während der erste noch rechnet.
        logger.exception("US-141: Nachladen-Überwachung gescheitert – der Rechenprozess wird beendet")
        if wetter_task is not None:
            wetter_task.cancel()
            try:
                await wetter_task
            except BaseException:
                pass
        await _prozess_sicher_beenden(proc)
        zu.cancel()
        try:
            await zu
        except BaseException:
            pass
        _nachladen_lauf["ergebnis"] = {"feed_fertig": bool(daten.get("feed_fertig")), "kalender": daten.get("kalender"),
                                       "wetter_gestartet": False}
        return 1                                 # Arbeiter: „fehlgeschlagen“ (Fehleranzeige im Menü wie bisher)
    if wetter_task is not None:
        try:
            await wetter_task
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("US-141: Wetter beim Nachladen abgebrochen")
    _nachladen_lauf["ergebnis"] = {"feed_fertig": bool(daten.get("feed_fertig")), "kalender": daten.get("kalender"),
                                   "wetter_gestartet": wetter_task is not None}
    if stdout:
        for zeile in stdout.decode(errors="replace").splitlines():
            logger.info("  [precompute] %s", zeile)
    return -1 if _nachladen_lauf.get("abgebrochen") else (proc.returncode or 0)


async def _nachladen_wetter(ids: list) -> None:
    """Wetter Ort für Ort (jeder Abruf wie der Wetterlauf gedrosselt). Eine Zählzeile für die ganze Phase."""
    zaehler = _WetterZaehler()
    token = _wetter_zaehler_var.set(zaehler)
    try:
        for i in ids:
            if _nachladen_stat["phase"].get(i) != "chancen" or not _nachladen_noetig(i):
                continue
            _nachladen_stat["phase"][i] = "wetter"
            t = _time.monotonic()
            try:
                bereit = await _weather_overlay_single(i)
            except Exception as exc:
                logger.warning("US-141: Wetter für einen nachgeladenen Ort fehlgeschlagen (%s)", exc)
                bereit = False
            if _nachladen_stat["phase"].get(i) != "wetter":
                continue                                    # inzwischen ausgeschaltet
            _nachladen_stat["wetter_s"].append(_time.monotonic() - t)
            if bereit:
                _finalize_pending(i)
                _nachladen_stat["phase"][i] = "fertig"
            else:
                _recompute_pending.discard(i)               # nicht ewig „wird aktualisiert“: Wetter folgt im nächsten Lauf
                _nachladen_stat["phase"][i] = "wetter_folgt"
    finally:
        _wetter_zaehler_var.reset(token)
        if zaehler.anfragen:
            logger.info("%s", zaehler.zeile("Ortswetter (Auslöser: Nachladen)"))


async def _nachladen_arbeiter() -> None:
    """Der eine Arbeiter: nimmt alles Wartende, rechnet es in einem Prozess (Chancen, dann Kalender; das Wetter
    holt der Server dazwischen); wiederholt, bis nichts mehr wartet (zwischenzeitlich eingereihte Gebiete werden
    angehängt). Orte, bei denen nach einem Neustart nur noch der Kalender fehlt, laufen in einem eigenen Prozess."""
    global _nachladen_worker, _nachladen_letzter_fehler
    try:
        while True:
            warte = [i for i in list(_nachladen_queue) if _nachladen_noetig(i)]
            for i in [i for i in list(_nachladen_queue) if i not in warte]:
                _nachladen_vergessen([i])
            if not warte:
                break
            modus = _nachladen_queue.get(warte[0]) or "alles"
            warte = [i for i in warte if (_nachladen_queue.get(i) or "alles") == modus]
            # Befehlszeile begrenzen (sehr große Länder): in Abschnitten nacheinander
            teil, laenge = [], 0
            for i in warte:
                if teil and laenge + len(i) + 1 > NACHLADEN_MAX_ARGUMENT_ZEICHEN:
                    break
                teil.append(i)
                laenge += len(i) + 1
            for i in teil:
                _nachladen_queue.pop(i, None)
            _nachladen_stat["lauf_fertig"] = 0
            try:
                rc = await _nachladen_prozess(teil, modus)
            except Exception as exc:
                logger.error("US-141: Nachladen konnte nicht starten: %s", exc)
                rc = 1
            lauf_ids = set(_nachladen_lauf.get("ids", ()))
            abgebrochen = bool(_nachladen_lauf.get("abgebrochen"))
            ergebnis = dict(_nachladen_lauf.get("ergebnis") or {})
            _nachladen_lauf.clear()
            _kst = _nachladen_stat["kalender"]
            if _kst.get("status") in ("wartet", "rechnet"):
                _kst["status"] = "uebersprungen"        # der Prozess ist zu Ende, ohne den Kalender-Schritt zu melden
            # Orte, die während des Laufs ausgeschaltet wurden: ihr Ergebnis wird verworfen, auch aus der Datei
            ausgeschaltet = {i for i in teil if not _nachladen_noetig(i)}
            if ausgeschaltet and modus != "kalender":
                await asyncio.to_thread(cache_io.orte_aus_feed_entfernen, _OPP_CACHE, ausgeschaltet)
            # Stand der Chancen: ein Prozess, der erst im Kalender-Schritt scheitert (z. B. zu wenig Arbeitsspeicher),
            # hat die Chancen schon vollständig geliefert -> sie bleiben gültig, nur der Kalender fehlt.
            chancen_ok = modus != "kalender" and (rc == 0 or bool(ergebnis.get("feed_fertig")))
            if modus == "kalender":
                if rc != 0 and not abgebrochen:
                    logger.error("US-141: Kalender beim Nachladen fehlgeschlagen (Rückgabewert %s)", rc)
                    _nachladen_letzter_fehler = {"orte": len(teil), "text":
                        "Der Kalender konnte nicht ergänzt werden – er kommt mit dem nächsten Nachtlauf bzw. wird live berechnet"}
            elif chancen_ok and not abgebrochen:
                _nachladen_freigeben([i for i in teil if _nachladen_stat["phase"].get(i) == "rechnet"])
                if not ergebnis.get("wetter_gestartet"):
                    await _nachladen_wetter(teil)
                if rc != 0 and not _nachladen_mit_kalender():
                    logger.error("US-141: Prozess endete nach den Chancen mit Rückgabewert %s – Chancen und Wetter sind gültig", rc)
                elif rc != 0:
                    logger.error("US-141: Prozess endete im Kalender-Schritt mit Rückgabewert %s – Chancen und Wetter "
                                 "sind gültig, der Kalender kommt später", rc)
                    if _nachladen_letzter_fehler is None:
                        _nachladen_letzter_fehler = {"orte": len(teil), "text":
                            "Der Kalender konnte nicht ergänzt werden – er kommt mit dem nächsten Nachtlauf bzw. wird live berechnet"}
            elif rc != 0 and not abgebrochen:
                logger.error("US-141: Nachladen fehlgeschlagen (Rückgabewert %s) – die Orte bleiben eingeschaltet, "
                             "die Chancen kommen mit dem nächsten Nachtlauf", rc)
                fertig_laut_datei = set(_nachladen_lies_fortschritt(None))
                _nachladen_freigeben([i for i in teil if i in fertig_laut_datei])
                for i in teil:
                    if _nachladen_stat["phase"].get(i) in ("rechnet", "chancen"):
                        _nachladen_stat["phase"][i] = "fehler"
                        _recompute_pending.discard(i)
                _nachladen_letzter_fehler = {"orte": len(teil), "text": "Nachladen fehlgeschlagen – die Chancen kommen mit dem nächsten Nachtlauf"}
            try:
                _store.vergiss_nachladen(teil)
                _store.vergiss_nachladen_kalender(teil)      # Ende dieses Laufs: der Kalender-Schritt ist erledigt oder aufgegeben
            except Exception as exc:
                logger.warning("US-141: Nachlade-Zustand nicht gelöscht: %s", exc)
            for i in lauf_ids:
                if _nachladen_stat["phase"].get(i) == "rechnet":
                    _nachladen_stat["phase"].pop(i, None)
                if abgebrochen and i not in _nachladen_queue:
                    _recompute_pending.discard(i)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("US-141: Nachladen-Arbeiter abgebrochen")
    finally:
        _nachladen_lauf.clear()
        _nachladen_worker = None
        if not _nachladen_queue:
            _nachladen_stat["phase"].clear()
            _nachladen_stat.update(t0=None, feed_s=None, wetter_s=[], lauf_fertig=0)
            _nachladen_stat["kalender"].update(ids=set(), fertig=0, status=None, s_je_ort=None, t_start=None, beendet=False)


def _nachladen_info() -> dict:
    """Stand des Nachladens für die Oberfläche (Menü „Länder & Regionen“): x von y Orten bereit, Wetter, Restzeit."""
    phasen = dict(_nachladen_stat["phase"])
    aktiv = bool(phasen) and _nachladen_worker is not None
    bereit_phasen = ("chancen", "wetter", "fertig", "wetter_folgt")
    gesamt = len(phasen)
    bereit = sum(1 for p in phasen.values() if p in bereit_phasen)
    rechnet = sum(1 for p in phasen.values() if p == "rechnet")
    # Orte ohne Chancen erscheinen nie in der Datei: der Zähler des Prozesses zählt sie mit
    bereit += max(0, min(_nachladen_stat.get("lauf_fertig", 0) - sum(
        1 for i in _nachladen_stat.get("lauf_ids", ()) if phasen.get(i) in bereit_phasen), rechnet))
    wetter_fertig = sum(1 for p in phasen.values() if p in ("fertig", "wetter_folgt"))
    offen_feed = sum(1 for p in phasen.values() if p in ("wartet", "rechnet"))
    offen_wetter = sum(1 for p in phasen.values() if p in ("wartet", "rechnet", "chancen", "wetter"))
    wetter_liste = _nachladen_stat["wetter_s"]
    feed_s = _nachladen_stat["feed_s"] or NACHLADEN_FEED_S_JE_ORT
    wetter_s = (sum(wetter_liste) / len(wetter_liste)) if wetter_liste else NACHLADEN_WETTER_S_JE_ORT
    # Kalender (Entscheidung 2026-10-15): läuft im Rechenprozess nach den Chancen, gleichzeitig mit dem Wetter
    kal = _nachladen_stat["kalender"]
    kal_status = kal.get("status")
    kal_aktiv = aktiv and kal_status in ("wartet", "rechnet")
    kal_gesamt = len(kal.get("ids", ())) if kal_status in ("wartet", "rechnet", "fertig") else 0
    kal_bereit = kal_gesamt if kal_status == "fertig" else min(kal.get("fertig", 0), kal_gesamt)
    kal_s = kal.get("s_je_ort") or NACHLADEN_KALENDER_S_JE_ORT
    kal_rest_s = ((kal_gesamt - kal_bereit) * kal_s + NACHLADEN_KALENDER_SCHREIBEN_S) if kal_aktiv else 0.0
    rest_s = offen_feed * feed_s + max(offen_wetter * wetter_s, kal_rest_s)
    gruppen: Dict[tuple, dict] = {}
    for l in LOCATIONS:
        p = phasen.get(l.id)
        if p is None:
            continue
        g = gruppen.setdefault((getattr(l, "land", None) or "", getattr(l, "region", None) or ""),
                               {"land": getattr(l, "land", None) or "", "region": getattr(l, "region", None) or "",
                                "gesamt": 0, "bereit": 0, "wetter": 0})
        g["gesamt"] += 1
        g["bereit"] += 1 if p in bereit_phasen else 0
        g["wetter"] += 1 if p in ("fertig", "wetter_folgt") else 0
    gebiete = []
    for g in gruppen.values():
        g["name"] = g["region"] or g["land"]
        g["status"] = ("fertig" if g["wetter"] >= g["gesamt"] else "wetter" if g["bereit"] >= g["gesamt"] else "rechnet")
        gebiete.append(g)
    return {
        "aktiv": aktiv,
        "phase": (None if not aktiv else "chancen" if offen_feed else "wetter" if (offen_wetter or not kal_aktiv) else "kalender"),
        "gesamt": gesamt,
        "chancen_bereit": min(bereit, gesamt),
        "wetter_bereit": wetter_fertig,
        "kalender_aktiv": bool(kal_aktiv),
        "kalender_gesamt": kal_gesamt,
        "kalender_bereit": kal_bereit,
        "rest_min": (max(1, int(math.ceil(rest_s / 60.0))) if aktiv else 0),
        "gebiete": sorted(gebiete, key=lambda g: (g["land"], g["region"])),
        "fehler": (_nachladen_letzter_fehler or {}).get("text"),
        "ids": sorted(i for i, p in phasen.items() if p in ("wartet", "rechnet", "chancen", "wetter")),
    }


def _nachladen_fortsetzen(cache_ok: bool) -> None:
    """Beim Start: unvollendetes Nachladen wieder aufnehmen (AK-61) — gespeicherte offene Orte plus aktive Orte,
    die keine Chancen in der Feed-Datei haben. Pausierte und gelöschte Orte werden nie nachgeladen."""
    if _NO_BACKGROUND or not cache_ok or not _feed_cache:
        return
    try:
        gemerkt = _store.lade_nachladen()
    except Exception as exc:
        logger.warning("US-141: gespeicherter Nachlade-Zustand nicht lesbar: %s", exc)
        gemerkt = set()
    aktive = [l.id for l in gz.aktive_orte(LOCATIONS)]
    aktive_set = set(aktive)
    mit_chancen = {e.get("location_id") for e in _feed_cache}
    offen = [i for i in aktive if i in gemerkt or i not in mit_chancen]
    ungueltig = [i for i in gemerkt if i not in aktive_set]
    if ungueltig:
        try:
            _store.vergiss_nachladen(ungueltig)
        except Exception:
            pass
    if offen:
        logger.info("US-141: Nachladen nach dem Start fortgesetzt für %d Orte", len(offen))
        _nachladen_anstossen(offen, quelle="Neustart")
    # Kalender beim Einschalten: Orte, deren Chancen schon stehen, bei denen aber der Kalender noch fehlte
    try:
        kal_offen = _store.lade_nachladen_kalender()
    except Exception as exc:
        logger.warning("US-141: gespeicherter Kalender-Zustand nicht lesbar: %s", exc)
        kal_offen = set()
    offen_set = set(offen)
    nur_kal = [i for i in aktive if i in kal_offen and i not in offen_set]
    ungueltig_kal = [i for i in kal_offen if i not in aktive_set]
    if ungueltig_kal:
        try:
            _store.vergiss_nachladen_kalender(ungueltig_kal)
        except Exception:
            pass
    if kal_offen and not _nachladen_mit_kalender():
        # Live-Modus: kein Kalender-Schritt – gemerkte offene Kalender verwerfen, nichts fortsetzen
        try:
            _store.vergiss_nachladen_kalender(list(kal_offen))
        except Exception:
            pass
        logger.info("US-141: Live-Modus – gemerkter offener Kalender für %d Orte verworfen (kein Kalender-Schritt)", len(kal_offen))
        nur_kal = []
    if nur_kal:
        logger.info("US-141: Kalender nach dem Start für %d Orte nachgeholt", len(nur_kal))
        _nachladen_anstossen(nur_kal, quelle="Neustart (Kalender)", modus="kalender")


# ---------------------------------------------------------------------------
# Startup / Shutdown
# ---------------------------------------------------------------------------

def _startup_gebiete() -> dict:
    """US-141 Baustein 2: (1) Orte ohne Land/Region bekommen sie aus ihrer Lage und werden gebündelt
    gespeichert, (2) die Gebiets-Schalter werden einmalig angelegt (Gebiete mit Orten an, leere aus).
    Beides ist beliebig oft wiederholbar (schreibt nur Fehlendes) und sichert die Datenbank vorher,
    sobald wirklich etwas geschrieben wird. Im Test-/Sandbox-Modus (FOTOALERT_NO_BACKGROUND=1) wird
    nichts geschrieben, außer FOTOALERT_GEBIETE_MIGRATION=1 ist gesetzt."""
    ergebnis = {"zugeordnet": 0, "neu": 0, "sicherung": None}
    if _NO_BACKGROUND and _os.getenv("FOTOALERT_GEBIETE_MIGRATION", "0") != "1":
        return ergebnis
    try:
        offen = {}
        for loc in LOCATIONS:
            if getattr(loc, "land", None):
                continue
            v = gz.vorschlag(loc.observer_lat, loc.observer_lon, loc.name)
            loc.land, loc.region = v.land, v.region
            offen[loc.id] = {"land": v.land, "region": v.region}
        sicherung = None
        if offen:
            sicherung = _store.sichere_datenbank()
            _store.upsert_overrides_bulk(offen)
            ergebnis["zugeordnet"] = len(offen)
        r = _gebiete_uebernahme.migriere_gebietszustand(_store, list(LOCATIONS), sichern=(sicherung is None))
        ergebnis["neu"] = r.get("neu", 0)
        ergebnis["sicherung"] = str(sicherung) if sicherung else r.get("sicherung")
        if ergebnis["zugeordnet"] or ergebnis["neu"]:
            logger.info("US-141: %d Orten Land/Region zugeordnet, %d Gebiets-Schalter angelegt (Sicherung: %s)",
                        ergebnis["zugeordnet"], ergebnis["neu"], ergebnis["sicherung"])
    except Exception as exc:
        logger.error("US-141: Übernahme der Gebiete fehlgeschlagen (%s) – alle Orte bleiben aktiv", exc)
    return ergebnis


def _load_location_overrides() -> None:
    """Wendet Location-Overrides aus SQLite auf alle Locations an.
    TASK-17: ersetzt JSON-basiertes Laden.
    Fallback: falls DB leer und JSON noch vorhanden, migriert automatisch.
    """
    try:
        overrides = _store.load_all_overrides()

        # Fallback: DB leer → aus JSON migrieren
        if not overrides:
            _json_file = Path(__file__).parent / "data" / "location_overrides.json"
            if _json_file.exists():
                import json as _json
                raw = _json.loads(_json_file.read_text(encoding="utf-8"))
                for ov in raw:
                    loc_id = ov.get("id")
                    if loc_id:
                        fields = {k: v for k, v in ov.items() if k != "id"}
                        _store.upsert_override_if_not_exists(loc_id, fields)
                overrides = _store.load_all_overrides()
                if overrides:
                    logger.info("Location Overrides auto-migriert aus JSON: %d Einträge", len(overrides))

        # US-68 Slice 1: Tombstoned Locations vor dem Mapping herausfiltern
        tombstoned_ids = aktiv_regel.geloeschte_ids(overrides)   # BUG-118: die eine zentrale Frage „gelöscht?“
        if tombstoned_ids:
            LOCATIONS[:] = [l for l in LOCATIONS if l.id not in tombstoned_ids]
            logger.info("Tombstoned Locations beim Start entfernt: %s", tombstoned_ids)

        loc_map = {loc.id: loc for loc in LOCATIONS}
        applied = 0
        for ov in overrides:
            loc_id = ov.get("id")
            if aktiv_regel.ist_geloescht(ov):
                continue  # Tombstone – kein Feld-Apply
            loc = loc_map.get(loc_id)
            if loc:
                # US-128: Feld-Tupel jetzt aus data/locations.py:LOCATION_FIELD_RULES
                # abgeleitet (OVERRIDE_RELOAD_FIELDS) statt hier hartkodiert dupliziert.
                # BUG-84: "category" wird als Enum-Member-Name (String) im Override
                # gespeichert -- vor dem setattr gezielt zurück in eine LocationCategory-
                # Instanz konvertieren (gleiche Begründung wie in patch_location).
                for field in OVERRIDE_RELOAD_FIELDS:
                    if field not in ov:
                        continue
                    value = ov[field]
                    if field == "category":
                        value = coerce_category_value(value)
                    setattr(loc, field, value)
                applied += 1
        if applied:
            logger.info("Location Overrides geladen: %d Einträge aus SQLite", applied)
    except Exception as exc:
        logger.warning("Fehler beim Laden der Location Overrides: %s", exc)


def _save_location_override(loc_id: str, **fields) -> None:
    """Speichert/aktualisiert einen Override-Eintrag in SQLite (TASK-17: ersetzt JSON-Write)."""
    _store.upsert_override(loc_id, **fields)


def _load_qa_values() -> None:
    """TASK-43: Wendet auto-generierte QA-Felder auf alle Locations an.

    Merge-Reihenfolge: Code-Defaults < qa_values < location_overrides.
    qa_values überschreiben also Standardwerte aus locations.py, werden aber
    selbst durch manuell gesetzte location_overrides überschrieben.

    Unterstützte Felder: description, ideal_azimuth_min/max, focal_length_suggestions.
    """
    try:
        qa_values = _store.load_all_qa_values()
        if not qa_values:
            return
        loc_map = {loc.id: loc for loc in LOCATIONS}
        applied = 0
        for qv in qa_values:
            loc_id = qv.get("location_id")
            loc = loc_map.get(loc_id)
            if not loc:
                continue
            if qv.get("description") is not None:
                loc.description = qv["description"]
            if qv.get("ideal_azimuth_min") is not None and qv.get("ideal_azimuth_max") is not None:
                loc.ideal_azimuth_range = (qv["ideal_azimuth_min"], qv["ideal_azimuth_max"])
            if qv.get("focal_length_suggestions") is not None:
                loc.focal_length_suggestions = qv["focal_length_suggestions"]
            # US-09: Sichtachsen-Status/Winkel anwenden (Default "nicht_geprueft"
            # bleibt bestehen, solange kein QA-Wert gespeichert ist).
            if qv.get("sightline_status") is not None:
                loc.sightline_status = qv["sightline_status"]
            if qv.get("sightline_angle_deg") is not None:
                loc.sightline_angle_deg = qv["sightline_angle_deg"]
            applied += 1
        if applied:
            logger.info("QA-Values geladen: %d Locations gepatcht", applied)
    except Exception as exc:
        # BUG-70: war zuvor logger.warning — eine korrupte location_qa_values-Tabelle
        # (SQLite "database disk image is malformed") blieb dadurch beim routinemäßigen
        # Log-Blick unsichtbar. Jetzt ERROR + zusätzlicher Integritätscheck zur Einordnung.
        check = _store.integrity_check()
        logger.error(
            "Fehler beim Laden der QA-Values: %s | PRAGMA integrity_check: %s",
            exc, check,
        )


def _startup_integrity_check() -> None:
    """TASK-51: aus startup() ausgelagert (Schritt 1), Verhalten unverändert.

    BUG-70: genereller Integritätscheck der SQLite-Datenbank beim Start —
    unabhängig von einem konkreten Ladefehler (z.B. QA-Values). Eine "malformed"-
    Datenbank soll beim routinemäßigen Log-Blick auffallen, nicht erst bei einer
    Ad-hoc-Diagnose wie beim ursprünglichen Vorfall.
    """
    try:
        _startup_check = _store.integrity_check()
        if _startup_check != ["ok"]:
            logger.error(
                "PRAGMA integrity_check meldet Abweichungen beim Server-Start "
                "(DB: %s): %s — mindestens eine Tabelle/Seite ist beschädigt. "
                "Bitte zeitnah prüfen (siehe BUG-70).",
                _store.db_path, _startup_check,
            )
    except Exception as _exc:
        logger.error("Startup-Integritätscheck konnte nicht ausgeführt werden: %s", _exc)


def _startup_check_discover_schema() -> None:
    """TASK-51: aus startup() ausgelagert (Schritt 6), Verhalten unverändert.

    Scout-Cache laden (falls vorhanden) und ggf. neu berechnen.
    Schema-Check: US-81 migrierte moon_* → body_*. Alter Cache hat kein body_name-Feld
    → erzwingt Neuberechnung damit das Frontend nicht undefined° anzeigt.
    """
    _load_discover_cache()
    _first_opp = (_discover_cache.get("opportunities") or [{}])[0]
    if not _discover_cache or "body_name" not in _first_opp:
        if _discover_cache:
            logger.info("Scout-Cache hat altes Schema (moon_*) — starte Neuberechnung (US-81).")
        asyncio.create_task(_refresh_discover())


async def _prewarm_calendar() -> None:
    """TASK-51: aus startup() ausgelagert (Schritt 9, vormals verschachtelte Closure).

    On-Demand: aktuellen Monat (alle Locations) im Hintergrund vorwärmen, damit
    die Kalender-Monatsübersicht beim ersten Aufruf sofort da ist (statt ~30 s).
    """
    d = date.today()
    try:
        await _monat_lauf_holen(d.year, d.month, 0.35)   # BUG-123: teilt sich die Rechnung mit /calendar
        logger.info("On-Demand-Kalender vorgewärmt: %d-%02d", d.year, d.month)
    except Exception as e:
        logger.error("Kalender-Pre-Warm fehlgeschlagen: %s", e)


def _startup_setup_scheduler(_precompute_mode: str) -> None:
    """TASK-51: aus startup() ausgelagert (Schritt 10), Verhalten unverändert.

    Scheduler — functools.partial bleibt eine Coroutine-Funktion (APScheduler
    awaitet sie korrekt; ein lambda täte das nicht).
    """
    import functools as _functools
    # TASK-48: Nächtlicher QA-Lauf um 05:15 — bewusst 15 Min VOR dem Recompute
    # (05:30), damit frisch verbesserte Auto-Werte beim Recompute schon vorliegen
    # und über _apply_qa_values() in Feed/Kalender einfließen.
    scheduler.add_job(_run_qa_pass, "cron", hour=1, minute=0)   # täglich 01:00 (großer Puffer vor Recompute 05:30)
    scheduler.add_job(_functools.partial(_run_precompute, _precompute_mode),
                      "cron", hour=5, minute=30)   # täglich 05:30 (On-Demand: nur Feed)
    scheduler.add_job(_weather_overlay,  "cron", minute=WEATHER_CRON_MINUTE, hour=WEATHER_CRON_HOUR) # alle 3h, Minute 19 (BUG-117: nicht zur vollen Stunde; TASK-127: von :07 verschoben)
    scheduler.add_job(_build_weather_map, "cron", minute=WEATHER_MAP_CRON_MINUTE, hour="*/3") # US-112: Karten-Overlay alle 3h (TASK-127: Minute 39, 20 Min. nach dem Wetterlauf um :19)
    scheduler.add_job(_refresh_discover, "cron", hour=5,  minute=45)   # täglich 05:45 (nach precompute)
    scheduler.start()


@app.on_event("startup")
async def startup() -> None:
    logger.info("FotoAlert Backend v2 startet (Cache-First)...")

    # US-141: Quelle des Gebiets-Zustands bei JEDEM Start neu festlegen (nicht nur beim Einlesen des Moduls):
    # läuft precompute.main() im selben Prozess (Tests), setzt es eine eigene Quelle, die sonst stehen bliebe.
    gz.registriere_quelle(lambda: _store.load_area_states())

    _startup_integrity_check()

    # 0. Custom Locations laden (persistent gespeicherte User-Spots)
    _load_custom_locations()

    # 0a. QA-Values laden (auto-generierte Felder, TASK-43)
    # Reihenfolge: Code-Defaults < qa_values < location_overrides
    _load_qa_values()

    # 0b. Location Overrides laden (Koordinaten-Korrekturen für alle Location-Typen)
    _load_location_overrides()

    # 0b'. US-141: Land/Region je Ort ergänzen, Gebiets-Schalter einmalig anlegen
    _startup_gebiete()

    # 0b. Geländehöhen-Cache laden und Locations patchen
    _load_elevation_cache()

    # 1. JSON-Caches laden (sofort)
    # TASK-106: Bewusst im Hauptablauf (kein asyncio.to_thread): der Server nimmt vor dem
    # Ende des Starts keine Anfragen an, und das Ergebnis (cache_ok) wird sofort gebraucht.
    _feed_ausloeser_var.set("start")             # BUG-119: nur für die Log-Zeile
    cache_ok = _load_caches()

    # TASK-54: Zuletzt persistierten Wetterkarten-Cache von Disk laden (falls
    # vorhanden) — gleicher synchroner Ladezeitpunkt wie die anderen Caches
    # oben, damit der Karten-Tab nach einem Neustart sofort die letzte
    # erfolgreich gebaute Karte zeigt (AK1), statt bis zum nächsten
    # Hintergrund-Bau leer zu bleiben. Bewusst vor dem Test-/Sandbox-Kurzschluss
    # unten, damit dieser rein synchrone Ladeschritt (kein Netzwerk) auch dort
    # geprüft werden kann.
    _load_weather_map_cache_from_disk()

    # Test-/Sandbox-Modus: hier abbrechen — keine Hintergrundjobs, kein Netzwerk, kein
    # Scheduler. Synchron geladene Daten (Locations, Overrides, Caches) stehen den
    # Endpoints zur Verfügung; alles Asynchrone/Periodische wird übersprungen.
    if _NO_BACKGROUND:
        logger.info("FOTOALERT_NO_BACKGROUND=1 → Startup ohne Scheduler/Precompute/Netzwerk (Test-Modus).")
        return

    # 2. Wetter-Overlay für T+0..T+3 (schnell, ~5s)
    asyncio.create_task(_weather_overlay(triggered_by="startup"))

    # US-141 Baustein 3 (AK-61): unvollendetes Nachladen nach dem Neustart fortsetzen
    _nachladen_fortsetzen(cache_ok)

    # US-112: Wetter-Karten-Overlay (DWD ICON + MET Norway → PNG je Stunde) im
    # Hintergrund vorbauen, damit der Map-Tab beim ersten Einschalten schon Daten hat.
    # BUG-106: nicht mehr zeitgleich mit dem Wetter-Overlay-Task oben starten, s.
    # _delayed_build_weather_map()/_STARTUP_WEATHER_MAP_DELAY_S für den Hintergrund.
    asyncio.create_task(_delayed_build_weather_map())

    # 2b. Scout-Cache laden (falls vorhanden) und ggf. neu berechnen
    _startup_check_discover_schema()

    # TASK-25 / AK5 (Option A): Im On-Demand-Modus wird der schwere 365-Tage-
    # Kalender NICHT mehr vorberechnet (kommt live über /calendar). Es bleibt nur
    # ein leichter 14-Tage-Feed-Refresh (für den schnellen Startbildschirm), der
    # dank Window-Engine in Minuten statt Stunden läuft. Default (Flag aus) =
    # bisheriges Verhalten (full).
    _ondemand = os.getenv("FOTOALERT_ONDEMAND", "0") == "1"
    _precompute_mode = "feed" if _ondemand else "full"

    # 3. Wenn kein Cache vorhanden: Vorberechnung starten
    if not cache_ok:
        logger.warning("Kein Cache gefunden – starte Erstberechnung im Hintergrund "
                       "(Modus=%s)", _precompute_mode)
        asyncio.create_task(_run_precompute(_precompute_mode))

    # On-Demand: aktuellen Monat (alle Locations) im Hintergrund vorwärmen, damit
    # die Kalender-Monatsübersicht beim ersten Aufruf sofort da ist (statt ~30 s).
    if _ondemand:
        asyncio.create_task(_prewarm_calendar())

    _startup_setup_scheduler(_precompute_mode)
    logger.info("Bereit. Cache: %d Feed-Events, %d Kalender-Events, Scout: %d Chancen",
                len(_feed_cache), len(_calendar_cache),
                _discover_cache.get("count", 0))


@app.on_event("shutdown")
async def shutdown() -> None:
    # Im Test-/Sandbox-Modus wurde der Scheduler nie gestartet → nicht herunterfahren.
    if not _NO_BACKGROUND and scheduler.running:
        scheduler.shutdown()


# ---------------------------------------------------------------------------
# Hilfsfunktionen
# ---------------------------------------------------------------------------

def _compute_possible_bodies(observer_lat: float, ideal_azimuth_range: list | None) -> list[str]:
    """
    US-35: Berechnet welche Himmelskörper (sun/moon/milkyway) jemals im
    ideal_azimuth_range sichtbar sein können, basierend auf der geografischen
    Breite des Beobachters.

    Formel für Auf-/Untergangsazimut bei Altitude = 0:
        cos(Az) = sin(δ) / cos(φ)
    wobei δ = Deklination des Körpers, φ = Beobachterbreite.

    Aufgangsazimut Az ∈ [0°,180°] (Ost-Halbkugel).
    Untergangsazimut = 360° – Az (Symmetrie um N-S-Achse).
    """
    if not ideal_azimuth_range or len(ideal_azimuth_range) < 2:
        return ["sun", "moon", "milkyway"]

    # Defensiv (BUG-96, 2026-08-03): ideal_azimuth_range kommt aus der QA-Werte-
    # Tabelle und kann durch eine fehlerhafte Schreiboperation nicht-numerische
    # Werte enthalten (real beobachtet: 'NATUR', ein Kategorie-Wert statt eines
    # Winkels). Bisher riss das JEDE /locations-Antwort komplett ab (500 für
    # ALLE Locations statt nur der betroffenen) — konsistent mit dem "still
    # degradierend, nie crashen"-Prinzip der übrigen QA-Pipeline (siehe
    # qa_azimuth.py) hier ebenfalls: ungültiger Bereich wird wie "kein Bereich"
    # behandelt statt die ganze Anfrage zu Fall zu bringen.
    try:
        az_lo, az_hi = float(ideal_azimuth_range[0]), float(ideal_azimuth_range[1])
    except (TypeError, ValueError):
        logger.warning(
            "Ungültiger ideal_azimuth_range %r (nicht numerisch) — "
            "wie 'kein Bereich' behandelt", ideal_azimuth_range,
        )
        return ["sun", "moon", "milkyway"]
    cos_lat = math.cos(math.radians(observer_lat))
    if cos_lat < 1e-9:
        return ["sun", "moon", "milkyway"]  # Pol – Sonderfälle ignorieren

    def _rise_set_ranges(dec_min_deg: float, dec_max_deg: float) -> list[tuple[float, float]]:
        """Aufgangs- und Untergangsazimut-Band für den Deklinationsbereich."""
        rise_azs = []
        for dec_deg in (dec_min_deg, dec_max_deg):
            val = math.sin(math.radians(dec_deg)) / cos_lat
            val = max(-1.0, min(1.0, val))
            rise_azs.append(math.degrees(math.acos(val)))
        rise_lo, rise_hi = min(rise_azs), max(rise_azs)
        set_lo, set_hi   = 360.0 - rise_hi, 360.0 - rise_lo
        return [(rise_lo, rise_hi), (set_lo, set_hi)]

    def _overlaps(lo: float, hi: float, ranges: list[tuple[float, float]]) -> bool:
        """Prüft ob das Segment [lo, hi] (auf dem 0-360-Kreis) eine Range schneidet."""
        for r_lo, r_hi in ranges:
            if lo <= hi:                   # normales Segment
                if lo <= r_hi and hi >= r_lo:
                    return True
            else:                          # Wrap-around durch Nord
                if lo <= r_hi or hi >= r_lo:
                    return True
        return False

    possible: list[str] = []

    # Sonne: Deklination -23.44° bis +23.44° (Solstitien)
    if _overlaps(az_lo, az_hi, _rise_set_ranges(-23.44, 23.44)):
        possible.append("sun")

    # Mond: Deklination -(23.44+5.14)° bis +(23.44+5.14)° (Sonnenbahn ± Mondinklination)
    if _overlaps(az_lo, az_hi, _rise_set_ranges(-28.58, 28.58)):
        possible.append("moon")

    # Milchstraße: Galaktisches Zentrum (Sgr A*) hat δ ≈ -29°.
    # An mittleren Breiten (~52°N) erscheint es im Bereich ~130°–230° (SE bis SW).
    # Großzügiger Puffer ±10° berücksichtigt galaktische Ebene.
    if _overlaps(az_lo, az_hi, [(120.0, 240.0)]):
        possible.append("milkyway")

    return possible


def _loc_to_out(loc, z: Optional[dict] = None, undecided: Optional[set] = None) -> LocationOut:
    az_range = list(loc.ideal_azimuth_range) if getattr(loc, 'ideal_azimuth_range', None) else None
    # BUG-96-Nachbesserung (2026-08-03): Der ursprüngliche BUG-96-Fix in
    # _compute_possible_bodies() griff NICHT — Pydantic validiert az_range
    # bereits als LocationOut-Feld bei der Objekt-Konstruktion unten, BEVOR
    # possible_bodies überhaupt berechnet wird. Ein pydantic.ValidationError
    # (real beobachtet: 'NATUR' statt Zahl in ideal_azimuth_range) reißt
    # GET /locations weiterhin für ALLE Locations ab, nicht nur die betroffene.
    # Hier direkt vor der LocationOut-Konstruktion bereinigen, analog zum
    # bereits etablierten BUG-84-Schutzmuster direkt darunter (ein defekter
    # Datensatz darf nie alle anderen mit runterreißen).
    if az_range is not None:
        try:
            az_range = [float(az_range[0]), float(az_range[1])]
        except (TypeError, ValueError, IndexError):
            logger.warning(
                "Location %s: ungültiger ideal_azimuth_range %r (nicht numerisch) "
                "— wie 'kein Bereich' behandelt", getattr(loc, "id", "?"), az_range,
            )
            az_range = None

    focal_lengths = loc.focal_length_suggestions
    if focal_lengths is not None and not isinstance(focal_lengths, list):
        # Real beobachtet (2026-08-03, selber CI-Vorfall wie oben): ein einzelner
        # float (52.417828) statt einer Liste — vermutlich dieselbe fehlerhafte
        # QA-Werte-Schreiboperation wie beim ideal_azimuth_range-Fund.
        logger.warning(
            "Location %s: ungültige focal_length_suggestions %r (keine Liste) "
            "— auf leere Liste zurückgesetzt", getattr(loc, "id", "?"), focal_lengths,
        )
        focal_lengths = []

    # BUG-84: defensiv ueber coerce_category_value() lesen statt loc.category.value direkt --
    # falls loc.category durch einen bislang uebersehenen Code-Pfad doch mal ein roher String
    # statt einer LocationCategory-Instanz ist, waere `.value` sonst ein AttributeError fuer
    # DIESE eine Location und würde GET /locations fuer ALLE Locations mit 500 abbrechen
    # (Pre-Mortem Szenario 1). category_key liefert den Enum-Member-Namen als kanonische
    # Quelle fuer das Bearbeiten-Formular (ersetzt das nicht existente `category_key`-Feld,
    # das vorher nie geliefert wurde -- Ursache des Ausgangsbugs).
    _cat = coerce_category_value(loc.category)
    # US-141: Land und Region (gespeichert, sonst aus den Koordinaten vorgeschlagen) und ob der Ort
    # pausiert ist (Land oder Region aus). „paused“ ist abgeleitet, nie direkt gesetzt.
    _land, _region = gz.gebiet_des_ortes(loc)
    return LocationOut(
        id=loc.id,
        name=loc.name,
        description=loc.description,
        category=_cat.value,
        category_key=_cat.name,
        observer_lat=loc.observer_lat,
        observer_lon=loc.observer_lon,
        subject_lat=getattr(loc, 'subject_lat', None),
        subject_lon=getattr(loc, 'subject_lon', None),
        ideal_azimuth_range=az_range,
        subject_name=loc.subject_name,
        subject_height_m=loc.subject_height_m,
        subject_width_m=getattr(loc, 'subject_width_m', None),  # US-128
        elevation_difference_m=getattr(loc, 'elevation_difference_m', 0.0),
        observer_floor_height_m=getattr(loc, 'observer_floor_height_m', 0.0),
        distance_m=loc.distance_m,
        focal_length_suggestions=focal_lengths,
        special_notes=loc.special_notes,
        solar_alignment_note=loc.solar_alignment_note,
        lunar_alignment_note=loc.lunar_alignment_note,
        access_note=loc.access_note,
        locationscout_url=loc.locationscout_url,
        difficulty=loc.difficulty,
        possible_bodies=_compute_possible_bodies(loc.observer_lat, az_range),
        image_url=f"/location-images/{loc.image_filename}" if getattr(loc, "image_filename", None) else None,
        # US-126: Fallback auf 50/50 (Bildmitte), falls kein Fokuspunkt gespeichert ist
        image_focus_x=getattr(loc, "image_focus_x", None) if getattr(loc, "image_focus_x", None) is not None else 50.0,
        image_focus_y=getattr(loc, "image_focus_y", None) if getattr(loc, "image_focus_y", None) is not None else 50.0,
        # US-09: Sichtachsen-Status/Winkel (Default "nicht_geprueft", siehe PhotoLocation)
        sightline_status=getattr(loc, "sightline_status", None) or "nicht_geprueft",
        sightline_angle_deg=getattr(loc, "sightline_angle_deg", None),
        land=_land,
        region=_region,
        paused=not gz.ist_aktiv(loc, z),
        area_undecided=bool(undecided) and loc.id in undecided and not gz.ist_aktiv(loc, z),
    )


def _filter_feed(
    min_score: float,
    event_type: Optional[str],
    priority: Optional[int],
    days: int,
    location_id: Optional[str],
) -> list[dict]:
    now_utc = datetime.now(timezone.utc)
    cutoff  = now_utc + timedelta(days=min(days, 14))

    result = []
    # US-141: Chancen pausierter Orte werden nie ausgeliefert (Gruppe B)
    for e in _ohne_pausierte(_feed_cache):
        shoot_dt = datetime.fromisoformat(e["shoot_time"])
        # BUG-05: shoot_window_end als Cutoff verwenden (Fallback: shoot_time + 30 min)
        window_end_str = e.get("shoot_window_end")
        window_end = datetime.fromisoformat(window_end_str) if window_end_str else shoot_dt + timedelta(minutes=30)
        if window_end < now_utc:
            continue
        if shoot_dt > cutoff:
            continue
        if e["overall_score"] < min_score:
            continue
        if event_type and e["event_type"].lower() != event_type.lower():
            continue
        if priority is not None and e["alert_priority"] < priority:
            continue
        if location_id and e["location_id"] != location_id:
            continue
        result.append(e)

    # Deduplizierung: pro (location_id + event_type + Tag) nur das beste Event
    result = _dedup_best_per_day(result)

    # BUG-48: Round-Robin pro Event-Typ damit kein Typ den :500-Cap dominiert.
    # 1. Alle Events nach Score absteigend sortieren (Round-Robin nimmt immer den besten noch verfügbaren)
    result.sort(key=lambda e: -e["overall_score"])

    # 2. Nach event_type gruppieren (Reihenfolge der Typen = erster Auftritt im Score-Sort)
    # dict ist seit Python 3.7 insertion-ordered — OrderedDict nicht nötig
    _CAP = 500
    groups: dict = {}
    for e in result:
        t = e["event_type"]
        if t not in groups:
            groups[t] = []
        groups[t].append(e)

    # 3. Reihum je 1 Event pro Typ nehmen (bisherige Reihenfolge). US-138 AK18: die Reihenfolge
    #    wird zunächst vollständig gebildet; Chancen von England-Orten kommen bei der Kappung
    #    zuerst hinein, die übrigen füllen in dieser Reihenfolge bis _CAP auf.
    type_keys = list(groups.keys())
    indices = {t: 0 for t in type_keys}
    order = []
    while True:
        added_any = False
        for t in type_keys:
            idx = indices[t]
            if idx < len(groups[t]):
                order.append(groups[t][idx])
                indices[t] = idx + 1
                added_any = True
        if not added_any:
            break

    england = [e for e in order if is_england(e.get("observer_lat"), e.get("observer_lon"))]
    if england:
        rest = [e for e in order if not is_england(e.get("observer_lat"), e.get("observer_lon"))]
        selected = (england + rest)[:_CAP]
    else:
        selected = order[:_CAP]

    # 4. Ergebnis zeitlich sortieren für die Ausgabe
    selected.sort(key=lambda e: e["shoot_time"])
    return selected


def _dedup_best_per_day(events: list[dict]) -> list[dict]:
    """
    Pro Location + Event-Typ + Kalendertag nur das Event mit dem höchsten Score behalten.
    Verhindert Mehrfachanzeige desselben Motivs im Abstand weniger Minuten.
    """
    best: dict[str, dict] = {}
    for e in events:
        day = e["shoot_time"][:10]  # "2026-06-14"
        key = f"{e['location_id']}|{e['event_type']}|{day}"
        if key not in best or e["overall_score"] > best[key]["overall_score"]:
            best[key] = e
    return list(best.values())


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/health", response_model=HealthOut)
async def health() -> HealthOut:
    """Liefert den Backend-Betriebsstatus.

    Hinweis (TASK-95): Das Feld ``version`` ist die Backend-/API-Schemaversion
    (BACKEND_API_SCHEMA_VERSION), NICHT die App-Release-Version. Die tatsaechliche
    App-Release-Version steht unter Einstellungen -> "Ueber FotoAlert" in der App
    (Quelle: web/index.html APP_VERSION). Backend- und Frontend-Releases laufen
    nicht synchron, ein unveraendertes ``version``-Feld hier ist bei einem reinen
    Backend-Deploy ohne Aenderung der App-Release-Version erwartungsgemaess.

    US-38 (Observability & Self-Healing): zusätzlich zum bisherigen Gesamtstatus
    liefert die Antwort jetzt ``subsystems`` (Backend/Cache/Wetter/Backup, je
    eigener Status) und ``jobs`` (je Hintergrund-Job inkl. Fehlerklasse +
    Lösungsvorschlag). Rein additiv — bestehende Konsumenten, die nur
    ``status``/``version``/``locations_count`` lesen (z.B. deploy/deploy.sh),
    funktionieren unverändert weiter. Kein Teilsystem-Lesefehler darf diesen
    Endpoint mit HTTP 500 abstürzen lassen — jeder Block ist einzeln
    try/except-abgesichert und fällt im Fehlerfall auf Status "unknown" zurück.
    """
    import time as _time

    # ---- Jobs (aus _job_status, inkl. discover/error_class/spec) ----------
    jobs_out: Dict[str, JobStatus] = {}
    any_job_error = False
    for name, js in _job_status.items():
        try:
            jobs_out[name] = JobStatus(
                status=js.get("status", "idle"),
                last_run=js.get("last_run"),
                duration_s=js.get("duration_s"),
                last_error=js.get("last_error"),
                error_class=js.get("error_class"),
                spec=js.get("spec"),
            )
            if js.get("status") == "error":
                any_job_error = True
        except Exception:
            jobs_out[name] = JobStatus(
                status="unknown", last_run=None, duration_s=None,
                last_error=None, error_class=None, spec=None,
            )

    # ---- Cache-Teilsystem (Alter der Feed-Cache-Datei) ---------------------
    try:
        if _precompute_running:
            cache_status = "building"
        elif _OPP_CACHE.exists():
            cache_status = "ok"
        else:
            cache_status = "unknown"
        cache_age_h = (
            round((_time.time() - _OPP_CACHE.stat().st_mtime) / 3600, 2)
            if _OPP_CACHE.exists() else None
        )
    except Exception:
        cache_status = "unknown"
        cache_age_h = None

    # ---- Wetter-Teilsystem (gespiegelt vom "weather"-Job) ------------------
    try:
        weather_job = _job_status.get("weather", {})
        w_status = weather_job.get("status", "idle")
        weather_status = {"running": "running", "error": "error"}.get(w_status, "ok")
        weather_age_h = None
        if weather_job.get("last_run"):
            last_run_dt = datetime.fromisoformat(weather_job["last_run"])
            weather_age_h = round(
                (datetime.now(timezone.utc) - last_run_dt).total_seconds() / 3600, 2
            )
    except Exception:
        weather_status = "unknown"
        weather_age_h = None

    # ---- Backup-Teilsystem (US-34 liefert last_backup_age_hours()) --------
    try:
        backup_age_h = backup.last_backup_age_hours()
        backup_status = "ok" if backup_age_h is not None else "unknown"
    except Exception:
        backup_age_h = None
        backup_status = "unknown"

    subsystems = SubsystemStatus(
        backend="ok",
        cache=cache_status,
        cache_age_h=cache_age_h,
        weather=weather_status,
        weather_age_h=weather_age_h,
        backup=backup_status,
        backup_age_h=backup_age_h,
    )

    # AK2: mind. ein Teilsystem im Fehler-/Aufbau-Zustand ODER ein Job-Fehler
    # → Gesamtstatus "degraded" (HTTP bleibt 200 OK).
    overall = "ok"
    if any_job_error:
        overall = "degraded"
    for s in (subsystems.backend, subsystems.cache, subsystems.weather, subsystems.backup):
        if s in ("building", "running"):
            overall = "degraded"

    return HealthOut(
        status=overall,
        version=BACKEND_API_SCHEMA_VERSION,
        locations_count=len(LOCATIONS),
        locations_active=len(gz.aktive_orte(LOCATIONS)),   # US-141: nur aktive (nicht pausierte) Orte
        subsystems=subsystems,
        jobs=jobs_out,
        precompute_running=_precompute_running,
    )


@app.get("/locations", response_model=list[LocationOut])
async def get_locations(category: Optional[str] = None) -> list[LocationOut]:
    locs = LOCATIONS
    if category:
        locs = [l for l in locs if l.category.value.lower() == category.lower()]
    z = gz.zustaende()
    try:
        offen = _store.load_area_undecided()
    except Exception:
        offen = set()
    return [_loc_to_out(l, z, offen) for l in locs]


@app.get("/locations/{location_id}", response_model=LocationOut)
async def get_location(location_id: str) -> LocationOut:
    loc = get_location_by_id(location_id)
    if not loc:
        raise HTTPException(status_code=404, detail=f"Location '{location_id}' nicht gefunden.")
    try:
        offen = _store.load_area_undecided()
    except Exception:
        offen = set()
    return _loc_to_out(loc, None, offen)


# ---------------------------------------------------------------------------
# US-141 Baustein 2: Länder und Regionen schalten (nur Host)
# ---------------------------------------------------------------------------

def _lese_schalter(body: Any) -> bool:
    wert = body.get("enabled") if isinstance(body, dict) else None
    if not isinstance(wert, bool):
        raise HTTPException(status_code=422, detail="Erwartet {\"enabled\": true|false}.")
    return wert


async def _schalte_gebiet(land: str, region: Optional[str], eintraege: list, an: bool) -> dict:
    """Speichert den neuen Zustand, räumt die Speicher auf, stößt Entdecken neu an und protokolliert.
    US-141 M2: Beim Einschalten wird die große Feed-Datei in einem Hintergrund-Thread gelesen, damit die
    Ereignisschleife (alle anderen Anfragen) nicht stillsteht. Das Einarbeiten in den Speicher geschieht danach
    wieder in der Ereignisschleife, ohne weiteren Wartepunkt dazwischen."""
    feed_daten = await asyncio.to_thread(_feed_datei_lesen) if an else None
    vorher = _pausierte_ort_ids()
    _store.set_area_states_bulk(eintraege)
    ziel = "Region %s (%s)" % (region, land) if region else "Land %s" % land
    logger.info("US-141: %s %s", ziel, "EINGESCHALTET" if an else "AUSGESCHALTET")
    _nach_gebietsaenderung(vorher, feed_daten)
    # US-141 Baustein 3: Ausschalten bricht ein laufendes Nachladen dieser Orte ab, Einschalten stellt die Orte
    # sofort in die Warteschlange des Nachladens (kehrt sofort zurück; gerechnet wird im Hintergrund).
    jetzt = _pausierte_ort_ids()
    _nachladen_abbrechen(jetzt - vorher)
    _nachladen_anstossen([l.id for l in LOCATIONS if l.id in (vorher - jetzt)])
    # Orte, die jetzt laufen, brauchen keine Entscheidung mehr
    try:
        _store.clear_area_undecided([l.id for l in LOCATIONS if gz.ist_aktiv(l)])
    except Exception as exc:
        logger.warning("US-141: offene Entscheidungen nicht bereinigt: %s", exc)
    # AK-69: jedes Umschalten stößt einen Entdecken-Neulauf an (entprellt, Single-Flight)
    _trigger_discover_debounced()
    liste = gz.gebietsliste(list(LOCATIONS))
    return {"ok": True, "land": land, "region": region, "enabled": an,
            "locations_active": len(gz.aktive_orte(LOCATIONS)), "locations_count": len(LOCATIONS),
            "laender": liste["laender"], "nachladen": _nachladen_info()}


@app.get("/areas")
async def get_areas(_role: str = Depends(auth.require_host)) -> dict:
    """US-141: Alle Länder mit Regionen, Schalterzustand (Land: an/aus/teilweise, Region: an/aus)
    und „aktive von gesamten Orten“ — für das Host-Menü „Regionen & Orte“."""
    liste = gz.gebietsliste(list(LOCATIONS))
    liste["nachladen"] = _nachladen_info()      # US-141 Baustein 3: Fortschritt des Nachladens
    return liste


@app.put("/areas/{land}")
async def put_area_land(land: str, body: dict = Body(...), _role: str = Depends(auth.require_host)) -> dict:
    """US-141: Land (Sammelschalter) an/aus: schaltet alle Regionen des Landes."""
    an = _lese_schalter(body)
    try:
        eintraege = gz.eintraege_fuer_land(land, an)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unbekanntes Land.")
    return await _schalte_gebiet(land, None, eintraege, an)


@app.put("/areas/{land}/{region}")
async def put_area_region(land: str, region: str, body: dict = Body(...), _role: str = Depends(auth.require_host)) -> dict:
    """US-141: Region an/aus (Entscheidung 20: auch „Jetzt aktivieren“ für einen neuen Ort schaltet die Region)."""
    an = _lese_schalter(body)
    try:
        eintraege = gz.eintraege_fuer_region(land, region, an)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unbekannte Region.")
    return await _schalte_gebiet(land, region, eintraege, an)


@app.post("/locations/{loc_id}/area-decision")
async def post_area_decision(loc_id: str, body: dict = Body(...), _role: str = Depends(auth.require_host)) -> dict:
    """US-141: Der Host lässt einen neuen Ort in ausgeschaltetem Gebiet ausgeschaltet („Ausgeschaltet lassen“).
    Der Ort bleibt pausiert; nur der Hinweis „noch nicht entschieden“ verschwindet."""
    if not any(l.id == loc_id for l in LOCATIONS):
        raise HTTPException(status_code=404, detail="Location nicht gefunden.")
    if not isinstance(body, dict) or body.get("decision") != "keep":
        raise HTTPException(status_code=422, detail="Erwartet {\"decision\": \"keep\"}.")
    _store.clear_area_undecided([loc_id])
    logger.info("US-141: Ort %s bleibt ausgeschaltet (Entscheidung des Hosts)", loc_id)
    return {"ok": True, "id": loc_id, "paused": True, "area_undecided": False}


@app.get("/session")
async def get_session(request: Request) -> dict:
    """US-141: Rolle der laufenden Sitzung (das Sitzungscookie ist für die Seite unsichtbar). Nötig, damit die
    Oberfläche den Host-Bereich zeigt, auch wenn der Browser die Anmeldung nur als Cookie kennt.
    Ohne gültige Sitzung kommt 200 mit role=null (kein 401: ein Besucher vor der Anmeldung ist kein Fehler
    und soll keine Fehlermeldung in der Browser-Konsole erzeugen)."""
    try:
        role = auth.role_for_token(request.cookies.get("fa_session", ""))
    except Exception:
        role = None
    return {"role": role}


@app.get("/area-suggestion")
async def get_area_suggestion(lat: float, lon: float, _role: str = Depends(auth.require_auth)) -> dict:
    """US-141: Land und Region für eine Lage (Vorschlag für die Anlege-Maske, nie nach Name), ob der
    Vorschlag unsicher ist (Grenznähe) und ob dieses Gebiet gerade eingeschaltet ist."""
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise HTTPException(status_code=400, detail="Ungültige Koordinaten.")
    z = gz.vorschlag(lat, lon)
    return {"land": z.land, "region": z.region, "unsicher": z.unsicher,
            "aktiv": gz.gebiet_ist_an(z.land, z.region)}


@app.get("/opportunities")
async def get_opportunities(
    min_score: float = 0.35,
    event_type: Optional[str] = None,
    priority: Optional[int] = None,
    days: int = 14,
    location_id: Optional[str] = None,
) -> list[dict]:
    """
    Gibt kommende Foto-Chancen zurück (aus vorberechnetem Cache + Wetter-Overlay).
    Wetter wird nur für die nächsten 3 Tage angezeigt.
    """
    if not _feed_cache:
        return []

    results = _filter_feed(min_score, event_type, priority, days, location_id)
    return results[:500]


@app.get("/opportunities/today")
async def get_today_opportunities() -> list[dict]:
    today = date.today().isoformat()
    result = [
        e for e in _ohne_pausierte(_feed_cache)   # US-141: ohne pausierte Orte
        if e["shoot_time"][:10] == today
    ]
    result.sort(key=lambda e: -e["overall_score"])
    return result[:20]


@app.get("/plan")
async def get_plan(
    observer_lat: float, observer_lon: float,
    subject_lat: float, subject_lon: float,
    subject_name: str = "Motiv",
    subject_height_m: float = 0.0,
    subject_width_m: float = 0.0,
    elevation_difference_m: Optional[float] = None,
    observer_floor_height_m: float = 0.0,
    days: int = 14,
    min_score: float = 0.35,
    request: Request = None,
) -> dict:
    """
    TASK-25 / AK2: On-Demand-Plan für **beliebige** Koordinaten weltweit — ohne
    dass die Location vorab angelegt sein muss. Nutzt die Window-Engine (eine
    Ephemeride fürs ganze Fenster) → Sub-Sekunden pro Lokation, stateless.

    Geländehöhe: wird automatisch über den Elevation-Provider aufgelöst, wenn
    `elevation_difference_m` nicht angegeben ist. Fehlt die DEM-Abdeckung, läuft
    die Rechnung mit 0 weiter und `elevation_incomplete=true` markiert das.

    US-137 (Option A, Weg-Gate Stephan): dieser bis dahin ungenutzte Endpunkt wird
    jetzt vom Frontend aktiv genutzt (`LocationDetail._loadEvents()`, ersetzt den
    bisherigen festen 30-Tage-Feed-Horizont) und deshalb wie `/preview-alignment`
    gehärtet:
      - Häufigkeits-Bremse (`_plan_limiter`, 20 Aufrufe/60s, AK11) — analog
        `_preview_alignment_limiter`. `request` hat einen Default von `None`, damit
        Direktaufrufe der Funktion ohne HTTP-Layer (z.B. Unit-Tests) unverändert
        funktionieren; FastAPI liefert bei echten HTTP-Requests immer ein echtes
        Request-Objekt, die Bremse greift also im echten Betrieb unverändert.
      - Harte Tages-Obergrenze von 365 Tagen (`days = min(days, 365)`), analog zum
        Cap-Muster aus BUG-63 (`days = min(req.days, 14)` bei /preview-alignment) —
        verhindert einen unbegrenzt wachsenden On-Demand-Lauf.
    """
    from datetime import date as _date
    from data.locations import PhotoLocation, LocationCategory
    from data.elevation import provider as _elev
    from calculations.opportunity import find_opportunities_multi_day as _fomd
    from calculations.window_engine import WindowEphemeris
    from precompute import _serialize
    import calculations.astronomy as _astro

    if request is not None:
        rate_limit.enforce_rate_limit(_plan_limiter, request)
    days = min(days, 365)

    elevation_incomplete = False
    if elevation_difference_m is None:
        elevation_difference_m, elevation_incomplete = await _elev.elevation_difference(
            observer_lat, observer_lon, subject_lat, subject_lon)

    loc = PhotoLocation(
        id="adhoc", name=subject_name, description="On-demand plan",
        category=LocationCategory.SKYLINE,
        observer_lat=observer_lat, observer_lon=observer_lon,
        subject_lat=subject_lat, subject_lon=subject_lon, subject_name=subject_name,
        subject_height_m=subject_height_m or None,
        subject_width_m=subject_width_m or None,
        elevation_difference_m=elevation_difference_m,
        observer_floor_height_m=observer_floor_height_m,
    )
    start = _date.today()
    # Window-Engine für genau dieses Fenster erzwingen (unabhängig vom Env-Flag)
    _astro.set_active_window(WindowEphemeris(observer_lat, observer_lon, start, days))
    try:
        opps = await _fomd(loc, start, days, None, min_score=min_score, astronomy_only=True)
        # US-137 Performance-Fix 3 (2026-09-18, per cProfile GEGEN DEN ECHTEN
        # ENDPUNKT-CODEPFAD bestätigt, nicht nur gegen die isolierte
        # find_opportunities_multi_day-Funktion): _serialize() (precompute.py)
        # berechnet pro Event bis zu 4x sunrise_azimuth/sunset_azimuth/
        # moonrise_azimuth/moonset_azimuth via get_body_position(). Stand vorher
        # geschah das ERST NACH `_astro.clear_active_window()` (unten) — ohne
        # aktives Fenster fällt get_body_position() für JEDEN einzelnen Aufruf
        # auf die langsame, nicht vektorisierte Direkt-Skyfield-Berechnung
        # zurück (jeweils inkl. eigener Nutations-Matrix). Bei 365 Tagen/~1300
        # Events macht das >1000 zusätzliche Einzel-Skyfield-Calls, die laut
        # Profiling den GRÖSSTEN Teil der gemessenen Differenz zwischen der
        # (isoliert schnellen) find_opportunities_multi_day-Berechnung und der
        # tatsächlichen /plan-Antwortzeit ausmachten. Fix: Serialisierung läuft
        # jetzt INNERHALB des try-Blocks, VOR `clear_active_window()` — dieselben
        # get_body_position()-Aufrufe treffen so den schnellen, bereits
        # aufgebauten Fenster-Array-Interpolationspfad. Ergebnis bitgenau
        # unverändert (window-interpolierte und direkte Skyfield-Position sind
        # bereits an jeder anderen Stelle dieser Engine austauschbar, siehe
        # `_interp_angle_pre`-Docstring). `clear_active_window()` bleibt im
        # `finally`, damit der globale Fenster-State auch bei einer Exception
        # während der Serialisierung sauber zurückgesetzt wird.
        events = [_serialize(o) for o in opps]
    finally:
        _astro.clear_active_window()
    return {"status": "ok", "on_demand": True, "days": days,
            "elevation_difference_m": elevation_difference_m,
            "elevation_incomplete": elevation_incomplete,
            "count": len(opps), "events": events}


@app.get("/daily-briefing", response_model=DailyBriefingOut)
async def daily_briefing(target_date: Optional[str] = None) -> DailyBriefingOut:
    d = date.fromisoformat(target_date) if target_date else date.today()
    day_str = d.isoformat()

    day_opps = [e for e in _ohne_pausierte(_feed_cache) if e["shoot_time"][:10] == day_str]   # US-141
    day_opps.sort(key=lambda e: (-e["alert_priority"], -e["overall_score"]))
    top10 = day_opps[:10]

    high_prio = [e for e in day_opps if e["alert_priority"] >= 2]
    best_score = max((e["overall_score"] for e in day_opps), default=0.0)

    if not top10:
        summary = f"Für {d.strftime('%d. %B')} wurden keine Foto-Chancen gefunden."
    elif high_prio:
        summary = (f"{len(high_prio)} besondere Ereignisse am {d.strftime('%d. %B')}: "
                   + ", ".join(e["title"] for e in high_prio[:3]))
    else:
        t = top10[0]["title"] if top10 else "–"
        summary = (f"{len(day_opps)} Foto-Chancen am {d.strftime('%d. %B')} – "
                   f"Bester Score: {best_score:.0%}. Top: {t}")

    # Konvertierung zu OpportunityOut für DailyBriefingOut
    def _to_opp_out(e: dict) -> OpportunityOut:
        return OpportunityOut(
            id=e["id"], location_id=e["location_id"], location_name=e["location_name"],
            event_type=e["event_type"], title=e["title"], description=e["description"],
            shoot_time=e["shoot_time"], shoot_window_start=e.get("shoot_window_start") or e["shoot_time"],
            shoot_window_end=e.get("shoot_window_end") or e["shoot_time"],
            overall_score=e["overall_score"], astronomy_score=e["astronomy_score"],
            weather_score=e["weather_score"], location_score=e.get("location_score", 1.0),
            camera_hints=[CameraHintOut(**h) for h in e.get("camera_hints", [])],
            subject_azimuth=e.get("subject_azimuth"), celestial_azimuth=e.get("celestial_azimuth"),
            celestial_altitude=e.get("celestial_altitude"), alert_priority=e["alert_priority"],
            weather_description=e.get("weather_description", ""),
            moon_phase=e.get("moon_phase"), moon_illumination_pct=e.get("moon_illumination_pct"),
            elevation_difference_m=e.get("elevation_difference_m"),
            sunrise_utc=e.get("sunrise_utc"), sunset_utc=e.get("sunset_utc"),
            golden_hour_morning_start=e.get("golden_hour_morning_start"),
            golden_hour_morning_end=e.get("golden_hour_morning_end"),
            golden_hour_evening_start=e.get("golden_hour_evening_start"),
            golden_hour_evening_end=e.get("golden_hour_evening_end"),
            blue_hour_morning_start=e.get("blue_hour_morning_start"),
            blue_hour_morning_end=e.get("blue_hour_morning_end"),
            blue_hour_evening_start=e.get("blue_hour_evening_start"),
            blue_hour_evening_end=e.get("blue_hour_evening_end"),
        )

    return DailyBriefingOut(
        date=d.isoformat(),
        location_count=len(set(e["location_id"] for e in day_opps)),
        top_opportunities=[_to_opp_out(e) for e in top10],
        highest_score=round(best_score, 2),
        alert_count=len(high_prio),
        summary=summary,
    )


# TASK-25 / AK5: In-Memory-Cache für die On-Demand-Monatsübersicht (alle Locations).
# Ersetzt den 365×N-Batch: ein Monat wird bei Bedarf einmal gerechnet (Window-Engine)
# und gecacht; Pre-Warm beim Start hält die gängigen Monate sofort verfügbar.
# TASK-86 (AK-2/AK-3): OrderedDict statt dict — hält eine feste Höchstgröße ein und
# verdrängt bei Überschreitung den ältesten Eintrag (FIFO), damit der Cache nicht mehr
# unbegrenzt wächst. Der Cache-Schlüssel rundet `min_score` zusätzlich auf 2 Nachkomma-
# stellen (siehe _compute_month_all_locations), damit praktisch identische Score-Werte
# (Unterschied < 0.01) denselben Eintrag treffen statt unbegrenzt viele neue anzulegen.
_ONDEMAND_MONTH_CACHE_MAX_SIZE = 200
_ondemand_month_cache: "OrderedDict[str, list]" = OrderedDict()


async def _compute_location_month(loc, year: int, month: int, min_score: float) -> list:
    """Serialisierte, gefilterte Kalender-Events EINER Location für einen Monat
    (On-Demand via Window-Engine)."""
    import calendar as _cal
    from datetime import date as _date
    from calculations.opportunity import find_opportunities_multi_day as _fomd
    from calculations.window_engine import WindowEphemeris
    from precompute import _serialize, _passes_alignment_filter
    import calculations.astronomy as _astro

    ndays = _cal.monthrange(year, month)[1]
    start = _date(year, month, 1)
    _astro.set_active_window(WindowEphemeris(loc.observer_lat, loc.observer_lon, start, ndays))
    try:
        opps = await _fomd(loc, start, ndays, None, min_score=min_score, astronomy_only=True)
    finally:
        _astro.clear_active_window()
    return [e for e in (_serialize(o) for o in opps) if _passes_alignment_filter(e)]


async def _compute_month_all_locations(year: int, month: int, min_score: float = 0.35) -> list:
    """Monatsübersicht über ALLE Locations (On-Demand, gecacht). Ersetzt den
    365-Tage-Batch durch eine bedarfsgesteuerte, schnelle Monatsberechnung."""
    import asyncio as _asyncio
    from data.locations import LOCATIONS as _LOCS
    version = _gebiets_version
    # TASK-86 (AK-2): Cache-Schlüssel rundet min_score auf 2 Nachkommastellen — die
    # tatsächliche Ergebnisfilterung (weiter unten/in get_calendar) bleibt exakt, nur
    # der Cache-Schlüssel wird normalisiert (bestätigte Annahme, Weg-Gate TASK-86).
    rounded_min_score = round(min_score, 2)
    key = f"{year}-{month:02d}-{rounded_min_score}"
    if key in _ondemand_month_cache:
        _ondemand_month_cache.move_to_end(key)
        return _ondemand_month_cache[key]
    events: list = []
    # BUG-110: Orte zählen, damit "leer wegen Fehlern" von "echt leer" unterscheidbar ist.
    aktive = gz.aktive_orte(list(_LOCS))
    kennung = None
    # BUG-123 (Lauf 5, Befund A): Platte nur für einen Schwellenwert mit höchstens 2 Nachkommastellen. Der Dateischlüssel
    # rundet auf 2 Stellen, gerechnet wird aber mit dem echten Wert; ein krummer Wert (z. B. 0.354) dürfte sonst eine
    # Datei mit anderem Filter unter dem Schlüssel des Standardwerts ablegen, die nach dem Neustart als gültig geladen würde.
    if _monat_platte_erlaubt() and min_score == rounded_min_score:
        # BUG-123 (Lauf 4, Variante 2): ein früher fertig gerechneter Monat liegt auf der Platte -> laden statt rechnen.
        kennung = await _monat_kennung_holen(aktive)
        geladen = await _monat_von_platte(key, kennung) if kennung else None
        if geladen is not None:
            if version != _gebiets_version:
                return _ohne_pausierte(geladen)   # wie beim Rechnen: bei Umschalten nichts speichern
            _ondemand_month_cache[key] = geladen
            while len(_ondemand_month_cache) > _ONDEMAND_MONTH_CACHE_MAX_SIZE:
                _ondemand_month_cache.popitem(last=False)
            return geladen
    failed_count = 0
    # US-141 (Gruppe B): der Kalender wird nur für aktive Orte gerechnet.
    for i, loc in enumerate(aktive):
        try:
            events.extend(await _compute_location_month(loc, year, month, min_score))
        except Exception as e:
            failed_count += 1
            logger.error("On-Demand-Kalender %s %s-%s: %s", loc.id, year, month, e)
        if i % 8 == 0:
            await _asyncio.sleep(0)   # Event-Loop nicht blockieren
    if version != _gebiets_version:
        # Währenddessen wurde umgeschaltet: Ergebnis nicht speichern, aber ohne pausierte Orte ausliefern.
        return _ohne_pausierte(events)
    if aktive and failed_count == len(aktive):
        # BUG-110 (AK-2): Totalausfall als EIN Eintrag sichtbar machen, nicht nur als
        # Einzelzeilen pro Ort.
        logger.error(
            "On-Demand-Kalender %s-%02d: ALLE %d Orte fehlgeschlagen — Monat bleibt leer "
            "und wird nicht zwischengespeichert", year, month, len(aktive),
        )
    if not events and failed_count:
        # BUG-110 (AK-1): ein wegen Fehlern leeres Ergebnis nie zwischenspeichern, sonst
        # bleibt der Monat bis zum Neustart leer. Ein echt leeres Ergebnis (kein Fehler,
        # AK-4) wird weiterhin normal zwischengespeichert.
        return events
    _ondemand_month_cache[key] = events
    # TASK-86 (AK-3): Höchstgröße einhalten — ältesten Eintrag verdrängen (FIFO).
    while len(_ondemand_month_cache) > _ONDEMAND_MONTH_CACHE_MAX_SIZE:
        _ondemand_month_cache.popitem(last=False)
    if kennung and failed_count == 0:
        # BUG-123 (Lauf 4): nur vollständig gerechnete Monate auf die Platte; Schreiben im Hintergrund, die Antwort wartet nicht.
        _monat_schreibaufgaben.add(asyncio.ensure_future(_monat_auf_platte(key, kennung, events)))
        _monat_schreibaufgaben.difference_update({t for t in _monat_schreibaufgaben if t.done()})
    return events


# BUG-123 (Lauf 4, Variante 2): ein fertig gerechneter Monat wird zusätzlich auf der Platte abgelegt und nach einem
# Neustart daraus geladen, statt neu gerechnet. Nur im Betrieb (im Testmodus nie, siehe _monat_platte_erlaubt).
# Format: eine Textdatei im Cache-Ordner; Zeile 1 = Kopf (Format, Schlüssel, Kennung der Datengrundlage, Anzahl),
# danach je Zeile ein Block von höchstens _MONAT_DATEI_BLOCK Terminen. Kleine Blöcke, damit weder beim Schreiben noch
# beim Lesen die Hauptschleife länger als einige Millisekunden angehalten wird (ein einziges json.loads über ~40 MB
# würde sie sekundenlang sperren). Kein zweiter Gesamt-Satz im Arbeitsspeicher: geschrieben und gelesen wird blockweise.
_MONAT_DATEI_FORMAT = 1
_MONAT_DATEI_BLOCK = 250
_MONAT_DATEI_ANZAHL_MAX = 3   # höchstens so viele Monatsdateien insgesamt (inkl. der des aktuellen Monats, die nie entfernt wird)
_monat_schreibaufgaben: set = set()   # Verweise auf laufende Schreib-Aufgaben (sonst könnte sie die Speicherbereinigung vorzeitig beenden)
_monat_schreibt: set = set()          # Schlüssel, die gerade geschrieben werden (kein zweiter Schreiber für denselben Monat)
_rechencode_kennung: Optional[str] = None


def _monat_platte_erlaubt() -> bool:
    """Wie `_wetter_speicher_erlaubt()`: im Testmodus (FOTOALERT_NO_BACKGROUND=1) wird der echte Cache-Ordner nie
    benutzt, damit ein Test weder echte Dateien schreibt noch von einer Datei aus früherem Lauf beeinflusst wird."""
    return not (_NO_BACKGROUND and _CACHE_DIR == _WETTER_SPEICHER_STANDARDORDNER)


def _monat_datei(key: str) -> Path:
    return _CACHE_DIR / ("ondemand_monat_%s.jsonl" % key)


def _monat_kennung(aktive: list) -> str:
    """Kennung der Datengrundlage eines Monats: Rechencode (calculations/*.py, precompute.py, Rechnung je Ort) plus alle
    Angaben der aktiven Orte. Ändert sich eines davon (Ort geändert/neu/gelöscht, Gebiet umgeschaltet, Rechencode neu),
    passt die Kennung nicht mehr, und die Datei wird nicht benutzt. Ein Release, der nur Oberfläche oder anderen
    Servercode ändert, lässt sie unverändert. Läuft in einem Hilfsfaden (liest Dateien)."""
    global _rechencode_kennung
    import hashlib
    import inspect
    if _rechencode_kennung is None:
        h = hashlib.sha256()
        basis = Path(__file__).parent
        for p in sorted((basis / "calculations").glob("*.py")) + [basis / "precompute.py"]:
            h.update(p.name.encode("utf-8"))
            h.update(p.read_bytes())
        try:
            h.update(inspect.getsource(_compute_location_month).encode("utf-8"))
        except (OSError, TypeError):
            pass
        _rechencode_kennung = h.hexdigest()
    h = hashlib.sha256()
    h.update(("f%d|%s|" % (_MONAT_DATEI_FORMAT, _rechencode_kennung)).encode("utf-8"))
    for loc in sorted(aktive, key=lambda o: str(o.id)):
        h.update(repr(loc).encode("utf-8"))
    return h.hexdigest()


async def _monat_kennung_holen(aktive: list) -> Optional[str]:
    try:
        return await asyncio.get_running_loop().run_in_executor(None, _monat_kennung, aktive)
    except Exception as e:
        logger.warning("BUG-123 Monatsdatei: Kennung nicht bildbar, Monat wird ohne Platte gerechnet: %s", e)
        return None


def _monat_datei_oeffnen(pfad: Path):
    try:
        return open(pfad, "r", encoding="utf-8")
    except FileNotFoundError:
        return None


async def _monat_von_platte(key: str, kennung: str) -> Optional[list]:
    """Lädt den Monat aus seiner Datei, wenn sie vollständig ist und zur Kennung passt; sonst None (dann wird gerechnet).
    Lesen im Hilfsfaden, Parsen blockweise in der Hauptschleife (je Block wenige Millisekunden)."""
    loop = asyncio.get_running_loop()
    f = None
    try:
        f = await loop.run_in_executor(None, _monat_datei_oeffnen, _monat_datei(key))
        if f is None:
            return None
        kopf = json.loads(await loop.run_in_executor(None, f.readline) or "{}")
        if kopf.get("format") != _MONAT_DATEI_FORMAT or kopf.get("key") != key or kopf.get("kennung") != kennung:
            logger.info("BUG-123 Monatsdatei %s passt nicht mehr zur Datengrundlage, wird neu gerechnet", key)
            return None
        events: list = []
        bloecke = 0
        while True:
            zeile = await loop.run_in_executor(None, f.readline)
            if not zeile:
                break
            events.extend(json.loads(zeile))
            bloecke += 1
        if bloecke != kopf.get("bloecke") or len(events) != kopf.get("anzahl"):
            logger.warning("BUG-123 Monatsdatei %s unvollständig (%d von %s Terminen), wird neu gerechnet",
                           key, len(events), kopf.get("anzahl"))
            return None
        logger.info("BUG-123 Monat %s aus Datei geladen: %d Termine", key, len(events))
        return events
    except Exception as e:
        logger.warning("BUG-123 Monatsdatei %s nicht lesbar, wird neu gerechnet: %s", key, e)
        return None
    finally:
        if f is not None:
            f.close()


def _monat_dateien_aufraeumen() -> None:
    """Hält höchstens _MONAT_DATEI_ANZAHL_MAX Monatsdateien insgesamt und räumt alte Temp-Dateien ab. Die Datei des
    aktuellen Monats (Ortszeit, Standardwert 0.35, wie _prewarm_calendar) wird nie gelöscht und zählt mit; der Rest
    sind die jüngsten Dateien nach Änderungszeit (BUG-123 Lauf 5, Befund B)."""
    jetzt = _time.time()
    heute = date.today()
    geschuetzt = _monat_datei("%d-%02d-0.35" % (heute.year, heute.month))
    dateien = sorted((p for p in _CACHE_DIR.glob("ondemand_monat_*.jsonl") if p != geschuetzt),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    for p in dateien[max(_MONAT_DATEI_ANZAHL_MAX - (1 if geschuetzt.exists() else 0), 0):]:
        p.unlink()
    for p in _CACHE_DIR.glob("ondemand_monat_*.jsonl.tmp-*"):
        if jetzt - p.stat().st_mtime > 3600:
            p.unlink()


def _monat_datei_festschreiben(f) -> None:
    f.flush()
    _os.fsync(f.fileno())


async def _monat_auf_platte(key: str, kennung: str, events: list) -> None:
    """Schreibt einen fertigen Monat atomar (Temp-Datei, fsync, os.replace) blockweise in seine Datei. Jeder Fehler
    (Platte voll, Rechte) wird nur protokolliert: der Kalender selbst ist davon nie betroffen."""
    if key in _monat_schreibt:
        return
    _monat_schreibt.add(key)
    loop = asyncio.get_running_loop()
    pfad = _monat_datei(key)
    tmp = pfad.with_name("%s.tmp-%d" % (pfad.name, _os.getpid()))
    try:
        n = len(events)
        bloecke = (n + _MONAT_DATEI_BLOCK - 1) // _MONAT_DATEI_BLOCK
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            kopf = {"format": _MONAT_DATEI_FORMAT, "key": key, "kennung": kennung, "anzahl": n, "bloecke": bloecke,
                    "geschrieben": datetime.now(timezone.utc).isoformat()}
            f.write(json.dumps(kopf, ensure_ascii=False) + "\n")
            for i in range(0, n, _MONAT_DATEI_BLOCK):
                f.write(json.dumps(events[i:i + _MONAT_DATEI_BLOCK], ensure_ascii=False, separators=(",", ":")) + "\n")
                await asyncio.sleep(0)   # Hauptschleife nach jedem Block freigeben
            await loop.run_in_executor(None, _monat_datei_festschreiben, f)
        _os.replace(tmp, pfad)
        await loop.run_in_executor(None, _monat_dateien_aufraeumen)
        logger.info("BUG-123 Monat %s auf Platte gesichert: %d Termine, %d Bytes", key, n, pfad.stat().st_size)
    except Exception as e:
        logger.warning("BUG-123 Monat %s konnte nicht auf Platte gesichert werden: %s", key, e)
        try:
            tmp.unlink()
        except OSError:
            pass
    finally:
        _monat_schreibt.discard(key)


# BUG-123: Sperre gegen Doppelrechnung. Gleichzeitige Abrufe (und das Vorwärmen beim Start) desselben Monats
# teilen sich EINE laufende Rechnung, statt je eine eigene Komplettrechnung zu starten. /calendar wartet nur kurz
# auf sie und meldet danach sofort "calculating" (statt stumm zu warten).
_KALENDER_WARTEZEIT_S = 0.5
_KALENDER_HINWEIS = "Der Kalender wird gerade berechnet, bitte kurz warten."
_monat_laeufe: dict = {}   # Schlüssel (wie Monatsspeicher) -> (laufende Aufgabe, Gebiets-Stand beim Start)


def _monat_lauf_holen(year: int, month: int, min_score: float) -> "asyncio.Future":
    """Liefert die laufende Rechnung dieses Monats oder startet genau eine neue. Eine Rechnung, die vor einer
    Gebiets-Umschaltung gestartet wurde, wird nicht mitbenutzt (neuer Stand -> neue Rechnung)."""
    key = f"{year}-{month:02d}-{round(min_score, 2)}"
    lauf = _monat_laeufe.get(key)
    if lauf is not None and not lauf[0].done() and lauf[1] == _gebiets_version:
        return lauf[0]
    if key not in _ondemand_month_cache:   # nur wenn wirklich gerechnet wird (nicht bei Treffer im Monatsspeicher)
        logger.info("BUG-123 Monatsrechnung gestartet: %s", key)   # AK-5: im Dienst-Protokoll zählbar
    aufgabe = asyncio.ensure_future(_compute_month_all_locations(year, month, min_score))

    def _fertig(t, key=key):
        if _monat_laeufe.get(key, (None,))[0] is t:
            _monat_laeufe.pop(key, None)
        if not t.cancelled():
            t.exception()   # Fehler als abgeholt markieren; wer wartet, bekommt ihn über t.result()

    aufgabe.add_done_callback(_fertig)
    _monat_laeufe[key] = (aufgabe, _gebiets_version)
    return aufgabe


@app.get("/calendar")
async def get_calendar(
    location_id: Optional[str] = None,
    month: Optional[int] = None,
    year: Optional[int] = None,
    min_score: float = 0.35,
) -> dict:
    """
    Jahreskalender: astronomy-only Events für alle Locations, 365 Tage.
    month (1–12) + year filtern serverseitig – Clients sollten immer beide
    Parameter übergeben, um den Payload klein zu halten (~1–3 MB / Monat).

    TASK-25 / AK5: Bei aktivem On-Demand-Flag und gesetzter location_id wird der
    Kalender für genau diese Location + Monat **live** berechnet (Window-Engine),
    ohne dass ein 365×N-Batch nötig ist.
    """
    if os.getenv("FOTOALERT_ONDEMAND", "0") == "1" and month and year:
        from data.locations import LOCATIONS as _LOCS
        if location_id:
            loc = next((l for l in _LOCS if l.id == location_id), None)
            if loc is None:
                return {"status": "not_found", "events": [], "total": 0,
                        "message": f"Location {location_id} unbekannt."}
            # US-141: für einen pausierten Ort gibt es keinen Kalender (Anzeige: „pausiert“)
            events = [] if gz.ist_pausiert(loc) else await _compute_location_month(loc, year, month, min_score)
        else:
            # Alle Locations: aus dem Monats-Cache; sonst läuft genau eine Rechnung (BUG-123), auf die hier
            # nur kurz gewartet wird — dauert sie länger, kommt sofort die Antwort "wird berechnet".
            lauf = _monat_lauf_holen(year, month, min_score)
            fertig, _ = await asyncio.wait({lauf}, timeout=_KALENDER_WARTEZEIT_S)
            if not fertig:
                return {"status": "calculating", "events": [], "total": 0, "message": _KALENDER_HINWEIS}
            events = lauf.result()
        return {"status": "ok", "on_demand": True, "computed_at": None,
                "total": len(events), "events": events}

    if not _calendar_cache:
        if _precompute_running:
            return {"status": "calculating", "events": [], "total": 0,
                    "message": "Erstberechnung läuft. Bitte in 2–5 Minuten neu laden."}
        return {"status": "no_cache", "events": [], "total": 0,
                "message": "Kein Kalender-Cache. Starte /refresh um die Berechnung anzustoßen."}

    events = _calendar_cache
    if location_id:
        events = [e for e in events if e["location_id"] == location_id]
    if month:
        events = [e for e in events if int(e["shoot_time"][5:7]) == month]
    if year:
        events = [e for e in events if int(e["shoot_time"][:4]) == year]
    if min_score != 0.35:
        events = [e for e in events if e["overall_score"] >= min_score]
    # US-141: Termine pausierter Orte werden nie ausgeliefert (erst NACH den anderen Filtern, damit die
    # große Kalenderliste nicht vollständig durchsucht wird)
    events = _ohne_pausierte(events)

    return {
        "status": "ok",
        # BUG-114: aus dem Arbeitsspeicher statt per erneutem Einlesen der
        # kompletten calendar.json (hielt den Server pro Abruf sekundenlang an).
        "computed_at": _calendar_computed_at,
        "total": len(events),
        "events": events,
    }


@app.get("/discover")
async def get_discover(
    min_score: float = 0.0,
    subject_id: Optional[str] = None,
    days: int = 14,
) -> dict:
    """
    Scout-Tab: Mond-Alignment-Chancen für die nächsten 14 Tage.
    Gibt vorberechnete Chancen aus dem Cache zurück.
    """
    if not _discover_cache:
        return {
            "status": "calculating",
            "opportunities": [],
            "total": 0,
            "generated_at": None,
            "message": "Scout-Pipeline läuft noch. Bitte in 1–2 Minuten neu laden.",
        }

    # US-141: Ergebnisse, deren Orte alle pausiert sind, werden sofort ausgeblendet (der Neulauf folgt im Hintergrund)
    opps = _entdecken_sichtbar(list(_discover_cache.get("opportunities", [])))
    cutoff = (date.today() + timedelta(days=days)).isoformat()

    if subject_id:
        opps = [o for o in opps if o["subject_id"] == subject_id]
    if min_score > 0:
        opps = [o for o in opps if o["score"] >= min_score]
    opps = [o for o in opps if o["day"] <= cutoff]

    return {
        "status": "ok",
        "generated_at": _discover_cache.get("generated_at"),
        "total": len(opps),
        "opportunities": opps,
    }


# TASK-83 ⚠️ Annahme (von Stephan im Weg-Gate bestätigt): 30 Tage Cookie-Lebensdauer,
# erhält die bisherige, praktisch unbegrenzte localStorage-Persistenz näherungsweise.
_SESSION_MAX_AGE_S = 60 * 60 * 24 * 30  # 30 Tage

# TASK-83 Nachtrag (Safari-Fund, Stephans manueller Test 2026-07-16): Die Pre-Mortem-
# Annahme im Ticket (MDN: Secure-Cookies funktionieren auch über http://localhost) galt
# NICHT für jeden Browser — Chrome macht für localhost stillschweigend eine Ausnahme,
# Safari nicht: das Cookie erscheint dort einfach nicht im Speicher-Tab, ohne
# Konsolen-Fehler. Produktion ist nicht betroffen (echtes HTTPS via Caddy). Secure daher
# nur in Prod hart erzwingen (nicht verhandelbar), im Dev-Modus weglassen — siehe
# TASK-19-Muster (`FOTOALERT_ENV`, data/store.py) für dieselbe dev/prod-Unterscheidung.
_COOKIE_SECURE = _os.getenv("FOTOALERT_ENV", "prod") == "prod"


@app.post("/login")
async def login(request: Request, response: Response, body: dict = Body(...)) -> dict:
    """US-66/TASK-83: Pflicht-Login. Passwort → Rolle (host/user) + HttpOnly-Sitzungscookie.

    Kein Username, kein Rollen-Auswahlfeld — die Rolle ergibt sich aus dem Passwort.
    TASK-83: Das Sitzungs-Ticket wandert vom JS-lesbaren Response-Body (bisher `token`)
    in ein HttpOnly/Secure/SameSite=Lax-Cookie — ein XSS-Skript kann es dadurch nicht
    mehr direkt auslesen. Kein Authorization-Header-Fallback (Weg-Gate-Entscheidung 3).

    TASK-86 (AK-4/AK-5): Vor der Passwortprüfung wird geprüft, ob die Absenderadresse
    aktuell wegen zu vieler Fehlversuche gesperrt ist (5 Fehlversuche / 15 Min.) — ein
    gesperrter Versuch bekommt sofort 429, ohne dass das Passwort geprüft wird. Ein
    erfolgreicher Login setzt den Fehlversuchs-Zähler dieser Adresse zurück.
    """
    client_key = rate_limit.enforce_login_lockout(_login_lockout, request)
    password = (body or {}).get("password", "")
    role = auth.role_for_password(password)
    if not role:
        _login_lockout.record_failure(client_key)
        raise HTTPException(status_code=401, detail="Falsches Passwort.")
    _login_lockout.record_success(client_key)
    response.set_cookie(
        key=auth.SESSION_COOKIE_NAME,
        value=auth.issue_token(role),
        max_age=_SESSION_MAX_AGE_S,
        path="/",
        httponly=True,
        secure=_COOKIE_SECURE,
        samesite="lax",
    )
    return {"role": role}


@app.post("/logout")
async def logout(response: Response) -> dict:
    """TASK-83: Neuer Endpoint — lässt das Sitzungscookie serverseitig verfallen.

    JS kann ein HttpOnly-Cookie nicht selbst löschen; bislang räumte Auth.logout() im
    Frontend nur localStorage auf (Cookie hätte weitergelebt). Max-Age=0 verfällt das
    Cookie sofort beim Client.
    """
    response.delete_cookie(
        key=auth.SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=_COOKIE_SECURE,
        samesite="lax",
    )
    return {"status": "ok"}


@app.post("/refresh-discover")
async def trigger_discover_refresh(background_tasks: BackgroundTasks, _role: str = Depends(auth.require_host)) -> dict:
    """Startet die Scout-Pipeline im Hintergrund (~1–3 Min.)."""
    background_tasks.add_task(_refresh_discover)
    return {"status": "started", "message": "Scout-Pipeline gestartet (~1–3 Min.)."}


@app.post("/register-device")
async def register_device(request: Request, token: str, platform: str = "ios") -> dict:
    # US-66: bewusst NICHT geschützt — die native iOS-App ist noch nicht login-fähig.
    # TASK-24: Token wird jetzt in SQLite persistiert (nicht mehr im RAM).
    # Auth-Schutz nachziehen, sobald die iOS-App ein Token sendet (Folge-Ticket).
    # TASK-86 (AK-6/AK-7): Token-Formatvalidierung zuerst (kein DB-Eintrag bei ungültigem
    # Token), danach Häufigkeits-Bremse pro Absenderadresse (10 Registrierungen/60s).
    if not rate_limit.is_valid_device_token(token):
        raise HTTPException(
            status_code=422,
            detail="token ist ungültig (erwartet: 20–256 druckbare ASCII-Zeichen).",
        )
    rate_limit.enforce_rate_limit(_register_device_limiter, request)
    is_new = _store.register_device_token(token=token, platform=platform)
    if not is_new:
        return {"status": "already_registered"}
    return {"status": "registered", "device_count": _store.device_token_count()}


@app.post("/refresh")
async def trigger_refresh(background_tasks: BackgroundTasks, _role: str = Depends(auth.require_host)) -> dict:
    """
    Startet eine volle Vorberechnung (precompute.py, feed+calendar) im Hintergrund.
    Dauert 2–5 Minuten. Danach werden die Caches automatisch neu geladen.
    """
    if _precompute_running:
        return {"status": "already_running", "message": "Vorberechnung läuft bereits."}
    background_tasks.add_task(_run_precompute, "full")
    return {"status": "started",
            "message": "Vorberechnung gestartet. Daten in ~2–5 Min. aktuell."}


@app.post("/refresh-feed")
async def trigger_feed_refresh(background_tasks: BackgroundTasks, _role: str = Depends(auth.require_host)) -> dict:
    """US-34: Nur 14-Tage Feed neu berechnen (precompute --feed-only). ~30–60s."""
    if _precompute_running:
        return {"status": "already_running", "message": "Vorberechnung läuft bereits."}
    background_tasks.add_task(_run_precompute, "feed")
    return {"status": "started", "message": "14-Tage Feed wird neu berechnet (~2–5 Min.)."}


@app.post("/refresh-calendar")
async def trigger_calendar_refresh(background_tasks: BackgroundTasks, _role: str = Depends(auth.require_host)) -> dict:
    """US-34: Nur Jahreskalender inkrementell neu berechnen. ~1–3 Min."""
    if _precompute_running:
        return {"status": "already_running", "message": "Vorberechnung läuft bereits."}
    background_tasks.add_task(_run_precompute, "calendar")
    return {"status": "started", "message": "Jahreskalender wird inkrementell neu berechnet (~1–3 Min.)."}


@app.post("/weather-refresh")
async def trigger_weather_refresh(background_tasks: BackgroundTasks, _role: str = Depends(auth.require_host)) -> dict:
    """
    Aktualisiert nur das Wetter-Overlay (T+3 Tage) im Hintergrund.
    Schnell: ~10–15s. Kein precompute nötig.
    """
    if _weather_run_active:
        # BUG-117 AK-6: kein zweiter Lauf neben dem laufenden
        return {"status": "already_running", "message": "Wetterlauf läuft bereits."}
    background_tasks.add_task(_weather_overlay, triggered_by="manual")
    return {"status": "started", "message": "Wetter-Overlay gestartet (~10s)."}


async def _run_sightline_refresh() -> None:
    """US-09: Manueller Refresh — Sichtachsen-Check für ALLE Locations neu ausführen.

    Analog zu _weather_overlay (Hintergrund-Job, Status via _job_status).
    Läuft sequenziell mit kurzer Pause zwischen Locations (Drosselung der
    externen Overpass-/OpenTopoData-Aufrufe, gleiches Muster wie der
    nächtliche QA-Lauf _QA_PASS_THROTTLE_S) — kein paralleler Sturm auf die
    beiden externen Dienste.
    """
    global _sightline_refresh_running
    t0 = _job_start("sightlines")
    _sightline_refresh_running = True
    try:
        for loc in LOCATIONS:
            try:
                await sightline_calc.update_location_sightline(_store, loc, _elevation_provider)
            except Exception as exc:
                logger.warning("Sichtachsen-Refresh: %s übersprungen (%s)", loc.id, exc)
            await asyncio.sleep(1.0)  # Drosselung externer Dienste
        # Aktualisierten Stand aus dem Store erneut auf LOCATIONS anwenden (Konsistenz
        # mit dem Start-Verhalten von _load_qa_values) und den Feed neu laden.
        _load_qa_values()
        # TASK-106: Nur der kleine Feed wird neu geladen, und zwar im Nebenstrang
        # (asyncio.to_thread), damit der Server beim Auffrischen ansprechbar bleibt.
        # Die große calendar.json wird hier bewusst NICHT mehr neu eingelesen: ein
        # Thread-Umzug allein hilft dort nicht, weil json.loads den GIL über die volle
        # Lesezeit hält (BUG-113, siehe Docstring von _load_calendar_cache()). Der
        # Kalender im Speicher bleibt unverändert; er wird weiterhin vom Volllauf bzw.
        # Kalenderlauf der Vorberechnung neu geladen.
        _feed_ausloeser_var.set("sichtachsen")   # BUG-119: nur für die Log-Zeile
        await asyncio.to_thread(_load_feed_cache)
        _job_done("sightlines", t0)
    except Exception as exc:
        # TASK-102: Voller Exception-Text nur ins Server-Log (logger.error), NICHT in
        # den Job-Status, weil GET /job-status unauthentifiziert ist und last_error
        # sonst rohe interne Fehlerdetails öffentlich preisgäbe.
        _job_error("sightlines", t0, "Interner Fehler beim Sichtachsen-Refresh — Details siehe Server-Log.")
        logger.error("Sichtachsen-Refresh fehlgeschlagen: %s", exc)
    finally:
        _sightline_refresh_running = False


@app.post("/sightline-refresh")
async def trigger_sightline_refresh(background_tasks: BackgroundTasks, _role: str = Depends(auth.require_host)) -> dict:
    """US-09: Stößt den Sichtachsen-Check für alle Locations manuell neu an
    (Host-only, analog zu /weather-refresh/-feed/-calendar). Dauert je nach
    Location-Anzahl mehrere Minuten (sequenzielle externe Calls, gedrosselt)."""
    if _sightline_refresh_running:
        return {"status": "already_running", "message": "Sichtachsen-Check läuft bereits."}
    background_tasks.add_task(_run_sightline_refresh)
    return {"status": "started", "message": "Sichtachsen-Check gestartet (kann mehrere Minuten dauern)."}


@app.get("/weather-map")
async def weather_map(hours: int = 72) -> dict:
    """US-112: Metadaten des Wetter-Karten-Overlays (weicher Verlauf, PNG je Stunde).

    Liefert Bounds (für L.imageOverlay), die gemeinsame 72-h-Stundenachse (UTC),
    Quellen-Status, Attribution und — pro Feld — die PNG-URLs je Stunde. Die
    Bilder selbst kommen über /weather-map/png/{field}/{idx}.

    Cache-Verhalten: Ist der Prozess-Cache frisch (< TTL), wird er direkt
    zurückgegeben (kein neuer Fetch). Sonst wird der Bau im Hintergrund
    angestoßen; bis er fertig ist liefert der Endpoint den (ggf. leeren) Stand
    mit `ready=false`, statt den Request zu blockieren.
    """
    global _weather_map_updated_at

    now = datetime.now(timezone.utc)
    fresh = (
        _weather_map_cache is not None
        and _weather_map_updated_at is not None
        and (now - _weather_map_updated_at) < _WEATHER_MAP_TTL
    )

    if not fresh and not _weather_map_building and not _NO_BACKGROUND:
        # Hintergrund-Bau anstoßen (blockiert den Request nicht)
        asyncio.create_task(_build_weather_map())

    if _weather_map_cache is None:
        # Noch nichts gebaut → leere, aber gültige Antwort (Frontend zeigt Hinweis)
        return {
            "ready": False,
            "bounds": weather_grib.overlay_bounds(),
            "hourly_times": [],
            "frames": {"clouds": [], "precip": []},
            "attribution": "Daten: DWD · MET Norway (CC BY 4.0)",
            "attribution_url": "https://www.met.no/en/free-meteorological-data",
            "sources": {"icon_d2": 0, "icon_eu": 0, "met": 0},
        }

    n = len(_weather_map_cache["hourly_times"])
    cloud = _weather_map_png.get("cloud", [])
    precip = _weather_map_png.get("precip", [])
    frames = {
        "clouds": [
            ("/weather-map/png/cloud/%d" % i) if (i < len(cloud) and cloud[i]) else None
            for i in range(n)
        ],
        "precip": [
            ("/weather-map/png/precip/%d" % i) if (i < len(precip) and precip[i]) else None
            for i in range(n)
        ],
    }
    return {
        "ready": True,
        "bounds": _weather_map_cache["bounds"],
        "hourly_times": _weather_map_cache["hourly_times"],
        "frames": frames,
        "attribution": _weather_map_cache["attribution"],
        "attribution_url": _weather_map_cache["attribution_url"],
        "sources": _weather_map_cache["sources"],
        "fetched_at": _weather_map_updated_at.isoformat() if _weather_map_updated_at else None,
    }


@app.get("/weather-map/png/{field}/{idx}")
async def weather_map_png(field: str, idx: int):
    """US-112: Liefert das interpolierte PNG einer Stunde (RGBA, weicher Verlauf)."""
    from fastapi import Response
    if field not in ("cloud", "precip"):
        raise HTTPException(status_code=404, detail="Unbekanntes Feld")
    frames = _weather_map_png.get(field, [])
    if idx < 0 or idx >= len(frames) or not frames[idx]:
        raise HTTPException(status_code=404, detail="Kein Bild für diese Stunde")
    return Response(
        content=frames[idx],
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=1800"},
    )


@app.post("/run-qa-pass")
async def trigger_qa_pass(_role: str = Depends(auth.require_host)) -> dict:
    """TASK-48 (On-Demand): Stößt den nächtlichen QA-Lauf einmalig sofort an.

    Damit lässt sich der QA-Lauf lokal/operativ testen, ohne bis 01:00 zu warten.
    Geschützt wie alle Host-/Admin-Aktionen (Depends(auth.require_host) → Host-Token,
    sonst 401/403). Läuft synchron und gibt eine kompakte Zusammenfassung zurück.

    Single-Flight bleibt: läuft bereits ein QA-Lauf oder ein Recompute, antwortet
    _run_qa_pass() mit status="skipped" (kein paralleler Start).
    """
    summary = await _run_qa_pass()
    if summary is None:
        # Defensiv — _run_qa_pass liefert seit TASK-48 immer ein dict.
        summary = {"status": "completed", "checked": 0, "improved": 0, "failed": 0}
    return summary


@app.get("/job-status")
async def get_job_status() -> dict:
    """US-34: Gibt den aktuellen Status aller Hintergrund-Jobs zurück."""
    return {
        "jobs": _job_status,
        "precompute_running": _precompute_running,
    }


# ---------------------------------------------------------------------------
# US-05: Quick Location Capture
# ---------------------------------------------------------------------------

class PreviewAlignmentRequest(BaseModel):
    observer_lat: float
    observer_lon: float
    subject_lat: float
    subject_lon: float
    subject_name: str = "Unbenannt"
    subject_height_m: float = 0.0
    subject_width_m: float = 0.0
    days: int = 14
    save: bool = False
    category: str = "SKYLINE"  # US-76: LocationCategory-Key, Default = SKYLINE
    special_notes: str = ""  # BUG-65: optionaler Hinweise-Text aus der Anlage-Maske
    # US-141: Land/Region wählt nur der Host bei der Anlage (sonst Vorschlag aus der Lage)
    land: Optional[str] = None
    region: Optional[str] = None


async def _save_alignment_as_location(
    req: "PreviewAlignmentRequest",
    profile,
    focal_length_mm: int,
    host: bool = False,
) -> Optional[str]:
    """
    Speichert das Alignment-Ergebnis als neue Custom Location.

    Triggert Recompute-Hook (TASK-17) und Backup-Task (TASK-18).
    BUG-35: Gibt die location_id zurück wenn gespeichert, None wenn Bedingung nicht erfüllt.
    """
    if not (req.save and req.subject_name and req.subject_name != "Unbenannt"):
        return None

    place = await _reverse_geocode(req.observer_lat, req.observer_lon)
    dist_m = round(profile.ground_distance_m)
    dist_txt = f"{dist_m // 1000},{dist_m % 1000 // 100} km" if dist_m >= 1000 else f"{dist_m} m"
    if place:
        desc = f"Blick vom {place} auf {req.subject_name}, {dist_txt} Entfernung."
    else:
        desc = f"Sichtachse auf {req.subject_name}, {dist_txt} Entfernung."

    new_loc = PhotoLocation(
        id=f"custom_{int(datetime.now().timestamp() * 1000)}",
        name=req.subject_name,
        description=desc,
        category=LocationCategory[req.category] if req.category in LocationCategory.__members__ else LocationCategory.SKYLINE,  # US-76
        observer_lat=req.observer_lat, observer_lon=req.observer_lon,
        subject_lat=req.subject_lat, subject_lon=req.subject_lon,
        subject_name=req.subject_name,
        subject_height_m=req.subject_height_m, subject_width_m=req.subject_width_m,
        distance_m=dist_m,
        focal_length_suggestions=[focal_length_mm],
        special_notes=req.special_notes,  # BUG-65: Nutzer-Hinweistext aus der Anlage-Maske durchreichen (BUG-60: weiterhin keine automatische Notiz)
        difficulty=1,
    )
    # US-141: Land und Region aus der Lage (nie nach Name). Nur der Host darf sie bei der Anlage
    # selbst wählen; für alle anderen zählt der Vorschlag.
    _vorschlag = gz.vorschlag(req.observer_lat, req.observer_lon, req.subject_name)
    _land, _region = _vorschlag.land, _vorschlag.region
    if host and getattr(req, "land", None):
        _land, _region = gz.normiere(req.land, getattr(req, "region", None))
        if not _regionen.ist_gueltig(_land, _region):
            raise HTTPException(status_code=422, detail="Die Region gehört nicht zu diesem Land.")
    new_loc.land, new_loc.region = _land, _region
    LOCATIONS.append(new_loc)
    _save_custom_location(new_loc)
    try:
        _save_location_override(new_loc.id, land=_land, region=_region)
    except Exception as exc:
        logger.warning("US-141: Zuordnung für %s nicht gespeichert (%s) – sie wird beim nächsten Start ergänzt", new_loc.id, exc)
    # US-141: Ein Ort in einem ausgeschalteten Land oder einer ausgeschalteten Region startet pausiert
    # und bleibt es, bis der Host das Gebiet einschaltet (kein Feed, kein Wetter, kein „wird aktualisiert“).
    _pausiert = gz.ist_pausiert(new_loc)
    if _pausiert:
        logger.info("US-141: neuer Ort %s startet pausiert (%s / %s ist aus)", new_loc.id, _land, _region)
        try:
            _store.mark_area_undecided(new_loc.id)
        except Exception as exc:
            logger.warning("US-141: offene Entscheidung für %s nicht vermerkt: %s", new_loc.id, exc)
    # BUG-35: Recompute als pending markieren bevor Task startet
    if not _pausiert:
        _recompute_pending.add(new_loc.id)
    # TASK-17: Recompute-Hook auch für neue Custom Locations triggern (war vorher missing)
    asyncio.create_task(_run_precompute_single(new_loc.id))
    # US-106 Teil 2: neue Location zeitnah auch im Entdecken-Bereich
    _trigger_discover_debounced()
    # TASK-18: Backup nach Create
    asyncio.create_task(asyncio.to_thread(backup.backup_after_edit, new_loc.id))
    return new_loc.id


@app.post("/preview-alignment")
async def preview_alignment(req: PreviewAlignmentRequest, request: Request = None, _role: str = Depends(auth.require_auth)) -> dict:
    # TASK-86 (AK-1): Häufigkeits-Bremse pro Absenderadresse (20 Aufrufe/60s) — die
    # bestehende Zeitraum-Deckelung (`days = min(req.days, 14)`, BUG-63) bleibt unten
    # unverändert bestehen (AK-8, Regression). `request` hat einen Default von None,
    # damit Direktaufrufe der Funktion ohne HTTP-Layer (siehe test_bug63.py,
    # Nebenläufigkeits-Regressionstest) weiterhin funktionieren; FastAPI liefert bei
    # echten HTTP-Requests immer ein echtes Request-Objekt, daher greift die Bremse
    # im echten Betrieb unverändert.
    if request is not None:
        rate_limit.enforce_rate_limit(_preview_alignment_limiter, request)
    if not (-90 <= req.observer_lat <= 90 and -180 <= req.observer_lon <= 180):
        raise HTTPException(status_code=400, detail="Ungültige Fotograf-Koordinaten.")
    if not (-90 <= req.subject_lat <= 90 and -180 <= req.subject_lon <= 180):
        raise HTTPException(status_code=400, detail="Ungültige Motiv-Koordinaten.")
    # BUG-98 AK9: identische/degenerierte Beobachter-/Motivkoordinaten wuerden sonst
    # ein stilles, bedeutungsloses Ergebnis liefern (Azimut faelschlich 0.0 Grad/Nord,
    # siehe calculate_subject_angular_profile()/is_degenerate) -- stattdessen ein
    # erklaerender 400er, bevor ueberhaupt Geodaten/Ephemeriden bemueht werden.
    if calculate_haversine_distance(
        req.observer_lat, req.observer_lon, req.subject_lat, req.subject_lon,
    ) < DEGENERATE_SUBJECT_DISTANCE_M:
        raise HTTPException(
            status_code=400,
            detail="Beobachter- und Motivkoordinaten sind identisch bzw. zu nah beieinander "
                   "-- keine Sichtachse berechenbar.",
        )

    # BUG-66: Geländeunterschied genau einmal pro Anfrage ermitteln (nicht in der
    # Alignment-Schleife weiter unten) und in die Winkelberechnung einfließen lassen.
    # Fehlende DEM-Abdeckung liefert automatisch (0.0, incomplete=True) statt Crash.
    elevation_difference_m, _elevation_incomplete = await _elevation_provider.elevation_difference(
        req.observer_lat, req.observer_lon, req.subject_lat, req.subject_lon)

    profile = calculate_subject_angular_profile(
        observer_lat=req.observer_lat, observer_lon=req.observer_lon,
        subject_lat=req.subject_lat, subject_lon=req.subject_lon,
        subject_height_m=req.subject_height_m, subject_width_m=req.subject_width_m,
        elevation_difference_m=elevation_difference_m,
    )

    if profile.angular_width_deg > 0.01:
        half_fov_rad = math.radians(profile.angular_width_deg * 5 / 2)
        fl_ideal = (36 / 2) / math.tan(half_fov_rad)
        standard_fls = [28, 35, 50, 75, 90, 135, 200, 280, 400, 560]
        focal_length_mm = min(standard_fls, key=lambda f: abs(f - fl_ideal))
    elif profile.ground_distance_m < 500:
        focal_length_mm = 50
    elif profile.ground_distance_m < 2000:
        focal_length_mm = 135
    else:
        focal_length_mm = 280

    today = date.today()
    days = min(req.days, 14)

    def _compute_alignments() -> list:
        # BUG-63 Option A (TASK-48-Muster): reine Rechenschleife, wird unten per
        # asyncio.to_thread aus dem Event-Loop ausgelagert — zusätzliche
        # Absicherung, falls sie unter Last doch spürbar blockiert.
        result = []
        for body in ("sun", "moon"):
            for day_offset in range(days):
                target_date = today + timedelta(days=day_offset)
                try:
                    aligns = find_precise_alignment_times(
                        observer_lat=req.observer_lat, observer_lon=req.observer_lon,
                        subject_lat=req.subject_lat, subject_lon=req.subject_lon,
                        subject_height_m=req.subject_height_m, subject_width_m=req.subject_width_m,
                        target_date=target_date, body=body,
                        az_tolerance_deg=4.0, min_quality=0.15,
                        elevation_difference_m=elevation_difference_m,
                    )
                    result.extend(aligns)
                except Exception as e:
                    logger.debug("Alignment-Fehler %s %s: %s", body, target_date, e)
        return result

    # BUG-63 Option B: Fenster-Engine aktivieren (Muster wie main.py ~2381/~2468),
    # damit find_precise_alignment_times() den schnellen, bereits vorhandenen
    # WindowEphemeris-Pfad statt des langsameren Alt-Pfads nutzt. try/finally
    # garantiert, dass der globale Fenster-State auch bei einer Exception
    # zurückgesetzt wird (Pre-Mortem-Szenario 4).
    from calculations.window_engine import WindowEphemeris
    import calculations.astronomy as _astro
    _astro.set_active_window(WindowEphemeris(req.observer_lat, req.observer_lon, today, days))
    try:
        all_alignments = await asyncio.to_thread(_compute_alignments)
    finally:
        _astro.clear_active_window()

    all_alignments.sort(key=lambda a: a.time)

    saved = await _save_alignment_as_location(req, profile, focal_length_mm, host=(_role == "host"))
    _neu = next((l for l in LOCATIONS if l.id == saved), None) if saved else None

    return {
        "profile": {
            "azimuth_deg": round(profile.azimuth_deg, 2),
            "ground_distance_m": round(profile.ground_distance_m, 1),
            "angular_altitude_base_deg": round(profile.angular_altitude_base_deg, 3),
            "angular_altitude_top_deg": round(profile.angular_altitude_top_deg, 3),
            "angular_width_deg": round(profile.angular_width_deg, 3),
        },
        "focal_length_mm": focal_length_mm,
        "alignments": [
            {
                "time": a.time.isoformat(),
                "body": a.body,
                "alignment_type": a.alignment_type,
                "celestial_azimuth": round(a.celestial_azimuth, 2),
                "celestial_altitude": round(a.celestial_altitude, 3),
                "azimuth_offset_deg": round(a.azimuth_offset_deg, 2),
                "altitude_offset_deg": round(a.altitude_offset_deg, 3),
                "quality_score": round(a.quality_score, 3),
            }
            for a in all_alignments[:30]
        ],
        "saved": saved is not None,
        "location_id": saved,  # BUG-35: ID für Frontend-Polling
        # US-141: wohin der neue Ort gehört und ob er pausiert startet (die Oberfläche zeigt dann den Hinweis)
        "land": getattr(_neu, "land", None) if _neu else None,
        "region": getattr(_neu, "region", None) if _neu else None,
        "paused": gz.ist_pausiert(_neu) if _neu else False,
    }


# ---------------------------------------------------------------------------
# BUG-35: Recompute-Status-Endpoint
# ---------------------------------------------------------------------------

@app.get("/recompute-status")
async def recompute_status() -> dict:
    """BUG-35 / US-106: Gibt IDs zurück für die ein Recompute noch aussteht.

    US-106: Eine ID bleibt jetzt so lange in 'pending', bis für die Location
    Feed UND Wetter stehen (nicht mehr schon nach dem Feed-Write). Das Frontend-
    Banner ('wird aktualisiert') folgt dieser Liste und verschwindet daher erst,
    wenn die Location wirklich vollständig fertig ist. In-memory, kein Auth nötig.
    """
    return {"pending": list(_recompute_pending), "running": _precompute_running}


# ---------------------------------------------------------------------------
# Reverse Geocoding + Location-Edit (US-57 / C+B)
# ---------------------------------------------------------------------------

@app.get("/reverse-geocode")
async def reverse_geocode_endpoint(lat: float, lon: float) -> dict:
    """Gibt Ortsnamen für Koordinaten via Nominatim zurück."""
    place = await _reverse_geocode(lat, lon)
    return {"place": place}


# ---------------------------------------------------------------------------
# US-120: Beispielbild-Upload (nur Host) — Datei-Upload statt JSON-PATCH
# ---------------------------------------------------------------------------

def _process_uploaded_image(raw: bytes) -> bytes:
    """
    Verarbeitet ein hochgeladenes Bild serverseitig (Pre-Mortem 1 + Rule 3):
    - EXIF-Ausrichtungskorrektur (ImageOps.exif_transpose): dreht die Pixel gemäß
      der im Foto gespeicherten Kamera-Ausrichtung, statt sich auf das (von vielen
      Anzeigeprogrammen ignorierte) EXIF-Orientation-Tag zu verlassen.
    - Verkleinerung auf max. _IMAGE_MAX_DIMENSION_PX an der langen Kante.
    - Iterative JPEG-Kompression bis ca. _IMAGE_TARGET_BYTES erreicht ist.
    Wirft ValueError bei ungültigen/nicht dekodierbaren Bilddaten (→ 400 im Endpoint).
    """
    try:
        img = Image.open(_io.BytesIO(raw))
        img.load()  # erzwingt vollständiges Decodieren (deckt kaputte/Fake-Bilddateien auf)
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError(f"Datei ist kein gültiges Bild: {exc}") from exc

    # EXIF-Ausrichtung anwenden, dann Tag entfernen (Pixel sind jetzt schon richtig herum)
    img = ImageOps.exif_transpose(img)

    # In RGB konvertieren (JPEG kennt kein Alpha/Palette; PNG mit Transparenz → weißer Hintergrund)
    if img.mode not in ("RGB", "L"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            img = img.convert("RGBA")
            bg.paste(img, mask=img.split()[-1])
        else:
            bg.paste(img.convert("RGB"))
        img = bg
    elif img.mode == "L":
        img = img.convert("RGB")

    # Auf sinnvolle Maximalmaße verkleinern (Seitenverhältnis bleibt erhalten)
    if max(img.size) > _IMAGE_MAX_DIMENSION_PX:
        img.thumbnail((_IMAGE_MAX_DIMENSION_PX, _IMAGE_MAX_DIMENSION_PX), Image.LANCZOS)

    # Iterative Qualitätsreduktion bis Zielgröße erreicht oder Qualität-Untergrenze
    quality = 88
    buf = _io.BytesIO()
    while True:
        buf.seek(0)
        buf.truncate(0)
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        if buf.tell() <= _IMAGE_TARGET_BYTES or quality <= 40:
            break
        quality -= 8

    return buf.getvalue()


def _resolve_location_image_dir_name(loc_id: str) -> str:
    """Dateiname für das Beispielbild einer Location (eindeutig, kollisionsfrei)."""
    return f"{loc_id}.jpg"


def _delete_location_image_file(filename: Optional[str]) -> None:
    """Löscht eine vorhandene Bilddatei aktiv (Pre-Mortem 2: keine verwaisten Dateien)."""
    if not filename:
        return
    try:
        path = _IMAGE_DIR / filename
        if path.exists():
            path.unlink()
            logger.info("Altes Beispielbild gelöscht: %s", filename)
    except Exception as exc:
        logger.warning("Konnte altes Beispielbild nicht löschen (%s): %s", filename, exc)


def _delete_location_qa_data(loc_id: str) -> None:
    """TASK-77: Entfernt QA-Zustand/-Werte einer gelöschten Location (best effort,
    gleiches Muster wie _delete_location_image_file — schlägt der Aufruf fehl,
    wird nur gewarnt, der restliche Löschvorgang bleibt unberührt)."""
    try:
        _store.delete_qa(loc_id)
    except Exception as exc:
        logger.warning("Konnte QA-Daten nicht entfernen (%s): %s", loc_id, exc)


@app.post("/locations/{loc_id}/image")
async def upload_location_image(
    loc_id: str,
    file: UploadFile = File(...),
    _role: str = Depends(auth.require_host),
) -> dict:
    """
    US-120: Lädt ein Beispielbild für eine Location hoch (nur Host).
    - Nimmt Dateien bis zur harten Obergrenze an (_IMAGE_HARD_LIMIT_BYTES), lehnt
      deutlich überdimensionierte Uploads klar ab, bevor Rechenzeit investiert wird.
    - Verarbeitet das Bild serverseitig (EXIF-Ausrichtung, Verkleinerung, Kompression).
    - Speichert die Datei zuerst vollständig auf der Festplatte, aktualisiert danach
      erst den Verweis in der Location (Pre-Mortem 3: keine Lese-vor-Schreib-Lücke).
    - Löscht die alte Bilddatei aktiv, falls vorhanden (Pre-Mortem 2).
    """
    target_loc = next((l for l in LOCATIONS if l.id == loc_id), None)
    if not target_loc:
        raise HTTPException(status_code=404, detail="Location nicht gefunden.")

    # TASK-102: Größe während des Einlesens in Chunks prüfen statt die komplette
    # Datei zuerst vollständig per await file.read() in den Speicher zu laden und
    # erst danach gegen _IMAGE_HARD_LIMIT_BYTES zu prüfen — bricht spätestens einen
    # Chunk über dem Limit ab, ohne den Rest einer überdimensionierten Datei noch
    # einzulesen. Verhalten für gültige Uploads bis zur Grenze bleibt unverändert.
    raw_chunks: list[bytes] = []
    total_bytes = 0
    while True:
        chunk = await file.read(_IMAGE_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > _IMAGE_HARD_LIMIT_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Datei zu groß (mehr als {_IMAGE_HARD_LIMIT_BYTES // (1024*1024)} MB). Maximal {_IMAGE_HARD_LIMIT_BYTES // (1024*1024)} MB pro Upload erlaubt.",
            )
        raw_chunks.append(chunk)
    raw = b"".join(raw_chunks)
    if not raw:
        raise HTTPException(status_code=400, detail="Datei ist leer.")

    try:
        processed = _process_uploaded_image(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    old_filename = getattr(target_loc, "image_filename", None)
    new_filename = _resolve_location_image_dir_name(loc_id)
    new_path = _IMAGE_DIR / new_filename

    # Erst vollständig schreiben, dann Verweis aktualisieren (Pre-Mortem 3)
    tmp_path = new_path.with_suffix(".tmp")
    tmp_path.write_bytes(processed)
    tmp_path.replace(new_path)  # atomarer Rename auf demselben Dateisystem

    # Verweis in der Location aktualisieren (beide Location-Arten).
    # US-126 Rule 3: Fokuspunkt bezieht sich auf das alte Bild und wird bei jedem
    # Ersetzen zurückgesetzt (NULL → Anzeige fällt auf Bildmitte 50/50 zurück),
    # damit kein "Geister"-Ausschnitt vom vorherigen Bild übernommen wird.
    if loc_id.startswith("custom_"):
        _store.update_custom(loc_id, image_filename=new_filename, image_focus_x=None, image_focus_y=None)
    else:
        _save_location_override(loc_id, image_filename=new_filename, image_focus_x=None, image_focus_y=None)
    target_loc.image_filename = new_filename
    target_loc.image_focus_x = None
    target_loc.image_focus_y = None

    # Alte Datei erst NACH erfolgreichem Ersetzen löschen, und nur wenn sie
    # tatsächlich einen anderen Namen hatte (hier immer gleich, da Dateiname == loc_id;
    # Pre-Mortem 2 bleibt trotzdem relevant falls das Namensschema sich künftig ändert)
    if old_filename and old_filename != new_filename:
        _delete_location_image_file(old_filename)

    if not _NO_BACKGROUND:
        asyncio.create_task(asyncio.to_thread(backup.backup_after_edit, loc_id))

    logger.info("Beispielbild hochgeladen für %s: %s (%d Bytes)", loc_id, new_filename, len(processed))
    return {"ok": True, "image_url": f"/location-images/{new_filename}", "size_bytes": len(processed)}


@app.delete("/locations/{loc_id}/image")
async def delete_location_image(loc_id: str, _role: str = Depends(auth.require_host)) -> dict:
    """
    US-125: Löscht das Beispielbild einer Location eigenständig (nur Host),
    ohne dass gleich die ganze Location gelöscht oder ein Ersatzbild hochgeladen
    werden muss.
    - Wiederverwendet die in US-120 gebaute _delete_location_image_file() (Pre-Mortem 2:
      keine verwaisten Dateien), statt eine eigene Lösch-Logik zu duplizieren.
    - Setzt image_filename auf der Location zurück (beide Location-Arten), analog zum
      bestehenden Aktualisierungs-Muster in upload_location_image / delete_location.
    - Edge Case (AK 7): Location ohne aktuell vorhandenes Bild → 404 statt Absturz.
    - Edge Case (AK 8): Location-ID existiert nicht → 404 "Location nicht gefunden".
    """
    target_loc = next((l for l in LOCATIONS if l.id == loc_id), None)
    if not target_loc:
        raise HTTPException(status_code=404, detail="Location nicht gefunden.")

    old_filename = getattr(target_loc, "image_filename", None)
    if not old_filename:
        raise HTTPException(status_code=404, detail="Diese Location hat aktuell kein Beispielbild.")

    # Verweis zuerst zurücksetzen (beide Location-Arten), danach Datei löschen —
    # gleiche Reihenfolge wie beim Ersetzen/Location-Löschen bereits etabliert.
    if loc_id.startswith("custom_"):
        _store.update_custom(loc_id, image_filename=None)
    else:
        _save_location_override(loc_id, image_filename=None)
    target_loc.image_filename = None

    _delete_location_image_file(old_filename)

    if not _NO_BACKGROUND:
        asyncio.create_task(asyncio.to_thread(backup.backup_after_edit, loc_id))

    logger.info("Beispielbild gelöscht für %s: %s", loc_id, old_filename)
    return {"ok": True, "deleted": True}


@app.patch("/locations/{loc_id}/image-focus")
async def update_location_image_focus(
    loc_id: str, body: dict = Body(...), _role: str = Depends(auth.require_host)
) -> dict:
    """
    US-126: Setzt/aktualisiert den Fokuspunkt für den angezeigten Bildausschnitt
    (nur Host). Rein clientseitige Anzeigeposition — das Originalbild bleibt
    unverändert, es wird nur die Position (Prozentwerte 0-100) persistiert.
    - Jederzeit nutzbar, auch nachträglich für Bilder, die schon vor diesem Ticket
      hochgeladen wurden (kein Kopplung an den Upload-Vorgang).
    - Gilt für Custom- UND Standard-Locations gleichermaßen (analog image_filename).
    - Edge Case: Location ohne Beispielbild → 404 (Fokuspunkt ohne Bild ergibt keinen Sinn).
    """
    target_loc = next((l for l in LOCATIONS if l.id == loc_id), None)
    if not target_loc:
        raise HTTPException(status_code=404, detail="Location nicht gefunden.")

    if not getattr(target_loc, "image_filename", None):
        raise HTTPException(status_code=404, detail="Diese Location hat aktuell kein Beispielbild.")

    x = body.get("image_focus_x")
    y = body.get("image_focus_y")
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        raise HTTPException(status_code=422, detail="image_focus_x/image_focus_y müssen Zahlen sein.")
    if not (0 <= x <= 100) or not (0 <= y <= 100):
        raise HTTPException(status_code=422, detail="image_focus_x/image_focus_y müssen zwischen 0 und 100 liegen.")
    x, y = float(x), float(y)

    if loc_id.startswith("custom_"):
        _store.update_custom(loc_id, image_focus_x=x, image_focus_y=y)
    else:
        _save_location_override(loc_id, image_focus_x=x, image_focus_y=y)
    target_loc.image_focus_x = x
    target_loc.image_focus_y = y

    if not _NO_BACKGROUND:
        asyncio.create_task(asyncio.to_thread(backup.backup_after_edit, loc_id))

    logger.info("Bildausschnitt-Fokuspunkt gesetzt für %s: (%.1f, %.1f)", loc_id, x, y)
    return {"ok": True, "image_focus_x": x, "image_focus_y": y}


def _validate_patch_fields(allowed: dict) -> dict:
    """TASK-60 (aus patch_location extrahiert): Validiert + normalisiert die PATCH-Feldwerte
    (Koordinaten ±90°/±180°, numerische Felder inkl. float-Cast, focal_length_suggestions
    inkl. int-Cast 8–1200mm). Wirft HTTPException(422) bei ungültigen Werten. Gibt den
    normalisierten Dict zurück — MUSS vor dem target_loc-Lookup in patch_location() aufgerufen
    werden, sonst kippt die Fehler-Präzedenz für ungültige Felder gegen eine nicht-existente
    loc_id von 422 auf 404."""
    # BUG-95: Nicht-Leer-Prüfung für Textfelder, die inhaltlich nicht leer sein dürfen
    # (name, subject_name) — analog zum bestehenden Client-seitigen "Name"-Check, jetzt
    # auch serverseitig, damit ein direkter API-Aufruf die Prüfung nicht umgehen kann.
    # description/special_notes sind bewusst NICHT in dieser Menge, da sie legitim leer
    # sein dürfen. Whitespace-only zählt ebenfalls als leer (erst trimmen, dann prüfen).
    REQUIRED_NON_EMPTY_TEXT_FIELDS = {"name", "subject_name"}
    for f in REQUIRED_NON_EMPTY_TEXT_FIELDS & TEXT_FIELDS & allowed.keys():
        val = allowed[f]
        if not isinstance(val, str) or not val.strip():
            raise HTTPException(status_code=422, detail=f"{f} darf nicht leer sein.")

    # Koordinaten validieren
    for f in COORD_FIELDS & allowed.keys():
        val = allowed[f]
        if not isinstance(val, (int, float)):
            raise HTTPException(status_code=422, detail=f"{f} muss eine Zahl sein.")
        if "lat" in f and not (-90 <= val <= 90):
            raise HTTPException(status_code=422, detail=f"{f} außerhalb ±90°.")
        if "lon" in f and not (-180 <= val <= 180):
            raise HTTPException(status_code=422, detail=f"{f} außerhalb ±180°.")

    # Numerische Felder validieren: observer_floor_height_m (US-62), subject_height_m/
    # subject_width_m (US-128) — Zahl, ≥ 0, 0 ist ein gültiger Bestandswert (z.B.
    # geltow_havelblick ohne vertikales Motiv).
    for f in NUMERIC_FIELDS & allowed.keys():
        val = allowed[f]
        if not isinstance(val, (int, float)):
            raise HTTPException(status_code=422, detail=f"{f} muss eine Zahl sein.")
        if val < 0:
            raise HTTPException(status_code=422, detail=f"{f} muss ≥ 0 sein.")
        allowed[f] = float(val)

    # BUG-84: category validieren -- nur bekannte Enum-Member-Namen (die Keys, die das
    # Frontend-Dropdown auch als <option value> sendet, z.B. "WASSER"), sonst 422. Bewusst
    # KEIN stiller Fallback auf SKYLINE hier (anders als coerce_category_value): eine
    # bewusste, aber fehlerhafte PATCH-Eingabe soll AK5 (ehrliche Fehlermeldung) auslösen,
    # nicht lautlos umgebogen werden.
    for f in CATEGORY_FIELDS & allowed.keys():
        val = allowed[f]
        if not isinstance(val, str) or val not in LocationCategory.__members__:
            raise HTTPException(status_code=422, detail=f"{f} enthält einen unbekannten Kategorie-Wert.")

    # BUG-84: difficulty validieren -- nur 1/2/3 gültig (siehe data/locations.py
    # PhotoLocation.difficulty-Kommentar "1=einfach, 3=schwer"). Eigene Regel statt der
    # generischen "numeric"-Validierung oben, die auf float casten würde
    # (schemas.py:LocationOut.difficulty ist int).
    for f in DIFFICULTY_FIELDS & allowed.keys():
        val = allowed[f]
        try:
            ival = int(val)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail=f"{f} muss eine ganze Zahl sein.")
        if ival not in (1, 2, 3):
            raise HTTPException(status_code=422, detail=f"{f} muss 1, 2 oder 3 sein.")
        allowed[f] = ival

    # US-141: Land und Region — nur bekannte Werte (die feste Liste aus data/regionen.py)
    for f in GEBIET_FIELDS & allowed.keys():
        val = allowed[f]
        if f == "land" and (not isinstance(val, str) or val not in _regionen.REGIONEN):
            raise HTTPException(status_code=422, detail="land ist kein bekanntes Land.")
        if f == "region" and val is not None and not isinstance(val, str):
            raise HTTPException(status_code=422, detail="region muss ein Text oder leer sein.")

    # focal_length_suggestions validieren (BUG-22)
    if "focal_length_suggestions" in allowed:
        val = allowed["focal_length_suggestions"]
        if not isinstance(val, list):
            raise HTTPException(status_code=422, detail="focal_length_suggestions muss eine Liste sein.")
        parsed = []
        for v in val:
            if not isinstance(v, (int, float)) or not (8 <= v <= 1200):
                raise HTTPException(status_code=422, detail=f"Brennweite {v} ungültig (8–1200 mm).")
            parsed.append(int(v))
        allowed["focal_length_suggestions"] = parsed

    return allowed


def _compute_patch_persist_fields(allowed: dict) -> dict:
    """TASK-60 (aus patch_location extrahiert): US-128 (Frage 1, Option B) — eine bewusste
    Korrektur von subject_height_m markiert den Wert als recherchiert, nicht mehr als
    unbearbeiteten Locationscout-Import-Platzhalter (discover/subjects.py:_is_placeholder()).
    Bewusst getrennt von `allowed` gehalten, damit dieser interne Seiteneffekt-Flag nicht in
    der API-Response ("updated") auftaucht."""
    if "subject_height_m" in allowed:
        return dict(allowed, subject_height_researched=True)
    return allowed


def _normiere_gebiet_patch(allowed: dict, target_loc) -> dict:
    """US-141: Macht aus den angegebenen Feldern land/region ein gültiges Paar (beide werden immer
    zusammen gespeichert). Nur Region -> Land bleibt; nur Land -> Region bleibt, wenn es dasselbe
    Land ist, sonst der Vorschlag aus der Lage (falls dasselbe Land) oder „Ohne Region“.
    Wirft 422 bei einer Region, die nicht zum Land gehört."""
    if not (GEBIET_FIELDS & allowed.keys()):
        return allowed
    akt_land, akt_region = gz.gebiet_des_ortes(target_loc)
    land = allowed.get("land", akt_land)
    if "region" in allowed:
        region = allowed["region"]
    elif land == akt_land:
        region = akt_region
    else:
        vorschlag = gz.vorschlag(target_loc.observer_lat, target_loc.observer_lon)
        region = vorschlag.region if vorschlag.land == land else None
    land, region = gz.normiere(land, region)
    if not _regionen.ist_gueltig(land, region):
        raise HTTPException(status_code=422, detail="Die Region gehört nicht zu diesem Land.")
    neu = dict(allowed)
    neu["land"], neu["region"] = land, region
    return neu


def _persist_location_patch(loc_id: str, persist_fields: dict) -> None:
    """TASK-60 (aus patch_location extrahiert): Custom-/Standard-Location-Verzweigung für die
    Persistierung eines PATCH. Wirft HTTPException(404) wenn eine Custom-Location nicht in der
    Datei/DB gefunden wird.

    US-141: Land und Region werden immer als Korrektur (Override) gespeichert, auch für eigene Orte
    (die Tabelle der eigenen Orte hat dafür keine Spalten)."""
    gebiet = {k: v for k, v in persist_fields.items() if k in GEBIET_FIELDS}
    if gebiet:
        _save_location_override(loc_id, **gebiet)
        persist_fields = {k: v for k, v in persist_fields.items() if k not in GEBIET_FIELDS}
        if not persist_fields:
            return
    if loc_id.startswith("custom_"):
        # subject_height_researched ist keine Spalte in custom_locations (Custom-Locations
        # werden nie mit False angelegt, Default bleibt beim Neu-Laden ohnehin True) — nicht an
        # die dynamische SQL-UPDATE-Kwargs durchreichen, sonst "no such column"-Fehler.
        db_fields = {k: v for k, v in persist_fields.items() if k != "subject_height_researched"}
        ok = _update_custom_location_file(loc_id, **db_fields)
        if not ok:
            raise HTTPException(status_code=404, detail="Custom Location nicht in Datei gefunden.")
    else:
        # Standard-Location: Overrides in SQLite persistieren (location_overrides speichert
        # Felder generisch als JSON-Blob, kein Schema-Problem für subject_height_researched).
        _save_location_override(loc_id, **persist_fields)


def _trigger_patch_recompute(loc_id: str, allowed: dict) -> bool:
    """TASK-60 (aus patch_location extrahiert): TASK-12 — Koordinaten oder
    observer_floor_height_m geändert → Single-Location Recompute anstoßen. Gibt
    needs_recompute für die Response zurück."""
    needs_recompute = bool(RECOMPUTE_TRIGGER_FIELDS & allowed.keys())
    if needs_recompute:
        logger.info("Recompute-relevante Felder für '%s' geändert – starte Single-Location Recompute", loc_id)
        # US-141: ein pausierter Ort bekommt nur seine Ortsdaten neu gerechnet (kein Feed/Wetter) —
        # also auch kein „wird aktualisiert“-Hinweis.
        if loc_id not in _pausierte_ort_ids():
            _recompute_pending.add(loc_id)  # US-106: sofort pending, damit Banner ehrlich bleibt
        asyncio.create_task(_run_precompute_single(loc_id))
        _trigger_discover_debounced()  # US-106 Teil 2: Entdecken zieht zeitnah nach
    return needs_recompute


@app.patch("/locations/{loc_id}")
async def patch_location(loc_id: str, body: dict = Body(...), _role: str = Depends(auth.require_host)) -> dict:
    """Aktualisiert Felder einer Location (alle Typen; Koordinaten + Name + Beschreibung + Höhenkorrektur)."""
    # US-128: Die drei vormals redundant gepflegten Feld-Listen (hier + main.py
    # _load_location_overrides + precompute.py _OVERRIDE_FIELDS) sind jetzt aus
    # data/locations.py:LOCATION_FIELD_RULES abgeleitet (eine gemeinsame Quelle).
    all_allowed_fields = PATCHABLE_LOCATION_FIELDS
    allowed = {k: v for k, v in body.items() if k in all_allowed_fields}
    if not allowed:
        raise HTTPException(status_code=400, detail="Keine gültigen Felder (name, description, special_notes, subject_name, observer_lat/lon, subject_lat/lon, observer_floor_height_m, subject_height_m, subject_width_m, focal_length_suggestions, category, difficulty).")

    # TASK-60: Validierung MUSS vor dem target_loc-Lookup laufen — sonst kippt die
    # Fehlerantwort für ungültige Felder bei einer nicht-existenten loc_id von 422 auf 404.
    allowed = _validate_patch_fields(allowed)

    # In-Memory-Location suchen
    target_loc = next((l for l in LOCATIONS if l.id == loc_id), None)
    if not target_loc:
        raise HTTPException(status_code=404, detail="Location nicht gefunden.")

    # US-141: Land/Region zu einem gültigen Paar machen (422 bei falscher Region)
    allowed = _normiere_gebiet_patch(allowed, target_loc)
    vorher_pausiert = _pausierte_ort_ids() if GEBIET_FIELDS & allowed.keys() else None

    persist_fields = _compute_patch_persist_fields(allowed)
    _persist_location_patch(loc_id, persist_fields)

    # In-Memory-Liste aktualisieren (inkl. Seiteneffekt-Flag, falls gesetzt)
    # BUG-84: "category" wird persistiert (SQLite/Override-JSON) als Enum-Member-NAME
    # (String, z.B. "WASSER") -- fuers In-Memory-Objekt aber gezielt in eine echte
    # LocationCategory-Instanz konvertiert (Pre-Mortem Szenario 1: ein roher String in
    # target_loc.category würde beim nächsten GET /locations mit `.value` crashen).
    for k, v in persist_fields.items():
        if k == "category":
            v = coerce_category_value(v)
        setattr(target_loc, k, v)

    # US-141: Umhängen in ein anderes Land/eine andere Region ändert, ob der Ort pausiert ist
    if vorher_pausiert is not None:
        _nach_gebietsaenderung(vorher_pausiert)
        _trigger_discover_debounced()

    needs_recompute = _trigger_patch_recompute(loc_id, allowed)

    # TASK-18: Backup nach jedem erfolgreichen Edit (im Test-Modus aus – keine Git-Operationen)
    if not _NO_BACKGROUND:
        asyncio.create_task(asyncio.to_thread(backup.backup_after_edit, loc_id))

    antwort = {"ok": True, "updated": allowed, "recompute_triggered": needs_recompute,
               "paused": gz.ist_pausiert(target_loc)}
    # AK-87: ändert der Host die Koordinaten, ändert sich die Zuordnung NICHT von selbst; die Antwort
    # nennt nur den Vorschlag für die neue Lage (die Oberfläche fragt dann nach).
    if COORD_FIELDS & allowed.keys() and not (GEBIET_FIELDS & allowed.keys()):
        v = gz.vorschlag(target_loc.observer_lat, target_loc.observer_lon)
        akt = gz.gebiet_des_ortes(target_loc)
        antwort["gebiet_vorschlag"] = {"land": v.land, "region": v.region, "unsicher": v.unsicher,
                                       "abweichend": (v.land, v.region) != tuple(akt)}
    return antwort


# ---------------------------------------------------------------------------
# Location Delete (US-68 Slice 1 — nur Host)
# ---------------------------------------------------------------------------

@app.delete("/locations/{loc_id}", status_code=200)
async def delete_location(loc_id: str, _role: str = Depends(auth.require_host)) -> dict:
    """
    US-68 Slice 1: Löscht eine Location sofort (nur Host, kein Approval).
    - Custom Locations: aus SQLite entfernen.
    - Standard Locations: Tombstone-Override setzen (deleted=True); beim nächsten
      Server-Start wird die Location in _load_location_overrides herausgefiltert.
    In beiden Fällen: sofort aus LOCATIONS und Feed-/Kalender-Cache entfernen.
    """
    global _feed_cache, _calendar_cache

    target = next((l for l in LOCATIONS if l.id == loc_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Location nicht gefunden.")

    # US-120-Nachtrag: Dateiname des Beispielbilds vor dem Löschen sichern,
    # damit die zugehörige Datei danach mitentfernt werden kann (beide Location-Arten).
    image_filename = getattr(target, "image_filename", None)

    if loc_id.startswith("custom_"):
        ok = _store.delete_custom(loc_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Custom Location nicht in DB gefunden.")
    else:
        # Standard-Location: Tombstone damit der Neustart sie herausfiltert
        _store.upsert_override(loc_id, deleted=True)

    # TASK-77: QA-Zustand/-Werte für beide Löscharten gemeinsam bereinigen
    # (best effort, siehe _delete_location_qa_data — blockiert den Löschvorgang nicht)
    _delete_location_qa_data(loc_id)

    # Aus In-Memory-Liste entfernen
    LOCATIONS[:] = [l for l in LOCATIONS if l.id != loc_id]

    # US-120-Nachtrag: verwaiste Bilddatei entfernen, falls vorhanden (Pre-Mortem 2,
    # gleiches Muster wie beim Ersetzen eines Bildes in upload_location_image)
    _delete_location_image_file(image_filename)

    # Feed- und Kalender-Cache bereinigen (Events dieser Location)
    _feed_cache     = [e for e in _feed_cache     if e.get("location_id") != loc_id]
    _calendar_cache = [e for e in _calendar_cache if e.get("location_id") != loc_id]

    # BUG-118 (AK1): auch die Feed-DATEI auf der Festplatte bereinigen. Bisher blieb sie unverändert;
    # Serverstart, jede Einzel-Neuberechnung eines anderen Orts und die Sichtachsen-Prüfung lasen die
    # alte Datei wieder ein, und die Termine des gelöschten Orts waren zurück. Die große calendar.json
    # bleibt unangetastet (sie wird beim Einlesen bereinigt, siehe _load_calendar_cache).
    try:
        await asyncio.to_thread(cache_io.orte_aus_feed_entfernen, _OPP_CACHE, [loc_id])
    except Exception as exc:
        logger.warning("BUG-118: Feed-Datei nach dem Löschen von %s nicht bereinigt: %s", loc_id, exc)

    if not _NO_BACKGROUND:
        asyncio.create_task(asyncio.to_thread(backup.backup_after_edit, loc_id))

    logger.info("Location gelöscht (Host): %s", loc_id)
    return {"ok": True, "deleted": True, "id": loc_id}


# ---------------------------------------------------------------------------
# Location Verifications (BUG-26)
# ---------------------------------------------------------------------------

class VerificationIn(BaseModel):
    location_name: str = ""
    status: str          # 'ok' | 'issue'
    issue_type: str = ""
    comment: str = ""
    date: str            # YYYY-MM-DD


@app.get("/verifications")
async def get_all_verifications() -> list[dict]:
    """Gibt alle Verifikationen (alle Locations) zurück — für Frontend-Cache-Preload. Kein Auth."""
    with _store._connect() as conn:
        rows = conn.execute(
            "SELECT id, location_id, location_name, status, issue_type, comment, date "
            "FROM location_verifications ORDER BY id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/locations/{loc_id}/verifications")
async def get_verifications(loc_id: str) -> list[dict]:
    """Gibt alle Verifikationen für eine Location zurück (älteste zuerst). Kein Auth nötig."""
    return _store.get_verifications(loc_id)


@app.post("/locations/{loc_id}/verifications", status_code=201)
async def add_verification(loc_id: str, body: VerificationIn,
                           _role: str = Depends(auth.require_auth)) -> dict:
    """Speichert eine neue Verifikation (user + host)."""
    if body.status not in ("ok", "issue"):
        raise HTTPException(status_code=422, detail="status muss 'ok' oder 'issue' sein.")
    new_id = _store.add_verification(
        location_id=loc_id,
        location_name=body.location_name,
        status=body.status,
        issue_type=body.issue_type,
        comment=body.comment,
        date=body.date,
    )
    return {"ok": True, "id": new_id}


@app.delete("/locations/{loc_id}/verifications/last", status_code=200)
async def delete_last_verification(loc_id: str, _role: str = Depends(auth.require_auth)) -> dict:
    """Löscht den neuesten Verifikationseintrag für eine Location."""
    found = _store.delete_last_verification(loc_id)
    if not found:
        raise HTTPException(status_code=404, detail="Keine Verifikation gefunden.")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Location Ratings (US-89)
# ---------------------------------------------------------------------------

class RatingIn(BaseModel):
    value: int
    device_id: str


@app.get("/ratings")
async def get_all_ratings() -> list[dict]:
    """
    Gibt alle Roh-Bewertungen (alle Locations, alle Geräte) zurück —
    für den Frontend-Boot-Cache. Kein Auth. Frontend aggregiert client-seitig
    und leitet `mine` aus dem eigenen device_id ab (analog /verifications).
    """
    return _store.load_all_ratings()


@app.get("/locations/{loc_id}/ratings")
async def get_ratings(loc_id: str, device_id: str = "") -> dict:
    """
    Aggregat einer Location: {count, avg, mine}. Kein Auth.
    avg auf 1 Nachkommastelle, null bei count=0. mine = Wert des Geräts oder null.
    """
    return _store.get_rating_summary(loc_id, device_id or None)


@app.post("/locations/{loc_id}/ratings", status_code=201)
async def upsert_rating(loc_id: str, body: RatingIn,
                        _role: str = Depends(auth.require_auth)) -> dict:
    """Speichert/aktualisiert die Bewertung eines Geräts (Upsert). value 1–5."""
    if body.value < 1 or body.value > 5:
        raise HTTPException(status_code=422, detail="value muss zwischen 1 und 5 liegen.")
    if not body.device_id:
        raise HTTPException(status_code=422, detail="device_id ist erforderlich.")
    updated = datetime.now(timezone.utc).isoformat()
    _store.upsert_rating(
        location_id=loc_id,
        device_id=body.device_id,
        value=body.value,
        updated=updated,
    )
    return {"ok": True, **_store.get_rating_summary(loc_id, body.device_id)}


@app.delete("/locations/{loc_id}/ratings", status_code=200)
async def delete_rating(loc_id: str, device_id: str = "",
                        _role: str = Depends(auth.require_auth)) -> dict:
    """Löscht die Bewertung des aufrufenden Geräts. device_id als Query-Param."""
    if not device_id:
        raise HTTPException(status_code=422, detail="device_id ist erforderlich.")
    _store.delete_rating(loc_id, device_id)
    return {"ok": True, **_store.get_rating_summary(loc_id, device_id)}


# ---------------------------------------------------------------------------
# Camera Profiles (US-90)
# ---------------------------------------------------------------------------

_VALID_SENSORS = {"fullframe", "apsc_canon", "apsc_sony", "mft", "one_inch"}
_VALID_ORI = {"landscape", "portrait"}


class CameraProfileIn(BaseModel):
    device_id: str
    sensor: str
    fl: int
    ori: str


@app.get("/camera-profile")
async def get_camera_profile(device_id: str = "") -> dict:
    """
    Gibt das Kamera-Profil eines Geräts zurück.
    Unbekanntes Gerät → {} (HTTP 200, kein 404 — Frontend fällt auf Default zurück).
    Kein Auth erforderlich.
    """
    if not device_id:
        return {}
    profile = _store.get_camera_profile(device_id)
    return profile if profile is not None else {}


@app.post("/camera-profile", status_code=201)
async def upsert_camera_profile(
    body: CameraProfileIn,
    _role: str = Depends(auth.require_auth),
) -> dict:
    """Speichert/aktualisiert das Kamera-Profil eines Geräts (Upsert). Auth erforderlich."""
    if not body.device_id:
        raise HTTPException(status_code=422, detail="device_id ist erforderlich.")
    if body.sensor not in _VALID_SENSORS:
        raise HTTPException(
            status_code=422,
            detail=f"sensor muss einer von {sorted(_VALID_SENSORS)} sein."
        )
    if body.fl < 8 or body.fl > 1200:
        raise HTTPException(status_code=422, detail="fl muss zwischen 8 und 1200 liegen.")
    if body.ori not in _VALID_ORI:
        raise HTTPException(
            status_code=422,
            detail=f"ori muss einer von {sorted(_VALID_ORI)} sein."
        )
    updated = datetime.now(timezone.utc).isoformat()
    _store.upsert_camera_profile(
        device_id=body.device_id,
        sensor=body.sensor,
        fl=body.fl,
        ori=body.ori,
        updated=updated,
    )
    return {"ok": True, "sensor": body.sensor, "fl": body.fl, "ori": body.ori}


# ---------------------------------------------------------------------------
# Static Files (PWA) – muss NACH allen API-Routen kommen
# ---------------------------------------------------------------------------
import os, pathlib
from fastapi.responses import FileResponse

_web_dir = pathlib.Path(__file__).parent.parent / "web"

# sw.js explizit mit no-cache ausliefern, damit Browser-HTTP-Cache
# nie eine veraltete SW-Version einfriert (behebt 304-Problem)
@app.get("/sw.js")
async def service_worker() -> FileResponse:
    return FileResponse(
        str(_web_dir / "sw.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )

# US-120: Beispielbilder ausliefern — eigenes Verzeichnis, eigener Mount-Punkt,
# muss ebenfalls vor dem catch-all "/"-Mount stehen (StaticFiles matcht sonst nie).
# Cache-Control: Bild wird beim Ersetzen umbenannt? Nein (fester Dateiname je Location) —
# daher kurze TTL statt "immutable", damit ein Ersetzen zeitnah im Browser ankommt.
app.mount(
    "/location-images",
    StaticFiles(directory=str(_IMAGE_DIR)),
    name="location-images",
)

if _web_dir.exists():
    app.mount("/", StaticFiles(directory=str(_web_dir), html=True), name="web")
    logger.info("PWA Web-App wird ausgeliefert aus: %s", _web_dir)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
