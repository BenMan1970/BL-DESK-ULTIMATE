"""Travailleur execute DANS LE PROCESSUS FILS pour chaque scanner.

Ce fichier est le seul endroit qui connait la facon d'appeler chacun des
7 programmes. Les programmes eux-memes ne sont jamais modifies : on les
importe et on appelle leurs fonctions, exactement comme le faisait
l'interface d'origine.

Chaque fonction renvoie un dictionnaire serialisable, ecrit par le
processus fils puis relu par le processus parent.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

RACINE = Path(__file__).resolve().parent
PROGRAMMES = RACINE / "programmes"

DOSSIER_GPS = PROGRAMMES / "Scanner  MTF GPS"
DOSSIER_CHOCH = PROGRAMMES / "Scanner CHoCH"
DOSSIER_RSI = PROGRAMMES / "Scanner RSI"
DOSSIER_SR = PROGRAMMES / "Scanner Supports & Résistances"
DOSSIER_CALENDRIER = PROGRAMMES / "Calendrier"
DOSSIER_MERGE = PROGRAMMES / "Merge"
DOSSIER_BLS = PROGRAMMES / "BLS V10 Pro"


# ---------------------------------------------------------------------------
# [N-06] Portes de completude : un scanner qui « reussit » avec des donnees
# vides ou largement incompletes ne doit JAMAIS alimenter le Merge. Chaque
# scanner expose deja ses propres indicateurs d'echec ; ils n'etaient pas lus.
# Seuils par doctrine (aucun run degrade reel n'a pu servir a les calibrer ;
# en regime sain les trois indicateurs valent 1,0 / 0 / 1,0).
# ---------------------------------------------------------------------------
SEUIL_COMPLETUDE_GPS = 0.90      # meta["completeness"] du GPS
SEUIL_PRIX_GPS = 0.90            # part de lignes GPS avec un prix
SEUIL_ECHEC_CHOCH = 0.10         # part max de (failed + aborted + timed_out)
SEUIL_COMPLETUDE_RSI = 0.90      # successful_cells / expected_cells
SEUIL_ECHEC_SR = 0.10            # part max d'actifs S/R sans zones exploitables
                                 # (zones_scan_status scan_error ou missing_data)


def _nombre(valeur):
    """Rend un float, ou None si la valeur n'est pas un nombre exploitable."""
    if isinstance(valeur, bool) or not isinstance(valeur, (int, float)):
        return None
    valeur = float(valeur)
    return valeur if valeur == valeur else None          # exclut NaN


def verifier_gps(n_lignes, n_avec_prix, meta):
    """Refuse un export GPS vide, partiel ou en depassement de delai."""
    meta = meta if isinstance(meta, dict) else {}
    if n_lignes <= 0:
        raise RuntimeError("GPS : aucun instrument analyse")
    if meta.get("timed_out"):
        raise RuntimeError("GPS : delai interne depasse, scan partiel")
    completude = _nombre(meta.get("completeness"))
    if completude is None or completude < SEUIL_COMPLETUDE_GPS:
        raise RuntimeError(
            "GPS : completude insuffisante ({0} < {1:.2f}) - verifiez le "
            "jeton OANDA".format(
                "inconnue" if completude is None else "{0:.2f}".format(completude),
                SEUIL_COMPLETUDE_GPS))
    part_prix = n_avec_prix / n_lignes
    if part_prix < SEUIL_PRIX_GPS:
        raise RuntimeError(
            "GPS : {0}/{1} instruments sans prix - verifiez le jeton OANDA"
            .format(n_lignes - n_avec_prix, n_lignes))


def verifier_choch(auth_aborted, compteurs):
    """Refuse un scan CHoCH dont l'authentification a ete refusee ou dont
    les echecs de scan depassent le seuil. ``no_data`` (marche ferme) et
    ``invalid_contract`` ne sont PAS des echecs de scan."""
    if auth_aborted:
        raise RuntimeError("CHoCH : authentification OANDA refusee")
    compteurs = compteurs if isinstance(compteurs, dict) else {}
    total = sum(v for v in compteurs.values()
                if isinstance(v, int) and not isinstance(v, bool))
    if total <= 0:
        raise RuntimeError("CHoCH : aucune couverture rapportee par le scan")
    echecs = sum(int(compteurs.get(k) or 0)
                 for k in ("failed", "aborted", "timed_out"))
    if echecs / total > SEUIL_ECHEC_CHOCH:
        raise RuntimeError(
            "CHoCH : {0}/{1} unites en echec (seuil {2:.0%})".format(
                echecs, total, SEUIL_ECHEC_CHOCH))


