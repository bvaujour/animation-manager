import datetime
import json
from io import BytesIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from animateurs.models import (
    Affectation, Animateur, Centre, Contrat, Evenement,
    HistoriqueStatutAnimateur, Qualification,
)
from animateurs.tests.base import ConnexionTestCase
from animateurs.tests.factories import creer_periode
from animateurs.tests.test_recapitulatif_rendu import rendre_dans_chromium


class ContratsAPreparerTests(ConnexionTestCase):
    def setUp(self):
        self.centre = Centre.objects.create(nom="Centre contrats", code="CTR")
        self.periode = creer_periode(debut=datetime.date(2026, 10, 19), nom="Toussaint")
        self.evenement = Evenement.objects.create(centre=self.centre, nom="Groupe contrats", effectif_cible=2)
        self.evenement.periodes_scolaires.add(self.periode)
        self.unique = Animateur.objects.create(prenom="Unique", nom="Alice")
        self.sans = Animateur.objects.create(prenom="Sans", nom="Bruno")
        self.plusieurs = Animateur.objects.create(prenom="Plusieurs", nom="Chloé")
        self.hors = Animateur.objects.create(prenom="Hors", nom="David")
        for animateur in (self.unique, self.sans, self.plusieurs):
            debut = timezone.make_aware(datetime.datetime(2026, 10, 19))
            Affectation.objects.create(
                animateur=animateur, centre=self.centre, evenement=self.evenement,
                debut=debut, fin=debut + datetime.timedelta(days=2),
            )
        Contrat.objects.create(
            animateur=self.unique, type_contrat=Contrat.TYPE_CEE,
            date_debut=datetime.date(2026, 10, 1), date_fin=datetime.date(2026, 10, 31),
            taux_journalier_reference="82.50", mode_temps_travail=Contrat.TEMPS_HEBDOMADAIRE,
            heures_hebdomadaires="35.00",
        )
        # Deux contrats successifs sont pertinents pour une même sélection :
        # le nouvel écran doit les signaler sans choisir l'un d'eux.
        Contrat.objects.bulk_create([
            Contrat(animateur=self.plusieurs, type_contrat=Contrat.TYPE_CEE,
                    date_debut=datetime.date(2026, 10, 1), date_fin=datetime.date(2026, 10, 20),
                    taux_journalier_reference="70.00"),
            Contrat(animateur=self.plusieurs, type_contrat=Contrat.TYPE_CDD,
                    date_debut=datetime.date(2026, 10, 21), date_fin=datetime.date(2026, 11, 30),
                    salaire_mensuel_reference="1900.00", mode_temps_travail=Contrat.TEMPS_MENSUEL,
                    heures_mensuelles_reference="151.67"),
        ])

    def _url(self, name):
        return reverse(name) + f"?periode_ids={self.periode.id}"

    def test_actions_compactes_rendu_et_clics_sans_ecriture(self):
        avant = list(Contrat.objects.order_by("id").values())
        contrats = self.client.get(self._url("api_contrats_a_preparer")).json()
        recap = self.client.get(self._url("api_recapitulatif")).json()
        reponses = {"/api/types-contrats/": self.client.get(reverse("api_types_contrats_actifs")).json()}
        for animateur in (self.unique, self.sans, self.plusieurs):
            url = f"/api/animateurs/{animateur.pk}/contrats/"
            reponses[url] = self.client.get(url).json()
        rendu = rendre_dans_chromium(recap, contrats, reponses)
        self.assertEqual(rendu["contractHeading"], "Action")
        actions = {action["id"]: action for action in rendu["contractActions"]}
        self.assertEqual(actions[self.unique.pk]["text"], "Modifier")
        self.assertEqual(actions[self.sans.pk]["text"], "Créer")
        self.assertEqual(actions[self.sans.pk]["formId"], "")
        multiple = actions[self.plusieurs.pk]
        self.assertEqual(multiple["initialChoice"], "")
        self.assertFalse(multiple["initialEdit"])
        self.assertEqual(multiple["action"], "Modifier")
        ligne = next(ligne for ligne in contrats["animateurs"] if ligne["id"] == self.plusieurs.pk)
        self.assertEqual(multiple["formId"], str(ligne["contrats"][1]["id"]))
        for action in actions.values():
            self.assertTrue(action["sameStyle"])
            self.assertLess(action["height"], 20)
            self.assertTrue(action["formOpened"])
            self.assertEqual(action["formId"], action["contractId"])
            self.assertTrue(action["cancelled"])
        self.assertEqual(list(Contrat.objects.order_by("id").values()), avant)

    def test_api_retourne_population_contrats_et_etats(self):
        response = self.client.get(self._url("api_contrats_a_preparer"))
        self.assertEqual(response.status_code, 200)
        lignes = response.json()["animateurs"]
        self.assertEqual({ligne["id"] for ligne in lignes}, {self.unique.id, self.sans.id, self.plusieurs.id})
        self.assertEqual(len(lignes), 3)
        unique = next(ligne for ligne in lignes if ligne["id"] == self.unique.id)
        self.assertEqual(unique["etat_contrat"], "OK")
        self.assertEqual(unique["contrat"]["taux_cee"], "82.50")
        self.assertEqual(unique["contrat"]["heures_contractuelles"], "35.00")
        self.assertEqual(unique["jours_prevus"], 2)
        self.assertIsNone(unique["heures_prevues"])
        self.assertEqual(next(ligne for ligne in lignes if ligne["id"] == self.sans.id)["etat_contrat"], "À créer")
        multiple = next(ligne for ligne in lignes if ligne["id"] == self.plusieurs.id)
        self.assertEqual(multiple["etat_contrat"], "Plusieurs contrats")
        self.assertEqual(len(multiple["contrats"]), 2)
        self.assertEqual(
            next(contrat for contrat in multiple["contrats"] if contrat["type_contrat"] == "CDD")["salaire_mensuel_reference"],
            "1900.00",
        )

    def test_statut_canonique_est_expose_depuis_historique_ou_diplome(self):
        stagiaire = Qualification.objects.create(nom="Stagiaire contrats", est_statut=True)
        diplome = Qualification.objects.create(nom="BAFA contrats", statut=stagiaire)
        HistoriqueStatutAnimateur.objects.create(
            animateur=self.unique, statut=stagiaire, date_effet=datetime.date(2026, 10, 1),
        )
        self.sans.qualifications.add(diplome)

        lignes = self.client.get(self._url("api_contrats_a_preparer")).json()["animateurs"]
        unique = next(item for item in lignes if item["id"] == self.unique.id)
        sans = next(item for item in lignes if item["id"] == self.sans.id)

        self.assertEqual(unique["statut"], stagiaire.nom)
        self.assertTrue(unique["statut_fiable"])
        self.assertEqual(sans["statut"], stagiaire.nom)
        self.assertEqual(sans["statut_source"], "fallback_actuel")
        self.assertFalse(sans["statut_fiable"])

    def test_changement_reel_de_statut_est_expose_sans_choix_arbitraire(self):
        stagiaire = Qualification.objects.create(nom="Stagiaire période", est_statut=True)
        diplome = Qualification.objects.create(nom="Diplômé période", est_statut=True)
        HistoriqueStatutAnimateur.objects.create(
            animateur=self.unique, statut=stagiaire, date_effet=datetime.date(2026, 10, 1),
        )
        HistoriqueStatutAnimateur.objects.create(
            animateur=self.unique, statut=diplome, date_effet=datetime.date(2026, 10, 21),
        )

        ligne = next(
            item for item in self.client.get(self._url("api_contrats_a_preparer")).json()["animateurs"]
            if item["id"] == self.unique.id
        )

        self.assertEqual(
            [(item["nom"], item["date_effet"]) for item in ligne["statuts_periode"]],
            [(stagiaire.nom, "2026-10-19"), (diplome.nom, "2026-10-21")],
        )

    def test_export_excel_reprend_population_et_colonnes(self):
        response = self.client.get(self._url("export_contrats_a_preparer_excel"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("contrats_a_preparer_toussaint_2026.xlsx", response["Content-Disposition"])
        workbook = load_workbook(BytesIO(response.content), data_only=True)
        feuille = workbook["Contrats à préparer"]
        entetes = [cell.value for cell in feuille[1]]
        self.assertIn("Mode de travail", entetes)
        self.assertIn("Volume horaire contractuel", entetes)
        self.assertNotIn("Heures prévues", entetes)
        lignes = list(feuille.iter_rows(min_row=2, values_only=True))
        self.assertEqual({ligne[0] for ligne in lignes}, {"Alice", "Bruno", "Chloé"})
        alice = next(ligne for ligne in lignes if ligne[0] == "Alice")
        self.assertEqual(alice[entetes.index("Taux CEE")], "82.50")
        self.assertEqual(alice[entetes.index("État contrat")], "OK")

    def test_api_est_reservee_a_la_direction(self):
        utilisateur = get_user_model().objects.create_user(username="animateur", password="secret")
        self.client.force_login(utilisateur)
        response = self.client.get(self._url("api_contrats_a_preparer"))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            self.client.post(reverse("api_contrats", args=[self.sans.id]), data="{}", content_type="application/json").status_code,
            403,
        )
        contrat = self.unique.contrats.get()
        self.assertEqual(
            self.client.patch(
                reverse("api_contrat_detail", args=[self.unique.id, contrat.id]),
                data=json.dumps({"taux_journalier_reference": "99.00"}), content_type="application/json",
            ).status_code,
            403,
        )

    def test_modification_utilise_le_meme_contrat_que_la_fiche(self):
        contrat = self.unique.contrats.get()
        response = self.client.patch(
            reverse("api_contrat_detail", args=[self.unique.id, contrat.id]),
            data=json.dumps({
                "type_contrat": "cdd", "date_debut": "2026-10-18", "date_fin": "2026-10-31",
                "taux_journalier_reference": None, "salaire_mensuel_reference": "1950.00",
                "mode_temps_travail": "mensuel", "heures_hebdomadaires": None,
                "heures_mensuelles_reference": "151.67", "heures_annuelles_reference": None,
                "mode_remuneration": "salaire_fixe",
            }), content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        via_fiche = self.client.get(reverse("api_contrats", args=[self.unique.id])).json()[0]
        self.assertEqual(via_fiche["id"], contrat.id)
        self.assertEqual(via_fiche["type_contrat"], "cdd")
        self.assertEqual(via_fiche["date_debut"], "2026-10-18")
        self.assertEqual(via_fiche["salaire_mensuel_reference"], "1950.00")
        tableau = self.client.get(self._url("api_contrats_a_preparer")).json()["animateurs"]
        ligne = next(item for item in tableau if item["id"] == self.unique.id)
        self.assertEqual(ligne["contrat"]["type_contrat"], "CDD")
        self.assertEqual(ligne["contrat"]["salaire_mensuel_reference"], "1950.00")
        workbook = load_workbook(
            BytesIO(self.client.get(self._url("export_contrats_a_preparer_excel")).content), data_only=True
        )
        alice = next(row for row in workbook["Contrats à préparer"].iter_rows(min_row=2, values_only=True) if row[0] == "Alice")
        self.assertEqual(alice[2], "CDD")
        self.assertEqual(alice[9], "1950.00")

    def test_modification_taux_cee_et_validation_ne_persiste_pas_partiellement(self):
        contrat = self.unique.contrats.get()
        modification = self.client.patch(
            reverse("api_contrat_detail", args=[self.unique.id, contrat.id]),
            data=json.dumps({"taux_journalier_reference": "91.00"}), content_type="application/json",
        )
        self.assertEqual(modification.status_code, 200)
        invalide = self.client.patch(
            reverse("api_contrat_detail", args=[self.unique.id, contrat.id]),
            data=json.dumps({"date_debut": "2026-11-01", "date_fin": "2026-10-01"}),
            content_type="application/json",
        )
        self.assertEqual(invalide.status_code, 400)
        contrat.refresh_from_db()
        self.assertEqual(str(contrat.taux_journalier_reference), "91.00")
        self.assertEqual(contrat.date_debut, datetime.date(2026, 10, 1))
        self.assertEqual(contrat.date_fin, datetime.date(2026, 10, 31))

    def test_creation_cree_un_vrai_contrat_et_actualise_tableau_et_excel(self):
        url = reverse("api_contrats", args=[self.sans.id])
        creation = self.client.post(url, data=json.dumps({
            "type_contrat": "cee", "date_debut": "2026-10-19", "date_fin": "2026-10-23",
            "taux_journalier_reference": "75.00", "mode_temps_travail": "non_renseigne",
            "mode_remuneration": "salaire_fixe",
        }), content_type="application/json")
        self.assertEqual(creation.status_code, 201)
        contrat_id = creation.json()["id"]
        self.assertTrue(Contrat.objects.filter(pk=contrat_id, animateur=self.sans).exists())
        self.assertEqual(self.client.get(url).json()[0]["id"], contrat_id)
        tableau = self.client.get(self._url("api_contrats_a_preparer")).json()["animateurs"]
        ligne = next(item for item in tableau if item["id"] == self.sans.id)
        self.assertEqual(ligne["etat_contrat"], "OK")
        self.assertEqual(ligne["contrat"]["taux_cee"], "75.00")
        workbook = load_workbook(BytesIO(self.client.get(self._url("export_contrats_a_preparer_excel")).content), data_only=True)
        feuille = workbook["Contrats à préparer"]
        entetes = [cell.value for cell in feuille[1]]
        bruno = next(row for row in feuille.iter_rows(min_row=2, values_only=True) if row[0] == "Bruno")
        self.assertEqual(bruno[entetes.index("Taux CEE")], "75.00")
        self.assertEqual(bruno[entetes.index("État contrat")], "OK")

    def test_plusieurs_contrats_ne_choisit_ni_ne_modifie_un_contrat_sans_id_explicite(self):
        lignes = self.client.get(self._url("api_contrats_a_preparer")).json()["animateurs"]
        ligne = next(item for item in lignes if item["id"] == self.plusieurs.id)
        self.assertIsNone(ligne["contrat"])
        self.assertEqual(ligne["etat_contrat"], "Plusieurs contrats")
        cdd = next(item for item in self.client.get(reverse("api_contrats", args=[self.plusieurs.id])).json() if item["type_contrat"] == "cdd")
        response = self.client.patch(
            reverse("api_contrat_detail", args=[self.plusieurs.id, cdd["id"]]),
            data=json.dumps({"salaire_mensuel_reference": "2050.00"}), content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Contrat.objects.get(pk=cdd["id"]).salaire_mensuel_reference, 2050)
        self.assertEqual(Contrat.objects.filter(animateur=self.plusieurs, taux_journalier_reference="70.00").count(), 1)

    def test_sauvegarde_interface_met_a_jour_localement_sans_recharger_le_recapitulatif(self):
        javascript = Path("static/js/recapitulatif.js").read_text(encoding="utf-8")
        handler = javascript.split('contractsRoot?.addEventListener("submit", async (event) => {', 1)[1].split(
            'payrollRoot.addEventListener("input",', 1
        )[0]
        self.assertIn("const contrat = await apiFetch", handler)
        self.assertIn("appliquerContratPreparationLocalement(animateurId, contrat)", handler)
        self.assertNotIn("loadRecap()", handler)
        self.assertIn("error.hidden = false", handler)
        self.assertIn("line.contrats.push(resume)", javascript)
        self.assertIn('state.textContent = " ✓ Enregistré"', javascript)

    def test_cdd_et_apprentissage_conservent_leurs_volumes_contractuels(self):
        cdd = self.client.post(reverse("api_contrats", args=[self.sans.id]), data=json.dumps({
            "type_contrat": "cdd", "date_debut": "2026-10-19", "date_fin": "2027-03-31",
            "salaire_mensuel_reference": "1800.00", "mode_temps_travail": "hebdomadaire",
            "heures_hebdomadaires": "28.00", "mode_remuneration": "salaire_fixe",
        }), content_type="application/json")
        self.assertEqual(cdd.status_code, 201)
        contrat_cdd = cdd.json()
        self.assertEqual(contrat_cdd["heures_hebdomadaires"], "28.00")
        modification = self.client.patch(
            reverse("api_contrat_detail", args=[self.sans.id, contrat_cdd["id"]]),
            data=json.dumps({"mode_temps_travail": "mensuel", "heures_hebdomadaires": None,
                             "heures_mensuelles_reference": "121.33"}), content_type="application/json",
        )
        self.assertEqual(modification.status_code, 200)
        self.assertEqual(modification.json()["heures_mensuelles_reference"], "121.33")
        fiche = self.client.get(reverse("api_contrats", args=[self.sans.id])).json()[0]
        self.assertEqual(fiche["mode_temps_travail"], "mensuel")
        self.assertEqual(fiche["heures_mensuelles_reference"], "121.33")
        ligne = next(item for item in self.client.get(self._url("api_contrats_a_preparer")).json()["animateurs"] if item["id"] == self.sans.id)
        self.assertEqual(ligne["contrat"]["mode_travail"], "Mensuel")
        self.assertEqual(ligne["contrat"]["heures_contractuelles"], "121.33")

        apprenti = Animateur.objects.create(prenom="Apprenti", nom="Élodie", date_naissance=datetime.date(2005, 4, 2))
        apprentissage = self.client.post(reverse("api_contrats", args=[apprenti.id]), data=json.dumps({
            "type_contrat": "apprentissage", "date_debut": "2026-11-01", "date_fin": "2027-08-31",
            "mode_temps_travail": "annualise", "heures_annuelles_reference": "1400.00",
            "mode_remuneration": "grille_auto", "annee_execution_initiale": 1,
        }), content_type="application/json")
        self.assertEqual(apprentissage.status_code, 201)
        contrat_apprentissage = apprentissage.json()
        self.assertEqual(contrat_apprentissage["heures_annuelles_reference"], "1400.00")
        modifie = self.client.patch(
            reverse("api_contrat_detail", args=[apprenti.id, contrat_apprentissage["id"]]),
            data=json.dumps({"mode_temps_travail": "hebdomadaire", "heures_annuelles_reference": None,
                             "heures_hebdomadaires": "32.00"}), content_type="application/json",
        )
        self.assertEqual(modifie.status_code, 200)
        self.assertEqual(modifie.json()["heures_hebdomadaires"], "32.00")

    def test_excel_masque_les_colonnes_de_volume_vides_sans_deduction(self):
        Contrat.objects.all().delete()
        Contrat.objects.create(
            animateur=self.unique, type_contrat=Contrat.TYPE_CEE,
            date_debut=datetime.date(2026, 10, 1), date_fin=datetime.date(2026, 10, 31),
            taux_journalier_reference="82.50",
        )
        workbook = load_workbook(
            BytesIO(self.client.get(self._url("export_contrats_a_preparer_excel")).content), data_only=True
        )
        entetes = [cell.value for cell in workbook["Contrats à préparer"][1]]
        self.assertNotIn("Mode de travail", entetes)
        self.assertNotIn("Volume horaire contractuel", entetes)
        self.assertNotIn("Heures prévues", entetes)
        self.assertIsNone(Contrat.objects.get(animateur=self.unique).heures_hebdomadaires)
        javascript_fiche = Path("static/js/animateurs.js").read_text(encoding="utf-8")
        javascript_tableau = Path("static/js/recapitulatif.js").read_text(encoding="utf-8")
        self.assertIn("const avecVolumeContractuel = mensualise || apprentissage", javascript_fiche)
        self.assertIn("Durée hebdomadaire contractuelle (h)", javascript_fiche)
        self.assertIn("contractTableColumns", javascript_tableau)
        self.assertIn("<th>Statut</th>", javascript_tableau)
        self.assertIn("data-contract-status-update", javascript_tableau)
        self.assertIn("data-contract-status-history-form", javascript_tableau)
