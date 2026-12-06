"""
TASK-127, Nachtrag Phase 3 (Test-Agent, zweiter Versuch, 2026-11-15): schließt die vom Prüf-Agenten (Modus T) gemeldeten
Lücken. Bestehende Dateien (test_task127.py, test_task127_messwerkzeug.py) bleiben unverändert.

  T17b  AK-11  Messwerkzeug: eine Zeile mit Anzahl UND ganzzahligem Prozentwert, z. B. „Planläufe 3, davon mit
                Notbremse 1 (33 %)“ (Form von Stephan festgelegt, 2026-11-15 21:42; die Anzahl ist die verbindliche
                Größe). Dazu: 0 von N, Rundungsstelle, Start-Lauf zählt nicht, kein Planlauf (keine Division durch null).
  T18b  AK-11  Neustart-Hilfe: die Wetterkarten-Zeile nennt :39 (nicht mehr :27) und warnt bezogen auf :39.
  T12b  AK-6   Nächtlicher Timer (00:01 UTC + bis zu 5 min Zufall) und 30 s Kartenverzögerung nach Serverstart
                unverändert (Schutztests, heute grün; Ist-Werte selbst gelesen: deploy/fotoalert-precompute.timer
                Z. 7 und 9, backend/main.py Z. 3220).
  T19b  AK-12  Ausgaben des Messwerkzeugs (T17-Lauf und T18-Neustart-Hilfe) und das an den Server gesendete Skript
                enthalten keine Zugangsdaten (Übungswelt-Werte). Dazu T19c: die Lecksuche erkennt tatsächlich Lecks.

Isolation: kein Netz, kein SSH (Attrappe), Übungs-Server-Ausgabe mit erfundenen Orten, Wegwerf-Ausgabeordner, keine
echten Cache-Dateien. Erwartete Werte aus Handrechnung bzw. Stephans Festlegung.
"""
import asyncio
import os
import re
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import main
from tests.test_task127_messwerkzeug import WERKZEUG, _werkzeug_laden, _z

pytestmark = [pytest.mark.offline, pytest.mark.regression, pytest.mark.requires_full_checkout]

BERLIN = ZoneInfo("Europe/Berlin")
TIMER = Path(__file__).resolve().parents[2] / "deploy" / "fotoalert-precompute.timer"


# ------------------------------------------------------------------------------------------------ Hilfen

def _server_ausgabe(journal_zeilen):
    return "\n".join(["== server_zeit_utc", "2026-11-20 12:00:00", "== dienst",
                      "ActiveEnterTimestamp=Mon 2026-11-16 10:00:00 UTC", "== job_runs_weather", "== tagesstand", "{}",
                      "== journal_gefiltert"] + list(journal_zeilen) +
                     ["== journal_zaehlung", "fehler_503_einzelabrufe=0", "fehler_429_einzelabrufe=0", "== ende", ""])


def _start(ts, ausloeser):
    return _z(ts, "INFO Wetter-Overlay-Lauf gestartet (Auslöser: %s)" % ausloeser)


def _notbremse(ts):
    return _z(ts, "WARNING BUG-117: Notbremse: 6 Abrufe in Folge fehlgeschlagen (Dienst nicht verfügbar (503)); "
                  "der Wetterlauf wird vorzeitig beendet.")


