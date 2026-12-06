"""
TASK-127: Der Block aus Wetterlauf, Wiederholung und Wetterkarte rückt um 12 Minuten nach hinten
(Wetterlauf :07 -> :19, Wiederholung nach der Notbremse ~:31 = 12 Minuten nach Lauf-Ende, Wetterkarte :27 -> :39).
Entscheidung Stephan 2026-11-15 („So umsetzen.“). Testfälle T1-T12 aus der Spec TASK-127 (BACKLOG.md), 1:1 übernommen.

Test-Agent (Orchestrator Phase 3), geschrieben VOR der Umsetzung, 2026-11-15.

Isolation wie in test_bug117.py / test_bug117_nachbesserung.py: Attrappe für den Wetterdienst (kein Netzwerk),
Wegwerf-Cache-Ordner (Fixture `isoliert`, autouse), der Planer wird durch eine Attrappe ersetzt (nichts wird wirklich
eingeplant), die Uhr in main wird auf einen festen Zeitpunkt gestellt. Keine echten Cache-Dateien, keine Netzzugriffe.

Quelle aller erwarteten Uhrzeiten: Handrechnung aus Stephans Entscheidung (Startminute 19, alle 3 Stunden ab 0 Uhr
Berliner Zeit; Wiederholung 12 Minuten nach Lauf-Ende; Karte 20 Minuten nach dem Wetterlauf = Minute 39;
kein Wiederholungsversuch, wenn der nächste Planlauf höchstens 20 Minuten nach Lauf-Ende ansteht).
"""
import asyncio
import functools
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from apscheduler.triggers.cron import CronTrigger

import main
from tests.test_bug117 import _feed, _err429, isoliert, attrappe  # noqa: F401  (Fixtures wiederverwendet)

pytestmark = [pytest.mark.offline, pytest.mark.regression]

BERLIN = ZoneInfo("Europe/Berlin")
# Fester Wintertag (kein Zeitumstellungs-Wechsel) für die reinen Zeitplan-Prüfungen.
WINTERTAG = (2026, 11, 16)
ERWARTETE_WETTERLAEUFE = ["%02d:19" % h for h in range(0, 24, 3)]   # Handrechnung: 00:19, 03:19, ... 21:19
ERWARTETE_KARTENBAUTEN = ["%02d:39" % h for h in range(0, 24, 3)]   # Handrechnung: 00:39, 03:39, ... 21:39


# ------------------------------------------------------------------------------------------------ Hilfen (Attrappen)

class PlanerAttrappe:
    """Ersetzt den Planer: merkt sich nur, was eingetragen würde."""
    def __init__(self, running=True):
        self.running = running
        self.jobs = []        # (func, trigger, kwargs)

    def add_job(self, func, trigger=None, **kw):
        self.jobs.append((func, trigger, kw))

    def start(self):
        self.running = True


@pytest.fixture
def planer(monkeypatch, isoliert):
    p = PlanerAttrappe()
    monkeypatch.setattr(main, "scheduler", p)
    monkeypatch.setattr(main, "_weather_retry_verbraucht", False)
    return p


def _zeitplaene_einrichten(monkeypatch):
    """Der Server richtet seine Zeitpläne ein (gegen die Planer-Attrappe). Gibt die Einträge zurück."""
    p = PlanerAttrappe(running=False)
    monkeypatch.setattr(main, "scheduler", p)
    main._startup_setup_scheduler("feed")
    return p.jobs


def _ist(func, ziel):
    return func is ziel or (isinstance(func, functools.partial) and func.func is ziel)


_CRON_FELDER = {"year", "month", "day", "week", "day_of_week", "hour", "minute", "second",
                "start_date", "end_date", "timezone", "jitter"}


