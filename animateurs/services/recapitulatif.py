"""Synthèse des jours planifiés et de la paie par animateur et par lieu."""

from __future__ import annotations

import datetime
from collections import defaultdict
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape as escape_xml

from django.utils import timezone
from django.utils.formats import date_format

from animateurs.models import Affectation, PeriodeScolaire, ResponsabiliteOperationnelle
from animateurs.services.flottants import est_groupe_flottants
from animateurs.services.temps_travail import (
    activites_temps_travail_pour_periodes,
    comptabiliser_jours_complementaires,
)


def _jours_entre(debut: datetime.date, fin_exclusive: datetime.date):
    """Itère de ``debut`` inclus à ``fin_exclusive`` exclu."""

    jour = debut
    while jour < fin_exclusive:
        yield jour
        jour += datetime.timedelta(days=1)


def _montant(jours: int, paie_jour):
    """Calcule un montant sérialisable, ou ``None`` si le tarif manque."""

    if paie_jour is None:
        return None
    return str((Decimal(jours) * paie_jour).quantize(Decimal("0.01")))


def _nombre_json(nombre):
    """Conserve des entiers lisibles tout en autorisant les demi-journées."""

    valeur = Decimal(nombre)
    return int(valeur) if valeur == valeur.to_integral_value() else float(valeur)


