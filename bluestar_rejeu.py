"""BLUESTAR DESK - rejeu d'une archive (v3.1, P0). Hors ligne, sans reseau.

Rejoue le moteur sur les ENTREES archivees (merged.json + calendar.json) et
en extrait, pour chaque setup publie : entree, type d'entree (Limit / Market
sur trigger frais / Market de repli), SL, TP, ATR utilise, prix, note.

N'ecrit rien dans le dossier d'archive. Ne modifie pas le moteur : il
l'importe tel quel. Si le moteur courant n'est pas celui de l'archive, le
rapport le dit (moteur_identique = False) ; le resultat reste utile mais n'est
alors plus une preuve de ce qui avait ete affiche.

Usage :
    python bluestar_rejeu.py <dossier_archive>            # resume JSON
    python bluestar_rejeu.py <dossier_archive> --setups   # + liste des setups
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

RACINE = Path(__file__).resolve().parent
if str(RACINE) not in sys.path:
    sys.path.insert(0, str(RACINE))

import bluestar_archivage as _arch  # noqa: E402

_NOM_MODULE = "bs_bls_rejeu"
_PAIR_DANS_SETUP = re.compile(
    r'<div class="setup [a-z]+"[^>]*>\s*<div class="setup-hdr[^"]*">\s*'
    r'<span class="pair">([^<]+)</span>')


class RejeuIncoherent(RuntimeError):
    """Le rejeu ne correspond pas a ce que l'archive contient."""


def charger_moteur(racine=None):
    """Importe ENGINE.V10.py tel quel (meme procedure que la chaine)."""
    import bluestar_workers
    racine = Path(racine) if racine else RACINE
    dossier = racine / "programmes" / "BLS V10 Pro"
    return bluestar_workers._charger(_NOM_MODULE, dossier / "ENGINE.V10.py", dossier)


def symboles_du_desk(html):
    """Symboles des cartes « Setups valides » d'un desk HTML."""
    return [m.strip() for m in _PAIR_DANS_SETUP.findall(html)]


def _origine_entree(mod, lv, cfg):
    """Reproduit la branche de compute_entry qui a produit l'entree."""
    if lv.entry_type == "Limit":
        return "limit"
    ev = lv.trigger
    if ev is not None and ev.candles_elapsed <= 1:
        dist = (ev.distance_atr_multiple
                if ev.distance_atr_multiple is not None else 999.0)
        if dist <= cfg.FRESH_ATR_MAX:
            return "market_trigger_frais"
    return "market_repli"


def extraire_setups(mod, merged_path, calendar_path):
    """Setups publies (liste de dicts) en suivant les etapes de run_pipeline."""
    cfg = mod.CONFIG
    meta, assets, corr = mod.load_merged(str(merged_path))
    cal = mod.load_calendar(str(calendar_path), desk_generated_at=meta.generated_at)
    clock = mod.Clock.from_meta(meta.generated_at)
    cal_sets = cal.bucket(clock.now_utc)
    universe = mod._build_universe(assets, cal_sets, cfg)
    themes = mod.detect_currency_themes(assets, cfg)
    regime = mod.classify_macro_regime(cal_sets, clock, cfg)
    _, drafts, _ = mod._pipeline_factors_and_grades(
        universe, themes, cal_sets, clock, cfg, regime)
    final, _rejets, _ranked = mod._pipeline_rank_and_diversify(
        drafts, themes, cfg, corr)

    sortie = []
    for s in final:
        a = assets[s.symbol]
        lv = mod.build_levels(a, cfg)
        fs = s.factor_scores
        sortie.append({
            "symbol": s.symbol,
            "direction": s.direction.value,
            "conviction": s.conviction.value,
            "entry": s.entry,
            "entry_type": s.entry_type,
            "origine_entree": _origine_entree(mod, lv, cfg),
            "sl": s.sl,
            "tp1": s.tp1,
            "tp2": s.tp2,
            "rr": s.rr,
            "atr_effective": s.atr_effective,
            "atr_source": s.atr_source,
            "current_price": s.current_price,
            "score_ajuste": fs.absolute_mean,
            "score_brut": fs.absolute_mean_raw,
            "decote": fs.decay_factor,
            "facteurs_absents": sorted(fs.missing),
            "flags": [f.code for f in s.flags],
            "plafond": s.capped_reason or "",
            "age_d1": s.age_d1,
            "genere_utc": meta.generated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
    return sortie


def rejouer(dossier_archive, racine=None):
    """Rejoue une archive. Leve RejeuIncoherent si quelque chose ne colle pas."""
    dossier = Path(dossier_archive)
    ok, problemes = _arch.verifier_archive(dossier)
    if not ok:
        raise RejeuIncoherent("archive alteree : " + " ; ".join(problemes))
    meta = json.loads((dossier / "meta.json").read_text(encoding="utf-8"))

    racine = Path(racine) if racine else RACINE
    moteur = racine / "programmes" / "BLS V10 Pro" / "ENGINE.V10.py"
    sha_courant = _arch.sha256_fichier(moteur)

    # Le rejeu ne doit PAS ecrire dans le journal de calibration.
    ancien = os.environ.pop("V10_JOURNAL_CSV", None)
    try:
        mod = charger_moteur(racine)
        merged = dossier / "merged.json"
        cal = dossier / "calendar.json"
        with tempfile.TemporaryDirectory(prefix="bluestar_rejeu_") as tmp:
            sortie = Path(tmp) / "desk.html"
            html = mod.run_pipeline(merged_path=str(merged),
                                    calendar_json_path=str(cal),
                                    output_path=str(sortie))
        desk_archive = (dossier / "desk.html").read_text(encoding="utf-8")
        setups = extraire_setups(mod, merged, cal)
    finally:
        if ancien is not None:
            os.environ["V10_JOURNAL_CSV"] = ancien

    attendus = symboles_du_desk(html)
    obtenus = [s["symbol"] for s in setups]
    if attendus != obtenus:
        raise RejeuIncoherent(
            "extraction incoherente avec le desk rejoue : desk=%s extrait=%s"
            % (attendus, obtenus))

    return {
        "archive": dossier.name,
        "genere_utc": meta.get("genere_utc"),
        "environnement": meta.get("environnement"),
        "moteur_archive": meta.get("moteur_sha256"),
        "moteur_courant": sha_courant,
        "moteur_identique": meta.get("moteur_sha256") == sha_courant,
        "desk_identique": html == desk_archive,
        "n_setups": len(setups),
        "setups": setups,
    }


def _main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    rapport = rejouer(argv[1])
    if "--setups" not in argv:
        rapport = {k: v for k, v in rapport.items() if k != "setups"}
    print(json.dumps(rapport, ensure_ascii=False, indent=2))
    return 0 if rapport.get("moteur_identique") else 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
