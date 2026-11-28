"""Vérifie le raccordement des montants JSON au tableau effectivement rendu en PDF."""

import datetime
from copy import deepcopy
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone
from reportlab.platypus import Table

from animateurs.models import (
    Affectation, Animateur, BaremeApprentissage, BaremeCEE, Centre, Contrat,
    Evenement, HistoriqueStatutAnimateur, Qualification, ReferenceSMIC,
)
from animateurs.services.parametres import get_parametres_structure
from animateurs.services.recapitulatif import generer_recapitulatif_paie_pdf
from animateurs.tests.base import ConnexionTestCase
from animateurs.tests.test_recapitulatif_rendu import rendre_dans_chromium


class RecapitulatifPdfTests(ConnexionTestCase):
    selection = {"date_debut": "2026-10-01", "date_fin": "2026-10-31"}

    def setUp(self):
        structure = get_parametres_structure()
        ReferenceSMIC.objects.create(
            structure=structure, date_effet="2026-01-01",
            montant_horaire="12.31", montant_mensuel_35h="1867.02",
        )
        for minimum, maximum, taux in ((18, 20, "43.00"), (21, 25, "53.00")):
            BaremeApprentissage.objects.create(
                structure=structure, date_effet="2026-01-01", annee_execution=1,
                age_minimum=minimum, age_maximum=maximum, pourcentage_smic=taux,
            )
        self.centre = Centre.objects.create(nom="Centre PDF", code="PDF")
        self.groupe = Evenement.objects.create(centre=self.centre, nom="Groupe", permanent=True)
        for prenom, naissance in (
            ("Maxime", "2008-08-01"), ("Barbara", "2005-09-01"), ("Jeanne", "2005-10-11"),
        ):
            animateur = self.creer_animateur(prenom, date_naissance=naissance)
            Contrat.objects.create(
                animateur=animateur, type_contrat=Contrat.TYPE_APPRENTISSAGE,
                date_debut="2026-08-24", date_fin="2028-06-30", annee_execution_initiale=1,
                mode_remuneration=Contrat.REMUNERATION_GRILLE_AUTO,
                salaire_mensuel_reference="504.10",
            )
        statut = Qualification.objects.create(nom="Stagiaire PDF", est_statut=True)
        BaremeCEE.objects.create(
            structure=structure, statut=statut, date_effet="2026-01-01", montant_journalier="50.00",
        )
        cee = self.creer_animateur("CEE")
        HistoriqueStatutAnimateur.objects.create(
            animateur=cee, statut=statut, date_effet="2026-01-01",
        )
        Contrat.objects.create(
            animateur=self.creer_animateur("Permanent"), type_contrat=Contrat.TYPE_PERMANENT,
            date_debut="2026-01-01",
        )

    def creer_animateur(self, prenom, **kwargs):
        animateur = Animateur.objects.create(prenom=prenom, nom="PDF", **kwargs)
        debut = timezone.make_aware(datetime.datetime(2026, 10, 19))
        Affectation.objects.create(
            animateur=animateur, centre=self.centre, evenement=self.groupe,
            debut=debut, fin=debut + datetime.timedelta(days=1),
        )
        return animateur

    def donnees_interface(self):
        response = self.client.get(reverse("api_recapitulatif"), self.selection)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def tableau_pdf(self, generer):
        # Le vrai Table et le vrai moteur ReportLab restent exécutés.
        with patch("reportlab.platypus.Table", wraps=Table) as table:
            pdf = generer()
        self.assertTrue(pdf.startswith(b"%PDF"))
        table.assert_called_once()
        return [[cell.getPlainText() if hasattr(cell, "getPlainText") else str(cell)
                 for cell in row] for row in table.call_args.args[0]]

    def exporter_donnees(self, data):
        return self.tableau_pdf(lambda: generer_recapitulatif_paie_pdf(
            data, datetime.date(2026, 10, 1), datetime.date(2026, 10, 31),
        ))

    def test_pdf_http_et_interface_partagent_montants_et_total_octobre(self):
        data = self.donnees_interface()

        def exporter():
            response = self.client.get(reverse("export_recapitulatif_paie_pdf"), self.selection)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "application/pdf")
            return response.content

        lignes = self.tableau_pdf(exporter)
        for prenom, montant in (("Maxime", "802.82"), ("Barbara", "989.52"), ("Jeanne", "802.82")):
            with self.subTest(prenom=prenom):
                source = next(a for a in data["animateurs"] if a["prenom"] == prenom)
                ligne = next(row for row in lignes[1:-1] if row[0] == f"PDF {prenom}")
                euros = montant.replace(".", ",") + " €"
                self.assertEqual(Decimal(str(source["total_brut_a_payer"])), Decimal(montant))
                self.assertEqual(ligne[-1], euros)
                self.assertIn("Octobre 2026", ligne[9])
                self.assertIn(f"Minimum légal : {euros}", ligne[9])
                self.assertNotIn("Base retenue", ligne[9])
                self.assertNotIn("504,10", ligne[9])
                self.assertNotIn("À calculer", " ".join(ligne))
        cee = next(row for row in lignes[1:-1] if row[0].startswith("PDF CEE"))
        self.assertEqual(cee[6:], ["50,00 €", "50,00 €", "5,00 €", "—", "—", "55,00 €"])
        permanent = next(row for row in lignes[1:-1] if row[0] == "PDF Permanent")
        self.assertEqual(permanent[-1], "Paie habituelle")
        total = sum((Decimal(str(a["total_brut_a_payer"])) for a in data["animateurs"]
                     if a["total_brut_a_payer"] is not None), Decimal("0"))
        self.assertEqual(total, Decimal("2650.16"))
        self.assertEqual(lignes[-1][-1], "2 650,16 €")
        self.assertEqual(lignes[0][9], "Info rémunérationmensuelle")
        self.assertEqual(lignes[0][-1], "Total brut à payer")

    def test_pdf_utilise_montant_final_malgre_anciens_champs_et_affiche_base_distincte(self):
        data = self.donnees_interface()
        maxime = next(a for a in data["animateurs"] if a["prenom"] == "Maxime")
        data["animateurs"] = [maxime]
        maxime.update(total_brut_a_payer=925.12, total_prepare="pret", salaire_mensuel_a_calculer=True,
                      salaire_mensuel_calcule=None, montant_primes_preparees="25.00")
        maxime["remunerations_mensuelles"][0]["montant_retenu"] = "900.12"
        lignes = self.exporter_donnees(data)
        self.assertIn("Minimum légal : 802,82 €", lignes[1][9])
        self.assertIn("Base retenue : 900,12 €", lignes[1][9])
        self.assertEqual(lignes[1][-1], "925,12 €")
        self.assertEqual(lignes[-1][-1], "925,12 €")

    def test_pdf_detaille_les_primes_par_type_sans_modifier_le_total(self):
        recap = {
            "animateurs": [{
                "nom": "VAUJOUR", "prenom": "Betty", "jours_affectation": 0,
                "jours_reunion": 0, "jours_preparation": 0, "jours_travailles": 0,
                "base_cee": "0.00", "indemnite_cp_cee": "0.00",
                "montant_primes_preparees": "65.00", "total_brut_a_payer": 65.0,
                "attributions_primes": [
                    {"nom": "Direction", "montant_total": "40.00"},
                    {"nom": "Compétence", "montant_total": "25.00"},
                ],
            }],
            "total_jours": 0, "total_primes_preparees": "65.00",
        }
        lignes = self.exporter_donnees(recap)
        self.assertEqual(lignes[1][10], "Direction : 40,00 €\nCompétence : 25,00 €\nTotal primes : 65,00 €")
        self.assertEqual(lignes[1][-1], "65,00 €")

    def test_pdf_exclut_montants_absents_et_conserve_zero_et_prime_permanent(self):
        data = self.donnees_interface()
        maxime = next(a for a in data["animateurs"] if a["prenom"] == "Maxime")
        permanent = next(a for a in data["animateurs"] if a["prenom"] == "Permanent")
        data["animateurs"] = [maxime, permanent]
        maxime.update(total_brut_a_payer=None, total_prepare="999.99")
        for montant, attendu in ((None, "Paie habituelle"), (0, "Paie habituelle"), (25, "25,00 €")):
            with self.subTest(montant=montant):
                permanent["total_brut_a_payer"] = montant
                lignes = self.exporter_donnees(data)
                self.assertEqual(lignes[1][-1], "À calculer")
                self.assertEqual(lignes[2][-1], attendu)
                self.assertEqual(lignes[-1][-1], "25,00 €" if montant else "0,00 €")
        maxime["total_brut_a_payer"] = 0
        self.assertEqual(self.exporter_donnees(data)[1][-1], "0,00 €")

    def test_taux_cee_reels_identiques_interface_pdf_sans_modifier_les_montants(self):
        structure = get_parametres_structure()
        statut = Qualification.objects.get(nom="Stagiaire PDF")
        BaremeCEE.objects.create(
            structure=structure, statut=statut, date_effet="2026-10-20", montant_journalier="60.00",
        )
        multi = self.creer_animateur("Multi")
        HistoriqueStatutAnimateur.objects.create(
            animateur=multi, statut=statut, date_effet="2026-01-01",
        )
        # Un autre statut au même taux ne doit pas répéter ce taux à l'affichage.
        autre_statut = Qualification.objects.create(nom="Diplômé PDF", est_statut=True)
        BaremeCEE.objects.create(
            structure=structure, statut=autre_statut,
            date_effet="2026-01-01", montant_journalier="60.00",
        )
        HistoriqueStatutAnimateur.objects.create(
            animateur=multi, statut=autre_statut, date_effet="2026-10-26",
        )
        for jour in (22, 27):
            debut = timezone.make_aware(datetime.datetime(2026, 10, jour))
            Affectation.objects.create(
                animateur=multi, centre=self.centre, evenement=self.groupe,
                debut=debut, fin=debut + datetime.timedelta(days=1),
            )
        Contrat.objects.create(
            animateur=self.creer_animateur("CDD"), type_contrat=Contrat.TYPE_CDD,
            date_debut="2026-01-01", salaire_mensuel_reference="1800.00",
        )
        data = self.donnees_interface()
        avant = deepcopy(data)
        ligne_multi = next(a for a in data["animateurs"] if a["id"] == multi.id)
        self.assertEqual([d["taux"] for d in ligne_multi["details_cee"]], ["50.00", "60.00", "60.00"])
        self.assertEqual(ligne_multi["total_brut_a_payer"], 187)
        pdf = self.exporter_donnees(data)
        contrats = self.client.get(reverse("api_contrats_a_preparer"), self.selection).json()
        rendu = rendre_dans_chromium(data, contrats)
        interface = {row["id"]: row for row in rendu["rows"]}
        self.assertEqual(pdf[0][6], "Taux / jour")
        self.assertEqual(rendu["employeeHeaders"][7], "Taux / jour")
        self.assertEqual(rendu["employeeFooterCells"], len(rendu["employeeHeaders"]))
        for ligne in data["animateurs"]:
            with self.subTest(prenom=ligne["prenom"]):
                attendu = {"CEE": "50,00 €", "Multi": "50,00 € / 60,00 €"}.get(ligne["prenom"], "—")
                html = interface[ligne["id"]]
                ligne_pdf = next(row for row in pdf[1:-1] if row[0].startswith(f"PDF {ligne['prenom']}"))
                self.assertEqual(html["tauxCEE"].replace("\xa0", " "), attendu)
                self.assertEqual(ligne_pdf[6], attendu)
                self.assertEqual(html["cellCount"], len(rendu["employeeHeaders"]))
                if ligne["prenom"] != "Permanent":
                    montant = f"{ligne['total_brut_a_payer']:,.2f}".replace(",", " ").replace(".", ",") + " €"
                    self.assertEqual(html["total"].replace("\xa0", " ").replace("\u202f", " "), montant)
                    self.assertEqual(ligne_pdf[-1], montant)
        self.assertEqual(data, avant)
