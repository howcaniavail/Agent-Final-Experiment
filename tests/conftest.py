import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from bookkeeper.config import Profile  # noqa: E402
from bookkeeper.domain.models import ObservationPayload  # noqa: E402
from bookkeeper.services.ingest import (  # noqa: E402
    inject_observation,
    register_evidence,
)
from bookkeeper.services.rules import load_registry  # noqa: E402
from bookkeeper.storage import connect, migrate  # noqa: E402


@pytest.fixture()
def conn(tmp_path):
    c = connect(tmp_path / "test.db")
    migrate(c)
    yield c
    c.close()


@pytest.fixture()
def course_registry():
    return load_registry(Profile.COURSE)


@pytest.fixture()
def personal_registry():
    return load_registry(Profile.PERSONAL)


def make_obs(
    record_type="payment",
    platform="alipay",
    account="acc-1",
    record_id="tx-1",
    normalized=None,
):
    return {
        "record_type": record_type,
        "platform": platform,
        "account": account,
        "platform_record_id": record_id,
        "raw_fields": {"location": "synthetic:1"},
        "normalized_fields": normalized or {},
        "field_confidence": {},
        "parse_warnings": [],
    }


def inject(conn, **kwargs):
    """注入一条合成观察（证据自动登记），返回 observation_id。"""
    payload_data = make_obs(**kwargs)
    evidence_id = register_evidence(
        conn,
        source_id="synthetic",
        source_type="synthetic",
        content=json.dumps(payload_data, ensure_ascii=False).encode(),
        file_ref="synthetic://inline",
    )
    payload_data["evidence_ref"] = evidence_id
    observation_id, _ = inject_observation(
        conn, ObservationPayload(**payload_data)
    )
    return observation_id
