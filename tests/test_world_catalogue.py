import pytest

from app.db.seed import DESTINATIONS, SEED_LOCATIONS, read_destinations
from app.models.location import LocationType


def test_world_catalogue_coverage():
    roots = {code for _, _, code, kind in SEED_LOCATIONS if kind == LocationType.COUNTRY}
    rows = read_destinations(DESTINATIONS, roots)
    countries = roots | {code for code, kind, *_ in rows if kind == LocationType.COUNTRY}
    assert len(countries) == 195
    assert countries == {code for code, kind, *_ in rows if kind != LocationType.COUNTRY}
    assert sum(kind == LocationType.CITY for _, kind, *_ in rows) >= 700
    assert len({name for _, kind, name, _ in rows if kind == LocationType.COUNTRY}) == len(
        countries - roots
    )


@pytest.mark.parametrize(
    "body",
    [
        "",
        "it,country,Italy,",
        "IT,country,Italy,\nIT,country,Italia,",
        "IT,city,Rome,",
        "IT,country,Italy,\nIT,city,Rome,ROMA|roma",
        "IT,country,Italy,\nIT,city,Rome,Roma\nIT,city,ROMA,",
        "IT,country,Italy,\nIT,city, Rome,",
        "IT,country,Italy,\nIT,city,Rome," + "x" * 201,
        "IT,country,Italy,\nIT,unknown,Rome,",
        "IT,country,Italy,\nIT,city,",
    ],
)
def test_malformed_destinations_are_rejected(tmp_path, body):
    path = tmp_path / "sample.csv"
    path.write_text("country_code,type,name,aliases\n" + body, encoding="utf-8")
    with pytest.raises(ValueError):
        read_destinations(path, set())
