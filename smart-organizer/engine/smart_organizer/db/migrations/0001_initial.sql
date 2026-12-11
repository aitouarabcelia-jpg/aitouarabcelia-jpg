-- Smart Organizer — migration 0001 : socle MVP (appareils, dossiers, indexation, journal)
-- Règle absolue : la base ne contient que des métadonnées. Aucun fichier source
-- n'est jamais modifié ni supprimé par l'indexation.

CREATE TABLE settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- Appareils : stockage (source) et/ou calcul (compute).
CREATE TABLE devices (
    id            INTEGER PRIMARY KEY,
    uid           TEXT NOT NULL UNIQUE,              -- identifiant stable (uuid4)
    name          TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN
                    ('personal_computer','work_computer','external_drive','android_phone','network_share','other')),
    is_source     INTEGER NOT NULL DEFAULT 1,
    is_compute    INTEGER NOT NULL DEFAULT 0,
    enabled       INTEGER NOT NULL DEFAULT 1,        -- interrupteur d'accès
    volume_serial TEXT,                              -- pour reconnaître un disque externe
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    revoked_at    TEXT
);

-- Dossiers autorisés (racines d'analyse) par appareil.
CREATE TABLE folders (
    id               INTEGER PRIMARY KEY,
    device_id        INTEGER NOT NULL REFERENCES devices(id),
    path             TEXT NOT NULL,                  -- chemin absolu tel que vu par la machine d'analyse
    label            TEXT,
    enabled          INTEGER NOT NULL DEFAULT 1,
    -- niveaux d'autorisation (spec §11) : l'analyse est toujours "automatique",
    -- toute modification physique exige validation, toute suppression une confirmation.
    allow_modify     INTEGER NOT NULL DEFAULT 0,
    exclude_patterns TEXT NOT NULL DEFAULT '[]',     -- JSON : motifs fnmatch supplémentaires
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    revoked_at       TEXT,
    UNIQUE (device_id, path)
);

-- Une exécution d'analyse (reprenable).
CREATE TABLE scan_runs (
    id              INTEGER PRIMARY KEY,
    folder_id       INTEGER NOT NULL REFERENCES folders(id),
    status          TEXT NOT NULL CHECK (status IN ('running','interrupted','completed','failed')),
    started_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    finished_at     TEXT,
    files_seen      INTEGER NOT NULL DEFAULT 0,
    files_new       INTEGER NOT NULL DEFAULT 0,
    files_changed   INTEGER NOT NULL DEFAULT 0,
    files_unchanged INTEGER NOT NULL DEFAULT 0,
    files_missing   INTEGER NOT NULL DEFAULT 0,
    files_skipped   INTEGER NOT NULL DEFAULT 0,
    files_error     INTEGER NOT NULL DEFAULT 0,
    bytes_hashed    INTEGER NOT NULL DEFAULT 0,
    resumed_count   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_scan_runs_folder ON scan_runs(folder_id, status);

-- Index des fichiers.
CREATE TABLE files (
    id                INTEGER PRIMARY KEY,
    folder_id         INTEGER NOT NULL REFERENCES folders(id),
    rel_path          TEXT NOT NULL,                 -- chemin relatif à la racine, séparateur '/'
    name              TEXT NOT NULL,
    extension         TEXT NOT NULL,                 -- minuscule, sans point
    kind              TEXT NOT NULL,                 -- image, video, document, audio, archive, installer, temporary, other
    mime_type         TEXT,
    size_bytes        INTEGER NOT NULL,
    mtime_ns          INTEGER NOT NULL,
    ctime_ns          INTEGER,
    sha256            TEXT,                          -- empreinte complète du contenu
    hashed_at         TEXT,
    status            TEXT NOT NULL DEFAULT 'present' CHECK (status IN ('present','missing')),
    first_seen_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    last_seen_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    last_seen_scan_id INTEGER REFERENCES scan_runs(id),
    -- métadonnées média (remplies si Pillow est disponible)
    width             INTEGER,
    height            INTEGER,
    taken_at          TEXT,                          -- EXIF DateTimeOriginal
    camera_model      TEXT,
    analysis_version  INTEGER NOT NULL DEFAULT 0,    -- pour relancer les modules d'analyse ultérieurs
    UNIQUE (folder_id, rel_path)
);
CREATE INDEX idx_files_sha256 ON files(sha256) WHERE sha256 IS NOT NULL;
CREATE INDEX idx_files_kind ON files(kind, status);
CREATE INDEX idx_files_size ON files(size_bytes);
CREATE INDEX idx_files_scan ON files(folder_id, last_seen_scan_id);

-- Fichiers ignorés et erreurs, par exécution.
CREATE TABLE scan_issues (
    id         INTEGER PRIMARY KEY,
    scan_id    INTEGER NOT NULL REFERENCES scan_runs(id),
    rel_path   TEXT NOT NULL,
    severity   TEXT NOT NULL CHECK (severity IN ('skipped','error')),
    reason     TEXT NOT NULL,                         -- code court : symlink, excluded, permission_denied, vanished, io_error…
    detail     TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX idx_scan_issues_scan ON scan_issues(scan_id, severity);

-- Historique de toutes les actions (spec §12). Append-only.
CREATE TABLE action_log (
    id          INTEGER PRIMARY KEY,
    at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    action      TEXT NOT NULL,                        -- device.add, folder.add, scan.start, scan.finish, file.move…
    target_type TEXT,
    target_id   INTEGER,
    details     TEXT,                                 -- JSON
    reversible  INTEGER NOT NULL DEFAULT 0,
    undo_data   TEXT,                                 -- JSON nécessaire pour annuler
    undone_at   TEXT
);
CREATE INDEX idx_action_log_at ON action_log(at);
