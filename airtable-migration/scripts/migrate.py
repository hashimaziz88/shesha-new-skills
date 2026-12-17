#!/usr/bin/env python3
"""
Phase 3 & 4: Execute Airtable → Shesha migration and generate balancing report.

Passes:
  Pre-flight – read the backend's entity classes (see schema_tools.py) and/or probe the
               API, adapt entity-map.json to the backend that is running, and report any
               table, property or link table the backend does not have
  Pass 1     – Insert all records with simple fields + direct FK refs (Airtable ID → Shesha ID map)
  Pass 1b    – Set FK links whose target was created after the record itself (self-references)
  Pass 2     – Create junction entity records for M:M relationships
  Pass 3     – Export Airtable record comments (they have no place in Shesha yet)
  Pass 4     – Upload Airtable attachments to Shesha as stored files on the same record

Reconcile mode (--reconcile):
  Updates already-migrated records with the current field mapping (including the
  generated Name), and creates any M:M links that are still missing.

State is stored in migration-state/ for restartability:
  id-map.json             – Airtable record ID → Shesha GUID (skip already-inserted records)
  junction-map.json       – M:M links already created (re-runs never duplicate a link)
  skipped-records.json    – Airtable records skipped on purpose (empty rows)
  attachment-map.json     – Airtable attachment ID → Shesha stored file ID (no duplicate uploads)
  A --dry-run never writes these files.
  {base-name}/
    balancing-report.md   – counts, errors, data warnings, lossy mappings, comments
    errors.json / warnings.json / comments.json / comments.md

Run: python migrate.py [--config migration.config.json] [--map path/to/entity-map.json]
                       [--dry-run] [--table TABLE] [--reconcile] [--keep-empty-rows]

Zero Data Loss Policy:
  Every field mapped in entity-map.json MUST reach Shesha. Anything that cannot — an
  option with no mapping, an option merged with others, truncated text, a dropped
  link, a table/property/link table the backend lacks, a comment — is listed in the
  balancing report instead of being dropped silently.
"""
from __future__ import annotations  # "str | None" hints on Python 3.9 (macOS default)

import json, sys, os, re, time, argparse
from pathlib import Path
from datetime import datetime
from collections import Counter

# Force UTF-8 output on Windows
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    import requests
except ImportError:
    sys.exit("ERROR: 'requests' not installed. Run: pip install requests")

sys.path.insert(0, str(Path(__file__).parent))
import schema_tools as st

# ── CLI args ──────────────────────────────────────────────────────────────────
parser = argparse.ArgumentParser()
parser.add_argument("--config",    default="migration.config.json")
parser.add_argument("--map",       default=None)
parser.add_argument("--dry-run",   action="store_true", help="Fetch+transform but don't POST to Shesha")
parser.add_argument("--table",     default=None, help="Migrate only one table (for debugging)")
parser.add_argument("--reconcile", action="store_true",
                    help="Update already-migrated records with the current mapping and add missing links")
parser.add_argument("--keep-empty-rows", action="store_true",
                    help="Also migrate Airtable rows that have no field values (skipped by default)")
parser.add_argument("--no-comments", action="store_true", help="Don't export Airtable record comments")
parser.add_argument("--no-attachments", action="store_true", help="Don't upload Airtable attachments to Shesha")
parser.add_argument("--report-dir", default=None,
                    help="Override the output folder for reports (default: migration-state/{base-name}/)")
args = parser.parse_args()

cfg     = json.load(open(args.config))
PAT     = cfg["airtable_pat"]
BASE    = cfg["airtable_base_id"]
SH_URL  = cfg["shesha_url"].rstrip("/")
SH_USER = cfg.get("shesha_username", "")
SH_PASS = cfg.get("shesha_password", "")
MOD     = cfg.get("module_namespace", "Shesha.RequirementsStudio")

script_dir = Path(__file__).parent
map_path   = Path(args.map) if args.map else script_dir.parent / "references" / "entity-map.json"
enum_path  = script_dir.parent / "references" / "enum-map.json"

entity_map_raw = json.load(open(map_path))
enum_map       = json.load(open(enum_path))
entity_map     = entity_map_raw          # replaced by the adapted map in main()
schema         = None                    # backend entity classes, if found

os.makedirs("migration-state", exist_ok=True)

ID_MAP_PATH       = "migration-state/id-map.json"
JUNCTION_MAP_PATH = "migration-state/junction-map.json"
SKIPPED_PATH      = "migration-state/skipped-records.json"
ATTACH_MAP_PATH   = "migration-state/attachment-map.json"
id_map       = json.load(open(ID_MAP_PATH)) if os.path.exists(ID_MAP_PATH) else {}
# Junctions already created, keyed "Junction|thisId|otherId", so re-runs and
# reconcile never create the same link twice.
junction_map = json.load(open(JUNCTION_MAP_PATH)) if os.path.exists(JUNCTION_MAP_PATH) else {}
skipped      = json.load(open(SKIPPED_PATH)) if os.path.exists(SKIPPED_PATH) else {}
attach_map   = json.load(open(ATTACH_MAP_PATH)) if os.path.exists(ATTACH_MAP_PATH) else {}
attach_counts = Counter()   # uploaded / existing / failed / would_upload

errors   = []   # {table, at_id, entity, message}
warnings = []   # data that did not reach Shesha but did not fail a record
counts   = {}   # {table: {source, inserted, skipped, failed, updated, empty, junctions}}
pending_fks = []  # FK links whose target did not exist yet in pass 1 (resolved in pass 1b)
created_this_run = set()  # Airtable record IDs inserted during this run
schema_notes, schema_problems = [], []
value_use = Counter()   # (table, field, enum_ref, airtable option) -> records
comment_counts = {}     # at_id -> commentCount (from list records metadata)
record_labels  = {}     # at_id -> (table, label) for the comments export
comments_out   = []

