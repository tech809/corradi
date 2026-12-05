"""API FastAPI: catálogo de oportunidades (lectura) + mapa público.

⚠️ Esta API es PÚBLICA (se expone en internet para servir el mapa). Por eso la
serialización usa **lista blanca** de campos, nunca lista negra: así, si mañana se añade
una columna a `projects`, no se filtra sola. Los datos de quien envía la oportunidad
(`submitted_by`, `submitted_by_id`) y el mensaje original NO salen nunca de aquí.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from app import geo
from app import pipeline
from app.domain.project import ISO_ALIASES, clean_contact, is_last_minute
from app.eligibility import parse_eligibility_label
from app.api import app_banner
from app.api import auth
from app.api import directory
from app.api import landing
from app.api import share_cache
from app.config import cfg
from app.db import repository as repo
from app.db import world_repository as world_repo
from app.db.pool import close_pool, open_pool
from app.publisher import instagram, instagram_card

_STATIC = Path(__file__).parent / "static"

# Únicos campos que salen al exterior. Todo lo demás (raw_message, embedding, hash,
# submitted_by, submitted_by_id, source...) se queda dentro.
_PUBLIC_FIELDS = (
    "identifier", "title", "type", "topic", "organiser_name", "summary",
    "country_code", "location", "latitude", "longitude",
    "start_date", "end_date", "application_deadline", "deadline_estimated",
    "infopack_url", "application_url", "max_participants",
    "participant_min_age", "participant_max_age", "cost", "contact_information",
    "detailed_description", "programme_details", "learning_outcomes",
    "participant_profile", "accommodation_details", "covered_costs", "travel_details",
    "eligibility_countries", "eligibility_country_codes", "eligibility_scope", "infopack_enriched",
    "image_url", "image_credit", "image_source_url", "image_origin",
    "source_url", "source_checked_at", "application_deadline_at", "publication_scope",
    "duration_days", "duration_months",
    "status", "telegram_message_id", "created", "updated",
)


_SUBMITTED_BY_RE = re.compile(r"^(.*?)\s*\(@([^)]+)\)\s*$")


def _parse_contributor(submitted_by: str) -> dict[str, str | None]:
    """"Nombre (@usuario)" -> {name, username} para el agradecimiento de /estadisticas.
    "@None" pasa cuando el remitente no tenía username público de Telegram en su momento —
    se enseña el nombre igualmente, solo sin enlace a t.me (no hay a dónde enlazar)."""
    m = _SUBMITTED_BY_RE.match(submitted_by)
    if not m:
        return {"name": submitted_by, "username": None}
    name, username = m.group(1).strip(), m.group(2).strip()
    return {"name": name or username, "username": None if username == "None" else username}


def _clean(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: _clean(row.get(k)) for k in _PUBLIC_FIELDS}
    # Fichas antiguas guardadas con el código Erasmus (EL = Grecia) en vez del ISO (GR).
    if out.get("country_code") in ISO_ALIASES:
        out["country_code"] = ISO_ALIASES[out["country_code"]]
    # Muchas fichas antiguas guardaron `contact_information` con etiquetas colgando sin
    # valor ("... E-Mail: Phone: x"); se sanea en cada respuesta para no depender de un
    # backfill. Las nuevas ya entran limpias por `normalize()`.
    out["contact_information"] = clean_contact(out.get("contact_information"))
    # Compatibilidad con fichas anteriores a la migración: la respuesta queda estructurada
    # desde el primer despliegue aunque el backfill aún no haya recorrido toda la tabla.
    if not out.get("eligibility_country_codes"):
        codes, scope = parse_eligibility_label(out.get("eligibility_countries"))
        out["eligibility_country_codes"], out["eligibility_scope"] = codes, scope
    # Enlace al post original del canal (solo si el canal es público y se guardó el id).
    if cfg.telegram_channel_username and row.get("telegram_message_id"):
        out["channel_url"] = (
            f"https://t.me/{cfg.telegram_channel_username}/{row['telegram_message_id']}"
        )
    else:
        out["channel_url"] = None
    # El pin es aproximado (centro del país) en vez de una ciudad concreta.
    out["approx_location"] = geo.is_country_level(
        row.get("latitude"), row.get("longitude"), row.get("country_code")
    )
    # Aviso de "última hora / últimas plazas" calculado a partir del mensaje original. El
    # mensaje en sí (`raw_message`) NO sale: solo este booleano derivado.
    out["last_minute"] = is_last_minute(row.get("raw_message"))
    return out


# Campos que /api/map NO necesita: ningún HTML/JS de app/api/static los lee (comprobado con
# grep, 2026-11-06). Siguen saliendo en /opportunities/{id} y /api/top. Ojo al añadir una
# lectura nueva en el front: si es uno de estos, hay que sacarlo de aquí.
_MAP_OMIT_FIELDS = frozenset({
    "eligibility_scope", "image_origin", "application_deadline_at", "publication_scope",
    "duration_days", "telegram_message_id", "max_participants",
})


def _serialize_map(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in _serialize(row).items() if k not in _MAP_OMIT_FIELDS}


_WORLD_PUBLIC_FIELDS = _PUBLIC_FIELDS + (
    "source_url", "eligibility_country_codes", "eligibility_scope", "last_checked_at",
)


def _serialize_world(row: dict[str, Any], residence: str | None = None) -> dict[str, Any]:
    out = {key: _clean(row.get(key)) for key in _WORLD_PUBLIC_FIELDS}
    out["contact_information"] = clean_contact(out.get("contact_information"))
    codes = row.get("eligibility_country_codes") or []
    residence = (residence or "").upper()
    out["eligibility_match"] = (
        "unknown" if not codes else "eligible" if residence and residence in codes
        else "not_eligible" if residence else None
    )
    out["approx_location"] = geo.is_country_level(
        row.get("latitude"), row.get("longitude"), row.get("country_code")
    )
    return out


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await open_pool()
    yield
    await close_pool()


app = FastAPI(
    title="CORRADI-BOT API",
    version="0.2.0",
    description="Catálogo público de oportunidades Erasmus+ de Corradi.",
    lifespan=lifespan,
)


@app.middleware("http")
async def hide_unpublished_world_asset(request: Request, call_next):
    """Evita que el HTML en desarrollo sea accesible a través del montaje /assets."""
    if not cfg.world_public_enabled and request.url.path in {"/assets/world.html", "/assets/world.css"}:
        return Response(content="No encontrado", status_code=404, media_type="text/plain")
    # Las páginas HTML se sirven SOLO por sus rutas propias (/, /mapa, /publicar...): por el
    # montaje /assets quedaban accesibles páginas internas (p.ej. /assets/publicar.html).
    if request.url.path.startswith("/assets/") and request.url.path.lower().endswith((".html", ".htm")):
        return Response(content="No encontrado", status_code=404, media_type="text/plain")
    response = await call_next(request)
    # JS/CSS sin nombre versionado: sin esto el navegador aplica caché heurística y, tras un
    # deploy, puede combinar HTML nuevo con JS/CSS viejos. `no-cache` = revalida (304 barato).
    if request.url.path.startswith("/assets/") and request.url.path.endswith((".js", ".css")):
        response.headers["Cache-Control"] = "no-cache"
    return response


# El webhook de WhatsApp SOLO se monta si WhatsApp está activo. Con la API expuesta a
# internet y `TWILIO_VALIDATE_SIGNATURE=false` por defecto, dejarlo montado permitiría a
# cualquiera hacer POST y colar oportunidades en el canal. Hoy HANDOFF_MODE=none, así que
# ni siquiera existe la ruta.
if cfg.handoff_mode in ("whatsapp_twilio", "whatsapp_cloud"):
    from app.api.twilio_webhook import router as twilio_router

    app.include_router(twilio_router)

# Tipografías autoalojadas del mapa (Sora/Manrope, rediseño 2026-07-28) — @font-face en
# mapa.html las pide en /fonts/*.ttf. Cache larga: el nombre de fichero ya lleva el peso,
# así que un cambio de fuente sería un fichero nuevo, no uno que mute bajo la misma URL.
app.mount("/fonts", StaticFiles(directory=_STATIC / "fonts"), name="fonts")
app.mount("/assets", StaticFiles(directory=_STATIC), name="assets")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


def _file_etag(path: Path) -> str:
    """ETag a partir de la fecha de modificación y el tamaño: cambia si el fichero cambia."""
    st = path.stat()
    return f'"{int(st.st_mtime)}-{st.st_size}"'


# La raíz es la puerta de entrada editorial/listado. El mapa conserva sus dos URLs
# públicas históricas: los enlaces ya repartidos siguen funcionando sin redirecciones.
@app.get("/", include_in_schema=False)
async def discover(request: Request) -> Response:
    path = _STATIC / "discover.html"
    if _app_banner_enabled():
        # Con banner de la app la página ya no es el fichero tal cual: ETag del contenido.
        return _html_with_etag(request, _with_app_banner(path.read_text(encoding="utf-8")))
    etag = _file_etag(path)
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="text/html", headers=headers)


def _app_banner_enabled() -> bool:
    return app_banner.is_enabled(cfg.app_store_url, cfg.play_store_url, cfg.app_store_id)


def _with_app_banner(content: str) -> str:
    """Banner «Descarga la app» + meta apple-itunes-app (solo si hay variables, ver app_banner)."""
    if not _app_banner_enabled():
        return content
    return app_banner.inject(content, cfg.app_store_url, cfg.play_store_url, cfg.app_store_id)


def _html_with_etag(request: Request, content: str) -> Response:
    etag = '"' + hashlib.md5(content.encode()).hexdigest() + '"'
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return HTMLResponse(content, headers=headers)


@app.get("/organizaciones", include_in_schema=False)
async def organisations(request: Request) -> Response:
    path = _STATIC / "organizaciones.html"
    etag = _file_etag(path)
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="text/html", headers=headers)


@app.get("/guia", include_in_schema=False)
async def guide(request: Request) -> Response:
    path = _STATIC / "guia.html"
    etag = _file_etag(path)
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="text/html", headers=headers)


_directory_cache: dict[str, Any] = {"at": 0.0, "results": None}
_DIRECTORY_TTL = 60


async def _directory_results() -> list[dict[str, Any]]:
    """Directorio completo con oportunidades y votos, en caché 60 s: con ~5.000 entidades
    no tiene sentido recalcularlo (consulta agregada + fusión) en cada visita. Pasado ese
    minuto se sirve la copia anterior al instante y se recalcula en segundo plano."""
    now = time.monotonic()
    cached = _directory_cache["results"]
    if cached is not None:
        if now - _directory_cache["at"] >= _DIRECTORY_TTL and not _directory_cache.get("refreshing"):
            _directory_cache["refreshing"] = True
            asyncio.create_task(_refresh_directory())
        return cached
    return await _build_directory()


async def _refresh_directory() -> None:
    try:
        await _build_directory()
    except Exception:
        pass
    finally:
        _directory_cache["refreshing"] = False


async def _build_directory() -> list[dict[str, Any]]:
    now = time.monotonic()
    if not directory.load():
        raise HTTPException(status_code=503, detail="Directory unavailable")
    try:
        organisers = await repo.organiser_breakdown(limit=1000)
    except Exception:  # sin BD el directorio sigue sirviéndose, sin oportunidades enlazadas
        organisers = []
    kudos: dict[str, dict[str, int]] = {}
    for key, reasons in (await repo.org_kudos_summary()).items():
        # Votos dados a una entidad que luego se fusionó con su duplicado: suman a la vigente.
        target = kudos.setdefault(directory.canonical(key), {})
        for reason, n in reasons.items():
            target[reason] = target.get(reason, 0) + n
    comments: dict[str, int] = {}
    try:
        for key, n in (await repo.org_comment_counts()).items():
            comments[directory.canonical(key)] = comments.get(directory.canonical(key), 0) + n
    except Exception:
        pass
    results = []
    for row in directory.with_organisers(organisers):
        reasons = kudos.get(row["key"], {})
        row.pop("last_ka2", None)  # largo y no lo usa la página: aligera la respuesta
        row["topics"] = "; ".join(row["topics"].split(";")[:3]).strip() if row["topics"] else ""
        results.append({**row, **_kudo_totals(reasons), "comments": comments.get(row["key"], 0)})
    # Mismo orden por defecto que la página: más valoradas, más oportunidades, A-Z.
    results.sort(key=lambda r: (-(r["kudos"] - r["kudos_down"] / 2), -r["opportunities"], r["name"].lower()))
    _directory_cache.update(at=now, results=results)
    return results


@app.get("/api/sending-organisations")
async def sending_organisations(
    response: Response, limit: int | None = Query(None, ge=1, le=500),
) -> dict[str, Any]:
    """Directorio de contacto; no presupone que cada entidad acepte enviar a cualquiera.

    `limit` devuelve solo las primeras (la página las pinta al momento y pide el resto
    después). Incluye los votos anónimos de cada entidad (`kudos`, `kudos_down`)."""
    results = await _directory_results()
    response.headers["Cache-Control"] = "public, max-age=60"
    return {"count": len(results), "results": results[:limit] if limit else results}


def _kudo_totals(reasons: dict[str, int]) -> dict[str, Any]:
    up = {k: v for k, v in reasons.items() if k != "down"}
    return {"kudos": sum(up.values()), "kudos_down": reasons.get("down", 0), "kudos_reasons": up}


@app.get("/api/organisations/by-name")
async def organisation_by_name(response: Response, name: str = Query(..., min_length=2, max_length=200)) -> dict[str, Any]:
    """Para la ficha de una oportunidad: su organización en el directorio y sus votos."""
    key = directory.key_for_name(name)
    if not key:
        raise HTTPException(status_code=404)
    reasons = (await repo.org_kudos_summary()).get(key, {})
    response.headers["Cache-Control"] = "public, max-age=60"
    return {"key": key, "name": name, **_kudo_totals(reasons)}


# Votos sin login (👍 con motivo opcional, o 👎 solo emoticono). Antiabuso sin pedir nada:
#  - en el navegador, un voto por organización (localStorage);
#  - en el servidor, en memoria (no se guarda la IP): 1 por organización e IP cada 24 h y
#    un máximo diario por IP, holgado para wifis compartidas de asociaciones o campus.
_kudo_hits: dict[str, list[float]] = {}
_kudo_given: dict[tuple[str, str], float] = {}
_KUDO_PER_IP_DAY = 30
_KUDO_PER_IP_HOUR = 15


class KudoRequest(BaseModel):
    key: str = Field(min_length=2, max_length=90)
    reason: str = Field(default="general", max_length=20)
    undo: bool = False


@app.post("/api/organisations/kudos")
async def organisation_kudo(payload: KudoRequest, request: Request) -> dict[str, Any]:
    if not directory.exists(payload.key):
        try:
            directory.with_organisers(await repo.organiser_breakdown(limit=1000))
        except Exception:
            pass
        if not directory.exists(payload.key):
            raise HTTPException(status_code=404, detail="Unknown organisation")
    payload.key = directory.canonical(payload.key)
    if payload.reason not in repo.KUDO_REASONS:
        raise HTTPException(status_code=422, detail="Unknown reason")
    ip = _client_ip(request)
    now = time.monotonic()
    pair = (ip, payload.key)
    if payload.undo:
        # Solo se puede deshacer lo que esta misma conexión dio en las últimas 24 h.
        if now - _kudo_given.get(pair, -_CHAT_WINDOW_DAY) < _CHAT_WINDOW_DAY:
            await repo.change_org_kudo(payload.key, payload.reason, -1)
            _kudo_given.pop(pair, None)
            _directory_cache["at"] = 0.0
        return {"ok": True}
    if now - _kudo_given.get(pair, -_CHAT_WINDOW_DAY) < _CHAT_WINDOW_DAY:
        return {"ok": True, "duplicate": True}
    if _window_limited(_kudo_hits, ip, _KUDO_PER_IP_HOUR, _KUDO_PER_IP_DAY):
        raise HTTPException(status_code=429, detail="Too many thanks today")
    if len(_kudo_given) > 50_000:  # que el dict no crezca sin fin en un proceso longevo
        cutoff = now - _CHAT_WINDOW_DAY
        for old in [k for k, t in _kudo_given.items() if t < cutoff]:
            del _kudo_given[old]
    _kudo_given[pair] = now
    await repo.change_org_kudo(payload.key, payload.reason, 1)
    _directory_cache["at"] = 0.0
    return {"ok": True}


# ── Comentarios públicos sin login ───────────────────────────────────────────────────────
# Antiabuso sin pedir nada a la persona: en memoria (no se guarda la IP) como mucho
# 1 comentario por organización e IP al día, 3 por hora y 10 al día por IP; sin enlaces.
# Moderación: aviso por Telegram a los admins y autoocultado a las 3 denuncias.
_comment_hits: dict[str, list[float]] = {}
_comment_given: dict[tuple[str, str], float] = {}
_report_given: set[tuple[str, int]] = set()
_LINK_RE = re.compile(r"(https?://|www\.|\b[\w-]+\.(com|net|org|ru|xyz|info|top|io|eu|es)\b)", re.I)


class CommentRequest(BaseModel):
    key: str = Field(min_length=2, max_length=90)
    body: str = Field(min_length=3, max_length=600)
    name: str | None = Field(default=None, max_length=40)


async def _known_org(key: str) -> str:
    if not directory.exists(key):
        try:
            directory.with_organisers(await repo.organiser_breakdown(limit=1000))
        except Exception:
            pass
        if not directory.exists(key):
            raise HTTPException(status_code=404, detail="Unknown organisation")
    return directory.canonical(key)


def _comment_out(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "body": row["body"], "name": row.get("author_name"),
            "created": _clean(row.get("created"))}


@app.get("/api/organisations/comments")
async def organisation_comments(key: str = Query(..., min_length=2, max_length=90)) -> dict[str, Any]:
    key = await _known_org(key)
    aliases = [k for k, v in directory._cache["alias"].items() if v == key]
    rows = await repo.list_org_comments([key, *aliases])
    return {"results": [_comment_out(r) for r in rows]}


@app.post("/api/organisations/comments")
async def organisation_comment(payload: CommentRequest, request: Request) -> dict[str, Any]:
    key = await _known_org(payload.key)
    body = re.sub(r"\s+", " ", payload.body).strip()
    name = re.sub(r"\s+", " ", payload.name or "").strip() or None
    if len(body) < 3:
        raise HTTPException(status_code=422, detail="Comentario demasiado corto")
    if _LINK_RE.search(body) or (name and _LINK_RE.search(name)):
        raise HTTPException(status_code=422, detail="No se permiten enlaces")
    ip = _client_ip(request)
    now = time.monotonic()
    if now - _comment_given.get((ip, key), -_CHAT_WINDOW_DAY) < _CHAT_WINDOW_DAY:
        raise HTTPException(status_code=429, detail="Ya has comentado esta organización hoy")
    if _window_limited(_comment_hits, ip, 3, 10):
        raise HTTPException(status_code=429, detail="Demasiados comentarios por hoy")
    _comment_given[(ip, key)] = now
    row = await repo.add_org_comment(key, body, name)
    _directory_cache["at"] = 0.0
    org = next((r for r in directory.load() if r["key"] == key), None)
    from app import alerts
    asyncio.create_task(alerts.alert(
        f"💬 Comentario nuevo en {org['name'] if org else key}",
        f"#{row['id']} · {name or 'Anónimo'}: {body}\n\nOcultar: UPDATE organisation_comments SET hidden = true WHERE id = {row['id']};",
    ))
    return {"ok": True, "comment": _comment_out(row)}


class ReportRequest(BaseModel):
    id: int = Field(ge=1)


@app.post("/api/organisations/comments/report")
async def report_organisation_comment(payload: ReportRequest, request: Request) -> dict[str, Any]:
    pair = (_client_ip(request), payload.id)
    if pair not in _report_given:  # una denuncia por comentario y conexión
        _report_given.add(pair)
        await repo.report_org_comment(payload.id)
    return {"ok": True}


@app.get("/manifest.webmanifest", include_in_schema=False)
async def web_manifest() -> Response:
    return FileResponse(
        _STATIC / "manifest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/sw.js", include_in_schema=False)
async def service_worker() -> Response:
    return FileResponse(
        _STATIC / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/world", include_in_schema=False)
@app.get("/world/", include_in_schema=False)
async def world(request: Request) -> Response:
    """Edición inglesa aislada del catálogo y las rutas españolas."""
    if not cfg.world_public_enabled:
        raise HTTPException(status_code=404)
    path = _STATIC / "world.html"
    etag = _file_etag(path)
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="text/html", headers=headers)


@app.get("/world/api/opportunities")
async def world_opportunities(
    response: Response,
    residence: str | None = Query(None, min_length=2, max_length=2),
) -> dict[str, Any]:
    if not cfg.world_public_enabled:
        raise HTTPException(status_code=404)
    response.headers["Cache-Control"] = "public, max-age=60"
    rows = await world_repo.list_open(residence=residence)
    return {
        "count": len(rows),
        "generated": datetime.now().date().isoformat(),
        "results": [_serialize_world(row, residence) for row in rows],
    }


@app.get("/world/api/opportunities/{identifier}")
async def world_opportunity(identifier: str) -> dict[str, Any]:
    if not cfg.world_public_enabled:
        raise HTTPException(status_code=404)
    if not re.fullmatch(r"WORLD-\d{4}-\d{4}", identifier):
        raise HTTPException(status_code=404, detail="Opportunity not found")
    row = await world_repo.get_by_identifier(identifier)
    if not row:
        raise HTTPException(status_code=404, detail="Opportunity not found")
    return _serialize_world(row)


@app.get("/mapa", include_in_schema=False)
@app.get("/corradi-erasmus", include_in_schema=False)
async def mapa(request: Request) -> Response:
    """Mapa interactivo de las oportunidades abiertas.

    `no-cache` = el navegador guarda la copia pero SIEMPRE pregunta si cambió: así una
    versión recién desplegada se ve al instante (con un `max-age` fijo tardaría en llegar).

    El 304 hay que responderlo a mano: `FileResponse` manda el ETag pero NO mira la
    cabecera `If-None-Match`, así que sin esto cada visita se re-descargaba el fichero
    entero — justo lo que la caché pretendía evitar.
    """
    path = _STATIC / "mapa.html"
    etag = _file_etag(path)
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="text/html", headers=headers)


@app.get("/mapa/", include_in_schema=False)
async def mapa_trailing_slash(request: Request) -> RedirectResponse:
    """/mapa/ -> /mapa con Location relativa (detrás de Caddy, una absoluta saldría http://)."""
    query = request.url.query
    return RedirectResponse("/mapa" + (f"?{query}" if query else ""), status_code=301)


def _opportunity_is_open(row: dict[str, Any]) -> bool:
    deadline = row.get("application_deadline")
    return row.get("status") == "open" and (deadline is None or deadline >= date.today())


def _opportunity_description(row: dict[str, Any]) -> str:
    kind = _TIPOS_ES.get(row.get("type"), row.get("type") or "Erasmus+")
    place = row.get("location") or _PAISES_ES.get((row.get("country_code") or "").upper(), "")
    summary = " ".join((row.get("summary") or "").split())
    description = f"{kind} en {place}. {summary}" if place else f"{kind}. {summary}"
    return description[:180].strip()


def _project_page_html(template: str, row: dict[str, Any] | None, canonical: str, origin: str) -> str:
    """Metadatos SEO/OG de la ficha inyectados en el <head> de project.html (que no se toca:
    el JS sigue pintando la ficha desde /opportunities/{id}). Sustitución con anclas mínimas
    (<title>, <meta name="description">) y, si no aparecen, inserción antes de </head>."""
    e = html.escape
    if row is None:
        title = "Oportunidad no encontrada · Corradi"
        description = "Esta oportunidad Erasmus+ no existe o ya no está disponible."
        extra = '<meta name="robots" content="noindex,follow">'
    else:
        title = f"{row.get('title') or row['identifier']} · Corradi Erasmus+"
        description = _opportunity_description(row)
        image = row.get("image_url") or f"{origin}/og.png"
        if image.startswith("/"):
            image = origin + image
        robots = "index,follow,max-image-preview:large" if _opportunity_is_open(row) else "noindex,follow"
        extra = (
            f'<meta name="robots" content="{robots}">'
            f'<link rel="canonical" href="{e(canonical, quote=True)}">'
            f'<meta property="og:type" content="article">'
            f'<meta property="og:title" content="{e(title, quote=True)}">'
            f'<meta property="og:description" content="{e(description, quote=True)}">'
            f'<meta property="og:url" content="{e(canonical, quote=True)}">'
            f'<meta property="og:image" content="{e(image, quote=True)}">'
            f'<meta property="og:locale" content="es_ES"><meta name="twitter:card" content="summary_large_image">'
        )
    content, n = re.subn(r"<title>.*?</title>", lambda _m: f"<title>{e(title)}</title>", template, count=1, flags=re.S)
    if not n:
        extra = f"<title>{e(title)}</title>" + extra
    desc_tag = f'<meta name="description" content="{e(description, quote=True)}">'
    content, n = re.subn(r'<meta name="description" content="[^"]*">', lambda _m: desc_tag + "\n" + extra, content, count=1)
    if not n:
        content = content.replace("</head>", desc_tag + extra + "\n</head>", 1)
    return content


@app.get("/proyecto/{identifier}", include_in_schema=False)
async def project_page(identifier: str, request: Request) -> Response:
    """Ficha editorial de una oportunidad; los datos se cargan desde la API pública.

    404 si el identificador no existe (antes daba 200 con la página vacía, indexable como
    "soft 404"). Las cerradas/caducadas siguen dando 200, con `noindex`."""
    if not re.fullmatch(r"CORRADI-\d{4}-\d{4}", identifier):
        raise HTTPException(status_code=404)
    row = await repo.get_by_identifier(identifier)
    origin = _public_origin() or str(request.base_url).rstrip("/")
    template = (_STATIC / "project.html").read_text(encoding="utf-8")
    content = _project_page_html(template, row, f"{origin}/proyecto/{identifier}", origin)
    if row is None:
        return HTMLResponse(content, status_code=404, headers={"Cache-Control": "no-cache"})
    return _html_with_etag(request, _with_app_banner(content))


@app.get("/oportunidades/{country_slug}", include_in_schema=False)
@app.get("/oportunidades/{country_slug}/{type_slug}", include_in_schema=False)
async def opportunity_landing(
    country_slug: str, type_slug: str | None = None,
) -> HTMLResponse:
    """Landing indexable por destino y, opcionalmente, tipo de oportunidad."""
    try:
        content = landing.build(_STATIC, country_slug, type_slug)
    except KeyError:
        raise HTTPException(status_code=404)
    return HTMLResponse(content, headers={"Cache-Control": "public, max-age=300"})


@app.get("/og.png", include_in_schema=False)
async def og_image() -> FileResponse:
    """Imagen de previsualización al compartir el enlace. Cambia muy de vez en cuando,
    así que se cachea una semana: las redes sociales la piden a menudo."""
    return FileResponse(
        _STATIC / "og.png",
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=604800"},
    )


@app.get("/media/opportunities/{filename}", include_in_schema=False)
async def opportunity_media(filename: str) -> FileResponse:
    """Fotografías aportadas por coordinadores, normalizadas por el bot."""
    if not re.fullmatch(r"[a-f0-9]{32}\.jpg", filename):
        raise HTTPException(status_code=404)
    path = Path(cfg.media_dir) / "opportunities" / filename
    if not path.is_file():
        raise HTTPException(status_code=404)
    return FileResponse(
        path, media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


# Sufijos que el `encode` de Caddy añade a un ETag fuerte al comprimir ("abc" -> "abc-gzip").
# Caddy los quita del If-None-Match solo si la petición usa la MISMA codificación; si el
# cliente cambia de Accept-Encoding (o guarda el ETag del 304, que Caddy no toca) llegaría
# con o sin sufijo, así que aquí se aceptan ambas variantes.
_ENCODING_ETAG_SUFFIXES = ("-gzip", "-zstd", "-br")


def _bare_etag(tag: str) -> str:
    tag = tag.strip().removeprefix("W/")
    for suffix in _ENCODING_ETAG_SUFFIXES:
        if tag.endswith(suffix + '"'):
            return tag[: -len(suffix) - 1] + '"'
    return tag


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """If-None-Match con comparación débil (RFC 9110 §13.1.2): varias etiquetas, W/, "*" y
    los sufijos de codificación de Caddy."""
    if not if_none_match:
        return False
    return any(t.strip() == "*" or _bare_etag(t) == etag for t in if_none_match.split(","))


@app.get("/api/map")
async def map_data(request: Request) -> Response:
    """Datos del mapa: TODAS las oportunidades abiertas, tengan coordenadas o no.

    Antes se filtraban las que no tenían lat/lon y desaparecían sin dejar rastro. Ahora
    van todas: el mapa pinta las que se pueden situar y la lista las muestra todas, con
    las no situables marcadas — que no se sepa dónde cae no significa que no exista.
    """
    # 60s de caché: absorbe un pico de tráfico (si el canal manda 3.000 personas de golpe,
    # la BD recibe ~1 consulta por minuto en vez de 3.000) y una oportunidad nueva tarda
    # como mucho un minuto en aparecer, que para este caso de uso es instantáneo.
    rows = await repo.list_open()
    results = [_serialize_map(r) for r in rows]
    located = sum(1 for r in results if r["latitude"] is not None and r["longitude"] is not None)
    response = JSONResponse(jsonable_encoder({
        "count": len(results),
        "located": located,
        "unlocated": len(results) - located,
        "generated": datetime.now().date().isoformat(),
        "channel": cfg.telegram_channel_username or None,
        "results": results,
    }))
    # ETag fuerte = hash del JSON tal cual sale: cambia con cualquier campo serializado, sin
    # tener que mantener una firma aparte. Hashear ~1 MB cuesta milisegundos. La app manda
    # If-None-Match y, si nada cambió, recibe un 304 sin cuerpo en vez del megabyte entero.
    etag = '"' + hashlib.sha256(response.body).hexdigest()[:32] + '"'
    headers = {"Cache-Control": "public, max-age=60", "ETag": etag}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return response


@app.post("/api/visit")
async def visit() -> dict[str, int]:
    """Suma una visita y devuelve {visits, published} para el pie de estadísticas del mapa.
    Sin caché: cada carga cuenta. Es un contador agregado, no guarda nada de quién visita."""
    return await repo.bump_visit()


class ClickRequest(BaseModel):
    kind: str
    identifier: str | None = None


@app.post("/api/click")
async def click(payload: ClickRequest) -> dict[str, str]:
    """Beacon de clic en un enlace saliente de una tarjeta (Más info / Form / Infopack).
    Mantiene el contador global y, si llega un identificador válido, suma la interacción
    diaria anónima de esa oportunidad. No se guarda quién hizo clic."""
    await repo.bump_click(payload.kind, payload.identifier)
    return {"ok": "1"}


class InteractionRequest(BaseModel):
    identifier: str
    kind: str = "view"


@app.post("/api/interaction")
async def interaction(payload: InteractionRequest) -> dict[str, str]:
    await repo.bump_project_interaction(payload.identifier, payload.kind)
    return {"ok": "1"}


@app.get("/api/top")
async def top_projects(response: Response) -> dict[str, Any]:
    """Nueve oportunidades abiertas más vistas durante los últimos siete días."""
    response.headers["Cache-Control"] = "public, max-age=300"
    rows = await repo.list_top_projects(days=7, limit=9, kinds=("view",))
    results = []
    for rank, row in enumerate(rows, 1):
        item = _serialize(row)
        item["rank"] = rank
        item["interaction_score"] = row.get("interaction_score", 0)
        item["interactions"] = row.get("interactions", 0)
        results.append(item)
    return {"period_days": 7, "results": results}


# ── Chat del mapa (docs/chatbot_mapa.md) ─────────────────────────────────────────────────
# Rate-limit por IP, ventana deslizante EN MEMORIA: el proceso `api` corre como un único
# uvicorn sin `--workers` (docker/api.Dockerfile), así que un dict basta — no hace falta
# Redis. No se guarda la IP en ningún sitio persistente, solo en este dict que muere con
# el proceso (docs/chatbot_mapa.md §6, privacidad).
_chat_hits: dict[str, list[float]] = {}
_CHAT_WINDOW_DAY = 86400
_CHAT_WINDOW_HOUR = 3600


def _client_ip(request: Request) -> str:
    """La IP real del visitante: la API vive detrás de Caddy, así que `request.client.host`
    sería siempre la IP del contenedor de Caddy — hay que leer X-Forwarded-For."""
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _window_limited(store: dict[str, list[float]], ip: str, per_hour: int, per_day: int) -> bool:
    """Ventana deslizante por IP en memoria (hora + día). Compartida por el chat y el push."""
    now = time.monotonic()
    hits = [t for t in store.get(ip, ()) if now - t < _CHAT_WINDOW_DAY]
    hour_hits = [t for t in hits if now - t < _CHAT_WINDOW_HOUR]
    limited = len(hour_hits) >= per_hour or len(hits) >= per_day
    if not limited:
        hits.append(now)
    store[ip] = hits
    return limited


def _chat_rate_limited(ip: str) -> bool:
    return _window_limited(_chat_hits, ip, cfg.chat_rate_limit_per_hour, cfg.chat_rate_limit_per_day)


class ChatRequest(BaseModel):
    pregunta: str


class ApplicationAssistRequest(BaseModel):
    identifier: str = Field(max_length=32)
    task: str = Field(default="motivation", max_length=32)
    draft: str = Field(default="", max_length=5000)
    motivation: str = Field(default="", max_length=2000)
    experience: str = Field(default="", max_length=2000)
    strengths: str = Field(default="", max_length=1500)
    languages: str = Field(default="", max_length=500)


@app.get("/api/chat/status")
async def chat_status() -> dict[str, Any]:
    """El front lo consulta al ABRIR el diálogo del chat (no solo al fallar un envío), para
    decidir si muestra el formulario o el aviso de presupuesto agotado."""
    from app.llm import chat as chat_llm
    return await chat_llm.status()


@app.post("/api/chat")
async def chat(payload: ChatRequest, request: Request) -> dict[str, Any]:
    """Pregunta en lenguaje natural sobre las oportunidades abiertas. Contrato de respuesta
    en docs/chatbot_mapa.md §5: {respuesta, ids, aviso} SIEMPRE, incluso ante rate-limit,
    presupuesto agotado o fallo de Gemini — el front siempre tiene algo que mostrar."""
    from app.llm import chat as chat_llm

    if _chat_rate_limited(_client_ip(request)):
        return {
            "respuesta": "Has hecho demasiadas preguntas seguidas. Espera un poco o usa los filtros del mapa.",
            "ids": [], "aviso": "rate_limit",
        }
    pregunta = (payload.pregunta or "").strip()
    if not pregunta:
        raise HTTPException(status_code=400, detail="Falta 'pregunta'")
    return await chat_llm.ask(pregunta)


@app.post("/api/application-assistant")
async def application_assistant(
    payload: ApplicationAssistRequest, request: Request,
) -> dict[str, Any]:
    """Ayuda a redactar una candidatura sin inventar datos de la persona.

    El perfil vive en el navegador; solo se envían los campos que la persona decide usar
    en esta petición. El resultado es un borrador y se recuerda expresamente que debe
    revisarlo antes de enviarlo.
    """
    if not re.fullmatch(r"CORRADI-\d{4}-\d{4}", payload.identifier):
        raise HTTPException(status_code=404, detail="Oportunidad no encontrada")
    if payload.task not in {"motivation", "why_me", "experience", "review"}:
        raise HTTPException(status_code=400, detail="Tipo de ayuda no válido")
    if _chat_rate_limited(_client_ip(request)):
        raise HTTPException(status_code=429, detail="Demasiadas solicitudes seguidas")
    row = await repo.get_by_identifier(payload.identifier)
    if not row or row.get("status") != "open":
        raise HTTPException(status_code=404, detail="Oportunidad no encontrada")
    from app.llm import application as application_llm
    return await application_llm.assist(row, payload.model_dump())


# ── Panel de publicación (/publicar) ─────────────────────────────────────────────────────
# Mismo pipeline que el bot de Telegram (preview -> confirmar -> commit), solo que la
# "boca" es una página web en vez de un chat. La identidad es la MISMA (ID numérico de
# Telegram vía el widget de login), así que el límite diario, el antispam, los bloqueos y
# los permisos de editar/borrar funcionan sin tocar nada — ver app/api/auth.py.

# Ficha extraída a la espera de que la persona confirme "Publicar". En memoria y con
# caducidad: el proceso `api` es un único uvicorn sin `--workers`, igual que el rate-limit
# del chat de más arriba. Si la api se reinicia se pierden las pendientes y hay que volver
# a darle a Analizar — molesto pero inofensivo, y evita una tabla para algo efímero.
# NO se manda la ficha al cliente para que la devuelva: si no, alguien podría cambiar el
# `application_url` por un enlace suyo DESPUÉS de ver la vista previa.
_pending_previews: dict[str, tuple[float, int, dict[str, Any]]] = {}
_PENDING_TTL_S = 1800

# Campos de la ficha que se le enseñan a quien la está publicando. Misma disciplina de
# lista blanca que _PUBLIC_FIELDS: nunca `raw_message`, `embedding` ni `hash`.
_PREVIEW_FIELDS = (
    "title", "type", "topic", "organiser_name", "summary",
    "country_code", "location", "start_date", "end_date",
    "application_deadline", "deadline_estimated",
    "infopack_url", "application_url", "max_participants",
    "participant_min_age", "participant_max_age", "cost", "contact_information",
    "detailed_description", "programme_details", "learning_outcomes",
    "participant_profile", "accommodation_details", "covered_costs", "travel_details",
    "eligibility_countries", "infopack_enriched",
    "image_url", "image_credit", "image_source_url", "image_origin",
)


def _sweep_pending() -> None:
    now = time.monotonic()
    for token in [t for t, (exp, _, _) in _pending_previews.items() if exp < now]:
        _pending_previews.pop(token, None)


def _current_user(request: Request) -> dict[str, Any] | None:
    return auth.read_session(request.cookies.get(auth.SESSION_COOKIE))


def _require_user(request: Request) -> dict[str, Any]:
    user = _current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Necesitas iniciar sesión.")
    return user


@app.get("/publicar", include_in_schema=False)
async def publicar_page(request: Request) -> Response:
    path = _STATIC / "publicar.html"
    etag = _file_etag(path)
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="text/html", headers=headers)


@app.get("/api/auth/me")
async def auth_me(request: Request, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return {"user": _current_user(request), "bot": cfg.telegram_bot_username}


@app.post("/api/auth/telegram")
async def auth_telegram(payload: dict[str, Any], response: Response) -> dict[str, Any]:
    """Recibe tal cual el objeto que entrega el widget de Telegram y comprueba su firma."""
    user = auth.verify_telegram_login({k: str(v) for k, v in payload.items()})
    if not user:
        raise HTTPException(status_code=401, detail="No he podido verificar tu identidad de Telegram.")
    response.set_cookie(
        auth.SESSION_COOKIE, auth.make_session(user),
        max_age=auth.session_max_age(), httponly=True, samesite="lax",
        # Solo `secure` si el sitio va por HTTPS: en local (http://localhost) una cookie
        # marcada como segura el navegador la descarta sin decir nada.
        secure=(_public_origin() or "").startswith("https"),
    )
    return {"user": {"id": user["id"], "name": user["name"], "username": user["username"]}}


@app.post("/api/auth/logout")
async def auth_logout(response: Response) -> dict[str, str]:
    response.delete_cookie(auth.SESSION_COOKIE)
    return {"ok": "1"}


class SubmitPreview(BaseModel):
    text: str
    corrections: list[str] | None = None


@app.post("/api/submit/preview")
async def submit_preview(payload: SubmitPreview, request: Request) -> dict[str, Any]:
    user = _require_user(request)
    text = (payload.text or "").strip()
    if len(text) < 40:
        raise HTTPException(status_code=400, detail="Pega el texto completo de la oportunidad.")
    if await repo.is_blocked(user["id"]):
        raise HTTPException(status_code=403, detail="Tu cuenta está bloqueada para publicar.")

    result = await pipeline.preview(
        text, user["id"], corrections=payload.corrections or None,
        submitted_by_username=user.get("username"),
    )
    if result["status"] != "ready":
        return _clean(result)

    _sweep_pending()
    token = secrets.token_urlsafe(18)
    _pending_previews[token] = (time.monotonic() + _PENDING_TTL_S, user["id"], result["fields"])
    fields = {k: _clean(result["fields"].get(k)) for k in _PREVIEW_FIELDS}
    return {"status": "ready", "token": token, "fields": fields}


class SubmitCommit(BaseModel):
    token: str


@app.post("/api/submit/commit")
async def submit_commit(payload: SubmitCommit, request: Request) -> dict[str, Any]:
    user = _require_user(request)
    _sweep_pending()
    pending = _pending_previews.get(payload.token)
    # El ID de quien confirma tiene que ser el mismo que el de quien pidió la vista previa:
    # un token robado no sirve para publicar desde otra cuenta.
    if not pending or pending[1] != user["id"]:
        raise HTTPException(status_code=404, detail="Esa ficha ya no está disponible. Analízala otra vez.")
    _pending_previews.pop(payload.token, None)

    username = user.get("username")
    result = await pipeline.commit(
        pending[2], source="web",
        submitted_by=f"{user['name']} (@{username})", submitted_by_id=user["id"],
    )
    if result["status"] == "error":
        raise HTTPException(status_code=500, detail=result.get("error") or "No se pudo guardar.")
    opp = result.get("opp") or {}
    return {
        "status": result["status"], "published": bool(result.get("published")),
        "identifier": opp.get("identifier"), "title": opp.get("title"),
    }


@app.get("/api/mine")
async def api_mine(request: Request, response: Response) -> dict[str, Any]:
    user = _require_user(request)
    response.headers["Cache-Control"] = "no-store"
    rows = await repo.list_all_by_user(user["id"], limit=60)
    out = []
    for row in rows:
        item = {k: _clean(row.get(k)) for k in _PREVIEW_FIELDS}
        item["identifier"] = row.get("identifier")
        item["status"] = row.get("status")
        item["created"] = _clean(row.get("created"))
        out.append(item)
    return {"items": out}


class MineEdit(BaseModel):
    identifier: str
    instruction: str


@app.post("/api/mine/edit")
async def api_mine_edit(payload: MineEdit, request: Request) -> dict[str, Any]:
    user = _require_user(request)
    instruction = (payload.instruction or "").strip()
    if not instruction:
        raise HTTPException(status_code=400, detail="Dime qué quieres cambiar.")
    result = await pipeline.edit_published(payload.identifier, instruction, user["id"])
    if result["status"] in ("not_found", "forbidden"):
        raise HTTPException(status_code=404, detail="No puedo editar esa oportunidad.")
    if result["status"] == "error":
        raise HTTPException(status_code=500, detail=result.get("error") or "No pude aplicar el cambio.")
    return {"status": "edited"}


class MineDelete(BaseModel):
    identifier: str


@app.post("/api/mine/delete")
async def api_mine_delete(payload: MineDelete, request: Request) -> dict[str, Any]:
    user = _require_user(request)
    result = await pipeline.delete_published(payload.identifier, user["id"])
    if result["status"] in ("not_found", "forbidden"):
        raise HTTPException(status_code=404, detail="No puedo eliminar esa oportunidad.")
    if result["status"] == "error":
        raise HTTPException(status_code=500, detail=result.get("error") or "No pude eliminarla.")
    return {"status": result["status"]}


@app.get("/quienes-somos", include_in_schema=False)
async def quienes_somos_page(request: Request) -> Response:
    """Presentación de Corradi, Proactive Future y el proyecto CORRADI-BOT."""
    path = _STATIC / "quienes-somos.html"
    etag = _file_etag(path)
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="text/html", headers=headers)


@app.get("/estadisticas", include_in_schema=False)
async def estadisticas_page(request: Request) -> Response:
    """Estadísticas del catálogo: audiencia, catálogo abierto, interés, destinos y organizaciones."""
    path = _STATIC / "estadisticas.html"
    etag = _file_etag(path)
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="text/html", headers=headers)


