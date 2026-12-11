# Smart Organizer — Architecture technique

Version 0.1 — 10 décembre 2026
Statut : architecture cible + MVP « connexion des dossiers et indexation » implémenté et testé.

Ce document fixe les choix structurants avant de coder les modules suivants. Ce qui est
**implémenté** est signalé par ✅, ce qui est **prévu** par 🔜. Rien de ce qui est marqué 🔜
n'existe encore dans le code.

---

## 1. Analyse des besoins

### 1.1 Principes non négociables (repris de la demande)

| # | Principe | Traduction technique |
|---|----------|----------------------|
| P1 | 100 % local, hors ligne | Aucun appel réseau pendant l'analyse. Les modèles sont téléchargés une seule fois, vérifiés par SHA-256, puis utilisés hors ligne. |
| P2 | Ne jamais supprimer automatiquement | Le moteur n'a **aucune** fonction de suppression appelable sans un jeton de confirmation émis par l'interface après action explicite de l'utilisatrice. Suppression = corbeille du système, jamais `unlink` direct. |
| P3 | Originaux conservés | Les analyses ouvrent les fichiers en lecture seule (`rb`). Renommer/déplacer passe par un plan d'opérations prévisualisé, journalisé et annulable. |
| P4 | Incrémental | Index (taille, mtime) + SHA-256 ; un fichier inchangé n'est jamais relu. Chaque module d'analyse a un numéro de version : seuls les fichiers non analysés par la version courante sont retraités. |
| P5 | Traçabilité | Journal append-only `action_log`, table `scan_issues` pour chaque fichier ignoré ou en erreur. |
| P6 | Contrôle des accès | Autorisation par appareil et par dossier, révocable. Ordinateur professionnel désactivé par défaut. |
| P7 | Biométrie protégée | Reconnaissance faciale désactivée par défaut, base biométrique séparée et chiffrée, suppression complète en un clic. |

### 1.2 Volumétrie visée

- 100 000 à 1 000 000 de fichiers, 0,5 à 5 To au total.
- Photos : 20 000 à 200 000. Vidéos : quelques milliers, souvent > 500 Mo.
- Contrainte : une réanalyse quotidienne doit prendre quelques secondes à quelques minutes,
  pas des heures. Mesure sur le MVP : 20 000 fichiers / 1,8 Go → premier passage 4,3 s
  (cache disque chaud), deuxième passage 0,6 s sans aucune relecture.

### 1.3 Découpage en modules fonctionnels

1. Appareils et dossiers autorisés ✅ (MVP)
2. Indexation incrémentale ✅ (MVP)
3. Doublons exacts ✅ (MVP, requêtes SHA-256)
4. Documents : OCR, classification, extraction, renommage proposé 🔜
5. Photos : qualité, doublons visuels, contenu 🔜
6. Galerie et recherche 🔜
7. Visages et personnes (avec consentement) 🔜
8. Événements et chronologie 🔜
9. Téléchargements 🔜
10. Téléphone Samsung (MTP puis appli compagnon) 🔜
11. Opérations sur fichiers (déplacer, renommer, transférer, corbeille) avec simulation 🔜
12. Automatisations et planification 🔜
13. Interface Tauri 🔜

---

## 2. Architecture générale