def verifier_rsi(auth_abort, reussies, attendues):
    """Refuse un scan RSI interrompu par l'authentification ou trop partiel."""
    if auth_abort:
        raise RuntimeError("RSI : authentification OANDA refusee")
    if not attendues or attendues <= 0:
        raise RuntimeError("RSI : nombre de cellules attendues inconnu")
    taux = reussies / attendues
    if taux < SEUIL_COMPLETUDE_RSI:
        raise RuntimeError(
            "RSI : {0}/{1} cellules reussies ({2:.0%} < {3:.0%})".format(
                reussies, attendues, taux, SEUIL_COMPLETUDE_RSI))


def verifier_sr(octets):
    """Refuse un export S/R dont trop d'actifs n'ont pas pu etre scannes.

    Le scanner S/R ecrit son export meme quand des actifs sont en
    ``scan_error`` (ou ``missing_data`` : timeframes manquantes et aucune
    zone), et le Merge ne lit aucun de ces indicateurs : sans cette porte,
    une panne S/R totale ou partielle atteignait le moteur sans alerte.
    ``none_detected`` (aucune zone detectee sur des donnees completes) n'est
    PAS un echec de scan. Un prix ``stale`` (marche ferme) non plus."""
    try:
        export = json.loads(octets)
    except (TypeError, ValueError):
        raise RuntimeError("S/R : export illisible")
    if not isinstance(export, dict):
        raise RuntimeError("S/R : export illisible")
    actifs = export.get("assets")
    if not isinstance(actifs, list) or not actifs:
        raise RuntimeError("S/R : aucun actif dans l'export")
    diag = export.get("diagnostics")
    diag = diag if isinstance(diag, dict) else {}
    en_echec = set()
    for a in actifs:
        if not isinstance(a, dict):
            continue
        if a.get("scan_error") or a.get("zones_scan_status") in (
                "scan_error", "missing_data"):
            en_echec.add(str(a.get("symbol")))
    # Recoupement avec le bilan propre du scanner (jamais moins strict).
    for symbole in diag.get("assets_with_scan_error") or []:
        en_echec.add(str(symbole))
    total = len(actifs)
    if len(en_echec) / total > SEUIL_ECHEC_SR:
        exemples = ", ".join(sorted(en_echec)[:5])
        raise RuntimeError(
            "S/R : {0}/{1} actifs sans zones exploitables (seuil {2:.0%}) : "
            "{3} - verifiez le jeton OANDA".format(
                len(en_echec), total, SEUIL_ECHEC_SR, exemples))


class _BarreInerte:
    """Remplace la barre de progression Streamlit d'origine.

    Quand on importe l'application d'origine hors de Streamlit, les appels
    de progression tombent sur None. Cette classe absorbe ces appels : on
    ne modifie pas le programme, on lui fournit un objet compatible.
    """

    def progress(self, *_a, **_k):
        return self

    def empty(self):
        return self

    def write(self, *_a, **_k):
        return None

    def text(self, *_a, **_k):
        return None

    def markdown(self, *_a, **_k):
        return None

    def caption(self, *_a, **_k):
        return None

    def __getattr__(self, _nom):
        return lambda *a, **k: None


def _taire_bruit():
    """Silence le bruit des bibliotheques DANS le processus fils.

    Les avertissements « missing ScriptRunContext » viennent de Streamlit
    quand un module d'interface est importe hors du thread principal. Ils
    sont benins mais ils noient les logs de la chaine. Comme chaque scanner
    tourne desormais dans son propre processus, il faut aussi les taire ici
    et pas seulement dans le processus parent, ou cela n'a aucun effet.

    On ne touche QU'AU niveau des modules concernes : aucun message de nos
    propres journalisations n'est perdu.
    """
    import logging

    for nom in ("streamlit",
                "streamlit.runtime.scriptrunner.script_run_context",
                "streamlit.runtime.scriptrunner_utils.script_run_context",
                "streamlit.runtime.scriptrunner",
                "streamlit.runtime.caching",
                "streamlit.delta_generator",
                "oandapyV20.oandapyV20",
                "urllib3",
                "matplotlib",
                "matplotlib.font_manager"):
        try:
            logging.getLogger(nom).setLevel(logging.CRITICAL)
        except Exception:                              # noqa: BLE001
            pass


