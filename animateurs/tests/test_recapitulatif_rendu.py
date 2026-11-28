"""Contrat HTTP -> vrai JS de rendu -> DOM Chromium (sans serveur ni réseau)."""

import datetime
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from animateurs.models import (
    Affectation, Animateur, BaremeApprentissage, BaremeCEE, Centre, Contrat,
    Evenement, HistoriqueStatutAnimateur, Qualification, ReferenceSMIC,
)
from animateurs.services.parametres import get_parametres_structure
from animateurs.services.statuts import situation_statut_pour_date
from animateurs.tests.base import ConnexionTestCase


def navigateur_chromium():
    for name in ("msedge", "chromium", "chromium-browser", "google-chrome"):
        if path := shutil.which(name):
            return path
    edge = Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe"
    return str(edge) if edge.is_file() else None


def rendre_dans_chromium(data, contrats, contract_api=None):
    """Exécute les fonctions de production et leurs CSS, sans lancer leur réseau.

    Seul le démarrage automatique de l'écran est remplacé par un accès aux
    fonctions privées : ni le calcul, ni le rendu, ni les CSS ne sont simulés.
    Les données sont celles du GET Django, pas un JSON réécrit pour le test.
    """
    browser = navigateur_chromium()
    if not browser:
        raise unittest.SkipTest("Chromium/Edge requis pour le test DOM/CSS")
    static = settings.BASE_DIR / "static"
    source = (static / "js/recapitulatif.js").read_text(encoding="utf-8")
    anchor = "    function contractTypePaletteIndex(type) {"
    assert source.count(anchor) == 1
    # Conserver les vrais gestionnaires de clic/changement, sans brancher
    # les sauvegardes ni le chargement initial de la page.
    handlers_start = source.index('    contractsRoot?.addEventListener("change",')
    handlers_end = source.index('    function appliquerStatutContratLocalement(')
    contract_handlers = source[handlers_start:handlers_end]
    source = source.replace(anchor, """
    window.recapTest = {displayCentres, displayEmployees, displayContractsToPrepare, contractLineHtml, totalPrepareLabel,
        applyPrimeSynthesis, setData: (data) => { lastData = data; },
        setContractsData: (data) => { lastContractsData = data; }};
""" + contract_handlers + """
    return;
""" + anchor, 1)
    # Même ordre que base.html : app-layout arrive APRÈS recapitulatif.
    styles = "".join(
        "<style>" + (static / "css" / name).read_text(encoding="utf-8") + "</style>"
        for name in ("common-base.css", "recapitulatif.css", "common-ui.css",
                     "app-layout.css", "navigation-architecture.css")
    )
    payload = json.dumps({"data": data, "contrats": contrats, "contractApi": contract_api}, ensure_ascii=True).replace("<", "\\u003c")
    page = "<!doctype html><meta charset='utf-8'>" + styles + """
<body class="app-body"><main data-recap-root>
<div id="recap-salaries"></div><div id="recap-payroll"></div>
<div id="recap-centres"></div><div id="recap-legende"></div>
<div id="recap-contracts-to-prepare"></div></main><pre id="browser-result"></pre>
<script>""" + (static / "js/ui.js").read_text(encoding="utf-8") + "</script><script>" + source + "</script><script>\nconst payload = " + payload + ";\n" + """
document.addEventListener('DOMContentLoaded', async () => {
    try {
        const api = window.recapTest;
        api.setData(payload.data);
        api.displayEmployees(payload.data);
        api.displayCentres(payload.data);
        const centreRows = [...document.querySelectorAll('#recap-centres tbody tr')].map((row, index) => ({
            id: payload.data.animateurs[index].id,
            paie: row.querySelector('[data-label="Paie"]').textContent,
        }));
        api.setContractsData(payload.contrats);
        api.displayContractsToPrepare(payload.contrats);
        const rows = [...document.querySelectorAll('[data-total-animateur]')].map(row => ({
            id: Number(row.dataset.totalAnimateur),
            cellCount: row.cells.length,
            statut: row.querySelector('.recap-status-value').textContent,
            total: row.querySelector('[data-total-prepare-animateur]').textContent,
            tauxCEE: row.querySelector('[data-cee-daily-rates]').textContent,
            baseCEE: row.cells[8].textContent, cpCEE: row.cells[9].textContent,
            info: row.cells[10].textContent, alertes: [...row.querySelectorAll('.payroll-alert')].map(a => a.textContent),
        }));
        const buttons = [...document.querySelectorAll('.recap-status-update')].map(button => {
            const css = getComputedStyle(button);
            return {height: button.getBoundingClientRect().height, minHeight: css.minHeight,
                padding: css.padding, whiteSpace: css.whiteSpace, border: css.borderTopWidth};
        });
        const absent = [null, undefined, 'pret', '802.82'].map(value => api.totalPrepareLabel({
            total_brut_a_payer: value, total_prepare: null, etat_preparation: 'pret', paie_habituelle: true,
        }));
        const numericWins = api.totalPrepareLabel({total_brut_a_payer: 802.82, total_prepare: 'pret', etat_preparation: 'pret'});
        const zero = api.totalPrepareLabel({total_brut_a_payer: 0, etat_preparation: 'pret'});
        const primeRow = payload.data.animateurs.find(a => a.prenom === 'Maxime');
        let afterPrime = null;
        if (primeRow) {
            api.applyPrimeSynthesis(primeRow.id, {montant_total: '10.00', attributions: []});
            afterPrime = document.querySelector(`[data-total-animateur="${primeRow.id}"] [data-total-prepare-animateur]`).textContent;
        }
        const contractActions = [];
        const contractHeading = document.querySelector('#recap-contracts-to-prepare th:last-child')?.textContent;
        if (payload.contractApi) {
            const requests = [];
            window.apiFetch = async (url, options = {}) => {
                if (options.method && options.method !== 'GET') throw new Error('Écriture interdite dans ce test UX');
                requests.push(url);
                if (!(url in payload.contractApi)) throw new Error('GET inattendu : ' + url);
                return payload.contractApi[url];
            };
            for (const line of payload.contrats.animateurs) {
                const selector = `[data-contract-prepare-row="${line.id}"]`;
                let row = document.querySelector(selector);
                const result = {id: line.id, text: row.cells[row.cells.length - 1].textContent.trim()};
                const choice = row.querySelector('[data-contract-prepare-choice]');
                if (choice) {
                    result.initialChoice = choice.value;
                    result.initialEdit = Boolean(row.querySelector('[data-contract-prepare-edit]'));
                    choice.value = String(line.contrats[1].id);
                    choice.dispatchEvent(new Event('change', {bubbles: true}));
                    row = document.querySelector(selector);
                }
                const action = row.querySelector('[data-contract-prepare-edit], [data-contract-prepare-create]');
                result.action = action.textContent;
                result.contractId = action.dataset.contractId || '';
                const statusStyle = getComputedStyle(row.querySelector('.recap-status-update'));
                const actionStyle = getComputedStyle(action);
                const properties = ['color', 'fontSize', 'lineHeight', 'minHeight', 'padding', 'borderTopWidth', 'textDecorationLine', 'whiteSpace'];
                result.sameStyle = properties.every(key => statusStyle[key] === actionStyle[key]);
                result.height = action.getBoundingClientRect().height;
                action.click();
                await new Promise(resolve => setTimeout(resolve, 0));
                const form = document.querySelector(`[data-contract-prepare-form][data-animateur-id="${line.id}"]`);
                result.formId = form?.dataset.contractId;
                result.formOpened = Boolean(form);
                form?.querySelector('[data-contract-prepare-cancel]').click();
                result.cancelled = !document.querySelector(`[data-contract-prepare-form][data-animateur-id="${line.id}"]`);
                contractActions.push(result);
            }
        }
        const employeeHeaders = [...document.querySelectorAll('#recap-salaries thead th')].map(cell => cell.textContent);
        const employeeFooterCells = document.querySelector('#recap-salaries tfoot tr').cells.length;
        document.querySelector('#browser-result').textContent = JSON.stringify({rows, centreRows, buttons, absent, numericWins, zero, afterPrime, contractHeading, contractActions, employeeHeaders, employeeFooterCells});
    } catch (error) {
        document.querySelector('#browser-result').textContent = JSON.stringify({error: String(error), stack: error.stack});
    }
});
</script></body>"""
    with tempfile.TemporaryDirectory(prefix="recap-dom-") as temporary:
        fixture = Path(temporary) / "recap.html"
        fixture.write_text(page, encoding="utf-8")
        result = subprocess.run(
            [browser, "--headless", "--disable-gpu", "--no-first-run",
             "--disable-background-networking", "--no-proxy-server",
             "--user-data-dir=" + str(Path(temporary) / "profile"),
             "--virtual-time-budget=1000", "--dump-dom", fixture.as_uri()],
            capture_output=True, encoding="utf-8", errors="replace", timeout=40,
        )
        match = re.search(r'<pre id="browser-result">(.*?)</pre>', result.stdout, re.S)
        if not match or not match.group(1):
            raise AssertionError(f"Pas de résultat du navigateur ({result.returncode}) : {result.stderr[-1200:]}")
        rendered = json.loads(html.unescape(match.group(1)))
        if "error" in rendered:
            raise AssertionError(rendered)
        return rendered