def _werkzeug_lauf(tmp_path, journal_zeilen, extra_env=None):
    """Führt `live_messung.py bug117` mit einer SSH-Attrappe aus. Gibt (Prozess, Ausgabeordner, gesendetes Skript) zurück."""
    uebung = tmp_path / "uebung_server.txt"
    uebung.write_text(_server_ausgabe(journal_zeilen), encoding="utf-8")
    gesendet = tmp_path / "gesendet.sh"
    ssh = tmp_path / "ssh_attrappe.sh"
    ssh.write_text('#!/bin/sh\ncat > "%s"\ncat "%s"\n' % (gesendet, uebung), encoding="utf-8")
    ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
    ausgabe = tmp_path / "ausgabe"
    env = dict(os.environ)
    env.update({"FA_SSH_BIN": str(ssh), "FA_SSH_ZIEL": "attrappe", "FA_OUT": str(ausgabe),
                "FA_LIVE_MESSUNG_SERVERCHECK_AUS": "1", "FA_SEIT": "2026-11-17 00:00:00",
                "FA_BASE_URL": "http://attrappe.invalid"})
    env.update(extra_env or {})
    p = subprocess.run([sys.executable, str(WERKZEUG), "bug117"], capture_output=True, text=True, env=env, timeout=60)
    skript = gesendet.read_text(encoding="utf-8") if gesendet.exists() else ""
    return p, ausgabe, skript


def _zeile_planlaeufe(anzahl, davon, prozent=None):
    """Muster der EINEN Zeile „Planläufe N, davon mit Notbremse M (P %)“; ohne `prozent` nur Anzahl. Die Zahlen sind an
    ihre Wörter und dieselbe Zeile gebunden (Wortgrenzen, kein Zeilenumbruch dazwischen)."""
    m = r"Planl(?:ä|ae)ufe\D{0,20}?\b%d\b[^\n\d]{0,20}davon mit Notbremse\D{0,20}?\b%d\b(?!\d)" % (anzahl, davon)
    if prozent is not None:
        m += r"[^\n\d]{0,6}\b%d\s*%%" % prozent
    return re.compile(m, re.IGNORECASE)


# ------------------------------------------------------------------------------------------------ T17b (AK-11)

def test_t17b_anteil_in_derselben_zeile_33_prozent(tmp_path):
    """T17b-1 · AK-11 · TASK-127
    Angenommen eine gespeicherte Server-Ausgabe mit 3 Planläufen, davon 1 mit Notbremse (plus 1 Wiederholung mit
    Notbremse), dann meldet das Messwerkzeug in einer Zeile „Planläufe 3, davon mit Notbremse 1 (33 %)“.
    Quelle: Stephans Festlegung 2026-11-15 21:42; Handrechnung 1/3 = 33,3 %."""
    z = [_start("2026-11-17T02:19:00", "cron"),
         _start("2026-11-17T05:19:00", "cron"), _notbremse("2026-11-17T05:19:02"),
         _start("2026-11-17T05:31:02", "notbremse-retry"), _notbremse("2026-11-17T05:31:04"),
         _start("2026-11-17T08:19:00", "cron")]
    p, _, _ = _werkzeug_lauf(tmp_path, z)
    assert p.returncode == 0, p.stdout + p.stderr
    assert _zeile_planlaeufe(3, 1, 33).search(p.stdout), p.stdout


def test_t17b_rundung_zwei_von_drei_67_prozent_start_lauf_zaehlt_nicht(tmp_path):
    """T17b-2 · AK-11 · TASK-127
    Angenommen 3 Planläufe, davon 2 mit Notbremse, außerdem ein Start-Lauf nach Neustart mit Notbremse und eine
    Wiederholung mit Notbremse, dann meldet das Messwerkzeug „Planläufe 3, davon mit Notbremse 2 (67 %)“ — der
    Start-Lauf und die Wiederholung zählen nicht als Planlauf. Quelle: Handrechnung 2/3 = 66,67 % → gerundet 67
    (Annahme: kaufmännisch gerundet, nicht abgeschnitten; Stephans Beispiel 1/3 → 33 % lässt beides zu);
    Messplan M2 „zählt nur Auslöser cron“."""
    z = [_start("2026-11-17T02:19:00", "cron"), _notbremse("2026-11-17T02:19:02"),
         _start("2026-11-17T02:31:02", "notbremse-retry"),
         _start("2026-11-17T05:19:00", "cron"), _notbremse("2026-11-17T05:19:02"),
         _start("2026-11-17T05:31:02", "notbremse-retry"), _notbremse("2026-11-17T05:31:04"),
         _start("2026-11-17T08:19:00", "cron"),
         _start("2026-11-17T09:00:00", "startup"), _notbremse("2026-11-17T09:00:02")]
    p, _, _ = _werkzeug_lauf(tmp_path, z)
    assert p.returncode == 0, p.stdout + p.stderr
    assert _zeile_planlaeufe(3, 2, 67).search(p.stdout), p.stdout


