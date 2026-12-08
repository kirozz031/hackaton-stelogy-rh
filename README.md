# Formulaires RH

> Projet réalisé en 24h lors du hackathon stelogy, en équipe de 2 personnes.

Les formulaires RH (demandes, validations) circulent en Word et par e-mail : versions perdues,
signatures difficiles à suivre. Cet outil les transforme en formulaires web avec un circuit
de validation et de signature par lien.

## Fonctionnalités

- **Import Word** : un LLM analyse le .docx et génère le formulaire web (champs, conditions, tableaux)
- **Espace RH** : relecture, corrections et publication des modèles, suivi des dossiers
- **Circuit de signature** : validation puis signatures une par une, par lien sécurisé, refus avec motif
- **PDF** du dossier signé, avec contrôle d'intégrité (empreinte SHA-256 et journal chaîné)

## Stack

Python · FastAPI · PostgreSQL · Jinja2 · LLM (Scaleway Generative APIs) · xhtml2pdf · pytest

## Ma contribution

- **Site web** : développé la génération du formulaire web à partir du JSON produit par le LLM
  (champs affichés ou masqués selon les réponses, tableaux à remplir, vérification des saisies)
- **Parcours de signature** : mis en place l'envoi par e-mail d'un lien personnel à chaque signataire
  de la direction, avec validation puis signatures dans l'ordre

![Aperçu](docs/apercu.png)
<img width="3840" height="1458" alt="Screenshot From 2026-12-08 14-53-10" src="https://github.com/user-attachments/assets/e963246c-159e-4221-910a-d1aa9cbea397" />
<img width="3840" height="1458" alt="Screenshot From 2026-12-08 14-52-43" src="https://github.com/user-attachments/assets/50e7442e-8521-4d51-ab7d-09db1a32d069" />
<img width="3840" height="1239" alt="Screenshot From 2026-12-08 14-52-25" src="https://github.com/user-attachments/assets/1d24194e-acda-4e58-ab6d-938604e232a9" />

