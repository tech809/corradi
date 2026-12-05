"""Directorio público de organizaciones (/organizaciones).

Une dos ficheros de `docs/`:

- `asociaciones_erasmus_juventud_contactos.csv`: entidades españolas localizadas a mano en
  fuentes públicas (Injuve, Portal Europeo de la Juventud...).
- `partners_directory.csv`: partners de la red de Proactive Future, generado con
  `scripts/import_partners.py` a partir de la hoja interna. Ese script ya deja fuera las
  notas, valoraciones internas y emails secundarios: aquí solo llega lo publicable.

Cada organización recibe una `key` estable (el OID si lo tiene, si no un slug del nombre)
para que los agradecimientos sigan apuntando a la misma entidad aunque cambie el orden de
los CSV.
"""
from __future__ import annotations

import csv
import re
import unicodedata
from pathlib import Path
from typing import Any

_DOCS = Path(__file__).parents[2] / "docs"
SPAIN_CSV = _DOCS / "asociaciones_erasmus_juventud_contactos.csv"
PARTNERS_CSV = _DOCS / "partners_directory.csv"

_OID_RE = re.compile(r"^E\d{8}$", re.I)
_cache: dict[str, Any] = {"stamp": None, "rows": [], "by_key": {}, "by_slug": {}, "by_core": {}, "alias": {}}

# Formas jurídicas y palabras genéricas que no distinguen a una entidad de otra: «Asociación
# EuropeYou» y «EUROPEYOU», o «Vzw Elegast» y «Elegast vzw», son la misma.
_GENERIC = set("""asociacion asociacio associacio association associations associazione asociatia
asociace asoc assoc udruga udruzenje stowarzyszenie stowarzyszenia fundacja fundacion foundation
fondazione fundatia verein ev e v ngo ong nvo aps ets odv onlus vzw asbl ry mtu kft zs os gmbh srl
ltd inc sdruzhenie sdruzenie zdruzenie drustvo dernegi dernek stichting vereniging forening
foreningen yhdistys the of de la el del y and""".split())


def core(name: str) -> str:
    """Nombre sin formas jurídicas ni palabras genéricas, para detectar duplicados."""
    words = [w for w in slug(name).split("-") if w and w not in _GENERIC]
    joined = " ".join(words)
    return joined if len(joined) >= 4 else ""



def slug(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80]


def _key(name: str, oid: str | None) -> str:
    return oid.lower() if oid else "n-" + slug(name)


def _int(value: Any) -> int:
    try:
        return int(float(str(value).strip() or 0))
    except ValueError:
        return 0


def _clean_oid(value: str | None) -> str | None:
    value = (value or "").strip().upper()
    return value if _OID_RE.match(value) else None


