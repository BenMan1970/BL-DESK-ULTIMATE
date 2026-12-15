"""BLUESTAR DESK - age d'un desk (v3.1, P1). Affichage seul.

Un desk est un INSTANTANE : les entrees Limit/Market, les distances en ATR et
le rejet LIMIT_TOO_FAR dependent du prix au moment du scan. Trois runs
consecutifs d'une meme matinee ont donne trois listes de setups differentes.
Ce module dit seulement depuis combien de temps le desk affiche a ete
genere ; il ne modifie aucune decision.

Les seuils ci-dessous sont des seuils d'USAGE (quand avertir l'operateur),
pas des regles de scoring. Ils sont surchargeables :
    BLUESTAR_DESK_AGE_AVERTIR_MIN   (defaut 15)
    BLUESTAR_DESK_AGE_PERIME_MIN    (defaut 60)
"""

from __future__ import annotations

import os

AVERTIR_MIN_DEFAUT = 15.0
PERIME_MIN_DEFAUT = 60.0

NORMAL = "normal"
AVERTISSEMENT = "avertissement"
PERIME = "perime"


def _lire_minutes(env, nom, defaut):
    brut = (env.get(nom) or "").strip()
    if not brut:
        return defaut
    try:
        valeur = float(brut.replace(",", "."))
    except ValueError:
        return defaut
    return valeur if valeur > 0 else defaut


def seuils(env=None):
    """(minutes_avertir, minutes_perime), avec perime >= avertir."""
    env = os.environ if env is None else env
    avertir = _lire_minutes(env, "BLUESTAR_DESK_AGE_AVERTIR_MIN", AVERTIR_MIN_DEFAUT)
    perime = _lire_minutes(env, "BLUESTAR_DESK_AGE_PERIME_MIN", PERIME_MIN_DEFAUT)
    return avertir, max(perime, avertir)


def age_minutes(genere_epoch, maintenant_epoch):
    """Age en minutes (>= 0). Horloge reculee ou inconnue -> None."""
    if not genere_epoch or genere_epoch <= 0:
        return None
    age = (maintenant_epoch - genere_epoch) / 60.0
    if age < -1.0:           # horloge incoherente : on ne pretend rien
        return None
    return max(0.0, age)


def niveau(age_min, env=None):
    """NORMAL / AVERTISSEMENT / PERIME. Age inconnu -> AVERTISSEMENT (prudent)."""
    if age_min is None:
        return AVERTISSEMENT
    avertir, perime = seuils(env)
    if age_min >= perime:
        return PERIME
    if age_min >= avertir:
        return AVERTISSEMENT
    return NORMAL


def formater_age(age_min):
    if age_min is None:
        return "age inconnu"
    if age_min < 1:
        return "moins d'une minute"
    if age_min < 120:
        return "%d min" % int(age_min)
    return "%.1f h" % (age_min / 60.0)


def message(age_min, env=None):
    """(niveau, texte). Le texte reste sobre et factuel."""
    n = niveau(age_min, env)
    if age_min is None:
        return n, ("Age du desk inconnu : les prix et les entrees ont pu "
                   "evoluer. Relancez le desk avant de decider.")
    quand = formater_age(age_min)
    if n == NORMAL:
        return n, "Desk genere il y a %s." % quand
    if n == PERIME:
        return n, ("Desk PERIME : genere il y a %s. Les prix, les entrees "
                   "(Limit/Market) et les rejets LIMIT_TOO_FAR ont pu changer. "
                   "Relancez le desk avant toute decision." % quand)
    return n, ("Desk genere il y a %s : les prix et les entrees ont pu evoluer. "
               "Relancez le desk avant de decider." % quand)