def generer_recapitulatif(debut, fin, jours_selectionnes=None, periode_ids=None):
    """Retourne les jours et la paie par animateur, ventilés par centre.

    ``debut`` est inclus et ``fin`` est exclusif. Une même date ne compte
    qu'une fois par animateur et par centre, même si plusieurs groupes du même
    centre lui sont affectés ce jour-là. Le total animateur compte également
    chaque date une seule fois.
    """

    debut_date = debut.date()
    fin_date = fin.date()
    jours_autorises = set(_jours_entre(debut_date, fin_date))
    if jours_selectionnes is not None:
        jours_autorises &= set(jours_selectionnes)

    affectations = (
        Affectation.objects.select_related(
            "animateur",
            "centre",
            "evenement",
            "evenement__accueil_centre",
            "evenement__accueil_centre__type_accueil",
            "type_accueil",
        )
        .prefetch_related("evenement__types_accueil")
        .filter(debut__lt=fin, fin__gt=debut)
        .order_by("animateur__nom", "animateur__prenom", "debut")
    )

    jours_par_animateur = defaultdict(set)
    jours_par_animateur_accueil = defaultdict(lambda: defaultdict(set))
    details_par_animateur = defaultdict(lambda: defaultdict(dict))
    animateurs = {}
    accueils = {}

    for affectation in affectations:
        animateur = affectation.animateur
        centre = affectation.centre
        type_accueil = affectation.type_accueil
        if type_accueil is None:
            # Les anciennes affectations ne portaient pas toujours le type
            # d'accueil. On le récupère uniquement si le groupe n'en possède
            # qu'un seul, afin de ventiler l'historique sans inventer de
            # contexte lorsqu'un groupe sert à la fois Vacances et Périscolaire.
            types_evenement = list(affectation.evenement.types_accueil.all())
            if len(types_evenement) == 1:
                type_accueil = types_evenement[0]
        code_type = type_accueil.code if type_accueil else ""
        accueil_centre = affectation.evenement.accueil_centre
        if (
            accueil_centre is not None
            and type_accueil is not None
            and accueil_centre.type_accueil_id != type_accueil.id
        ):
            # Une ancienne affectation incohérente ne doit pas être ventilée
            # sous le mauvais accueil. On conserve alors le repli historique
            # Centre + Type d'accueil.
            accueil_centre = None
        cle_ventilation = (
            f"accueil:{accueil_centre.id}"
            if accueil_centre is not None
            else f"type:{code_type}"
        )
        cle_accueil = (centre.id, cle_ventilation)
        animateurs[animateur.id] = animateur
        accueil = {
            "id": centre.id,
            "nom": centre.nom,
            "code": centre.code,
            "couleur": centre.couleur,
            "ordre": centre.ordre,
            "ordre_type": type_accueil.ordre if type_accueil else -1,
        }
        if type_accueil is not None:
            libelle = (
                accueil_centre.libelle_analytique
                if accueil_centre is not None
                else f"{centre.code} — {type_accueil.nom}"
            )
            accueil.update({
                "ventilation_id": (
                    f"{centre.id}:accueil:{accueil_centre.id}"
                    if accueil_centre is not None
                    else f"{centre.id}:{type_accueil.code}"
                ),
                "libelle": libelle,
                "type_accueil_code": type_accueil.code,
                "type_accueil_nom": type_accueil.nom,
                "accueil_centre_id": accueil_centre.id if accueil_centre is not None else None,
                "accueil_nom": accueil_centre.nom_affichage if accueil_centre is not None else type_accueil.nom,
                "cle_ventilation": cle_ventilation,
            })
        else:
            accueil["cle_ventilation"] = cle_ventilation
        accueils[cle_accueil] = accueil

        debut_affectation = max(timezone.localtime(affectation.debut).date(), debut_date)
        fin_affectation = min(timezone.localtime(affectation.fin).date(), fin_date)
        for jour in _jours_entre(debut_affectation, fin_affectation):
            if jour not in jours_autorises:
                continue
            jours_par_animateur[animateur.id].add(jour)
            jours_par_animateur_accueil[animateur.id][cle_accueil].add(jour)
            detail = {
                "id": centre.id,
                "nom": centre.nom,
                "code": centre.code,
                "couleur": centre.couleur,
                "groupe": "Animateur mixte" if est_groupe_flottants(affectation.evenement) else affectation.evenement.nom,
            }
            if type_accueil is not None:
                detail.update({
                    "ventilation_id": accueil["ventilation_id"],
                    "libelle": accueil["libelle"],
                    "type_accueil_code": type_accueil.code,
                    "type_accueil_nom": type_accueil.nom,
                    "accueil_centre_id": accueil.get("accueil_centre_id"),
                    "accueil_nom": accueil.get("accueil_nom"),
                })
            details_par_animateur[animateur.id][jour][cle_accueil] = detail

    responsabilites = (
        ResponsabiliteOperationnelle.objects.filter(
            fournit_temps_travail=True, debut__lt=fin, fin__gt=debut
        )
        .select_related(
            "animateur", "fonction", "centre", "accueil_centre",
            "accueil_centre__centre", "accueil_centre__type_accueil",
            "evenement", "evenement__centre", "evenement__accueil_centre",
            "evenement__accueil_centre__type_accueil",
        )
    )
    for responsabilite in responsabilites:
        accueil_centre = responsabilite.accueil_centre
        if responsabilite.perimetre == ResponsabiliteOperationnelle.PERIMETRE_GROUPE:
            centre = responsabilite.evenement.centre
            accueil_centre = responsabilite.evenement.accueil_centre
        elif accueil_centre is not None:
            centre = accueil_centre.centre
        else:
            centre = responsabilite.centre
        type_accueil = accueil_centre.type_accueil if accueil_centre is not None else None
        code_type = type_accueil.code if type_accueil else ""
        cle_ventilation = f"accueil:{accueil_centre.id}" if accueil_centre else f"type:{code_type}"
        cle_accueil = (centre.id, cle_ventilation)
        animateur = responsabilite.animateur
        animateurs[animateur.id] = animateur
        accueil = {
            "id": centre.id, "nom": centre.nom, "code": centre.code,
            "couleur": centre.couleur, "ordre": centre.ordre,
            "ordre_type": type_accueil.ordre if type_accueil else -1,
            "cle_ventilation": cle_ventilation,
        }
        if type_accueil:
            accueil.update({
                "ventilation_id": f"{centre.id}:accueil:{accueil_centre.id}",
                "libelle": accueil_centre.libelle_analytique,
                "type_accueil_code": type_accueil.code,
                "type_accueil_nom": type_accueil.nom,
                "accueil_centre_id": accueil_centre.id,
                "accueil_nom": accueil_centre.nom_affichage,
            })
        accueils[cle_accueil] = accueil
        premier = max(timezone.localtime(responsabilite.debut).date(), debut_date)
        dernier = min(
            timezone.localtime(responsabilite.fin - datetime.timedelta(microseconds=1)).date()
            + datetime.timedelta(days=1),
            fin_date,
        )
        for jour in _jours_entre(premier, dernier):
            if jour not in jours_autorises:
                continue
            jours_par_animateur[animateur.id].add(jour)
            jours_par_animateur_accueil[animateur.id][cle_accueil].add(jour)
            detail = {
                "id": centre.id, "nom": centre.nom, "code": centre.code,
                "couleur": centre.couleur, "groupe": responsabilite.fonction.nom,
            }
            if type_accueil:
                detail.update({
                    "ventilation_id": accueil["ventilation_id"], "libelle": accueil["libelle"],
                    "type_accueil_code": type_accueil.code, "type_accueil_nom": type_accueil.nom,
                    "accueil_centre_id": accueil_centre.id, "accueil_nom": accueil_centre.nom_affichage,
                })
            details_par_animateur[animateur.id][jour].setdefault(cle_accueil, detail)

    centres_tries = sorted(
        accueils.values(),
        key=lambda centre: (
            centre["ordre"],
            centre["nom"].casefold(),
            centre["ordre_type"],
            centre.get("libelle", centre.get("type_accueil_nom", "")).casefold(),
        ),
    )

    ids_periodes_selectionnees = {int(item) for item in (periode_ids or [])}
    if ids_periodes_selectionnees:
        periodes_travail = PeriodeScolaire.objects.filter(pk__in=ids_periodes_selectionnees)
    else:
        periodes_travail = PeriodeScolaire.objects.filter(
            debut__lt=fin_date, fin__gte=debut_date
        )
    activites = activites_temps_travail_pour_periodes(
        periodes_travail,
        dates_selectionnees=jours_autorises,
    )
    # Les participations sont aussi une source de population : aucune
    # affectation n'est nécessaire pour une réunion ou une préparation saisie.
    for activite in activites:
        for participation in activite.participations_chargees:
            if participation.nombre_jours > 0:
                animateurs.setdefault(participation.animateur_id, participation.animateur)
    complements = comptabiliser_jours_complementaires(
        animateurs.keys(), jours_par_animateur, activites
    )

    lignes = []
    for animateur in animateurs.values():
        jours_totaux = jours_par_animateur[animateur.id]
        if not jours_totaux and not (
            complements[animateur.id]["reunion"] or complements[animateur.id]["preparation"]
        ):
            continue
        ventilation = []
        for centre in centres_tries:
            cle_accueil = (centre["id"], centre.get("cle_ventilation", "type:"))
            nombre_jours = len(jours_par_animateur_accueil[animateur.id][cle_accueil])
            ligne_ventilation = {
                "centre_id": centre["id"],
                "jours_travailles": nombre_jours,
                "paie": _montant(nombre_jours, animateur.paie_jour),
            }
            if centre.get("ventilation_id"):
                ligne_ventilation.update({
                    "ventilation_id": centre["ventilation_id"],
                    "type_accueil_code": centre["type_accueil_code"],
                    "type_accueil_nom": centre["type_accueil_nom"],
                    "accueil_centre_id": centre.get("accueil_centre_id"),
                    "accueil_nom": centre.get("accueil_nom"),
                })
            ventilation.append(ligne_ventilation)

        complement = complements[animateur.id]
        jours_reunion = complement["reunion"]
        jours_preparation = complement["preparation"]
        dates_reunions_comptabilisees = [
            jour.isoformat() for jour in sorted(complement["dates_reunions"])
        ]
        jours_affectation = Decimal(len(jours_totaux))
        total_jours = jours_affectation + jours_reunion + jours_preparation
        lignes.append({
            "id": animateur.id,
            "prenom": animateur.prenom,
            "nom": animateur.nom,
            "paie_jour": str(animateur.paie_jour) if animateur.paie_jour is not None else None,
            "jours_affectation": _nombre_json(jours_affectation),
            "jours_reunion": _nombre_json(jours_reunion),
            "jours_preparation": _nombre_json(jours_preparation),
            "dates_reunions_comptabilisees": dates_reunions_comptabilisees,
            "jours_travailles": _nombre_json(total_jours),
            "paie_totale": _montant(total_jours, animateur.paie_jour),
            "centres": ventilation,
            "jours": [
                {
                    "date": jour.isoformat(),
                    "lieux": list(details_par_animateur[animateur.id][jour].values()),
                }
                for jour in sorted(jours_totaux)
            ],
        })

    lignes.sort(key=lambda ligne: (ligne["nom"].casefold(), ligne["prenom"].casefold()))
    total_paie = sum(
        (Decimal(ligne["paie_totale"]) for ligne in lignes if ligne["paie_totale"] is not None),
        Decimal("0.00"),
    )

    return {
        "dates": [jour.isoformat() for jour in sorted(jours_autorises)],
        "centres": [
            {
                key: value
                for key, value in centre.items()
                if key not in {"ordre", "ordre_type", "cle_ventilation"}
            }
            for centre in centres_tries
        ],
        "animateurs": lignes,
        "total_jours": _nombre_json(sum((Decimal(str(ligne["jours_travailles"])) for ligne in lignes), Decimal("0"))),
        "total_paie_connue": str(total_paie.quantize(Decimal("0.01"))),
        "tarifs_manquants": sum(1 for ligne in lignes if ligne["paie_jour"] is None),
    }


