"""
TASK-127 · AK-11: Das Messwerkzeug tools/live_messung.py weist für einen Zeitraum die Planläufe gesamt und davon die
mit Notbremse aus, und seine Neustart-Hilfe warnt bezogen auf die neue Startminute :19 (statt :07).
Testfälle T17 und T18 aus der Spec TASK-127 (BACKLOG.md), 1:1 übernommen. Gilt, weil Frage 3 = Ja
(Stephan 2026-11-15 19:31).

Test-Agent (Orchestrator Phase 3), geschrieben VOR der Umsetzung, 2026-11-15.

Isolation: kein SSH, kein Netz. T17 ersetzt das SSH-Programm des Werkzeugs durch eine Attrappe, die eine feste,
hier im Test stehende Übungs-Server-Ausgabe zurückgibt (erfundene Orte, keine echten Serverdaten); die Ausgabe des
Werkzeugs geht in einen Wegwerf-Ordner. T18 ruft die Neustart-Hilfe mit einer festen Uhrzeit auf.
"""
import importlib.util
import os
import re
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

pytestmark = [pytest.mark.offline, pytest.mark.regression, pytest.mark.requires_full_checkout]

WERKZEUG = Path(__file__).resolve().parents[2] / "tools" / "live_messung.py"
BERLIN = ZoneInfo("Europe/Berlin")


# Übungsdatei (Format wie die gespeicherte Server-Ausgabe des Modus bug117: Abschnitte "== ...", Journal-Zeilen
# "short-iso"). Inhalt: 3 Planläufe (Auslöser cron), der zweite endet durch die Notbremse; danach 1 Wiederholung
# (Auslöser notbremse-retry), die ebenfalls durch die Notbremse endet. Erwartung (Handzählung): Planläufe 3, davon mit
# Notbremse 1 — die Notbremse der Wiederholung zählt NICHT als Planlauf-Notbremse.
def _z(ts, text):
    return "%s+00:00 testserver fotoalert[1]: %s,000 %s" % (ts, ts.replace("T", " "), text)


UEBUNG_SERVER_AUSGABE = "\n".join([
    "== server_zeit_utc",
    "2026-11-20 12:00:00",
    "== dienst",
    "ActiveEnterTimestamp=Mon 2026-11-16 10:00:00 UTC",
    "== job_runs_weather",
    "== tagesstand",
    "{}",
    "== journal_gefiltert",
    _z("2026-11-17T02:19:00", "INFO Wetter-Overlay-Lauf gestartet (Auslöser: cron)"),
    _z("2026-11-17T02:20:01", "INFO Wetterlauf Ortswetter (Auslöser: cron): 300 Anfragen, davon 0 abgelehnt (429), Anteil 0,0 %"),
    _z("2026-11-17T05:19:00", "INFO Wetter-Overlay-Lauf gestartet (Auslöser: cron)"),
    _z("2026-11-17T05:19:02", "WARNING BUG-117: Notbremse: 6 Abrufe in Folge fehlgeschlagen (Dienst nicht verfügbar (503)); der Wetterlauf wird vorzeitig beendet."),
    _z("2026-11-17T05:19:02", "WARNING   weather für Übungsort A fehlgeschlagen: Wetterlauf vorzeitig beendet (Notbremse)"),
    _z("2026-11-17T05:19:02", "INFO BUG-117: Notbremse - Wiederholungsversuch des Wetterlaufs für 06:31:02 angesetzt."),
    _z("2026-11-17T05:19:02", "INFO Wetterlauf Ortswetter (Auslöser: cron): 6 Anfragen, davon 0 abgelehnt (429), Anteil 0,0 %"),
    _z("2026-11-17T05:31:02", "INFO Wetter-Overlay-Lauf gestartet (Auslöser: notbremse-retry)"),
    _z("2026-11-17T05:31:04", "WARNING BUG-117: Notbremse: 6 Abrufe in Folge fehlgeschlagen (Dienst nicht verfügbar (503)); der Wetterlauf wird vorzeitig beendet."),
    _z("2026-11-17T05:31:04", "WARNING   weather für Übungsort B fehlgeschlagen: Wetterlauf vorzeitig beendet (Notbremse)"),
    _z("2026-11-17T05:31:04", "INFO Wetterlauf Ortswetter (Auslöser: notbremse-retry): 6 Anfragen, davon 0 abgelehnt (429), Anteil 0,0 %"),
    _z("2026-11-17T08:19:00", "INFO Wetter-Overlay-Lauf gestartet (Auslöser: cron)"),
    _z("2026-11-17T08:20:03", "INFO Wetterlauf Ortswetter (Auslöser: cron): 280 Anfragen, davon 0 abgelehnt (429), Anteil 0,0 %"),
    "== journal_zaehlung",
    "fehler_503_einzelabrufe=12",
    "fehler_429_einzelabrufe=0",
    "== ende",
    "",
])


