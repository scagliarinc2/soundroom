PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS "User" (
    "UserID"        INTEGER NOT NULL UNIQUE,
    "username"      TEXT NOT NULL UNIQUE,
    "email"         TEXT NOT NULL UNIQUE,
    "password"      TEXT NOT NULL,
    "dateCreated"   TEXT,
    "verifiedEmail" INTEGER DEFAULT 0,
    PRIMARY KEY ("UserID" AUTOINCREMENT)
);

CREATE TABLE IF NOT EXISTS "EmailVerificationMigration" (
    "name" TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS "CategoryGroup" (
    "categoryGroupID" INTEGER PRIMARY KEY AUTOINCREMENT,
    "name"            TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS "Category" (
    "categoryID"      INTEGER PRIMARY KEY AUTOINCREMENT,
    "categoryGroupID" INTEGER NOT NULL,
    "name"            TEXT NOT NULL,
    UNIQUE ("categoryGroupID", "name"),
    FOREIGN KEY ("categoryGroupID")
        REFERENCES "CategoryGroup" ("categoryGroupID")
        ON UPDATE CASCADE
        ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS "Tag" (
    "tagID" INTEGER PRIMARY KEY AUTOINCREMENT,
    "name"  TEXT NOT NULL COLLATE NOCASE UNIQUE
);

CREATE TABLE IF NOT EXISTS "Sound" (
    "soundID"       INTEGER PRIMARY KEY AUTOINCREMENT,
    "userID"        INTEGER NOT NULL,
    "categoryID"    INTEGER NOT NULL,
    "title"         TEXT NOT NULL,
    "fileType"      TEXT NOT NULL,
    "fileData"      BLOB NOT NULL,
    "description"   TEXT NOT NULL DEFAULT '',
    "downloadCount" INTEGER NOT NULL DEFAULT 0 CHECK ("downloadCount" >= 0),
    "previewCount"  INTEGER NOT NULL DEFAULT 0 CHECK ("previewCount" >= 0),
    "votes"         INTEGER NOT NULL DEFAULT 0,
    "duration"      REAL NOT NULL CHECK ("duration" > 0),
    "fileSize"      INTEGER NOT NULL CHECK ("fileSize" > 0),
    "sampleRate"    INTEGER NOT NULL CHECK ("sampleRate" > 0),
    "bitDepth"      INTEGER CHECK ("bitDepth" IS NULL OR "bitDepth" > 0),
    "channels"      INTEGER NOT NULL CHECK ("channels" > 0),
    "licenseType"   TEXT NOT NULL,
    "copyrightStatus" INTEGER NOT NULL DEFAULT 0 CHECK ("copyrightStatus" BETWEEN 0 AND 4),
    "copyrightDetails" TEXT NOT NULL DEFAULT '',
    "copyrightCheckedAt" TEXT,
    "uploadedAt"    TEXT NOT NULL,
    FOREIGN KEY ("userID")
        REFERENCES "User" ("UserID")
        ON UPDATE CASCADE
        ON DELETE CASCADE,
    FOREIGN KEY ("categoryID")
        REFERENCES "Category" ("categoryID")
        ON UPDATE CASCADE
        ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS "Sound_Tag" (
    "soundID" INTEGER NOT NULL,
    "tagID"   INTEGER NOT NULL,
    PRIMARY KEY ("soundID", "tagID"),
    FOREIGN KEY ("soundID")
        REFERENCES "Sound" ("soundID")
        ON UPDATE CASCADE
        ON DELETE CASCADE,
    FOREIGN KEY ("tagID")
        REFERENCES "Tag" ("tagID")
        ON UPDATE CASCADE
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS "CopyrightCheckJob" (
    "jobID"     INTEGER PRIMARY KEY AUTOINCREMENT,
    "soundID"   INTEGER NOT NULL UNIQUE,
    "status"    TEXT NOT NULL DEFAULT 'queued' CHECK ("status" IN ('queued', 'processing')),
    "attempts"  INTEGER NOT NULL DEFAULT 0,
    "createdAt" TEXT NOT NULL,
    "updatedAt" TEXT NOT NULL,
    FOREIGN KEY ("soundID")
        REFERENCES "Sound" ("soundID")
        ON UPDATE CASCADE
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS "Sound_userID_idx" ON "Sound" ("userID");
CREATE INDEX IF NOT EXISTS "Sound_categoryID_idx" ON "Sound" ("categoryID");
CREATE INDEX IF NOT EXISTS "Sound_Tag_tagID_idx" ON "Sound_Tag" ("tagID");
CREATE INDEX IF NOT EXISTS "Sound_user_uploaded_sort_idx" ON "Sound" ("userID", "uploadedAt" DESC, "soundID" DESC);
CREATE INDEX IF NOT EXISTS "Sound_category_uploaded_sort_idx" ON "Sound" ("categoryID", "uploadedAt" DESC, "soundID" DESC);
CREATE INDEX IF NOT EXISTS "Sound_uploaded_sort_idx" ON "Sound" ("uploadedAt" DESC, "soundID" DESC);
CREATE INDEX IF NOT EXISTS "Sound_download_sort_idx" ON "Sound" ("downloadCount" DESC, "uploadedAt" DESC, "soundID" DESC);
CREATE INDEX IF NOT EXISTS "Sound_preview_sort_idx" ON "Sound" ("previewCount" DESC, "uploadedAt" DESC, "soundID" DESC);
CREATE INDEX IF NOT EXISTS "Sound_duration_sort_idx" ON "Sound" ("duration" DESC, "uploadedAt" DESC, "soundID" DESC);
CREATE INDEX IF NOT EXISTS "CopyrightCheckJob_status_jobID_idx" ON "CopyrightCheckJob" ("status", "jobID");

INSERT OR IGNORE INTO "CategoryGroup" ("name") VALUES
    ('Percussive'),
    ('Tonal'),
    ('Sound Effects (XFX)'),
    ('General');

INSERT OR IGNORE INTO "Category" ("categoryGroupID", "name")
SELECT "categoryGroupID", 'Bongos & Congas' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Claps' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Cymbal Crashes' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Cymbal Rides' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Hats & Shakers' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Kicks' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Metal Hits' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Snares' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Snips & Snaps' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Toms' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Vibraslap & Guiro' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Vinyl Scratches' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Wood Hits' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Zaps & Blips' FROM "CategoryGroup" WHERE "name" = 'Percussive'
UNION ALL SELECT "categoryGroupID", 'Bass & LowKeys' FROM "CategoryGroup" WHERE "name" = 'Tonal'
UNION ALL SELECT "categoryGroupID", 'Blips & HighKeys' FROM "CategoryGroup" WHERE "name" = 'Tonal'
UNION ALL SELECT "categoryGroupID", 'Leads & MidHiKeys' FROM "CategoryGroup" WHERE "name" = 'Tonal'
UNION ALL SELECT "categoryGroupID", 'Pads & Textures' FROM "CategoryGroup" WHERE "name" = 'Tonal'
UNION ALL SELECT "categoryGroupID", 'Stabs & Orch. Hits' FROM "CategoryGroup" WHERE "name" = 'Tonal'
UNION ALL SELECT "categoryGroupID", 'Triangles & Bells' FROM "CategoryGroup" WHERE "name" = 'Tonal'
UNION ALL SELECT "categoryGroupID", 'Voice & Acapella' FROM "CategoryGroup" WHERE "name" = 'Tonal'
UNION ALL SELECT "categoryGroupID", 'Breaks & Smashes' FROM "CategoryGroup" WHERE "name" = 'Sound Effects (XFX)'
UNION ALL SELECT "categoryGroupID", 'Cracks & Rustle' FROM "CategoryGroup" WHERE "name" = 'Sound Effects (XFX)'
UNION ALL SELECT "categoryGroupID", 'Explosions & Shots' FROM "CategoryGroup" WHERE "name" = 'Sound Effects (XFX)'
UNION ALL SELECT "categoryGroupID", 'Nature & Atmospheric' FROM "CategoryGroup" WHERE "name" = 'Sound Effects (XFX)'
UNION ALL SELECT "categoryGroupID", 'Noise & Distortion' FROM "CategoryGroup" WHERE "name" = 'Sound Effects (XFX)'
UNION ALL SELECT "categoryGroupID", 'Sweeps & Lasers' FROM "CategoryGroup" WHERE "name" = 'Sound Effects (XFX)'
UNION ALL SELECT "categoryGroupID", 'Whooshes & Whips' FROM "CategoryGroup" WHERE "name" = 'Sound Effects (XFX)'
UNION ALL SELECT "categoryGroupID", 'Songs' FROM "CategoryGroup" WHERE "name" = 'General'
UNION ALL SELECT "categoryGroupID", 'Other' FROM "CategoryGroup" WHERE "name" = 'General';