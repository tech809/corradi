"""Repositorio de oportunidades y lista blanca (async, psycopg3 + pgvector)."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from typing import Any

import numpy as np
from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from app.config import cfg
from app.db.pool import get_pool
from app.domain.project import make_hash


def _vec(embedding):
    """pgvector solo adapta arrays numpy (no listas) al tipo vector de Postgres."""
    return np.asarray(embedding, dtype=np.float32) if embedding is not None else None

# Columnas que se escriben al insertar (las normaliza app.domain.project.normalize)
_INSERT_COLS = [
    "identifier", "hash", "title", "type", "topic", "organiser_name", "summary", "raw_message",
    "country_code", "location", "latitude", "longitude", "start_date", "end_date", "application_deadline",
    "deadline_estimated", "infopack_url", "application_url", "max_participants",
    "participant_min_age", "participant_max_age", "cost", "contact_information",
    "detailed_description", "programme_details", "learning_outcomes",
    "participant_profile", "accommodation_details", "covered_costs", "travel_details",
    "eligibility_countries", "infopack_enriched",
    "eligibility_country_codes", "eligibility_scope",
    "image_url", "image_credit", "image_source_url", "image_origin",
    "status", "source", "source_external_id", "source_url", "source_checked_at",
    "application_deadline_at", "publication_scope", "duration_days", "duration_months",
    "social_published_at",
    "submitted_by", "submitted_by_id", "embedding",
]


async def _next_identifier(cur) -> str:
    year = datetime.now(timezone.utc).year
    prefix = f"{cfg.identifier_prefix}-{year}-"
    await cur.execute(
        "SELECT identifier FROM projects WHERE identifier LIKE %s ORDER BY identifier DESC LIMIT 1",
        (prefix + "%",),
    )
    row = await cur.fetchone()
    seq = int(row["identifier"].rsplit("-", 1)[1]) + 1 if row else 1
    return f"{prefix}{seq:04d}"


async def insert_project(fields: dict[str, Any], embedding: list[float] | None) -> dict[str, Any]:
    pool = get_pool()
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            identifier = await _next_identifier(cur)
            row = {
                "identifier": identifier,
                "hash": fields.get("_dedup_hash") or make_hash(
                    fields.get("title"), fields.get("country_code"), fields.get("start_date")
                ),
                "title": fields.get("title") or "(sin título)",
                "type": fields.get("type"),
                "topic": fields.get("topic"),
                "organiser_name": fields.get("organiser_name"),
                "summary": fields.get("summary"),
                "raw_message": fields["raw_message"],
                "country_code": fields.get("country_code"),
                "location": fields.get("location"),
                "latitude": fields.get("latitude"),
                "longitude": fields.get("longitude"),
                "start_date": fields.get("start_date"),
                "end_date": fields.get("end_date"),
                "application_deadline": fields.get("application_deadline"),
                "deadline_estimated": fields.get("deadline_estimated", False),
                "infopack_url": fields.get("infopack_url"),
                "application_url": fields.get("application_url"),
                "max_participants": fields.get("max_participants"),
                "participant_min_age": fields.get("participant_min_age"),
                "participant_max_age": fields.get("participant_max_age"),
                "cost": fields.get("cost"),
                "contact_information": fields.get("contact_information"),
                "detailed_description": fields.get("detailed_description"),
                "programme_details": fields.get("programme_details"),
                "learning_outcomes": fields.get("learning_outcomes"),
                "participant_profile": fields.get("participant_profile"),
                "accommodation_details": fields.get("accommodation_details"),
                "covered_costs": fields.get("covered_costs"),
                "travel_details": fields.get("travel_details"),
                "eligibility_countries": fields.get("eligibility_countries"),
                "eligibility_country_codes": fields.get("eligibility_country_codes", []),
                "eligibility_scope": fields.get("eligibility_scope", "unknown"),
                "infopack_enriched": fields.get("infopack_enriched", False),
                "image_url": fields.get("image_url"),
                "image_credit": fields.get("image_credit"),
                "image_source_url": fields.get("image_source_url"),
                "image_origin": fields.get("image_origin"),
                "status": "open",
                "source": fields.get("source"),
                "source_external_id": fields.get("source_external_id"),
                "source_url": fields.get("source_url"),
                "source_checked_at": fields.get("source_checked_at"),
                "application_deadline_at": fields.get("application_deadline_at"),
                "publication_scope": fields.get("publication_scope", "all"),
                "duration_days": fields.get("duration_days"),
                "duration_months": fields.get("duration_months"),
                "social_published_at": fields.get("social_published_at"),
                "submitted_by": fields.get("submitted_by"),
                "submitted_by_id": fields.get("submitted_by_id"),
                "embedding": _vec(embedding),
            }
            cols = ", ".join(_INSERT_COLS)
            ph = ", ".join(f"%({c})s" for c in _INSERT_COLS)
            await cur.execute(f"INSERT INTO projects ({cols}) VALUES ({ph}) RETURNING *", row)
            return await cur.fetchone()


async def upsert_eyp_project(fields: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Crea o refresca una oportunidad oficial de EYP sin activar publicadores.

    También enlaza una ficha manual previa cuando coincide su hash exacto; evita duplicar
    oportunidades que llegaron por Telegram antes de activar esta fuente.
    """
    external_id = str(fields["source_external_id"])
    hash_ = make_hash(fields.get("title"), fields.get("country_code"), fields.get("start_date"))
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM projects WHERE source = 'eyp' AND source_external_id = %s",
                (external_id,),
            )
            existing = await cur.fetchone()
            if not existing:
                # El hash manual es deliberadamente simple (título+país+inicio). Dos
                # placements oficiales pueden compartir esos tres datos y seguir siendo
                # oportunidades distintas; solo se usa para enlazar una ficha NO-EYP que
                # ya existía antes de activar esta ingesta.
                await cur.execute(
                    "SELECT * FROM projects WHERE hash = %s AND status = 'open' "
                    "AND source IS DISTINCT FROM 'eyp'",
                    (hash_,),
                )
                existing = await cur.fetchone()

            if existing:
                await cur.execute(
                    "UPDATE projects SET title=%s, type='VOLUNTEERING', topic=%s, "
                    "organiser_name=%s, summary=%s, country_code=%s, location=%s, "
                    "latitude=%s, longitude=%s, start_date=%s, end_date=%s, "
                    "application_deadline=%s, application_deadline_at=%s, "
                    "deadline_estimated=FALSE, infopack_url=%s, application_url=%s, "
                    "participant_min_age=%s, participant_max_age=%s, "
                    "detailed_description=%s, participant_profile=%s, "
                    "accommodation_details=%s, "
                    # Texto estándar del programa ESC: no pisa uno ya redactado a mano
                    # (fichas manuales enlazadas por hash).
                    "covered_costs=COALESCE(NULLIF(covered_costs, ''), %s), "
                    "eligibility_countries=%s, "
                    "eligibility_country_codes=%s, eligibility_scope='explicit', "
                    "source='eyp', source_external_id=%s, source_url=%s, "
                    "source_checked_at=%s, duration_days=%s, duration_months=%s, "
                    "status='open', updated=now() WHERE id=%s RETURNING *",
                    (
                        fields["title"], fields.get("topic"), fields.get("organiser_name"),
                        fields.get("summary"), fields.get("country_code"), fields.get("location"),
                        fields.get("latitude"), fields.get("longitude"), fields.get("start_date"),
                        fields.get("end_date"), fields.get("application_deadline"),
                        fields.get("application_deadline_at"), fields.get("infopack_url"),
                        fields.get("application_url"), fields.get("participant_min_age"),
                        fields.get("participant_max_age"), fields.get("detailed_description"),
                        fields.get("participant_profile"), fields.get("accommodation_details"),
                        fields.get("covered_costs"),
                        fields.get("eligibility_countries"), fields.get("eligibility_country_codes", []),
                        external_id, fields.get("source_url"), fields.get("source_checked_at"),
                        fields.get("duration_days"), fields.get("duration_months"),
                        existing["id"],
                    ),
                )
                return await cur.fetchone(), False

    # La clave oficial es la identidad estable para esta fuente. El hash histórico
    # título+país+inicio puede coincidir legítimamente entre varias plazas EYP.
    insert_fields = {
        **fields,
        "_dedup_hash": hashlib.md5(f"eyp:{external_id}".encode()).hexdigest(),
    }
    return await insert_project(insert_fields, embedding=None), True