# Caché en proceso de /api/stats (un único uvicorn, ver _chat_hits): son ~12 consultas
# agregadas por petición y los datos no cambian de un minuto a otro.
_STATS_TTL_S = 300
_stats_cache: tuple[float, dict[str, Any]] | None = None


@app.get("/api/stats")
async def api_stats(response: Response) -> dict[str, Any]:
    """Datos agregados para /estadisticas: nada de esto identifica a una persona, son
    recuentos agregados por país/mes/organizador. 5 min de caché: no es información que
    cambie de un minuto a otro como el mapa."""
    global _stats_cache
    response.headers["Cache-Control"] = "public, max-age=300"
    now = time.monotonic()
    if _stats_cache and now - _stats_cache[0] < _STATS_TTL_S:
        return _stats_cache[1]
    data = await _build_stats()
    _stats_cache = (now, data)
    return data


async def _build_stats() -> dict[str, Any]:
    total = await repo.count_total_published()
    open_n = await repo.count_open()
    countries = await repo.country_breakdown_all(limit=40)
    months = await repo.monthly_counts()
    organisers = await repo.organiser_breakdown(limit=200)
    visits = await repo.daily_visits_since(days=400)
    total_visits = await repo.get_total_visits()
    clicks = await repo.get_click_counts()
    points = await repo.heatmap_points()
    contributors = await repo.contributors_breakdown()
    interest = await repo.interest_breakdown(days=30)
    return {
        "total_published": total,
        "total_open": open_n,
        "total_visits": total_visits,
        "total_clicks": sum(clicks.values()),
        "clicks_by_kind": clicks,
        "top_countries": [
            {
                "country_code": c["country_code"],
                "country_name": _PAISES_ES.get(c["country_code"], c["country_code"]),
                "n": c["n"],
                "centroid": geo.country_centroid(c["country_code"]),
            }
            for c in countries
        ],
        "monthly": [{"month": m["month"], "n": m["n"]} for m in months],
        "organisers": [
            {"name": o["organiser_name"], "total": o["total"], "open": o["open_n"], "projects": o["projects"]}
            for o in organisers
        ],
        "daily_visits": [{"day": v["day"], "n": v["n"]} for v in visits],
        "heatmap_points": [[float(p["latitude"]), float(p["longitude"])] for p in points],
        "contributors": [
            {**_parse_contributor(c["submitted_by"]), "total": c["total"]} for c in contributors
        ],
        "interest": {
            "period_days": interest["period_days"],
            "by_type": [
                {"type": t["type"], "type_name": _TIPOS_ES.get(t["type"], t["type"]),
                 "clicks": t["clicks"] or 0, "views": t["views"] or 0}
                for t in interest["by_type"]
            ],
            "by_country": [
                {"country_code": c["country_code"],
                 "country_name": _PAISES_ES.get(c["country_code"], c["country_code"]),
                 "clicks": c["clicks"] or 0, "views": c["views"] or 0}
                for c in interest["by_country"]
            ],
            "top_projects": [
                {"identifier": p["identifier"], "title": p["title"], "type": p["type"],
                 "type_name": _TIPOS_ES.get(p["type"], p["type"]),
                 "country_code": p["country_code"],
                 "country_name": _PAISES_ES.get(p["country_code"], p["country_code"]),
                 "short_id": str(p["identifier"]).removeprefix("CORRADI-"),
                 "open": p["status"] == "open"
                 and (p["application_deadline"] is None or p["application_deadline"] >= date.today()),
                 "clicks": p["clicks"] or 0, "views": p["views"] or 0}
                for p in interest["top_projects"]
            ],
        },
    }