def _euros_pdf(valeur):
    if valeur is None:
        return "Manquant"
    return f"{Decimal(valeur):,.2f} €".replace(",", " ").replace(".", ",")


def _primes_detail_affiche(animateur):
    """Formate la ventilation déjà calculée des primes pour un export PDF."""

    total = Decimal(str(animateur.get("montant_primes_preparees", "0") or "0"))
    par_type = {}
    for prime in animateur.get("attributions_primes", []):
        nom = prime.get("nom") or "Prime"
        montant = prime.get("montant_total")
        if montant is None:
            continue
        par_type[nom] = par_type.get(nom, Decimal("0.00")) + Decimal(str(montant))
    if not par_type:
        return _euros_pdf(total) if total else "—"
    details = [f"{nom} : {_euros_pdf(montant)}" for nom, montant in par_type.items()]
    details.append(f"Total primes : {_euros_pdf(total)}")
    return "\n".join(details)


ENTETES_PREPARATION_PAIE = [
    "Animateur", "Affectations", "Réunions", "Télétravail / préparation",
    "Total jours", "Base CEE", "CP CEE", "Salaire contractuel applicable",
    "Primes", "Total préparé",
]


def _total_prepare_affiche(animateur):
    if animateur.get("salaire_mensuel_a_calculer") or (
        animateur.get("montant_mensuel_calcul") is not None
        and animateur.get("salaire_mensuel_calcule") is not True
    ):
        return "À calculer"
    if animateur.get("total_prepare") is not None:
        if (
            animateur.get("paie_habituelle")
            and Decimal(animateur.get("total_prepare", "0")) == 0
        ):
            return "Paie habituelle"
        return _euros_pdf(animateur["total_prepare"])
    return "Incomplet" if animateur.get("etat_preparation") == "incomplet" else "—"