async def close_missing_eyp_projects(active_external_ids: list[str], checked_at: datetime) -> int:
    """Cierra fichas EYP que ya no superan el catálogo oficial completo.

    Solo se llama tras una descarga completa validada; una respuesta truncada nunca puede
    retirar oportunidades por accidente.
    """
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "UPDATE projects SET status='closed', source_checked_at=%s, updated=now() "
            "WHERE source='eyp' AND status='open' AND source_external_id IS NOT NULL "
            "AND NOT (source_external_id = ANY(%s::text[]))",
            (checked_at, active_external_ids),
        )
        return cur.rowcount


async def list_eyp_social_candidates(since: datetime, today: date) -> list[dict[str, Any]]:
    """ESC del portal descubiertos desde `since` que aún no han pasado por redes.

    Solo fichas recientes: el lote histórico de la web nunca se drena a redes.
    """
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM projects WHERE source='eyp' AND type='VOLUNTEERING' "
                "AND status='open' AND created >= %s "
                "AND (application_deadline IS NULL OR application_deadline >= %s) "
                "AND social_reserved_at IS NULL AND social_published_at IS NULL "
                "AND published_telegram = FALSE",
                (since, today),
            )
            return await cur.fetchall()


async def publish_esc_with_daily_cap(project_id, publish) -> int | None:
    """Cupo diario de ESC del portal (source='eyp') con un bloqueo compartido entre procesos.

    Los ESC enviados por gestores al bot no pasan por aquí: se publican como un YE o TC.

    La reserva se confirma ANTES del envío: si Telegram acepta la foto pero la conexión
    se corta, no arriesgamos una segunda publicación ese día. Un fallo consume el cupo
    de forma conservadora; la ficha continúa disponible en la web.
    """
    async with get_pool().connection() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (2026102001,))
        cur = await conn.execute(
            "SELECT count(*) FROM projects WHERE type='VOLUNTEERING' AND source='eyp' "
            "AND (social_reserved_at IS NOT NULL OR social_published_at IS NOT NULL OR published_telegram = TRUE) "
            "AND (COALESCE(social_published_at, social_reserved_at, created) AT TIME ZONE %s)::date "
            "= (clock_timestamp() AT TIME ZONE %s)::date",
            (cfg.timezone, cfg.timezone),
        )
        if int((await cur.fetchone())[0]) >= min(1, cfg.eyp_social_daily_cap):
            return None
        cur = await conn.execute(
            "UPDATE projects SET social_reserved_at=clock_timestamp() "
            "WHERE id=%s AND social_reserved_at IS NULL AND social_published_at IS NULL AND published_telegram=FALSE",
            (project_id,),
        )
        if not cur.rowcount:
            return None
    return await publish()


async def mark_eyp_social_published(project_id) -> None:
    """Promueve una ficha EYP al flujo completo después de publicarse en Telegram."""
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE projects SET publication_scope='all', "
            "social_published_at=COALESCE(social_published_at, now()), updated=now() "
            "WHERE id=%s AND source='eyp'",
            (project_id,),
        )


async def find_by_hash(hash_: str) -> dict[str, Any] | None:
    """Solo cuenta como duplicado si la que ya existe sigue ABIERTA — una cerrada
    (borrada por el coordinador) o expirada no debe bloquear un reenvío nuevo."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM projects WHERE hash = %s AND status = 'open'", (hash_,)
            )
            return await cur.fetchone()


async def find_similar(embedding: list[float], threshold: float | None = None) -> dict[str, Any] | None:
    """Devuelve la oportunidad ABIERTA más parecida (coseno) si supera el umbral de
    similitud. Solo entre las abiertas: una cerrada o expirada no bloquea el reenvío."""
    threshold = cfg.dedup_threshold if threshold is None else threshold
    v = _vec(embedding)
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT id, identifier, title, 1 - (embedding <=> %s) AS similarity "
                "FROM projects WHERE embedding IS NOT NULL AND status = 'open' "
                "ORDER BY embedding <=> %s LIMIT 1",
                (v, v),
            )
            row = await cur.fetchone()
    if row and row["similarity"] is not None and row["similarity"] >= threshold:
        return row
    return None


async def find_cross_lang_dup(
    embedding: list[float], country_code: str | None, start_date, threshold: float | None = None
) -> dict[str, Any] | None:
    """Detecta la MISMA oportunidad ABIERTA publicada en otro idioma: busca la más parecida
    ENTRE las abiertas que comparten país y fecha de inicio (señal fuerte) y baja el umbral
    de similitud, porque con país+fecha ya coincidiendo un coseno moderado basta."""
    if not country_code or not start_date:
        return None
    threshold = cfg.dedup_crosslang_threshold if threshold is None else threshold
    v = _vec(embedding)
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT id, identifier, title, 1 - (embedding <=> %s) AS similarity "
                "FROM projects WHERE embedding IS NOT NULL AND status = 'open' "
                "AND country_code = %s AND start_date = %s "
                "ORDER BY embedding <=> %s LIMIT 1",
                (v, country_code, start_date, v),
            )
            row = await cur.fetchone()
    if row and row["similarity"] is not None and row["similarity"] >= threshold:
        return row
    return None


async def list_open() -> list[dict[str, Any]]:
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                # El cron diario las marca 'expired'; este filtro evita mostrarlas si falla.
                "SELECT * FROM projects WHERE status = 'open' "
                "AND (application_deadline IS NULL OR application_deadline >= CURRENT_DATE) "
                "ORDER BY application_deadline IS NULL, application_deadline ASC"
            )
            return await cur.fetchall()


async def get_by_identifier(identifier: str) -> dict[str, Any] | None:
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT * FROM projects WHERE identifier = %s", (identifier,))
            return await cur.fetchone()


async def list_open_by_user(user_id: int) -> list[dict[str, Any]]:
    """Oportunidades ABIERTAS que envió este coordinador (su backlog editable), la más
    reciente arriba — mismo orden que el histórico, para encontrar de un vistazo lo que
    acabas de mandar."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM projects WHERE status = 'open' AND submitted_by_id = %s "
                "ORDER BY created DESC",
                (user_id,),
            )
            return await cur.fetchall()


