CREATE TABLE IF NOT EXISTS account (
    name TEXT PRIMARY KEY,
    auth_token TEXT NOT NULL,
    ct0 TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    added_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS channel (
    name TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    added_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS subscription (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL DEFAULT 'notifications',
    target TEXT NOT NULL,
    account_name TEXT NOT NULL,
    channel_name TEXT NOT NULL,
    dest_json TEXT NOT NULL DEFAULT '{}',
    filters_json TEXT NOT NULL DEFAULT 'null',
    enabled INTEGER NOT NULL DEFAULT 1,
    added_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (source_type, target, channel_name, dest_json)
);

CREATE TABLE IF NOT EXISTS watermark (
    target TEXT NOT NULL,
    account_name TEXT NOT NULL,
    latest_tweet TEXT NOT NULL,
    PRIMARY KEY (target, account_name)
);
