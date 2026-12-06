"""
TASK-127, Nachtrag 2 Phase 3 (Test-Agent, dritter Versuch, 2026-11-15): sichert die Texte der Neustart-Hilfe in
tools/live_messung.py (AK-11) ab, die kein anderer Test erfasst:

  T18c-1  Der Hinweis „Empfohlenes Fenster für den Neustart“, den `wdh_vorher` im Bericht ausgibt, nennt die neue
          Lage (Wetterkarte :39, spätestens vor H+3:19) und nicht mehr :07/:27.
  T18c-2  Der Kopfkommentar des Werkzeugs (Absatz „Neustartzeitpunkt-Regel“ samt Fundstellen) nennt Minute 19 und 39
          und nicht mehr Minute 7/27.

Isolation: kein Netz (Verbindung zu einer geschlossenen lokalen Tür wird sofort abgelehnt), SSH durch eine Attrappe
ersetzt, die nichts zurückgibt; Ausgabe in einen Wegwerf-Ordner. Das Werkzeug wird nicht verändert.
Quelle der Erwartung: Stephans Entscheidung 2026-11-15 (Block :19 / :31 / :39), AK-11.
"""
import os
import re
import stat
import subprocess
import sys

import pytest

from tests.test_task127_messwerkzeug import WERKZEUG, _werkzeug_laden

pytestmark = [pytest.mark.offline, pytest.mark.regression, pytest.mark.requires_full_checkout]

ALT_7 = re.compile(r"(?:Minute |:)0?7\b")
ALT_27 = re.compile(r"(?:Minute |:)27\b")

# ---- Muster für den Hinweis „Empfohlenes Fenster“ (verbindlich: AK-13 „Wortlaut des Hinweises“, Stephan 22:59) ----
# Geprüft wird der NORMALISIERTE Text: Kleinschreibung, ä/ö/ü/ß = ae/oe/ue/ss, jede Folge von Leerzeichen und
# Zeilenumbrüchen = ein Leerzeichen. Die Zahl muss an ihr Wort gebunden sein (nie „irgendwo im Satz“).
KARTE_ANY_MUSTER = r"wetterkarte(?:\s+(?:startet\s+um|um|minute))?\s*h?:(\d+)"       # jede Minute hinter „Wetterkarte“
KARTE_39 = re.compile(r"wetterkarte(?:\s+(?:startet\s+um|um|minute))?\s*h?:39\b")    # „Wetterkarte [um|startet um|Minute] :39 / H:39“
KARTE_ANY = re.compile(KARTE_ANY_MUSTER)
VOR_PLANLAUF_19 = re.compile(r"\bvor(?:\s+dem\s+planlauf)?\s+h\+3:19\b")           # „[35 min] vor [dem Planlauf] H+3:19“
PLANLAUF_ANY = re.compile(r"\bh\+3:(\d+)")                                          # jeder Planlauf H+3:xx
DAUER_17_23 = r"\b17\s*(?:\u2013|-|bis)\s*23\s*(?:minuten|min)\b"                   # „17 bis 23 Minuten“ / „17–23 min“
# ---- Muster für den Kopfkommentar (T18c-2; AK-13/AK-11 Erlaubte Formen) ----
KOPF_PLANLAUF_ANY = re.compile(r"(?:Planlauf|Wetter-Cron)\s+(?:Minute\s+|:)(\d+)")
KOPF_KARTE_ANY = re.compile(r"Wetterkarte\s+(?:Minute\s+|H?:)(\d+)")


def normalisiert(text):
    """Vereinheitlichung laut AK-13: klein, ä/ö/ü/ß = ae/oe/ue/ss, Leerraum (auch Zeilenumbruch) = ein Leerzeichen."""
    t = text.lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        t = t.replace(a, b)
    return re.sub(r"\s+", " ", t).strip()


def hinweis_text(bericht):
    """Der Hinweis „Empfohlenes Fenster für den Neustart“ aus dem Bericht (auch über Zeilenumbrüche hinweg, bis zum
    nächsten Abschnitt „== …“), normalisiert."""
    treffer = [m.start() for m in re.finditer(r"empfohlenes\s+fenster", bericht, re.IGNORECASE)]
    assert len(treffer) == 1, bericht
    start = treffer[0]
    ende = bericht.find("\n== ", start)
    return normalisiert(bericht[start:(ende if ende != -1 else len(bericht))])


