from pathlib import Path

import pytest

from bi_analyst.storage import DatasetStore

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def store(tmp_path):
    return DatasetStore(tmp_path / "analyst.sqlite3")


@pytest.fixture
def retail(store):
    return store.import_csv((ROOT / "sample_data" / "retail_sales.csv").read_bytes(), "retail_sales.csv")