class RecapitulatifRaccordementTests(ConnexionTestCase):
    def setUp(self):
        self.structure = get_parametres_structure()
        self.statut = Qualification.objects.create(nom="Stagiaire", est_statut=True)
        self.centre = Centre.objects.create(nom="Centre raccordement", code="RAC")
        self.groupe = Evenement.objects.create(centre=self.centre, nom="Groupe", permanent=True)
        BaremeCEE.objects.create(structure=self.structure, statut=self.statut,
                                 date_effet="2026-01-01", montant_journalier="55.00")
        self.gaspard = self.animateur("Gaspard", "ALLOUCHE")
        HistoriqueStatutAnimateur.objects.create(
            animateur=self.gaspard, statut=self.statut, date_effet="2026-08-18",
            origine="reprise", date_effet_incertaine=True,
        )

    def animateur(self, prenom, nom, **kwargs):
        animateur = Animateur.objects.create(prenom=prenom, nom=nom, **kwargs)
        for day in (19, 27):
            debut = timezone.make_aware(datetime.datetime(2026, 10, day))
            Affectation.objects.create(animateur=animateur, centre=self.centre, evenement=self.groupe,
                                      debut=debut, fin=debut + datetime.timedelta(days=1))
        return animateur

    def get_json(self, endpoint="api_recapitulatif"):
        response = self.client.get(reverse(endpoint), {"date_debut": "2026-10-01", "date_fin": "2026-10-31"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        return response.json()

    def verifier_statut(self, animateur, attendu, source, fiable, date_effet):
        count = HistoriqueStatutAnimateur.objects.count()
        for endpoint in ("api_recapitulatif", "api_contrats_a_preparer"):
            line = next(a for a in self.get_json(endpoint)["animateurs"] if a["id"] == animateur.id)
            self.assertEqual(line["statut"], attendu)
            self.assertEqual(line["statut_source"], source)
            self.assertEqual(line["statut_fiable"], fiable)
            self.assertEqual(line["statut_date_effet"], date_effet)
            self.assertNotIn("statut_incertain", [a["code"] for a in line.get("alertes_paie", [])])
            self.assertNotIn("Statut CEE historique à confirmer", json.dumps(line, ensure_ascii=False))
        self.assertEqual(HistoriqueStatutAnimateur.objects.count(), count)

    def test_gaspard_reprise_seule_statut_connu_dans_les_deux_json(self):
        self.verifier_statut(self.gaspard, "Stagiaire", "reprise", False, "2026-08-18")

    def test_gaspard_manuel_fiable_puis_reprise_identique(self):
        HistoriqueStatutAnimateur.objects.create(
            animateur=self.gaspard, statut=self.statut, date_effet="2026-07-01", origine="manuelle",
        )
        canonique = situation_statut_pour_date(self.gaspard, datetime.date(2026, 10, 15))
        self.assertEqual(canonique.statut, self.statut)
        self.assertTrue(canonique.fiable)
        self.verifier_statut(self.gaspard, "Stagiaire", "manuelle", True, "2026-07-01")

    def test_statut_diplome_sans_historique_dans_les_deux_json(self):
        diplome = Qualification.objects.create(nom="BAFA en cours", statut=self.statut)
        animateur = self.animateur("Automatique", "Diplôme")
        animateur.qualifications.add(diplome)
        self.verifier_statut(animateur, "Stagiaire", "fallback_actuel", False, None)

    def apprentis(self):
        ReferenceSMIC.objects.create(structure=self.structure, date_effet="2026-01-01",
                                     montant_horaire="12.31", montant_mensuel_35h="1867.02")
        for minimum, maximum, taux in ((18, 20, "43.00"), (21, 25, "53.00")):
            BaremeApprentissage.objects.create(structure=self.structure, date_effet="2026-01-01",
                annee_execution=1, age_minimum=minimum, age_maximum=maximum, pourcentage_smic=taux)
        for prenom, naissance in (("Maxime", "2008-08-01"), ("Barbara", "2005-09-01"), ("Jeanne", "2005-10-11")):
            animateur = self.animateur(prenom, "Test", date_naissance=naissance)
            Contrat.objects.create(animateur=animateur, type_contrat=Contrat.TYPE_APPRENTISSAGE,
                date_debut="2026-08-24", date_fin="2028-06-30", annee_execution_initiale=1,
                mode_remuneration=Contrat.REMUNERATION_GRILLE_AUTO, salaire_mensuel_reference="504.10")

    def test_totaux_numeriques_reels_json_global_et_ligne(self):
        self.apprentis()
        for line in self.get_json()["animateurs"]:
            if line["prenom"] not in ("Maxime", "Barbara", "Jeanne"):
                continue
            attendu = 989.52 if line["prenom"] == "Barbara" else 802.82
            self.assertIsInstance(line["total_brut_a_payer"], (int, float))
            self.assertEqual(line["total_brut_a_payer"], attendu)
            self.assertEqual(line["etat_preparation"], "pret")
            self.assertEqual(len(line["remunerations_mensuelles"]), 1)
            response = self.client.get(reverse("api_recapitulatif_animateur", args=[line["id"]]),
                                       {"date_debut": "2026-10-01", "date_fin": "2026-10-31"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["total_brut_a_payer"], attendu)

    def test_json_reel_rendu_par_le_js_et_css_de_production(self):
        self.apprentis()
        rendered = rendre_dans_chromium(self.get_json(), self.get_json("api_contrats_a_preparer"))
        rows = {row["id"]: row for row in rendered["rows"]}
        centres = {row["id"]: row["paie"] for row in rendered["centreRows"]}
        self.assertEqual(rows[self.gaspard.id]["statut"], "Stagiaire")
        self.assertNotIn("Statut CEE historique à confirmer", " ".join(rows[self.gaspard.id]["alertes"]))
        self.assertEqual(rows[self.gaspard.id]["total"], "121,00\xa0€")
        for animateur in Animateur.objects.exclude(pk=self.gaspard.pk):
            row = rows[animateur.id]
            montant = "989,52" if animateur.prenom == "Barbara" else "802,82"
            self.assertEqual(row["total"], montant + "\xa0€")
            self.assertEqual(centres[animateur.id], row["total"])
            self.assertEqual(row["baseCEE"], "—")
            self.assertEqual(row["cpCEE"], "—")
            self.assertEqual(row["info"].count(montant), 1)
            self.assertIn("Minimum légal", row["info"])
        self.assertEqual(rendered["absent"], ["À calculer"] * 4)
        self.assertEqual(rendered["numericWins"], "802,82\xa0€")
        self.assertEqual(rendered["zero"], "0,00\xa0€")
        self.assertEqual(rendered["afterPrime"], "812,82\xa0€")
        self.assertEqual(len(rendered["buttons"]), 8)
        for button in rendered["buttons"]:
            self.assertLess(button["height"], 20)
            self.assertEqual(button["padding"], "0px")
            self.assertEqual(button["border"], "0px")
            self.assertEqual(button["whiteSpace"], "nowrap")

    def test_centres_cdd_mensualise_cee_et_permanent(self):
        cdd = self.animateur("CDD", "Mensuel")
        Contrat.objects.create(
            animateur=cdd, type_contrat=Contrat.TYPE_CDD,
            date_debut="2026-09-01", date_fin="2027-06-30", salaire_mensuel_reference="1850.00",
        )
        permanent = self.animateur("Permanent", "Habituel")
        Contrat.objects.create(
            animateur=permanent, type_contrat=Contrat.TYPE_PERMANENT,
            type_contrat_ref=self.structure.types_contrats.get(code="permanent"),
            date_debut=None, date_fin=None,
        )
        inconnu = self.animateur("CDD", "Incomplet")
        Contrat.objects.create(
            animateur=inconnu, type_contrat=Contrat.TYPE_CDD,
            date_debut="2026-09-01", date_fin="2027-06-30",
            mode_remuneration=Contrat.REMUNERATION_MINIMUM_SMIC,
            mode_temps_travail=Contrat.TEMPS_MENSUEL, heures_mensuelles_reference="151.67",
        )
        # Une sélection de vacances et deux affectations discontinues ne
        # réduisent pas le salaire du mois, déjà calculé par le service commun.
        selection = {"date_debut": "2026-10-19", "date_fin": "2026-10-30"}
        data = self.client.get(reverse("api_recapitulatif"), selection).json()
        contrats = self.client.get(reverse("api_contrats_a_preparer"), selection).json()
        ligne_cdd = next(a for a in data["animateurs"] if a["id"] == cdd.pk)
        self.assertEqual(ligne_cdd["total_brut_a_payer"], 1850)
        self.assertEqual(ligne_cdd["jours_affectation"], 2)
        rendu = rendre_dans_chromium(data, contrats)
        centres = {row["id"]: row["paie"] for row in rendu["centreRows"]}
        totaux = {row["id"]: row["total"] for row in rendu["rows"]}
        self.assertEqual(centres[cdd.pk], totaux[cdd.pk])
        self.assertIn("1\u202f850,00\xa0€", centres[cdd.pk])
        # La colonne centre reste la base CEE, sans ajouter les CP du total.
        self.assertEqual(centres[self.gaspard.pk], "110,00\xa0€")
        self.assertEqual(totaux[self.gaspard.pk], "121,00\xa0€")
        self.assertEqual(centres[permanent.pk], "Paie habituelleSalaire de base hors calcul")
        self.assertIn("Non calculable", centres[inconnu.pk])
