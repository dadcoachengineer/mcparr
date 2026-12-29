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
    masking_shown TEXT,
    reason TEXT
, token_id TEXT, token_name TEXT);
INSERT INTO "activity" VALUES(1,1.798530725064655781e+09,'test','stack_health',NULL,'{}','ok',34,589,'http','127.0.0.1',NULL,NULL,'default','default');
INSERT INTO "activity" VALUES(2,1.798530725081577062e+09,'test','sonarr_status','sonarr-main','{}','ok',14,121,'http','127.0.0.1',NULL,NULL,'default','default');
INSERT INTO "activity" VALUES(3,1.798530725099983215e+09,'test','stack_health',NULL,'{}','ok',15,589,'http','127.0.0.1',NULL,NULL,'mnopqrst','laptop');
INSERT INTO "activity" VALUES(4,1.798530725115432024e+09,'test','sonarr_status','sonarr-main','{}','ok',13,121,'http','127.0.0.1',NULL,NULL,'mnopqrst','laptop');
INSERT INTO "activity" VALUES(5,1.798530725134322882e+09,'test','stack_health',NULL,'{}','ok',15,589,'http','127.0.0.1',NULL,NULL,'vwxyz012','kiosk');
INSERT INTO "activity" VALUES(6,1.798530725149776935e+09,'test','sonarr_status','sonarr-main','{}','ok',13,121,'http','127.0.0.1',NULL,NULL,'vwxyz012','kiosk');
CREATE TABLE admin (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at REAL NOT NULL
);
INSERT INTO "admin" VALUES(1,'admin','$argon2id$v=19$m=65536,t=3,p=4$QQ7i01GAahVLtc4vJhFroA$bCZHCbsAmjZvII+jG/vHAocaIjf27JJ4UW9hdq9JFBc',1.798530723473928929e+09);
CREATE TABLE app_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    level TEXT NOT NULL,
    logger TEXT NOT NULL,
    process TEXT NOT NULL,
    message TEXT NOT NULL
);
INSERT INTO "app_log" VALUES(1,1.798530723395371914e+09,'warning','mcparr.cli','server','no administrator yet: the setup token is in the file setup-token in the data directory');
INSERT INTO "app_log" VALUES(2,1.798530723396981e+09,'info','mcparr','server','mcparr 0.7.1 serving on port 9797 (IPv4 loopback only, from the default)');
INSERT INTO "app_log" VALUES(3,1.798530723474769831e+09,'info','mcparr.web','server','administrator created through first-run setup');
INSERT INTO "app_log" VALUES(4,1.79853072348765707e+09,'info','mcparr.web','server','instance sonarr-main saved');
INSERT INTO "app_log" VALUES(5,1.798530723499023914e+09,'info','mcparr.reload','server','configuration reloaded');
INSERT INTO "app_log" VALUES(6,1.798530723510647058e+09,'info','mcparr.web','server','the general settings (the server section of config.yaml) were saved');
INSERT INTO "app_log" VALUES(7,1.798530723521888972e+09,'info','mcparr.reload','server','configuration reloaded');
INSERT INTO "app_log" VALUES(8,1.798530723582405091e+09,'info','mcparr.reload','server','configuration reloaded');
INSERT INTO "app_log" VALUES(9,1.798530723596324205e+09,'info','mcparr.masking','server','masking: sonarr file_path show->mask by web');
INSERT INTO "app_log" VALUES(10,1798530723.60673,'info','mcparr.reload','server','configuration reloaded');
INSERT INTO "app_log" VALUES(11,1.798530725016003131e+09,'info','mcparr.web','server','a bearer token was made for the HTTP transport');
INSERT INTO "app_log" VALUES(12,1.798530725025126934e+09,'info','mcparr.web','server','a bearer token was made for the HTTP transport');
CREATE TABLE app_snapshot (
    kind TEXT NOT NULL,
    instance TEXT NOT NULL,
    taken REAL NOT NULL,
    answered INTEGER NOT NULL,
    version TEXT,
    warnings INTEGER,
    errors INTEGER,
    codes TEXT NOT NULL,
    address TEXT NOT NULL,
    space TEXT NOT NULL DEFAULT '',
    cut INTEGER NOT NULL DEFAULT 0,
    containers TEXT,
    PRIMARY KEY (kind, instance, taken)
);
INSERT INTO "app_snapshot" VALUES('sonarr','sonarr-main',1.798530725062937022e+09,1,'4.0.20.3014',0,0,'','sc-nre75zyxw','',0,NULL);
CREATE TABLE bindings (
    credential TEXT NOT NULL,
    origin TEXT NOT NULL,
    confirmed_at REAL NOT NULL,
    PRIMARY KEY (credential, origin)
);
INSERT INTO "bindings" VALUES('stored:sonarr-main.api_key','http://127.0.0.1:{APP_PORT}',1.798530723487069846e+09);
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
CREATE TABLE journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    attempt TEXT NOT NULL,
    process TEXT,
    epoch INTEGER,
    event TEXT NOT NULL CHECK (event IN
        ('sending', 'settled', 'reconciled', 'asked', 'declined', 'cancelled', 'timed_out',
         'refused', 'config', 'start', 'prune', 'clock', 'head_repaired', 'restore_ack',
         'lease')),
    outcome TEXT,
    token_id TEXT,
    tier TEXT,
    client TEXT,
    address TEXT,
    tool TEXT,
    instance TEXT,
    class TEXT,
    target TEXT,
    target_ref TEXT CHECK (target_ref IS NULL
        OR (length(target_ref) = 32 AND target_ref NOT GLOB '*[^0-9a-f]*')),
    plan TEXT,
    fingerprint TEXT,
    confirmed_by TEXT,
    latency_ms INTEGER,
    status INTEGER,
    detail TEXT,
    prev TEXT NOT NULL,
    mac TEXT NOT NULL
);
CREATE TABLE journal_anchor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    through_id INTEGER NOT NULL,
    hash TEXT NOT NULL,
    count INTEGER NOT NULL,
    through_time REAL NOT NULL,
    mac TEXT NOT NULL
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
INSERT INTO "login_rejections" VALUES('sonarr-main','fake-hmac-0000',1.798530725547966003e+09,1);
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
INSERT INTO "masking_changes" VALUES(1,1.798530723594617128e+09,'sonarr','file_path','show','mask','web','admin',NULL);
CREATE TABLE masking_snapshot (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    policy TEXT NOT NULL,
    revision INTEGER NOT NULL
);
INSERT INTO "masking_snapshot" VALUES(1,'{"autobrr": ["tracker_name"], "bazarr": ["file_path"], "calibreweb": ["file_path"], "deluge": ["file_path", "tracker_name"], "docker": ["file_path"], "emby": ["display_name"], "flaresolverr": [], "jellyfin": ["display_name"], "kometa": ["file_path"], "kuma": [], "lidarr": ["file_path", "tracker_name"], "maintainerr": [], "mousehole": [], "npm": [], "nzbget": ["file_path", "tracker_name"], "openaudible": ["file_path"], "plex": ["display_name"], "prowlarr": ["file_path", "tracker_name"], "qbitmanage": [], "qbittorrent": ["tracker_name"], "radarr": ["file_path", "tracker_name"], "readmeabook": [], "recyclarr": ["file_path"], "sabnzbd": ["file_path"], "seerr": ["display_name"], "shelfmark": [], "sonarr": ["tracker_name"], "tautulli": ["display_name"], "tdarr": ["file_path"], "threadfin": [], "tracearr": ["display_name"], "transmission": ["file_path", "tracker_name"]}',2);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO "meta" VALUES('schema_version','2');
INSERT INTO "meta" VALUES('login_rejection_seq','1');
CREATE TABLE sessions (
    id_hash TEXT PRIMARY KEY,
    csrf TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL
);
INSERT INTO "sessions" VALUES('bd9513a17b3cb9562167906afcef0e2ee1b05f5966a6037e2d97091b920fc13e','fake-value-0011-00000000000000000000000000',1.798530723476330996e+09,1.798530723476330996e+09);
CREATE TABLE token_name (
    token_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    time REAL NOT NULL DEFAULT 0
);
INSERT INTO "token_name" VALUES('vwxyz012','fake-name-0000',1.798530725550661803e+09);
CREATE TABLE token_use (
    token_id TEXT PRIMARY KEY,
    last_used REAL NOT NULL
);
INSERT INTO "token_use" VALUES('default',1.79853072502877307e+09);
INSERT INTO "token_use" VALUES('mnopqrst',1.79853072508406806e+09);
INSERT INTO "token_use" VALUES('vwxyz012',1.798530725117851972e+09);
CREATE TABLE tool_memory (
    kind TEXT NOT NULL,
    instance TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (kind, instance, key)
);
INSERT INTO "tool_memory" VALUES('sonarr','sonarr-main','fake-key-0000','fake-value-0000');
CREATE TABLE writes_lease (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    holder TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    expires REAL NOT NULL,
    beat REAL NOT NULL
);
CREATE TABLE writes_snapshot (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    policy TEXT NOT NULL,
    revision INTEGER NOT NULL
);
CREATE INDEX activity_time ON activity (time);
CREATE INDEX activity_tool ON activity (tool);
CREATE INDEX activity_instance ON activity (instance);
CREATE INDEX activity_outcome ON activity (outcome);
CREATE INDEX app_log_time ON app_log (time);
CREATE INDEX journal_time ON journal (time);
CREATE INDEX journal_attempt ON journal (attempt);
CREATE TRIGGER masking_changes_no_update BEFORE UPDATE ON masking_changes BEGIN SELECT RAISE(ABORT, 'masking_changes is append-only'); END;
CREATE TRIGGER masking_changes_no_delete BEFORE DELETE ON masking_changes WHEN OLD.id > COALESCE((SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'masking_trim_to'), 0) BEGIN SELECT RAISE(ABORT, 'masking_changes is append-only'); END;
CREATE TRIGGER journal_no_update BEFORE UPDATE ON journal BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
CREATE TRIGGER journal_no_replace BEFORE INSERT ON journal WHEN EXISTS (SELECT 1 FROM journal WHERE id = NEW.id) BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
CREATE TRIGGER journal_no_delete BEFORE DELETE ON journal WHEN OLD.id > COALESCE((SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'journal_prune_to'), 0) BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END;
CREATE INDEX activity_reason ON activity (reason);
CREATE INDEX activity_token ON activity (token_id);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('app_log',12);
INSERT INTO "sqlite_sequence" VALUES('masking_changes',1);
INSERT INTO "sqlite_sequence" VALUES('activity',6);
COMMIT;