def _startzeiten_am_tag(eintrag, tag=WINTERTAG):
    """Alle Startzeiten (HH:MM, Berliner Zeit) eines Planer-Eintrags an einem Tag — unabhängig davon, wie der
    Eintrag geschrieben ist (Zahl, Text, fertiger Auslöser). Der Planer läuft in Berliner Zeit."""
    _, trigger, kw = eintrag
    if isinstance(trigger, CronTrigger):
        ausloeser = trigger
    else:
        assert trigger == "cron", "kein wiederkehrender Zeitplan: %r %r" % (trigger, kw)
        felder = {k: v for k, v in kw.items() if k in _CRON_FELDER}
        felder.setdefault("timezone", BERLIN)
        ausloeser = CronTrigger(**felder)
    beginn = datetime(*tag, 0, 0, tzinfo=BERLIN)
    ende = beginn + timedelta(days=1)
    zeiten, jetzt = [], beginn
    while True:
        t = ausloeser.get_next_fire_time(None, jetzt)
        if t is None or t >= ende:
            break
        zeiten.append(t.astimezone(BERLIN).strftime("%H:%M"))
        jetzt = t + timedelta(seconds=1)
    return zeiten


def _berlin_heute(h, m, s=0):
    # Heutiger Berliner Tag wie in test_bug117_nachbesserung.py: die Termine der Attrappe (_feed) liegen relativ
    # zur echten Uhr.
    heute = datetime.now(BERLIN).date()
    return datetime(heute.year, heute.month, heute.day, h, m, s, tzinfo=BERLIN)


def _feste_uhr(monkeypatch, jetzt):
    """Stellt datetime.now(...) in main auf einen festen Zeitpunkt (= Zeitpunkt des Lauf-Endes)."""
    class Uhr(datetime):
        @classmethod
        def now(cls, tz=None):
            return jetzt.astimezone(tz) if tz else jetzt.replace(tzinfo=None)
    monkeypatch.setattr(main, "datetime", Uhr)


def _lauf_mit_notbremse(attrappe, ausloeser):
    """Ein Wetterlauf, den die Notbremse beendet (der Wetterdienst lehnt jede Anfrage ab)."""
    attrappe.regel = lambda art, lat, lon: _err429()
    main._feed_cache = _feed(40)
    asyncio.run(main._weather_overlay(triggered_by=ausloeser))


def _wiederholungen(planer):
    return [j for j in planer.jobs if j[1] == "date"]


def _statustext():
    return main._job_status["weather"]["last_error"] or ""


# ------------------------------------------------------------------------------------------------ AK-1

def test_t1_planmaessiger_wetterlauf_alle_3_stunden_zur_minute_19(monkeypatch):
    """T1 · AK-1 · TASK-127
    Angenommen der Server richtet seine Zeitpläne ein, dann gibt es genau einen planmäßigen Wetterlauf, alle
    3 Stunden zur Minute 19 Berliner Zeit."""
    assert str(main.scheduler.timezone) == "Europe/Berlin", "Planer muss in Berliner Zeit laufen"
    jobs = _zeitplaene_einrichten(monkeypatch)
    wetter = [j for j in jobs if _ist(j[0], main._weather_overlay)]
    assert len(wetter) == 1, "genau ein planmäßiger Wetterlauf erwartet, gefunden: %r" % (wetter,)
    assert _startzeiten_am_tag(wetter[0]) == ERWARTETE_WETTERLAEUFE


@pytest.mark.parametrize("jetzt, erwartet", [
    ((8, 59, 0), (16, 9, 19)),
    ((9, 19, 0), (16, 12, 19)),
    ((10, 30, 0), (16, 12, 19)),
    ((21, 30, 0), (17, 0, 19)),
])
def test_t2_naechster_planlauf_ist_naechste_durch_3_teilbare_stunde_zur_minute_19(jetzt, erwartet):
    """T2 · AK-1 · TASK-127
    Angenommen es ist 08:59 (bzw. 09:19:00, 10:30, 21:30) Berliner Zeit, dann ist der nächste Planlauf 09:19
    (bzw. 12:19, 12:19, 00:19 am Folgetag). Quelle: Handrechnung „nächste durch 3 teilbare Stunde, Minute 19“."""
    j, m, t = WINTERTAG
    n = main._naechster_planlauf(datetime(j, m, t, *jetzt, tzinfo=BERLIN))
    tag, h, mi = erwartet
    assert (n.day, n.hour, n.minute) == (tag, h, mi), n