async def list_all_by_user(user_id: int, limit: int = 20) -> list[dict[str, Any]]:
    """TODO lo que ha publicado este coordinador, cualquier estado (histórico)."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM projects WHERE submitted_by_id = %s ORDER BY created DESC LIMIT %s",
                (user_id, limit),
            )
            return await cur.fetchall()


async def close_project(identifier: str) -> None:
    """Cierra una oportunidad a petición de quien la publicó (o un admin): deja de estar
    'open', así que desaparece del mapa/lista y de list_open_by_user. No es un DELETE de
    verdad — no borra la fila ni el hash de dedup — y NO retira el mensaje ya publicado
    en el canal de Telegram, eso no se puede deshacer."""
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE projects SET status = 'closed', updated = now() WHERE identifier = %s",
            (identifier,),
        )


# Campos que el coordinador puede reeditar (los mismos que extrae el LLM). NO se toca
# identifier, hash, submitted_by, telegram_message_id, embedding ni created.
_EDITABLE_COLS = [
    "title", "type", "topic", "organiser_name", "summary", "country_code", "location",
    "start_date", "end_date", "application_deadline", "deadline_estimated",
    "infopack_url", "application_url", "max_participants",
    "participant_min_age", "participant_max_age", "cost", "contact_information",
    "detailed_description", "programme_details", "learning_outcomes",
    "participant_profile", "accommodation_details", "covered_costs", "travel_details",
    "eligibility_countries", "infopack_enriched",
    "image_url", "image_credit", "image_source_url", "image_origin",
    "latitude", "longitude",
]


async def update_project(identifier: str, fields: dict[str, Any]) -> dict[str, Any] | None:
    """Actualiza los campos editables de una oportunidad ya publicada (edición por el
    coordinador). Solo cambia lo que aparezca en `fields`; devuelve la fila actualizada."""
    if "eligibility_countries" in fields:
        from app.eligibility import parse_eligibility_label
        codes, scope = parse_eligibility_label(fields.get("eligibility_countries"))
        fields = {**fields, "eligibility_country_codes": codes, "eligibility_scope": scope}
    allowed = _EDITABLE_COLS + ["eligibility_country_codes", "eligibility_scope"]
    cols = [c for c in allowed if c in fields]
    if not cols:
        return await get_by_identifier(identifier)
    row = {c: fields[c] for c in cols}
    row["identifier"] = identifier
    sets = ", ".join(f"{c} = %({c})s" for c in cols)
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"UPDATE projects SET {sets}, updated = now() WHERE identifier = %(identifier)s RETURNING *",
                row,
            )
            return await cur.fetchone()


async def search(
    *, q: str | None = None, type_: str | None = None, country: str | None = None,
    topic: str | None = None, only_open: bool = True, limit: int = 50,
) -> list[dict[str, Any]]:
    where, params = [], []
    if only_open:
        where.append("status = 'open'")
    if type_:
        where.append("type = %s"); params.append(type_)
    if country:
        where.append("country_code = %s"); params.append(country.upper()[:2])
    if topic:
        where.append("topic ILIKE %s"); params.append(f"%{topic}%")
    if q:
        where.append("(title ILIKE %s OR raw_message ILIKE %s OR topic ILIKE %s)")
        params += [f"%{q}%", f"%{q}%", f"%{q}%"]
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    params.append(limit)
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"SELECT * FROM projects {clause} "
                f"ORDER BY application_deadline IS NULL, application_deadline ASC LIMIT %s",
                params,
            )
            return await cur.fetchall()


async def set_coords(project_id, lat: float, lon: float) -> None:
    """Guarda las coordenadas del mapa (se geocodifica una sola vez, al crear la ficha)."""
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE projects SET latitude = %s, longitude = %s, updated = now() WHERE id = %s",
            (lat, lon, project_id),
        )


async def list_without_coords(only_open: bool = True) -> list[dict[str, Any]]:
    """Fichas sin geocodificar todavía (para el backfill de las creadas antes del mapa)."""
    clause = "AND status = 'open'" if only_open else ""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"SELECT id, identifier, title, location, country_code FROM projects "
                f"WHERE (latitude IS NULL OR longitude IS NULL) {clause} ORDER BY created"
            )
            return await cur.fetchall()


async def list_without_embedding(only_open: bool = True) -> list[dict[str, Any]]:
    """Fichas sin vector de deduplicación (p.ej. publicadas mientras Gemini daba 429)."""
    clause = "AND status = 'open'" if only_open else ""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"SELECT id, identifier, title, raw_message FROM projects "
                f"WHERE embedding IS NULL {clause} ORDER BY created"
            )
            return await cur.fetchall()


async def set_embedding(project_id, embedding: list[float]) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE projects SET embedding = %s, updated = now() WHERE id = %s",
            (_vec(embedding), project_id),
        )


async def list_without_details(only_open: bool = True) -> list[dict[str, Any]]:
    """Fichas creadas antes de la descripción editorial extensa."""
    clause = "AND status = 'open'" if only_open else ""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT identifier, title, raw_message FROM projects "
                f"WHERE detailed_description IS NULL {clause} ORDER BY created"
            )
            return await cur.fetchall()


async def list_without_images(only_open: bool = True) -> list[dict[str, Any]]:
    """Fichas que todavía dependen de la fotografía local de respaldo."""
    where = "image_url IS NULL"
    if only_open:
        where += " AND status = 'open'"
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(f"SELECT * FROM projects WHERE {where} ORDER BY created DESC")
            return await cur.fetchall()


async def open_image_sources() -> set[str]:
    """Fotos Pexels ya visibles en el catálogo abierto, para evitar repetirlas."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT DISTINCT image_source_url FROM projects WHERE status = 'open' "
            "AND image_origin = 'pexels' AND image_source_url IS NOT NULL"
        )
        return {row[0] for row in await cur.fetchall()}


async def list_open_geo() -> list[dict[str, Any]]:
    """Oportunidades abiertas que tienen coordenadas (las que se pintan en el mapa)."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM projects WHERE status = 'open' "
                "AND latitude IS NOT NULL AND longitude IS NOT NULL "
                "ORDER BY application_deadline IS NULL, application_deadline ASC"
            )
            return await cur.fetchall()


async def mark_published(project_id, message_id: int | None = None) -> None:
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "UPDATE projects SET published_telegram = TRUE, telegram_message_id = %s, updated = now(), "
            "social_published_at = CASE WHEN type='VOLUNTEERING' THEN clock_timestamp() ELSE social_published_at END "
            "WHERE id = %s AND published_telegram = FALSE",
            (message_id, project_id),
        )
        # Contador histórico de publicadas: solo suma si esta ficha no estaba ya publicada
        # (rowcount 0 = ya lo estaba), para que reintentos/reejecuciones no lo inflen.
        if cur.rowcount:
            await conn.execute(
                "INSERT INTO counters (key, value) VALUES ('published', 1) "
                "ON CONFLICT (key) DO UPDATE SET value = counters.value + 1"
            )
        elif message_id is not None:
            # Ya estaba publicada pero llega un message_id (p.ej. republicación): actualiza
            # el enlace sin volver a contar.
            await conn.execute(
                "UPDATE projects SET telegram_message_id = %s, updated = now() WHERE id = %s",
                (message_id, project_id),
            )


# ── Contadores de la web (visitas + publicadas) ──────────────────────────────
async def bump_visit() -> dict[str, int]:
    """Suma 1 a las visitas (contador acumulado + desglose del día de hoy) y devuelve las
    visitas y el total histórico de publicadas."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "INSERT INTO counters (key, value) VALUES ('visits', 1) "
            "ON CONFLICT (key) DO UPDATE SET value = counters.value + 1 RETURNING value"
        )
        visits = (await cur.fetchone())[0]
        await conn.execute(
            "INSERT INTO daily_visits (day, count) VALUES (current_date, 1) "
            "ON CONFLICT (day) DO UPDATE SET count = daily_visits.count + 1"
        )
        cur = await conn.execute("SELECT value FROM counters WHERE key = 'published'")
        row = await cur.fetchone()
        return {"visits": visits, "published": row[0] if row else 0}