def test_t17_messwerkzeug_zaehlt_planlaeufe_und_davon_mit_notbremse(tmp_path):
    """T17 · AK-11 · TASK-127
    Angenommen eine gespeicherte Server-Ausgabe mit 3 Planläufen, davon 1 mit Notbremse, und 1 Wiederholung mit
    Notbremse, dann meldet das Messwerkzeug „Planläufe 3, davon mit Notbremse 1“ (die Notbremse der Wiederholung
    zählt nicht als Planlauf-Notbremse). Quelle: Handzählung der Übungsdatei."""
    uebung = tmp_path / "uebung_server.txt"
    uebung.write_text(UEBUNG_SERVER_AUSGABE, encoding="utf-8")
    ssh_attrappe = tmp_path / "ssh_attrappe.sh"
    ssh_attrappe.write_text('#!/bin/sh\ncat > /dev/null\ncat "%s"\n' % uebung, encoding="utf-8")
    ssh_attrappe.chmod(ssh_attrappe.stat().st_mode | stat.S_IXUSR)
    ausgabe = tmp_path / "ausgabe"
    env = dict(os.environ)
    env.update({
        "FA_SSH_BIN": str(ssh_attrappe),
        "FA_SSH_ZIEL": "attrappe",
        "FA_OUT": str(ausgabe),
        "FA_LIVE_MESSUNG_SERVERCHECK_AUS": "1",
        "FA_SEIT": "2026-11-17 00:00:00",
        "FA_BASE_URL": "http://attrappe.invalid",
    })
    p = subprocess.run([sys.executable, str(WERKZEUG), "bug117"], capture_output=True, text=True,
                       env=env, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    text = p.stdout
    # Verankert: die Zahl 3 gehört zu „Planläufe“, die Zahl 1 zu „davon mit Notbremse“, beides in derselben Zeile.
    muster = re.compile(r"Planl(?:ä|ae)ufe\D{0,20}?\b3\b[^\n\d]{0,20}davon mit Notbremse\D{0,20}?\b1\b(?!\d)",
                        re.IGNORECASE)
    assert muster.search(text), text


def _werkzeug_laden(monkeypatch):
    monkeypatch.delenv("FA_WDH_WARN_MIN", raising=False)
    monkeypatch.delenv("FA_WDH_EMPF_MIN", raising=False)
    spec = importlib.util.spec_from_file_location("live_messung_task127", str(WERKZEUG))
    modul = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modul)
    return modul


def test_t18_neustart_hilfe_warnt_vor_planlauf_0919(monkeypatch):
    """T18 · AK-11 · TASK-127
    Angenommen es ist 09:00 Berliner Zeit, dann warnt die Neustart-Hilfe vor dem Planlauf 09:19 (nicht 09:07).
    Quelle: Handrechnung (nächster Planlauf 09:19 = 19 min, unter der Warnschwelle von 25 min)."""
    lm = _werkzeug_laden(monkeypatch)
    jetzt = datetime(2026, 11, 16, 9, 0, 0, tzinfo=BERLIN)
    zeilen, warnungen = lm.wdh_plan_pruefen(jetzt, [], False)
    alles = "\n".join(list(zeilen) + list(warnungen))
    plan_zeilen = [z for z in zeilen if re.search(r"Planlauf", z) and "naechster Lauf" in z]
    assert len(plan_zeilen) == 1, alles
    assert re.search(r"\b09:19\b", plan_zeilen[0]) and not re.search(r"\b09:07\b", plan_zeilen[0]), alles
    plan_warnungen = [w for w in warnungen if re.search(r"Planlauf", w)]
    assert len(plan_warnungen) == 1, alles
    assert re.search(r"(\b09:19\b|\bin 19 min\b)", plan_warnungen[0]), alles
    assert not re.search(r"(\b09:07\b|\bin 7 min\b|Minute 7\b)", alles), alles
