"""
Persistence — Save and load patient graphs to/from disk as JSON files + durable SQLite mirror.
One JSON file per patient in the ally/data/ directory (overridable via ALLY_DATA_DIR),
sealed with a per-patient PBKDF2-HMAC-SHA256 derived key so cross-patient file substitution fails closed.
Uses networkx.readwrite.json_graph for graph serialization.
"""
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import threading
import urllib.parse
from typing import Dict, Any, Optional, Tuple
from pathlib import Path

import networkx as nx
from networkx.readwrite.json_graph import node_link_data, node_link_graph

from prism.engine.memory.graph import Node, Edge, Divergence
from ally.engine.patient_graph import (
    Patient, PatientGraph, Conversation, ConversationMessage,
    HandoffPackage, GraphSnapshot, DebateVerdictRecord, _coerce_label_str,
)
from ally.engine.firewall import PatientFirewall

# Default data directory: ALLY_DATA_DIR env var or ally/data/ relative to project root
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DATA_DIR = os.environ.get("ALLY_DATA_DIR", str(_PROJECT_ROOT / "ally" / "data"))

# Optional Google Cloud Storage durable mirror (enabled when ALLY_GCS_BUCKET is set)
_GCS_LOCK = threading.Lock()
_GCS_CREDS = None
_GCS_SESSION = None
_GCS_LAST_SYNC_COUNT = 0


def _get_gcs_config() -> Tuple[str, str]:
    bucket = os.environ.get("ALLY_GCS_BUCKET", "").strip()
    raw_prefix = os.environ.get("ALLY_GCS_PREFIX", "ally_data").strip().strip("/")
    prefix = f"{raw_prefix}/" if raw_prefix else ""
    return bucket, prefix


def get_persistence_backend_info() -> Dict[str, Any]:
    """Return persistence configuration metadata (for admin diagnostics only)."""
    bucket, prefix = _get_gcs_config()
    return {
        "mode": "gcs+local" if bucket else "local",
        "gcs_bucket": bucket or None,
        "gcs_prefix": prefix if bucket else None,
        "last_gcs_sync_files": _GCS_LAST_SYNC_COUNT,
    }


def _get_gcs_auth_headers() -> Optional[Dict[str, str]]:
    """Obtain a fresh OAuth2 Bearer header via Application Default Credentials."""
    global _GCS_CREDS, _GCS_SESSION
    try:
        import google.auth
        from google.auth.transport.requests import Request as GoogleAuthRequest
        import requests
    except Exception as e:
        print(f"[WARN] GCS auth imports unavailable: {e}")
        return None

    with _GCS_LOCK:
        if _GCS_SESSION is None:
            _GCS_SESSION = requests.Session()
        if _GCS_CREDS is None:
            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_write"])
            _GCS_CREDS = creds
        if not _GCS_CREDS.valid or not _GCS_CREDS.token:
            _GCS_CREDS.refresh(GoogleAuthRequest(session=_GCS_SESSION))
        token = _GCS_CREDS.token
    return {"Authorization": f"Bearer {token}"}


def _gcs_upload_json(filename: str, content: str) -> bool:
    """Upload a JSON file to GCS when ALLY_GCS_BUCKET is configured."""
    bucket, prefix = _get_gcs_config()
    if not bucket:
        return False
    try:
        headers = _get_gcs_auth_headers()
        if not headers:
            return False
        object_name = f"{prefix}{filename}"
        url = (
            f"https://storage.googleapis.com/upload/storage/v1/b/"
            f"{urllib.parse.quote(bucket, safe='')}/o"
            f"?uploadType=media&name={urllib.parse.quote(object_name, safe='')}"
        )
        headers["Content-Type"] = "application/json; charset=utf-8"
        resp = _GCS_SESSION.post(url, headers=headers, data=content.encode("utf-8"), timeout=15)
        if resp.status_code not in (200, 201):
            print(f"[WARN] GCS upload failed for {object_name}: HTTP {resp.status_code} {resp.text[:200]}")
            return False
        return True
    except Exception as e:
        print(f"[WARN] GCS upload exception for {filename}: {e}")
        return False