def _total_brut_pdf(animateur):
    montant = animateur.get("total_brut_a_payer")
    if animateur.get("paie_habituelle") and montant in (None, 0):
        return "Paie habituelle"
    return _euros_pdf(Decimal(str(montant))) if montant is not None else "À calculer"


def _taux_cee_pdf(animateur):
    if not animateur.get("cee_applicable"):
        return "—"
    taux = dict.fromkeys(
        _euros_pdf(detail["taux"]) for detail in animateur.get("details_cee", [])
        if detail.get("taux") is not None
    )
    return " / ".join(taux) or "—"


def _information_remuneration_mensuelle_pdf(animateur):
    """Présente les références déjà calculées, comme Info rémunération mensuelle."""
    informations = []
    for reference in animateur.get("remunerations_mensuelles", []):
        debut = datetime.date.fromisoformat(reference["date_debut"])
        fin = datetime.date.fromisoformat(reference["date_fin"])
        informations.append(
            date_format(debut, "F Y").capitalize()
            if (debut.year, debut.month) == (fin.year, fin.month)
            else f"{debut:%d/%m/%Y} → {fin:%d/%m/%Y}"
        )
        minimum = reference.get("minimum_calcule")
        retenu = reference.get("montant_retenu")
        if minimum is not None:
            informations.append(f"Minimum légal : {_euros_pdf(minimum)}")
        if minimum is None or retenu is None or Decimal(str(retenu)) != Decimal(str(minimum)):
            base = _euros_pdf(retenu) if retenu is not None else "—"
            informations.append(f"Base retenue : {base}")
    return "\n".join(informations) or "—"