```
┌──────────────────────────── Interface (Tauri v2) ─────────────────────────────┐
│  Svelte/TypeScript : Tableau de bord, Appareils, Documents, Photos, Personnes… │
│  Rust (shell Tauri) : fenêtres, dialogue de sélection de dossiers, keychain    │
└──────────────────────────────┬─────────────────────────────────────────────────┘
                               │ JSON-RPC 2.0 sur stdin/stdout (aucun port réseau)
┌──────────────────────────────▼─────────────────────────────────────────────────┐
│                     Moteur Python (« sidecar »)                                │
│  api/        Dispatcher JSON-RPC, validation des paramètres, jetons de confirm.│
│  jobs/       File de tâches persistante, workers, pause/reprise, priorités     │
│  devices/    Appareils, dossiers, droits, espace disque, détection USB/réseau  │
│  indexing/   Parcours, empreintes, métadonnées, issues                ✅       │
│  documents/  OCR, classification, extraction, règles, renommage                │
│  photos/     Qualité, pHash, similarité, contenu (CLIP)                        │
│  faces/      Détection, embeddings, regroupement, identités (base chiffrée)    │
│  events/     Regroupement temporel/GPS, propositions d'événements              │
│  search/     FTS5 + embeddings + analyseur de requêtes en langage naturel      │
│  operations/ Plans de déplacement/renommage/transfert, simulation, annulation  │
│  phone/      MTP (Windows WPD / libmtp), passerelle appli compagnon            │
│  models/     Gestionnaire de modèles locaux (catalogue, téléchargement, hash)  │
│  security/   Politique d'autorisations, chiffrement, consentement              │
│  db/         SQLite, migrations, sauvegarde                         ✅         │
└────────────────────────────────────────────────────────────────────────────────┘
          │ lecture seule                          │ lecture/écriture
   Fichiers sources (PC, disque, téléphone)   %LOCALAPPDATA%/SmartOrganizer/
                                                 smart_organizer.db, faces.db (chiffrée),
                                                 thumbnails/, models/, backups/
```

### 2.1 Pourquoi un moteur séparé de l'interface

- Le moteur est testable sans interface (CLI + pytest). C'est ce qui permet de prouver que
  chaque module fonctionne avant de le brancher sur un écran.
- La CLI `smart-organizer --json …` est **exactement** le contrat que l'interface appellera :
  pas de logique dupliquée, pas de bouton sans action.
- Le moteur peut tourner sur une autre machine (appareil de calcul) sans changer de code.

### 2.2 Communication interface ↔ moteur

