"""BLUESTAR DESK - mesure a posteriori des setups archives (v3.1, P0).

Question posee : parmi les setups que le desk a publies, que s'est-il passe
ensuite ? TP1 touche avant SL, SL avant TP1, ou rien a l'echeance ? Par grade
et par origine d'entree (Limit / Market sur trigger frais / Market de repli).
C'est la donnee qui manque pour arbitrer les regles de scoring ; ce module
n'en arbitre aucune.

Principes :
  * LECTURE SEULE : seules des requetes GET sur /v3/instruments/{i}/candles.
    Aucun appel a /orders, /trades, /positions.
  * Jeton lu dans l'environnement (OANDA_ACCESS_TOKEN ou OANDA_TOKEN), jamais
    affiche, jamais ecrit.
  * Bougies M5 en prix MID (comme les scanners) : pas de spread. Practice n'est
    pas live ; les taux mesures sont donc des bornes optimistes sur le cout.
  * Conventions conservatrices : bougie ou SL et TP1 sont tous deux touches ->
    SL (marque ambigu) ; un Limit rempli dans une bougie n'y valide pas TP1 ;
    seules les bougies posterieures a l'instant du scan comptent.
  * Un meme episode (meme actif, meme sens) republie par plusieurs runs
    consecutifs n'est compte qu'UNE fois (fenetre --dedup-h, parametre
    d'analyse et non regle de trading).

Usage :
    python bluestar_resultats.py <dossier_archives> [--horizon-h 72]
           [--dedup-h 4] [--env practice|live] [--csv sortie.csv]
"""

from __future__ import annotations

import csv
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

RACINE = Path(__file__).resolve().parent
if str(RACINE) not in sys.path:
    sys.path.insert(0, str(RACINE))

HOTES = {"practice": "https://api-fxpractice.oanda.com",
         "live": "https://api-fxtrade.oanda.com"}
GRANULARITE = "M5"
MAX_BOUGIES_REQUETE = 5000
HORIZON_MAX_H = 336.0

TP1, SL, EXPIRE, NON_REMPLI = "TP1", "SL", "EXPIRE", "NON_REMPLI"
EN_COURS, SANS_DONNEES = "EN_COURS", "SANS_DONNEES"


# ---------------------------------------------------------------------------
# Simulation (pure, sans reseau)
# ---------------------------------------------------------------------------
def _parse_utc(texte):
    t = str(texte).replace("Z", "+00:00")
    if "." in t:                       # OANDA : 9 decimales -> 6 max pour fromisoformat
        tete, reste = t.split(".", 1)
        frac, zone = reste[:6], ""
        for i, c in enumerate(reste):
            if c in "+-":
                zone = reste[i:]
                break
        t = tete + "." + frac.ljust(6, "0") + zone
    return datetime.fromisoformat(t).astimezone(timezone.utc)


def evaluer_setup(setup, bougies, t0, horizon_h, maintenant=None):
    """Issue d'un setup. `bougies` : dicts OANDA (time, complete, mid{h,l,c}).

    Renvoie un dict : issue, rempli, ambigu, r_multiple, mfe_r, mae_r, bougies.
    """
    achat = setup["direction"] == "Bullish"
    entry, sl, tp1 = float(setup["entry"]), float(setup["sl"]), float(setup["tp1"])
    risque = abs(entry - sl)
    fin = t0 + timedelta(hours=horizon_h)
    maintenant = maintenant or datetime.now(timezone.utc)
    limit = setup["entry_type"] == "Limit"

    suite = []
    for b in bougies or []:
        t = _parse_utc(b["time"])
        if t > t0 and t < fin and b.get("complete", True):
            suite.append((t, b["mid"]))
    suite.sort(key=lambda x: x[0])

    base = {"issue": SANS_DONNEES, "rempli": False, "ambigu": False,
            "r_multiple": None, "mfe_r": None, "mae_r": None,
            "bougies": len(suite)}
    if risque <= 0:
        return base
    if not suite:
        # Aucune bougie exploitable : tant que l'horizon court, c'est « en cours ».
        return {**base, "issue": EN_COURS} if maintenant < fin else base

    def _f(m, k):
        return float(m[k])

    rempli = not limit                  # Market : rempli au prix du scan
    mfe = mae = 0.0
    dernier_close = entry
    for t, m in suite:
        h, l, c = _f(m, "h"), _f(m, "l"), _f(m, "c")
        if not rempli:
            touche = (l <= entry) if achat else (h >= entry)
            if not touche:
                continue
            rempli = True
            # Bougie de remplissage : on ne valide que le SL (conservateur).
            sl_touche = (l <= sl) if achat else (h >= sl)
            if sl_touche:
                return {**base, "issue": SL, "rempli": True, "ambigu": True,
                        "r_multiple": -1.0, "mfe_r": mfe, "mae_r": -1.0}
            dernier_close = c
            continue
        defav = ((entry - l) if achat else (h - entry)) / risque
        favor = ((h - entry) if achat else (entry - l)) / risque
        mae, mfe = max(mae, defav), max(mfe, favor)
        sl_touche = (l <= sl) if achat else (h >= sl)
        tp_touche = (h >= tp1) if achat else (l <= tp1)
        if sl_touche and tp_touche:
            return {**base, "issue": SL, "rempli": True, "ambigu": True,
                    "r_multiple": -1.0, "mfe_r": mfe, "mae_r": mae}
        if sl_touche:
            return {**base, "issue": SL, "rempli": True, "r_multiple": -1.0,
                    "mfe_r": mfe, "mae_r": mae}
        if tp_touche:
            r = abs(tp1 - entry) / risque
            return {**base, "issue": TP1, "rempli": True, "r_multiple": r,
                    "mfe_r": mfe, "mae_r": mae}
        dernier_close = c

    if maintenant < fin:
        return {**base, "issue": EN_COURS, "rempli": rempli}
    if not rempli:
        return {**base, "issue": NON_REMPLI}
    signe = 1.0 if achat else -1.0
    return {**base, "issue": EXPIRE, "rempli": True,
            "r_multiple": signe * (dernier_close - entry) / risque,
            "mfe_r": mfe, "mae_r": mae}


