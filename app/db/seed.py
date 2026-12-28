import csv
import re
from collections.abc import Collection
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import Connection, create_engine, select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import Settings
from app.db.locations import normalize_name
from app.models.location import Location, LocationAlias, LocationType

SEED_LOCATIONS = (
    ("Thailand", None, "TH", LocationType.COUNTRY),
    ("Bangkok", "Thailand", "TH", LocationType.CITY),
    ("Grand Palace", "Bangkok", "TH", LocationType.POINT_OF_INTEREST),
    ("Wat Pho", "Bangkok", "TH", LocationType.POINT_OF_INTEREST),
    ("Chiang Mai", "Thailand", "TH", LocationType.CITY),
    ("Pattaya", "Thailand", "TH", LocationType.CITY),
    ("Phuket", "Thailand", "TH", LocationType.CITY),
    ("Phuket Province", "Thailand", "TH", LocationType.AREA),
    ("Portugal", None, "PT", LocationType.COUNTRY),
    ("Lisbon", "Portugal", "PT", LocationType.CITY),
    ("Fiji", None, "FJ", LocationType.COUNTRY),
    ("Nadi", "Fiji", "FJ", LocationType.CITY),
    ("Suva", "Fiji", "FJ", LocationType.CITY),
)


DESTINATIONS = Path(__file__).with_name("destinations.csv")


def read_destinations(path: Path, existing: Collection[str]):
    records = []
    countries = set(existing)
    names = set()
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        if next(reader, None) != ["country_code", "type", "name", "aliases"]:
            raise ValueError("Invalid catalogue header")
        for code, raw_type, name, raw_aliases in reader:
            kind = LocationType(raw_type)
            if not re.fullmatch("[A-Z]{2}", code) or kind not in {
                LocationType.COUNTRY,
                LocationType.CITY,
                LocationType.AREA,
            }:
                raise ValueError(f"Invalid destination on line {reader.line_num}")
            if kind == LocationType.COUNTRY:
                if code in countries:
                    raise ValueError(f"Duplicate country {code}")
                countries.add(code)
            aliases = raw_aliases.split("|") if raw_aliases else []
            for value in [name, *aliases]:
                normalized = normalize_name(value)
                key = (code, kind, normalized)
                if (
                    not value.isprintable()
                    or value != " ".join(value.split())
                    or not 1 <= len(normalized) <= 200
                    or len(value) > 200
                    or key in names
                ):
                    raise ValueError(f"Invalid or duplicate name on line {reader.line_num}")
                names.add(key)
            records.append((code, kind, name, aliases))
    if not records:
        raise ValueError("Empty destination catalogue")
    if any(code not in countries for code, *_ in records):
        raise ValueError("Missing destination country")
    return records


def seed_destinations(connection: Connection, roots: dict[str, UUID]) -> None:
    records = read_destinations(DESTINATIONS, roots)
    aliases = []
    for countries in (True, False):
        group = [row for row in records if (row[1] == LocationType.COUNTRY) == countries]
        batch = []
        for code, kind, name, _ in group:
            canonical = normalize_name(name)
            batch.append(
                dict(
                    id=uuid5(NAMESPACE_URL, f"travel-scam-intel/{code}/{kind.value}/{canonical}"),
                    name=name,
                    canonical_name=canonical,
                    type=kind,
                    parent_id=None if countries else roots[code],
                    country_code=code,
                    is_provisional=False,
                )
            )
        if not batch:
            continue
        connection.execute(
            insert(Location).on_conflict_do_nothing(constraint="uq_location_identity"), batch
        )
        stored = {
            (row.country_code, row.type, row.name, row.parent_id): row
            for row in connection.execute(
                select(
                    Location.id,
                    Location.country_code,
                    Location.type,
                    Location.name,
                    Location.parent_id,
                    Location.canonical_name,
                    Location.is_provisional,
                ).where(Location.type.in_({item["type"] for item in batch}))
            )
        }
        for code, kind, name, alternatives in group:
            parent = None if countries else roots[code]
            row = stored.get((code, kind, name, parent))
            if row is None or row.is_provisional or row.canonical_name != normalize_name(name):
                raise ValueError(f"Conflicting destination {code} {name}")
            if countries:
                roots[code] = row.id
            for alias in alternatives:
                canonical = normalize_name(alias)
                aliases.append(
                    dict(
                        id=uuid5(row.id, canonical),
                        location_id=row.id,
                        alias=alias,
                        normalized_alias=canonical,
                    )
                )
    if aliases:
        connection.execute(
            insert(LocationAlias).on_conflict_do_nothing(constraint="uq_location_alias"), aliases
        )


