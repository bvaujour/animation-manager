"""Historique daté des statuts et compatibilité avec les qualifications."""

import datetime
from dataclasses import dataclass
import unicodedata

from django.db.models import Prefetch
from django.utils import timezone

from animateurs.models import HistoriqueStatutAnimateur, Qualification
from animateurs.services.status_colors import statut_principal_des_qualifications


ATTR_HISTORIQUE_PREFETCH = "_historique_statuts_dates"


CATEGORIE_DIPLOME = "diplome"
CATEGORIE_STAGIAIRE = "stagiaire"
CATEGORIE_NON_DIPLOME = "non_diplome"
CATEGORIE_STATUT_INCONNU = "inconnu"


def _normaliser_statut(texte):
    valeur = unicodedata.normalize("NFKD", str(texte or ""))
    valeur = "".join(caractere for caractere in valeur if not unicodedata.combining(caractere))
    return " ".join(valeur.casefold().replace("-", " ").split())


def categorie_encadrement_du_statut(statut):
    """Classe le statut *déjà existant* pour le contrôle ACM.

    Animation Manager possède déjà le référentiel Diplômes → Statut et un
    historique daté. On ne crée donc aucun second classement. La catégorie
    réglementaire découle du libellé du statut effectif : Diplômé, Stagiaire
    ou Non diplômé / Sans diplôme. Les autres statuts restent volontairement
    inconnus afin de ne jamais inventer une conformité.
    """

    if statut is None:
        return CATEGORIE_STATUT_INCONNU
    nom = _normaliser_statut(getattr(statut, "nom", statut))
    if "non diplome" in nom or "sans diplome" in nom or "non qualifie" in nom:
        return CATEGORIE_NON_DIPLOME
    if "stagiaire" in nom:
        return CATEGORIE_STAGIAIRE
    if "diplome" in nom or "qualifie" in nom:
        return CATEGORIE_DIPLOME
    return CATEGORIE_STATUT_INCONNU


@dataclass(frozen=True)
class SituationStatut:
    statut: Qualification | None
    source: str
    fiable: bool
    date_effet: object = None


def situation_statut_pour_date(animateur, date):
    """Retourne le statut et la fiabilité de sa source pour une date."""
    historique_prefetch = getattr(animateur, ATTR_HISTORIQUE_PREFETCH, None)
    if historique_prefetch is None:
        entree = (
            animateur.historique_statuts.select_related("statut")
            .filter(date_effet__lte=date)
            .order_by("-date_effet", "-id")
            .first()
        )
    else:
        entree = next((item for item in historique_prefetch if item.date_effet <= date), None)
    if entree:
        # Une reprise ne peut hériter d'une saisie fiable que dans une suite
        # continue du même statut. Un statut différent, même incertain,
        # interrompt cette continuité et interdit de chercher plus loin.
        if entree.date_effet_incertaine:
            historiques = historique_prefetch if historique_prefetch is not None else (
                animateur.historique_statuts.select_related("statut")
                .filter(date_effet__lte=date).order_by("-date_effet", "-id")
            )
            for item in historiques:
                if item.date_effet >= entree.date_effet:
                    continue
                if item.statut_id != entree.statut_id:
                    break
                if not item.date_effet_incertaine:
                    return SituationStatut(
                        statut=entree.statut, source=item.origine,
                        fiable=True, date_effet=item.date_effet,
                    )
        return SituationStatut(
            statut=entree.statut,
            source=entree.origine,
            fiable=not entree.date_effet_incertaine,
            date_effet=entree.date_effet,
        )
    statut = statut_principal_des_qualifications(animateur.qualifications.all())
    return SituationStatut(statut=statut, source="fallback_actuel", fiable=False)


def statut_pour_date(animateur, date):
    return situation_statut_pour_date(animateur, date).statut


def situations_statut_pour_periode(animateur, debut, fin):
    """Retourne les seuls changements de statut effectifs sur une période.

    Les consommateurs d'une période ne doivent ni choisir arbitrairement le
    statut de début ou de fin, ni recréer leur propre règle de résolution.
    Chaque élément contient la date à partir de laquelle le statut affiché
    devient applicable dans la sélection et la ``SituationStatut`` canonique.
    """

    resultats = []
    jour = debut
    statut_precedent = object()
    while jour <= fin:
        situation = situation_statut_pour_date(animateur, jour)
        statut_id = situation.statut.id if situation.statut is not None else None
        if statut_id != statut_precedent:
            resultats.append((jour, situation))
            statut_precedent = statut_id
        jour += datetime.timedelta(days=1)
    return resultats


def statut_actuel(animateur):
    return statut_pour_date(animateur, timezone.localdate())


def prefetch_historiques_statuts(queryset, *, date_fin=None):
    """Précharge les changements datés pour résoudre plusieurs jours sans N+1."""

    historique = HistoriqueStatutAnimateur.objects.select_related("statut").order_by(
        "-date_effet", "-id"
    )
    if date_fin is not None:
        historique = historique.filter(date_effet__lte=date_fin)
    return queryset.prefetch_related(
        Prefetch("historique_statuts", queryset=historique, to_attr=ATTR_HISTORIQUE_PREFETCH)
    )


def qualifications_ordinaires(animateur):
    """Conserve les diplômes/certificats, sans le statut matérialisé de compatibilité."""

    return [qualification for qualification in animateur.qualifications.all() if not qualification.est_statut]


def ids_qualifications_pour_date(animateur, date, *, qualifications=None):
    """Fusionne les qualifications ordinaires avec l'unique statut applicable à la date."""

    qualifications = list(qualifications if qualifications is not None else animateur.qualifications.all())
    ids = {qualification.id for qualification in qualifications if not qualification.est_statut}
    statut = statut_pour_date(animateur, date)
    if statut is not None:
        ids.add(statut.id)
    return ids


def synchroniser_statut_actuel(animateur):
    """Répercute uniquement le statut applicable aujourd'hui vers le M2M existant."""
    entree = (
        animateur.historique_statuts.select_related("statut")
        .filter(date_effet__lte=timezone.localdate())
        .order_by("-date_effet", "-id")
        .first()
    )
    if not entree:
        return None
    statuts_directs = Qualification.objects.filter(est_statut=True, animateur=animateur)
    animateur.qualifications.remove(*statuts_directs)
    animateur.qualifications.add(entree.statut)
    return entree.statut