def _charger(nom, chemin, dossier=None):
    """Importe un programme par son chemin, comme le faisait la chaine."""
    dossier = Path(dossier or chemin.parent)
    if str(dossier) not in sys.path:
        sys.path.insert(0, str(dossier))
    ancien = os.getcwd()
    try:
        os.chdir(dossier)
        spec = importlib.util.spec_from_file_location(nom, chemin)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[nom] = mod
        spec.loader.exec_module(mod)
    finally:
        os.chdir(ancien)
    return mod


def _ecrire(cible, donnees):
    if isinstance(donnees, str):
        donnees = donnees.encode("utf-8")
    cible.parent.mkdir(parents=True, exist_ok=True)
    tmp = cible.with_suffix(cible.suffix + ".tmp")
    tmp.write_bytes(donnees)
    tmp.replace(cible)
    return len(donnees)


# ---------------------------------------------------------------------------
# Chaque fonction ci-dessous correspond a UN scanner. Elle est appelee dans
# son propre processus : un blocage ici ne peut pas figer l'application.
# ---------------------------------------------------------------------------

def scanner_gps(travail, jeton, compte):
    """Scanner MTF GPS : detecte les configurations multi-timeframes."""
    _taire_bruit()
    mod = _charger("bs_gps", DOSSIER_GPS / "app.py", DOSSIER_GPS)
    jeton_ok = mod.SecretToken(jeton)
    df, _erreurs, meta, _avertissements = mod.analyze_all_core(compte, jeton_ok)
    n = len(df) if hasattr(df, "__len__") else 0
    try:
        n_prix = int(df["current_price"].notna().sum())
    except Exception:                                  # noqa: BLE001
        n_prix = 0                                     # colonne illisible : refus
    verifier_gps(n, n_prix, meta)                      # [N-06]
    octets = mod.export_json(df, meta)
    cible = Path(travail) / "gps.json"
    taille = _ecrire(cible, octets)
    return {"cle": "gps", "cible": str(cible), "message": f"{n} elements",
            "octets": taille}


def scanner_choch(travail, jeton, environnement):
    """Scanner CHoCH : detecte les changements de caractere."""
    _taire_bruit()
    mod = _charger("bs_choch", DOSSIER_CHOCH / "app.py", DOSSIER_CHOCH)
    creds = mod.OandaCredentials(jeton, environnement, "OANDA_ACCESS_TOKEN")
    resultat = mod.run_scan(creds, 0)
    verifier_choch(bool(getattr(resultat, "auth_aborted", False)),     # [N-06]
                   dict(getattr(resultat, "coverage_counts", None) or {}))
    octets = mod.serialize_pipeline(
        resultat.payloads, resultat.scan_time, resultat.errors,
        resultat.coverage_counts, resultat.precision,
        getattr(resultat, "env", None) or environnement,
    )
    n = len(resultat.payloads or [])
    cible = Path(travail) / "choch.json"
    taille = _ecrire(cible, octets)
    return {"cle": "choch", "cible": str(cible), "message": f"{n} signaux",
            "octets": taille}