def lignes_recapitulatif_paie(recap, *, pour_pdf=False):
    """Présente les données préparées ; conserve le format Excel existant."""
    entetes = list(ENTETES_PREPARATION_PAIE)
    if pour_pdf:
        entetes[7] = "Info rémunération mensuelle"
        entetes[-1] = "Total brut à payer"
    lignes = [entetes]
    animateurs = sorted(
        recap["animateurs"],
        key=lambda item: (item["nom"].casefold(), item["prenom"].casefold()),
    )
    for animateur in animateurs:
        lignes.append([
            f'{animateur["nom"]} {animateur["prenom"]}',
            str(animateur["jours_affectation"]), str(animateur["jours_reunion"]),
            str(animateur["jours_preparation"]), str(animateur["jours_travailles"]),
            _euros_pdf(animateur.get("base_cee", 0)),
            _euros_pdf(animateur.get("indemnite_cp_cee", 0)),
            _information_remuneration_mensuelle_pdf(animateur) if pour_pdf else (
                _euros_pdf(animateur.get("salaire_mensuel_reference"))
                if animateur.get("salaire_mensuel_reference") is not None else "—"
            ),
            _primes_detail_affiche(animateur) if pour_pdf else _euros_pdf(animateur.get("montant_primes_preparees", 0)),
            _total_brut_pdf(animateur) if pour_pdf else _total_prepare_affiche(animateur),
        ])
    total_mensuel = None
    if pour_pdf:
        # Additionner les montants finaux, sans filtrage sur les anciens états
        # ni recalcul de salaire, de CP ou de primes dans l'export.
        total_prepare_export = sum(
            (Decimal(str(item["total_brut_a_payer"])) for item in animateurs
             if item.get("total_brut_a_payer") is not None),
            Decimal("0"),
        )
    else:
        references_mensuelles = [
            item for item in animateurs if item.get("montant_mensuel_calcul") is not None
        ]
        total_mensuel = (
            sum((Decimal(item["base_mensuelle_reference"]) for item in references_mensuelles), Decimal("0"))
            if references_mensuelles
            and all(item.get("base_mensuelle_reference") is not None for item in references_mensuelles)
            else None
        )
        total_prepare_export = sum(
            (Decimal(item["total_prepare"]) for item in animateurs
             if item.get("total_prepare") is not None
             and _total_prepare_affiche(item) not in {"À calculer", "Paie habituelle", "Incomplet", "—"}),
            Decimal("0"),
        )
    lignes.append([
        "TOTAL",
        str(sum(Decimal(str(item["jours_affectation"])) for item in animateurs)),
        str(sum(Decimal(str(item["jours_reunion"])) for item in animateurs)),
        str(sum(Decimal(str(item["jours_preparation"])) for item in animateurs)),
        str(recap["total_jours"]),
        _euros_pdf(sum((Decimal(item.get("base_cee", "0")) for item in animateurs), Decimal("0"))),
        _euros_pdf(sum((Decimal(item.get("indemnite_cp_cee", "0")) for item in animateurs), Decimal("0"))),
        _euros_pdf(total_mensuel) if not pour_pdf and total_mensuel is not None else "—",
        _euros_pdf(recap.get("total_primes_preparees", 0)),
        _euros_pdf(total_prepare_export),
    ])
    return lignes


def _messages_alertes_paie(animateur):
    messages = []
    for alerte in animateur.get("alertes_paie", []):
        message = alerte["message"]
        if alerte.get("code") == "smic_manquant" or "Référence SMIC manquante au " in message:
            message = "Référence SMIC manquante pour cette période."
        if message not in messages:
            messages.append(message)
    return messages


def alertes_recapitulatif_paie(recap):
    """Expose uniquement les alertes utiles, sans répéter les montants du tableau."""
    resultat = []
    for item in sorted(
        recap["animateurs"],
        key=lambda ligne: (ligne["nom"].casefold(), ligne["prenom"].casefold()),
    ):
        messages = _messages_alertes_paie(item)
        if messages:
            resultat.append({
                "animateur": f'{item["nom"]} {item["prenom"]}',
                "messages": messages,
            })
    return resultat


PDF_CONTRACT_ROW_PALETTE = (
    "#ffffff", "#eee3f5", "#fff1cf", "#e0edf7", "#f5e1e6", "#e8f1d9", "#f1e9e0",
)
PDF_CONTRACT_PALETTE_INDEX = {"cee": 0, "cdd": 1, "apprentissage": 2, "permanent": 3}


def _contract_palette_index(type_contrat):
    value = str(type_contrat or "cee").lower()
    if value in PDF_CONTRACT_PALETTE_INDEX:
        return PDF_CONTRACT_PALETTE_INDEX[value]
    hash_value = 0
    for caractere in value:
        hash_value = ((hash_value << 5) - hash_value + ord(caractere)) & 0xFFFFFFFF
        if hash_value >= 0x80000000:
            hash_value -= 0x100000000
    return abs(hash_value) % len(PDF_CONTRACT_ROW_PALETTE)