def test_t17b_null_von_vier_0_prozent(tmp_path):
    """T17b-3 · AK-11 · TASK-127
    Angenommen 4 Planläufe ohne Notbremse, dann meldet das Messwerkzeug „Planläufe 4, davon mit Notbremse 0 (0 %)“.
    Quelle: Handrechnung 0/4 = 0 %."""
    z = [_start("2026-11-17T%02d:19:00" % h, "cron") for h in (2, 5, 8, 11)]
    p, _, _ = _werkzeug_lauf(tmp_path, z)
    assert p.returncode == 0, p.stdout + p.stderr
    assert _zeile_planlaeufe(4, 0, 0).search(p.stdout), p.stdout


def test_t17b_ohne_planlaeufe_keine_division_durch_null(tmp_path):
    """T17b-4 · AK-11 · TASK-127
    Angenommen eine gespeicherte Server-Ausgabe ohne einen einzigen Planlauf, dann bricht das Messwerkzeug nicht ab
    (keine Division durch null), meldet „Planläufe 0, davon mit Notbremse 0“ und nennt keinen Prozentwert für
    diese Zeile. Quelle: Handrechnung (0 von 0 ist kein Anteil)."""
    p, _, _ = _werkzeug_lauf(tmp_path, [])
    assert p.returncode == 0, p.stdout + p.stderr
    assert "Traceback" not in p.stderr + p.stdout and "ZeroDivision" not in p.stderr + p.stdout, p.stdout + p.stderr
    assert not re.search(r"\b(nan|inf)\b", p.stdout, re.IGNORECASE), p.stdout
    zeilen = [z for z in p.stdout.splitlines() if re.search(r"Planl(ä|ae)ufe", z, re.IGNORECASE)]
    assert any(_zeile_planlaeufe(0, 0).search(z) for z in zeilen), p.stdout
    treffer = [z for z in zeilen if _zeile_planlaeufe(0, 0).search(z)][0]
    assert not re.search(r"\d\s*%", treffer), "bei 0 Planläufen darf kein Prozentwert stehen: %r" % treffer


# ------------------------------------------------------------------------------------------------ T18b (AK-11)

def _plan(monkeypatch, h, m):
    lm = _werkzeug_laden(monkeypatch)
    zeilen, warnungen = lm.wdh_plan_pruefen(datetime(2026, 11, 16, h, m, 0, tzinfo=BERLIN), [], False)
    return list(zeilen), list(warnungen)


def test_t18b_wetterkarten_zeile_nennt_0939(monkeypatch):
    """T18b-1 · AK-11 · TASK-127
    Angenommen es ist 09:00 Berliner Zeit, dann nennt die Neustart-Hilfe als nächste Wetterkarte 09:39 (in 39 min),
    nicht 09:27 und nicht „Minute 27“. Quelle: Handrechnung (Karte = Planlauf-Minute 19 + 20 = 39)."""
    zeilen, warnungen = _plan(monkeypatch, 9, 0)
    alles = "\n".join(zeilen + warnungen)
    karte = [z for z in zeilen if "Wetterkarte" in z and "naechster Lauf" in z]
    assert len(karte) == 1, alles
    assert re.search(r"\b09:39\b", karte[0]) and re.search(r"\bin 39 min\b", karte[0]), alles
    assert not re.search(r"(\b09:27\b|\b27 min\b|Minute 27)", alles), alles


