-- Token de Instagram renovado automáticamente (caduca a los 60 días, ver app/instagram_token.py).
-- `env_fingerprint` ata la renovación al token del .env del que salió: si alguien pone uno
-- nuevo a mano en INSTAGRAM_LONG_LIVED_TOKEN, manda el del .env y esta fila se ignora.
-- El contenido de esta tabla NO se incluye en los backups (scripts/backup_db.sh).
CREATE TABLE IF NOT EXISTS instagram_token (
    id              BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    env_fingerprint TEXT NOT NULL,
    token           TEXT,
    expires_at      TIMESTAMPTZ,
    refreshed_at    TIMESTAMPTZ,
    last_attempt    TIMESTAMPTZ NOT NULL DEFAULT now()
);
