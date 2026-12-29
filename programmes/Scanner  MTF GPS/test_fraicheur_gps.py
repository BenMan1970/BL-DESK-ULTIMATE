"""Tests de fraîcheur du Scanner MTF GPS (fermetures week-end, 25/12, 01/01).
Usage : placer à côté de app.py, puis  python -m pytest test_fraicheur_gps.py
"""
import importlib.util, random, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import pytest

NY, U = ZoneInfo("America/New_York"), timezone.utc
spec = importlib.util.spec_from_file_location("gps_app", Path(__file__).with_name("app.py"))
g = importlib.util.module_from_spec(spec)
sys.modules["gps_app"] = g
spec.loader.exec_module(g)


def _reference(start, end):
    """Calcul indépendant, par pas de 15 minutes."""
    t, total = start, 0
    while t < end:
        d = (t.astimezone(NY) + timedelta(hours=7)).date()  # bascule à 17:00 NY
        if d.weekday() >= 5 or (d.month, d.day) in ((12, 25), (1, 1)):
            total += 900
        t += timedelta(minutes=15)
    return total


def test_fermetures_conformes_a_la_reference():
    rng = random.Random(1)
    for i in range(20000):
        if i % 2:
            start = datetime(rng.randint(2024, 2036), 12, 15, tzinfo=U) + timedelta(minutes=15 * rng.randint(0, 2500))
        else:
            start = datetime(2024, 1, 1, tzinfo=U) + timedelta(minutes=15 * rng.randint(0, 440000))
        end = start + timedelta(minutes=15 * rng.randint(1, 1200))
        assert g._fx_closed_seconds(start, end) == pytest.approx(_reference(start, end)), (start, end)


def _ny(*a):
    return datetime(*a, tzinfo=NY).astimezone(U)


@pytest.mark.parametrize("last_open, now", [
    (_ny(2026, 12, 23, 17), datetime(2026, 12, 28, 10, 24, tzinfo=U)),
    (_ny(2026, 12, 23, 17), _ny(2026, 12, 28, 16, 59)),
    (_ny(2026, 12, 30, 17), datetime(2027, 1, 4, 10, 24, tzinfo=U)),
])
def test_pas_de_faux_retard_apres_ferie(last_open, now):
    assert g._candle_stale_reason("EUR_USD", "D", last_open, now) is None


@pytest.mark.parametrize("last_open, now", [
    (_ny(2026, 12, 22, 17), datetime(2026, 12, 28, 10, 24, tzinfo=U)),
    (_ny(2026, 12, 9, 17), datetime(2026, 12, 14, 10, 24, tzinfo=U)),
    (_ny(2026, 12, 29, 17), datetime(2027, 1, 4, 10, 24, tzinfo=U)),
])
def test_une_bougie_manquante_reste_detectee(last_open, now):
    assert g._candle_stale_reason("EUR_USD", "D", last_open, now).startswith("D006")