_CLICK_KINDS = ("info", "form", "infopack")
_INTERACTION_KINDS = (
    "view", *_CLICK_KINDS, "save", "compare", "calendar", "application", "assistant",
)


async def bump_click(kind: str, identifier: str | None = None) -> None:
    """Contador agregado de clics en los enlaces salientes de cada tarjeta (Más info / Form
    / Infopack) — mismo mecanismo que `bump_visit`, reutilizando `counters` en vez de una
    tabla nueva. Agregado puro: no se guarda a qué oportunidad ni quién hizo clic."""
    if kind not in _CLICK_KINDS:
        return
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO counters (key, value) VALUES (%s, 1) "
            "ON CONFLICT (key) DO UPDATE SET value = counters.value + 1",
            (f"click_{kind}",),
        )
    if identifier:
        # En su propia conexión y a prueba de fallos: el contador global no debe
        # depender de que exista `project_interactions` (migración 0017).
        await bump_project_interaction(identifier, kind)


async def bump_project_interaction(identifier: str, kind: str) -> None:
    """Registra una interacción diaria anónima para el ranking semanal.

    Tolera que la migración 0017 (`project_interactions`) aún no esté aplicada:
    en ese caso no cuenta nada en vez de romper el beacon."""
    if kind not in _INTERACTION_KINDS:
        return
    try:
        async with get_pool().connection() as conn:
            await conn.execute(
                "INSERT INTO project_interactions (project_id, day, kind, count) "
                "SELECT id, current_date, %s, 1 FROM projects WHERE identifier = %s "
                "ON CONFLICT (project_id, day, kind) DO UPDATE "
                "SET count = project_interactions.count + 1",
                (kind, identifier),
            )
    except (pg_errors.UndefinedTable, pg_errors.CheckViolation):
        return


async def list_top_projects(days: int = 7, limit: int = 3, *, kinds: tuple[str, ...] = ("info", "form", "infopack")) -> list[dict[str, Any]]:
    """Top de abiertas por interacciones de los tipos indicados durante la ventana.

    Los resúmenes usan clics salientes por defecto; la portada pide vistas de ficha.
    """
    days = max(1, min(days, 31))
    limit = max(1, min(limit, 10))
    try:
        async with get_pool().connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT p.*, SUM(i.count)::int AS interaction_score, "
                    "SUM(i.count)::int AS interactions "
                    "FROM projects p JOIN project_interactions i ON i.project_id = p.id "
                    "WHERE p.status = 'open' "
                    "AND (p.application_deadline IS NULL OR p.application_deadline >= current_date) "
                    "AND i.kind = ANY(%s) "
                    "AND i.day >= current_date - %s "
                    "GROUP BY p.id ORDER BY interaction_score DESC, interactions DESC, p.created DESC LIMIT %s",
                    (list(kinds), days - 1, limit),
                )
                return list(await cur.fetchall())
    except pg_errors.UndefinedTable:
        # Migración 0017 pendiente: la portada muestra su estado vacío sin romper.
        return []


async def interest_breakdown(days: int = 30) -> dict[str, Any]:
    """Para /estadisticas ('qué está funcionando'): clics salientes (info/form/infopack)
    y vistas de ficha, agregados por TIPO y por PAÍS en los últimos `days` días, más el
    ranking de proyectos. Solo recuentos agregados; nada identifica a nadie."""
    days = max(7, min(days, 90))
    empty: dict[str, Any] = {"period_days": days, "by_type": [], "by_country": [], "top_projects": []}
    clicks = "i.kind IN ('info', 'form', 'infopack')"
    frm = ("FROM project_interactions i JOIN projects p ON p.id = i.project_id "
           "WHERE i.day >= current_date - %s")
    try:
        async with get_pool().connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    f"SELECT p.type, SUM(i.count) FILTER (WHERE {clicks})::int AS clicks, "
                    f"SUM(i.count) FILTER (WHERE i.kind = 'view')::int AS views "
                    f"{frm} AND p.type IS NOT NULL GROUP BY p.type ORDER BY clicks DESC NULLS LAST",
                    (days - 1,),
                )
                by_type = list(await cur.fetchall())
                await cur.execute(
                    f"SELECT p.country_code, SUM(i.count) FILTER (WHERE {clicks})::int AS clicks, "
                    f"SUM(i.count) FILTER (WHERE i.kind = 'view')::int AS views "
                    f"{frm} AND p.country_code IS NOT NULL GROUP BY p.country_code "
                    f"ORDER BY clicks DESC NULLS LAST LIMIT 12",
                    (days - 1,),
                )
                by_country = list(await cur.fetchall())
                await cur.execute(
                    f"SELECT p.identifier, p.title, p.type, p.country_code, p.status, "
                    f"p.application_deadline, "
                    f"SUM(i.count) FILTER (WHERE {clicks})::int AS clicks, "
                    f"SUM(i.count) FILTER (WHERE i.kind = 'view')::int AS views "
                    f"{frm} GROUP BY p.id "
                    f"ORDER BY clicks DESC NULLS LAST, views DESC NULLS LAST LIMIT 10",
                    (days - 1,),
                )
                top = list(await cur.fetchall())
        return {"period_days": days, "by_type": by_type, "by_country": by_country, "top_projects": top}
    except pg_errors.UndefinedTable:
        return empty


async def get_click_counts() -> dict[str, int]:
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT key, value FROM counters WHERE key = ANY(%s)",
            ([f"click_{k}" for k in _CLICK_KINDS],),
        )
        rows = dict(await cur.fetchall())
        return {k: rows.get(f"click_{k}", 0) for k in _CLICK_KINDS}


async def bump_chat_query_counter() -> None:
    """Contador agregado de preguntas hechas al chat del mapa (para el informe de impacto
    del KA210) — NO se guarda el texto de la pregunta, solo este total (docs/chatbot_mapa.md §6)."""
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO counters (key, value) VALUES ('chat_queries', 1) "
            "ON CONFLICT (key) DO UPDATE SET value = counters.value + 1"
        )


# ── Gasto real del chat del mapa contra Gemini (tabla chat_usage, mes en curso) ─────────
async def get_chat_usage(month: str) -> dict[str, Any] | None:
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT * FROM chat_usage WHERE month = %s", (month,))
            return await cur.fetchone()


