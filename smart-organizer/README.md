# Smart Organizer

Assistant local d'organisation de fichiers, documents, photos et vidéos. 100 % hors ligne.

**État actuel (étape 1)** : moteur Python d'indexation fonctionnel et testé — voir
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) pour l'architecture complète et la feuille de route.
L'interface graphique (Tauri) arrive à l'étape 2 ; pour l'instant le moteur s'utilise en ligne de commande.

## Ce qui fonctionne

- Déclarer des appareils (PC perso, disque externe…) et des dossiers autorisés, les désactiver ou révoquer.
- Ordinateur professionnel refusé tant qu'il n'est pas autorisé explicitement (désactivé par défaut).
- Indexation **en lecture seule** : SHA-256, taille, dates, type, MIME, dimensions et EXIF des photos.
- Réanalyse **incrémentale** : les fichiers inchangés ne sont pas relus.
- Analyse **reprenable** : Ctrl+C, coupure ou plantage → `scan` reprend où il s'était arrêté.
- Fichiers ignorés et erreurs enregistrés avec leur motif ; un fichier disparu est marqué, jamais effacé.
- Doublons exacts entre dossiers et appareils (liste de propositions, aucune suppression).
- Historique des actions, sauvegarde de la base, sortie `--json` pour la future interface.

## Installation (Windows, macOS ou Linux)

Prérequis : Python 3.10 ou plus récent.

```bash
cd engine
python -m venv .venv
# Windows : .venv\Scripts\activate      macOS/Linux : source .venv/bin/activate
pip install -e ".[dev]"
pytest                      # 24 tests
```

## Utilisation

```bash
smart-organizer device add --name "PC perso" --kind personal_computer --compute
smart-organizer folder add --device 1 "C:\Users\celia\Pictures"
smart-organizer folder add --device 1 "C:\Users\celia\Downloads"
smart-organizer device add --name "Disque externe" --kind external_drive
smart-organizer folder add --device 2 "E:\\"
smart-organizer scan              # Ctrl+C pour mettre en pause, relancer pour reprendre
smart-organizer status
smart-organizer duplicates
smart-organizer issues            # fichiers ignorés / en erreur de la dernière analyse
smart-organizer find --kind video --min-size 500000000
smart-organizer history
smart-organizer backup D:\sauvegardes\smart_organizer.db
```

La base est stockée dans `%LOCALAPPDATA%\SmartOrganizer\` (Windows),
`~/Library/Application Support/SmartOrganizer/` (macOS) ou `~/.local/share/SmartOrganizer/` (Linux).
Option `--db chemin` pour en choisir une autre. Aucun fichier n'est écrit dans les dossiers analysés.
