CREATE TABLE IF NOT EXISTS sites (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS connectors (
    id TEXT PRIMARY KEY,
    site_code TEXT NOT NULL REFERENCES sites(code),
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    method TEXT NOT NULL,
    warehouse TEXT NOT NULL,
    reserved BOOLEAN NOT NULL DEFAULT FALSE,
    UNIQUE (site_code, code)
);

CREATE TABLE IF NOT EXISTS connector_status (
    connector_id TEXT PRIMARY KEY REFERENCES connectors(id),
    last_sync_at TIMESTAMPTZ,
    last_sync_status TEXT NOT NULL DEFAULT 'never',
    last_sync_message TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pod_files (
    id BIGSERIAL PRIMARY KEY,
    site_code TEXT NOT NULL,
    connector_id TEXT NOT NULL REFERENCES connectors(id),
    source_file_id TEXT NOT NULL,
    file_name TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    sha256 TEXT,
    size_bytes BIGINT,
    push_status TEXT NOT NULL DEFAULT 'pending',
    push_reason TEXT NOT NULL DEFAULT '',
    odoo_picking_name TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    downloaded_at TIMESTAMPTZ,
    identified_key TEXT NOT NULL DEFAULT '',
    identified_key_type TEXT NOT NULL DEFAULT '',
    identified_keys TEXT NOT NULL DEFAULT '',
    identify_status TEXT NOT NULL DEFAULT '',
    identify_message TEXT NOT NULL DEFAULT '',
    manual_bind BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (connector_id, source_file_id)
);

CREATE INDEX IF NOT EXISTS pod_files_site_status_idx
    ON pod_files (site_code, push_status, file_name);

CREATE INDEX IF NOT EXISTS pod_files_site_status_downloaded_idx
    ON pod_files (site_code, push_status, downloaded_at DESC NULLS LAST, file_name, id);

CREATE TABLE IF NOT EXISTS sync_runs (
    id BIGSERIAL PRIMARY KEY,
    site_code TEXT NOT NULL,
    connector_id TEXT,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS push_logs (
    id BIGSERIAL PRIMARY KEY,
    site_code TEXT NOT NULL,
    pod_file_id BIGINT,
    file_name TEXT NOT NULL,
    odoo_picking_name TEXT NOT NULL DEFAULT '',
    trigger TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    origin_key TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS site_settings (
    site_code TEXT PRIMARY KEY REFERENCES sites(code),
    sync_hour INTEGER NOT NULL DEFAULT 3,
    sync_minute INTEGER NOT NULL DEFAULT 0,
    batch_size INTEGER NOT NULL DEFAULT 100,
    retry_interval_hours INTEGER NOT NULL DEFAULT 24,
    timezone TEXT NOT NULL DEFAULT 'Asia/Hong_Kong',
    last_scheduled_on DATE
);