def scanner_rsi(travail, jeton, compte, environnement):
    """Scanner RSI : mesure la force relative sur 165 cellules."""
    _taire_bruit()
    mod = _charger("bs_rsi", DOSSIER_RSI / "app.py", DOSSIER_RSI)
    # La chaîne est la source de vérité des identifiants : le scanner RSI les
    # lit dans st.secrets, on les injecte donc dans son propre module.
    class _Secrets(dict):
        def __getitem__(self, cle):
            return dict.get(self, cle)

        def get(self, cle, defaut=None):
            return dict.get(self, cle, defaut)

    mod.st.secrets = _Secrets({
        "OANDA_ACCESS_TOKEN": jeton,
        "OANDA_ACCOUNT_ID": compte,
        "OANDA_ENV": environnement,
        "OANDA_ENVIRONMENT": environnement,
    })
    resultat = mod.run_scan()
    if resultat is None:
        raise RuntimeError(
            "scan refuse par le verrou interne du scanner - relancez"
        )
    if isinstance(resultat, dict) and "cooldown" in resultat:
        raise RuntimeError(
            "cooldown actif ({0:.0f} s) - le scanner refuse deux executions "
            "trop rapprochees".format(float(resultat.get("cooldown") or 0))
        )
    bruts = resultat.get("results") if isinstance(resultat, dict) else resultat
    if not bruts:
        raise RuntimeError(
            "le scan n'a retourne aucun instrument - verifiez le jeton OANDA"
        )
    stats = mod.compute_statistics(bruts)
    import datetime

    # On reproduit EXACTEMENT le calcul de l'interface d'origine, qui lit le
    # bilan du scan pour declarer sa completude. Auparavant la chaine annoncait
    # une completude de 1.0 en dur : le document etait alors marque OK alors que
    # le scan pouvait etre partiel, et le merge refusait l'export.
    bilan = resultat if isinstance(resultat, dict) else {}
    scan_ts = bilan.get("scan_ts") if isinstance(bilan, dict) else None
    if not isinstance(scan_ts, datetime.datetime):
        scan_ts = datetime.datetime.now(datetime.timezone.utc)
    scan_id = str(bilan.get("scan_id", "") or "")
    attendues = int(bilan.get("expected_cells")
                    or len(getattr(mod, "ASSETS", []) or [])
                    * len(getattr(mod, "TIMEFRAMES_DISPLAY", []) or []))
    reussies = int(bilan.get("successful_cells") or 0)
    verifier_rsi(bool(bilan.get("auth_abort")), reussies, attendues)   # [N-06]
    completude = {
        "instruments_received": len(bruts) if isinstance(bruts, list) else 0,
        "cells_expected": attendues,
        "cells_ok": reussies,
        "cells_failed": max(0, attendues - reussies),
    }
    octets = mod.create_json_export(
        bruts, stats, scan_ts, scan_id=scan_id, completeness=completude,
    )
    cible = Path(travail) / "rsi.json"
    taille = _ecrire(cible, octets)
    taux = (100.0 * reussies / attendues) if attendues else 0.0
    return {"cle": "rsi", "cible": str(cible),
            "message": "{0} instruments ({1:.0f}% des cellules)".format(
                len(bruts), taux),
            "octets": taille}


def scanner_sr(travail, jeton, compte, environnement):
    """Scanner Supports & Resistances : cartographie les zones de prix."""
    _taire_bruit()
    mod = _charger("bs_sr", DOSSIER_SR / "app.py", DOSSIER_SR)
    symboles = list(getattr(mod, "ALL_SYMBOLS", []) or [])
    if not symboles:
        raise RuntimeError("liste d'instruments S/R introuvable (ALL_SYMBOLS)")
    brut = mod._run_async_isolated(
        lambda: mod.run_institutional_scan(
            symboles, jeton, compte, 2, oanda_env=environnement,
        )
    )
    agg = mod._accumulate_scan_results(brut, _BarreInerte())
    conf = mod._compute_all_confluences(symboles, agg, 0.8)
    resumes = mod._build_summaries(symboles, agg)
    octets = mod.create_json_export(
        resumes, conf, None, 0.0, ("Vierge", "Testee", "Role Reverse"),
        scan_errors=agg.get("scan_errors"),
        missing_tfs_map=agg.get("missing_tfs_map"),
        anomalies=agg.get("anomalies_map"),
        bars_map=agg.get("bars_map"),
        spans_map=agg.get("spans_map"),
        calibration_profile_version=(
            getattr(getattr(mod, "core", None), "CALIBRATION_PROFILE_VERSION", None)
            or getattr(mod, "CALIBRATION_PROFILE_VERSION", None)
        ),
    )
    verifier_sr(octets)
    n = len(resumes or [])
    cible = Path(travail) / "sr.json"
    taille = _ecrire(cible, octets)
    return {"cle": "sr", "cible": str(cible), "message": f"{n} actifs",
            "octets": taille}


def _dossier_calendrier_stable():
    """Dossier du calendrier conserve ENTRE les runs [N-08].

    Le plancher anti-429, le cooldown 429 et la derniere version valide du
    pipeline calendrier sont persistes dans ce dossier. Cree neuf a chaque
    run, ils etaient tous inoperants. Surcharge : BLUESTAR_CALENDAR_DIR.
    """
    choix = os.environ.get("BLUESTAR_CALENDAR_DIR")
    return Path(choix) if choix else Path(tempfile.gettempdir()) / "bluestar_calendrier"