def _contract_label_pdf(animateur):
    if not animateur.get("type_contrat") or animateur.get("type_contrat") == "cee":
        return "CEE"
    return (animateur.get("type_contrat_libelle") or animateur.get("type_contrat", "CEE")).replace(
        "Apprentissage / alternance", "Apprentissage"
    )


def _identite_pdf(animateur):
    identite = f'<b>{escape_xml(str(animateur["nom"]))}</b> {escape_xml(str(animateur["prenom"]))}'
    alertes = []
    for alerte in animateur.get("alertes_paie", []):
        message = alerte.get("message", "")
        if alerte.get("code") == "smic_manquant" or message.startswith("Référence SMIC manquante au "):
            message = "Référence SMIC manquante pour cette période."
        if any(item[0] == message for item in alertes):
            continue
        couleur = "#b42318" if alerte.get("niveau") == "incomplet" else "#9a5b00"
        alertes.append((message, couleur))
    if alertes:
        identite += "<br/>" + "<br/>".join(
            f'<font size="6" color="{couleur}">{escape_xml(message)}</font>'
            for message, couleur in alertes
        )
    return identite


def generer_recapitulatif_paie_pdf(recap, debut: datetime.date, fin: datetime.date) -> bytes:
    """Crée un PDF compact reprenant les totaux de paie de la sélection."""

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    output = BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=landscape(A4),
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=f"Récapitulatif de paie du {debut:%d/%m/%Y} au {fin:%d/%m/%Y}",
    )
    styles = getSampleStyleSheet()
    pdf_cell_style = ParagraphStyle(
        "RecapPaiePdfCell", parent=styles["Normal"], fontSize=6.5, leading=7.2,
    )
    pdf_header_style = ParagraphStyle(
        "RecapPaiePdfHeader", parent=styles["Normal"], fontSize=6.5, leading=7,
        textColor=colors.white, alignment=TA_CENTER,
    )
    titre = ParagraphStyle(
        "RecapPaieTitle",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=16,
        textColor=colors.HexColor("#1F6F54"),
        alignment=TA_CENTER,
        spaceAfter=5 * mm,
    )

    lignes_source = lignes_recapitulatif_paie(recap, pour_pdf=True)
    animateurs = sorted(
        recap["animateurs"],
        key=lambda item: (item["nom"].casefold(), item["prenom"].casefold()),
    )
    entetes_pdf = [
        "Animateur", "Contrat", "Affectations", "Réunions", "Télétravail /<br/>préparation",
        "Total jours", "Taux / jour", "Base CEE", "CP CEE", "Info rémunération<br/>mensuelle", "Primes", "Total brut à payer",
    ]
    lignes = [[Paragraph(item, pdf_header_style) for item in entetes_pdf]]
    for index, animateur in enumerate(animateurs, start=1):
        source = lignes_source[index]
        lignes.append([
            Paragraph(_identite_pdf(animateur), pdf_cell_style),
            Paragraph(escape_xml(_contract_label_pdf(animateur)), pdf_cell_style),
            *source[1:5],
            Paragraph(escape_xml(_taux_cee_pdf(animateur)), pdf_cell_style),
            *source[5:7],
            Paragraph(escape_xml(source[7]).replace("\n", "<br/>"), pdf_cell_style),
            *source[8:],
        ])
    total_source = lignes_source[-1]
    lignes.append([total_source[0], "", *total_source[1:5], "", *total_source[5:]])

    tableau = Table(
        lignes,
        colWidths=[39 * mm, 17 * mm, 14 * mm, 14 * mm, 23 * mm, 15 * mm, 21 * mm, 19 * mm, 17 * mm, 29 * mm, 18 * mm, 25 * mm],
        repeatRows=1,
    )
    style_tableau = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F6F54")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#E8F3EE")),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("ALIGN", (1, 1), (1, -1), "CENTER"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D7E2DC")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#F7FAF8")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("FONTSIZE", (0, 0), (-1, -1), 6.5),
    ]
    for ligne_index, animateur in enumerate(animateurs, start=1):
        style_tableau.append(
            ("BACKGROUND", (0, ligne_index), (-1, ligne_index), colors.HexColor(
                PDF_CONTRACT_ROW_PALETTE[_contract_palette_index(animateur.get("type_contrat"))]
            ))
        )
    tableau.setStyle(TableStyle(style_tableau))

    contenu = [
        Paragraph("Récapitulatif de paie", titre),
        Paragraph(f"Période du {debut:%d/%m/%Y} au {fin:%d/%m/%Y}", styles["Heading2"]),
        Spacer(1, 4 * mm),
    ]
    if recap["animateurs"]:
        contenu.append(tableau)
        animateurs_alertes = alertes_recapitulatif_paie(recap)
        if animateurs_alertes:
            contenu.extend([Spacer(1, 4 * mm), Paragraph("Alertes / éléments à vérifier", styles["Heading2"])])
            for animateur in animateurs_alertes:
                alertes = " ; ".join(animateur["messages"])
                contenu.append(Paragraph(
                    f'<b>{animateur["animateur"]}</b> — {alertes}',
                    styles["Normal"],
                ))
    else:
        contenu.append(Paragraph("Aucune journée planifiée sur cette période.", styles["Normal"]))
    document.build(contenu)
    output.seek(0)
    return output.read()


