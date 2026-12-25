import hashlib
import json
from collections import Counter
from pathlib import Path
from urllib.request import urlretrieve
from zipfile import ZipFile

from db import dishes, engine, metadata, restaurants

URL = "https://d2ufls9ug2ki79.cloudfront.net/uploaded/1797832421911-twiggy_genie_v1.zip"
SHA256 = "c05d33d4d9099778d618b759b38c6c995690047e83b50cb12ba56ad35ce5c68f"
ROOT = Path(__file__).parent


def dataset():
    archive = ROOT / "dataset.zip"
    if not archive.exists():
        urlretrieve(URL, archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
        raise ValueError("Unexpected dataset checksum. Verify the official v1 archive.")
    with ZipFile(archive) as source:
        source.extractall(ROOT / "data")
        return tuple(json.loads(source.read(f"twiggy_genie_v1/{name}.json"))
                     for name in ("restaurants", "dishes", "intents"))


def seed(bind=engine):
    shops, menu, cases = dataset()
    counts = Counter(item["restaurant_id"] for item in menu)
    if (len(shops) != 120 or len({s["city"] for s in shops}) != 6
            or counts != Counter({s["id"]: 25 for s in shops})
            or len(menu) != 3000 or len(cases) != 40):
        raise ValueError("Unexpected dataset shape")
    metadata.create_all(bind)
    with bind.begin() as conn:
        if bind.dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        for table, rows in ((restaurants, shops), (dishes, menu)):
            stmt = insert(table)
            conn.execute(stmt.on_conflict_do_update(
                index_elements=["id"],
                set_={c.name: stmt.excluded[c.name] for c in table.c if c.name != "id"},
            ), rows)
    print(f"Loaded {len(shops)} restaurants, {len(menu)} dishes. Found {len(cases)} cases.")


if __name__ == "__main__":
    seed()