@app.get("/opportunities")
async def list_opportunities(
    q: str | None = None,
    type: str | None = None,
    country: str | None = None,
    topic: str | None = None,
    only_open: bool = True,
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    rows = await repo.search(q=q, type_=type, country=country, topic=topic, only_open=only_open, limit=limit)
    return {"count": len(rows), "results": [_serialize(r) for r in rows]}


@app.get("/opportunities/{identifier}")
async def get_opportunity(identifier: str) -> dict[str, Any]:
    row = await repo.get_by_identifier(identifier)
    if not row:
        raise HTTPException(status_code=404, detail="Oportunidad no encontrada")
    return _serialize(row)


@app.get("/ig/{identifier}/post.png", include_in_schema=False)
async def instagram_post_image(identifier: str) -> Response:
    """Imagen del post de feed (1080x1350), la que la Graph API de Instagram descarga al
    publicar — necesita una URL pública, y esta es nuestra propia API en vez de un repo
    aparte (a diferencia de cómo lo resolvía tur-app, que no tenía servidor propio).
    Fecha ABSOLUTA en el sello ("3 de octubre"): un post de feed se ve semanas después de
    publicarse, y "quedan 2 días" deja de ser cierto — a diferencia de la story."""
    row = await repo.get_by_identifier(identifier)
    if not row:
        raise HTTPException(status_code=404, detail="Oportunidad no encontrada")
    png = instagram_card.render_feed(row, instagram.deadline_date_label(row))
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/ig/{identifier}/story.png", include_in_schema=False)
async def instagram_story_image(identifier: str) -> Response:
    """Imagen de la story (1080x1920). Igual que /post.png pero formato retrato completo."""
    row = await repo.get_by_identifier(identifier)
    if not row:
        raise HTTPException(status_code=404, detail="Oportunidad no encontrada")
    png = instagram_card.render_story(row, instagram.days_left_label(row))
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


_share_cache = share_cache.ShareImageCache(
    cfg.share_cache_dir, cfg.share_cache_max_files, cfg.share_cache_max_mb, cfg.share_cache_ttl_hours,
)


@app.get("/share/{identifier}/story.png", include_in_schema=False)
async def share_story_image(identifier: str, request: Request) -> Response:
    """Tarjeta vertical para compartir una oportunidad desde la web, el mapa o la app.

    Cacheada en disco (app/api/share_cache.py) y con ETag = clave de caché: renderizarla
    son segundos. Se sirve como JPEG por defecto (SHARE_IMAGE_FORMAT) aunque la ruta acabe
    en .png — es casi toda foto; el Content-Type siempre es el de los bytes servidos."""
    row = await repo.get_by_identifier(identifier)
    if not row:
        raise HTTPException(status_code=404, detail="Oportunidad no encontrada")
    fmt = "png" if cfg.share_image_format == "png" else "jpeg"
    label = instagram.days_left_label(row)
    key = share_cache.cache_key(row, label, fmt, cfg.share_jpeg_quality)
    etag = share_cache.etag_for(key)
    ext = "png" if fmt == "png" else "jpg"
    headers = {
        "Cache-Control": "public, max-age=3600",
        "ETag": etag,
        "Content-Disposition": f'inline; filename="corradi-{identifier}.{ext}"',
    }
    if share_cache.etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)

    async def render() -> bytes:
        # En un hilo: _compose descarga la foto con httpx síncrono y Pillow tarda segundos;
        # en el bucle de eventos bloquearía todas las demás peticiones mientras tanto.
        return await asyncio.to_thread(
            instagram_card.render_share, row, label,
            image_format=fmt.upper(), jpeg_quality=cfg.share_jpeg_quality,
        )

    data = await _share_cache.get_or_render(key, fmt, render)
    return Response(content=data, media_type=f"image/{fmt}", headers=headers)


