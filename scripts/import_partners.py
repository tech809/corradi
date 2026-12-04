"""Genera docs/partners_directory.csv (lo que publica /organizaciones) desde la hoja
interna de partners «01. PARTNERS_INFO».

Uso:
    python scripts/import_partners.py ~/Downloads/01.\\ PARTNERS_INFO.xlsx

Acepta el .xlsx completo (lee las pestañas «Organizaciones» y «ESC») o un .csv exportado de
una pestaña. Solo escribe campos publicables: nombre, país, ciudad, OID, acciones y
experiencia KA2. Nunca exporta emails, notas, valoraciones internas, «Hemos trabajado» ni
nada del PIF: la hoja es interna y el repositorio es público.
"""
from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

OUT = Path(__file__).parents[1] / "docs" / "partners_directory.csv"
FIELDS = ["country", "name", "city", "oid", "actions", "ka2_coordinated", "ka2_partner",
          "topics", "last_ka2", "esc"]

# La hoja mezcla nombres de país en inglés y español: se publican siempre en español.
COUNTRY_ES = {
    "Albania": "Albania", "Armenia": "Armenia", "Austria": "Austria", "Azerbaijan": "Azerbaiyán",
    "Belarus": "Bielorrusia", "Belgium": "Bélgica", "Bosnia and Herzegovina": "Bosnia y Herzegovina",
    "Bulgaria": "Bulgaria", "Croatia": "Croacia", "Cyprus": "Chipre", "Czech Republic": "República Checa",
    "Czechia": "República Checa", "Denmark": "Dinamarca", "Estonia": "Estonia", "Finland": "Finlandia",
    "France": "Francia", "Georgia": "Georgia", "Germany": "Alemania", "Greece": "Grecia",
    "Hungary": "Hungría", "Iceland": "Islandia", "Ireland": "Irlanda", "Italy": "Italia",
    "Kosovo": "Kosovo", "Latvia": "Letonia", "Liechtenstein": "Liechtenstein", "Lithuania": "Lituania",
    "Luxembourg": "Luxemburgo", "Malta": "Malta", "Moldova": "Moldavia", "Montenegro": "Montenegro",
    "Netherlands": "Países Bajos", "The Netherlands": "Países Bajos", "North Macedonia": "Macedonia del Norte",
    "Norway": "Noruega", "Poland": "Polonia", "Portugal": "Portugal", "Romania": "Rumanía",
    "Serbia": "Serbia", "Slovakia": "Eslovaquia", "Slovenia": "Eslovenia", "Spain": "España",
    "Sweden": "Suecia", "Switzerland": "Suiza", "Turkey": "Turquía", "Türkiye": "Turquía",
    "Ukraine": "Ucrania", "United Kingdom": "Reino Unido", "UK": "Reino Unido",
    "Egypt": "Egipto", "Jordan": "Jordania", "Lebanon": "Líbano", "Morocco": "Marruecos",
    "Tunisia": "Túnez", "Turkiye": "Turquía", "Ukrania": "Ucrania", "Bosnia": "Bosnia y Herzegovina",
    "Macedonia": "Macedonia del Norte", "Aruba": "Países Bajos", "Palestine": "Palestina", "Israel": "Israel", "Algeria": "Argelia",
}

_OID_RE = re.compile(r"^E\d{8}$", re.I)
_PUBLIC_ACTION_RE = re.compile(r"^BBDD Corradi\.\s*Acci[oó]n:\s*(.+)$", re.I)


def _rows_from_xlsx(path: Path) -> dict[str, list[list[str]]]:
    import openpyxl  # solo hace falta para este script

    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out = {}
    for sheet in ("Organizaciones", "ESC"):
        if sheet in book.sheetnames:
            out[sheet] = [["" if v is None else str(v) for v in row]
                          for row in book[sheet].iter_rows(values_only=True)]
    return out


def _rows_from_csv(path: Path) -> dict[str, list[list[str]]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    return {"ESC" if "esc" in path.stem.lower() else "Organizaciones": rows}


def _country(raw: str) -> tuple[str, str]:
    """«Turkey (Hatay)» -> («Turquía», «Hatay»); quita «¿?» de dudas. Devuelve (país, ciudad)."""
    raw = raw.strip().strip("¿?").strip()
    city = ""
    m = re.match(r"^(.*?)\s*\((.+?)\)\s*\??$", raw)
    if m:
        raw, city = m.group(1).strip(), m.group(2).strip()
    return COUNTRY_ES.get(raw, raw), city


def _int(value: str) -> str:
    try:
        return str(int(float(value or 0)))
    except ValueError:
        return "0"


def convert(sheets: dict[str, list[list[str]]]) -> list[dict[str, str]]:
    seen: dict[str, dict[str, str]] = {}
    for sheet, rows in sheets.items():
        if not rows:
            continue
        header = [h.strip() for h in rows[0]]

        def col(row: list[str], name: str) -> str:
            return row[header.index(name)].strip() if name in header and header.index(name) < len(row) else ""

        for row in rows[1:]:
            name = col(row, "Nombre")
            country, extra_city = _country(col(row, "País"))
            # Filas separadoras de la hoja («▼ NO HEMOS TRABAJADO»...) no son entidades.
            if (not name or not country or country.startswith("▼") or name.startswith("▼")
                    or name.lower().startswith("(entidad sin nombre")):
                continue
            oid = col(row, "OID").upper()
            oid = oid if _OID_RE.match(oid) else ""
            note = _PUBLIC_ACTION_RE.match(col(row, "Comentarios"))
            item = {
                "country": country,
                "name": re.sub(r"\s+", " ", name).strip('"“”«» '),
                "city": col(row, "Ciudad") or extra_city,
                "oid": oid,
                "actions": note.group(1).strip() if note else "",
                "ka2_coordinated": _int(col(row, "KA2 coordinados")),
                "ka2_partner": _int(col(row, "KA2 como socio")),
                "topics": col(row, "Topics coordinados"),
                "last_ka2": col(row, "Último KA2 coordinado"),
                "esc": "1" if sheet == "ESC" else "",
            }
            key = oid or (item["country"] + "|" + item["name"].lower())
            if key in seen:  # misma entidad en las dos pestañas: se completan huecos
                for field, value in item.items():
                    if value and (not seen[key][field] or seen[key][field] == "0"):
                        seen[key][field] = value
            else:
                seen[key] = item
    return sorted(seen.values(), key=lambda r: (r["country"], r["name"].lower()))


def main(argv: list[str]) -> None:
    if len(argv) < 2:
        sys.exit(__doc__)
    sheets: dict[str, list[list[str]]] = {}
    for arg in argv[1:]:
        path = Path(arg).expanduser()
        sheets.update(_rows_from_xlsx(path) if path.suffix.lower() == ".xlsx" else _rows_from_csv(path))
    rows = convert(sheets)
    with OUT.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    countries = len({r["country"] for r in rows})
    print(f"{len(rows)} organizaciones de {countries} países -> {OUT}")


if __name__ == "__main__":
    main(sys.argv)
