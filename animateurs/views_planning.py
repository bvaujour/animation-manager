"""API du planning et des affectations."""

import datetime
import json

from django.db import transaction
from django.db.models import Prefetch, Q
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_time
from django.views.decorators.http import require_http_methods, require_POST

from .access import est_direction, resoudre_portail_consulte
from .models import (
    Affectation,
    AccueilCentre,
    Animateur,
    Centre,
    Evenement,
    Formation,
    HistoriqueStatutAnimateur,
    HoraireAffectationJour,
    PublicationPlanning,
    Qualification,
    ModalitePeriscolaire,
    FonctionOperationnelle,
    ResponsabiliteOperationnelle,
    TypeAccueil,
)
from .services.affectations import (
    creer_affectation,
    creer_ou_deplacer_affectation_flottante,
    modifier_affectation,
    supprimer_jour_affectation,
)
from .services.dates import parse_to_aware_datetime
from .services.flottants import est_groupe_flottants
from .services.serializers import affectation_to_event
from .services.responsabilites import (
    motif_ineligibilite_responsabilite, responsabilite_correspond_affectation,
)

# ---------------------------------------------------------------------------
# API - Planning (lecture des groupes + écriture individuelle)
# ---------------------------------------------------------------------------


def _lundi_semaine(date):
    return date - datetime.timedelta(days=date.weekday())


def _responsabilite_payload(item):
    return {
        "id": item.id,
        "animateur_id": item.animateur_id,
        "animateur_nom": f"{item.animateur.prenom} {item.animateur.nom}",
        "fonction_id": item.fonction_id,
        "fonction_code": item.fonction.code,
        "fonction_nom": item.fonction.nom,
        "debut": item.debut.isoformat(),
        "fin": item.fin.isoformat(),
        "perimetre": item.perimetre,
        "affectation_id": item.affectation_source_id,
        "evenement_id": item.evenement_id,
        "accueil_centre_id": item.accueil_centre_id,
        "centre_id": item.centre_id,
        "bloque_affectation_animation": item.bloque_affectation_animation,
        "fournit_temps_travail": item.fournit_temps_travail,
        "compte_dans_encadrement": item.compte_dans_encadrement,
        "compte_dans_quotas_qualification": item.compte_dans_quotas_qualification,
    }


def _responsabilite_to_event(item):
    """Présence autonome publiée, sans fabriquer d'Affectation en base."""
    return {
        "id": f"responsabilite-{item.id}",
        "title": f"{item.animateur.prenom} {item.animateur.nom} · {item.fonction.nom}",
        "start": item.debut.isoformat(),
        "end": item.fin.isoformat(),
        "allDay": False,
        "extendedProps": {
            "type_affichage": "responsabilite_autonome",
            "animateur_id": item.animateur_id,
            "animateur_nom": f"{item.animateur.prenom} {item.animateur.nom}",
            "fonction_nom": item.fonction.nom,
            "centre_id": item.centre_id or getattr(item.accueil_centre, "centre_id", None),
        },
    }


def _booleen_payload(payload, nom, default=False):
    valeur = payload.get(nom, default)
    if valeur not in (True, False):
        raise ValueError
    return valeur


def _contexte_planning(request, payload=None, *, exiger_modalite=False):
    payload = payload or {}
    code = str(
        payload.get("type_accueil")
        or request.GET.get("type_accueil")
        or request.session.get("type_accueil", "")
    ).strip()
    if code == TypeAccueil.MERCREDIS:
        code = TypeAccueil.PERISCOLAIRE
    type_accueil = None
    if code in (TypeAccueil.VACANCES, TypeAccueil.PERISCOLAIRE):
        type_accueil = TypeAccueil.objects.filter(code=code, actif=True).first()

    code_modalite = str(
        payload.get("modalite_periscolaire")
        or request.GET.get("modalite_periscolaire")
        or ""
    ).strip()
    modalite = None
    if code_modalite:
        modalite = ModalitePeriscolaire.objects.filter(code=code_modalite, actif=True).first()
        if modalite is None:
            raise ValueError("Créneau périscolaire invalide.")
    if exiger_modalite and type_accueil and type_accueil.code == TypeAccueil.PERISCOLAIRE and modalite is None:
        raise ValueError("Choisissez un créneau périscolaire avant de modifier le planning.")
    if type_accueil is None or type_accueil.code != TypeAccueil.PERISCOLAIRE:
        modalite = None
    return type_accueil, modalite