async def add_chat_usage(month: str, cost_usd: float) -> dict[str, Any]:
    """Suma el coste REAL (medido con usage_metadata) de una consulta al chat, y 1 al nº de
    consultas del mes. Upsert: crea la fila del mes la primera vez que hace falta."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "INSERT INTO chat_usage (month, spent_usd, queries) VALUES (%s, %s, 1) "
            "ON CONFLICT (month) DO UPDATE SET "
            "spent_usd = chat_usage.spent_usd + EXCLUDED.spent_usd, "
            "queries = chat_usage.queries + 1 "
            "RETURNING spent_usd, queries, alerted",
            (month, cost_usd),
        )
        row = await cur.fetchone()
        return {"spent_usd": float(row[0]), "queries": row[1], "alerted": row[2]}


async def mark_chat_alerted(month: str) -> None:
    """Marca que ya se avisó a los admins del presupuesto agotado este mes, para no
    repetir el aviso en cada consulta rechazada (docs/chatbot_mapa.md §8.3)."""
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO chat_usage (month, alerted) VALUES (%s, TRUE) "
            "ON CONFLICT (month) DO UPDATE SET alerted = TRUE",
            (month,),
        )


async def get_extraction_usage(month: str) -> dict[str, Any] | None:
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT * FROM extraction_usage WHERE month = %s", (month,))
            return await cur.fetchone()


async def add_extraction_usage(month: str, cost_usd: float, count: int = 1) -> dict[str, Any]:
    """Suma el coste REAL (usage_metadata) de N llamadas de extracción (un mensaje del bot o
    una ficha de SALTO = 1 llamada), y N al nº de llamadas del mes. Mismo patrón que
    add_chat_usage, sin `alerted`: aquí no hay presupuesto que cortar."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "INSERT INTO extraction_usage (month, spent_usd, queries) VALUES (%s, %s, %s) "
            "ON CONFLICT (month) DO UPDATE SET "
            "spent_usd = extraction_usage.spent_usd + EXCLUDED.spent_usd, "
            "queries = extraction_usage.queries + EXCLUDED.queries "
            "RETURNING spent_usd, queries",
            (month, cost_usd, count),
        )
        row = await cur.fetchone()
        return {"spent_usd": float(row[0]), "queries": row[1]}


async def expire_past_deadline(today: date) -> int:
    """Expira las oportunidades cuya fecha límite ya llegó (incluido el propio día: si la
    deadline es hoy, se considera cerrada y no sale en el resumen de esta noche)."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "UPDATE projects SET status = 'expired', updated = now() "
            "WHERE status = 'open' AND application_deadline IS NOT NULL AND application_deadline <= %s",
            (today,),
        )
        return cur.rowcount


# ─── Acceso abierto: bloqueados ─────────────────────────────────────────────
async def is_admin(user_id: int) -> bool:
    return user_id in cfg.admin_telegram_ids


async def is_blocked(user_id: int) -> bool:
    if user_id in cfg.admin_telegram_ids:
        return False
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT 1 FROM blocked_users WHERE telegram_user_id = %s", (user_id,)
        )
        return (await cur.fetchone()) is not None


async def block_user(user_id: int, reason: str, blocked_by: int | None = None) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO blocked_users (telegram_user_id, reason, blocked_by) VALUES (%s, %s, %s) "
            "ON CONFLICT (telegram_user_id) DO UPDATE SET "
            "reason = EXCLUDED.reason, blocked_by = EXCLUDED.blocked_by, blocked_at = now()",
            (user_id, reason, blocked_by),
        )


async def unblock_user(user_id: int) -> None:
    async with get_pool().connection() as conn:
        await conn.execute("DELETE FROM blocked_users WHERE telegram_user_id = %s", (user_id,))


# ─── Tracking de envíos (límite diario + detección de spam) ────────────────
async def log_submission(
    user_id: int, status: str, project_id=None, raw_text: str | None = None, reason: str | None = None,
) -> None:
    """`raw_text`/`reason` solo tienen sentido en los estados que NO crean un `projects` (ahí
    ya vive el texto en `raw_message`) -- p.ej. `not_opportunity`, `error`, `rate_limited`. Se
    recortan a 4000 caracteres: esto es para depurar un rechazo puntual, no para archivar el
    mensaje entero de nadie."""
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO submissions (telegram_user_id, status, project_id, raw_text, reason) "
            "VALUES (%s, %s, %s, %s, %s)",
            (user_id, status, project_id, raw_text[:4000] if raw_text else None, reason[:2000] if reason else None),
        )


async def count_created_since(user_id: int, since: datetime) -> int:
    """Cuántas oportunidades ha creado ese usuario desde `since` (para el límite diario)."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT count(*) FROM submissions WHERE telegram_user_id = %s AND status = 'created' "
            "AND created >= %s",
            (user_id, since),
        )
        row = await cur.fetchone()
        return row[0]


async def recent_statuses(user_id: int, limit: int) -> list[str]:
    """Últimos `limit` resultados de ese usuario, más reciente primero (para detectar spam)."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT status FROM submissions WHERE telegram_user_id = %s ORDER BY created DESC LIMIT %s",
            (user_id, limit),
        )
        rows = await cur.fetchall()
        return [r[0] for r in rows]


async def list_published_since(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Oportunidades publicadas con éxito en el rango [start, end) (resumen diario WhatsApp)."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM projects WHERE published_telegram = TRUE "
                "AND created >= %s AND created < %s ORDER BY created ASC",
                (start, end),
            )
            return await cur.fetchall()


async def count_published_since(since: datetime) -> int:
    """Cuántas oportunidades se han publicado con éxito desde `since` (resumen semanal)."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT count(*) FROM projects WHERE published_telegram = TRUE AND created >= %s",
            (since,),
        )
        return (await cur.fetchone())[0]


async def count_open() -> int:
    async with get_pool().connection() as conn:
        cur = await conn.execute("SELECT count(*) FROM projects WHERE status = 'open'")
        return (await cur.fetchone())[0]


async def country_breakdown_since(since: datetime, limit: int = 5) -> list[dict[str, Any]]:
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT country_code, count(*) AS n FROM projects "
                "WHERE published_telegram = TRUE AND created >= %s AND country_code IS NOT NULL "
                "GROUP BY country_code ORDER BY n DESC LIMIT %s",
                (since, limit),
            )
            return await cur.fetchall()


async def type_breakdown_since(since: datetime, limit: int = 5) -> list[dict[str, Any]]:
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT type, count(*) AS n FROM projects "
                "WHERE published_telegram = TRUE AND created >= %s AND type IS NOT NULL "
                "GROUP BY type ORDER BY n DESC LIMIT %s",
                (since, limit),
            )
            return await cur.fetchall()


# ── Página /estadisticas (docs/ideas_futuras_web.md #12/#26) ─────────────────────────────

async def count_total_published() -> int:
    """Total histórico de oportunidades publicadas, cualquier estado — la métrica "de
    siempre" de la página de estadísticas, no solo las que están abiertas ahora mismo."""
    async with get_pool().connection() as conn:
        cur = await conn.execute("SELECT count(*) FROM projects WHERE published_telegram = TRUE")
        return (await cur.fetchone())[0]


async def get_total_visits() -> int:
    """El contador acumulado de siempre (`counters.visits`), el mismo que pie del mapa —
    para la tarjeta KPI de /estadisticas: el histórico diario (`daily_visits`) es reciente,
    así que este número cubre lo que el desglose por día todavía no puede reconstruir."""
    async with get_pool().connection() as conn:
        cur = await conn.execute("SELECT value FROM counters WHERE key = 'visits'")
        row = await cur.fetchone()
        return row[0] if row else 0


