"""Directorio /organizaciones: importación de partners, fusión y agradecimientos."""
import csv

import pytest
from fastapi.testclient import TestClient

from app.api import directory, main
from app.db import repository as repo
from scripts import import_partners


HEADER = ["País", "Nombre", "OID", "Email de contacto", "Otros emails (del PIF)", "Ciudad",
          "Hemos trabajado", "Nota (1-10)", "Comentarios", "PIF en carpeta", "Tenemos PIF", "KA2",
          "KA2 coordinados", "KA2 como socio", "Topics coordinados", "Último KA2 coordinado"]


def _sheet():
    return {
        "Organizaciones": [
            HEADER,
            ["Armenia", "Armenian Youth League", "E10078439", "ayl@example.org", "x@example.org", "",
             "TRUE", "8", "Buena comunicación", "a.docx", "TRUE", "TRUE", "2", "5", "Inclusion", "Proj"],
            ["España", "Asociación Prueba", "", "hola@prueba.es", "", "León", "FALSE", "", 
             "BBDD Corradi. Acción: Erasmus+ Juventud KA1/KA2 2025 (Injuve, Ronda 1)"],
            ["Latvia", "R1 Youth", "E10407924", "", "", "Carnikava", "TRUE", "10", "Maite conoce"],
        ],
        "ESC": [HEADER[:11], ["Latvia", "R1 Youth", "E10407924", "", "", "Carnikava", "FALSE", "", "x"]],
    }


def test_import_only_keeps_public_fields():
    rows = import_partners.convert(_sheet())
    assert len(rows) == 3  # R1 Youth aparece en las dos pestañas y se fusiona
    flat = repr(rows)
    for private in ("@example.org", "hola@prueba.es", "Maite", "Buena comunicación", "a.docx"):
        assert private not in flat
    latvia = next(r for r in rows if r["oid"] == "E10407924")
    assert latvia["country"] == "Letonia" and latvia["esc"] == "1"
    spain = next(r for r in rows if r["name"] == "Asociación Prueba")
    assert spain["actions"].startswith("Erasmus+ Juventud KA1/KA2")
    armenia = next(r for r in rows if r["oid"] == "E10078439")
    assert (armenia["ka2_coordinated"], armenia["ka2_partner"]) == ("2", "5")


@pytest.fixture
def dir_files(tmp_path, monkeypatch):
    spain = tmp_path / "spain.csv"
    partners = tmp_path / "partners.csv"
    with spain.open("w", newline="", encoding="utf-8") as h:
        w = csv.writer(h)
        w.writerow(["nombre", "ciudad_provincia", "accion_erasmus", "email", "fuente_nombre", "fuente_email", "notas"])
        w.writerow(["Asociación Prueba", "León", "KA152", "hola@prueba.es", "https://src", "N/A", ""])
        w.writerow(["Otra Entidad", "Madrid", "KA153", "no encontrado", "", "", ""])
    with partners.open("w", newline="", encoding="utf-8") as h:
        w = csv.DictWriter(h, fieldnames=import_partners.FIELDS)
        w.writeheader()
        w.writerow({"country": "España", "name": "Asociación  prueba", "oid": "E10000001", "ka2_partner": "3"})
        w.writerow({"country": "Letonia", "name": "R1 Youth", "oid": "E10407924", "esc": "1"})
    monkeypatch.setattr(directory, "SPAIN_CSV", spain)
    monkeypatch.setattr(directory, "PARTNERS_CSV", partners)
    directory._cache["stamp"] = None
    yield
    directory._cache["stamp"] = None


def test_directory_merges_by_name_and_uses_oid_as_key(dir_files):
    rows = directory.load()
    names = sorted(r["name"] for r in rows)
    assert names == ["Asociación  prueba", "Otra Entidad", "R1 Youth"]
    merged = next(r for r in rows if r["key"] == "e10000001")
    assert merged["email"] == "hola@prueba.es" and merged["actions"] == "KA152"
    assert merged["ka2_partner"] == 3
    assert next(r for r in rows if r["name"] == "Otra Entidad")["key"] == "n-otra-entidad"


