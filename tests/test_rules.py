"""Behavior tests for field-level merging and optimistic conflicts."""

from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path

import pytest

# Use an isolated SQLite database before importing the application.
_TMP_DIR = tempfile.TemporaryDirectory(prefix="rules-tests-")
os.environ["RULES_DB"] = str(Path(_TMP_DIR.name) / "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.database import connect  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def reset_group_defaults():
    """Region defaults are global; restore the seeded values before each test."""
    conn = connect()
    try:
        conn.execute(
            """
            UPDATE regions
            SET default_revision = 1,
                default_allowed = CASE code
                    WHEN 'CN' THEN 1
                    WHEN 'US' THEN 0
                    WHEN 'EU' THEN 1
                    ELSE default_allowed
                END
            """
        )
        conn.commit()
    finally:
        conn.close()
    yield


@pytest.fixture
def publication_id(client: TestClient) -> str:
    pid = "p" + uuid.uuid4().hex[:16]
    response = client.post(
        "/api/v2/publications", json={"id": pid, "name": "原始名称"}
    )
    assert response.status_code == 201, response.text
    return pid


def reader_headers(reader: str = "reader-1") -> dict[str, str]:
    return {"X-Reader-Id": reader}


def get_form(client: TestClient, pid: str, reader: str = "reader-1") -> dict:
    response = client.get(
        f"/api/v1/publications/{pid}/form", headers=reader_headers(reader)
    )
    assert response.status_code == 200, response.text
    return response.json()


def save_body(form: dict, **overrides) -> dict:
    body = {
        "credential": form["credential"],
        "name": form["name"],
        "regions": dict(form["regions"]),
    }
    body.update(overrides)
    return body


def save_form(
    client: TestClient,
    pid: str,
    body: dict,
    reader: str = "reader-1",
    expected: int = 200,
):
    response = client.post(
        f"/api/v1/publications/{pid}/save",
        json=body,
        headers=reader_headers(reader),
    )
    assert response.status_code == expected, response.text
    return response


def test_new_api_reads_raw_and_effective_values(client, publication_id):
    response = client.get(f"/api/v2/publications/{publication_id}")
    assert response.status_code == 200
    eu = response.json()["regions"]["EU"]
    assert eu["raw_choice"] == "inherit"
    assert eu["effective_allowed"] is True
    assert eu["source"] == "group_default"

    patch = client.patch(
        f"/api/v2/publications/{publication_id}",
        json={"choices": {"EU": "stop"}},
    )
    assert patch.status_code == 200
    eu = patch.json()["regions"]["EU"]
    assert eu["raw_choice"] == "stop"
    assert eu["effective_allowed"] is False
    assert eu["source"] == "explicit"


def test_old_name_and_new_region_change_merge(client, publication_id):
    form = get_form(client, publication_id)

    client.patch(
        f"/api/v2/publications/{publication_id}",
        json={"choices": {"US": "allow"}},
    )

    body = save_body(form, name="旧端新名称")
    response = save_form(client, publication_id, body)
    pub = response.json()["publication"]

    assert pub["name"] == "旧端新名称"
    assert pub["regions"]["US"]["raw_choice"] == "allow"
    assert pub["regions"]["US"]["effective_allowed"] is True
    # Untouched regions remain inherited.
    assert pub["regions"]["CN"]["raw_choice"] == "inherit"
    assert pub["regions"]["EU"]["raw_choice"] == "inherit"


def test_untouched_old_region_does_not_overwrite_new_change(
    client, publication_id
):
    form = get_form(client, publication_id)
    assert form["regions"]["US"] is False

    client.patch(
        f"/api/v2/publications/{publication_id}",
        json={"choices": {"US": "allow"}},
    )

    # The old form still contains US=false exactly as seen, but it is untouched.
    response = save_form(client, publication_id, save_body(form))
    us = response.json()["publication"]["regions"]["US"]
    assert us["raw_choice"] == "allow"
    assert us["effective_allowed"] is True


def test_disjoint_old_and_new_region_edits_both_persist(
    client, publication_id
):
    form = get_form(client, publication_id)
    body = save_body(form)
    body["regions"]["CN"] = False  # old edit

    # Disjoint concurrent new edit.
    client.patch(
        f"/api/v2/publications/{publication_id}",
        json={"choices": {"US": "allow"}},
    )

    response = save_form(client, publication_id, body)
    regions = response.json()["publication"]["regions"]
    assert regions["CN"]["raw_choice"] == "stop"
    assert regions["CN"]["effective_allowed"] is False
    assert regions["US"]["raw_choice"] == "allow"
    assert regions["US"]["effective_allowed"] is True


def test_same_region_new_raw_change_causes_whole_save_conflict(
    client, publication_id
):
    form = get_form(client, publication_id)
    body = save_body(form, name="不应保存的名称")
    body["regions"]["CN"] = False

    client.patch(
        f"/api/v2/publications/{publication_id}",
        json={"choices": {"CN": "stop"}},
    )

    response = save_form(client, publication_id, body, expected=409)
    payload = response.json()
    assert payload["error"] == "save_conflict"
    reasons = {item["reason"] for item in payload["details"]["conflicts"]}
    assert "raw_choice_changed_after_read" in reasons

    current = client.get(f"/api/v2/publications/{publication_id}").json()
    # Whole save was rejected: old name was not written.
    assert current["name"] == "原始名称"
    # The concurrent new write remains.
    assert current["regions"]["CN"]["raw_choice"] == "stop"


def test_raw_change_then_change_back_still_conflicts(client, publication_id):
    form = get_form(client, publication_id)
    body = save_body(form)
    body["regions"]["US"] = True  # seen false -> old wants allow

    client.patch(
        f"/api/v2/publications/{publication_id}",
        json={"choices": {"US": "allow"}},
    )
    client.patch(
        f"/api/v2/publications/{publication_id}",
        json={"choices": {"US": "inherit"}},
    )

    response = save_form(client, publication_id, body, expected=409)
    conflict = response.json()["details"]["conflicts"][0]
    assert conflict["reason"] == "raw_choice_changed_after_read"
    assert conflict["snapshot_revision"] == 1
    assert conflict["current_revision"] == 3


def test_name_change_and_change_back_still_conflict(client, publication_id):
    form = get_form(client, publication_id)
    body = save_body(form, name="旧端改名")

    client.patch(
        f"/api/v2/publications/{publication_id}", json={"name": "中间新名"}
    )
    client.patch(
        f"/api/v2/publications/{publication_id}", json={"name": "原始名称"}
    )

    response = save_form(client, publication_id, body, expected=409)
    conflict = next(
        item
        for item in response.json()["details"]["conflicts"]
        if item["field"] == "name"
    )
    assert conflict["reason"] == "name_changed_after_read"
    assert conflict["snapshot_revision"] == 1
    assert conflict["current_revision"] == 3


def test_default_change_conflicts_for_edited_inherited_region(
    client, publication_id
):
    form = get_form(client, publication_id)
    assert form["regions"]["EU"] is True
    body = save_body(form)
    body["regions"]["EU"] = False

    group = client.put(
        "/api/group/regions/EU/default", json={"allowed": False}
    )
    assert group.status_code == 200

    response = save_form(client, publication_id, body, expected=409)
    conflict = response.json()["details"]["conflicts"][0]
    assert conflict["reason"] == "group_default_changed_after_read"

    current = client.get(f"/api/v2/publications/{publication_id}").json()
    assert current["regions"]["EU"]["raw_choice"] == "inherit"


def test_default_change_and_change_back_conflicts(client, publication_id):
    form = get_form(client, publication_id)
    body = save_body(form)
    body["regions"]["EU"] = False

    client.put("/api/group/regions/EU/default", json={"allowed": False})
    client.put("/api/group/regions/EU/default", json={"allowed": True})

    response = save_form(client, publication_id, body, expected=409)
    conflict = response.json()["details"]["conflicts"][0]
    assert conflict["reason"] == "group_default_changed_after_read"
    assert conflict["snapshot_default_revision"] >= 1
    assert (
        conflict["current_default_revision"]
        == conflict["snapshot_default_revision"] + 2
    )
    assert conflict["current_effective_allowed"] is True
    assert conflict["submitted_effective_allowed"] is False


def test_default_change_on_unedited_region_is_accepted_without_materializing(
    client, publication_id
):
    form = get_form(client, publication_id)
    # No region edits; old client returns CN=true exactly as seen.
    client.put("/api/group/regions/CN/default", json={"allowed": False})

    response = save_form(client, publication_id, save_body(form))
    cn = response.json()["publication"]["regions"]["CN"]
    assert cn["raw_choice"] == "inherit"
    assert cn["effective_allowed"] is False
    assert cn["source"] == "group_default"


def test_explicit_choice_unaffected_by_group_default(
    client, publication_id
):
    client.patch(
        f"/api/v2/publications/{publication_id}",
        json={"choices": {"US": "allow"}},
    )
    client.put("/api/group/regions/US/default", json={"allowed": True})
    client.put("/api/group/regions/US/default", json={"allowed": False})

    response = client.get(f"/api/channel/publications/{publication_id}/rules")
    us = response.json()["regions"]["US"]
    assert us == {"allowed": True, "source": "explicit"}


def test_credential_is_bound_to_reader(client, publication_id):
    form = get_form(client, publication_id, reader="reader-a")
    response = save_form(
        client,
        publication_id,
        save_body(form),
        reader="reader-b",
        expected=403,
    )
    assert response.json()["error"] == "credential_reader_mismatch"


def test_credential_is_bound_to_publication(client, publication_id):
    form = get_form(client, publication_id, reader="reader-a")
    other = "p" + uuid.uuid4().hex[:16]
    client.post("/api/v2/publications", json={"id": other, "name": "Other"})

    response = client.post(
        f"/api/v1/publications/{other}/save",
        json={
            "credential": form["credential"],
            "name": "x",
            "regions": {},
        },
        headers=reader_headers("reader-a"),
    )
    assert response.status_code == 403
    assert response.json()["error"] == "credential_publication_mismatch"


def test_complete_region_form_is_required(client, publication_id):
    form = get_form(client, publication_id)
    body = save_body(form)
    body["regions"].pop("EU")
    response = save_form(client, publication_id, body, expected=422)
    assert response.json()["error"] == "incomplete_form"


def test_credential_can_be_reused_for_idempotent_unchanged_save(
    client, publication_id
):
    form = get_form(client, publication_id)
    body = save_body(form)

    first = save_form(client, publication_id, body)
    second = save_form(client, publication_id, body)
    assert first.status_code == 200
    assert second.status_code == 200

    current = client.get(f"/api/v2/publications/{publication_id}").json()
    assert all(
        region["raw_choice"] == "inherit"
        for region in current["regions"].values()
    )
