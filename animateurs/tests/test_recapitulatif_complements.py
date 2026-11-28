"""Régression : période(s), mois et plage libre retrouvent les mêmes saisies."""

import datetime

from django.urls import reverse
from django.utils import timezone

from animateurs.models import (
    ActiviteTravailComplementaire, Affectation, Animateur, Centre, Evenement,
    ParticipationTravailComplementaire,
)
from animateurs.tests.base import ConnexionTestCase
from animateurs.tests.factories import creer_periode


class RecapitulatifComplementsTests(ConnexionTestCase):
    def setUp(self):
        self.semaines = [creer_periode(debut=datetime.date(2026, 10, jour), nom=f"Toussaint {index}")
                         for index, jour in enumerate((19, 26), 1)]
        # Le mois contient aussi des semaines scolaires : leurs identifiants
        # ne doivent pas empêcher de retrouver les saisies de Toussaint.
        creer_periode(debut=datetime.date(2026, 9, 28), nom="Scolaire chevauchante")
        creer_periode(debut=datetime.date(2026, 10, 5), nom="Scolaire 1")
        creer_periode(debut=datetime.date(2026, 10, 12), nom="Scolaire 2")
        self.autre_periode = creer_periode(debut=datetime.date(2026, 11, 9), nom="Novembre")
        self.jordan = Animateur.objects.create(prenom="Jordan", nom="SIMON")
        self.marie = Animateur.objects.create(prenom="Marie", nom="POULALIER")
        self.participants = [self.jordan] + [
            Animateur.objects.create(prenom=f"Participant {index}", nom="Réunion")
            for index in range(11)
        ]
        self.reunion = ActiviteTravailComplementaire.objects.create(
            type="reunion", intitule="Préparation automne", date="2026-10-17",
            heure_debut="08:00", heure_fin="13:00",
        )
        self.reunion.periodes.set(self.semaines)
        for animateur in self.participants:
            ParticipationTravailComplementaire.objects.create(activite=self.reunion, animateur=animateur)
        self.preparation = ActiviteTravailComplementaire.objects.create(
            type="preparation", intitule="Télétravail / préparation",
        )
        self.preparation.periodes.set(self.semaines)
        for animateur in (self.jordan, self.marie):
            ParticipationTravailComplementaire.objects.create(
                activite=self.preparation, animateur=animateur, nombre_jours="1.00",
            )

    def recap(self, selection=None):
        response = self.client.get(reverse("api_recapitulatif"), selection or {
            "date_debut": "2026-10-01", "date_fin": "2026-10-31",
        })
        self.assertEqual(response.status_code, 200)
        return {ligne["id"]: ligne for ligne in response.json()["animateurs"]}

    def test_octobre_retrouve_12_reunions_et_preparations_sans_affectation(self):
        lignes = self.recap()
        self.assertEqual(len(lignes), 13)
        for animateur in self.participants:
            self.assertEqual(lignes[animateur.id]["jours_reunion"], 1)
            self.assertEqual(lignes[animateur.id]["dates_reunions_comptabilisees"], ["2026-10-17"])
        for animateur in (self.jordan, self.marie):
            self.assertEqual(lignes[animateur.id]["jours_preparation"], 1)
            self.assertEqual(lignes[animateur.id]["jours_affectation"], 0)
        self.assertEqual(lignes[self.jordan.id]["jours_travailles"], 2)
        self.assertEqual(lignes[self.marie.id]["jours_travailles"], 1)
        self.assertEqual(lignes[self.marie.id]["jours"], [])
        self.preparation.refresh_from_db()
        self.assertIsNone(self.preparation.date)
        self.assertEqual(ParticipationTravailComplementaire.objects.count(), 14)

    def test_mois_plage_et_periodes_explicites_coherents_sans_doublon(self):
        plage = self.recap()
        for selection in (
            {"mois": "2026-10"},
            {"periode_ids": ",".join(str(p.id) for p in self.semaines)},
            {"periode_ids": str(self.semaines[0].id)},
        ):
            with self.subTest(selection=selection):
                lignes = self.recap(selection)
                self.assertEqual(set(lignes), set(plage))
                for identifiant, ligne in lignes.items():
                    for cle in ("jours_reunion", "jours_preparation", "jours_travailles"):
                        self.assertEqual(ligne[cle], plage[identifiant][cle])

    def test_reunion_dans_les_dates_sans_rattachement_a_la_selection(self):
        # Même sans aucune période associée, la date civile suffit.
        self.reunion.periodes.clear()
        lignes = self.recap({"date_debut": "2026-10-17", "date_fin": "2026-10-17"})
        self.assertEqual(set(lignes), {a.id for a in self.participants})
        self.assertTrue(all(ligne["jours_reunion"] == 1 for ligne in lignes.values()))

    def test_reunion_hors_dates_retrouvee_par_rattachement(self):
        self.reunion.date = datetime.date(2026, 9, 20)
        self.reunion.save()
        self.assertEqual(self.recap()[self.jordan.id]["jours_reunion"], 1)

    def test_activites_non_liees_absentes(self):
        self.reunion.date = datetime.date(2026, 11, 7)
        self.reunion.save()
        self.reunion.periodes.set([self.autre_periode])
        self.preparation.periodes.set([self.autre_periode])
        self.assertEqual(self.recap(), {})

    def test_affectation_le_meme_jour_conserve_regle_double_comptage(self):
        centre = Centre.objects.create(nom="Centre", code="CTR")
        groupe = Evenement.objects.create(nom="Groupe", centre=centre, permanent=True)
        debut = timezone.make_aware(datetime.datetime(2026, 10, 17))
        Affectation.objects.create(animateur=self.jordan, centre=centre, evenement=groupe,
                                  debut=debut, fin=debut + datetime.timedelta(days=1))
        ligne = self.recap()[self.jordan.id]
        self.assertEqual((ligne["jours_affectation"], ligne["jours_reunion"], ligne["jours_preparation"]), (1, 0, 1))
        participation = self.reunion.participations.get(animateur=self.jordan)
        participation.autoriser_double_comptage = True
        participation.save()
        ligne = self.recap()[self.jordan.id]
        self.assertEqual((ligne["jours_reunion"], ligne["jours_travailles"]), (1, 3))

    def test_periode_chevauchant_la_borne_de_selection(self):
        chevauchante = creer_periode(debut=datetime.date(2026, 9, 28))
        self.preparation.periodes.set([chevauchante])
        self.assertEqual(self.recap()[self.marie.id]["jours_preparation"], 1)

    def test_activites_distinctes_ne_sont_pas_fusionnees(self):
        supplement = ActiviteTravailComplementaire.objects.create(type="preparation", intitule="Autre préparation")
        supplement.periodes.add(self.semaines[0])
        ParticipationTravailComplementaire.objects.create(activite=supplement, animateur=self.marie, nombre_jours="0.50")
        self.assertEqual(self.recap()[self.marie.id]["jours_preparation"], 1.5)