@pytest.fixture
def client(dir_files, monkeypatch):
    store = {}

    async def change(key, reason, delta):
        store[(key, reason)] = store.get((key, reason), 0) + delta

    async def summary():
        out = {}
        for (key, reason), n in store.items():
            out.setdefault(key, {})[reason] = n
        return out

    monkeypatch.setattr(repo, "change_org_kudo", change)
    monkeypatch.setattr(repo, "org_kudos_summary", summary)
    main._kudo_given.clear()
    main._directory_cache["results"] = None
    main._kudo_hits.clear()
    return TestClient(main.app), store


def test_kudo_counts_once_per_connection_and_can_be_undone(client):
    http, store = client
    for _ in range(3):
        assert http.post("/api/organisations/kudos", json={"key": "e10407924"}).status_code == 200
    assert store[("e10407924", "general")] == 1
    body = http.get("/api/sending-organisations").json()
    r1 = next(r for r in body["results"] if r["key"] == "e10407924")
    assert r1["kudos"] == 1 and r1["kudos_reasons"] == {"general": 1}
    http.post("/api/organisations/kudos", json={"key": "e10407924", "undo": True})
    http.post("/api/organisations/kudos", json={"key": "e10407924", "reason": "acogida"})
    assert store[("e10407924", "general")] == 0 and store[("e10407924", "acogida")] == 1


def test_kudo_rejects_unknown_org_and_reason(client):
    http, _ = client
    assert http.post("/api/organisations/kudos", json={"key": "e99999999"}).status_code == 404
    assert http.post("/api/organisations/kudos", json={"key": "e10407924", "reason": "malo"}).status_code == 422


def test_kudo_daily_cap_per_ip(client, monkeypatch):
    http, _ = client
    monkeypatch.setattr(main, "_KUDO_PER_IP_HOUR", 2)
    assert http.post("/api/organisations/kudos", json={"key": "e10407924"}).status_code == 200
    assert http.post("/api/organisations/kudos", json={"key": "e10000001"}).status_code == 200
    assert http.post("/api/organisations/kudos", json={"key": "n-otra-entidad"}).status_code == 429


def test_thumbs_down_is_counted_apart(client):
    http, store = client
    assert http.post("/api/organisations/kudos", json={"key": "e10407924", "reason": "down"}).status_code == 200
    r1 = next(r for r in http.get("/api/sending-organisations").json()["results"] if r["key"] == "e10407924")
    assert (r1["kudos"], r1["kudos_down"]) == (0, 1)


def test_opportunity_organisers_are_linked_or_created(client, monkeypatch):
    http, _ = client

    async def breakdown(limit=200):
        return [
            {"organiser_name": "R1 YOUTH", "total": 3, "open_n": 1,
             "projects": [{"identifier": "2026-0001", "title": "YE Riga", "status": "open"}]},
            {"organiser_name": "Asociación Nueva", "total": 1, "open_n": 0, "projects": []},
        ]

    monkeypatch.setattr(repo, "organiser_breakdown", breakdown)
    rows = {r["key"]: r for r in http.get("/api/sending-organisations").json()["results"]}
    assert rows["e10407924"]["opportunities"] == 3
    assert rows["e10407924"]["projects"][0]["identifier"] == "2026-0001"
    assert rows["n-asociacion-nueva"]["opportunities"] == 1
    assert http.post("/api/organisations/kudos", json={"key": "n-asociacion-nueva"}).status_code == 200
    body = http.get("/api/organisations/by-name", params={"name": "r1 youth"}).json()
    assert body["key"] == "e10407924"


