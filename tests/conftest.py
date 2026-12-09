import os
import tempfile

os.environ["CALIBRARR_DATA_DIR"] = tempfile.mkdtemp()

import pytest
from sqlmodel import Session, SQLModel

from app import arr_client, sync_service
from app.db import engine, init_db
from app.models import Instance


class FakeArr:
    """Stands in for one Sonarr/Radarr instance."""

    def __init__(self):
        self.version = "4.0.15"
        self.files = []
        self.definition = {
            "id": 1, "quality": {"id": 7}, "title": "WEBDL-1080p",
            "minSize": 0.0, "maxSize": 400.0, "preferredSize": 395.0,
        }
        self.writes = []

    def add(self, rate, file_id=None, series=1, season=1):
        number = len(self.files)
        self.files.append(arr_client.FileRecord(
            media_external_id=series, file_title=f"Episode {number}", size_bytes=int(rate * 100 * 1048576),
            runtime_minutes=100, quality_id=7, quality_name="WEBDL-1080p", season_number=season,
            episode_number=number, file_id=file_id or number + 1, episodes=[[number, f"E{number}"]],
        ))

    def write(self, instance, definition):
        arr_client.ensure_supported(instance)
        self.definition = dict(definition)
        self.writes.append(dict(definition))


@pytest.fixture
def arr(monkeypatch):
    fake = FakeArr()
    monkeypatch.setattr(arr_client, "test_connection", lambda i: fake.version)
    monkeypatch.setattr(arr_client, "get_media_items", lambda i: [
        {"external_id": n, "title": f"Show {n}", "year": 2020} for n in sorted({f.media_external_id for f in fake.files})
    ])
    monkeypatch.setattr(arr_client, "get_files", lambda i: list(fake.files))
    monkeypatch.setattr(arr_client, "get_quality_definitions", lambda i: [dict(fake.definition)])
    monkeypatch.setattr(arr_client, "update_quality_definition", fake.write)
    return fake


@pytest.fixture
def session():
    SQLModel.metadata.drop_all(engine)
    init_db()
    sync_service._scanning.clear()
    with Session(engine) as s:
        yield s


@pytest.fixture
def instance(session):
    inst = Instance(name="tv", type="sonarr", base_url="http://sonarr:8989", api_key="k")
    session.add(inst)
    session.commit()
    session.refresh(inst)
    return inst