# ---------------------------------------------------------------------------
# Reseau : GET bougies, rien d'autre
# ---------------------------------------------------------------------------
def nom_instrument(symbole):
    return symbole.replace("/", "_")


def _rfc3339(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000000Z")


def charger_bougies_oanda(symbole, depuis, jusqu_a, env, jeton, base_url=None,
                          ouvrir=None):
    """Bougies M5 MID de `depuis` a `jusqu_a` (GET uniquement)."""
    if not jeton:
        raise RuntimeError("jeton OANDA absent (OANDA_ACCESS_TOKEN)")
    base = (base_url or HOTES[env]).rstrip("/")
    ouvrir = ouvrir or urllib.request.urlopen
    pas = timedelta(minutes=5)
    sortie, curseur = [], depuis
    while curseur < jusqu_a:
        fin = min(jusqu_a, curseur + pas * (MAX_BOUGIES_REQUETE - 1))
        requete = urllib.request.Request(
            "%s/v3/instruments/%s/candles?%s" % (
                base, urllib.parse.quote(nom_instrument(symbole)),
                urllib.parse.urlencode({
                    "price": "M", "granularity": GRANULARITE,
                    "from": _rfc3339(curseur), "to": _rfc3339(fin)})),
            headers={"Authorization": "Bearer " + jeton,
                     "Accept-Datetime-Format": "RFC3339"},
            method="GET")
        try:
            with ouvrir(requete, timeout=30) as rep:
                corps = json.loads(rep.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError("OANDA HTTP %s pour %s" % (exc.code, symbole)) from None
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise RuntimeError("OANDA injoignable pour %s (%s)"
                               % (symbole, type(exc).__name__)) from None
        sortie.extend(corps.get("candles", []))
        curseur = fin + pas
    return sortie


# ---------------------------------------------------------------------------
# Agregation
# ---------------------------------------------------------------------------
def wilson(k, n, z=1.96):
    """Intervalle de Wilson 95 % pour une proportion k/n."""
    if n <= 0:
        return (None, None)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    marge = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - marge), min(1.0, centre + marge))


def dedupliquer(lignes, fenetre_h):
    """Garde le 1er setup de chaque episode (actif, sens) ; compte les reprises."""
    gardes, dernier = [], {}
    for lg in sorted(lignes, key=lambda x: x["genere_utc"]):
        cle = (lg["symbol"], lg["direction"])
        t = _parse_utc(lg["genere_utc"])
        prec = dernier.get(cle)
        if prec is not None and (t - prec["_t"]) <= timedelta(hours=fenetre_h):
            prec["occurrences"] += 1
            prec["_t"] = t             # l'episode se prolonge tant qu'il est republie
            continue
        lg = dict(lg, occurrences=1, _t=t)
        dernier[cle] = lg
        gardes.append(lg)
    for lg in gardes:
        lg.pop("_t", None)
    return gardes


