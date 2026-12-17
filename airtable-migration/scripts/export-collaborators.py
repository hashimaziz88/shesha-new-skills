#!/usr/bin/env python3
"""Reads who has access to the Airtable base, and at what level, straight from the
Airtable API (Get base collaborators). Read-only: changes nothing in Airtable.
Saves the list to airtable-collaborators.csv next to this script (keep it private)
and prints only a count per access level. Never prints the token."""
import csv, json, os, sys
import requests

here = os.getcwd()   # run from the project root, like the other skill scripts
_cfg_arg = sys.argv[sys.argv.index("--config") + 1] if "--config" in sys.argv else "migration.config.json"
cfg = json.load(open(os.path.join(here, _cfg_arg)))
base, token = cfg["airtable_base_id"], cfg["airtable_pat"]

r = requests.get(f"https://api.airtable.com/v0/meta/bases/{base}",
                 headers={"Authorization": f"Bearer {token}"},
                 params={"include[]": "collaborators"}, timeout=60)
if r.status_code != 200:
    msg = {401: "the token was rejected",
           403: "the token is not allowed to read collaborators (it needs the schema.bases:read "
                "or workspacesAndBases:read scope, and you need access to the base)",
           404: "the base was not found for this token"}.get(r.status_code, r.text[:300])
    sys.exit(f"Airtable answered {r.status_code}: {msg}")

data = r.json()
collabs = data.get("collaborators") or {}
rows = []
for kind, items in collabs.items():          # e.g. baseCollaborators, workspaceCollaborators, groupCollaborators
    if not isinstance(items, list):
        continue
    for c in items:
        rows.append({
            "source": kind,
            "name": c.get("name") or c.get("displayName") or "",
            "email": c.get("email") or "",
            "airtable_user_or_group_id": c.get("userId") or c.get("groupId") or c.get("id") or "",
            "permission_level": c.get("permissionLevel") or "",
        })

out = os.path.join(here, "airtable-collaborators.csv")
with open(out, "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=["source", "name", "email", "airtable_user_or_group_id", "permission_level"])
    w.writeheader(); w.writerows(rows)

print(f"Base: {data.get('name', base)}")
print(f"Saved {len(rows)} collaborators to {os.path.basename(out)} (private - do not paste it in chat)")
counts = {}
for x in rows:
    counts[(x["source"], x["permission_level"])] = counts.get((x["source"], x["permission_level"]), 0) + 1
for (src, lvl), n in sorted(counts.items()):
    print(f"  {src:28} {lvl or '(none)':12} {n}")
