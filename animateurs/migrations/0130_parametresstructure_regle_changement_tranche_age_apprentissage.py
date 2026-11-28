from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("animateurs", "0129_remove_propositiondisponibilitedate_est_disponible_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="parametresstructure",
            name="regle_changement_tranche_age_apprentissage",
            field=models.CharField(
                choices=[
                    ("mois_suivant", "Au 1er jour du mois suivant l’anniversaire — règle légale"),
                    ("jour_anniversaire", "Dès le jour de l’anniversaire — disposition plus favorable"),
                ],
                default="mois_suivant",
                db_default="mois_suivant",
                max_length=24,
                verbose_name="application du changement de tranche d’âge apprentissage",
            ),
        ),
    ]
