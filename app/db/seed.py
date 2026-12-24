from uuid import NAMESPACE_URL, uuid5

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


def seed_locations(connection: Connection) -> None:
    ids = {}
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
