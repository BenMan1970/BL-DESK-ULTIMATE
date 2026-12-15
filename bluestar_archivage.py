"""BLUESTAR DESK - archivage immuable de chaque run (v3.1, P0).

Pourquoi : le journal de calibration du moteur (V10_JOURNAL_CSV) n'enregistre
ni le type d'entree, ni l'entree/SL/TP, ni le prix, ni l'ATR utilise. Il ne
permet donc pas de mesurer les frequences TP1/SL par grade. Le moteur etant
deterministe (meme entree + meme moteur = meme desk, octet pour octet), il
suffit de conserver ses ENTREES pour pouvoir tout rejouer plus tard :

    merged.json + calendar.json  ->  rejeu  ->  setups, entrees, SL, TP

Ce module ne touche NI au moteur NI au scoring. Il ne decide rien.

Garanties :
  * non bloquant : appele par la chaine, toute erreur est rapportee mais ne
    change JAMAIS le statut du run ni le desk ;
  * ecriture atomique : le dossier n'apparait sous son nom final qu'une fois
    complet (rename) ; un run interrompu ne laisse pas d'archive a moitie ;
  * aucun secret : chaque fichier est controle avant ecriture. Si le jeton ou
    le numero de compte figure dans une ENTREE DU MOTEUR (merged, calendar) ou
    dans le desk, l'archive est REFUSEE et supprimee. S'il figure dans une
    piece facultative (sorties brutes des scanners, journal), seule cette
    piece est ECARTEE (listee dans meta.json -> "ecartes") : le rejeu reste
    possible et aucun secret n'est jamais ecrit ;
  * rien n'est jamais supprime ni ecrase : pas de purge automatique ;
  * deterministe : les .gz n'embarquent pas d'horodatage.

Emplacement : variable BLUESTAR_ARCHIVE_DIR, sinon ~/.bluestar/archives.
Desactivation explicite : BLUESTAR_ARCHIVE_DIR=off (ou 0, non, no, false).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import platform
import logging
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("bluestar.archivage")

SCHEMA = 1
VARIABLE_DOSSIER = "BLUESTAR_ARCHIVE_DIR"
_VALEURS_OFF = {"off", "0", "non", "no", "false", "desactive", "disabled"}

RACINE = Path(__file__).resolve().parent
MOTEUR = RACINE / "programmes" / "BLS V10 Pro" / "ENGINE.V10.py"

# Entrees brutes des scanners : conservees compressees (le merge les contient
# deja, elles servent au diagnostic « qu'est-ce qui a change entre deux runs »).
SCANNERS = ("gps", "choch", "rsi", "sr")
# Longueur minimale d'un secret pour etre recherche (evite les faux positifs
# sur des valeurs triviales).
_LONGUEUR_MIN_SECRET = 6


class ArchivageDesactive(Exception):
    """L'archivage est desactive par configuration (pas une erreur)."""


class ArchivageRefuse(Exception):
    """L'archive a ete refusee (secret detecte, fichier manquant...)."""


def repertoire_archives(env=None):
    """Dossier racine des archives, ou ArchivageDesactive."""
    env = os.environ if env is None else env
    brut = (env.get(VARIABLE_DOSSIER) or "").strip()
    if brut.lower() in _VALEURS_OFF:
        raise ArchivageDesactive("archivage desactive (%s=%s)" % (VARIABLE_DOSSIER, brut))
    if brut:
        return Path(brut).expanduser()
    return Path.home() / ".bluestar" / "archives"


def _sha256_octets(donnees):
    return hashlib.sha256(donnees).hexdigest()


def sha256_fichier(chemin):
    h = hashlib.sha256()
    with open(chemin, "rb") as f:
        for bloc in iter(lambda: f.read(1 << 20), b""):
            h.update(bloc)
    return h.hexdigest()


def _controler_secrets(nom, donnees, secrets):
    for s in secrets:
        s = (s or "").strip()
        if len(s) >= _LONGUEUR_MIN_SECRET and s.encode("utf-8") in donnees:
            # Le message ne contient JAMAIS le secret.
            raise ArchivageRefuse(
                "secret detecte dans '%s' : archive refusee et supprimee" % nom)


def _gz(donnees):
    # mtime=0 et nom vide : meme contenu -> memes octets.
    import io
    tampon = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=tampon, mtime=0,
                       compresslevel=6) as g:
        g.write(donnees)
    return tampon.getvalue()


def _horodatage_id(maintenant):
    return maintenant.strftime("%Y%m%dT%H%M%SZ")


def _nom_libre(racine, base):
    cible = racine / base
    n = 2
    while cible.exists():
        cible = racine / ("%s-%d" % (base, n))
        n += 1
    return cible