@app.get("/ig/{identifier}/reel.mp4", include_in_schema=False)
async def instagram_reel_video(identifier: str) -> FileResponse:
    """El .mp4 del Reel, GENERADO DE ANTEMANO por `bot` (pesado: fotogramas + ffmpeg, ver
    `app/publisher/reel_video.py`) y dejado en el volumen compartido `media_data` — esta
    ruta solo lo sirve tal cual. Nada de generar vídeo al vuelo aquí: sería demasiado lento
    para una petición pública y encima Instagram podría cortar la descarga por timeout."""
    if not identifier.startswith("CORRADI-") or "/" in identifier or ".." in identifier:
        raise HTTPException(status_code=404, detail="No encontrado")
    path = Path(cfg.media_dir) / "reels" / f"{identifier}.mp4"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Reel no disponible")
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "public, max-age=3600"})


_SHORT_ID_RE = re.compile(r"^\d{4}-\d{4}$")

# Nombres de tipo/país en español para el <title>/meta description de la mini-ficha SEO
# (mismo diccionario que usan telegram_publisher.py/whatsapp_cloud.py para el resumen —
# copiado en vez de importado porque main.py es la superficie pública y no debe depender
# de app/publisher/*, que trae sus propias dependencias pesadas de Telegram/WhatsApp).
_TIPOS_ES = {
    "YOUTH_EXCHANGE": "Youth Exchange",
    "TRAINING_COURSE": "Training Course",
    "VOLUNTEERING": "ESC",
}
_PAISES_ES = {
    "ES": "España", "PT": "Portugal", "FR": "Francia", "IT": "Italia", "DE": "Alemania",
    "AT": "Austria", "BE": "Bélgica", "NL": "Países Bajos", "LU": "Luxemburgo", "IE": "Irlanda",
    "PL": "Polonia", "CZ": "Chequia", "SK": "Eslovaquia", "HU": "Hungría", "RO": "Rumanía",
    "BG": "Bulgaria", "GR": "Grecia", "HR": "Croacia", "SI": "Eslovenia", "EE": "Estonia",
    "LV": "Letonia", "LT": "Lituania", "FI": "Finlandia", "SE": "Suecia", "DK": "Dinamarca",
    "NO": "Noruega", "IS": "Islandia", "MT": "Malta", "CY": "Chipre", "TR": "Turquía",
    "RS": "Serbia", "MK": "Macedonia del Norte", "ME": "Montenegro", "BA": "Bosnia y Herzegovina",
    "AL": "Albania", "XK": "Kosovo", "GE": "Georgia", "AM": "Armenia", "UA": "Ucrania",
    "MD": "Moldavia",
}