def test_t3_gegenprobe_alte_minute_7_gilt_nicht_mehr():
    """T3 · AK-1 · TASK-127
    Gegenprobe: Die Erwartung „09:07“ als nächster Planlauf für 08:59 Berliner Zeit muss fehlschlagen."""
    n = main._naechster_planlauf(datetime(*WINTERTAG, 8, 59, 0, tzinfo=BERLIN))
    assert n.strftime("%H:%M") != "09:07", "nächster Planlauf ist noch 09:07 (alte Minute 7)"


# ------------------------------------------------------------------------------------------------ AK-2

def test_t4_wetterkarte_alle_3_stunden_zur_minute_39_mit_20_minuten_abstand(monkeypatch):
    """T4 · AK-2 · TASK-127
    Angenommen der Server richtet seine Zeitpläne ein, dann baut die Wetterkarte alle 3 Stunden zur Minute 39,
    und der Abstand zum Wetterlauf beträgt 20 Minuten."""
    jobs = _zeitplaene_einrichten(monkeypatch)
    karte = [j for j in jobs if _ist(j[0], main._build_weather_map)]
    wetter = [j for j in jobs if _ist(j[0], main._weather_overlay)]
    assert len(karte) == 1 and len(wetter) == 1, (karte, wetter)
    kartenzeiten = _startzeiten_am_tag(karte[0])
    assert kartenzeiten == ERWARTETE_KARTENBAUTEN
    wetterzeiten = _startzeiten_am_tag(wetter[0])
    assert len(wetterzeiten) == len(kartenzeiten)
    for w, k in zip(wetterzeiten, kartenzeiten):
        dw = datetime.strptime(w, "%H:%M")
        dk = datetime.strptime(k, "%H:%M")
        assert dk - dw == timedelta(minutes=20), (w, k)


# ------------------------------------------------------------------------------------------------ AK-3

def test_t5_notbremse_im_planlauf_setzt_genau_eine_wiederholung_12_minuten_nach_lauf_ende(attrappe, planer, monkeypatch):
    """T5 · AK-3 · TASK-127
    Angenommen der Planlauf endet um 09:19:02 durch die Notbremse, dann ist genau ein Wiederholungsversuch für
    09:31:02 angesetzt (Auslöser Wiederholung). Quelle: Handrechnung +12 min."""
    _feste_uhr(monkeypatch, _berlin_heute(9, 19, 2))
    _lauf_mit_notbremse(attrappe, "cron")
    jobs = _wiederholungen(planer)
    assert len(jobs) == 1, planer.jobs
    func, _, kw = jobs[0]
    assert func is main._weather_overlay
    assert kw["kwargs"] == {"triggered_by": "notbremse-retry"}
    assert kw["run_date"] == _berlin_heute(9, 31, 2)


def test_t6_wiederholung_mit_notbremse_setzt_keine_weitere_wiederholung(attrappe, planer, monkeypatch):
    """T6 · AK-3 · TASK-127
    Angenommen der Wiederholungsversuch selbst endet durch die Notbremse, dann wird kein weiterer angesetzt."""
    _feste_uhr(monkeypatch, _berlin_heute(9, 19, 2))
    _lauf_mit_notbremse(attrappe, "cron")
    assert len(_wiederholungen(planer)) == 1, planer.jobs
    _feste_uhr(monkeypatch, _berlin_heute(9, 31, 2))
    _lauf_mit_notbremse(attrappe, "notbremse-retry")
    assert len(_wiederholungen(planer)) == 1, "nach einer Wiederholung darf keine weitere angesetzt werden"


# ------------------------------------------------------------------------------------------------ AK-4 (Grenzwert)

def test_t7_lauf_ende_genau_20_minuten_vor_planlauf_keine_wiederholung(attrappe, planer, monkeypatch):
    """T7 · AK-4 · TASK-127
    Angenommen ein Lauf endet um 11:59:00 durch die Notbremse, dann gibt es keinen Wiederholungsversuch (12:19 ist
    genau 20 min entfernt) und die Statusmeldung nennt „ca. 12:19 Uhr“."""
    _feste_uhr(monkeypatch, _berlin_heute(11, 59, 0))
    _lauf_mit_notbremse(attrappe, "cron")
    assert _wiederholungen(planer) == [], planer.jobs
    text = _statustext()
    assert re.search(r"Nächster Versuch ca\. 12:19 Uhr(?![^\n]*Wiederholungsversuch)", text), text