def _gcs_delete_object(filename: str) -> bool:
    """Delete a JSON object from GCS when ALLY_GCS_BUCKET is configured."""
    bucket, prefix = _get_gcs_config()
    if not bucket:
        return False
    try:
        headers = _get_gcs_auth_headers()
        if not headers:
            return False
        object_name = f"{prefix}{filename}"
        url = (
            f"https://storage.googleapis.com/storage/v1/b/"
            f"{urllib.parse.quote(bucket, safe='')}/o/"
            f"{urllib.parse.quote(object_name, safe='')}"
        )
        resp = _GCS_SESSION.delete(url, headers=headers, timeout=15)
        if resp.status_code not in (200, 204, 404):
            print(f"[WARN] GCS delete failed for {object_name}: HTTP {resp.status_code} {resp.text[:200]}")
            return False
        return True
    except Exception as e:
        print(f"[WARN] GCS delete exception for {filename}: {e}")
        return False


def sync_from_gcs(data_dir: str = DEFAULT_DATA_DIR) -> int:
    """
    Download all persisted JSON objects from GCS into data_dir on startup so
    custom user profiles, graphs, acknowledgements, and feedback survive Cloud Run restarts.
    """
    global _GCS_LAST_SYNC_COUNT
    bucket, prefix = _get_gcs_config()
    if not bucket:
        return 0
    _ensure_dir(data_dir)
    downloaded = 0
    _NON_PATIENT_JSON_FILES = {"tester_acknowledgements.json", "user_feedback.json"}
    try:
        page_token: Optional[str] = None
        while True:
            headers = _get_gcs_auth_headers()
            if not headers:
                break
            params = {"prefix": prefix}
            if page_token:
                params["pageToken"] = page_token
            list_url = (
                f"https://storage.googleapis.com/storage/v1/b/"
                f"{urllib.parse.quote(bucket, safe='')}/o"
            )
            resp = _GCS_SESSION.get(list_url, headers=headers, params=params, timeout=15)
            if resp.status_code != 200:
                print(f"[WARN] GCS list failed for gs://{bucket}/{prefix}: HTTP {resp.status_code} {resp.text[:200]}")
                break
            body = resp.json()
            for item in body.get("items", []):
                obj_name = str(item.get("name") or "")
                if not obj_name.endswith(".json"):
                    continue
                basename = obj_name[len(prefix):] if obj_name.startswith(prefix) else os.path.basename(obj_name)
                if not basename or "/" in basename or basename.startswith("."):
                    continue
                dl_url = (
                    f"https://storage.googleapis.com/storage/v1/b/"
                    f"{urllib.parse.quote(bucket, safe='')}/o/"
                    f"{urllib.parse.quote(obj_name, safe='')}?alt=media"
                )
                dl_resp = _GCS_SESSION.get(dl_url, headers=headers, timeout=15)
                if dl_resp.status_code != 200:
                    print(f"[WARN] GCS download failed for {obj_name}: HTTP {dl_resp.status_code}")
                    continue
                content = dl_resp.text
                target_path = os.path.join(data_dir, basename)
                fd, tmp_path = tempfile.mkstemp(prefix=f".gcs_{basename}_", suffix=".tmp", dir=data_dir)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(content)
                    os.replace(tmp_path, target_path)
                finally:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
                if basename not in _NON_PATIENT_JSON_FILES:
                    patient_id = basename.rsplit(".json", 1)[0]
                    _save_to_sqlite(data_dir, patient_id, content)
                downloaded += 1
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        _GCS_LAST_SYNC_COUNT = downloaded
        print(f"[OK] Synced {downloaded} file(s) from gs://{bucket}/{prefix} into {data_dir}")
    except Exception as e:
        print(f"[WARN] GCS startup sync exception: {e}")
    return downloaded


def _ensure_dir(data_dir: str) -> None:
    """Create the data directory if it doesn't exist."""
    os.makedirs(data_dir, exist_ok=True)