def _read(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _spain_rows() -> list[dict[str, Any]]:
    out = []
    for row in _read(SPAIN_CSV):
        email = (row.get("email") or "").strip()
        contact = (row.get("fuente_email") or "").strip()
        name = (row.get("nombre") or "").strip()
        if not name:
            continue
        out.append({
            "name": name,
            "country": "España",
            "location": (row.get("ciudad_provincia") or "").strip(),
            "actions": (row.get("accion_erasmus") or "").strip(),
            "oid": None,
            "email": email if "@" in email else None,
            "source_url": (row.get("fuente_nombre") or "").strip() or None,
            "contact_url": contact if contact.startswith("http") else None,
            "ka2_coordinated": 0, "ka2_partner": 0, "topics": "", "last_ka2": "",
            "esc": False, "network": False,
        })
    return out


def _partner_rows() -> list[dict[str, Any]]:
    out = []
    for row in _read(PARTNERS_CSV):
        name = (row.get("name") or "").strip()
        if not name:
            continue
        email = (row.get("email") or "").strip()
        out.append({
            "name": name,
            "country": (row.get("country") or "").strip(),
            "location": (row.get("city") or "").strip(),
            "actions": (row.get("actions") or "").strip(),
            "oid": _clean_oid(row.get("oid")),
            "email": email if "@" in email else None,
            "source_url": None,
            "contact_url": None,
            "ka2_coordinated": _int(row.get("ka2_coordinated")),
            "ka2_partner": _int(row.get("ka2_partner")),
            "topics": (row.get("topics") or "").strip(),
            "last_ka2": (row.get("last_ka2") or "").strip(),
            "esc": (row.get("esc") or "").strip().lower() in ("1", "true", "yes"),
            "network": True,
        })
    return out


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> None:
    """Completa los huecos de `base` con lo que aporte `extra` (misma entidad)."""
    for field, value in extra.items():
        if field in ("ka2_coordinated", "ka2_partner"):
            base[field] = max(base[field], value)
        elif field in ("esc", "network"):
            base[field] = base[field] or value
        elif not base.get(field) and value:
            base[field] = value


def load() -> list[dict[str, Any]]:
    """Organizaciones deduplicadas (por OID y por nombre), recargadas si cambian los CSV."""
    stamp = tuple(p.stat().st_mtime if p.exists() else 0 for p in (SPAIN_CSV, PARTNERS_CSV))
    if _cache["stamp"] == stamp:
        return _cache["rows"]
    by_key: dict[str, dict[str, Any]] = {}
    by_name: dict[str, str] = {}
    # Primero los partners (traen OID), después las españolas: si ya existe se fusiona.
    for row in _partner_rows() + _spain_rows():
        name_key = slug(row["name"])
        key = (row["oid"] and row["oid"].lower()) or by_name.get(name_key) or _key(row["name"], None)
        if key in by_key:
            _merge(by_key[key], row)
            continue
        if row["oid"] and name_key in by_name:  # mismo nombre sin OID registrado antes
            _merge(by_key[by_name[name_key]], row)
            continue
        row["key"] = key
        by_key[key] = row
        by_name.setdefault(name_key, key)
    # Segunda pasada: mismo país y mismo nombre «de fondo» (sin forma jurídica) es la misma
    # entidad, salvo que tengan OID distintos. La clave descartada queda como alias para que
    # sus votos y comentarios sigan contando.
    alias: dict[str, str] = {}
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in by_key.values():
        c = core(row["name"])
        if c:
            groups.setdefault((row["country"], c), []).append(row)
    for group in groups.values():
        if len(group) < 2 or len({r["oid"] for r in group if r["oid"]}) > 1:
            continue
        group.sort(key=lambda r: (not r["oid"], len(r["name"])))
        keep = group[0]
        for other in group[1:]:
            _merge(keep, other)
            alias[other["key"]] = keep["key"]
            del by_key[other["key"]]
    rows = sorted(by_key.values(), key=lambda r: (r["country"] != "España", r["country"], r["name"].lower()))
    for index, row in enumerate(rows, start=1):
        row["id"] = index
    by_slug: dict[str, dict[str, Any]] = {}
    by_core: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_slug.setdefault(slug(row["name"]), row)
        if core(row["name"]):
            by_core.setdefault(core(row["name"]), []).append(row)
    _cache.update(stamp=stamp, rows=rows, by_key=by_key, by_slug=by_slug, by_core=by_core, alias=alias)
    return rows


def exists(key: str) -> bool:
    load()
    return key in _cache["by_key"] or key in _cache["alias"] or key in _organiser_keys


# Organizaciones que publican oportunidades en Corradi (`projects.organiser_name`). Si ya
# están en el directorio se enlazan; si no, se crean al vuelo como entidad nueva.
_organiser_keys: set[str] = set()


def _find(name: str) -> dict[str, Any] | None:
    load()
    # Índice por nombre: recorrer las ~5.000 entidades por cada organizador costaba ~10 s.
    if not slug(name):
        return None
    found = _cache["by_slug"].get(slug(name))
    if found is None and core(name):
        same = _cache["by_core"].get(core(name), [])
        found = same[0] if len(same) == 1 else None  # solo si no hay ambigüedad
    return found


def canonical(key: str) -> str:
    """Clave vigente de una organización (sigue el alias si se fusionó con otra)."""
    load()
    return _cache["alias"].get(key, key)


def key_for_name(name: str) -> str | None:
    """Clave de directorio de un `organiser_name` (exista ya o se cree al vuelo)."""
    if not slug(name):
        return None
    found = _find(name)
    return found["key"] if found else _key(name, None)


def with_organisers(organisers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copia del directorio con las oportunidades de cada organizador enlazadas."""
    rows = [dict(r, opportunities=0, open_opportunities=0, projects=[]) for r in load()]
    index = {r["key"]: r for r in rows}
    for org in organisers:
        name = (org.get("organiser_name") or "").strip()
        key = key_for_name(name)
        if not key:
            continue
        row = index.get(key)
        if row is None:
            row = {
                "key": key, "id": len(rows) + 1, "name": name, "country": "", "location": "",
                "actions": "Publica oportunidades en Corradi", "oid": None, "email": None,
                "source_url": None, "contact_url": None, "ka2_coordinated": 0, "ka2_partner": 0,
                "topics": "", "last_ka2": "", "esc": False, "network": False,
                "opportunities": 0, "open_opportunities": 0, "projects": [],
            }
            rows.append(row)
            index[key] = row
        _organiser_keys.add(key)
        row["opportunities"] += int(org.get("total") or 0)
        row["open_opportunities"] += int(org.get("open_n") or 0)
        for p in (org.get("projects") or [])[:30]:
            row["projects"].append({"identifier": p.get("identifier"), "title": p.get("title"),
                                    "open": p.get("status") == "open"})
    return rows