def agreger(resultats, cle):
    """Tableau par valeur de `cle` (ex. conviction, origine_entree)."""
    groupes = {}
    for r in resultats:
        groupes.setdefault(r[cle], []).append(r)
    tableau = []
    for valeur in sorted(groupes):
        g = groupes[valeur]
        tp1 = sum(1 for r in g if r["issue"] == TP1)
        sl = sum(1 for r in g if r["issue"] == SL)
        ligne = {
            cle: valeur, "n": len(g),
            "remplis": sum(1 for r in g if r["rempli"]),
            "tp1": tp1, "sl": sl,
            "expire": sum(1 for r in g if r["issue"] == EXPIRE),
            "non_remplis": sum(1 for r in g if r["issue"] == NON_REMPLI),
            "en_cours": sum(1 for r in g if r["issue"] == EN_COURS),
            "sans_donnees": sum(1 for r in g if r["issue"] == SANS_DONNEES),
            "taux_tp1": (tp1 / (tp1 + sl)) if (tp1 + sl) else None,
        }
        lo, hi = wilson(tp1, tp1 + sl)
        ligne["ic95_bas"], ligne["ic95_haut"] = lo, hi
        rs = [r["r_multiple"] for r in g if r["r_multiple"] is not None]
        ligne["r_moyen"] = (sum(rs) / len(rs)) if rs else None
        tableau.append(ligne)
    return tableau


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def evaluer_archives(dossier_archives, jeton, env=None, horizon_h=72.0,
                     dedup_h=4.0, base_url=None, ouvrir=None, maintenant=None,
                     racine=None):
    import bluestar_archivage as arch
    import bluestar_rejeu as rejeu

    if horizon_h <= 0 or horizon_h > HORIZON_MAX_H:
        raise ValueError("horizon-h doit etre dans ]0, %d]" % HORIZON_MAX_H)
    maintenant = maintenant or datetime.now(timezone.utc)

    lignes, ignorees = [], []
    for dossier in arch.lister_archives(dossier_archives):
        try:
            rapport = rejeu.rejouer(dossier, racine=racine)
        except Exception as exc:                        # noqa: BLE001
            ignorees.append({"archive": dossier.name,
                             "motif": "%s: %s" % (type(exc).__name__, str(exc)[:160])})
            continue
        for s in rapport["setups"]:
            lignes.append(dict(s, archive=dossier.name,
                               environnement=rapport["environnement"],
                               moteur_identique=rapport["moteur_identique"]))

    episodes = dedupliquer(lignes, dedup_h)
    resultats = []
    for ep in episodes:
        t0 = _parse_utc(ep["genere_utc"])
        envir = env or ep.get("environnement") or "practice"
        bougies = charger_bougies_oanda(
            ep["symbol"], t0, min(maintenant, t0 + timedelta(hours=horizon_h)),
            envir, jeton, base_url=base_url, ouvrir=ouvrir)
        res = evaluer_setup(ep, bougies, t0, horizon_h, maintenant)
        resultats.append({**ep, **res})
    return {
        "n_archives_ignorees": len(ignorees), "archives_ignorees": ignorees,
        "n_setups_bruts": len(lignes), "n_episodes": len(episodes),
        "par_grade": agreger(resultats, "conviction"),
        "par_origine": agreger(resultats, "origine_entree"),
        "resultats": resultats,
    }


def _ecrire_csv(chemin, resultats):
    champs = ["archive", "genere_utc", "symbol", "direction", "conviction",
              "entry_type", "origine_entree", "entry", "sl", "tp1", "rr",
              "atr_source", "occurrences", "issue", "rempli", "ambigu",
              "r_multiple", "mfe_r", "mae_r", "moteur_identique"]
    with open(chemin, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=champs, extrasaction="ignore")
        w.writeheader()
        for r in resultats:
            w.writerow(r)


def _main(argv):
    import argparse
    p = argparse.ArgumentParser(description="Mesure a posteriori des setups archives")
    p.add_argument("dossier_archives")
    p.add_argument("--horizon-h", type=float, default=72.0)
    p.add_argument("--dedup-h", type=float, default=4.0)
    p.add_argument("--env", choices=sorted(HOTES), default=None)
    p.add_argument("--csv", default=None)
    a = p.parse_args(argv[1:])
    jeton = (os.environ.get("OANDA_ACCESS_TOKEN") or os.environ.get("OANDA_TOKEN")
             or "").strip()
    rapport = evaluer_archives(a.dossier_archives, jeton, env=a.env,
                               horizon_h=a.horizon_h, dedup_h=a.dedup_h)
    if a.csv:
        _ecrire_csv(a.csv, rapport["resultats"])
    resume = {k: v for k, v in rapport.items() if k != "resultats"}
    print(json.dumps(resume, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