def _derive_patient_key(patient_id: str) -> Tuple[str, bytes]:
    """Derive a per-patient cryptographic HMAC key using PBKDF2-HMAC-SHA256 (M8)."""
    master = os.environ.get("ALLY_MASTER_SECRET", "ally-per-patient-isolation-master-key-v1")
    salt = f"ally-patient-isolation-salt:{patient_id}".encode("utf-8")
    derived = hashlib.pbkdf2_hmac("sha256", master.encode("utf-8"), salt, 50_000)
    key_id = hashlib.sha256(derived).hexdigest()[:12]
    return key_id, derived


def _compute_payload_mac(payload: Dict[str, Any], key: bytes) -> str:
    body = {k: v for k, v in payload.items() if k != "_isolation_seal"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


def _sqlite_path(data_dir: str) -> str:
    return os.path.join(data_dir, "ally_patients.sqlite3")


def _save_to_sqlite(data_dir: str, patient_id: str, serialized_json: str) -> None:
    """Mirror patient state into transactional SQLite database for durable persistence (H11)."""
    db_file = _sqlite_path(data_dir)
    conn = sqlite3.connect(db_file, timeout=10.0)
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS patient_records (
                    patient_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                INSERT INTO patient_records (patient_id, payload_json, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(patient_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (patient_id, serialized_json),
            )
    finally:
        conn.close()


def _load_from_sqlite(data_dir: str, patient_id: str) -> Optional[Dict[str, Any]]:
    db_file = _sqlite_path(data_dir)
    if not os.path.isfile(db_file):
        return None
    conn = sqlite3.connect(db_file, timeout=10.0)
    try:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='patient_records'"
        )
        if not cur.fetchone():
            return None
        row = conn.execute(
            "SELECT payload_json FROM patient_records WHERE patient_id = ?",
            (patient_id,),
        ).fetchone()
        if not row:
            return None
        return json.loads(row[0])
    finally:
        conn.close()


def delete_patient_record(patient_id: str, data_dir: str = DEFAULT_DATA_DIR) -> None:
    """Remove persisted JSON and SQLite records when a patient is deleted."""
    file_path = os.path.join(data_dir, f"{patient_id}.json")
    if os.path.isfile(file_path):
        os.remove(file_path)
    db_file = _sqlite_path(data_dir)
    if os.path.isfile(db_file):
        conn = sqlite3.connect(db_file, timeout=10.0)
        try:
            with conn:
                conn.execute("DELETE FROM patient_records WHERE patient_id = ?", (patient_id,))
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    _gcs_delete_object(f"{patient_id}.json")


def _sanitize_for_json(obj):
    """Recursively convert any Pydantic models to dicts for JSON serialization."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    elif isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple)):
        return [_sanitize_for_json(item) for item in obj]
    return obj


# ── Save a single patient ───────────────────────────────────────────

def save_patient(patient_graph: PatientGraph, data_dir: str = DEFAULT_DATA_DIR) -> str:
    """
    Save one patient's full state atomically to {patient_id}.json and mirror to SQLite.
    Returns the path to the written file.
    """
    _ensure_dir(data_dir)

    # Serialize the NetworkX graph via node_link_data then sanitize all Pydantic objects
    graph_data = _sanitize_for_json(node_link_data(patient_graph._graph))

    # Serialize positions
    positions = {
        nid: {"x": pos[0], "y": pos[1]}
        for nid, pos in patient_graph._positions.items()
    }

    # Serialize divergences from the inherited TemporalGraph
    divergences = {
        div_id: div.model_dump()
        for div_id, div in patient_graph._divergences.items()
    }

    patient_id = patient_graph.patient.id
    payload: Dict[str, Any] = {
        "patient": patient_graph.patient.model_dump(),
        "graph_version": getattr(patient_graph, "graph_version", 1),
        "graph_nx": graph_data,
        "positions": positions,
        "display": dict(patient_graph._display),
        "divergences": divergences,
        "conversations": [c.model_dump() for c in patient_graph.conversations],
        "snapshots": [s.model_dump() for s in patient_graph.snapshots],
        "handoffs": [h.model_dump() for h in patient_graph.handoffs],
        "debates": [d.model_dump() for d in getattr(patient_graph, "debates", [])],
    }

    key_id, patient_key = _derive_patient_key(patient_id)
    payload["_isolation_seal"] = {
        "patient_id": patient_id,
        "key_id": key_id,
        "algorithm": "PBKDF2-HMAC-SHA256",
        "hmac": _compute_payload_mac(payload, patient_key),
    }

    serialized = json.dumps(payload, indent=2, ensure_ascii=False)
    file_path = os.path.join(data_dir, f"{patient_id}.json")

    # Atomic write via temporary file + os.replace
    fd, tmp_path = tempfile.mkstemp(prefix=f".{patient_id}_", suffix=".tmp", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(serialized)
        os.replace(tmp_path, file_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    _save_to_sqlite(data_dir, patient_id, serialized)
    _gcs_upload_json(f"{patient_id}.json", serialized)
    return file_path


# ── Load a single patient ───────────────────────────────────────────

def load_patient(patient_id: str, data_dir: str = DEFAULT_DATA_DIR) -> Optional[PatientGraph]:
    """
    Load a patient graph from disk: {patient_id}.json (with SQLite fallback).
    Verifies per-patient HMAC isolation seal if present.
    Returns None if the patient record does not exist.
    """
    file_path = os.path.join(data_dir, f"{patient_id}.json")
    payload: Optional[Dict[str, Any]] = None
    if os.path.isfile(file_path):
        with open(file_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    else:
        payload = _load_from_sqlite(data_dir, patient_id)

    if payload is None:
        return None

    seal = payload.get("_isolation_seal")
    if isinstance(seal, dict):
        if seal.get("patient_id") != patient_id:
            raise ValueError(f"Per-patient isolation violation: record sealed for {seal.get('patient_id')}, requested {patient_id}")
        _, patient_key = _derive_patient_key(patient_id)
        expected_mac = _compute_payload_mac(payload, patient_key)
        if not hmac.compare_digest(expected_mac, str(seal.get("hmac", ""))):
            raise ValueError(f"Per-patient HMAC integrity verification failed for {patient_id}")

    # Reconstruct Patient
    patient = Patient(**payload["patient"])
    pg = PatientGraph(patient)

    # Reconstruct the NetworkX graph from saved node_link data
    graph_data = payload["graph_nx"]
    pg._graph = node_link_graph(graph_data, directed=True, multigraph=True)

    # Reconstruct Pydantic Node objects on loaded graph nodes (sanitizing legacy dict labels)
    for node_id in list(pg._graph.nodes):
        node_attrs = pg._graph.nodes[node_id]
        if "data" in node_attrs and isinstance(node_attrs["data"], dict):
            nd = dict(node_attrs["data"])
            props = dict(nd.get("properties") or {})
            if "label" in props:
                props["label"] = _coerce_label_str(props["label"], fallback=node_id)
            nd["properties"] = props
            node_attrs["data"] = Node(**nd)

    # Reconstruct Pydantic Edge objects on loaded graph edges
    for u, v, k, edge_attrs in pg._graph.edges(keys=True, data=True):
        if "data" in edge_attrs and isinstance(edge_attrs["data"], dict):
            edge_attrs["data"] = Edge(**edge_attrs["data"])

    # Restore positions
    pg._positions = {
        nid: (pos["x"], pos["y"])
        for nid, pos in payload.get("positions", {}).items()
    }

    # Restore display metadata
    pg._display = payload.get("display", {})
    for nid, dmeta in pg._display.items():
        if isinstance(dmeta, dict) and "label" in dmeta:
            dmeta["label"] = _coerce_label_str(dmeta["label"], fallback=nid)

    # Restore divergences
    pg._divergences = {
        div_id: Divergence(**div_data)
        for div_id, div_data in payload.get("divergences", {}).items()
    }

    # Restore conversations
    pg.conversations = [
        Conversation(
            id=c["id"],
            patient_id=c["patient_id"],
            label=c.get("label", ""),
            started_at=c.get("started_at", ""),
            status=c.get("status", "active"),
            messages=[ConversationMessage(**m) for m in c.get("messages", [])],
        )
        for c in payload.get("conversations", [])
    ]

    # Restore snapshots
    pg.snapshots = [
        GraphSnapshot(**s)
        for s in payload.get("snapshots", [])
    ]

    # Restore handoffs
    pg.handoffs = [
        HandoffPackage(**h)
        for h in payload.get("handoffs", [])
    ]

    # Restore debate verdicts (M13)
    pg.debates = [
        DebateVerdictRecord(**d)
        for d in payload.get("debates", [])
    ]

    pg.graph_version = int(payload.get("graph_version", 1))
    return pg


# ── Save all patients ───────────────────────────────────────────────

def save_all(firewall: PatientFirewall, data_dir: str = DEFAULT_DATA_DIR) -> int:
    """
    Save all patient graphs in the firewall to disk.
    Returns the number of patients saved.
    """
    count = 0
    for patient_id, patient_graph in firewall.graphs.items():
        save_patient(patient_graph, data_dir)
        count += 1
    return count


# ── Load all patients ───────────────────────────────────────────────

def load_all(data_dir: str = DEFAULT_DATA_DIR) -> Optional[PatientFirewall]:
    """
    Load all patient records from the data directory (JSON or SQLite) into a new PatientFirewall.
    When ALLY_GCS_BUCKET is set, syncs durable JSON objects from GCS into data_dir first.
    Returns None if the data directory doesn't exist or has no patient records.
    """
    sync_from_gcs(data_dir)
    if not os.path.isdir(data_dir):
        return None

    _NON_PATIENT_JSON_FILES = {"tester_acknowledgements.json", "user_feedback.json"}
    patient_ids = [
        f.rsplit(".json", 1)[0]
        for f in os.listdir(data_dir)
        if f.endswith(".json") and not f.startswith(".") and f not in _NON_PATIENT_JSON_FILES
    ]

    if not patient_ids:
        db_file = _sqlite_path(data_dir)
        if os.path.isfile(db_file):
            conn = sqlite3.connect(db_file, timeout=10.0)
            try:
                cur = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='patient_records'"
                )
                if cur.fetchone():
                    rows = conn.execute("SELECT patient_id FROM patient_records").fetchall()
                    patient_ids = [r[0] for r in rows]
            finally:
                conn.close()

    if not patient_ids:
        return None

    firewall = PatientFirewall()

    for patient_id in sorted(set(patient_ids)):
        try:
            pg = load_patient(patient_id, data_dir)
            if pg is not None:
                firewall.register_patient(pg)
        except Exception as e:
            print(f"[WARN] Skipping non-patient or corrupted file {patient_id}: {e}")

    return firewall if firewall.graphs else None


# ── Email-Hash Decoupling, Tester Acknowledgements & User Feedback ──

def hash_user_email(email: str) -> str:
    """Compute a deterministic salted SHA-256 hash of a normalized email address."""
    norm = (email or "").strip().lower()
    master = os.environ.get("ALLY_MASTER_SECRET", "ally-per-patient-isolation-master-key-v1")
    salt = f"ally-email-hash-salt-v1:{master}".encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", norm.encode("utf-8"), salt, 25_000).hex()


def hash_user_password(password: str, email_hash: str) -> str:
    """Compute a salted PBKDF2-HMAC-SHA256 password hash bound to the user's email_hash."""
    raw = (password or "").strip()
    master = os.environ.get("ALLY_MASTER_SECRET", "ally-per-patient-isolation-master-key-v1")
    salt = f"ally-password-salt-v1:{email_hash}:{master}".encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", raw.encode("utf-8"), salt, 50_000).hex()


def save_tester_acknowledgement(record: Dict[str, Any], data_dir: str = DEFAULT_DATA_DIR) -> Dict[str, Any]:
    """
    Persist a decoupled 18+ plain-English demo acknowledgement (containing plaintext email)
    in a separate audit table/file completely decoupled from any patient graph JSON.
    """
    _ensure_dir(data_dir)
    ack_file = os.path.join(data_dir, "tester_acknowledgements.json")
    existing = []
    if os.path.isfile(ack_file):
        try:
            with open(ack_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    existing = loaded
        except Exception:
            existing = []

    existing.append(record)
    serialized_ack = json.dumps(existing, indent=2, ensure_ascii=False)
    with open(ack_file, "w", encoding="utf-8") as f:
        f.write(serialized_ack)
    _gcs_upload_json("tester_acknowledgements.json", serialized_ack)

    db_file = _sqlite_path(data_dir)
    conn = sqlite3.connect(db_file, timeout=10.0)
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tester_acknowledgements (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL,
                    statement TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO tester_acknowledgements (id, name, email, acknowledged, statement, timestamp)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record.get("id", "")),
                    str(record.get("name", "")),
                    str(record.get("email", "")),
                    1 if record.get("acknowledged") else 0,
                    str(record.get("statement", "")),
                    str(record.get("timestamp", "")),
                ),
            )
    finally:
        conn.close()
    return record


def list_tester_acknowledgements(data_dir: str = DEFAULT_DATA_DIR) -> list:
    """Return all decoupled tester acknowledgements from JSON or SQLite."""
    ack_file = os.path.join(data_dir, "tester_acknowledgements.json")
    if os.path.isfile(ack_file):
        try:
            with open(ack_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    return loaded
        except Exception:
            pass
    db_file = _sqlite_path(data_dir)
    if not os.path.isfile(db_file):
        return []
    conn = sqlite3.connect(db_file, timeout=10.0)
    try:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='tester_acknowledgements'"
        )
        if not cur.fetchone():
            return []
        rows = conn.execute(
            "SELECT id, name, email, acknowledged, statement, timestamp FROM tester_acknowledgements ORDER BY timestamp DESC"
        ).fetchall()
        return [
            {
                "id": r[0],
                "name": r[1],
                "email": r[2],
                "acknowledged": bool(r[3]),
                "statement": r[4],
                "timestamp": r[5],
            }
            for r in rows
        ]
    finally:
        conn.close()


def save_user_feedback(record: Dict[str, Any], data_dir: str = DEFAULT_DATA_DIR) -> Dict[str, Any]:
    """Persist a user feedback submission in user_feedback.json and SQLite."""
    _ensure_dir(data_dir)
    fb_file = os.path.join(data_dir, "user_feedback.json")
    existing = []
    if os.path.isfile(fb_file):
        try:
            with open(fb_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    existing = loaded
        except Exception:
            existing = []

    existing.append(record)
    serialized_fb = json.dumps(existing, indent=2, ensure_ascii=False)
    with open(fb_file, "w", encoding="utf-8") as f:
        f.write(serialized_fb)
    _gcs_upload_json("user_feedback.json", serialized_fb)

    db_file = _sqlite_path(data_dir)
    conn = sqlite3.connect(db_file, timeout=10.0)
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_feedback (
                    id TEXT PRIMARY KEY,
                    rating INTEGER NOT NULL,
                    comment TEXT NOT NULL,
                    email TEXT,
                    patient_id TEXT,
                    timestamp TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO user_feedback (id, rating, comment, email, patient_id, timestamp)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record.get("id", "")),
                    int(record.get("rating", 5)),
                    str(record.get("comment", "")),
                    str(record.get("email", "")),
                    str(record.get("patient_id", "")),
                    str(record.get("timestamp", "")),
                ),
            )
    finally:
        conn.close()
    return record


def list_user_feedback(data_dir: str = DEFAULT_DATA_DIR) -> list:
    """Return all user feedback submissions from JSON or SQLite."""
    fb_file = os.path.join(data_dir, "user_feedback.json")
    if os.path.isfile(fb_file):
        try:
            with open(fb_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    return loaded
        except Exception:
            pass
    db_file = _sqlite_path(data_dir)
    if not os.path.isfile(db_file):
        return []
    conn = sqlite3.connect(db_file, timeout=10.0)
    try:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='user_feedback'"
        )
        if not cur.fetchone():
            return []
        rows = conn.execute(
            "SELECT id, rating, comment, email, patient_id, timestamp FROM user_feedback ORDER BY timestamp DESC"
        ).fetchall()
        return [
            {
                "id": r[0],
                "rating": int(r[1]),
                "comment": r[2],
                "email": r[3],
                "patient_id": r[4],
                "timestamp": r[5],
            }
            for r in rows
        ]
    finally:
        conn.close()