def etape_calendrier(travail, seuil_fraicheur=1.0, seuil_peremption=12.0):
    """Calendrier economique. Aucun secret OANDA : sources publiques."""
    _taire_bruit()
    import datetime
    import logging

    dossier = Path(travail) / "calendrier"
    dossier.mkdir(parents=True, exist_ok=True)
    stable = _dossier_calendrier_stable()
    stable.mkdir(parents=True, exist_ok=True)

    if str(DOSSIER_CALENDRIER) not in sys.path:
        sys.path.insert(0, str(DOSSIER_CALENDRIER))
    ancien = os.getcwd()
    try:
        os.chdir(DOSSIER_CALENDRIER)
        mod = _charger("bs_calendrier",
                       DOSSIER_CALENDRIER / "pipeline_calendar.py",
                       DOSSIER_CALENDRIER)
        tampon = []

        class _Capture(logging.Handler):
            def emit(self, record):
                try:
                    tampon.append(self.format(record))
                except Exception:
                    pass

        capture = _Capture()
        capture.setLevel(logging.INFO)
        racine = logging.getLogger()
        racine.addHandler(capture)
        try:
            charge = mod.run_once(stable)
        finally:
            racine.removeHandler(capture)
    finally:
        os.chdir(ancien)

    # Le run travaille sur une COPIE de ce que le dossier stable contient
    # (version fraiche, ou derniere version valide si la source limite le
    # debit) : les etapes suivantes ne voient que le dossier du run.
    for nom in ("calendar.json", "calendar.latest.json", "health.json"):
        source = stable / nom
        if source.is_file():
            shutil.copy2(source, dossier / nom)

    cible = dossier / "calendar.json"
    if not cible.is_file():
        motif = ""
        sante = dossier / "health.json"
        if sante.is_file():
            try:
                h = json.loads(sante.read_bytes())
                motif = str(h.get("error") or h.get("status") or "")
                mode = str(h.get("mode") or "").lower()
                if mode:
                    motif = (mode + " " + motif).strip()
            except Exception:
                motif = ""
        if "429" in motif.upper() or "RATE" in motif.upper() or "COOLDOWN" in motif.upper():
            raise RuntimeError(
                "la source a limite le debit (HTTP 429) - relancez dans "
                "quelques minutes : rien n'est casse"
            )
        if "FLOOR" in motif.upper():
            raise RuntimeError(
                "plancher anti-429 actif (source recemment interrogee) - "
                "relancez dans une a deux minutes"
            )
        raise RuntimeError(
            "aucun fichier produit" + (" (" + motif + ")" if motif else "")
        )

    doc = json.loads(cible.read_bytes())
    n = len(doc.get("events") or [])
    age = None
    brut = (doc.get("metadata") or {}).get("generated_at_utc") or doc.get("generated_at_utc")
    if brut:
        try:
            t = datetime.datetime.fromisoformat(str(brut).replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=datetime.timezone.utc)
            age = (datetime.datetime.now(datetime.timezone.utc)
                   - t).total_seconds() / 3600.0
        except ValueError:
            age = None

    if age is None:
        raise RuntimeError("horodatage du calendrier illisible - artefact refuse")
    if age > seuil_peremption:
        raise RuntimeError(
            "artefact perime ({0:.1f} h) - desk refuse".format(age)
        )
    message = f"{n} evenements"
    if age > seuil_fraicheur:
        message += " (servi depuis le cache, {0:.1f} h)".format(age)
    return {"cle": "calendrier", "cible": str(cible), "message": message,
            "octets": cible.stat().st_size, "age_h": age,
            "journal": tampon[-12:]}