def _public_origin() -> str | None:
    """Esquema+host del mapa público, reconstruidos de `cfg.map_public_url` (que incluye un
    path propio, p.ej. `.../corradi-erasmus`) — mismo truco que `_short_map_link()` en
    telegram_publisher.py, para no depender de una variable de entorno nueva."""
    if not cfg.map_public_url:
        return None
    root = urlsplit(cfg.map_public_url)
    if not root.scheme or not root.netloc:
        return None
    return f"{root.scheme}://{root.netloc}"


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt() -> PlainTextResponse:
    origin = _public_origin()
    sitemap_line = f"Sitemap: {origin}/sitemap.xml\n" if origin else ""
    return PlainTextResponse(
        "User-agent: *\nAllow: /\nDisallow: /api/\n" + sitemap_line,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml() -> Response:
    """Un <url> por oportunidad abierta (su ficha canónica /proyecto/{id}) + las páginas
    fijas. Solo abiertas:
    una cerrada ya no tiene nada que ofrecer a quien llegue buscando plaza, y desaparece sola
    del sitemap el día que se cierra — no hace falta borrarla a mano de ningún sitio."""
    origin = _public_origin()
    if not origin:
        raise HTTPException(status_code=404)
    rows = await repo.list_open()
    urls = [
        f"  <url><loc>{origin}/</loc><changefreq>hourly</changefreq><priority>1.0</priority></url>",
        f"  <url><loc>{origin}/mapa</loc><changefreq>hourly</changefreq><priority>0.9</priority></url>",
        f"  <url><loc>{origin}/organizaciones</loc><changefreq>weekly</changefreq><priority>0.8</priority></url>",
        f"  <url><loc>{origin}/guia</loc><changefreq>monthly</changefreq><priority>0.8</priority></url>",
        f"  <url><loc>{origin}/quienes-somos</loc><changefreq>monthly</changefreq><priority>0.5</priority></url>",
        f"  <url><loc>{origin}/estadisticas</loc><changefreq>daily</changefreq><priority>0.5</priority></url>",
        f"  <url><loc>{origin}/privacidad-app</loc><changefreq>yearly</changefreq><priority>0.2</priority></url>",
    ]
    seen_ids: set[str] = set()
    for r in rows:
        identifier = str(r["identifier"])
        if identifier in seen_ids or not _opportunity_is_open(r):
            continue
        if not re.fullmatch(r"CORRADI-\d{4}-\d{4}", identifier):
            continue
        seen_ids.add(identifier)
        urls.append(f"  <url><loc>{origin}/proyecto/{identifier}</loc><changefreq>daily</changefreq></url>")
    by_code = {value[0]: slug for slug, value in landing.COUNTRIES.items()}
    type_slug = {value[0]: slug for slug, value in landing.TYPES.items()}
    seen_landings: set[str] = set()
    for row in rows:
        country = by_code.get((row.get("country_code") or "").upper())
        if not country:
            continue
        paths = [f"/oportunidades/{country}"]
        kind = type_slug.get(row.get("type"))
        if kind:
            paths.append(f"/oportunidades/{country}/{kind}")
        for path in paths:
            if path in seen_landings:
                continue
            seen_landings.add(path)
            urls.append(f"  <url><loc>{origin}{path}</loc><changefreq>daily</changefreq></url>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(urls) + "\n</urlset>\n"
    )
    return Response(content=xml, media_type="application/xml", headers={"Cache-Control": "public, max-age=3600"})


# ── App móvil (Expo, iOS + Android) ─────────────────────────────────────────────────────
# La app no tiene cuentas: lo único que guarda el servidor es el token push anónimo de
# Expo + plataforma + tipos elegidos + marcas de tiempo (0024_push_devices.sql), para el
# resumen diario de app/scheduler/push_digest.py.

APP_PACKAGE = "eu.proactivefuture.corradi"
_PUSH_TYPES = ("YOUTH_EXCHANGE", "TRAINING_COURSE", "VOLUNTEERING")
# Formato de token de Expo (`ExponentPushToken[...]`, y la variante `ExpoPushToken[...]`):
# lo de dentro de los corchetes es alfanumérico; se admite también - y _ y una longitud
# acotada para no guardar basura de tamaño arbitrario.
_EXPO_TOKEN_RE = re.compile(r"^Expo(?:nent)?PushToken\[[A-Za-z0-9_-]{8,200}\]$")
# Anti-abuso, misma ventana por IP en memoria que el chat. La app solo vuelve a registrarse
# cuando cambia el token o las preferencias, pero muchos usuarios reales comparten IP (NAT
# de operadora, wifi de campus o de una asociación), así que el límite es holgado: frena a
# quien rellene la tabla con tokens falsos sin cortar a un grupo detrás de la misma IP.
_push_hits: dict[str, list[float]] = {}
_PUSH_RATE_LIMIT_PER_HOUR = 120
_PUSH_RATE_LIMIT_PER_DAY = 600


def _check_expo_token(value: str) -> str:
    if not _EXPO_TOKEN_RE.fullmatch(value):
        raise ValueError("token push de Expo no válido")
    return value


class PushRegister(BaseModel):
    token: str = Field(max_length=230)
    platform: Literal["ios", "android"]
    types: list[Literal["YOUTH_EXCHANGE", "TRAINING_COURSE", "VOLUNTEERING"]] = Field(
        default_factory=list, max_length=3,
    )
    daily_digest: bool = True

    @field_validator("token")
    @classmethod
    def _valid_token(cls, value: str) -> str:
        return _check_expo_token(value)

    @field_validator("types")
    @classmethod
    def _dedupe(cls, value: list[str]) -> list[str]:
        # Orden fijo y sin repetidos: lo que se guarda no depende de cómo lo mande la app.
        return [t for t in _PUSH_TYPES if t in value]


class PushUnregister(BaseModel):
    token: str = Field(max_length=230)

    @field_validator("token")
    @classmethod
    def _valid_token(cls, value: str) -> str:
        return _check_expo_token(value)


def _push_guard(request: Request) -> None:
    if _window_limited(_push_hits, _client_ip(request), _PUSH_RATE_LIMIT_PER_HOUR, _PUSH_RATE_LIMIT_PER_DAY):
        raise HTTPException(status_code=429, detail="Demasiadas solicitudes seguidas")


@app.post("/api/push/register")
async def push_register(payload: PushRegister, request: Request) -> dict[str, str]:
    """Alta o actualización del token push de la app (idempotente: la app lo llama cuando
    cambia el token o sus preferencias). `types` vacío = todos los tipos."""
    _push_guard(request)
    await repo.upsert_push_device(payload.token, payload.platform, payload.types, payload.daily_digest)
    return {"ok": "1"}


@app.post("/api/push/unregister")
async def push_unregister(payload: PushUnregister, request: Request) -> dict[str, str]:
    """Baja: borra el token (la app lo llama al desactivar las notificaciones). Responde
    igual exista o no, para no revelar qué tokens están dados de alta."""
    _push_guard(request)
    await repo.delete_push_devices([payload.token])
    return {"ok": "1"}


_SHA256_FINGERPRINT_RE = re.compile(r"^(?:[0-9A-F]{2}:){31}[0-9A-F]{2}$")
_WELL_KNOWN_HEADERS = {"Cache-Control": "public, max-age=3600"}


@app.get("/.well-known/apple-app-site-association", include_in_schema=False)
async def apple_app_site_association() -> Response:
    """Enlaces universales de iOS: /proyecto/* y el enlace corto /AAAA-NNNN abren la app si
    está instalada. Sin extensión, JSON y sin redirecciones (requisito de Apple). Sin
    APPLE_TEAM_ID, 404."""
    team = cfg.apple_team_id
    if not re.fullmatch(r"[A-Z0-9]{10}", team):
        raise HTTPException(status_code=404)
    body = {"applinks": {"details": [{
        "appIDs": [f"{team}.{APP_PACKAGE}"],
        "components": [
            {"/": "/proyecto/*", "comment": "Ficha de una oportunidad"},
            # Enlace corto de Telegram/WhatsApp (/AAAA-NNNN, ver _SHORT_ID_RE y @enlace_corto
            # del Caddyfile). AASA no admite clases de caracteres: `?` es «un carácter
            # cualquiera», así que la app debe comprobar que son dígitos (y si no, abrir web).
            {"/": "/????-????", "comment": "Enlace corto a una oportunidad"},
        ],
    }]}}
    return Response(json.dumps(body), media_type="application/json", headers=_WELL_KNOWN_HEADERS)


@app.get("/.well-known/assetlinks.json", include_in_schema=False)
async def android_asset_links() -> Response:
    """Digital Asset Links de Android (App Links). Huellas de ANDROID_CERT_SHA256; las mal
    formadas se ignoran. Sin ninguna válida, 404."""
    prints = [p for p in cfg.android_cert_sha256 if _SHA256_FINGERPRINT_RE.fullmatch(p)]
    if not prints:
        raise HTTPException(status_code=404)
    body = [{
        "relation": ["delegate_permission/common.handle_all_urls"],
        "target": {"namespace": "android_app", "package_name": APP_PACKAGE, "sha256_cert_fingerprints": prints},
    }]
    return Response(json.dumps(body), media_type="application/json", headers=_WELL_KNOWN_HEADERS)


@app.get("/privacidad-app", include_in_schema=False)
async def privacidad_app_page(request: Request) -> Response:
    """Política de privacidad de la app móvil (enlace para App Store y Google Play)."""
    path = _STATIC / "privacidad-app.html"
    etag = _file_etag(path)
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="text/html", headers=headers)