- **Choix : JSON-RPC 2.0 sur stdin/stdout** du processus sidecar lancé par Tauri
  ([mécanisme sidecar de Tauri v2](https://v2.tauri.app/develop/sidecar/)).
- Aucun port TCP ouvert sur la machine → aucune surface d'attaque réseau, aucun autre
  programme local ne peut parler au moteur.
- Les notifications de progression sont des messages JSON-RPC sans `id` envoyés par le moteur.
- Les opérations destructrices (suppression vers corbeille) exigent un `confirmation_token`
  à usage unique, émis par le moteur lors de la prévisualisation et renvoyé par l'interface
  uniquement après clic explicite. Le token lie la liste exacte des fichiers et leurs SHA-256 :
  si un fichier a changé entre-temps, l'opération est refusée.

### 2.3 Tâches en arrière-plan et reprise

- Table `jobs` persistante (type, paramètres, état, progression, priorité, appareil de calcul).
- Chaque job est découpé en lots validés en base (transaction par lot). Un arrêt brutal
  perd au plus le lot en cours. **Déjà appliqué à l'indexation ✅** : interruption par
  Ctrl+C, bouton pause ou plantage → reprise sans retraiter les lots validés (testé).
- Workers : 1 thread d'E/S pour le parcours, un pool de processus pour le CPU (empreintes,
  OCR, vision), un seul worker GPU pour éviter la saturation mémoire.
- Priorité : interactive (recherche, aperçu) > analyse de nouveaux fichiers > réanalyse.
- Mode « économie » : pause automatique sur batterie ou si l'utilisatrice utilise la machine
  (charge CPU > seuil), réglable.

---

## 3. Choix technologiques

| Besoin | Choix | Alternative écartée | Raison |
|--------|-------|---------------------|--------|
| Moteur | **Python 3.11+** | Rust/Go | Écosystème IA/vision imbattable ; le Rust reste côté shell Tauri. |
| Base | **SQLite (WAL) + FTS5** | PostgreSQL | Zéro installation, un fichier, sauvegarde simple, lecture concurrente pendant les scans. |
| Recherche vectorielle | **sqlite-vec** (extension) ou NumPy en mémoire | Serveur vectoriel | Quelques centaines de milliers de vecteurs tiennent en RAM ; rester dans SQLite. |
| Interface | **Tauri v2** + Svelte + TypeScript | Electron | Binaire ~10 Mo contre ~150 Mo, RAM bien plus faible, WebView système, permissions fines. |
| Empaquetage moteur | PyInstaller (sidecar) | Python système | L'utilisatrice n'installe pas Python. |
| Images | **OpenCV**, Pillow, pillow-heif (HEIC Samsung/iPhone), rawpy (RAW) | — | OpenCV pour l'analyse, Pillow pour EXIF et miniatures. |
| Vidéos | **ffprobe/ffmpeg** (binaire embarqué) | OpenCV seul | Métadonnées fiables, extraction d'images clés. |
| Inférence | **ONNX Runtime** (CPU ; DirectML/CUDA/CoreML si présents) | PyTorch | Plus léger à distribuer, accélération GPU multi-plateforme. |
| PDF | **PyMuPDF** | pdfminer | Texte natif rapide + rendu de pages pour l'OCR des scans. |

### 3.1 Modèles locaux retenus

Tous exécutés via ONNX Runtime, téléchargés une seule fois depuis une source officielle,
vérifiés par SHA-256, stockés dans `models/`. Aucun n'appelle d'API.

| Tâche | Léger (PC modeste) | Puissant (GPU / 16 Go+) | Licence à vérifier avant distribution |
|-------|-------------------|-------------------------|-----------|
| OCR | **Tesseract 5** (`fra`+`eng`) | **PaddleOCR** (PP-OCR, ONNX) ou docTR | Apache 2.0 |
| Classification documents | Règles + mots-clés pondérés (organismes, intitulés) + **TF-IDF / régression logistique** entraînée sur les corrections de l'utilisatrice | + embeddings multilingues **multilingual-e5-small** (zéro-shot puis apprentissage) | MIT |
| Extraction (dates, montants, émetteur, SIREN…) | Expressions régulières + dictionnaire d'organismes (CAF, CPAM, DGFiP, URSSAF, préfectures, banques) | + petit LLM local optionnel (llama.cpp, 3–4 B quantisé) pour les cas ambigus | selon modèle |
| Contenu des photos | **CLIP ViT-B/32** (open_clip, ONNX) en zéro-shot sur les catégories | CLIP ViT-L/14 ou SigLIP | MIT / Apache |
| Qualité photo | **Algorithmes classiques OpenCV** (variance du Laplacien, FFT, histogramme) | + modèle esthétique (ex. NIMA) en indicateur secondaire | — |
| Doublons visuels | **pHash/dHash** (imagehash) + distance de Hamming | + similarité d'embeddings CLIP | BSD |
| Détection de visages | **YuNet** (OpenCV Zoo) | **SCRFD** (InsightFace) | MIT / voir note |
| Embeddings visages | **SFace** (OpenCV Zoo) | **ArcFace** (InsightFace `buffalo_l`) | Apache 2.0 / voir note |
| Regroupement visages | **HDBSCAN** sur distance cosinus | idem + Chinese Whispers | BSD |

Note licences : les poids pré-entraînés d'InsightFace sont publiés pour un usage non
commercial / recherche. Pour un usage strictement personnel c'est acceptable, mais le
réglage par défaut sera **YuNet + SFace** (OpenCV Zoo), dont les licences sont permissives.
À revérifier au moment de l'intégration.

### 3.2 Gestionnaire de modèles 🔜

- Catalogue JSON embarqué : nom, tâche, taille, URL, SHA-256, licence, exigences matérielles.
- Actions : installer, vérifier (re-hash), mettre à jour (nouvelle version côte à côte),
  supprimer. Le téléchargement est la **seule** opération réseau de l'application et
  nécessite un clic. Un mode « hors ligne strict » désactive totalement le réseau.
- Installation hors ligne possible depuis un dossier (clé USB).

### 3.3 Détection matérielle 🔜

Au démarrage : cœurs CPU, RAM (psutil), GPU (ONNX Runtime providers disponibles, VRAM si
lisible), espace disque libre de `appdata`. Profil choisi automatiquement :

| Profil | Condition | Modèles |
|--------|-----------|---------|
| Économe | RAM < 8 Go | Tesseract, CLIP B/32 sur demande, YuNet/SFace, 1 worker |
| Standard | 8–16 Go, pas de GPU | idem, 2–4 workers |
| Performant | GPU compatible ou RAM ≥ 16 Go | PaddleOCR, CLIP L/14, LLM local optionnel |

---

## 4. Appareils, stockage et calcul

### 4.1 Modèle

- **Appareil** (`devices`) : type (`personal_computer`, `work_computer`, `external_drive`,
  `android_phone`, `network_share`), rôle **source** et/ou **calcul**, interrupteur d'accès,
  date de révocation. ✅
- **Dossier autorisé** (`folders`) : racine d'analyse, exclusions, droit de modification
  (désactivé par défaut). Aucun fichier en dehors d'un dossier autorisé n'est lu. ✅
- **Espace disque** : total/utilisé/libre via `shutil.disk_usage` quand le volume est monté. ✅
- **Disque externe** : identifié par numéro de série de volume, pour le reconnaître même si
  la lettre de lecteur change. Débranché = « hors ligne », ses fichiers restent dans l'index
  et **ne sont pas** marqués disparus (testé ✅).

### 4.2 Calcul déporté (appareil de calcul ≠ appareil de stockage) 🔜

Mode par défaut : **tout sur l'ordinateur personnel**. Le calcul déporté est une option.

- Le moteur « calcul » s'exécute sur la machine puissante et lit les fichiers via un partage
  temporaire (SMB en lecture seule, authentifié) ou via un agent Smart Organizer léger sur
  la machine source qui sert les fichiers sur le réseau local en **TLS mutuel** (certificats
  appairés par QR code / code à 6 chiffres), avec jeton expirant.
- Seuls les **résultats** (empreintes, texte OCR, embeddings) reviennent dans la base de
  l'ordinateur personnel. Les fichiers ne sont pas copiés durablement : traitement en
  mémoire ou fichier temporaire effacé immédiatement.
- Découverte réseau : mDNS/zeroconf limité au réseau local, désactivable.

### 4.3 Ordinateur professionnel (Kuba)

- **Désactivé par défaut** ✅ : impossible d'ajouter un appareil de type `work_computer`
  tant que le réglage `allow_work_computer` n'est pas activé explicitement ; désactiver le
  réglage révoque immédiatement l'appareil et bloque les analyses (testé ✅).
- L'interface affichera, avant activation, un avertissement : ne rien installer et ne
  transférer aucune donnée personnelle sur ce poste sans l'accord écrit du service
  informatique de l'entreprise.
- Recommandation : ne pas l'utiliser. Le profil « Standard » sur un PC personnel suffit
  pour toutes les fonctions ; seule la vitesse change.

---

## 5. Structure du projet

```
smart-organizer/
├── docs/
│   └── ARCHITECTURE.md              ce document
├── engine/                          moteur Python
│   ├── pyproject.toml
│   ├── smart_organizer/
│   │   ├── cli.py                   ✅ CLI + sortie JSON (contrat de l'interface)
│   │   ├── db/
│   │   │   ├── database.py          ✅ connexion, migrations, journal, sauvegarde
│   │   │   └── migrations/0001_initial.sql ✅
│   │   ├── devices/registry.py      ✅ appareils, dossiers, autorisations, espace
│   │   ├── indexing/
│   │   │   ├── scanner.py           ✅ parcours incrémental et reprenable
│   │   │   ├── metadata.py          ✅ SHA-256, type, MIME, EXIF, dimensions
│   │   │   └── queries.py           ✅ résumé, doublons exacts, recherche simple
│   │   ├── api/        🔜 serveur JSON-RPC (stdio)
│   │   ├── jobs/       🔜 file de tâches persistante
│   │   ├── documents/  🔜 ocr.py, classifier.py, extractors/, rules.py, naming.py
│   │   ├── photos/     🔜 quality.py, phash.py, similarity.py, content.py, thumbnails.py
│   │   ├── faces/      🔜 detect.py, embed.py, cluster.py, identities.py, store.py
│   │   ├── events/     🔜 clustering.py, naming.py
│   │   ├── search/     🔜 fts.py, query_parser.py, vectors.py
│   │   ├── operations/ 🔜 plan.py, executor.py, undo.py, trash.py
│   │   ├── phone/      🔜 mtp_windows.py, mtp_libmtp.py, companion.py
│   │   ├── models/     🔜 catalog.json, manager.py, hardware.py
│   │   └── security/   🔜 policy.py, crypto.py, consent.py
│   └── tests/
│       └── test_indexing.py         ✅ 24 tests
├── app/                             🔜 interface Tauri v2
│   ├── src/                         Svelte + TypeScript (une page par menu)
│   └── src-tauri/                   Rust, configuration sidecar, permissions
└── android-companion/               🔜 appli Kotlin (optionnelle)
```

---

## 6. Schéma de la base de données

Deux fichiers :

- `smart_organizer.db` : index, documents, photos, événements, journal.
- `faces.db` : **données biométriques uniquement**, chiffrée (SQLCipher, clé dans le
  trousseau du système : Windows Credential Manager / macOS Keychain / Secret Service).
  Supprimer la reconnaissance faciale = supprimer ce fichier + la clé. Rien de biométrique
  n'est stocké dans la base principale.

Versionnage par `PRAGMA user_version`, migrations SQL numérotées appliquées au démarrage ✅.

### 6.1 Tables implémentées (migration 0001) ✅

| Table | Rôle | Colonnes clés |
|-------|------|---------------|
| `settings` | Réglages clé/valeur | `allow_work_computer`… |
| `devices` | Appareils | `kind`, `is_source`, `is_compute`, `enabled`, `volume_serial`, `revoked_at` |
| `folders` | Dossiers autorisés | `device_id`, `path`, `enabled`, `allow_modify`, `exclude_patterns` |
| `scan_runs` | Exécutions d'analyse | `status` (running/interrupted/completed/failed), compteurs, `resumed_count` |
| `files` | Index | `folder_id`, `rel_path`, `kind`, `mime_type`, `size_bytes`, `mtime_ns`, `sha256`, `status` (present/missing), `last_seen_scan_id`, `width`, `height`, `taken_at`, `camera_model`, `analysis_version` |
| `scan_issues` | Ignorés/erreurs | `scan_id`, `rel_path`, `severity`, `reason`, `detail` |
| `action_log` | Historique append-only | `action`, `target`, `details` JSON, `reversible`, `undo_data`, `undone_at` |

### 6.2 Tables prévues 🔜

```sql
-- Documents
document_categories(id, parent_id, name, folder_template, is_builtin, enabled)
document_rules(id, category_id, kind['keyword','regex','issuer','filename'], pattern, weight, enabled)
documents(file_id PK→files, category_id, category_confidence, doc_type, issuer, doc_date,
          period_start, period_end, is_complete, is_legible, page_count,
          suggested_name, suggested_path, user_validated, model_version)
document_fields(id, file_id, field, value, confidence, source['regex','model','user'])
document_text USING fts5(text, file_id UNINDEXED, tokenize='unicode61 remove_diacritics 2')

-- Photos et vidéos
media(file_id PK, duration_s, codec, gps_lat, gps_lon, orientation, thumbnail_path,
      phash, dhash, clip_vector BLOB, model_version)
photo_quality(file_id PK, sharpness, motion_blur, exposure_mean, under_exposed, over_exposed,
              noise, resolution_ok, compression_score, flags JSON, explanation TEXT)
similarity_groups(id, kind['exact','near_identical','similar','burst','resized','edited'])
similarity_members(group_id, file_id, distance, is_best_candidate)
labels(id, name, is_builtin)                      -- famille, voyage, nourriture…
file_labels(file_id, label_id, confidence, source['model','user'], user_confirmed)

-- Événements
events(id, title, kind, start_at, end_at, place_name, gps_lat, gps_lon, status['proposed','confirmed'], user_renamed)
event_files(event_id, file_id)

-- Albums virtuels (aucune copie physique)
albums(id, name, kind['person','relation','event','custom','smart'], query JSON)
album_files(album_id, file_id)

-- Opérations sur fichiers
operation_plans(id, created_at, kind['move','rename','transfer','trash'], status['draft','simulated','approved','executed','undone','failed'], confirmation_token_hash)
operation_items(id, plan_id, file_id, src_path, dst_path, src_sha256, dst_sha256_verified, conflict_resolution, status, error)

-- Tâches et automatisations
jobs(id, type, params JSON, status, priority, progress, compute_device_id, created_at, started_at, finished_at, error)
automations(id, type, enabled, schedule, scope_device_id, scope_folder_id, last_run_at)

-- Téléphone
phone_snapshots(id, device_id, model, storage_total, storage_free, sd_card_present, taken_at)
```

### 6.3 Base biométrique `faces.db` (chiffrée) 🔜

```sql
consent(id, feature_enabled, enabled_at, disabled_at, text_version)
persons(id, first_name, last_name, relation, category['famille','amis','travail','autre'],
        comment, created_at, consent_note, exclude_from_recognition)
faces(id, file_id, bbox, det_score, embedding BLOB, cluster_id, person_id,
      assignment['auto_suggested','user_confirmed','user_rejected'], model_version)
clusters(id, representative_face_id, size, threshold_used)
face_rejections(face_id, person_id)          -- « ce n'est pas elle » : jamais reproposé
```

Les `file_id` y sont de simples références : supprimer `faces.db` n'affecte pas l'index.

---

## 7. Indexation (MVP) — comportement détaillé ✅

1. Vérifie que le dossier **et** l'appareil sont autorisés (ordinateur pro : réglage requis).
2. Vérifie que la racine est accessible ; sinon arrêt sans rien marquer « disparu ».
3. Reprend l'exécution `running`/`interrupted` existante, sinon en crée une.
4. Parcours itératif trié, **sans suivre les liens symboliques**.
5. Exclusions par défaut (`$RECYCLE.BIN`, `System Volume Information`, `.Trash*`,
   `Thumbs.db`, `desktop.ini`, `.DS_Store`…) + motifs propres au dossier. La base
   Smart Organizer elle-même est toujours ignorée.
6. Pour chaque fichier :
   - déjà vu dans cette exécution (reprise) → passé ;
   - taille et mtime identiques → « inchangé », aucune lecture ;
   - sinon SHA-256 par blocs de 1 Mo, type, MIME, et pour les images dimensions + EXIF
     (date de prise de vue, modèle d'appareil). Une image corrompue est indexée quand
     même et signalée (`metadata_unreadable`).
7. Validation en base tous les N éléments (500 par défaut) avec compteurs de progression.
8. Fin : les fichiers non revus passent à `missing` (jamais effacés de l'index), **sauf**
   ceux situés sous un chemin en erreur de lecture : illisible ≠ supprimé.
9. Motifs enregistrés : `excluded`, `symlink`, `not_regular_file`, `vanished`,
   `permission_denied`, `io_error`, `stat_failed`, `read_failed`, `undecodable_name`,
   `metadata_unreadable`, `smart_organizer_database`.

---

## 8. Contraintes matérielles et limites techniques

- **Disques externes USB/HDD** : le débit (80–150 Mo/s) limite le premier passage, pas le
  calcul. 1 To de photos ≈ 2 à 4 h pour les empreintes la première fois ; ensuite quelques
  minutes. Le passage est reprenable, on peut débrancher et reprendre.
- **OCR** : 1 à 5 s par page en CPU avec Tesseract. Une archive de 5 000 pages ≈ 2 à 6 h
  la première fois, en tâche de fond. Les PDF ayant déjà du texte ne passent pas par l'OCR.
- **CLIP / visages** : 20–80 images/s sur GPU, 3–10 images/s en CPU. 50 000 photos ≈ 2 à
  4 h en CPU. D'où l'intérêt (optionnel) d'un appareil de calcul plus puissant.
- **HEIC** : nécessite pillow-heif. **RAW** : rawpy, plus lent.
- **Vidéos** : on n'analyse que les métadonnées et quelques images clés, jamais le flux complet par défaut.
- **Reconnaissance faciale** : fiable sur des visages de face et nets ; moins fiable sur
  les enfants qui grandissent, les profils, les photos sombres. D'où la validation humaine obligatoire.
- **Classification documentaire** : sans données d'entraînement initiales, la précision
  repose sur les règles (organismes, intitulés). Elle s'améliore avec les corrections.
  Objectif réaliste : > 85 % sur fiches de paie, avis d'imposition, CAF/CPAM ; plus bas sur
  « documents divers ».
- **Recherche en langage naturel** : analyseur local (dates relatives, catégories, personnes,
  tailles) + recherche plein texte + similarité sémantique. Pas un assistant conversationnel
  général, sauf si un LLM local est installé en option.

---

## 9. Téléphone Samsung Android

### 9.1 Ce que permet l'USB MTP (étape 1)

| Possible | Pas possible / limité |
|----------|-----------------------|
| Détecter le téléphone, son modèle (nom MTP), stockage total/libre, carte SD (2ᵉ stockage MTP) | Accès aux données privées des applications (`Android/data`, `Android/obb` : bloqués depuis Android 11) |
| Lister et lire DCIM/Camera, Pictures, Screenshots, Download, Documents, Movies, Music | Vider les caches des autres applications |
| Copier un fichier vers le PC puis vérifier son SHA-256 | Lire les dates EXIF sans télécharger le fichier (lecture partielle possible mais lente) |
| Supprimer un fichier **après** confirmation et copie vérifiée | Fonctionnement si l'écran est verrouillé ou si « Transfert de fichiers » n'est pas choisi |

- Windows : API **Windows Portable Devices** (via `comtypes`) — c'est la plateforme prioritaire.
- Linux : libmtp / gvfs. macOS : pas de MTP natif → appli compagnon.
- MTP est lent pour de gros volumes et ne fournit pas de mtime fiable sur tous les modèles :
  l'index du téléphone utilise (taille, nom, date MTP) puis SHA-256 après copie.

### 9.2 Appli compagnon Android (étape 2, optionnelle)

- Kotlin, `MediaStore` pour photos/vidéos/audio, **Storage Access Framework** pour les
  dossiers que l'utilisatrice choisit (Download, Documents).
- Calcule empreintes et miniatures sur le téléphone, envoie uniquement les métadonnées au
  PC sur le réseau local en TLS mutuel après appairage.
- La suppression passe par `MediaStore.createDeleteRequest` : **Android affiche lui-même**
  une confirmation système. Impossible de supprimer en silence, ce qui est voulu.
- Pas de `MANAGE_EXTERNAL_STORAGE` (refusé par Google Play pour ce cas d'usage et inutile).
- Caches des applications : renvoyer vers **Paramètres > Entretien de l'appareil** de Samsung.

### 9.3 Règle de transfert-puis-nettoyage

copie → vérification SHA-256 de la copie → proposition → confirmation explicite → suppression
de l'original (corbeille du téléphone si disponible). Chaque étape est journalisée.

---

## 10. Sécurité, confidentialité et biométrie

### 10.1 Sécurité générale

- Aucun port réseau ouvert par défaut. Le calcul déporté, quand il est activé, utilise du
  TLS mutuel avec appairage explicite et jetons expirants.
- Lecture seule par défaut sur tous les dossiers (`allow_modify = 0`).
- Trois niveaux d'opérations, imposés **dans le moteur** et pas seulement dans l'interface :
  1. Automatique : analyse, indexation, classification, albums virtuels.
  2. Avec validation : renommer, déplacer, transférer, modifier.
  3. Confirmation obligatoire + jeton : toute suppression (vers la corbeille).
- Opérations sur fichiers : jamais d'écrasement (nom de conflit `nom (2).ext`), copie puis
  vérification d'empreinte puis suppression de la source pour un déplacement inter-volumes,
  plan d'annulation stocké avant exécution.
- Sauvegarde automatique de la base avant chaque migration et chaque opération de masse ✅
  (fonction `backup` disponible, branchement automatique 🔜).
- Journal append-only consultable (`history`) ✅.

### 10.2 Reconnaissance faciale : consentement et données des tiers

La reconnaissance faciale traite des données biométriques (catégorie particulière au sens
de l'article 9 du RGPD). Un usage strictement personnel et domestique relève en principe de
l'exemption « activité personnelle ou domestique » (art. 2.2.c), mais l'application est
conçue comme si cette exemption ne suffisait pas :

1. **Désactivée par défaut.** Activation par un écran dédié qui explique ce qui est calculé,
   où c'est stocké, et comment tout supprimer. L'acceptation est horodatée dans `consent`.
2. **Local uniquement.** Le module `faces/` n'importe aucune bibliothèque réseau ; un test
   automatisé vérifiera qu'aucune connexion n'est ouverte pendant l'analyse.
3. **Stockage séparé et chiffré** (`faces.db` SQLCipher, clé dans le trousseau système).
   Les vecteurs ne sont jamais exportés, ni dans les sauvegardes non chiffrées.
4. **Aucun nom sans validation.** Les groupes restent « Personne non identifiée n° X »
   jusqu'à ce que l'utilisatrice saisisse un prénom. Une correspondance incertaine est
   proposée, jamais appliquée. Un refus (« ce n'est pas elle ») est mémorisé.
5. **Tiers.** Pour chaque personne : option « ne pas reconnaître cette personne » qui
   supprime ses vecteurs et empêche toute nouvelle association ; suppression complète d'une
   personne et de ses données en un clic ; champ facultatif pour noter son accord. Conseil
   affiché : demander l'accord des proches avant de les nommer, en particulier pour les mineurs.
6. **Aucune recherche externe**, aucune déduction d'identité réelle.
7. **Effacement total** : bouton qui supprime `faces.db`, la clé et les miniatures de
   visages, puis vérifie que plus aucune donnée biométrique ne subsiste.
8. Les miniatures de visages ne sont pas générées en clair sur disque : elles sont recadrées
   à la volée depuis la photo d'origine.

### 10.3 Autres données sensibles

Les documents (fiches de paie, impôts, titres de séjour) contiennent des données
personnelles fortes. Le texte OCR est stocké dans la base locale ; option de chiffrement
de la base principale (SQLCipher) proposée à l'installation. Aucune télémétrie.

---

## 11. Feuille de route

| Étape | Contenu | Statut |
|-------|---------|--------|
| 1 | Architecture + appareils/dossiers + indexation incrémentale + doublons exacts + CLI JSON + tests | ✅ |
| 2 | Interface Tauri : tableau de bord, Mes appareils (ajout dossier par sélecteur natif, interrupteurs, espace disque), lancement/pause/reprise d'analyse, journal des erreurs, Doublons exacts | 🔜 |
| 3 | Documents : extraction texte PDF + OCR, classification par règles, extraction date/émetteur, renommage proposé, recherche plein texte | 🔜 |
| 4 | Photos : miniatures, galerie, qualité (flou, exposition), pHash, similaires/rafales, comparaison côte à côte | 🔜 |
| 5 | Opérations sur fichiers : plans, simulation, exécution, annulation, corbeille | 🔜 |
| 6 | Visages (consentement, base chiffrée, regroupement, identification, albums par personne) | 🔜 |
| 7 | Événements et chronologie, recherche en langage naturel | 🔜 |
| 8 | Téléchargements, Samsung MTP, automatisations, rapports | 🔜 |
| 9 | Appli compagnon Android, calcul déporté | 🔜 |

Chaque étape n'est déclarée terminée qu'avec des tests automatisés qui passent et un essai
réel sur des fichiers.