async def country_breakdown_all(limit: int = 10) -> list[dict[str, Any]]:
    """Top países de todo el histórico (no solo "desde hace N días" como
    `country_breakdown_since`, que alimenta el resumen semanal) — para el ranking de la
    página de estadísticas."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT country_code, count(*) AS n FROM projects "
                "WHERE published_telegram = TRUE AND country_code IS NOT NULL "
                "GROUP BY country_code ORDER BY n DESC LIMIT %s",
                (limit,),
            )
            return await cur.fetchall()


async def monthly_counts() -> list[dict[str, Any]]:
    """Todos los meses desde la primera publicación, incluidos los meses a cero."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT to_char(month, 'YYYY-MM') AS month, coalesce(n, 0) AS n FROM "
                "generate_series(coalesce((SELECT date_trunc('month', min(created)) FROM projects "
                "WHERE published_telegram = TRUE), date_trunc('month', now())), "
                "date_trunc('month', now()), '1 month') AS month "
                "LEFT JOIN ("
                "  SELECT date_trunc('month', created) AS month, count(*) AS n FROM projects "
                "  WHERE published_telegram = TRUE GROUP BY 1"
                ") p USING (month) "
                "ORDER BY month",
            )
            return await cur.fetchall()


async def organiser_breakdown(limit: int = 200) -> list[dict[str, Any]]:
    """Asociaciones/organizadores capturados (campo `organiser_name`, ~24% de cobertura
    hoy) con su recuento total, abiertas ahora mismo, y el listado completo de sus
    proyectos (histórico + abiertos) para el desplegable de la pestaña Asociaciones —
    ordenado por nº de proyectos descendente."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT organiser_name, count(*) AS total, "
                "count(*) FILTER (WHERE status = 'open') AS open_n, "
                "json_agg(json_build_object("
                "  'identifier', identifier, 'title', title, 'type', type, "
                "  'status', status, 'country_code', country_code, "
                "  'application_deadline', application_deadline"
                ") ORDER BY status = 'open' DESC, created DESC) AS projects "
                "FROM projects "
                "WHERE organiser_name IS NOT NULL AND organiser_name != '' "
                "GROUP BY organiser_name ORDER BY total DESC LIMIT %s",
                (limit,),
            )
            return await cur.fetchall()


async def distinct_organiser_names() -> list[str]:
    """Nombres de asociación ya guardados (para canonicalizar variantes tipo 'Tierra Nómada'
    vs 'tierra nomada' antes de guardar uno nuevo -- ver `project.canonicalize_organiser`)."""
    async with get_pool().connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT DISTINCT organiser_name FROM projects "
                "WHERE organiser_name IS NOT NULL AND organiser_name != ''"
            )
            rows = await cur.fetchall()
            return [r[0] for r in rows]


async def daily_visits_since(days: int = 400) -> list[dict[str, Any]]:
    """Visitas por día de los últimos `days` días (huecos rellenados a 0 -- un día sin
    visitas también es dato). Solo hay datos reales desde que existe `daily_visits`
    (0012_daily_visits.sql); los días anteriores a esa fecha salen a 0 aunque hubiera
    visitas reales, porque no se guardó el desglose diario hasta entonces."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT to_char(d.day, 'YYYY-MM-DD') AS day, coalesce(v.count, 0) AS n FROM "
                "generate_series(current_date - (%s || ' days')::interval, current_date, '1 day') AS d(day) "
                "LEFT JOIN daily_visits v ON v.day = d.day::date "
                "ORDER BY d.day",
                (days - 1,),
            )
            return await cur.fetchall()


async def list_closed(limit: int = 60) -> list[dict[str, Any]]:
    """Archivo de oportunidades cerradas/expiradas, la más reciente primero — para que una
    oportunidad cerrada no desaparezca sin dejar rastro (docs/ideas_futuras_web.md #11)."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM projects WHERE status IN ('closed', 'expired') "
                "ORDER BY updated DESC NULLS LAST, created DESC LIMIT %s",
                (limit,),
            )
            return await cur.fetchall()



async def contributors_count() -> int:
    """Cuántas personas han mandado oportunidades A MANO ('gestor' por el bot, 'web' por el
    panel), para el agradecimiento de /quienes-somos. Solo el recuento: los nombres y usuarios
    de Telegram son datos personales y no salen de la BD."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT count(DISTINCT submitted_by) FROM projects "
            "WHERE source IN ('gestor', 'web') AND submitted_by IS NOT NULL AND submitted_by != ''"
        )
        return (await cur.fetchone())[0]


async def heatmap_points() -> list[dict[str, Any]]:
    """Coordenadas reales (ciudad si se conoce, centro del país si no) de TODAS las
    oportunidades publicadas con lat/lon, cualquier estado — para el mapa de calor de
    /estadisticas. A diferencia del ranking por país, esto da densidad real por ciudad/
    región en vez de un único punto agregado por país."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT latitude, longitude FROM projects "
                "WHERE published_telegram = TRUE AND latitude IS NOT NULL AND longitude IS NOT NULL"
            )
            return await cur.fetchall()


async def enqueue_salto_backlog(url: str, fields: dict, scheduled_at: datetime, id_num: int | None = None) -> None:
    """Cola temporal (`salto_backlog`, ver migración 0007) para publicar el backlog inicial
    de SALTO-YOUTH de forma escalonada. `fields` ya viene normalizado por
    `pipeline.preview()` — se serializa a mano (con `default=str`) porque trae objetos
    `date` que el adaptador jsonb no sabe convertir solo. `id_num` (migración 0011) solo
    viene relleno para el sobrante del escaneo diario (tope por pasada, no el backlog
    inicial) — permite, al publicarse, marcar también `salto_ids` como 'published'."""
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO salto_backlog (url, fields, scheduled_at, id_num) VALUES (%s, %s::jsonb, %s, %s)",
            (url, json.dumps(fields, default=str), scheduled_at, id_num),
        )


async def due_salto_backlog(now: datetime) -> list[dict[str, Any]]:
    """Fichas en cola cuya hora programada ya llegó y aún no se han publicado."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT id, url, fields, id_num FROM salto_backlog "
                "WHERE scheduled_at <= %s AND published_identifier IS NULL "
                "ORDER BY scheduled_at ASC",
                (now,),
            )
            return await cur.fetchall()


async def mark_salto_backlog_published(backlog_id: int, identifier: str, id_num: int | None = None) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE salto_backlog SET published_identifier = %s WHERE id = %s",
            (identifier, backlog_id),
        )
        # Sobrante del escaneo diario (ver enqueue_salto_backlog): sin esto, su fila en
        # `salto_ids` se quedaría en 'queued' para siempre en vez de reflejar que ya salió.
        if id_num is not None:
            await conn.execute(
                "UPDATE salto_ids SET status = 'published', identifier = %s, checked_at = now() WHERE id_num = %s",
                (identifier, id_num),
            )