def _short_link_page(row: dict[str, Any], origin: str) -> str:
    """Preview específica para redes; la navegación humana abre la ficha del mapa."""
    identifier = row["identifier"]
    short_id = identifier.removeprefix("CORRADI-")
    target = f"/mapa?o={identifier}"
    canonical = f"{origin}/{short_id}"
    title = row.get("title") or identifier
    description = _opportunity_description(row)
    image = row.get("image_url") or f"{origin}/og.png"
    if image.startswith("/"):
        image = origin + image
    robots = "index,follow,max-image-preview:large" if _opportunity_is_open(row) else "noindex,follow"
    event = {
        "@context": "https://schema.org", "@type": "EducationEvent",
        "name": title, "description": description, "url": canonical,
        "image": [image], "inLanguage": "es",
    }
    if row.get("start_date"):
        event["startDate"] = row["start_date"].isoformat()
    if row.get("end_date"):
        event["endDate"] = row["end_date"].isoformat()
    event_json = json.dumps(event, ensure_ascii=False).replace("<", "\\u003c")
    e = html.escape
    return f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)} · Corradi Erasmus+</title>
<meta name="description" content="{e(description, quote=True)}">
<meta name="robots" content="{robots}"><link rel="canonical" href="{e(canonical, quote=True)}">
<meta property="og:type" content="article"><meta property="og:title" content="{e(title, quote=True)}">
<meta property="og:description" content="{e(description, quote=True)}">
<meta property="og:url" content="{e(canonical, quote=True)}"><meta property="og:image" content="{e(image, quote=True)}">
<meta property="og:locale" content="es_ES"><meta name="twitter:card" content="summary_large_image">
<script type="application/ld+json">{event_json}</script>
<script>location.replace({json.dumps(target)});</script>
</head><body><p>Abriendo la oportunidad en el mapa… <a href="{e(target, quote=True)}">Continuar</a></p></body></html>"""


# Enlace corto para compartir a mano (WhatsApp, etc.): "mapa.proactivefuture.eu/2026-0040"
# en vez de la URL con `?o=` — bastante más presentable en un mensaje de texto plano.
# Va al final del fichero y con un patrón MUY concreto (\d{4}-\d{4}) a propósito: FastAPI
# resuelve las rutas en orden de registro, así que cualquier ruta exacta ya definida arriba
# (/mapa, /health, /opportunities...) gana siempre; esta solo atrapa lo que sobra Y además
# encaja en el patrón, así que no puede colisionar con nada existente ni futuro razonable.
#
# El HTML conserva los metadatos de la oportunidad para las previsualizaciones de WhatsApp.
# En un navegador, JavaScript lleva al mapa sin dejar una página intermedia en el historial.
# Un 302 haría que los lectores de enlaces vieran los metadatos genéricos del mapa.
@app.get("/{short_id}", include_in_schema=False)
async def short_link(short_id: str) -> Response:
    if not _SHORT_ID_RE.fullmatch(short_id):
        raise HTTPException(status_code=404)
    row = await repo.get_by_identifier(f"CORRADI-{short_id}")
    if not row:
        raise HTTPException(status_code=404, detail="Oportunidad no encontrada")
    origin = _public_origin() or ""
    return HTMLResponse(
        _short_link_page(row, origin),
        headers={"Cache-Control": "public, max-age=600"},
    )
