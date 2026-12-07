CREATE TABLE IF NOT EXISTS entities (
    username TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL DEFAULT 'channel',
    title TEXT NOT NULL DEFAULT '',
    bio TEXT NOT NULL DEFAULT '',
    sample_posts TEXT NOT NULL DEFAULT '',
    subscribers INTEGER NOT NULL DEFAULT 0,
    last_active_ts INTEGER NOT NULL DEFAULT 0,
    spam_score REAL NOT NULL DEFAULT 0.0,
    rank_score REAL NOT NULL DEFAULT 0.0,
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_entities_rank ON entities(rank_score DESC);
CREATE INDEX IF NOT EXISTS idx_entities_active ON entities(last_active_ts DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS entities_fts USING fts5(
    username,
    title,
    bio,
    sample_posts,
    content='entities',
    content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS entities_ai AFTER INSERT ON entities BEGIN
    INSERT INTO entities_fts(rowid, username, title, bio, sample_posts)
    VALUES (new.rowid, new.username, new.title, new.bio, new.sample_posts);
END;

CREATE TRIGGER IF NOT EXISTS entities_ad AFTER DELETE ON entities BEGIN
    INSERT INTO entities_fts(entities_fts, rowid, username, title, bio, sample_posts)
    VALUES ('delete', old.rowid, old.username, old.title, old.bio, old.sample_posts);
END;

CREATE TRIGGER IF NOT EXISTS entities_au AFTER UPDATE ON entities BEGIN
    INSERT INTO entities_fts(entities_fts, rowid, username, title, bio, sample_posts)
    VALUES ('delete', old.rowid, old.username, old.title, old.bio, old.sample_posts);
    INSERT INTO entities_fts(rowid, username, title, bio, sample_posts)
    VALUES (new.rowid, new.username, new.title, new.bio, new.sample_posts);
END;