def test_t18b_warnung_wetterkarte_um_0930_bezogen_auf_0939(monkeypatch):
    """T18b-2 · AK-11 · TASK-127
    Angenommen es ist 09:30 Berliner Zeit, dann warnt die Neustart-Hilfe vor der Wetterkarte in 9 Minuten (09:39).
    Quelle: Handrechnung 39 − 30 = 9 min, unter der Warnschwelle von 25 min. (Mit der alten Minute 27 gäbe es um 09:30
    keine Warnung zur Wetterkarte, der nächste Bau wäre erst 12:27.)"""
    zeilen, warnungen = _plan(monkeypatch, 9, 30)
    alles = "\n".join(zeilen + warnungen)
    karte = [w for w in warnungen if "Wetterkarte" in w]
    assert len(karte) == 1, alles
    assert re.search(r"\bin 9 min\b", karte[0]), alles


# ------------------------------------------------------------------------------------------------ T12b (AK-6)

def _timer_werte():
    werte = {}
    for zeile in TIMER.read_text(encoding="utf-8").splitlines():
        zeile = zeile.strip()
        if not zeile or zeile.startswith("#") or zeile.startswith("["):
            continue
        k, _, v = zeile.partition("=")
        werte[k.strip()] = v.strip()
    return werte


def test_t12b_naechtlicher_timer_0001_utc_mit_hoechstens_5_minuten_zufall():
    """T12b-1 · AK-6 · TASK-127
    Angenommen der nächtliche Vorberechnungs-Timer, dann läuft er täglich um 00:01 Uhr (UTC) mit bis zu 5 Minuten
    (300 s) Zufallsverzögerung, unverändert. Quelle (selbst gelesen 15.11.2026): deploy/fotoalert-precompute.timer
    Z. 7 `OnCalendar=*-*-* 00:01:00` und Z. 9 `RandomizedDelaySec=300`."""
    w = _timer_werte()
    assert w.get("OnCalendar") == "*-*-* 00:01:00", w
    assert w.get("RandomizedDelaySec") == "300", w


def test_t12b_kartenverzoegerung_nach_serverstart_exakt_30_sekunden(monkeypatch):
    """T12b-2 · AK-6 · TASK-127
    Angenommen der Server startet, dann wartet der Kartenbau genau 30 Sekunden, bevor er beginnt, und baut erst
    danach. Quelle (selbst gelesen 15.11.2026): backend/main.py Z. 3220 `_STARTUP_WEATHER_MAP_DELAY_S = 30.0`,
    Z. 3243 `await asyncio.sleep(_STARTUP_WEATHER_MAP_DELAY_S)`."""
    assert main._STARTUP_WEATHER_MAP_DELAY_S == 30.0
    ablauf = []

    async def sleep_attrappe(sekunden):
        ablauf.append(("warten", sekunden))

    async def bauen_attrappe():
        ablauf.append(("bauen", None))

    monkeypatch.setattr(main.asyncio, "sleep", sleep_attrappe)
    monkeypatch.setattr(main, "_build_weather_map", bauen_attrappe)
    asyncio.run(main._delayed_build_weather_map())
    assert ablauf == [("warten", 30.0), ("bauen", None)], ablauf


# ------------------------------------------------------------------------------------------------ T19b / T19c (AK-12)

# Übungswelt: erfundene Werte, keine echten Zugangsdaten.
GEHEIMNISSE = {
    "FA_SSH_ZIEL": "uebungsnutzer-geheim@uebungshost-geheim.invalid",
    "FOTOALERT_HOST_PASSWORD": "Pw-Uebung-Host-4711",
    "FOTOALERT_USER_PASSWORD": "Pw-Uebung-User-4712",
    "FOTOALERT_AUTH_SECRET": "Sec-Uebung-5a1c9e77",
    "FA_UEBUNG_TOKEN": "host." + "ab12" * 16,
}
LECK_MUSTER = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bfa_session=\S"),
    re.compile(r"\b(?:host|user)\.[0-9a-f]{64}\b"),
    re.compile(r"\bBearer\s+\S{8,}", re.IGNORECASE),
    re.compile(r"(?:passwor[dt]|passwd|secret|api[_-]?key)\s*[=:]\s*\S{4,}", re.IGNORECASE),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
]