def test_t8_lauf_ende_20_minuten_1_sekunde_vor_planlauf_eine_wiederholung(attrappe, planer, monkeypatch):
    """T8 · AK-4 · TASK-127
    Angenommen ein Lauf endet um 11:58:59 durch die Notbremse, dann gibt es genau einen Wiederholungsversuch."""
    _feste_uhr(monkeypatch, _berlin_heute(11, 58, 59))
    _lauf_mit_notbremse(attrappe, "cron")
    jobs = _wiederholungen(planer)
    assert len(jobs) == 1, planer.jobs
    assert jobs[0][2]["kwargs"] == {"triggered_by": "notbremse-retry"}


def test_t9_lauf_ende_1150_eine_wiederholung(attrappe, planer, monkeypatch):
    """T9 · AK-4 · TASK-127
    Angenommen ein Lauf endet um 11:50 durch die Notbremse (29 min bis 12:19), dann gibt es einen
    Wiederholungsversuch (mit der alten Minute :07 wäre es keiner gewesen)."""
    _feste_uhr(monkeypatch, _berlin_heute(11, 50, 0))
    _lauf_mit_notbremse(attrappe, "cron")
    jobs = _wiederholungen(planer)
    assert len(jobs) == 1, planer.jobs
    assert jobs[0][2]["kwargs"] == {"triggered_by": "notbremse-retry"}


# ------------------------------------------------------------------------------------------------ AK-5

def test_t10_statusmeldung_nach_wiederholung_nennt_naechsten_planlauf_1219(attrappe, planer, monkeypatch):
    """T10 · AK-5 · TASK-127
    Angenommen ein Wiederholungsversuch endet um 10:30 durch die Notbremse, dann nennt die Statusmeldung
    „Nächster Versuch ca. 12:19 Uhr“ ohne „Wiederholungsversuch“."""
    _feste_uhr(monkeypatch, _berlin_heute(10, 30, 0))
    _lauf_mit_notbremse(attrappe, "notbremse-retry")
    text = _statustext()
    assert re.search(r"Nächster Versuch ca\. 12:19 Uhr\b", text), text
    assert "Wiederholungsversuch" not in text, text


def test_t11_statusmeldung_nach_planlauf_nennt_wiederholung_1042(attrappe, planer, monkeypatch):
    """T11 · AK-5 · TASK-127
    Angenommen ein Planlauf endet um 10:30 durch die Notbremse, dann nennt die Statusmeldung
    „ca. 10:42 Uhr (Wiederholungsversuch)“. Quelle: Handrechnung 10:30 + 12 min."""
    _feste_uhr(monkeypatch, _berlin_heute(10, 30, 0))
    _lauf_mit_notbremse(attrappe, "cron")
    text = _statustext()
    assert re.search(r"Nächster Versuch ca\. 10:42 Uhr \([^)\n]*Wiederholungsversuch\)", text), text


# ------------------------------------------------------------------------------------------------ AK-6

def test_t12_uebrige_zeitplaene_und_regeln_unveraendert(monkeypatch):
    """T12 · AK-6 · TASK-127
    Angenommen der Server richtet seine Zeitpläne ein, dann laufen QA 01:00, Vorberechnung 05:30, Entdecken 05:45
    unverändert; Wiederholungsabstand 12 min, 20-Minuten-Schwelle und Notbremse-Schwelle 6 sind unverändert.
    Quelle: bestehende Zeitpläne laut Spec (Nicht-Ziele) und BUG-117."""
    jobs = _zeitplaene_einrichten(monkeypatch)
    for ziel, erwartet in ((main._run_qa_pass, ["01:00"]),
                           (main._run_precompute, ["05:30"]),
                           (main._refresh_discover, ["05:45"])):
        treffer = [j for j in jobs if _ist(j[0], ziel)]
        assert len(treffer) == 1, (ziel.__name__, treffer)
        assert _startzeiten_am_tag(treffer[0]) == erwartet, ziel.__name__
    assert main.WEATHER_NOTBREMSE_RETRY_DELAY_S == 720
    assert main.WEATHER_NOTBREMSE_RETRY_SKIP_IF_NEXT_RUN_WITHIN_S == 1200
    assert main.WEATHER_ABORT_AFTER_CONSECUTIVE_FAILURES == 6