def generer_recapitulatif_excel(recap, debut: datetime.date, fin: datetime.date) -> bytes:
    """Crée un classeur exploitable reprenant les totaux et la ventilation par centre."""

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    classeur = Workbook()
    feuille = classeur.active
    feuille.title = "Totaux paie"
    entetes = ENTETES_PREPARATION_PAIE
    feuille.append([f"Récapitulatif du {debut:%d/%m/%Y} au {fin:%d/%m/%Y}"])
    feuille.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(entetes))
    feuille.append(entetes)
    animateurs = sorted(
        recap["animateurs"],
        key=lambda item: (item["nom"].casefold(), item["prenom"].casefold()),
    )
    for animateur in animateurs:
        feuille.append([
            f'{animateur["nom"]} {animateur["prenom"]}',
            animateur["jours_affectation"], animateur["jours_reunion"],
            animateur["jours_preparation"], animateur["jours_travailles"],
            float(Decimal(animateur.get("base_cee", "0"))),
            float(Decimal(animateur.get("indemnite_cp_cee", "0"))),
            float(Decimal(animateur["salaire_mensuel_reference"]))
            if animateur.get("salaire_mensuel_reference") is not None else None,
            float(Decimal(animateur.get("montant_primes_preparees", "0"))),
            _total_prepare_affiche(animateur),
        ])
    total_export = lignes_recapitulatif_paie(recap)[-1]
    feuille.append([total_export[0], *[
        float(Decimal(str(value).replace(" €", "").replace(" ", "").replace(",", ".")))
        if index > 0 and value != "—" else None if value == "—" else value
        for index, value in enumerate(total_export[1:], start=1)
    ]])

    centres = classeur.create_sheet("Détail par centre")
    centres.append([
        "Animateur",
        *[centre.get("libelle") or centre["nom"] for centre in recap["centres"]],
        "Total jours",
    ])
    for animateur in animateurs:
        jours_par_centre = {
            str(item.get("ventilation_id") or item["centre_id"]): item["jours_travailles"]
            for item in animateur["centres"]
        }
        centres.append([
            f'{animateur["nom"]} {animateur["prenom"]}',
            *[
                jours_par_centre.get(str(centre.get("ventilation_id") or centre["id"]), 0)
                for centre in recap["centres"]
            ],
            animateur["jours_travailles"],
        ])

    preparation = classeur.create_sheet("Préparation contrats")
    preparation.append([
        "Animateur", "Contrat", "Base CEE", "Indemnité CP CEE",
        "Salaire contractuel applicable", "Primes attribuées", "Total préparé",
        "État", "Alertes / informations",
    ])
    for animateur in recap["animateurs"]:
        preparation.append([
            f'{animateur["nom"]} {animateur["prenom"]}',
            animateur.get("type_contrat_libelle", ""),
            float(Decimal(animateur.get("base_cee", "0"))),
            float(Decimal(animateur.get("indemnite_cp_cee", "0"))),
            float(Decimal(animateur["salaire_mensuel_reference"]))
            if animateur.get("salaire_mensuel_reference") is not None else None,
            float(Decimal(animateur.get("montant_primes_preparees", "0"))),
            _total_prepare_affiche(animateur),
            animateur.get("etat_preparation", ""),
            " | ".join(_messages_alertes_paie(animateur)),
        ])

    vert = "1F6F54"
    for onglet, ligne_entete in ((feuille, 2), (centres, 1), (preparation, 1)):
        onglet.freeze_panes = f"A{ligne_entete + 1}"
        onglet.auto_filter.ref = f"A{ligne_entete}:{get_column_letter(onglet.max_column)}{onglet.max_row}"
        for cellule in onglet[ligne_entete]:
            cellule.fill = PatternFill("solid", fgColor=vert)
            cellule.font = Font(color="FFFFFF", bold=True)
            cellule.alignment = Alignment(horizontal="center", vertical="center")
        for colonne in range(1, onglet.max_column + 1):
            valeurs = [str(onglet.cell(ligne, colonne).value or "") for ligne in range(1, onglet.max_row + 1)]
            onglet.column_dimensions[get_column_letter(colonne)].width = min(34, max(12, max(map(len, valeurs)) + 2))
    feuille["A1"].font = Font(size=15, bold=True, color=vert)
    feuille["A1"].alignment = Alignment(horizontal="center")
    for ligne in range(3, feuille.max_row + 1):
        for colonne in range(6, 11):
            feuille.cell(ligne, colonne).number_format = '#,##0.00 [$€-fr-FR]'
    for cellule in feuille[feuille.max_row]:
        cellule.font = Font(bold=True)

    sortie = BytesIO()
    classeur.save(sortie)
    return sortie.getvalue()


