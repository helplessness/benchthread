-- One administrator-issued publisher per computer. A revoke removes the row.
CREATE TABLE IF NOT EXISTS bt_routes_v1 (
  token_hash TEXT PRIMARY KEY NOT NULL,
  route_id TEXT UNIQUE,
  origin TEXT,
  last_ms INTEGER NOT NULL DEFAULT 0,
  expires_ms INTEGER NOT NULL DEFAULT 0,
  -- Null outside an explicit synthetic timing run. No per-request access log.
  measured_publish_ms INTEGER,
  measured_lookup_ms INTEGER
);
