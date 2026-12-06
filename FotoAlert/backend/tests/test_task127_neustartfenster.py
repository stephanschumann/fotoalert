"""
TASK-127 · AK-13 (Entscheidung Stephan 2026-11-15 22:07, Frage 5 „ja“) · Testfall T20:
Die Neustart-Hilfe des Messwerkzeugs (nur lesend) nennt im Hinweis „Empfohlenes Fenster für den Neustart“ den
frühesten Neustart H+1:02 (Wetterkarte um :39 plus 23 Minuten, Begründung „17 bis 23 Minuten“) und den spätesten
35 Minuten vor dem Planlauf H+3:19, also H+2:44. „H:50“, „:27“ und „H+3:07“ kommen nicht mehr vor.
Erlaubte Schreibweisen, Pflichtbestandteile, Positiv- und Negativliste: AK-13 im Ticket (verbindlich, Stephan 22:59).

Test-Agent (Orchestrator Phase 3), 2026-11-15. Muster wie test_task127_hinweis.py (T18c): Werkzeug als Prozess mit
SSH-Attrappe, ohne Netz, ohne Server, ohne Änderung am Werkzeug.

Quelle der Erwartung: Handrechnung 39 + 23 = 62 min = H+1:02; 3:19 − 0:35 = 2:44 (Spec TASK-127, T20).
"""
import re

import pytest

from tests.test_task127_hinweis import (DAUER_17_23, KARTE_39, KARTE_ANY, PLANLAUF_ANY, _wdh_vorher_bericht,
                                        hinweis_text)

pytestmark = [pytest.mark.offline, pytest.mark.regression, pytest.mark.requires_full_checkout]

# ----------------------------------------------------------------------------------------------------------------
# EINZIGE STELLE FÜR DEN ERWARTUNGSWERT. Noch offen bei Stephan (Frage zu AK-13): „frühestens“ = spätestes Kartenende
# H+1:02 (Empfehlung, hier geprüft) oder frühestes Kartenende H:56. Entscheidet er anders, nur diese Zeile ändern.
FRUEHESTENS = "H+1:02"
# Spätester Neustart = Mindestabstand 35 min vor dem Planlauf H+3:19 (Handrechnung 3:19 − 0:35).
SPAETESTENS = "H+2:44"
PLANLAUF_NAECHSTER = "H+3:19"
# ----------------------------------------------------------------------------------------------------------------


SEP = r"[\s,;()=\u2013\-]*"
SEP_ALSO = SEP + r"(?:also" + SEP + r")?"
MIN35_VOR_PLAN = r"35\s*(?:minuten|min)\s+vor(?:\s+dem\s+planlauf)?\s+" + re.escape(PLANLAUF_NAECHSTER.lower()) + r"\b"
FRUEH = re.compile(r"fruehestens(?:\s+(?:um|ab)|\s*:)?\s*" + re.escape(FRUEHESTENS.lower()) + r"\b")
SPAET_A = re.compile(r"spaetestens(?:\s+um)?\s+" + re.escape(SPAETESTENS.lower()) + r"\b" + SEP_ALSO + MIN35_VOR_PLAN)
SPAET_B = re.compile(r"spaetestens(?:\s+um)?\s+" + MIN35_VOR_PLAN + SEP_ALSO + re.escape(SPAETESTENS.lower()) + r"\b")
KARTE_MIT_DAUER = re.compile(KARTE_39.pattern + r".{0,150}?" + DAUER_17_23)


@pytest.fixture(scope="module")
def hinweis(tmp_path_factory):
    return hinweis_text(_wdh_vorher_bericht(tmp_path_factory.mktemp("t20")))


def test_t20_hinweis_nennt_fruehesten_und_spaetesten_neustart(hinweis):
    """T20-1 · AK-13 · TASK-127
    Angenommen das Messwerkzeug erstellt den Bericht der Neustart-Vorbereitung, dann nennt der Hinweis „Empfohlenes
    Fenster“ als frühesten Neustart „H+1:02“ — direkt hinter „frühestens [um|ab|:]“ — und als spätesten Zeitpunkt
    „H+2:44“ zusammen mit „35 min/Minuten vor [dem Planlauf] H+3:19“ — direkt hinter „spätestens [um]“, in einer der
    beiden Reihenfolgen, getrennt durch Leerzeichen, Komma, Strichpunkt, Klammer, „=“, „–“ oder „also“. Groß-/Klein-
    schreibung, ä = ae und Zeilenumbrüche sind egal (AK-13, Positivliste)."""
    assert FRUEH.search(hinweis), "frühester Neustart %s direkt hinter „fruehestens“ erwartet: %r" % (FRUEHESTENS, hinweis)
    assert SPAET_A.search(hinweis) or SPAET_B.search(hinweis), \
        "spätester Neustart %s / 35 min vor %s direkt hinter „spaetestens“ erwartet: %r" % (SPAETESTENS, PLANLAUF_NAECHSTER, hinweis)
    f, sa, sb = FRUEH.search(hinweis), SPAET_A.search(hinweis), SPAET_B.search(hinweis)
    assert f.start() < (sa or sb).start(), "früh und spät vertauscht: %r" % hinweis


def test_t20_begruendung_wetterkarte_39_und_17_bis_23_minuten(hinweis):
    """T20-4 · AK-13 · TASK-127
    Angenommen derselbe Hinweis, dann steht die Begründung dabei: die Wetterkarte startet um :39 (bzw. H:39) und ist
    nach „17 bis 23 Minuten“ (auch „17–23 min“, „17-23 min“) fertig — die Dauer im selben Satz wie die Wetterkarte.
    Eine andere Dauer („70-90 min“, „23 Stunden“, „15 bis 25“) oder eine andere Startminute genügt nicht."""
    assert KARTE_MIT_DAUER.search(hinweis), "„Wetterkarte :39 … 17 bis 23 Minuten“ fehlt: %r" % hinweis
    assert set(KARTE_ANY.findall(hinweis)) == {"39"}, "falsche Minute hinter „Wetterkarte“: %r" % hinweis


def test_t20_alte_werte_kommen_nicht_mehr_vor(hinweis):
    """T20-2 · AK-13 · TASK-127
    Angenommen derselbe Hinweis, dann kommen die Wörter „H:50“, „:27“ und „H+3:07“ nicht mehr vor, und es gibt keinen
    anderen Planlauf als H+3:19 (Negativliste AK-13)."""
    for alt in ("h:50", ":27", "h+3:07"):
        assert alt not in hinweis, "%r kommt noch vor: %r" % (alt, hinweis)
    assert set(PLANLAUF_ANY.findall(hinweis)) <= {"19"}, hinweis


def test_t20_gegenprobe_erwartung_h50_schlaegt_fehl(hinweis):
    """T20-3 · AK-13 · TASK-127
    Gegenprobe: Die alte Erwartung „frühestens um H:50“ muss fehlschlagen — der frühe Zeitpunkt ist nicht H:50."""
    assert not re.search(r"fruehestens(?:\s+(?:um|ab)|\s*:)?\s*h:50\b", hinweis), \
        "frühester Neustart noch H:50: %r" % hinweis