@require_http_methods(["GET", "POST"])
def api_publication_planning(request):
    """Consulte ou modifie la publication de la semaine affichée."""
    valeur = request.GET.get("date") if request.method == "GET" else None
    if request.method == "POST":
        try:
            payload = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            return JsonResponse({"error": "JSON invalide."}, status=400)
        valeur = payload.get("date")
    date_reference = parse_date(str(valeur or ""))
    if date_reference is None:
        return JsonResponse({"error": "Date invalide."}, status=400)
    lundi = _lundi_semaine(date_reference)
    publication, _ = PublicationPlanning.objects.get_or_create(semaine_debut=lundi)
    if request.method == "POST":
        publication.publie = bool(payload.get("publie"))
        publication.save(update_fields=["publie", "date_modification"])
    return JsonResponse({"semaine_debut": lundi.isoformat(), "publie": publication.publie})


def api_planning(request):
    """Renvoie les affectations au format FullCalendar.

    FullCalendar envoie automatiquement `start` et `end` dans la requête.
    On filtre donc côté serveur pour ne renvoyer que la période affichée :
    cela évite de recharger inutilement tout l'historique et réduit les
    risques d'affichage incohérent après un déplacement/suppression.
    """

    centre_id = request.GET.get("centre_id")
    evenement_id = request.GET.get("evenement_id")
    start = request.GET.get("start")
    end = request.GET.get("end")

    animateur_portail, apercu_portail = resoudre_portail_consulte(request)
    portail_personnel = not est_direction(request.user) or apercu_portail

    responsabilites_personnelles = ResponsabiliteOperationnelle.objects.none()
    if portail_personnel:
        date_reference = None
        try:
            if start:
                date_reference = parse_to_aware_datetime(start).date()
        except ValueError:
            return JsonResponse({"error": "Paramètre start invalide."}, status=400)
        if date_reference is not None:
            lundi = _lundi_semaine(date_reference)
            if not PublicationPlanning.objects.filter(semaine_debut=lundi, publie=True).exists():
                return JsonResponse([], safe=False)

    qualifications_statuts = Qualification.objects.select_related("statut").only(
        "id", "nom", "icone", "est_statut", "statut_id",
        "couleur_mode", "couleur_personnalisee",
        "statut__id", "statut__nom", "statut__est_statut",
        "statut__couleur_mode", "statut__couleur_personnalisee",
    )
    affectations = (
        Affectation.objects.select_related("animateur", "centre", "evenement", "evenement__groupe", "type_accueil", "modalite_periscolaire")
        .prefetch_related(
            "horaires_journaliers",
            Prefetch("animateur__qualifications", queryset=qualifications_statuts),
            Prefetch(
                "animateur__formations",
                queryset=Formation.objects.filter(
                    statut__in=(Formation.STATUT_PREVUE, Formation.STATUT_EN_COURS)
                ).only("id", "intitule", "date_debut", "date_fin", "statut"),
                to_attr="_planning_formations",
            ),
        )
    )

    try:
        type_accueil, modalite = _contexte_planning(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    if type_accueil is not None:
        if type_accueil.code == TypeAccueil.PERISCOLAIRE:
            # Compatibilité avec les affectations créées avant le rattachement
            # explicite au TypeAccueil : une ancienne ligne portant déjà une
            # modalité périscolaire reste considérée comme périscolaire.
            affectations = affectations.filter(
                Q(type_accueil=type_accueil)
                | Q(type_accueil__isnull=True, modalite_periscolaire__isnull=False)
            )
        else:
            # Les anciennes affectations journalières sans type ni modalité
            # appartiennent au fonctionnement Vacances historique.
            affectations = affectations.filter(
                Q(type_accueil=type_accueil)
                | Q(type_accueil__isnull=True, modalite_periscolaire__isnull=True)
            ).filter(modalite_periscolaire__isnull=True)
    if modalite is not None:
        affectations = affectations.filter(modalite_periscolaire=modalite)

    if portail_personnel:
        if animateur_portail is None:
            return JsonResponse([], safe=False)
        affectations_personnelles = animateur_portail.affectations.all()
        responsabilites_personnelles = ResponsabiliteOperationnelle.objects.filter(
            animateur=animateur_portail, fournit_temps_travail=True
        ).select_related("animateur", "fonction", "centre", "accueil_centre")
        if start and end:
            try:
                debut_personnel = parse_to_aware_datetime(start)
                fin_personnelle = parse_to_aware_datetime(end)
                affectations_personnelles = affectations_personnelles.filter(
                    debut__lt=fin_personnelle,
                    fin__gt=debut_personnel,
                )
                responsabilites_personnelles = responsabilites_personnelles.filter(
                    debut__lt=fin_personnelle, fin__gt=debut_personnel
                )
            except ValueError:
                return JsonResponse({"error": "Paramètres start/end invalides."}, status=400)
        centre_ids = set(affectations_personnelles.values_list("centre_id", flat=True))
        centre_ids.update(responsabilites_personnelles.values_list("centre_id", flat=True))
        centre_ids.update(responsabilites_personnelles.values_list("accueil_centre__centre_id", flat=True))
        centre_ids.discard(None)
        affectations = affectations.filter(centre_id__in=centre_ids)

    if evenement_id:
        affectations = affectations.filter(evenement_id=evenement_id)
    elif centre_id:
        affectations = affectations.filter(centre_id=centre_id)

    if start and end:
        try:
            debut = parse_to_aware_datetime(start)
            fin = parse_to_aware_datetime(end)
            affectations = affectations.filter(debut__lt=fin, fin__gt=debut)
        except ValueError:
            return JsonResponse({"error": "Paramètres start/end invalides."}, status=400)

    date_fin_statuts = None
    if end:
        try:
            date_fin_statuts = parse_to_aware_datetime(end).date() - datetime.timedelta(days=1)
        except ValueError:
            pass
    affectations = affectations.prefetch_related(
        Prefetch(
            "animateur__historique_statuts",
            queryset=HistoriqueStatutAnimateur.objects.select_related("statut")
            .filter(**({"date_effet__lte": date_fin_statuts} if date_fin_statuts else {}))
            .order_by("-date_effet", "-id"),
            to_attr="_historique_statuts_dates",
        )
    )

    affectations = list(affectations)
    responsabilites_liees = list(
        ResponsabiliteOperationnelle.objects.filter(
            Q(affectation_source_id__in=[item.id for item in affectations])
            | Q(
                fournit_temps_travail=False,
                evenement_id__in=[item.evenement_id for item in affectations],
                animateur_id__in=[item.animateur_id for item in affectations],
            )
        ).select_related("fonction").order_by("id")
    ) if affectations else []
    for affectation in affectations:
        affectation._responsabilites_planning = [
            item for item in responsabilites_liees
            if responsabilite_correspond_affectation(item, affectation)
        ][:1]
    events = [affectation_to_event(a) for a in affectations]
    if portail_personnel:
        if centre_id:
            responsabilites_personnelles = responsabilites_personnelles.filter(
                Q(centre_id=centre_id) | Q(accueil_centre__centre_id=centre_id)
            )
        # Une responsabilité superposée à une présence classique enrichit le
        # métier, mais ne crée jamais une seconde présence dans le planning.
        for item in responsabilites_personnelles:
            deja_presente = any(
                affectation.animateur_id == item.animateur_id
                and affectation.debut < item.fin and affectation.fin > item.debut
                for affectation in affectations
            )
            if not deja_presente:
                events.append(_responsabilite_to_event(item))

    return JsonResponse(events, safe=False)


@require_POST
def api_affectation_create(request):
    """Crée une affectation (glisser-déposer ou clic sur un jour dans le
    planning). Passe par _valider_affectation() pour refuser les doublons
    et les jours hors disponibilité."""

    try:
        payload = json.loads(request.body)

        animateur = Animateur.objects.get(pk=payload["animateur_id"])
        evenement = None
        evenement_id = payload.get("evenement_id")
        centre_id = payload.get("centre_id")

        if evenement_id is not None:
            evenement = Evenement.objects.select_related("centre", "groupe").get(pk=evenement_id)
            centre = evenement.centre
            if centre_id is not None and int(centre_id) != centre.id:
                return JsonResponse(
                    {"error": "Le groupe sélectionné n'appartient pas à ce centre."},
                    status=400,
                )
        elif centre_id is not None:
            centre = Centre.objects.get(pk=centre_id)
        else:
            return JsonResponse({"error": "Un groupe ou un centre doit être indiqué."}, status=400)

        debut = parse_to_aware_datetime(payload["debut"])
        # Si "fin" n'est pas fourni, on suppose une affectation d'un seul
        # jour. ATTENTION : la convention "allDay" de FullCalendar veut une
        # borne de fin EXCLUSIVE, donc une journée = debut + 1 jour. Mettre
        # fin = debut donnerait un groupe de durée nulle (start == end)
        # qui ne s'affiche pas dans le calendrier.
        fin = parse_to_aware_datetime(payload["fin"]) if payload.get("fin") else debut + datetime.timedelta(days=1)
        type_accueil, modalite = _contexte_planning(request, payload, exiger_modalite=True)

    except (Animateur.DoesNotExist, Centre.DoesNotExist, Evenement.DoesNotExist):
        return JsonResponse({"error": "Animateur, centre ou groupe introuvable."}, status=404)
    except (KeyError, ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Requête invalide."}, status=400)

    try:
        type_demande = payload.get("type_affectation", "groupe")
        if type_demande == "flottant":
            affectation, creation = creer_ou_deplacer_affectation_flottante(
                animateur=animateur,
                centre=centre,
                debut=debut,
                fin=fin,
                autoriser_formation=payload.get("forcer_formation") is True,
                type_accueil=type_accueil,
                modalite_periscolaire=modalite,
            )
            return JsonResponse(
                affectation_to_event(affectation),
                status=201 if creation else 200,
            )
        if type_demande != "groupe":
            return JsonResponse({"error": "Type d’affectation invalide."}, status=400)

        affectation = creer_affectation(
            animateur=animateur,
            centre=centre,
            evenement=evenement,
            debut=debut,
            fin=fin,
            autoriser_formation=payload.get("forcer_formation") is True,
            type_accueil=type_accueil,
            modalite_periscolaire=modalite,
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=409)

    return JsonResponse(affectation_to_event(affectation), status=201)


@require_http_methods(["PATCH", "DELETE"])
def api_affectation_detail(request, affectation_id):
    """PATCH : déplacement ou redimensionnement d'une affectation existante
    dans le calendrier (revalidée comme à la création).
    DELETE : suppression d'une affectation (clic sur le groupe)."""

    try:
        affectation = Affectation.objects.select_related("type_accueil", "modalite_periscolaire").get(pk=affectation_id)
    except Affectation.DoesNotExist:
        return JsonResponse({"error": "Affectation introuvable."}, status=404)

    if request.method == "DELETE":
        jour = parse_date(request.GET.get("date", "")) if request.GET.get("date") else None
        if request.GET.get("date") and jour is None:
            return JsonResponse({"error": "Date invalide."}, status=400)
        try:
            if jour:
                supprimer_jour_affectation(affectation, jour)
            else:
                affectation.delete()
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        return JsonResponse({"ok": True})

    try:
        payload = json.loads(request.body)

        if "horaires" in payload:
            horaires = payload["horaires"]
            if not isinstance(horaires, list):
                raise ValueError
            debut_jour = timezone.localtime(affectation.debut).date()
            fin_jour = timezone.localtime(affectation.fin).date()
            normalises = []
            for item in horaires:
                if not isinstance(item, dict):
                    raise ValueError
                jour = parse_date(item.get("date", ""))
                arrivee = parse_time(item.get("heure_arrivee", ""))
                depart = parse_time(item.get("heure_depart", ""))
                if not jour or not arrivee or not depart or depart <= arrivee or not (debut_jour <= jour < fin_jour):
                    raise ValueError
                normalises.append((jour, arrivee, depart))
            with transaction.atomic():
                affectation.horaires_journaliers.exclude(date__in=[item[0] for item in normalises]).delete()
                for jour, arrivee, depart in normalises:
                    HoraireAffectationJour.objects.update_or_create(
                        affectation=affectation,
                        date=jour,
                        defaults={"heure_arrivee": arrivee, "heure_depart": depart},
                    )
            # L'affectation de cette vue n'est pas toujours chargée avec
            # prefetch_related : le cache peut donc ne pas exister du tout.
            getattr(affectation, "_prefetched_objects_cache", {}).pop("horaires_journaliers", None)
            return JsonResponse(affectation_to_event(affectation))

        debut = parse_to_aware_datetime(payload["debut"]) if "debut" in payload else affectation.debut
        fin = parse_to_aware_datetime(payload["fin"]) if "fin" in payload else affectation.fin

        nouvelle_evenement = None
        nouveau_centre = None
        if "evenement_id" in payload:
            nouvelle_evenement = Evenement.objects.select_related("centre", "groupe").get(pk=payload["evenement_id"])
            if est_groupe_flottants(nouvelle_evenement) and payload.get("type_affectation") != "flottant":
                return JsonResponse({"error": "Groupe introuvable."}, status=404)
            if "centre_id" in payload and int(payload["centre_id"]) != nouvelle_evenement.centre_id:
                return JsonResponse(
                    {"error": "Le groupe sélectionné n'appartient pas à ce centre."},
                    status=400,
                )
        elif "centre_id" in payload:
            nouveau_centre = Centre.objects.get(pk=payload["centre_id"])
        type_accueil, modalite = _contexte_planning(request, payload, exiger_modalite=False)

    except (Centre.DoesNotExist, Evenement.DoesNotExist):
        return JsonResponse({"error": "Centre ou groupe introuvable."}, status=404)
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Requête invalide."}, status=400)

    try:
        affectation = modifier_affectation(
            affectation,
            debut=debut,
            fin=fin,
            centre=nouveau_centre,
            evenement=nouvelle_evenement,
            type_affectation=payload.get("type_affectation") if "type_affectation" in payload else None,
            autoriser_formation=payload.get("forcer_formation") is True,
            type_accueil=type_accueil,
            modalite_periscolaire=modalite,
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=409)

    return JsonResponse(affectation_to_event(affectation))


@require_http_methods(["GET", "POST"])
def api_responsabilites_operationnelles(request):
    """Liste ou crée la couche de responsabilités, sans écrire d'Affectation."""

    if request.method == "GET":
        queryset = ResponsabiliteOperationnelle.objects.select_related(
            "animateur", "fonction", "evenement", "accueil_centre", "centre"
        )
        try:
            if request.GET.get("start") and request.GET.get("end"):
                debut = parse_to_aware_datetime(request.GET["start"])
                fin = parse_to_aware_datetime(request.GET["end"])
                queryset = queryset.filter(debut__lt=fin, fin__gt=debut)
            if request.GET.get("centre_id"):
                centre_id = int(request.GET["centre_id"])
                queryset = queryset.filter(
                    Q(centre_id=centre_id)
                    | Q(accueil_centre__centre_id=centre_id)
                    | Q(evenement__centre_id=centre_id)
                )
            if request.GET.get("affectation_id"):
                queryset = queryset.filter(affectation_source_id=int(request.GET["affectation_id"]))
        except (TypeError, ValueError):
            return JsonResponse({"error": "Filtres invalides."}, status=400)
        return JsonResponse([_responsabilite_payload(item) for item in queryset], safe=False)

    try:
        payload = json.loads(request.body)
        if payload.get("fonction_id"):
            fonction = FonctionOperationnelle.objects.get(pk=int(payload["fonction_id"]), active=True)
        else:
            fonction = FonctionOperationnelle.objects.get(code=payload["fonction_code"], active=True)
        affectation = None
        if payload.get("affectation_id"):
            affectation = Affectation.objects.select_related("evenement").get(
                pk=int(payload["affectation_id"])
            )
            item = ResponsabiliteOperationnelle(
                animateur=affectation.animateur,
                fonction=fonction,
                debut=affectation.debut,
                fin=affectation.fin,
                perimetre=ResponsabiliteOperationnelle.PERIMETRE_GROUPE,
                affectation_source_id=affectation.id,
                evenement=affectation.evenement,
                fournit_temps_travail=False,
                bloque_affectation_animation=False,
                compte_dans_encadrement=False,
                compte_dans_quotas_qualification=False,
            )
            motif = motif_ineligibilite_responsabilite(
                affectation.animateur, fonction, affectation.debut.date()
            )
            if motif:
                raise ValidationError(motif)
            with transaction.atomic():
                ResponsabiliteOperationnelle.objects.filter(
                    affectation_source_id=affectation.id
                ).delete()
                item.save()
        else:
            animateur = Animateur.objects.get(pk=int(payload["animateur_id"]))
            perimetre = payload["perimetre"]
            item = ResponsabiliteOperationnelle(
                animateur=animateur,
                fonction=fonction,
                debut=parse_to_aware_datetime(payload["debut"]),
                fin=parse_to_aware_datetime(payload["fin"]),
                perimetre=perimetre,
                bloque_affectation_animation=_booleen_payload(
                    payload, "bloque_affectation_animation", True
                ),
                compte_dans_encadrement=_booleen_payload(
                    payload, "compte_dans_encadrement"
                ),
                compte_dans_quotas_qualification=_booleen_payload(
                    payload, "compte_dans_quotas_qualification"
                ),
            )
            motif = motif_ineligibilite_responsabilite(
                animateur, fonction, item.debut.date()
            )
            if motif:
                raise ValidationError(motif)
            if perimetre == ResponsabiliteOperationnelle.PERIMETRE_ACCUEIL:
                item.accueil_centre = AccueilCentre.objects.get(pk=int(payload["accueil_centre_id"]))
            elif perimetre == ResponsabiliteOperationnelle.PERIMETRE_SITE:
                item.centre = Centre.objects.get(pk=int(payload["centre_id"]))
            elif perimetre == ResponsabiliteOperationnelle.PERIMETRE_GROUPE:
                item.evenement = Evenement.objects.get(pk=int(payload["evenement_id"]))
            else:
                raise ValueError
            item.save()
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return JsonResponse({"error": "Responsabilité invalide."}, status=400)
    except (Animateur.DoesNotExist, FonctionOperationnelle.DoesNotExist,
            AccueilCentre.DoesNotExist, Centre.DoesNotExist, Evenement.DoesNotExist,
            Affectation.DoesNotExist):
        return JsonResponse({"error": "Contexte de responsabilité introuvable."}, status=404)
    except ValidationError as exc:
        return JsonResponse({"error": " ".join(exc.messages)}, status=400)
    return JsonResponse(_responsabilite_payload(item), status=201)


@require_http_methods(["PATCH", "DELETE"])
def api_responsabilite_operationnelle_detail(request, responsabilite_id):
    try:
        item = ResponsabiliteOperationnelle.objects.select_related(
            "animateur", "fonction"
        ).get(pk=responsabilite_id)
    except ResponsabiliteOperationnelle.DoesNotExist:
        return JsonResponse({"error": "Responsabilité introuvable."}, status=404)
    if request.method == "DELETE":
        item.delete()
        return JsonResponse({"ok": True})
    try:
        payload = json.loads(request.body)
        if "fonction_id" in payload:
            item.fonction = FonctionOperationnelle.objects.get(
                pk=int(payload["fonction_id"]), active=True
            )
        elif "fonction_code" in payload:
            item.fonction = FonctionOperationnelle.objects.get(
                code=payload["fonction_code"], active=True
            )
        if item.fournit_temps_travail:
            if "debut" in payload:
                item.debut = parse_to_aware_datetime(payload["debut"])
            if "fin" in payload:
                item.fin = parse_to_aware_datetime(payload["fin"])
            for nom in (
                "bloque_affectation_animation", "compte_dans_encadrement",
                "compte_dans_quotas_qualification",
            ):
                if nom in payload:
                    setattr(item, nom, _booleen_payload(payload, nom))
        motif = motif_ineligibilite_responsabilite(item.animateur, item.fonction, item.debut.date())
        if motif:
            raise ValidationError(motif)
        item.save()
    except (TypeError, ValueError, json.JSONDecodeError, FonctionOperationnelle.DoesNotExist):
        return JsonResponse({"error": "Responsabilité invalide."}, status=400)
    except ValidationError as exc:
        return JsonResponse({"error": " ".join(exc.messages)}, status=400)
    return JsonResponse(_responsabilite_payload(item))


@require_POST
def api_horaires_affectations_groupe(request, evenement_id):
    """Enregistre les horaires de chaque animateur du groupe sur la semaine."""
    try:
        evenement = Evenement.objects.select_related("groupe").get(pk=evenement_id)
        if est_groupe_flottants(evenement):
            raise Evenement.DoesNotExist
        payload = json.loads(request.body)
        horaires = payload.get("horaires")
        if not isinstance(horaires, list):
            raise ValueError

        normalises = []
        for item in horaires:
            if not isinstance(item, dict):
                raise ValueError
            affectation_id = int(item.get("affectation_id"))
            jour = parse_date(item.get("date", ""))
            arrivee = parse_time(item.get("heure_arrivee", ""))
            depart = parse_time(item.get("heure_depart", ""))
            if not jour or not arrivee or not depart or depart <= arrivee:
                raise ValueError
            normalises.append((affectation_id, jour, arrivee, depart))
    except Evenement.DoesNotExist:
        return JsonResponse({"error": "Groupe introuvable."}, status=404)
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Horaires invalides."}, status=400)

    affectations = {
        affectation.id: affectation
        for affectation in Affectation.objects.filter(
            evenement=evenement,
            id__in=[item[0] for item in normalises],
        )
    }
    if len(affectations) != len({item[0] for item in normalises}):
        return JsonResponse({"error": "Une affectation ne correspond pas à ce groupe."}, status=400)
    for affectation_id, jour, _, _ in normalises:
        affectation = affectations[affectation_id]
        debut_jour = timezone.localtime(affectation.debut).date()
        fin_jour = timezone.localtime(affectation.fin).date()
        if not debut_jour <= jour < fin_jour:
            return JsonResponse({"error": "La date est hors de l’affectation."}, status=400)

    nombre = 0
    with transaction.atomic():
        for affectation_id, jour, arrivee, depart in normalises:
            affectation = affectations[affectation_id]
            HoraireAffectationJour.objects.update_or_create(
                affectation=affectation,
                date=jour,
                defaults={"heure_arrivee": arrivee, "heure_depart": depart},
            )
            nombre += 1

    return JsonResponse({"ok": True, "nombre": nombre})


@require_http_methods(["DELETE"])
def api_planning_plage(request):
    """Supprime en une fois toutes les affectations (tous centres
    confondus) qui chevauchent une plage de dates donnée en query params
    (?debut=...&fin=...). C'est le bouton "Vider la semaine" du planning.

    Sécurité importante : on ne supprime JAMAIS de jours déjà passés,
    même si `debut` est antérieur à aujourd'hui — la borne de début
    réellement utilisée est toujours au plus tôt "maintenant". Ça évite
    qu'un vidage de semaine efface accidentellement l'historique de ce
    qui a déjà été travaillé.

    On renvoie le nombre de lignes supprimées pour que le message de
    confirmation côté front soit précis.
    """

    debut_str = request.GET.get("debut")
    fin_str = request.GET.get("fin")

    try:
        debut_demande = parse_to_aware_datetime(debut_str)
        fin = parse_to_aware_datetime(fin_str)
    except (TypeError, ValueError):
        return JsonResponse({"error": "Paramètres debut/fin invalides."}, status=400)

    # Pour le bouton "Vider la semaine", on vide vraiment toute la
    # semaine affichée, même si certains jours sont déjà passés.
    # Sinon l'interface peut garder des affectations visibles et donner
    # l'impression que le calendrier n'a pas été remis à zéro.
    debut = debut_demande

    if debut >= fin:
        return JsonResponse({"error": "La date de début doit être avant la date de fin."}, status=400)

    # .delete() sur un queryset supprime tout en une seule requête SQL et
    # renvoie (nombre_total_supprime, détail_par_modèle).
    nb_supprimees, _detail = Affectation.objects.filter(
        debut__lt=fin,
        fin__gt=debut,
    ).delete()

    return JsonResponse({"supprimees": nb_supprimees})


@require_POST
def api_planning_auto(request):
    """Endpoint HTTP du remplissage automatique.

    La logique métier est dans animateurs.services.planning_solver pour
    garder ce fichier concentré sur les entrées/sorties HTTP.
    """

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Requête invalide."}, status=400)

    from .services.planning_solver import generer_planning_auto

    data, status = generer_planning_auto(payload)
    return JsonResponse(data, status=status)
