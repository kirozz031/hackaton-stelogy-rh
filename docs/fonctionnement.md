# Formulaires RH — fonctionnement détaillé

Transforme les formulaires RH Word en formulaires web à remplir et à signer par lien.
La RH dépose le Word ; le LLM de Scaleway en extrait les champs (JSON) ; le site les fait vérifier par la RH, publie
le formulaire, le fait remplir par le salarié, le fait valider, invite chaque signataire à son tour par un lien
personnel et génère le PDF final.

## Installation (Windows, PowerShell)

Prérequis : Python 3.11+ et PostgreSQL 13+.

```powershell
py -3.13 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
Copy-Item .env.example .env
```

Renseigner dans `.env` : `DATABASE_URL`, `TEST_DATABASE_URL`, `SCW_SECRET_KEY` (clé de l'API Generative APIs de
Scaleway), `RH_PASSWORD` (mot de passe de l'espace RH) et `SESSION_SECRET` (texte aléatoire long), puis créer la base
et les tables :

```powershell
.venv\Scripts\python -m scripts.init_db
```

`--reset` supprime toutes les données et recharge `db/formulaires_rh_schema.sql`. Une base créée avec une version
précédente du schéma est mise à niveau au démarrage du site, sans perte de données.

## Lancer le site

```powershell
.venv\Scripts\uvicorn app.main:app --reload
```

Puis ouvrir http://localhost:8000 : l'espace RH (`/rh`) et l'espace salarié (`/forms`).

L'espace RH (modèles, dossiers, référentiel, imports) demande le mot de passe `RH_PASSWORD` ; sans lui, il reste
fermé. Après 5 erreurs, la connexion est bloquée un quart d'heure. Les salariés n'ont pas de compte : ils suivent leur
dossier par son lien, et les signataires décident par le leur.

## Démo

Renseigner `DEMO_SIGNER_EMAIL` dans `.env`, puis :

```powershell
.venv\Scripts\python -m scripts.demo
```

Le script importe `docs/rh1_exemple.json` (sans appeler le LLM), garde le DRH comme validateur et seul signataire,
marque les points à vérifier comme vus, publie le modèle et remplace l'e-mail du DRH par `DEMO_SIGNER_EMAIL` : la même
adresse reçoit donc le lien de validation, puis celui de signature. Pour repartir d'une base
vide : `python -m scripts.init_db --reset`.

Sans `SMTP_HOST` ou `SMTP_FROM`, aucun e-mail n'est envoyé : les liens et avis s'affichent dans la console du serveur.

## Importer un formulaire Word

Depuis l'espace RH (bloc « Importer un formulaire Word »), ou en ligne de commande :

```powershell
.venv\Scripts\python -m scripts.import_docx "Rh1 - demande de recrutement.docx"
```

`--json` écrit le JSON produit à côté du Word, sans rien importer. N'importer que des modèles vierges : le contenu du
Word est envoyé à Scaleway.

1. Le Word (.docx, 5 Mo maximum) est converti en HTML compact par `mammoth` : les images deviennent `[IMG]` (étoiles
   de notation), les cases à cocher `☐`. Fichier vide, illisible, ancien `.doc` ou trop long : message clair.
2. Le LLM (`app/analyse.py` : consigne + exemple `docs/rh10_exemple.json`) propose les formulaires, champs, conditions
   d'affichage et signataires. Les rôles connus sont lus dans `role_holders`.
3. La réponse est normalisée. Ce qui est sûr est corrigé (clés, values en texte, `[IMG]`, écriture des rôles connus,
   doublons, signature du salarié). Ce qui est douteux devient un point à vérifier. Un champ inutilisable est mis de
   côté dans « textes non transformés » au lieu de faire échouer l'import.
4. Chaque formulaire du Word devient un modèle brouillon ; le Word d'origine est conservé et téléchargeable.

Les tokens consommés sont cumulés dans `compteur_tokens.json` (hors git) ; au-delà de `BUDGET_TOKENS`, l'analyse est
bloquée.

## Vérifier et publier

La publication est refusée tant qu'il reste un point à vérifier : doutes du LLM sur un champ ou un signataire, et
« Signataires et ordre proposés d'après la mise en page du Word : à confirmer ». La RH corrige si besoin, puis clique
sur « Vérifié » ; l'historique des points vérifiés reste visible. Un signataire absent du référentiel se retire, ou
s'ajoute au référentiel avec le nom et l'e-mail saisis par la RH (aucune adresse n'est devinée). La RH choisit aussi
le rôle qui valide les formulaires soumis : sans validateur, pas de publication. Un modèle sans signataire est
accepté : le dossier est terminé dès la validation (ex. évaluation RH10).

Dans un brouillon, la RH peut renommer le formulaire et ses champs, changer un type et ses choix (un par ligne),
poser ou retirer une condition d'affichage (« visible si tel champ = telle réponse »), rendre un champ obligatoire,
ajouter ou supprimer un champ, et réordonner les signataires.

## Versions des modèles

Une version publiée ne se modifie plus. « Modifier : créer la version N+1 » ouvre un brouillon copié de la version en
service ; les salariés continuent de remplir celle-ci jusqu'à la publication du brouillon. Publier archive alors la
version précédente : son ancien lien mène à la nouvelle, et les dossiers déjà soumis gardent leur version.

## Référentiel des signataires

Page « Référentiel » de l'espace RH : qui tient chaque rôle (nom et e-mail), ajout d'un rôle. Un changement vaut pour
les dossiers soumis ensuite ; un dossier déjà soumis garde les noms et adresses copiés à sa soumission.

## Circuit de validation et de signature

1. Le demandeur soumet le formulaire avec son nom et son e-mail : le dossier passe « En attente de validation » et
   seul le validateur reçoit un lien.
2. Le validateur relit le formulaire et clique « Valider » ou « Refuser » (motif facultatif). Refus : « Validation
   refusée », aucun signataire n'est sollicité, le demandeur est prévenu par e-mail.
3. Après validation, les signataires sont invités un par un, dans l'ordre du modèle : chaque signature invite le
   suivant. Un refus arrête le circuit (« Signature refusée ») et prévient le demandeur.
4. À la dernière signature, le dossier passe « Signé » et le demandeur reçoit le lien du PDF.

Chaque lien est créé quand son étape devient active, valable 7 jours, et ne sert qu'à une décision. Ouvrir le lien ne
décide rien ; un double clic n'enregistre qu'une décision et n'invite personne deux fois. Les modèles publiés avant le
circuit n'ont pas de validateur : le DRH valide leurs nouveaux dossiers. Plus de 30 liens inexistants essayés depuis
une même adresse en un quart d'heure : la page de signature répond « Trop de tentatives ». Le jeton
n'apparaît pas dans le journal d'accès du serveur (remplacé par `/sign/***`).

## Brouillon du demandeur

« Enregistrer le brouillon » garde les réponses en base, sans exiger les champs obligatoires (l'e-mail suffit ; les
valeurs saisies doivent quand même être du bon type). Le demandeur reçoit par e-mail un lien personnel pour reprendre
son brouillon depuis n'importe quel appareil, le compléter, l'enregistrer à nouveau, puis l'envoyer : le circuit
démarre alors comme pour un envoi direct. Les pièces jointes ne sont pas gardées : elles se joignent à l'envoi.

Seule l'empreinte du jeton est stockée. Un brouillon n'apparaît ni dans les dossiers des RH ni à l'adresse d'un
dossier. Si les RH publient une nouvelle version entre-temps, le brouillon se poursuit sur elle (les réponses des
champs qui existent encore sont reprises). Un brouillon ne s'envoie qu'une fois ; son lien mène ensuite au suivi du
dossier.

## Suivi des dossiers par les RH

Page « Dossiers » de l'espace RH : tous les dossiers, filtrables par état. Sur un dossier en cours :

- « Renvoyer un nouveau lien » à l'étape en cours (lien expiré, e-mail non parti ou perdu) : l'ancien lien ne marche
  plus, le circuit n'avance pas.
- « Annuler le dossier » (motif facultatif) : plus aucune décision possible, le demandeur est prévenu.

Un e-mail qui n'est pas parti laisse l'étape en attente, marquée « e-mail non envoyé ».

## Intégrité et historique

À la soumission, le dossier garde sa propre copie du formulaire et une empreinte SHA-256 de son contenu (formulaire,
demandeur, réponses, empreinte de chaque pièce jointe). Chaque événement (soumission, lien créé, e-mail envoyé ou
échoué, validation, signature, refus, renvoi, annulation, fin) entre dans un journal chaîné : chaque ligne contient
l'empreinte de la précédente, et la base refuse de modifier ou d'effacer le journal.

À chaque affichage, le site recalcule tout et indique « Intégrité vérifiée » ou « Altération détectée » (contenu,
pièce jointe, journal, décision ou état modifiés hors du circuit). L'empreinte figure aussi dans le PDF, avec
l'historique, et dans l'e-mail de fin envoyé au demandeur, qui en garde ainsi une trace hors du site. Les dossiers
soumis avant cette fonction n'ont pas d'empreinte.

## Importer un JSON déjà produit

Depuis l'espace RH (« Importer un JSON déjà produit »), ou en ligne de commande :

```powershell
.venv\Scripts\python -m scripts.import_json docs\rh1_exemple.json
```

Ici rien n'est corrigé : en cas d'erreur, la liste des problèmes est affichée et rien n'est enregistré.

## Tests

```powershell
.venv\Scripts\python -m pytest
```

Les tests utilisent `TEST_DATABASE_URL` et vident cette base à chaque lancement. Le LLM y est simulé : aucun appel
à Scaleway, aucun token consommé.

## Précisions sur le contrat JSON

- `table` : `options.columns` = liste de `{key, label, type}`, avec `type` parmi `short_text`, `long_text`, `date`,
  `number`, `amount`, `yes_no`, `single_choice`. Une colonne `single_choice` porte ses choix directement :
  `choices` = liste de `{value, label}` (liste déroulante dans chaque ligne, ex. une note de 1 à 4).
  `options.rows` (facultatif) = liste de `{key, label}` pour des lignes fixes, par exemple Fixe / Variable.
  Sans `rows`, le salarié ajoute lui-même ses lignes. Un `required` sur une colonne est ignoré : seul celui du
  champ compte (au moins une case remplie).
- Choix (`options.choices` d'un champ, `choices` d'une colonne) : `value` et `label` sont toujours des textes non
  vides, par exemple `"1"` et non `1`.
- `visible_if` : `eq` et `in` pour un oui/non, un choix unique, un nombre ou un texte ; `contains` seulement pour un
  choix multiple. Un champ peut dépendre d'un champ lui-même conditionnel.
- `attachment` : PDF, JPG, PNG, Word (.docx) ou Excel (.xlsx), 5 Mo maximum ; le début du fichier doit
  correspondre à son extension. Fichier stocké dans `uploads/` (hors git).
- `validator` (facultatif à l'import, obligatoire pour publier) : rôle de `role_holders` qui valide chaque dossier
  soumis avant les signatures.
- `notes` (facultatif) : points à vérifier qui ne portent sur aucun champ précis, ajoutés par l'analyse du Word.
  `reviewed` : historique des points marqués comme vérifiés par la RH, ajouté par le site.

## Routes

| Route | Rôle |
|---|---|
| `POST /templates/import-docx` | Import d'un Word analysé par le LLM : 201 avec les ids, ou 422 avec les problèmes |
| `POST /templates/import` | Import du JSON : 201 avec les ids, ou 422 avec la liste des problèmes |
| `GET /rh/login`, `POST /rh/login`, `POST /rh/logout` | Connexion à l'espace RH (toutes les routes `/rh` et `/templates` la demandent) |
| `GET /rh`, `GET /rh/templates/{id}` | Liste des modèles et de leurs versions ; aperçu, points à vérifier et corrections d'un brouillon |
| `POST /rh/templates/{id}/edit` | Titre, libellé, type et choix, condition, obligatoire, ajout ou suppression d'un champ, signataires et ordre, validateur, point vérifié |
| `POST /rh/templates/{id}/new-version` | Brouillon de la version suivante (ou celui déjà ouvert) |
| `POST /rh/templates/{id}/role-holders` | Ajout d'un rôle au référentiel depuis un brouillon |
| `GET /rh/templates/{id}/source` | Word d'origine du modèle |
| `POST /rh/templates/{id}/publish` | Publication (refusée s'il reste un point à vérifier, sans validateur, ou avec un rôle hors référentiel) ; archive la version précédente |
| `GET /rh/referentiel`, `POST /rh/referentiel` | Référentiel : `action=update` (nom, e-mail d'un rôle) ou `add` |
| `GET /rh/dossiers`, `GET /rh/dossiers/{id}` | Dossiers (`?statut=` pour filtrer) ; dossier avec e-mails, actions et historique |
| `POST /rh/dossiers/{id}/resend`, `POST /rh/dossiers/{id}/cancel` | Nouveau lien pour l'étape en cours ; annulation (`reason` facultatif) |
| `GET /forms`, `GET /forms/{id}` | Formulaires publiés, formulaire à remplir (une version archivée renvoie vers la version en service) |
| `POST /forms/{id}/submit` | Soumission revérifiée côté serveur, puis invitation du validateur |
| `POST /forms/{id}/draft` | Premier enregistrement d'un brouillon ; son lien de reprise part par e-mail |
| `GET /brouillons/{token}`, `POST /brouillons/{token}` | Reprise du brouillon (formulaire pré-rempli) ; nouvel enregistrement |
| `POST /brouillons/{token}/submit` | Envoi du brouillon : il devient le dossier, revérifié comme une soumission |
| `GET /submissions/{id}` | Suivi du dossier, intégrité et historique |
| `GET /submissions/{id}/pdf` | PDF du dossier terminé, avec empreinte et historique |
| `GET /sign/{token}`, `POST /sign/{token}` | Lecture seule du dossier, puis décision : `decision=approve` (valider ou signer) ou `refuse` (+ `reason` facultatif) |