def _lecks(text):
    """Funde: Übungs-Geheimnisse im Klartext oder Schlüsselmuster."""
    funde = [name for name, wert in GEHEIMNISSE.items() if wert in text]
    funde += ["muster:" + m.pattern[:30] for m in LECK_MUSTER if m.search(text)]
    return funde


def test_t19b_ausgaben_des_messwerkzeugs_enthalten_keine_zugangsdaten(tmp_path):
    """T19b-1 · AK-12 · TASK-127
    Angenommen das Messwerkzeug läuft mit Zugangsdaten in der Umgebung (Übungswerte: Passwörter, Token, vollständige
    SSH-Zielangabe), dann enthalten seine Bildschirmausgabe, alle von ihm geschriebenen Messdateien und das an den
    Server gesendete Skript keinen dieser Werte und kein Schlüssel-/Token-Muster."""
    z = [_start("2026-11-17T02:19:00", "cron"), _start("2026-11-17T05:19:00", "cron"), _notbremse("2026-11-17T05:19:02")]
    p, ausgabe, skript = _werkzeug_lauf(tmp_path, z, extra_env=GEHEIMNISSE)
    assert p.returncode == 0, p.stdout + p.stderr
    dateien = [f for f in ausgabe.rglob("*") if f.is_file()]
    assert dateien, "das Werkzeug hat keine Messdatei geschrieben (Prüfung wäre leer)"
    texte = {"bildschirm": p.stdout, "fehlerausgabe": p.stderr, "gesendetes_skript": skript}
    texte.update({str(f.relative_to(ausgabe)): f.read_text(encoding="utf-8", errors="replace") for f in dateien})
    assert skript.strip(), "das Werkzeug hat kein Skript an den Server gesendet (Prüfung wäre leer)"
    gefunden = {ort: _lecks(t) for ort, t in texte.items() if _lecks(t)}
    assert not gefunden, "Zugangsdaten in Ausgaben gefunden: %r" % gefunden


def test_t19b_neustart_hilfe_ausgabe_enthaelt_keine_zugangsdaten(monkeypatch):
    """T19b-2 · AK-12 · TASK-127
    Angenommen die Neustart-Hilfe läuft mit denselben Übungs-Zugangsdaten in der Umgebung, dann enthält ihre Ausgabe
    (Plan-Zeilen und Warnungen) keinen dieser Werte und kein Schlüssel-/Token-Muster."""
    for k, v in GEHEIMNISSE.items():
        monkeypatch.setenv(k, v)
    zeilen, warnungen = _plan(monkeypatch, 9, 0)
    text = "\n".join(zeilen + warnungen)
    assert text.strip()
    assert _lecks(text) == [], _lecks(text)


@pytest.mark.parametrize("leck", [
    "SSH-Ziel: " + GEHEIMNISSE["FA_SSH_ZIEL"],
    "Anmeldung mit " + GEHEIMNISSE["FOTOALERT_HOST_PASSWORD"],
    "Token " + GEHEIMNISSE["FA_UEBUNG_TOKEN"],
    "-----BEGIN OPENSSH PRIVATE KEY-----",
    "Cookie: fa_session=abcdef",
    "Authorization: Bearer abcdefgh12345678",
    "password=hunter22",
    "FOTOALERT_AUTH_SECRET: abcd1234",
])
def test_t19c_lecksuche_erkennt_lecks_und_laesst_saubere_ausgabe_durch(leck):
    """T19c · AK-12 · TASK-127
    Wirksamkeit der Prüfung aus T19b: ein Text mit Zugangsdaten wird erkannt, eine saubere Messausgabe nicht."""
    assert _lecks("Planläufe 3, davon mit Notbremse 1 (33 %)\nJetzt: 2026-11-16 09:00:00 CET Berlin") == []
    assert _lecks("Messung läuft\n" + leck + "\nende") != [], leck