REQUEST_TIMEOUT = 60

def save_json(path, data):
    # A dry run creates fake IDs: never persist state, or the next live run
    # would treat every record as already migrated.
    if args.dry_run:
        return
    with open(path, "w") as f:
        json.dump(data, f, indent=2)

def save_id_map():       save_json(ID_MAP_PATH, id_map)
def save_junction_map(): save_json(JUNCTION_MAP_PATH, junction_map)
def save_skipped():      save_json(SKIPPED_PATH, skipped)
def save_attach_map():   save_json(ATTACH_MAP_PATH, attach_map)

def warn(table: str, at_id: str, field: str, message: str):
    warnings.append({"table": table, "at_id": at_id, "field": field, "message": message})

# ── Airtable helpers ──────────────────────────────────────────────────────────
AT_HDRS = {"Authorization": f"Bearer {PAT}"}

at_session = requests.Session()   # reuses one connection to Airtable for every request

def at_get(url: str, params: dict | None = None):
    """GET from Airtable. Waits and retries when rate-limited (HTTP 429), and when the
    connection times out or drops (a slow network should not stop the whole migration)."""
    r = None
    for attempt in range(6):
        try:
            r = at_session.get(url, headers=AT_HDRS, params=params, timeout=REQUEST_TIMEOUT)
        except (requests.Timeout, requests.ConnectionError) as e:
            wait = 5 * (attempt + 1)
            print(f"    Airtable did not answer ({type(e).__name__}), retrying in {wait} s...")
            time.sleep(wait)
            continue
        if r.status_code != 429:
            return r
        print("    Airtable rate limit reached, waiting 30 s...")
        time.sleep(30)
    if r is None:
        raise SystemExit("Airtable could not be reached after 6 tries - check the internet "
                         "connection and run the migration again (it carries on where it stopped).")
    return r

def at_fetch_all(table_id_or_name: str) -> list:
    """Fetch all records from an Airtable table (handles pagination).
    Also asks for each record's comment count so comments can be exported."""
    records = []
    params  = {"pageSize": 100, "recordMetadata[]": "commentCount"}
    while True:
        r = at_get(f"https://api.airtable.com/v0/{BASE}/{requests.utils.quote(table_id_or_name)}",
                   params=params)
        r.raise_for_status()
        data = r.json()
        records.extend(data.get("records", []))
        offset = data.get("offset")
        if not offset:
            break
        params["offset"] = offset
        time.sleep(0.25)  # Airtable rate limit: 5 req/sec
    return records

def at_schema() -> dict:
    r = at_get(f"https://api.airtable.com/v0/meta/bases/{BASE}/tables")
    r.raise_for_status()
    return {t["name"]: t for t in r.json()["tables"]}

def at_fetch_comments(table: str, at_id: str):
    """List a record's comments. Returns None when the token lacks data.recordComments:read."""
    out, params = [], {"pageSize": 100}
    while True:
        r = at_get(f"https://api.airtable.com/v0/{BASE}/{requests.utils.quote(table)}/{at_id}/comments",
                   params=params)
        if r.status_code in (401, 403):
            return None
        if not r.ok:
            return out
        data = r.json()
        out.extend(data.get("comments", []))
        if not data.get("offset"):
            return out
        params["offset"] = data["offset"]
        time.sleep(0.25)

# ── Shesha helpers ────────────────────────────────────────────────────────────
sh_session = requests.Session()
sh_token   = None

