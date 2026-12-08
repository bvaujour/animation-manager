"""Compatibilité SQL des couleurs avec l'application antérieure à 0131."""

from copy import deepcopy

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from animateurs.models import Animateur, Qualification


AVANT = [("animateurs", "0130_parametresstructure_regle_changement_tranche_age_apprentissage")]
AJOUT = [("animateurs", "0131_qualification_couleur_statut")]
DEFAUTS = [("animateurs", "0132_qualification_db_defaults")]


class MigrationCouleurDefaultsTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        feuilles = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(feuilles))
        executor.migrate(AVANT)
        apps = executor.loader.project_state(AVANT).apps
        statut = apps.get_model("animateurs", "Qualification").objects.create(
            nom="Statut conservé", cle_unique="statut conserve", est_statut=True,
        )
        salarie = apps.get_model("animateurs", "Animateur").objects.create(
            nom="Test", prenom="Migration", cle_unique="migration test",
        )
        salarie.qualifications.add(statut)
        self.statut_id = statut.pk
        self.salarie_id = salarie.pk

    def inserer_sans_nouveaux_champs(self, cle):
        # Les colonnes envoyées sont exactement celles de l'ancien modèle.
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO animateurs_qualification "
                "(nom, cle_unique, selectionnable_remplissage_auto, est_statut, icone) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                [cle, cle, True, True, ""],
            )
            identifiant = cursor.fetchone()[0]
            cursor.execute(
                "SELECT couleur_mode, couleur_personnalisee "
                "FROM animateurs_qualification WHERE id = %s", [identifiant],
            )
            self.assertEqual(cursor.fetchone(), ("defaut", ""))
        return identifiant

    def verifier_donnees_et_application_actuelle(self):
        statut = Qualification.objects.get(pk=self.statut_id)
        self.assertEqual(statut.nom, "Statut conservé")
        self.assertTrue(Animateur.objects.get(pk=self.salarie_id).qualifications.filter(pk=statut.pk).exists())
        statut.couleur_mode = "personnalisee"
        statut.couleur_personnalisee = "#125ABC"
        statut.save(update_fields=["couleur_mode", "couleur_personnalisee"])
        # Une modification par l'ancienne application ne doit pas effacer la couleur.
        with connection.cursor() as cursor:
            cursor.execute("UPDATE animateurs_qualification SET nom = %s WHERE id = %s", ["Statut renommé", statut.pk])
        statut.refresh_from_db()
        self.assertEqual(statut.nom, "Statut renommé")
        self.assertEqual((statut.couleur_mode, statut.couleur_personnalisee), ("personnalisee", "#125ABC"))

    def test_depuis_0130_defauts_presents_des_validation_0131(self):
        MigrationExecutor(connection).migrate(AJOUT)
        self.assertFalse(connection.in_atomic_block)
        self.inserer_sans_nouveaux_champs("insertion apres 0131")
        MigrationExecutor(connection).migrate(DEFAUTS)
        self.inserer_sans_nouveaux_champs("insertion apres 0132")
        statut = Qualification.objects.get(pk=self.statut_id)
        self.assertEqual((statut.couleur_mode, statut.couleur_personnalisee), ("defaut", ""))
        self.verifier_donnees_et_application_actuelle()

    def test_repare_ancienne_0131_deja_enregistree_sans_perdre_les_couleurs(self):
        executor = MigrationExecutor(connection)
        migration = executor.loader.get_migration(*AJOUT[0])
        # Rejouer les deux AddField d'origine, sans db_default, et enregistrer
        # réellement 0131 via l'exécuteur : aucune migration n'est simulée/fakée.
        migration.operations = deepcopy(migration.operations[0].state_operations)
        executor.migrate(AJOUT)
        self.assertIn(AJOUT[0], MigrationExecutor(connection).loader.applied_migrations)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.inserer_sans_nouveaux_champs("ancienne version sans defauts")
        ancien_statut = executor.loader.project_state(AJOUT).apps.get_model("animateurs", "Qualification")
        ancien_statut.objects.filter(pk=self.statut_id).update(
            couleur_mode="personnalisee", couleur_personnalisee="#8040C0",
        )
        MigrationExecutor(connection).migrate(DEFAUTS)
        statut = Qualification.objects.get(pk=self.statut_id)
        self.assertEqual((statut.couleur_mode, statut.couleur_personnalisee), ("personnalisee", "#8040C0"))
        self.inserer_sans_nouveaux_champs("ancienne version apres reparation")
        self.verifier_donnees_et_application_actuelle()
