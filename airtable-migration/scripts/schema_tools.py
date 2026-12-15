"""
Shared helpers for analyze.py, migrate.py and verify.py.

Domain schema
  The skill runs from the RequirementsStudio project root, so the backend's C# entity
  classes are on disk. load_domain_schema() reads them (properties, [StringLength],
  junction keys) so the scripts can check the entity map against the backend that is
  actually running, instead of finding out from 404s and silent gaps.

  Location: config "domain_dir", else the first folder under the project root whose
  path ends in "Domain/Domain" and holds .cs files. No folder found → schema is None
  and the scripts behave as before (no adaptation, no property checks).

adapt_entity_map()
  Makes entity-map.json fit the backend that is running:
  - Projects: backends without a ProjectsDefinition entity use BaseProject for projects
    (junctions such as ModuleDefinitionProject point at baseProject). The Projects table
    then migrates into BaseProject, and every "Project" link uses the baseProject key.
  - "shesha_alternatives": first property name that exists wins.
  - Text fields get "max_length" from [StringLength] when not set.
  - Mapped properties / junction keys missing from the backend are removed from the map
    and returned as problems, so they are reported instead of failing whole records.
"""
from __future__ import annotations

import copy, os, re
from pathlib import Path

PROP_RE = re.compile(r'(\[StringLength\((\d+)\)\]\s*)?public\s+virtual\s+([\w<>?\.]+)\s+(\w+)\s*\{')
CLASS_RE = re.compile(r'\bclass\s+(\w+)')
ENUM_RE = re.compile(r'\benum\s+(\w+)')
ENUM_VAL_RE = re.compile(r'^\s*(\w+)\s*=\s*(\d+)\s*,?', re.M)
NS_RE = re.compile(r'\bnamespace\s+([\w\.]+)')


def camel(name: str) -> str:
    return name[:1].lower() + name[1:]


