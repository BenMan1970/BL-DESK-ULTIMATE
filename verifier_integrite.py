#!/usr/bin/env python3
"""Verifie que les fichiers de programme et de chaine n'ont pas ete modifies.

Ce script compare l'empreinte SHA-256 de chaque fichier a la valeur
attendue. Si l'une d'elles differe, le fichier a ete modifie :

  - 10 fichiers de programme d'origine (dossier programmes/), inchanges, sauf
    ENGINE.V10.py (correction d'affichage [R6], voir ATTENDU) ;
  - 6 fichiers du chemin de decision : bluestar_chain.py, bluestar_workers.py,
    bluestar_process.py (racine) et calendar_core.py, calendar_compat.py,
    trading_export.py (Calendrier) ;
  - 4 fichiers d'exploitation ajoutes en v3.1 (archivage, age du desk, rejeu,
    mesure des resultats) : ils n'influencent AUCUNE decision du moteur.
    Ces empreintes sont a REGENERER volontairement (sha256sum) a chaque
    modification legitime de ces fichiers.

    python verifier_integrite.py

Code de sortie : 0 si tout est conforme, 1 sinon.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

RACINE = Path(__file__).resolve().parent
PROGRAMMES = RACINE / "programmes"

# Empreintes des fichiers d'origine. Toute modification les fait echouer.
ATTENDU = {
    "Scanner  MTF GPS/app.py":
        "0b8517939f0c5890c6cfe93ea692f07dbefdf301ceb119977c386cf261d9fde2",
    "Scanner RSI/app.py":
        "1b76c0037e8c0a78d4f2790a5a7a1ce6524929d012fe1c181695b3fc5a35d03e",
    "Scanner CHoCH/app.py":
        "9dc92890a93c6dfc954c9f53f8151c5bbb84533e9e6d03b79ca302aa12502c95",
    "Scanner Supports & R\u00e9sistances/app.py":
        "7b396e5cd41c265cd836c26d87c3c1ed062aa5c3a3c4f8a74a0427b7bc4fb182",
    "Scanner Supports & R\u00e9sistances/bluestar_core.py":
        "743948aab02ab0306209b861ac25910e08f7a6f2eb7686faf4f970ee980a4e72",
    "Merge/merge_app.py":
        "06affedb3f2c38cc8cd0e476b69cfeb4ab25bc18ea3d9ec10e349c7c7c6f7e93",
    "BLS V10 Pro/app.py":
        "7ceeb61a106626e56ebfedbfc42ca328bbf316702c263265ec56e9e27b2b8ff1",
    # [R6] SEUL fichier d'origine volontairement modifie : libelle BOS/CHoCH du
    # declencheur (affichage seul). Empreinte d'origine :
    # b7dfe5776e45315a7637badde2329582bdd50d86e3c2316128d58ea42601ff19
    "BLS V10 Pro/ENGINE.V10.py":
        "be6aaa4e06aad215f1617843bb383c962d88cd03a3bfe2600d6bc2436980e805",
    "Calendrier/app.py":
        "6b6c0394379a8d8f22ada67bdfc585afdc3098d80cb86117db93d98835aad8bc",
    "Calendrier/pipeline_calendar.py":
        "5bb5d1ef6fc8ee642723cdb33c71f9ca39c78da3e00fed560e1ba885f0bca13f",
}

# Fichiers du chemin de decision hors programmes d'origine (relatifs a la racine
# du depot). Les empreintes correspondent a la version corrigee [M1, R1, R4] ;
# bluestar_chain.py porte en plus le branchement de l'archivage v3.1 [P0].
ATTENDU_CHAINE = {
    "bluestar_chain.py":
        "a80f5fc0e484f53ed256362a30f27c166e8084aa4a7379879542c3c102596ab2",
    "bluestar_workers.py":
        "9331de6aaa96c1877173975e46c9524caf24208c7e1b46e4080e6dcaaaf87a94",
    "bluestar_process.py":
        "8d7929b1aad0b40d11d60c1b295599ab1c88982a2135d1c5327ec8fead45853b",
    "programmes/Calendrier/calendar_core.py":
        "5e4e7c79561e08b7a095ee55a3870f205d60eb28247aff09294aac757671f970",
    "programmes/Calendrier/calendar_compat.py":
        "945a780738b5f57e35c973b600b5d8d02d2788735ace34baabedad613f12a2f4",
    "programmes/Calendrier/trading_export.py":
        "ce2050ccf0580949e1fe5cb058707f79687e05a7de4d7557db68f8a0e9e4c01c",
    # [v3.1] exploitation : archivage, age du desk, rejeu, mesure des resultats.
    "bluestar_archivage.py":
        "18e8d3ce326a0efbf717f159f9dd863002c2c1aec1adde7b9362e07625adfde7",
    "bluestar_age.py":
        "454b4112d0b9edc462bc3ebe103901717f817e82609bb6487fc63dc387eebaf6",
    "bluestar_rejeu.py":
        "f46ef0059136797e5540d117f02abbcf8c536d8cda2c81a87cf6e88a48263e01",
    "bluestar_resultats.py":
        "83846a8456aa6580005c636d0d483be638a00a777b65064c511f1e207cfa8c3e",
}

# Un dezippage sans UTF-8 transforme "Resistances" en "R#U00e9sistances". Ce n'est
# PAS tolere : bluestar_workers.py cherche le nom accentue, donc la chaine
# echouerait au scanner S/R. Le fichier est donc declare MANQUANT (diagnostic
# ajoute ci-dessous) et non plus accepte par un repli de nom [P1-1].
_NOM_MAL_DECODE = ("R\u00e9sistances", "R#U00e9sistances")


def _resoudre(base: Path, rel: str) -> Path:
    return base / rel


def sha256(chemin: Path) -> str:
    h = hashlib.sha256()
    with chemin.open("rb") as f:
        for bloc in iter(lambda: f.read(1 << 20), b""):
            h.update(bloc)
    return h.hexdigest()


def main() -> int:
    total = len(ATTENDU) + len(ATTENDU_CHAINE)
    print("Verification de l'integrite des " + str(total) + " fichiers")
    print("=" * 62)
    conformes = 0
    manquants = []
    modifies = []

    cibles = [(PROGRAMMES, rel, h) for rel, h in ATTENDU.items()]
    cibles += [(RACINE, rel, h) for rel, h in ATTENDU_CHAINE.items()]
    for base, rel, attendu in cibles:
        chemin = _resoudre(base, rel)
        if not chemin.is_file():
            manquants.append(rel)
            print("  MANQUANT  " + rel)
            if _NOM_MAL_DECODE[0] in rel and \
                    (base / rel.replace(*_NOM_MAL_DECODE)).is_file():
                print("            -> dossier present sous un nom mal decode "
                      "(R#U00e9sistances) : re-extraire l'archive avec un outil "
                      "UTF-8 ou renommer le dossier en 'R\u00e9sistances'.")
            continue
        obtenu = sha256(chemin)
        if obtenu == attendu:
            conformes += 1
            print("  OK        " + rel)
        else:
            modifies.append(rel)
            print("  MODIFIE   " + rel)
            print("            attendu : " + attendu)
            print("            obtenu  : " + obtenu)

    print("=" * 62)
    print("  " + str(conformes) + " / " + str(len(cibles)) + " fichiers conformes")

    if modifies:
        print()
        print("  ATTENTION : des fichiers ont ete modifies.")
        print("  Programmes d'origine : doivent rester tels quels.")
        print("  Fichiers de chaine : regenerer les empreintes si la")
        print("  modification est volontaire et revue.")
        return 1
    if manquants:
        print()
        print("  ATTENTION : des fichiers sont absents du depot.")
        return 1
    print()
    print("  Les " + str(len(cibles)) + " fichiers sont conformes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())