def _wdh_vorher_bericht(tmp_path):
    """Führt `live_messung.py wdh_vorher` ohne Netz und ohne SSH aus und gibt den gespeicherten Bericht zurück."""
    ssh = tmp_path / "ssh_attrappe.sh"
    ssh.write_text("#!/bin/sh\ncat > /dev/null\n", encoding="utf-8")
    ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
    ausgabe = tmp_path / "ausgabe"
    env = dict(os.environ)
    env.update({"FA_SSH_BIN": str(ssh), "FA_SSH_ZIEL": "attrappe", "FA_OUT": str(ausgabe),
                "FA_LIVE_MESSUNG_SERVERCHECK_AUS": "1", "FA_BASE_URL": "http://127.0.0.1:9"})
    p = subprocess.run([sys.executable, str(WERKZEUG), "wdh_vorher"], capture_output=True, text=True, env=env,
                       timeout=120)
    berichte = sorted(ausgabe.glob("wdh_zusammenfassung_vorher_*.txt"))
    assert len(berichte) == 1, "kein Bericht geschrieben: " + p.stdout + p.stderr
    assert "Traceback" not in p.stderr, p.stderr
    return berichte[0].read_text(encoding="utf-8")


def test_t18c_hinweis_empfohlenes_fenster_nennt_neue_minuten(tmp_path):
    """T18c-1 · AK-11 · TASK-127
    Angenommen die Neustart-Hilfe gibt ihren Bericht aus, dann nennt der Hinweis „Empfohlenes Fenster für den Neustart“
    die Wetterkarte zur Minute 39 („Wetterkarte [um|startet um|Minute] :39“ bzw. „H:39“) und den nächsten Planlauf
    „vor H+3:19“ — beide Zahlen zusammenhängend an ihrem Wort, jede Minute hinter „Wetterkarte“ ist 39, jeder Planlauf
    H+3:xx ist H+3:19 — und nirgends mehr :07 oder :27. Erlaubte Schreibweisen: AK-13 (Groß-/Kleinschreibung, ä = ae
    und Zeilenumbrüche egal). Quelle: Stephans Block :19 / :31 / :39 (2026-11-15)."""
    z = hinweis_text(_wdh_vorher_bericht(tmp_path))
    assert KARTE_39.search(z), "„Wetterkarte :39“ fehlt: %r" % z
    assert VOR_PLANLAUF_19.search(z), "„vor H+3:19“ fehlt: %r" % z
    assert set(KARTE_ANY.findall(z)) == {"39"}, "falsche Minute hinter „Wetterkarte“: %r" % z
    assert set(PLANLAUF_ANY.findall(z)) == {"19"}, "falscher Planlauf H+3:xx: %r" % z
    assert not ALT_7.search(z) and not ALT_27.search(z), z


def test_t18c_kopfkommentar_nennt_neue_minuten():
    """T18c-2 · AK-11 · TASK-127
    Angenommen man liest den Kopfkommentar des Messwerkzeugs, dann steht im Absatz „Neustartzeitpunkt-Regel“
    (mit den Fundstellen) der Wetter-Planlauf zur Minute 19 und die Wetterkarte zur Minute 39 — die Zahl jeweils
    direkt hinter dem Wort („Planlauf Minute 19“, „Wetterkarte Minute 39“), nicht vertauscht — und nirgends mehr
    Minute 7 oder 27."""
    lm = _werkzeug_laden(pytest.MonkeyPatch())
    doc = lm.__doc__ or ""
    a = doc.index("Neustartzeitpunkt-Regel")
    b = doc.index("Ausgabeordner:", a)
    absatz = doc[a:b]
    planlauf = KOPF_PLANLAUF_ANY.findall(absatz)
    karte = KOPF_KARTE_ANY.findall(absatz)
    assert planlauf and set(planlauf) == {"19"}, "Planlauf-Minute(n) %r statt 19: %s" % (planlauf, absatz)
    assert karte and set(karte) == {"39"}, "Wetterkarte-Minute(n) %r statt 39: %s" % (karte, absatz)
    assert not ALT_7.search(absatz) and not ALT_27.search(absatz) and "H+3:07" not in absatz, absatz