def test_directory_limit_returns_first_page_with_total(client):
    http, _ = client
    main._directory_cache["results"] = None
    http.post("/api/organisations/kudos", json={"key": "n-otra-entidad"})
    body = http.get("/api/sending-organisations", params={"limit": 1}).json()
    assert body["count"] == 3 and len(body["results"]) == 1
    assert body["results"][0]["key"] == "n-otra-entidad"  # las más valoradas primero


def test_erasmus_country_codes_are_served_as_iso():
    from app.domain.project import ISO_ALIASES
    assert ISO_ALIASES["EL"] == "GR"
    row = {"identifier": "X", "country_code": "EL", "raw_message": ""}
    assert main._serialize(row)["country_code"] == "GR"


def test_duplicates_in_same_country_are_merged_with_alias(tmp_path, monkeypatch):
    spain = tmp_path / "spain.csv"
    partners = tmp_path / "partners.csv"
    spain.write_text("nombre,ciudad_provincia,accion_erasmus,email,fuente_nombre,fuente_email,notas\n"
                     "Asociación EuropeYou,Madrid,KA152,hola@europeyou.es,,,\n", encoding="utf-8")
    with partners.open("w", newline="", encoding="utf-8") as h:
        w = csv.DictWriter(h, fieldnames=import_partners.FIELDS)
        w.writeheader()
        w.writerow({"country": "España", "name": "EUROPEYOU", "oid": "E10019904"})
        w.writerow({"country": "Bélgica", "name": "Alba vzw", "oid": "E10116414"})
        w.writerow({"country": "España", "name": "Asociación Alba", "oid": "E10202689"})
    monkeypatch.setattr(directory, "SPAIN_CSV", spain)
    monkeypatch.setattr(directory, "PARTNERS_CSV", partners)
    directory._cache["stamp"] = None
    rows = directory.load()
    assert len(rows) == 3  # Alba de Bélgica y de España son distintas
    merged = next(r for r in rows if r["key"] == "e10019904")
    assert merged["email"] == "hola@europeyou.es"
    assert directory.canonical("n-asociacion-europeyou") == "e10019904"
    directory._cache["stamp"] = None


def test_comments_flow(client, monkeypatch):
    http, _ = client
    saved, reports = [], []

    async def add(key, body, name):
        saved.append((key, body, name))
        return {"id": len(saved), "body": body, "author_name": name, "created": None}

    async def lst(keys, limit=50):
        return [{"id": i + 1, "body": b, "author_name": n, "created": None}
                for i, (k, b, n) in enumerate(saved) if k in keys]

    async def report(cid):
        reports.append(cid)

    async def noop(*a, **k):
        return None

    from app import alerts
    monkeypatch.setattr(repo, "add_org_comment", add)
    monkeypatch.setattr(repo, "list_org_comments", lst)
    monkeypatch.setattr(repo, "report_org_comment", report)
    monkeypatch.setattr(alerts, "alert", noop)
    main._comment_given.clear(); main._comment_hits.clear(); main._report_given.clear()
    ok = http.post("/api/organisations/comments", json={"key": "e10407924", "body": "  Muy buena   acogida ", "name": "Ana"})
    assert ok.status_code == 200 and saved[0] == ("e10407924", "Muy buena acogida", "Ana")
    assert http.post("/api/organisations/comments", json={"key": "e10407924", "body": "Otra vez"}).status_code == 429
    assert http.post("/api/organisations/comments", json={"key": "e10000001", "body": "mira www.spam.com"}).status_code == 422
    assert http.post("/api/organisations/comments", json={"key": "e99999999", "body": "Hola hola"}).status_code == 404
    body = http.get("/api/organisations/comments", params={"key": "e10407924"}).json()
    assert body["results"][0]["body"] == "Muy buena acogida"
    http.post("/api/organisations/comments/report", json={"id": 1})
    http.post("/api/organisations/comments/report", json={"id": 1})
    assert reports == [1]  # una denuncia por conexión
