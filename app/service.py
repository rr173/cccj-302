"""Business logic and SQLite-backed field-level optimistic concurrency."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from typing import Any

from .database import now_iso

ALLOW = "allow"
STOP = "stop"
INHERIT = "inherit"
RAW_CHOICES = {ALLOW, STOP, INHERIT}

EXPLICIT_SOURCE = "explicit"
DEFAULT_SOURCE = "group_default"

PUBLICATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


class NotFoundError(ApiError):
    def __init__(self, resource: str) -> None:
        super().__init__(404, "not_found", f"{resource} not found")


def hash_credential(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _clean_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise ApiError(422, "invalid_name", "name must not be blank")
    if len(cleaned) > 200:
        raise ApiError(422, "invalid_name", "name must be at most 200 characters")
    return cleaned


def _validate_publication_id(publication_id: str) -> None:
    if not PUBLICATION_ID_RE.fullmatch(publication_id):
        raise ApiError(
            422,
            "invalid_publication_id",
            "id must be 1-64 chars: letters, digits, '_', '.' or '-', "
            "starting with a letter or digit",
        )


def _load_state(
    conn: sqlite3.Connection, publication_id: str
) -> tuple[sqlite3.Row, dict[str, dict[str, Any]]]:
    publication = conn.execute(
        "SELECT * FROM publications WHERE id = ?", (publication_id,)
    ).fetchone()
    if publication is None:
        raise NotFoundError("publication")

    rows = conn.execute(
        """
        SELECT
            r.code,
            r.display_name,
            r.default_allowed,
            r.default_revision,
            pr.choice AS raw_choice,
            pr.choice_revision
        FROM regions r
        LEFT JOIN publication_regions pr
          ON pr.region_code = r.code
         AND pr.publication_id = ?
        ORDER BY r.code
        """,
        (publication_id,),
    ).fetchall()

    states: dict[str, dict[str, Any]] = {}
    for row in rows:
        raw_choice = row["raw_choice"] or INHERIT
        default_allowed = bool(row["default_allowed"])
        effective = (
            default_allowed if raw_choice == INHERIT else raw_choice == ALLOW
        )
        states[row["code"]] = {
            "code": row["code"],
            "display_name": row["display_name"],
            "default_allowed": default_allowed,
            "default_revision": row["default_revision"],
            "raw_choice": raw_choice,
            "choice_revision": row["choice_revision"] or 0,
            "effective_allowed": effective,
            "source": DEFAULT_SOURCE if raw_choice == INHERIT else EXPLICIT_SOURCE,
        }
    return publication, states


def _new_representation(
    publication: sqlite3.Row, states: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    regions = {
        code: {
            "display_name": state["display_name"],
            "raw_choice": state["raw_choice"],
            "effective_allowed": state["effective_allowed"],
            "source": state["source"],
            "default_allowed": state["default_allowed"],
        }
        for code, state in states.items()
    }
    return {
        "id": publication["id"],
        "name": publication["name"],
        "regions": regions,
    }


def _channel_representation(
    publication: sqlite3.Row, states: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    return {
        "publication_id": publication["id"],
        "name": publication["name"],
        "regions": {
            code: {
                "allowed": state["effective_allowed"],
                "source": state["source"],
            }
            for code, state in states.items()
        },
    }


def issue_old_form(
    conn: sqlite3.Connection, publication_id: str, reader_id: str
) -> dict[str, Any]:
    reader_id = _clean_reader_id(reader_id)
    conn.execute("BEGIN IMMEDIATE")
    try:
        publication, states = _load_state(conn, publication_id)
        token = _insert_credential_for_reader(
            conn, reader_id, publication, states
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return {
        "credential": token,
        "publication_id": publication_id,
        "reader_id": reader_id,
        "name": publication["name"],
        "region_codes": list(states.keys()),
        "regions": {
            code: state["effective_allowed"] for code, state in states.items()
        },
    }


def _insert_credential_for_reader(
    conn: sqlite3.Connection,
    reader_id: str,
    publication: sqlite3.Row,
    states: dict[str, dict[str, Any]],
) -> str:
    token = secrets.token_urlsafe(32)
    values = {code: state["effective_allowed"] for code, state in states.items()}
    raw_choices = {code: state["raw_choice"] for code, state in states.items()}
    choice_revisions = {
        code: state["choice_revision"] for code, state in states.items()
    }
    default_revisions = {
        code: state["default_revision"] for code, state in states.items()
    }
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO edit_credentials (
            token_hash, publication_id, reader_id, snapshot_name,
            snapshot_name_revision, snapshot_values_json,
            snapshot_raw_choices_json, snapshot_choice_revisions_json,
            snapshot_default_revisions_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            hash_credential(token),
            publication["id"],
            reader_id,
            publication["name"],
            publication["name_revision"],
            json.dumps(values, sort_keys=True),
            json.dumps(raw_choices, sort_keys=True),
            json.dumps(choice_revisions, sort_keys=True),
            json.dumps(default_revisions, sort_keys=True),
            ts,
        ),
    )
    return token


def _clean_reader_id(reader_id: str | None) -> str:
    if reader_id is None or not reader_id.strip():
        raise ApiError(
            400,
            "reader_required",
            "X-Reader-Id header is required so credentials can be bound to a reader",
        )
    reader_id = reader_id.strip()
    if len(reader_id) > 120:
        raise ApiError(422, "invalid_reader_id", "reader id is too long")
    return reader_id


def list_group_defaults(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT code, display_name, default_allowed, default_revision FROM regions ORDER BY code"
    ).fetchall()
    return {
        "regions": {
            row["code"]: {
                "display_name": row["display_name"],
                "allowed": bool(row["default_allowed"]),
                "revision": row["default_revision"],
            }
            for row in rows
        }
    }


def update_group_default(
    conn: sqlite3.Connection, region_code: str, allowed: bool
) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM regions WHERE code = ?", (region_code,)
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            raise NotFoundError("region")

        if bool(row["default_allowed"]) != allowed:
            conn.execute(
                """
                UPDATE regions
                SET default_allowed = ?,
                    default_revision = default_revision + 1,
                    updated_at = ?
                WHERE code = ?
                """,
                (int(allowed), now_iso(), region_code),
            )
        conn.execute("COMMIT")
    except ApiError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise

    result = list_group_defaults(conn)["regions"].get(region_code)
    assert result is not None
    return {"region": region_code, "default": result}


def list_publications(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id FROM publications ORDER BY id").fetchall()
    return [get_new_publication(conn, row["id"]) for row in rows]


def create_publication(
    conn: sqlite3.Connection,
    publication_id: str,
    name: str,
    choices: dict[str, str] | None = None,
) -> dict[str, Any]:
    _validate_publication_id(publication_id)
    clean_name = _clean_name(name)
    choices = choices or {}
    unknown = set(choices) - {
        row["code"] for row in conn.execute("SELECT code FROM regions")
    }
    if unknown:
        raise ApiError(
            422, "unknown_region", f"unknown regions: {', '.join(sorted(unknown))}"
        )
    bad = {code: value for code, value in choices.items() if value not in RAW_CHOICES}
    if bad:
        raise ApiError(
            422,
            "invalid_choice",
            f"raw choice must be one of {sorted(RAW_CHOICES)}",
            {"bad": bad},
        )

    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT 1 FROM publications WHERE id = ?", (publication_id,)
        ).fetchone()
        if existing:
            conn.execute("ROLLBACK")
            raise ApiError(409, "publication_exists", "publication id already exists")

        ts = now_iso()
        conn.execute(
            """
            INSERT INTO publications (id, name, name_revision, created_at, updated_at)
            VALUES (?, ?, 1, ?, ?)
            """,
            (publication_id, clean_name, ts, ts),
        )
        region_rows = conn.execute("SELECT code FROM regions ORDER BY code").fetchall()
        for row in region_rows:
            code = row["code"]
            choice = choices.get(code, INHERIT)
            conn.execute(
                """
                INSERT INTO publication_regions (
                    publication_id, region_code, choice, choice_revision,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 1, ?, ?)
                """,
                (publication_id, code, choice, ts, ts),
            )
        conn.execute("COMMIT")
    except ApiError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return get_new_publication(conn, publication_id)


def get_new_publication(
    conn: sqlite3.Connection, publication_id: str
) -> dict[str, Any]:
    publication, states = _load_state(conn, publication_id)
    return _new_representation(publication, states)


def get_channel_rules(
    conn: sqlite3.Connection, publication_id: str
) -> dict[str, Any]:
    publication, states = _load_state(conn, publication_id)
    return _channel_representation(publication, states)


def patch_new_publication(
    conn: sqlite3.Connection,
    publication_id: str,
    name: str | None = None,
    choices: dict[str, str] | None = None,
) -> dict[str, Any]:
    if name is None and not choices:
        raise ApiError(
            400,
            "empty_patch",
            "provide at least one of 'name' or 'choices'/'raw_choice'",
        )

    clean_name = _clean_name(name) if name is not None else None
    choices = choices or {}
    bad = {code: value for code, value in choices.items() if value not in RAW_CHOICES}
    if bad:
        raise ApiError(
            422,
            "invalid_choice",
            f"raw choice must be one of {sorted(RAW_CHOICES)}",
            {"bad": bad},
        )

    conn.execute("BEGIN IMMEDIATE")
    try:
        publication, states = _load_state(conn, publication_id)
        unknown = set(choices) - set(states)
        if unknown:
            conn.execute("ROLLBACK")
            raise ApiError(
                422,
                "unknown_region",
                f"unknown regions: {', '.join(sorted(unknown))}",
            )

        ts = now_iso()
        if clean_name is not None and clean_name != publication["name"]:
            conn.execute(
                """
                UPDATE publications
                SET name = ?, name_revision = name_revision + 1, updated_at = ?
                WHERE id = ?
                """,
                (clean_name, ts, publication_id),
            )

        for code, raw_choice in choices.items():
            if raw_choice != states[code]["raw_choice"]:
                conn.execute(
                    """
                    UPDATE publication_regions
                    SET choice = ?,
                        choice_revision = choice_revision + 1,
                        updated_at = ?
                    WHERE publication_id = ? AND region_code = ?
                    """,
                    (raw_choice, ts, publication_id, code),
                )
        conn.execute("COMMIT")
    except ApiError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return get_new_publication(conn, publication_id)


def save_old_form(
    conn: sqlite3.Connection,
    publication_id: str,
    reader_id: str | None,
    token: str,
    submitted_name: str,
    submitted_regions: dict[str, bool],
) -> dict[str, Any]:
    reader_id = _clean_reader_id(reader_id)
    submitted_name = _clean_name(submitted_name)
    token_hash = hash_credential(token)

    # Take the write lock before reading both the credential snapshot and the
    # rule revisions. This serializes concurrent saves using one credential.
    conn.execute("BEGIN IMMEDIATE")
    try:
        credential = conn.execute(
            "SELECT * FROM edit_credentials WHERE token_hash = ?", (token_hash,)
        ).fetchone()
        if credential is None:
            raise ApiError(
                401, "invalid_credential", "edit credential is not recognized"
            )
        if credential["publication_id"] != publication_id:
            raise ApiError(
                403,
                "credential_publication_mismatch",
                "edit credential belongs to another publication",
            )
        if credential["reader_id"] != reader_id:
            raise ApiError(
                403,
                "credential_reader_mismatch",
                "edit credential belongs to another reader",
            )

        snapshot_values = json.loads(credential["snapshot_values_json"])
        snapshot_raw_choices = json.loads(credential["snapshot_raw_choices_json"])
        snapshot_choice_revisions = json.loads(
            credential["snapshot_choice_revisions_json"]
        )
        snapshot_default_revisions = json.loads(
            credential["snapshot_default_revisions_json"]
        )

        publication, states = _load_state(conn, publication_id)

        expected_codes = set(states)
        submitted_codes = set(submitted_regions)
        if submitted_codes != expected_codes:
            missing = sorted(expected_codes - submitted_codes)
            extra = sorted(submitted_codes - expected_codes)
            conn.execute("ROLLBACK")
            raise ApiError(
                422,
                "incomplete_form",
                "old clients must return the complete form for every region",
                {"missing_regions": missing, "extra_regions": extra},
            )

        conflicts: list[dict[str, Any]] = []

        name_changed_by_old = submitted_name != credential["snapshot_name"]
        if (
            name_changed_by_old
            and publication["name_revision"]
            != credential["snapshot_name_revision"]
        ):
            conflicts.append(
                {
                    "field": "name",
                    "reason": "name_changed_after_read",
                    "seen": credential["snapshot_name"],
                    "submitted": submitted_name,
                    "current": publication["name"],
                    "snapshot_revision": credential["snapshot_name_revision"],
                    "current_revision": publication["name_revision"],
                }
            )

        region_edits: dict[str, str] = {}
        for code in sorted(expected_codes):
            seen_value = bool(snapshot_values[code])
            submitted_value = bool(submitted_regions[code])
            if submitted_value == seen_value:
                # An untouched (or unchanged-since-last-save) field must not
                # materialize inheritance or overwrite a concurrent change.
                continue

            state = states[code]
            raw_revision_changed = (
                state["choice_revision"] != snapshot_choice_revisions[code]
            )
            if raw_revision_changed:
                conflicts.append(
                    {
                        "field": f"regions.{code}",
                        "region": code,
                        "reason": "raw_choice_changed_after_read",
                        "seen_effective_allowed": seen_value,
                        "submitted_effective_allowed": submitted_value,
                        "current_raw_choice": state["raw_choice"],
                        "current_effective_allowed": state["effective_allowed"],
                        "snapshot_revision": snapshot_choice_revisions[code],
                        "current_revision": state["choice_revision"],
                    }
                )
                continue

            was_inherited = snapshot_raw_choices[code] == INHERIT
            is_inherited = state["raw_choice"] == INHERIT
            default_revision_changed = (
                state["default_revision"] != snapshot_default_revisions[code]
            )
            if was_inherited and is_inherited and default_revision_changed:
                conflicts.append(
                    {
                        "field": f"regions.{code}",
                        "region": code,
                        "reason": "group_default_changed_after_read",
                        "seen_effective_allowed": seen_value,
                        "submitted_effective_allowed": submitted_value,
                        "current_effective_allowed": state["effective_allowed"],
                        "current_default_allowed": state["default_allowed"],
                        "snapshot_default_revision": snapshot_default_revisions[code],
                        "current_default_revision": state["default_revision"],
                    }
                )
                continue

            region_edits[code] = ALLOW if submitted_value else STOP

        if conflicts:
            # Do not mutate any publication rule. Issue a fresh credential for
            # recovery while keeping the old credential and snapshot intact.
            recovery_token = _insert_credential_for_reader(
                conn, reader_id, publication, states
            )
            current_form = {
                "credential": recovery_token,
                "publication_id": publication_id,
                "reader_id": reader_id,
                "name": publication["name"],
                "region_codes": list(states.keys()),
                "regions": {
                    code: state["effective_allowed"]
                    for code, state in states.items()
                },
            }
            conn.execute("COMMIT")
            raise ApiError(
                409,
                "save_conflict",
                "the stale edit conflicts with a change made after reading the form",
                {"conflicts": conflicts, "current_form": current_form},
            )

        ts = now_iso()

        if name_changed_by_old:
            conn.execute(
                """
                UPDATE publications
                SET name = ?, name_revision = name_revision + 1, updated_at = ?
                WHERE id = ?
                """,
                (submitted_name, ts, publication_id),
            )

        for code, raw_choice in region_edits.items():
            conn.execute(
                """
                UPDATE publication_regions
                SET choice = ?,
                    choice_revision = choice_revision + 1,
                    updated_at = ?
                WHERE publication_id = ? AND region_code = ?
                """,
                (raw_choice, ts, publication_id, code),
            )

        # Advance this credential's baseline only for fields that this save
        # actually changed and successfully wrote. Untouched fields keep their
        # original read revisions, preserving conflict detection for later edits.
        new_snapshot_name = submitted_name if name_changed_by_old else credential["snapshot_name"]
        new_name_revision = credential["snapshot_name_revision"]
        if name_changed_by_old:
            new_name_revision = int(credential["snapshot_name_revision"]) + 1

        new_values = dict(snapshot_values)
        new_raw_choices = dict(snapshot_raw_choices)
        new_choice_revisions = dict(snapshot_choice_revisions)
        for code, raw_choice in region_edits.items():
            new_values[code] = raw_choice == ALLOW
            new_raw_choices[code] = raw_choice
            new_choice_revisions[code] = int(snapshot_choice_revisions[code]) + 1

        conn.execute(
            """
            UPDATE edit_credentials
            SET snapshot_name = ?,
                snapshot_name_revision = ?,
                snapshot_values_json = ?,
                snapshot_raw_choices_json = ?,
                snapshot_choice_revisions_json = ?,
                last_used_at = ?
            WHERE token_hash = ?
            """,
            (
                new_snapshot_name,
                new_name_revision,
                json.dumps(new_values, sort_keys=True),
                json.dumps(new_raw_choices, sort_keys=True),
                json.dumps(new_choice_revisions, sort_keys=True),
                ts,
                token_hash,
            ),
        )
        conn.execute("COMMIT")
    except ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    result = get_new_publication(conn, publication_id)
    channel = get_channel_rules(conn, publication_id)
    return {
        "ok": True,
        "publication": result,
        "channel_rules": channel,
    }