def etape_merge(travail, ordre):
    """Merge : fusionne les 4 exports en un document unique.

    On suit exactement le chemin de l'interface d'origine : on construit le
    pipeline par get_pipeline(), on enveloppe chaque fichier dans un
    IngestedFile, puis on appelle pipeline.run(). On ne devine rien.
    """
    _taire_bruit()
    mod = _charger("bs_merge", DOSSIER_MERGE / "merge_app.py", DOSSIER_MERGE)

    ingeres = []
    for cle in ordre:
        chemin = Path(travail) / (cle + ".json")
        if not chemin.is_file():
            raise RuntimeError("export introuvable pour '{0}'".format(cle))
        charge = json.loads(chemin.read_text(encoding="utf-8"))
        ingeres.append(mod.IngestedFile(name=cle + ".json", payload=charge))

    if not ingeres:
        raise RuntimeError("aucun export a fusionner")

    pipeline = mod.get_pipeline()
    resultat = pipeline.run(ingeres)

    # pipeline.run() rend un objet Result : le document fusionne est dans
    # .value (un MergeOutput pydantic). On suit exactement cette structure,
    # comme le fait run_pipeline_cached() dans l'interface d'origine.
    if resultat is None:
        raise RuntimeError("le merge n'a rien rendu")
    if not getattr(resultat, "ok", False):
        details = []
        for d in getattr(resultat, "diagnostics", []) or []:
            try:
                details.append(str(d.to_dict().get("message") or d))
            except Exception:
                details.append(str(d))
        raise RuntimeError(
            "le merge a signale une erreur : " + (" | ".join(details)[:400]
                                                  or "cause inconnue")
        )

    sortie = getattr(resultat, "value", None)
    if sortie is None:
        raise RuntimeError("le merge n'a produit aucun document")
    document = sortie.model_dump(mode="json") if hasattr(sortie, "model_dump") \
        else sortie
    if not isinstance(document, dict):
        raise RuntimeError("document fusionne illisible")

    meta = document.get("meta") or {}
    detectes = list(meta.get("scanners_detected") or [])
    if len(detectes) < 4:
        reconnus = sorted({str(d).rsplit(":", 1)[-1].strip()
                           for d in detectes if str(d).strip()})
        manquants = sorted(set(ordre) - set(reconnus))
        raise RuntimeError(
            "merge incomplet : {0}/4 scanners reconnus (non reconnus : {1}). "
            "Un scanner non reconnu a produit un export vide : aucun "
            "signal/actif ce jour, ou jeton OANDA refuse.".format(
                len(detectes), ", ".join(manquants) if manquants else "?")
        )

    actifs = meta.get("assets_count") or 0
    if not actifs:
        actifs = len(document.get("assets") or [])
    if not actifs:
        raise RuntimeError("merge sans actif")

    signaux = len(document.get("signals") or [])
    cible = Path(travail) / "merged.json"
    taille = _ecrire(cible, json.dumps(document, ensure_ascii=False, default=str))
    return {"cle": "merge", "cible": str(cible),
            "message": "{0} actifs - {1} signaux - {2}/4 scanners".format(
                actifs, signaux, len(detectes)),
            "octets": taille}


def etape_bls(merged, calendar, sortie):
    """BLS V10 Pro : produit le desk HTML final."""
    _taire_bruit()
    mod = _charger("bs_bls", DOSSIER_BLS / "ENGINE.V10.py", DOSSIER_BLS)
    # [AUDIT D-01b] fail-closed au passage merge -> moteur : un actif que le
    # moteur ne sait pas lire disparaissait sans erreur (absent du desk ET de
    # la liste des elimines). On refuse de produire un desk incomplet.
    try:
        _doc = json.loads(Path(merged).read_text(encoding="utf-8"))
        _n_merge = len((_doc or {}).get("assets") or {})
        if _n_merge:
            _meta, _charges, _corr = mod.load_merged(str(merged))
            if len(_charges) < _n_merge:
                raise RuntimeError(
                    "contrat merge->moteur rompu : {0} actif(s) fusionne(s), "
                    "{1} charge(s) par le moteur. Le desk serait "
                    "silencieusement incomplet.".format(_n_merge,
                                                       len(_charges)))
    except RuntimeError:
        raise
    except Exception:
        # Lecture impossible / format inattendu : run_pipeline tranchera.
        pass
    resultat = mod.run_pipeline(
        merged_path=str(merged), calendar_json_path=str(calendar),
        output_path=str(sortie),
    )
    cible = Path(sortie)
    if not cible.is_file():
        raise RuntimeError("le desk n'a pas ete produit")
    return {"cle": "bls", "cible": str(cible),
            "message": "{0} octets".format(cible.stat().st_size),
            "octets": cible.stat().st_size}