def generer_contrats_a_preparer_excel(lignes) -> bytes:
    """Crée l'export de lecture des contrats applicables à une sélection."""

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    contrats = [contrat for ligne in lignes for contrat in ligne["contrats"]]
    afficher_mode_travail = any(
        contrat.get("mode_travail") and contrat["mode_travail"] != "Non renseigné"
        for contrat in contrats
    )
    afficher_volume = any(contrat.get("heures_contractuelles") is not None for contrat in contrats)
    afficher_heures_prevues = any(ligne.get("heures_prevues") is not None for ligne in lignes)
    colonnes = [
        ("nom", "Nom", 18), ("prenom", "Prénom", 18), ("type_contrat", "Type de contrat", 22),
        ("debut", "Début", 13), ("fin", "Fin", 13),
    ]
    if afficher_mode_travail:
        colonnes.append(("mode_travail", "Mode de travail", 20))
    if afficher_volume:
        colonnes.append(("heures_contractuelles", "Volume horaire contractuel", 24))
    colonnes.extend([
        ("mode_remuneration", "Mode de rémunération", 30), ("taux_cee", "Taux CEE", 14),
        ("salaire_mensuel_reference", "Salaire mensuel de référence", 28), ("jours_prevus", "Jours prévus", 14),
    ])
    if afficher_heures_prevues:
        colonnes.append(("heures_prevues", "Heures prévues", 16))
    colonnes.append(("etat_contrat", "État contrat", 20))
    classeur = Workbook()
    feuille = classeur.active
    feuille.title = "Contrats à préparer"
    feuille.append([libelle for _, libelle, _ in colonnes])
    for cellule in feuille[1]:
        cellule.font = Font(bold=True, color="FFFFFF")
        cellule.fill = PatternFill("solid", fgColor="4F6D7A")

    def valeurs(ligne, cle):
        contrats = ligne["contrats"]
        if not contrats:
            return None
        if cle in ("debut", "fin") and len(contrats) == 1 and contrats[0].get(cle):
            return datetime.date.fromisoformat(contrats[0][cle])
        resultat = []
        for contrat in contrats:
            valeur = contrat.get(cle)
            if cle == "heures_contractuelles" and valeur is not None:
                valeur = f"{valeur} h {contrat.get('unite_heures_contractuelles') or ''}".strip()
            resultat.append(valeur or "—")
        return "\n".join(resultat)

    for ligne in lignes:
        feuille.append([
            ligne[cle] if cle in ("nom", "prenom", "jours_prevus", "heures_prevues", "etat_contrat") else valeurs(ligne, cle)
            for cle, _, _ in colonnes
        ])
    feuille.freeze_panes = "A2"
    feuille.auto_filter.ref = feuille.dimensions
    for index, (_, _, largeur) in enumerate(colonnes, start=1):
        feuille.column_dimensions[get_column_letter(index)].width = largeur
    for ligne in feuille.iter_rows(min_row=2):
        for cellule in ligne:
            cellule.alignment = Alignment(wrap_text=True, vertical="top")
        for cellule in ligne:
            if isinstance(cellule.value, datetime.date):
                cellule.number_format = "DD/MM/YYYY"
    sortie = BytesIO()
    classeur.save(sortie)
    return sortie.getvalue()
