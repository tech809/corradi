-- Agradecimientos ("¡Gracias!") a organizaciones del directorio /organizaciones.
-- Sin login: pulgar arriba (con motivo opcional) o pulgar abajo ('down', solo emoticono).
-- Se guardan recuentos por organización y motivo.
-- No se guarda IP, usuario ni identificador del visitante (el límite antiabuso vive en
-- memoria del proceso de la API y en el navegador de cada persona).
CREATE TABLE IF NOT EXISTS organisation_kudos (
    org_key TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT 'general' CHECK (reason IN (
        'general', 'comunicacion', 'organizacion', 'acogida', 'apoyo', 'down'
    )),
    count INTEGER NOT NULL DEFAULT 0 CHECK (count >= 0),
    updated TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (org_key, reason)
);