def seed_locations(connection: Connection) -> None:
    ids = {}
    roots = {}
    for name, parent, country_code, location_type in SEED_LOCATIONS:
        parent_id = ids[parent] if parent else None
        canonical = normalize_name(name)
        connection.execute(
            insert(Location)
            .values(
                id=uuid5(NAMESPACE_URL, f"travel-scam-intel/location/{name}"),
                name=name,
                canonical_name=canonical,
                parent_id=parent_id,
                type=location_type,
                country_code=country_code,
                is_provisional=False,
            )
            .on_conflict_do_update(
                constraint="uq_location_identity",
                set_={"is_provisional": False},
                where=Location.is_provisional
                & (Location.country_code == country_code)
                & (Location.name == name),
            )
        )
        ids[name] = connection.execute(
            select(Location.id).where(
                Location.canonical_name == canonical,
                Location.parent_id == parent_id,
                Location.type == location_type,
                Location.name == name,
                Location.country_code == country_code,
                Location.is_provisional.is_(False),
            )
        ).scalar_one()
        if location_type == LocationType.COUNTRY:
            roots[country_code] = ids[name]
    seed_destinations(connection, roots)
    for alias, target in (("BKK", "Bangkok"), ("Lisboa", "Lisbon")):
        connection.execute(
            insert(LocationAlias)
            .values(
                id=uuid5(NAMESPACE_URL, f"travel-scam-intel/alias/{alias}"),
                location_id=ids[target],
                alias=alias,
                normalized_alias=normalize_name(alias),
            )
            .on_conflict_do_nothing()
        )


def validate_catalogue(connection: Connection) -> None:
    rows = {
        row.id: row
        for row in connection.execute(
            select(
                Location.id,
                Location.type,
                Location.country_code,
                Location.parent_id,
                Location.is_provisional,
            )
        )
    }
    roots = set()
    for row in rows.values():
        if row.is_provisional or not row.country_code:
            raise ValueError(f"Unapproved location {row.id}")
        if row.type == LocationType.COUNTRY:
            if row.parent_id or row.country_code in roots:
                raise ValueError(f"Invalid country {row.id}")
            roots.add(row.country_code)
        current = row
        for _ in range(32):
            if current.type == LocationType.COUNTRY:
                break
            current = rows.get(current.parent_id)
            if current is None or current.country_code != row.country_code:
                raise ValueError(f"Invalid ancestry {row.id}")
        else:
            raise ValueError(f"Invalid hierarchy depth {row.id}")


def enforce_catalogue(connection: Connection) -> None:
    validate_catalogue(connection)
    connection.exec_driver_sql(
        "ALTER TABLE locations DROP CONSTRAINT IF EXISTS ck_reviewed_locations, "
        "ADD CONSTRAINT ck_reviewed_locations CHECK (is_provisional IS FALSE)"
    )


if __name__ == "__main__":
    settings = Settings()
    engine = create_engine(
        settings.database_url.get_secret_value(), connect_args={"connect_timeout": 5}
    )
    try:
        with engine.begin() as connection:
            seed_locations(connection)
            if settings.environment == "production":
                enforce_catalogue(connection)
    finally:
        engine.dispose()
