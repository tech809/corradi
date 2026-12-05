-- Comentarios públicos sobre organizaciones del directorio (/organizaciones), sin login.
-- No se guarda IP ni identificador del visitante; el nombre es opcional y lo escribe la
-- persona. Moderación: los admins reciben cada comentario por Telegram y un comentario se
-- oculta solo al llegar a 3 denuncias, o a mano:
--   UPDATE organisation_comments SET hidden = true WHERE id = <id>;
CREATE TABLE IF NOT EXISTS organisation_comments (
    id BIGSERIAL PRIMARY KEY,
    org_key TEXT NOT NULL,
    body TEXT NOT NULL CHECK (char_length(body) BETWEEN 3 AND 600),
    author_name TEXT CHECK (author_name IS NULL OR char_length(author_name) <= 40),
    reports INTEGER NOT NULL DEFAULT 0,
    hidden BOOLEAN NOT NULL DEFAULT false,
    created TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_organisation_comments_org
    ON organisation_comments (org_key, created DESC) WHERE NOT hidden;
