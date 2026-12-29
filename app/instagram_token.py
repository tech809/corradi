"""Token de Instagram en uso y su renovación automática.

Los tokens de larga duración caducan a los 60 días. Meta permite renovarlos con el propio
token (`refresh_access_token`) si tienen más de 24 h y no han caducado. El renovado se guarda
en Postgres, no en `.env` (el contenedor no puede escribirlo), y solo vale mientras el `.env`
siga siendo el mismo del que salió: poner a mano uno nuevo en INSTAGRAM_LONG_LIVED_TOKEN
siempre gana.

Se llama desde el barrido de cada 2 h (`publish_instagram`), sin cron propio.
"""
from __future__ import annotations

import hashlib
import logging
import time

from app import alerts
from app.config import cfg
from app.db import repository as repo

log = logging.getLogger("corradi.instagram_token")

REFRESH_EVERY_DAYS = 7
_CACHE_S = 600  # el bot vive semanas: relee la BD para coger lo que renovó el cron
_cache: tuple[float, str, str] | None = None  # (instante, huella del .env, token)


def env_fingerprint() -> str:
    return hashlib.sha256(cfg.instagram_token.encode()).hexdigest()


async def current_token() -> str:
    """El token renovado si lo hay; si no, el del .env. Nunca lanza."""
    global _cache
    fingerprint = env_fingerprint()
    if _cache and _cache[1] == fingerprint and time.monotonic() - _cache[0] < _CACHE_S:
        return _cache[2]
    try:
        token = await repo.get_instagram_token(fingerprint) or cfg.instagram_token
    except Exception as e:  # noqa: BLE001 — sin BD o sin la migración 0033
        log.warning("No pude leer el token renovado de Instagram: %s", type(e).__name__)
        return _cache[2] if _cache and _cache[1] == fingerprint else cfg.instagram_token
    _cache = (time.monotonic(), fingerprint, token)
    return token


async def refresh_if_due() -> bool:
    """Renueva el token si toca (cada REFRESH_EVERY_DAYS; si falla, un intento al día).
    Nunca lanza: un fallo aquí no debe parar el barrido, el token actual sigue valiendo."""
    global _cache
    from app.publisher import instagram

    fingerprint = env_fingerprint()
    try:
        if not await repo.claim_instagram_token_refresh(fingerprint, REFRESH_EVERY_DAYS):
            return False
        data = await instagram._get("refresh_access_token", {"grant_type": "ig_refresh_token"})
        token, expires_in = data["access_token"], int(data["expires_in"])
        await repo.save_instagram_token(fingerprint, token, expires_in)
    except Exception as e:  # noqa: BLE001
        # Sin traceback ni respuesta completa: no deben acabar credenciales en el log.
        log.warning("No pude renovar el token de Instagram: %s", type(e).__name__)
        recipients = [cfg.instagram_alert_telegram_id] if cfg.instagram_alert_telegram_id else None
        await alerts.alert(
            "No pude renovar el token de Instagram",
            "Lo reintento mañana. Si el token se acaba de crear es normal: Meta exige que tenga "
            "24 h. Si el aviso se repite varios días, genera uno nuevo antes de que caduque.",
            recipient_ids=recipients,
        )
        return False
    _cache = (time.monotonic(), fingerprint, token)
    log.info("Token de Instagram renovado; vale %s días más.", expires_in // 86400)
    return True