async def list_salto_retry_ids() -> list[int]:
    """IDs de SALTO a reintentar cada día: "borrador" (redirige a login, aún no público) o
    "error" (fallo transitorio de red/extracción la vez anterior) — ambos quedarían fuera
    del rango que el escaneo por cursor vuelve a mirar, así que sin este reintento se
    perderían para siempre (ver migración 0008 y bug real corregido 2026-07-26)."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT id_num FROM salto_ids WHERE status IN ('draft', 'error') ORDER BY id_num"
        )
        rows = await cur.fetchall()
        return [r[0] for r in rows]


async def upsert_salto_id(id_num: int, status: str, identifier: str | None = None) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO salto_ids (id_num, status, identifier, checked_at) VALUES (%s, %s, %s, now()) "
            "ON CONFLICT (id_num) DO UPDATE SET status = EXCLUDED.status, "
            "identifier = EXCLUDED.identifier, checked_at = now()",
            (id_num, status, identifier),
        )


async def get_salto_scan_cursor(default: int) -> int:
    """Último id_num probado (exista o no) — punto de partida del escaneo de mañana."""
    async with get_pool().connection() as conn:
        cur = await conn.execute("SELECT last_checked_id FROM salto_scan_cursor WHERE id = 1")
        row = await cur.fetchone()
        return row[0] if row else default


async def set_salto_scan_cursor(last_checked_id: int) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO salto_scan_cursor (id, last_checked_id) VALUES (1, %s) "
            "ON CONFLICT (id) DO UPDATE SET last_checked_id = EXCLUDED.last_checked_id",
            (last_checked_id,),
        )


# ── Cola de Instagram ───────────────────────────────────────────────────────
# Una fila por oportunidad (UNIQUE project_id): 'pending' recién encolada, 'published' ya
# salió, 'failed' se rindió tras agotar los intentos. En Postgres, no en un JSON en git.

INSTAGRAM_PUBLISH_LOCK_ID = 2813192449053234

async def claim_instagram_auth_alert(fingerprint: str) -> bool:
    """Permite un aviso de credencial inválida cada 24 h, incluso entre procesos cron."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "INSERT INTO instagram_auth_alerts (id, token_fingerprint) VALUES (TRUE, %s) "
            "ON CONFLICT (id) DO UPDATE SET token_fingerprint = EXCLUDED.token_fingerprint, "
            "last_sent = now() WHERE instagram_auth_alerts.token_fingerprint <> EXCLUDED.token_fingerprint "
            "OR instagram_auth_alerts.last_sent < now() - interval '24 hours' RETURNING id",
            (fingerprint,),
        )
        return await cur.fetchone() is not None


async def get_instagram_token(env_fingerprint: str) -> str | None:
    """Token renovado a partir del que hay ahora en el .env, o None si no se ha renovado."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT token FROM instagram_token WHERE env_fingerprint = %s", (env_fingerprint,)
        )
        row = await cur.fetchone()
    return row[0] if row else None


async def claim_instagram_token_refresh(env_fingerprint: str, every_days: int) -> bool:
    """True si toca renovar: token del .env nuevo, o última renovación hace `every_days` o más.
    Apunta el intento, así que tras un fallo no se repite hasta pasadas 24 h."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "INSERT INTO instagram_token AS t (id, env_fingerprint) VALUES (TRUE, %s) "
            "ON CONFLICT (id) DO UPDATE SET last_attempt = now(), "
            "token = CASE WHEN t.env_fingerprint = EXCLUDED.env_fingerprint THEN t.token END, "
            "expires_at = CASE WHEN t.env_fingerprint = EXCLUDED.env_fingerprint THEN t.expires_at END, "
            "refreshed_at = CASE WHEN t.env_fingerprint = EXCLUDED.env_fingerprint THEN t.refreshed_at END, "
            "env_fingerprint = EXCLUDED.env_fingerprint "
            "WHERE t.env_fingerprint <> EXCLUDED.env_fingerprint "
            "OR (t.last_attempt < now() - interval '24 hours' AND (t.refreshed_at IS NULL "
            "OR t.refreshed_at < now() - make_interval(days => %s))) RETURNING id",
            (env_fingerprint, every_days),
        )
        return await cur.fetchone() is not None


async def save_instagram_token(env_fingerprint: str, token: str, expires_in: int) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE instagram_token SET token = %s, refreshed_at = now(), "
            "expires_at = now() + make_interval(secs => %s) WHERE env_fingerprint = %s",
            (token, expires_in, env_fingerprint),
        )


async def enqueue_instagram(project_id: str) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO instagram_posts (project_id) VALUES (%s) "
            "ON CONFLICT (project_id) DO NOTHING",
            (project_id,),
        )


async def get_instagram_queue_id(project_id: str) -> int | None:
    async with get_pool().connection() as conn:
        cur = await conn.execute("SELECT id FROM instagram_posts WHERE project_id = %s", (project_id,))
        row = await cur.fetchone()
        return row[0] if row else None


async def seconds_since_last_instagram_publish() -> float | None:
    """None si nunca se ha publicado nada — el espaciado mínimo no aplica al primer post."""
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "SELECT extract(epoch FROM now() - MAX(updated)) FROM instagram_posts WHERE status = 'published'"
        )
        row = await cur.fetchone()
        return row[0] if row and row[0] is not None else None


