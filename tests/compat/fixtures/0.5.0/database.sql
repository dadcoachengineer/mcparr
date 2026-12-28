BEGIN TRANSACTION;
CREATE TABLE activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    client TEXT NOT NULL,
    tool TEXT NOT NULL,
    instance TEXT,
    arguments TEXT NOT NULL,
    outcome TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    result_bytes INTEGER NOT NULL,
    transport TEXT,
    address TEXT,
    masking_shown TEXT
);
INSERT INTO "activity" VALUES(1,1.79836898562108016e+09,'test','stack_health',NULL,'{}','ok',39,192,'http','127.0.0.1',NULL);
INSERT INTO "activity" VALUES(2,1.798368985636454821e+09,'test','sonarr_status','sonarr-main','{}','ok',13,121,'http','127.0.0.1',NULL);
CREATE TABLE admin (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at REAL NOT NULL
);
INSERT INTO "admin" VALUES(1,'admin','$argon2id$v=19$m=65536,t=3,p=4$Dc7ezpPPa2B8/42yRdf4hg$0humEKlgMkEEz+SiDxwoGhZQDJNgX5997rgUiZ74Y3c',1.798368983602047921e+09);
CREATE TABLE app_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    level TEXT NOT NULL,
    logger TEXT NOT NULL,
    process TEXT NOT NULL,
    message TEXT NOT NULL
);
INSERT INTO "app_log" VALUES(1,1.798368983535733939e+09,'warning','mcparr.cli','server','no administrator yet: the setup token is in the file setup-token in the data directory');
INSERT INTO "app_log" VALUES(2,1.798368983536851883e+09,'info','mcparr','server','mcparr 0.5.0 serving on port 9797 (IPv4 loopback only, from the default)');
INSERT INTO "app_log" VALUES(3,1.798368983602699041e+09,'info','mcparr.web','server','administrator created through first-run setup');
INSERT INTO "app_log" VALUES(4,1.798368983610134124e+09,'info','mcparr.web','server','instance sonarr-main saved');
INSERT INTO "app_log" VALUES(5,1.798368983617707014e+09,'info','mcparr.web','server','the general settings (the server section of config.yaml) were saved');
INSERT INTO "app_log" VALUES(6,1.798368983627799035e+09,'info','mcparr.reload','server','configuration reloaded');
INSERT INTO "app_log" VALUES(7,1.798368983637770892e+09,'info','mcparr.masking','server','masking: sonarr file_path show->mask by web');
INSERT INTO "app_log" VALUES(8,1798368983.64152,'info','mcparr.reload','server','configuration reloaded');
INSERT INTO "app_log" VALUES(9,1.798368984690330982e+09,'warning','mcparr.http','server','request refused: bearer token missing or wrong');
INSERT INTO "app_log" VALUES(10,1.798368985554405212e+09,'info','mcparr.reload','server','configuration reloaded');
CREATE TABLE bindings (
    credential TEXT NOT NULL,
    origin TEXT NOT NULL,
    confirmed_at REAL NOT NULL,
    PRIMARY KEY (credential, origin)
);
INSERT INTO "bindings" VALUES('stored:sonarr-main.api_key','http://127.0.0.1:{APP_PORT}',1798368983.60972);
CREATE TABLE export_cursor (
    destination TEXT NOT NULL,
    stream TEXT NOT NULL,
    last_id INTEGER NOT NULL,
    PRIMARY KEY (destination, stream)
);
INSERT INTO "export_cursor" VALUES('fake-destination-0000','activity',1);
CREATE TABLE export_lease (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    holder TEXT NOT NULL,
    expires REAL NOT NULL
);
CREATE TABLE login_leases (
    credential_hmac TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    expires REAL NOT NULL
);
CREATE TABLE login_rejections (
    instance TEXT NOT NULL,
    credential_hmac TEXT NOT NULL,
    time REAL NOT NULL,
    seq INTEGER,
    PRIMARY KEY (instance, credential_hmac)
);
INSERT INTO "login_rejections" VALUES('sonarr-main','fake-hmac-0000',1.798368985860991001e+09,1);
CREATE TABLE masking_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    service TEXT NOT NULL,
    kind TEXT NOT NULL,
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('web', 'file')),
    actor TEXT,
    note TEXT
);
INSERT INTO "masking_changes" VALUES(1,1.79836898363657093e+09,'sonarr','file_path','show','mask','web','admin',NULL);
CREATE TABLE masking_snapshot (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    policy TEXT NOT NULL,
    revision INTEGER NOT NULL
);
INSERT INTO "masking_snapshot" VALUES(1,'{"autobrr": ["tracker_name"], "bazarr": ["file_path"], "calibreweb": ["file_path"], "docker": ["file_path"], "flaresolverr": [], "kometa": ["file_path"], "kuma": [], "maintainerr": [], "mousehole": [], "npm": [], "openaudible": ["file_path"], "plex": ["display_name"], "prowlarr": ["file_path", "tracker_name"], "qbitmanage": [], "qbittorrent": ["tracker_name"], "radarr": ["file_path", "tracker_name"], "readmeabook": [], "recyclarr": ["file_path"], "seerr": ["display_name"], "shelfmark": [], "sonarr": ["tracker_name"], "tautulli": ["display_name"], "tdarr": ["file_path"], "threadfin": []}',2);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO "meta" VALUES('schema_version','2');
INSERT INTO "meta" VALUES('login_rejection_seq','1');
CREATE TABLE sessions (
    id_hash TEXT PRIMARY KEY,
    csrf TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL
);
INSERT INTO "sessions" VALUES('a123d612e5cd653601a0827a6cc56a58027bd516a735c6e9c9400909aef0c1f7','fake-value-0007-00000000000000000000000000',1.798368983603600978e+09,1.798368983603600978e+09);
CREATE TABLE tool_memory (
    kind TEXT NOT NULL,
    instance TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (kind, instance, key)
);
INSERT INTO "tool_memory" VALUES('sonarr','sonarr-main','fake-key-0000','fake-value-0000');
CREATE INDEX activity_time ON activity (time);
CREATE INDEX activity_tool ON activity (tool);
CREATE INDEX activity_instance ON activity (instance);
CREATE INDEX activity_outcome ON activity (outcome);
CREATE INDEX app_log_time ON app_log (time);
CREATE TRIGGER masking_changes_no_update BEFORE UPDATE ON masking_changes BEGIN SELECT RAISE(ABORT, 'masking_changes is append-only'); END;
CREATE TRIGGER masking_changes_no_delete BEFORE DELETE ON masking_changes WHEN OLD.id > COALESCE((SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'masking_trim_to'), 0) BEGIN SELECT RAISE(ABORT, 'masking_changes is append-only'); END;
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('app_log',10);
INSERT INTO "sqlite_sequence" VALUES('masking_changes',1);
INSERT INTO "sqlite_sequence" VALUES('activity',2);
COMMIT;