def archiver_run(travail, desk, merged, calendrier, etapes, environnement,
                 secrets=(), repertoire=None, maintenant=None, racine=None):
    """Archive un run reussi. Renvoie le dossier d'archive (Path).

    `etapes` : objets avec .cle .statut .duree_s .message (Resultat.etapes).
    Leve ArchivageDesactive ou ArchivageRefuse ou OSError : l'appelant decide
    (la chaine les convertit en simple avertissement).
    """
    travail = Path(travail)
    racine = Path(racine) if racine else RACINE
    racine_archives = Path(repertoire) if repertoire else repertoire_archives()
    maintenant = maintenant or datetime.now(timezone.utc)
    secrets = tuple(secrets or ())

    obligatoires = {"merged.json": Path(merged),
                    "calendar.json": Path(calendrier),
                    "desk.html": Path(desk)}
    for nom, chemin in obligatoires.items():
        if not chemin.is_file():
            raise ArchivageRefuse("fichier obligatoire absent : " + nom)

    racine_archives.mkdir(parents=True, exist_ok=True)
    ident = _horodatage_id(maintenant)
    tmp = racine_archives / (".tmp-%s-%d" % (ident, os.getpid()))
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        fichiers = []
        ecartes = []

        def _ajouter_facultatif(nom_stocke, brut, compresser=False):
            """Piece facultative : un secret l'ecarte, il ne bloque pas l'archive."""
            try:
                _controler_secrets(nom_stocke, brut, secrets)
            except ArchivageRefuse:
                ecartes.append({"nom": nom_stocke, "motif": "secret detecte"})
                logger.warning("piece ecartee de l'archive (secret detecte) : %s",
                               nom_stocke)
                return
            if compresser:
                _ajouter(nom_stocke + ".gz", _gz(brut),
                         source_sha=_sha256_octets(brut))
            else:
                _ajouter(nom_stocke, brut)

        def _ajouter(nom_stocke, donnees, source_sha=None):
            _controler_secrets(nom_stocke, donnees, secrets)
            (tmp / nom_stocke).write_bytes(donnees)
            fichiers.append({
                "nom": nom_stocke,
                "octets": len(donnees),
                "sha256": _sha256_octets(donnees),
                **({"sha256_source": source_sha} if source_sha else {}),
            })

        # 1. Entrees du moteur + sortie (en clair).
        for nom, chemin in obligatoires.items():
            _ajouter(nom, chemin.read_bytes())

        # 2. Pieces facultatives en clair.
        for nom in ("calendar_health.json", "journal.log"):
            chemin = travail / nom
            if chemin.is_file():
                _ajouter_facultatif(nom, chemin.read_bytes())

        # 3. Sorties brutes des scanners (compressees ; controle AVANT compression).
        for cle in SCANNERS:
            chemin = travail / (cle + ".json")
            if chemin.is_file():
                _ajouter_facultatif(cle + ".json", chemin.read_bytes(), compresser=True)

        desk_sha = next(f["sha256"] for f in fichiers if f["nom"] == "desk.html")
        moteur = racine / "programmes" / "BLS V10 Pro" / "ENGINE.V10.py"
        meta = {
            "schema": SCHEMA,
            "archive_id": ident,
            "genere_utc": maintenant.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "environnement": str(environnement),
            "moteur_sha256": sha256_fichier(moteur) if moteur.is_file() else "",
            "python": sys.version.split()[0],
            "plateforme": platform.platform(),
            "desk_sha256": desk_sha,
            "etapes": [
                {"cle": getattr(e, "cle", ""), "statut": getattr(e, "statut", ""),
                 "duree_s": (None if getattr(e, "duree_s", None) is None
                             else round(float(e.duree_s), 2)),
                 "message": str(getattr(e, "message", ""))[:200]}
                for e in (etapes or [])
            ],
            "fichiers": fichiers,
            "ecartes": ecartes,
        }
        meta_octets = json.dumps(meta, ensure_ascii=False, indent=2,
                                 sort_keys=True).encode("utf-8")
        _controler_secrets("meta.json", meta_octets, secrets)
        (tmp / "meta.json").write_bytes(meta_octets)

        final = _nom_libre(racine_archives, ident)
        os.replace(tmp, final)          # atomique sur un meme volume
        return final
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def verifier_archive(dossier):
    """Controle les empreintes d'une archive. Renvoie (ok, [problemes])."""
    dossier = Path(dossier)
    problemes = []
    meta_chemin = dossier / "meta.json"
    if not meta_chemin.is_file():
        return False, ["meta.json absent"]
    try:
        meta = json.loads(meta_chemin.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, ["meta.json illisible : %s" % type(exc).__name__]
    for f in meta.get("fichiers", []):
        chemin = dossier / f["nom"]
        if not chemin.is_file():
            problemes.append("absent : " + f["nom"])
            continue
        if sha256_fichier(chemin) != f["sha256"]:
            problemes.append("empreinte differente : " + f["nom"])
    return (not problemes), problemes


def lister_archives(racine_archives):
    """Archives completes (avec meta.json), de la plus ancienne a la plus recente."""
    racine_archives = Path(racine_archives)
    if not racine_archives.is_dir():
        return []
    return sorted(d for d in racine_archives.iterdir()
                  if d.is_dir() and not d.name.startswith(".tmp-")
                  and (d / "meta.json").is_file())