async def list_pending_instagram(max_attempts: int, limit: int = 20) -> list[dict[str, Any]]:
    """Pendientes de publicar: 'pending' de siempre, o 'failed' que aún no ha agotado sus
    intentos (para que el barrido periódico los reintente). Prioriza lo que cierra antes —
    una oportunidad de última hora no debe esperar cola detrás de una de dentro de 3 meses.

    Exige `p.status = 'open'`: se encola en cuanto se publica en Telegram, tanto si
    Instagram está configurado como si no — si la cuenta tarda en montarse (semanas) y
    mientras tanto una oportunidad caduca, no tiene sentido publicarla igual cuando por fin
    se active. La cola simplemente la ignora, ya expiró."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT ip.id AS queue_id, ip.attempts, p.* "
                "FROM instagram_posts ip JOIN projects p ON p.id = ip.project_id "
                "WHERE ip.status IN ('pending', 'failed') AND ip.attempts < %s AND p.status = 'open' "
                "ORDER BY p.application_deadline IS NULL, p.application_deadline ASC, ip.created ASC "
                "LIMIT %s",
                (max_attempts, limit),
            )
            return await cur.fetchall()


async def mark_instagram_published(queue_id: int, media_id: str, story_media_id: str | None) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE instagram_posts SET status = 'published', media_id = %s, "
            "story_media_id = %s, updated = now() WHERE id = %s",
            (media_id, story_media_id, queue_id),
        )


async def list_missing_instagram_stories(max_attempts: int, limit: int = 20) -> list[dict[str, Any]]:
    """Stories fallidas recientemente; el feed ya salió y no debe repetirse."""
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT ip.id AS queue_id, ip.attempts, p.* "
                "FROM instagram_posts ip JOIN projects p ON p.id = ip.project_id "
                "WHERE ip.status = 'published' AND ip.story_media_id IS NULL "
                "AND ip.attempts < %s AND ip.updated > now() - interval '2 days' "
                "AND ip.updated < now() - CASE WHEN ip.attempts >= 2 "
                "THEN interval '24 hours' ELSE interval '1 hour' END "
                "ORDER BY ip.updated ASC LIMIT %s",
                (max_attempts, limit),
            )
            return await cur.fetchall()


async def mark_instagram_story_published(queue_id: int, story_media_id: str) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE instagram_posts SET story_media_id = %s, last_error = NULL, updated = now() WHERE id = %s",
            (story_media_id, queue_id),
        )


async def mark_instagram_story_failed(queue_id: int, error: str) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE instagram_posts SET attempts = attempts + 1, last_error = %s, updated = now() WHERE id = %s",
            (error[:2000], queue_id),
        )


async def mark_instagram_failed(queue_id: int, error: str) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE instagram_posts SET status = 'failed', attempts = attempts + 1, "
            "last_error = %s, updated = now() WHERE id = %s",
            (error[:2000], queue_id),
        )


# ── Notificaciones push de la app móvil (0024_push_devices.sql) ──────────────
# Sin cuentas: solo token anónimo de Expo + plataforma + tipos + marcas de tiempo.

async def upsert_push_device(token: str, platform: str, types: list[str], daily_digest: bool) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO push_devices (token, platform, types, daily_digest) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (token) DO UPDATE SET platform = EXCLUDED.platform, types = EXCLUDED.types, "
            "daily_digest = EXCLUDED.daily_digest, last_seen_at = now()",
            (token, platform, types, daily_digest),
        )


async def delete_push_devices(tokens: list[str]) -> int:
    if not tokens:
        return 0
    async with get_pool().connection() as conn:
        cur = await conn.execute("DELETE FROM push_devices WHERE token = ANY(%s)", (list(tokens),))
        return cur.rowcount


async def list_push_digest_devices() -> list[dict[str, Any]]:
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT token, platform, types FROM push_devices WHERE daily_digest = TRUE ORDER BY created_at"
            )
            return await cur.fetchall()


async def last_push_digest_at() -> datetime | None:
    async with get_pool().connection() as conn:
        cur = await conn.execute("SELECT max(sent_at) FROM push_digest_runs")
        return (await cur.fetchone())[0]


async def record_push_digest_run(sent_at: datetime, project_count: int, device_count: int) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "INSERT INTO push_digest_runs (sent_at, project_count, device_count) VALUES (%s, %s, %s)",
            (sent_at, project_count, device_count),
        )


async def delete_push_devices_not_seen_since(pairs: list[tuple[str, datetime]]) -> int:
    """Borra tokens (token, enviado_en) que Expo dio por DeviceNotRegistered en un recibo,
    salvo los que la app ha vuelto a registrar después de ese envío (last_seen_at posterior):
    el recibo llega tarde y no debe tumbar un alta nueva del mismo token."""
    if not pairs:
        return 0
    tokens = [t for t, _ in pairs]
    sent = [s for _, s in pairs]
    async with get_pool().connection() as conn:
        cur = await conn.execute(
            "DELETE FROM push_devices d USING unnest(%s::text[], %s::timestamptz[]) AS t(token, sent_at) "
            "WHERE d.token = t.token AND d.last_seen_at <= t.sent_at",
            (tokens, sent),
        )
        return cur.rowcount


# ── Tickets push pendientes de recibo (0027_push_tickets.sql) ─────────────────

async def save_push_tickets(tickets: list[tuple[str, str]], created_at: datetime) -> None:
    """Apunta (ticket_id, token) de cada mensaje que Expo aceptó, para consultar su recibo."""
    if not tickets:
        return
    async with get_pool().connection() as conn:
        async with conn.cursor() as cur:
            await cur.executemany(
                "INSERT INTO push_tickets (ticket_id, token, created_at) VALUES (%s, %s, %s) "
                "ON CONFLICT (ticket_id) DO NOTHING",
                [(ticket_id, token, created_at) for ticket_id, token in tickets],
            )


async def list_push_tickets_before(before: datetime) -> list[dict[str, Any]]:
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT ticket_id, token, created_at FROM push_tickets WHERE created_at <= %s "
                "ORDER BY created_at",
                (before,),
            )
            return await cur.fetchall()


async def delete_push_tickets(ticket_ids: list[str]) -> int:
    if not ticket_ids:
        return 0
    async with get_pool().connection() as conn:
        cur = await conn.execute("DELETE FROM push_tickets WHERE ticket_id = ANY(%s)", (list(ticket_ids),))
        return cur.rowcount


async def purge_push_tickets(before: datetime) -> int:
    """Tickets sin recibo pasado el plazo (Expo borra los recibos a las 24 h): ya no sirven."""
    async with get_pool().connection() as conn:
        cur = await conn.execute("DELETE FROM push_tickets WHERE created_at < %s", (before,))
        return cur.rowcount


# ── Agradecimientos a organizaciones (/organizaciones) ───────────────────────────────────
KUDO_REASONS = ("general", "comunicacion", "organizacion", "acogida", "apoyo", "down")
# «down» es el pulgar abajo: solo un emoticono, sin texto ni motivo.


async def change_org_kudo(org_key: str, reason: str, delta: int) -> None:
    """Suma (+1) o retira (-1, botón «deshacer») un agradecimiento anónimo.

    Tolera que la migración 0030 aún no esté aplicada: no cuenta nada en vez de romper."""
    if reason not in KUDO_REASONS or delta not in (1, -1):
        return
    try:
        async with get_pool().connection() as conn:
            if delta > 0:
                await conn.execute(
                    "INSERT INTO organisation_kudos (org_key, reason, count) VALUES (%s, %s, 1) "
                    "ON CONFLICT (org_key, reason) DO UPDATE "
                    "SET count = organisation_kudos.count + 1, updated = now()",
                    (org_key, reason),
                )
            else:
                await conn.execute(
                    "UPDATE organisation_kudos SET count = count - 1, updated = now() "
                    "WHERE org_key = %s AND reason = %s AND count > 0",
                    (org_key, reason),
                )
    except pg_errors.UndefinedTable:
        return


async def org_kudos_summary() -> dict[str, dict[str, int]]:
    """{org_key: {reason: count}} solo de las organizaciones con algún agradecimiento."""
    try:
        async with get_pool().connection() as conn:
            cur = await conn.execute(
                "SELECT org_key, reason, count FROM organisation_kudos WHERE count > 0"
            )
            rows = await cur.fetchall()
    except pg_errors.UndefinedTable:
        return {}
    out: dict[str, dict[str, int]] = {}
    for key, reason, count in rows:
        out.setdefault(key, {})[reason] = count
    return out


# ── Comentarios públicos de organizaciones ────────────────────────────────────────────────
COMMENT_HIDE_AT_REPORTS = 3


async def add_org_comment(org_key: str, body: str, author_name: str | None) -> dict[str, Any] | None:
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "INSERT INTO organisation_comments (org_key, body, author_name) VALUES (%s, %s, %s) "
                "RETURNING id, body, author_name, created",
                (org_key, body, author_name),
            )
            return await cur.fetchone()


async def list_org_comments(org_keys: list[str], limit: int = 50) -> list[dict[str, Any]]:
    async with get_pool().connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT id, body, author_name, created FROM organisation_comments "
                "WHERE org_key = ANY(%s) AND NOT hidden ORDER BY created DESC LIMIT %s",
                (org_keys, limit),
            )
            return await cur.fetchall()


async def report_org_comment(comment_id: int) -> None:
    async with get_pool().connection() as conn:
        await conn.execute(
            "UPDATE organisation_comments SET reports = reports + 1, "
            "hidden = hidden OR reports + 1 >= %s WHERE id = %s",
            (COMMENT_HIDE_AT_REPORTS, comment_id),
        )


async def org_comment_counts() -> dict[str, int]:
    try:
        async with get_pool().connection() as conn:
            cur = await conn.execute(
                "SELECT org_key, count(*) FROM organisation_comments WHERE NOT hidden GROUP BY org_key"
            )
            return {k: n for k, n in await cur.fetchall()}
    except pg_errors.UndefinedTable:
        return {}