def find_domain_dir(cfg: dict, root: str = ".") -> Path | None:
    if cfg.get("domain_dir"):
        p = Path(cfg["domain_dir"])
        return p if p.is_dir() else None
    skip = {"node_modules", "bin", "obj", ".git", "migration-state", ".next"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        p = Path(dirpath)
        if p.name == "Domain" and p.parent.name == "Domain" and any(
                f.endswith(".cs") for _, _, fs in os.walk(p) for f in fs):
            return p
    return None


def load_domain_schema(cfg: dict, root: str = ".") -> dict | None:
    """{ClassName: {camelProp: {"type": str, "max": int|None}}} or None.
    Also: schema["__enums__"] = {EnumName: {int values}}, schema["__ns__"] = {ClassName: namespace}."""
    d = find_domain_dir(cfg, root)
    if not d:
        return None
    schema = {"__enums__": {}, "__ns__": {}}
    for f in d.rglob("*.cs"):
        text = f.read_text(encoding="utf-8", errors="replace")
        em = ENUM_RE.search(text)
        if em and not CLASS_RE.search(text):
            schema["__enums__"][em.group(1)] = {int(v) for _, v in ENUM_VAL_RE.findall(text)}
            continue
        m = CLASS_RE.search(text)
        if not m:
            continue
        ns = NS_RE.search(text)
        if ns:
            schema["__ns__"][m.group(1)] = ns.group(1)
        props = {}
        for pm in PROP_RE.finditer(text):
            props[camel(pm.group(4))] = {"type": pm.group(3),
                                         "max": int(pm.group(2)) if pm.group(2) else None}
        if props:
            schema[m.group(1)] = props
    return schema if len(schema) > 2 else None


def adapt_entity_map(entity_map: dict, schema: dict | None):
    """Return (adapted_map, notes, problems). notes = adaptations made; problems = mapped
    properties the backend does not have (removed from the map)."""
    em = copy.deepcopy(entity_map)
    notes, problems = [], []
    if not schema:
        return em, notes, problems
    tables = em.get("tables", {})

    # Projects → BaseProject on backends without ProjectsDefinition
    proj = tables.get("Projects")
    if proj and proj["entity"] not in schema and "BaseProject" in schema:
        notes.append(apply_projects_fallback(em, schema))

    for t, td in tables.items():
        ent = schema.get(td["entity"])
        if ent is None:
            problems.append({"table": t, "field": "*", "message":
                             f"Entity '{td['entity']}' does not exist in this backend — table not migrated"})
            continue
        for kind in ("fields", "fk_fields"):
            for at_name, fd in list(td.get(kind, {}).items()):
                cands = [fd["shesha"]] + fd.get("shesha_alternatives", [])
                hit = next((c for c in cands if c in ent), None)
                if hit is None:
                    problems.append({"table": t, "field": at_name, "message":
                                     f"'{fd['shesha']}' is not a property of {td['entity']} — field not migrated"})
                    del td[kind][at_name]
                    continue
                if hit != fd["shesha"]:
                    notes.append(f"{t}.{at_name}: using property '{hit}' (not '{fd['shesha']}')")
                    fd["shesha"] = hit
                if kind == "fields" and fd.get("type") == "text" and not fd.get("max_length") and ent[hit]["max"]:
                    fd["max_length"] = ent[hit]["max"]
        for at_name, target in list(td.get("fold_fields", {}).items()):
            if target not in ent:
                problems.append({"table": t, "field": at_name, "message":
                                 f"fold target '{target}' is not a property of {td['entity']} — not migrated"})
                del td["fold_fields"][at_name]
        for at_name, mm in list(td.get("mm_fields", {}).items()):
            j = schema.get(mm["junction"])
            if j is None:
                problems.append({"table": t, "field": at_name, "message":
                                 f"Link table '{mm['junction']}' does not exist in this backend — links not migrated"})
                del td["mm_fields"][at_name]
            elif mm["j_this"] not in j or mm["j_other"] not in j:
                problems.append({"table": t, "field": at_name, "message":
                                 f"Link table '{mm['junction']}' has no '{mm['j_this']}'/'{mm['j_other']}' "
                                 f"(has {', '.join(j)}) — links not migrated"})
                del td["mm_fields"][at_name]
    return em, notes, problems


def apply_projects_fallback(em: dict, schema: dict | None = None) -> str:
    """Use BaseProject for the Airtable Projects table (backends where BaseProject plays the
    Projects role), and point every 'Project' link at the junction's baseProject key."""
    tables = em.get("tables", {})
    proj = tables.get("Projects")
    if not proj or proj.get("no_base_project"):
        return ""
    fb = em.get("projects_fallback", {})
    proj.update({"entity": fb.get("entity", "BaseProject"),
                 "fields": copy.deepcopy(fb.get("fields", proj.get("fields", {}))),
                 "name_field": fb.get("name_field", proj.get("name_field")),
                 "no_base_project": True})
    for td in tables.values():
        for mm in td.get("mm_fields", {}).values():
            if mm.get("target_table") == "Projects":
                j = (schema or {}).get(mm["junction"])
                if j is None or ("baseProject" in j and mm["j_other"] not in j):
                    mm["j_other"] = "baseProject"
    return ("Backend has no ProjectsDefinition: Airtable Projects → BaseProject records, "
            "and every 'Project' link uses the link table's baseProject key.")


def adapt_enum_map(enum_map: dict, entity_map: dict, schema: dict | None):
    """Use each enum_ref's "_fallback" value for options whose value doesn't exist in the
    backend's reference list (e.g. a backend without the Airtable statuses added in
    RefListRsStatus 10-18). Returns (adapted_enum_map, notes)."""
    em = copy.deepcopy(enum_map)
    notes = []
    if not schema or not schema.get("__enums__"):
        return em, notes
    enums = schema["__enums__"]
    checked = set()
    for td in entity_map.get("tables", {}).values():
        ent = schema.get(td["entity"], {})
        for fd in td.get("fields", {}).values():
            ref = fd.get("enum_ref")
            if fd.get("type") not in ("enum", "multiselect_enum") or not ref or (ref, fd["shesha"]) in checked:
                continue
            checked.add((ref, fd["shesha"]))
            enum_name = ent.get(fd["shesha"], {}).get("type", "").rstrip("?")
            values = enums.get(enum_name)
            if values is None or fd.get("type") == "multiselect_enum":
                continue
            fb = em.get(ref, {}).get("_fallback", {})
            for opt, v in list(em.get(ref, {}).items()):
                if opt.startswith("_") or v is None or v in values:
                    continue
                if opt in fb:
                    em[ref][opt] = fb[opt]
                    notes.append(f"{enum_name} has no value {v} for '{opt}' in this backend — "
                                 f"stored as {fb[opt] if fb[opt] is not None else 'empty'} instead")
                else:
                    notes.append(f"{enum_name} has no value {v} for '{opt}' in this backend")
    return em, notes


def entity_full_name(schema: dict | None, entity: str, default_ns: str) -> str:
    ns = (schema or {}).get("__ns__", {}).get(entity) or default_ns
    return f"{ns}.{entity}"


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def lossy_groups(enum_map: dict) -> dict:
    """{enum_ref: {int_value: [airtable options]}} for values shared by options that are
    genuinely different (case/punctuation variants such as 'Req Ready'/'Req. Ready' ignored)."""
    out = {}
    for ref, vals in enum_map.items():
        if ref.startswith("_") or not isinstance(vals, dict):
            continue
        groups = {}
        for opt, v in vals.items():
            if opt.startswith("_"):
                continue
            groups.setdefault(v, []).append(opt)
        def distinct(opts):
            ns = sorted({norm(o) for o in opts}, key=len)
            # variants such as "200" / "200 OK" or "Req Ready" / "Req. Ready" are one value
            return [n for i, n in enumerate(ns) if not any(n.startswith(m) for m in ns[:i])]
        lossy = {v: opts for v, opts in groups.items()
                 if v is None or len(distinct(opts)) > 1}
        if lossy:
            out[ref] = lossy
    return out


def field_text(val) -> str:
    """Readable text for any Airtable value (collaborators → name, lists joined)."""
    if val is None:
        return ""
    if isinstance(val, dict):
        return str(val.get("name") or val.get("email") or val.get("id") or "")
    if isinstance(val, list):
        return ", ".join(t for t in (field_text(v) for v in val) if t)
    return str(val)