def sh_login():
    global sh_token
    r = sh_session.post(f"{SH_URL}/api/TokenAuth/Authenticate",
                        json={"userNameOrEmailAddress": SH_USER, "password": SH_PASS},
                        timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    sh_token = r.json()["result"]["accessToken"]
    sh_session.headers.update({"Authorization": f"Bearer {sh_token}"})
    print("Authenticated to Shesha")

def sh_entity_available(entity: str) -> bool | None:
    """True/False if the backend has a CRUD endpoint for this entity; None if unknown."""
    try:
        r = sh_session.get(f"{SH_URL}/api/dynamic/{MOD}/{entity}/Crud/GetAll",
                           params={"maxResultCount": 1}, timeout=REQUEST_TIMEOUT)
    except requests.RequestException:
        return None
    if r.status_code == 404:
        return False
    return True if r.ok else None

def sh_fetch_links(junction: str, j_this: str, j_other: str) -> list | None:
    """All rows of a junction entity as (this_id, other_id, row_id); None if unreadable."""
    rows, skip = [], 0
    while True:
        try:
            r = sh_session.get(f"{SH_URL}/api/dynamic/{MOD}/{junction}/Crud/GetAll",
                               params={"maxResultCount": 1000, "skipCount": skip,
                                       "properties": f"id {j_this} {{ id }} {j_other} {{ id }}"},
                               timeout=REQUEST_TIMEOUT)
        except requests.RequestException:
            return None
        if not r.ok or not r.json().get("success", True):
            return None
        result = r.json().get("result", {})
        batch = result.get("items", [])
        for it in batch:
            a, b = (it.get(j_this) or {}), (it.get(j_other) or {})
            if isinstance(a, dict) and isinstance(b, dict) and a.get("id") and b.get("id"):
                rows.append((a["id"], b["id"], it.get("id")))
        skip += len(batch)
        if not batch or skip >= result.get("totalCount", skip):
            return rows

def sh_create(entity: str, payload: dict, ctx: dict | None = None) -> str | None:
    """POST to Shesha CRUD Create. Returns the new Shesha ID."""
    if args.dry_run:
        print(f"  [DRY-RUN] Would create {entity}: {list(payload.keys())}")
        return f"dry-run-{entity}-{id(payload)}"
    r = sh_session.post(f"{SH_URL}/api/dynamic/{MOD}/{entity}/Crud/Create", json=payload,
                        timeout=REQUEST_TIMEOUT)
    if r.ok:
        data = r.json()
        if data.get("success"):
            return data.get("result", {}).get("id")
        errors.append({**(ctx or {}), "entity": entity, "message": data.get("error", {}).get("message", "Unknown"), "payload": str(payload)[:200]})
    else:
        errors.append({**(ctx or {}), "entity": entity, "status": r.status_code, "message": r.text[:300], "payload": str(payload)[:200]})
    return None

def sh_update(entity: str, shesha_id: str, payload: dict, ctx: dict | None = None) -> bool:
    """PUT to Shesha CRUD Update."""
    if args.dry_run:
        print(f"  [DRY-RUN] Would update {entity} {shesha_id}: {list(payload.keys())}")
        return True
    payload["id"] = shesha_id
    r = sh_session.put(f"{SH_URL}/api/dynamic/{MOD}/{entity}/Crud/Update", json=payload,
                       timeout=REQUEST_TIMEOUT)
    if r.ok and r.json().get("success"):
        return True
    errors.append({**(ctx or {}), "entity": entity, "id": shesha_id, "message": r.text[:300]})
    return False

# ── Field transformation ──────────────────────────────────────────────────────
LOSSY = st.lossy_groups(enum_map)   # recomputed in main() once enum_map is fitted to the backend

def resolve_enum(value: str | None, enum_ref: str) -> int | None:
    if value is None:
        return None
    mapping = enum_map.get(enum_ref, {})
    return mapping.get(value)

def prop_max(entity: str, prop: str, default: int | None = None) -> int | None:
    if schema and entity in schema and prop in schema[entity]:
        return schema[entity][prop]["max"] or default
    return default

def fit(text: str, max_len: int | None, table: str, at_id: str, field: str) -> str:
    if text and max_len and len(text) > max_len:
        warn(table, at_id, field, f"Text truncated from {len(text)} to {max_len} characters")
        return text[:max_len]
    return text

def transform_simple_fields(at_fields: dict, tdef: dict, table: str = "", at_id: str = "") -> dict:
    """Build Shesha payload from simple (non-link) Airtable fields.
    Anything that cannot be carried across (unmapped option, truncated text) is
    recorded with warn() instead of being dropped silently."""
    payload = {}
    for at_name, fdef in tdef.get("fields", {}).items():
        val = at_fields.get(at_name)
        if val is None:
            continue
        t = fdef["type"]
        if t == "text":
            text = st.field_text(val) if val else None
            payload[fdef["shesha"]] = fit(text, fdef.get("max_length"), table, at_id, at_name)
        elif t == "number":
            payload[fdef["shesha"]] = val
        elif t == "bool":
            payload[fdef["shesha"]] = bool(val)
        elif t == "date":
            payload[fdef["shesha"]] = val[:10] if val else None
        elif t == "enum":
            ref = fdef["enum_ref"]
            value_use[(table, at_name, ref, val)] += 1
            int_val = resolve_enum(val, ref)
            if int_val is not None:
                payload[fdef["shesha"]] = int_val
            elif val in enum_map.get(ref, {}):
                warn(table, at_id, at_name, f"Option '{val}' is mapped to empty in enum-map['{ref}'] — left empty")
            else:
                warn(table, at_id, at_name, f"Option '{val}' has no mapping in enum-map['{ref}'] — left empty")
        elif t == "multiselect_enum":
            # Airtable multi-select is a list of strings; combine into a bitmask
            items = val if isinstance(val, list) else [val]
            mapping = enum_map.get(fdef.get("enum_ref", ""), {})
            bitmask = 0
            for item in items:
                item_val = mapping.get(item)
                if item_val is not None:
                    bitmask |= item_val
                else:
                    warn(table, at_id, at_name, f"Option '{item}' has no mapping in enum-map['{fdef.get('enum_ref', '')}'] — left out")
            if bitmask > 0:
                payload[fdef["shesha"]] = bitmask
        elif t == "person":
            # Airtable collaborator field: {"id", "email", "name"} (or a list of them)
            first = (val[0] if isinstance(val, list) and val else val) or {}
            email = (first.get("email") or "") if isinstance(first, dict) else ""
            pname = (first.get("name") or "") if isinstance(first, dict) else str(first)
            pid = persons.get(email.strip().lower()) or persons.get(pname.strip().lower())
            if pid:
                payload[fdef["shesha"]] = {"id": pid}
                person_resolved.add((table, at_id, at_name))
            else:
                warn(table, at_id, at_name, f"'{pname or email}' has no Requirements Studio account - "
                     f"kept as text in notes (run import-users.py before the migration to link it)")
        elif t == "multiselect_text":
            # Airtable multipleSelects is a list of strings; join as comma-separated
            items = val if isinstance(val, list) else [val]
            joined = ", ".join(str(i) for i in items if i)
            if joined:
                payload[fdef["shesha"]] = fit(joined, fdef.get("max_length") or 500, table, at_id, at_name)
    return payload

def apply_fold_fields(payload: dict, at_fields: dict, tdef: dict, table: str, at_id: str) -> bool:
    """Fields with no property of their own (e.g. Owner on Views) are kept as labelled
    lines ("Owner: Melissa Ndlovu") appended to a text property. Returns True if any."""
    lines = {}
    for at_name, target in tdef.get("fold_fields", {}).items():
        if (table, at_id, at_name) in person_resolved:
            continue   # already stored as a real person link
        text = st.field_text(at_fields.get(at_name))
        if text:
            lines.setdefault(target, []).append(f"{at_name}: {text}")
    for target, ls in lines.items():
        existing = payload.get(target) or ""
        combined = (existing + "\n\n" if existing else "") + "\n".join(ls)
        payload[target] = fit(combined, prop_max(tdef["entity"], target), table, at_id, target)
    return bool(lines)

def build_name(at_fields: dict, tdef: dict, payload: dict) -> str | None:
    """Name for entities that have one. Uses the mapped Name, else name_field (e.g. the
    requirement text), prefixed with name_prefix_field (e.g. Airtable's Num)."""
    entity = tdef["entity"]
    has_name = (any(f.get("shesha") == "name" for f in tdef.get("fields", {}).values())
                or tdef.get("name_field")
                or (schema is not None and "name" in schema.get(entity, {})))
    if not has_name:
        return None
    base = payload.get("name")
    if not base:
        nf = tdef.get("name_field")
        base = (st.field_text(at_fields.get(nf)) if nf else "") or st.field_text(at_fields.get("Name"))
    if entity == "ProjectsDefinition" and not base:
        base = payload.get("projectCode", "")
    base = " ".join(str(base or "").split())     # one line
    pf = tdef.get("name_prefix_field")
    prefix = st.field_text(at_fields.get(pf)) if pf else ""
    name = f"{prefix} - {base}" if prefix and base else (prefix or base or f"[Unnamed {entity}]")
    return name[:prop_max(entity, "name", 200)]

def resolve_fk(at_record_ids: list) -> str | None:
    """Resolve the first Airtable record ID link to a Shesha GUID."""
    if not at_record_ids:
        return None
    return id_map.get(at_record_ids[0])

def transform_fk_fields(at_fields: dict, tdef: dict, table: str = "", at_id: str = "") -> dict:
    """Add FK reference objects to payload.
    - More than one link where Shesha holds one: the first is kept and a warning recorded.
    - Target not migrated yet (e.g. a self-reference such as Menu.Parent, or a table
      later in migration_order): queued in pending_fks and retried after pass 1."""
    payload = {}
    for at_name, fkdef in tdef.get("fk_fields", {}).items():
        links = at_fields.get(at_name)
        if not links:
            continue
        if len(links) > 1:
            warn(table, at_id, at_name,
                 f"{len(links)} links in Airtable but '{fkdef['shesha']}' holds one — only the first was kept")
        shesha_id = resolve_fk(links)
        if shesha_id:
            payload[fkdef["shesha"]] = {"id": shesha_id}
        else:
            pending_fks.append({"table": table, "entity": tdef["entity"], "at_id": at_id,
                                "field": at_name, "shesha": fkdef["shesha"], "target_at_id": links[0]})
    return payload

# People (Shesha Person records), used for Airtable collaborator fields like Owner
persons: dict = {}            # lower-case email / full name -> Person id
person_resolved: set = set()  # (table, at_id, field) set as a real person link

def load_persons():
    """Reads every Person once (read-only). Accounts made by import-users.py appear here."""
    persons.clear()
    try:
        r = sh_session.get(f"{SH_URL}/api/dynamic/Shesha/Person/Crud/GetAll",
                           params={"maxResultCount": 5000,
                                   "properties": "id fullName firstName lastName emailAddress1"},
                           timeout=REQUEST_TIMEOUT)
        items = (r.json().get("result") or {}).get("items", []) if r.ok else []
    except (requests.RequestException, ValueError):
        items = []
    for p in items:
        full = f"{p.get('firstName') or ''} {p.get('lastName') or ''}".strip()
        for key in (p.get("emailAddress1"), p.get("fullName"), full):
            if key:
                persons.setdefault(key.strip().lower(), p.get("id"))
    print(f"  People found in Requirements Studio: {len(items)}")

# ── Main migration ────────────────────────────────────────────────────────────
def migrate_table(table_name: str, tdef: dict, base_project_id: str, at_records: list):
    entity   = tdef["entity"]
    tcount   = {"source": len(at_records), "inserted": 0, "skipped": 0, "failed": 0,
                "updated": 0, "empty": 0}

    for rec in at_records:
        at_id     = rec["id"]
        at_fields = {k.strip(): v for k, v in rec.get("fields", {}).items()}
        if rec.get("commentCount"):
            comment_counts[at_id] = rec["commentCount"]
        record_labels[at_id] = (table_name, st.field_text(
            at_fields.get(tdef.get("name_field") or "Name") or at_fields.get("Name") or at_id)[:80])

        already_migrated = at_id in id_map

        if already_migrated and not args.reconcile:
            tcount["skipped"] += 1
            continue

        # Build payload
        payload = transform_simple_fields(at_fields, tdef, table_name, at_id)
        has_values = any(v not in (None, "", False) for v in payload.values())
        has_values = apply_fold_fields(payload, at_fields, tdef, table_name, at_id) or has_values

        # Empty Airtable rows (no field values at all) become junk records — skip them
        if not already_migrated and not has_values and not args.keep_empty_rows:
            skipped[at_id] = {"table": table_name, "reason": "empty row"}
            warn(table_name, at_id, "*", "Empty Airtable row (no field values) — not migrated")
            tcount["empty"] += 1
            continue

        payload.update(transform_fk_fields(at_fields, tdef, table_name, at_id))
        name = build_name(at_fields, tdef, payload)
        if name:
            payload["name"] = name
        ctx = {"table": table_name, "at_id": at_id}

        if already_migrated and args.reconcile:
            # UPDATE existing record with current field set
            shesha_id = id_map[at_id]
            if sh_update(entity, shesha_id, payload, ctx):
                tcount["updated"] += 1
            else:
                tcount["failed"] += 1
            continue

        # New record — CREATE
        if not tdef.get("no_base_project"):
            payload["baseProject"] = {"id": base_project_id}

        shesha_id = sh_create(entity, payload, ctx)
        if shesha_id:
            id_map[at_id] = shesha_id
            created_this_run.add(at_id)
            tcount["inserted"] += 1
        else:
            tcount["failed"] += 1

    save_id_map()
    save_skipped()
    updated_note = f", {tcount['updated']} updated" if args.reconcile else ""
    empty_note   = f", {tcount['empty']} empty rows skipped" if tcount["empty"] else ""
    print(f"  {table_name} → {entity}: {tcount['inserted']} inserted, {tcount['skipped']} skipped, "
          f"{tcount['failed']} failed{updated_note}{empty_note} (of {tcount['source']} source records)")
    return tcount

def resolve_pending_fks():
    """Pass 1b: set FK links whose target record only existed after the record itself
    was created (self-references, or tables later in migration_order)."""
    resolved = 0
    for p in pending_fks:
        this_sh  = id_map.get(p["at_id"])
        other_sh = id_map.get(p["target_at_id"])
        if this_sh and other_sh:
            if sh_update(p["entity"], this_sh, {p["shesha"]: {"id": other_sh}},
                         {"table": p["table"], "at_id": p["at_id"]}):
                resolved += 1
        elif this_sh:
            why = "was an empty row" if p["target_at_id"] in skipped else "was not migrated"
            warn(p["table"], p["at_id"], p["field"], f"Linked record {p['target_at_id']} {why} — link not set")
    if pending_fks:
        print(f"  {resolved} of {len(pending_fks)} deferred links set")

def rebuild_junction_map(order: list) -> bool:
    """id-map.json exists but junction-map.json doesn't (a run made before the ledger existed):
    read the links that already exist in Shesha so pass 2 can add only missing ones."""
    reverse = {v: k for k, v in id_map.items()}
    rebuilt = 0
    for table_name in order:
        for mm in entity_map["tables"].get(table_name, {}).get("mm_fields", {}).values():
            rows = sh_fetch_links(mm["junction"], mm["j_this"], mm["j_other"])
            if rows is None:
                return False
            for this_id, other_id, row_id in rows:
                a, b = reverse.get(this_id), reverse.get(other_id)
                if a and b:
                    junction_map[f"{mm['junction']}|{a}|{b}"] = row_id
                    rebuilt += 1
    save_junction_map()
    print(f"  Rebuilt junction-map.json from Shesha: {rebuilt} existing links")
    return True

def migrate_junctions(table_name: str, tdef: dict, at_records: list, legacy_state: bool):
    """Pass 2: create junction entity records for M:M fields.
    Every created link is recorded in junction-map.json, so re-runs and --reconcile
    create only links that are missing — never duplicates.
    legacy_state: id-map.json predates junction-map.json and it could not be rebuilt
    from Shesha, so only records created in this run get links (and a warning says so).
    """
    j_counts = {}
    for at_name, mmdef in tdef.get("mm_fields", {}).items():
        junction   = mmdef["junction"]
        j_this_key = mmdef["j_this"]
        j_other_key= mmdef["j_other"]
        inserted = failed = existing = 0
        missing_targets = Counter()

        for rec in at_records:
            at_id   = rec["id"]
            this_sh = id_map.get(at_id)
            if not this_sh:
                continue
            if legacy_state and at_id not in created_this_run:
                continue
            linked_ids = {k.strip(): v for k, v in rec.get("fields", {}).items()}.get(at_name, [])
            for linked_at_id in linked_ids:
                key = f"{junction}|{at_id}|{linked_at_id}"
                if key in junction_map:
                    existing += 1
                    continue
                other_sh = id_map.get(linked_at_id)
                if not other_sh:
                    why = "was an empty row" if linked_at_id in skipped else "was not migrated"
                    missing_targets[why] += 1
                    warn(table_name, at_id, at_name, f"Linked record {linked_at_id} {why} — link not created")
                    continue
                junc_payload = {
                    j_this_key:  {"id": this_sh},
                    j_other_key: {"id": other_sh}
                }
                sh_id = sh_create(junction, junc_payload, {"table": table_name, "at_id": at_id})
                if sh_id:
                    junction_map[key] = sh_id
                    inserted += 1
                else:
                    failed += 1
        save_junction_map()

        j_counts[at_name] = {"inserted": inserted, "failed": failed, "existing": existing,
                             "target_missing": sum(missing_targets.values())}
        if inserted or failed or missing_targets:
            extra = f", {sum(missing_targets.values())} target not migrated" if missing_targets else ""
            print(f"    {table_name}.{at_name} → {junction}: {inserted} links created, {failed} failed{extra}")

    return j_counts

def export_comments(all_records: dict):
    """Pass 3: Airtable record comments have no place in Shesha yet — export them so they
    are kept, and list them in the report."""
    with_comments = [(t, r["id"]) for t, recs in all_records.items() for r in recs if r.get("commentCount")]
    if not with_comments:
        print("  No Airtable comments in this base")
        return
    for table, at_id in with_comments:
        cs = at_fetch_comments(table, at_id)
        if cs is None:
            warn(table, "*", "comments",
                 f"{len(with_comments)} records have comments, but the Airtable token lacks the "
                 f"data.recordComments:read scope — comments not exported")
            print("  Token lacks data.recordComments:read — comments not exported")
            return
        for c in sorted(cs, key=lambda c: c.get("createdTime", "")):
            comments_out.append({"table": table, "at_id": at_id, "record": record_labels.get(at_id, (table, at_id))[1],
                                 "shesha_id": id_map.get(at_id), "author": st.field_text(c.get("author")),
                                 "created": c.get("createdTime", "")[:16].replace("T", " "),
                                 "text": c.get("text", "")})
        warn(table, at_id, "comments", f"{len(cs)} comment(s) exported to comments.md — not stored in Shesha")
    print(f"  {len(comments_out)} comments on {len(with_comments)} records exported")

def upload_attachments(all_records: dict, at_schema_map: dict):
    """Pass 4: Airtable attachment fields → Shesha stored files owned by the migrated record
    (visible wherever the record's form shows a file list). attachment-map.json prevents
    duplicate uploads on re-runs. Airtable's download links expire after a few hours, so
    this runs on the records fetched at the start of this run."""
    for table_name, recs in all_records.items():
        tdef = entity_map["tables"].get(table_name)
        at_t = at_schema_map.get(table_name)
        if not tdef or not at_t:
            continue
        att_fields = [f["name"].strip() for f in at_t["fields"] if f["type"] == "multipleAttachments"]
        if not att_fields:
            continue
        entity = tdef["entity"]
        full_name = st.entity_full_name(schema, entity, f"{MOD}.Domain")
        for rec in recs:
            sh_id = id_map.get(rec["id"])
            fields = {k.strip(): v for k, v in rec.get("fields", {}).items()}
            for fname in att_fields:
                for att in fields.get(fname) or []:
                    att_id = att.get("id")
                    if att_id in attach_map:
                        attach_counts["existing"] += 1
                        continue
                    if not sh_id:
                        continue
                    if args.dry_run:
                        attach_counts["would_upload"] += 1
                        continue
                    ok = False
                    try:
                        dl = requests.get(att["url"], timeout=REQUEST_TIMEOUT)
                        if dl.ok:
                            r = sh_session.post(
                                f"{SH_URL}/api/StoredFile/Upload",
                                files={"file": (att.get("filename", "file"), dl.content,
                                                att.get("type") or "application/octet-stream")},
                                data={"ownerId": sh_id, "ownerType.entityType": full_name,
                                      "ownerType.module": MOD, "ownerType.name": entity},
                                timeout=REQUEST_TIMEOUT * 5)
                            if r.ok and r.json().get("success", True):
                                attach_map[att_id] = (r.json().get("result") or {}).get("id") or "uploaded"
                                ok = True
                            else:
                                errors.append({"table": table_name, "at_id": rec["id"], "entity": "StoredFile",
                                               "status": r.status_code, "message": r.text[:300],
                                               "payload": att.get("filename", "")})
                        else:
                            warn(table_name, rec["id"], fname, f"Attachment '{att.get('filename')}' could not be "
                                 f"downloaded from Airtable (HTTP {dl.status_code}) — not uploaded")
                    except requests.RequestException as e:
                        warn(table_name, rec["id"], fname, f"Attachment '{att.get('filename')}' failed: {e}")
                    attach_counts["uploaded" if ok else "failed"] += 1
            save_attach_map()
    c = attach_counts
    if args.dry_run:
        print(f"  Would upload {c['would_upload']} attachments ({c['existing']} already uploaded)")
    else:
        print(f"  {c['uploaded']} attachments uploaded, {c['existing']} already uploaded, {c['failed']} failed")

# ── Entry point ───────────────────────────────────────────────────────────────
def main():
    global entity_map, schema, enum_map, LOSSY

    logged_in = False
    if args.dry_run:
        print("DRY RUN — nothing is written to Shesha or to migration-state/*.json")
        if SH_USER and SH_PASS:
            try:
                sh_login(); logged_in = True
            except Exception as e:
                print(f"  (Shesha login failed — pre-flight API checks skipped: {e})")
    else:
        sh_login(); logged_in = True

    if logged_in:
        load_persons()

    # ── Pre-flight: fit the entity map to the backend that is running ─────────
    print("\n── Pre-flight: checking the entity map against the backend ──")
    schema = st.load_domain_schema(cfg, cfg.get("project_root", "."))
    entity_map, notes, problems = st.adapt_entity_map(entity_map_raw, schema)
    enum_map, enum_notes = st.adapt_enum_map(enum_map, entity_map, schema)
    LOSSY = st.lossy_groups(enum_map)
    notes += enum_notes
    if schema:
        print(f"  Read {len(schema)} entity classes from the backend source")
    else:
        print("  Backend source not found (set \"domain_dir\" in the config) — using the API only")
    if logged_in:
        unavailable = set()
        for tname, td in entity_map["tables"].items():
            for ent in [td["entity"]] + [mm["junction"] for mm in td.get("mm_fields", {}).values()]:
                if ent not in unavailable and sh_entity_available(ent) is False:
                    unavailable.add(ent)
        projects = entity_map["tables"].get("Projects")
        if projects and projects["entity"] in unavailable and not projects.get("no_base_project"):
            notes.append(st.apply_projects_fallback(entity_map, schema))
            unavailable.discard(projects["entity"])
        for tname, td in entity_map["tables"].items():
            if td["entity"] in unavailable:
                problems.append({"table": tname, "field": "*", "message":
                                 f"Entity '{td['entity']}' has no API in this backend (404) — table not migrated"})
            for at_name, mm in list(td.get("mm_fields", {}).items()):
                if mm["junction"] in unavailable:
                    problems.append({"table": tname, "field": at_name, "message":
                                     f"Link table '{mm['junction']}' has no API in this backend (404) — links not migrated"})
                    del td["mm_fields"][at_name]
    schema_notes.extend(n for n in notes if n)
    schema_problems.extend(problems)
    for n in schema_notes:
        print(f"  • {n}")
    for p in schema_problems:
        print(f"  ⚠️ {p['table']}.{p['field']}: {p['message']}")
    unavailable_tables = {p["table"] for p in schema_problems if p["field"] == "*"}

    # id-map.json from a run made before junction-map.json existed: its links may already
    # exist in Shesha, so pass 2 must not recreate them.
    legacy_state = bool(id_map) and not os.path.exists(JUNCTION_MAP_PATH)

    at_schema_map = at_schema()

    base_resp = at_get(f"https://api.airtable.com/v0/meta/bases/{BASE}")
    base_name = base_resp.json().get("name", BASE) if base_resp.ok else BASE
    bp_at_key = f"BASE_{BASE}"

    if bp_at_key not in id_map:
        print(f"\nCreating BaseProject: '{base_name}'")
        bp_id = sh_create("BaseProject", {
            "name":          base_name,
            "airtableBaseId": BASE,
            "isActive":      True,
            "status":        4,   # RefListRsStatus.Active: the container project for this Airtable base
            "description":   f"Migrated from Airtable base {base_name} ({BASE})"
        })
        if not bp_id:
            sys.exit("ERROR: Failed to create BaseProject — cannot continue")
        id_map[bp_at_key] = bp_id
        save_id_map()
    base_project_id = id_map[bp_at_key]
    print(f"BaseProject ID: {base_project_id}")

    if args.reconcile:
        print("\n⚡ RECONCILE MODE — updating existing records and adding missing links")

    order = entity_map["migration_order"]
    if args.table:
        order = [args.table]

    all_records = {}
    print("\n── Fetching Airtable data ──")
    for table_name in order:
        if table_name not in at_schema_map:
            print(f"  SKIP: '{table_name}' not in this base")
            continue
        print(f"  Fetching {table_name}...")
        all_records[table_name] = at_fetch_all(table_name)
        print(f"    {len(all_records[table_name])} records")

    # PASS 1: Simple fields + FKs (create new, or update existing in reconcile mode)
    print(f"\n── Pass 1: {'Reconciling' if args.reconcile else 'Inserting'} records ──")
    for table_name in order:
        if table_name not in all_records:
            continue
        tdef = entity_map["tables"].get(table_name)
        if not tdef:
            print(f"  SKIP: no entity-map entry for '{table_name}'")
            continue
        if table_name in unavailable_tables:
            n = len(all_records[table_name])
            print(f"  {table_name}: NOT MIGRATED — {tdef['entity']} does not exist in this backend ({n} records)")
            counts[table_name] = {"source": n, "inserted": 0, "skipped": 0, "failed": 0,
                                  "updated": 0, "empty": 0, "unavailable": n}
            if n:
                warn(table_name, "*", "*", f"{n} records not migrated: {tdef['entity']} does not exist in this backend")
            continue
        tc = migrate_table(table_name, tdef, base_project_id, all_records[table_name])
        counts[table_name] = tc

    # PASS 1b: FK links whose target was created after the record itself
    if pending_fks:
        print("\n── Pass 1b: Setting deferred links ──")
        resolve_pending_fks()

    # PASS 2: M:M junctions (only links not already in junction-map.json)
    print("\n── Pass 2: Creating junction records ──")
    if legacy_state and logged_in and not args.dry_run:
        legacy_state = not rebuild_junction_map(order)
    if legacy_state:
        print("  ⚠️ id-map.json predates junction-map.json: links are created only for records "
              "inserted in this run, to avoid duplicating links made by earlier runs.")
    for table_name in order:
        if table_name not in all_records or table_name in unavailable_tables:
            continue
        tdef = entity_map["tables"].get(table_name)
        if not tdef or not tdef.get("mm_fields"):
            continue
        jc = migrate_junctions(table_name, tdef, all_records[table_name], legacy_state)
        counts[table_name]["junctions"] = jc

    # PASS 3: comments
    if not args.no_comments:
        print("\n── Pass 3: Exporting Airtable comments ──")
        export_comments(all_records)

    # PASS 4: attachments
    if not args.no_attachments and cfg.get("migrate_attachments", True):
        print("\n── Pass 4: Uploading Airtable attachments ──")
        if logged_in or args.dry_run:
            upload_attachments(all_records, at_schema_map)

    # ── Balancing report — saved in migration-state/{base-name}/ ─────────────
    safe_base = re.sub(r"[^\w\s-]", "", base_name)
    safe_base = re.sub(r"\s+", "_", safe_base.strip())
    report_dir = Path(args.report_dir) if args.report_dir else Path("migration-state") / safe_base
    report_dir.mkdir(parents=True, exist_ok=True)

    lines = []
    lines.append("# Migration Balancing Report")
    lines.append(f"**Base:** {base_name} (`{BASE}`)  ")
    lines.append(f"**Run date:** {datetime.now().strftime('%Y-%m-%d %H:%M')}  ")
    mode_label = "RECONCILE" if args.reconcile else ("DRY RUN" if args.dry_run else "LIVE")
    lines.append(f"**Mode:** {mode_label}\n")

    if schema_notes or schema_problems:
        lines.append("## Backend Compatibility\n")
        for n in schema_notes:
            lines.append(f"- {n}")
        if schema_problems:
            lines.append("\n| Airtable table | Field | Problem |")
            lines.append("|---|---|---|")
            for p in schema_problems:
                lines.append(f"| {p['table']} | {p['field']} | {p['message']} |")
        lines.append("")

    lines.append("## Record Counts\n")
    if args.reconcile:
        lines.append("| Table | Entity | Source | Updated | New | Empty rows skipped | Failed |")
        lines.append("|---|---|---|---|---|---|---|")
    else:
        lines.append("| Table | Entity | Source | Inserted | Skipped | Empty rows skipped | Failed |")
        lines.append("|---|---|---|---|---|---|---|")
    total_src = total_ins = total_fail = total_empty = 0
    for tname in order:
        if tname not in counts:
            continue
        c    = counts[tname]
        tdef = entity_map["tables"].get(tname, {})
        ent  = tdef.get("entity", "?")
        fail = c["failed"] + c.get("unavailable", 0)
        flag = " ⚠️" if fail > 0 else ""
        if c.get("unavailable"):
            ent += " (not in backend)"
        if args.reconcile:
            lines.append(f"| {tname} | {ent} | {c['source']} | {c.get('updated',0)} | {c['inserted']} | {c['empty']} | {fail}{flag} |")
        else:
            lines.append(f"| {tname} | {ent} | {c['source']} | {c['inserted']} | {c['skipped']} | {c['empty']} | {fail}{flag} |")
        total_src   += c["source"]
        total_ins   += c["inserted"] + c.get("updated", 0)
        total_fail  += fail
        total_empty += c["empty"]

    lines.append(f"| **TOTAL** | | **{total_src}** | **{total_ins}** | | **{total_empty}** | **{total_fail}** |")

    # M:M link summary
    link_rows = [(t, f, jc) for t in order for f, jc in counts.get(t, {}).get("junctions", {}).items()
                 if any(jc.values())]
    if link_rows:
        lines.append("\n## Links (M:M)\n")
        lines.append("| Table | Airtable field | Created | Already existed | Failed | Target not migrated |")
        lines.append("|---|---|---|---|---|---|")
        for t, f, jc in link_rows:
            lines.append(f"| {t} | {f} | {jc['inserted']} | {jc['existing']} | {jc['failed']} | {jc['target_missing']} |")

    if errors:
        lines.append(f"\n## Errors ({len(errors)})\n")
        for i, e in enumerate(errors[:50], 1):
            where = f" ({e['table']} `{e['at_id']}`)" if e.get("at_id") else ""
            lines.append(f"{i}. **{e.get('entity','?')}**{where}: {e.get('message','?')}")
            if "payload" in e:
                lines.append(f"   Payload: `{e['payload']}`")
        if len(errors) > 50:
            lines.append(f"\n... and {len(errors)-50} more errors (see {report_dir / 'errors.json'})")
    else:
        lines.append("\n✅ No errors recorded.")

    # Options that were stored, but merged with other options (or left empty)
    lossy_rows = []
    for (table, field, ref, opt), n in sorted(value_use.items()):
        group = next((opts for v, opts in LOSSY.get(ref, {}).items() if opt in opts), None)
        if group:
            stored = enum_map.get(ref, {}).get(opt)
            others = [o for o in group if st.norm(o) != st.norm(opt)]
            lossy_rows.append(f"| {table} | {field} | {opt} | {'empty' if stored is None else stored} "
                              f"| {', '.join(others)} | {n} |")
    if lossy_rows:
        lines.append(f"\n## Lossy Value Mappings\n")
        lines.append("These Airtable options were stored, but as a value shared with other options "
                     "(or as empty), so the original option can't be told apart in Shesha. "
                     "Changing this needs a BA decision and new enum values (see enum-map.json).\n")
        lines.append("| Table | Field | Airtable option | Stored as | Same value as | Records |")
        lines.append("|---|---|---|---|---|---|")
        lines.extend(lossy_rows)

    # Data that did not reach Shesha without failing a record
    if warnings:
        lines.append(f"\n## Data Warnings ({len(warnings)})\n")
        lines.append("These records were saved (or skipped on purpose), but some of their Airtable data did not reach Shesha.\n")
        by_kind = Counter((w["table"], w["field"], re.sub(r"(rec\w{14}|'[^']*'|\d+)", "…", w["message"])) for w in warnings)
        lines.append("| Table | Field | Warning | Records |")
        lines.append("|---|---|---|---|")
        for (t, f, msg), n in sorted(by_kind.items()):
            lines.append(f"| {t} | {f} | {msg} | {n} |")
        lines.append(f"\nEvery warning, with its Airtable record ID, is in `{report_dir / 'warnings.json'}`.")
    else:
        lines.append("\n✅ No data warnings.")

    if sum(attach_counts.values()):
        c = attach_counts
        lines.append("\n## Attachments\n")
        if args.dry_run:
            lines.append(f"- Would upload {c['would_upload']} files ({c['existing']} already uploaded)")
        else:
            lines.append(f"- {c['uploaded']} files uploaded to Shesha, {c['existing']} already uploaded, {c['failed']} failed")
        lines.append("- Files are stored against the migrated record. They show on any form that has a "
                     "file list for that record (add one in the form designer where missing).")

    if comments_out:
        lines.append(f"\n## Airtable Comments ({len(comments_out)})\n")
        lines.append(f"Comments are not stored in Shesha. They are kept in `{report_dir / 'comments.md'}`.")

    lines.append("\n## Recommendations")
    if total_fail > 0:
        lines.append(f"- {total_fail} records failed or could not be migrated. Check `{report_dir / 'errors.json'}` "
                     f"and the Backend Compatibility section, then re-run migrate.py "
                     f"(already-inserted records will be skipped, or use --reconcile to update existing ones)")
    if total_ins + total_empty == total_src and total_fail == 0 and not args.reconcile:
        lines.append(f"- All {total_src} source records accounted for ({total_empty} empty rows skipped)")

    report = "\n".join(lines)
    rpath  = report_dir / "balancing-report.md"
    with open(rpath, "w", encoding="utf-8") as f:
        f.write(report)
    print(f"\nBalancing report → {rpath}")

    with open(report_dir / "errors.json", "w") as f:
        json.dump(errors, f, indent=2)
    with open(report_dir / "warnings.json", "w") as f:
        json.dump(warnings, f, indent=2)
    if comments_out:
        with open(report_dir / "comments.json", "w", encoding="utf-8") as f:
            json.dump(comments_out, f, indent=2, ensure_ascii=False)
        md = [f"# Airtable comments — {base_name}\n"]
        for (table, record), group in _group_comments(comments_out):
            md.append(f"## {table} — {record}\n")
            for c in group:
                md.append(f"- **{c['author']}**, {c['created']}: {c['text']}")
            md.append("")
        with open(report_dir / "comments.md", "w", encoding="utf-8") as f:
            f.write("\n".join(md))

    print(f"\n{'='*50}")
    action = "updated/inserted" if args.reconcile else "inserted"
    print(f"DONE: {total_ins} {action}, {total_empty} empty rows skipped, {total_fail} failed, "
          f"{len(warnings)} data warnings, {total_src} source records")

def _group_comments(cs):
    out, seen = [], {}
    for c in cs:
        k = (c["table"], c["record"])
        if k not in seen:
            seen[k] = []
            out.append((k, seen[k]))
        seen[k].append(c)
    return out

if __name__ == "__main__":
    main()
