#!/usr/bin/env python3
"""
Creates Requirements Studio (Shesha) user accounts from airtable-collaborators.csv
(made by export-collaborators.py) and gives each person a role that matches their
Airtable access level.

  python3 import-users.py            -> DRY RUN: checks the API and shows the plan, changes nothing
  python3 import-users.py --apply    -> creates roles, permissions, accounts and role links

Roles (create them first in Administration > Roles; this script checks they exist):
  Requirements Admin   <- Airtable owner / create      (also gets Shesha's "User Administrator" role)
  Requirements Editor  <- Airtable edit
  Requirements Viewer  <- Airtable comment / read
Permissions (created if missing): rs:view, rs:edit, rs:delete
  Admin: view, edit, delete   Editor: view, edit   Viewer: view

Passwords: each new account gets a random temporary password and must change it at
first sign-in. Passwords are written ONLY to users-PRIVATE-passwords.csv next to this
script (readable by you only). They are never printed.

Shesha keeps roles as configuration items, so roles and their permissions are set up
in the admin screens, not by this script.
Safe to run again: existing accounts (same username or email) and existing role
links are left alone. Groups can't sign in, so they are listed and skipped.
Note: this step creates roles and accounts. Making a Viewer unable to edit also needs
the record types' access set to these permissions; that is the next step.
"""
import csv, json, os, re, secrets, stat, string, sys
import requests

APPLY = "--apply" in sys.argv
here = os.getcwd()   # run from the project root, like the other skill scripts
_cfg_arg = sys.argv[sys.argv.index("--config") + 1] if "--config" in sys.argv else "migration.config.json"
cfg = json.load(open(os.path.join(here, _cfg_arg)))
URL = cfg.get("shesha_url", "http://localhost:21021").rstrip("/")
SRC = os.path.join(here, "airtable-collaborators.csv")
PWFILE = os.path.join(here, "users-PRIVATE-passwords.csv")
LOG = os.path.join(here, "import-users-report.md")

LEVEL_TO_ROLE = {"owner": "Requirements Admin", "create": "Requirements Admin", "creator": "Requirements Admin",
                 "edit": "Requirements Editor", "editor": "Requirements Editor",
                 "comment": "Requirements Viewer", "commenter": "Requirements Viewer",
                 "read": "Requirements Viewer", "read-only": "Requirements Viewer", "readonly": "Requirements Viewer"}
RANK = {"Requirements Viewer": 1, "Requirements Editor": 2, "Requirements Admin": 3}
ROLE_DESC = {"Requirements Admin": "Everything in Requirements Studio, including managing users",
             "Requirements Editor": "Create and edit requirements",
             "Requirements Viewer": "View requirements only"}
PERMS = {"rs:view": "Requirements Studio - view", "rs:edit": "Requirements Studio - create and edit",
         "rs:delete": "Requirements Studio - delete"}
ROLE_PERMS = {"Requirements Admin": ["rs:view", "rs:edit", "rs:delete"],
              "Requirements Editor": ["rs:view", "rs:edit"],
              "Requirements Viewer": ["rs:view"]}

report = []
def say(line=""):
    print(line); report.append(line)
def stop(msg):
    say(f"\nSTOPPED: {msg}"); save_report(); sys.exit(1)
def save_report():
    with open(LOG, "w") as f: f.write("\n".join(report) + "\n")

s = requests.Session()
def call(method, path, **kw):
    r = s.request(method, URL + path, timeout=60, **kw)
    try: j = r.json()
    except Exception: j = None
    return r.status_code, j, r.text[:400]
def ok(code, j):
    return code == 200 and isinstance(j, dict) and j.get("success", True) is not False
def items(j):
    res = (j or {}).get("result")
    if isinstance(res, dict): return res.get("items") or []
    return res if isinstance(res, list) else []

# ---------- sign in ----------
code, j, _ = call("POST", "/api/TokenAuth/Authenticate",
                  json={"userNameOrEmailAddress": cfg["shesha_username"], "password": cfg["shesha_password"]})
if not ok(code, j) or not (j.get("result") or {}).get("accessToken"):
    stop(f"could not sign in to {URL} (HTTP {code}). Is the app running?")
s.headers["Authorization"] = "Bearer " + j["result"]["accessToken"]
say(f"# User import - {'LIVE' if APPLY else 'DRY RUN (nothing changed)'}\n")
say("Signed in to Requirements Studio.")

# ---------- read the collaborator list ----------
if not os.path.exists(SRC):
    stop("airtable-collaborators.csv not found - run export-collaborators.py first.")
people, groups, unknown = {}, [], []
for row in csv.DictReader(open(SRC)):
    lvl = (row.get("permission_level") or "").strip().lower()
    email = (row.get("email") or "").strip()
    if "group" in (row.get("source") or "").lower() or not email:
        groups.append(row.get("name") or row.get("airtable_user_or_group_id")); continue
    role = LEVEL_TO_ROLE.get(lvl)
    if not role:
        unknown.append(f"{email} ({lvl or 'no level'})"); continue
    key = email.lower()
    if key not in people or RANK[role] > RANK[people[key]["role"]]:   # keep the highest level
        people[key] = {"email": email, "name": (row.get("name") or "").strip(), "role": role, "level": lvl}
say(f"Collaborator list: {len(people)} people, {len(groups)} group(s) skipped, {len(unknown)} with an unknown level.")

# ---------- people named in Airtable "User" fields (e.g. Owner) ----------
# A copied base keeps the people picked in User fields even when they have no access to the
# copy (Airtable shows them with a no-access symbol). They get an account as Viewers so their
# records can be linked to them.
def airtable_people():
    base, pat = cfg.get("airtable_base_id"), cfg.get("airtable_pat")
    if not base or not pat: return {}
    H = {"Authorization": f"Bearer {pat}"}
    found = {}
    try:
        meta = requests.get(f"https://api.airtable.com/v0/meta/bases/{base}/tables", headers=H, timeout=60).json()
    except Exception as e:
        say(f"  ! could not read the Airtable base for User fields ({type(e).__name__}) - skipped"); return {}
    for t in meta.get("tables", []):
        ufields = [f["name"] for f in t["fields"] if f["type"] in ("singleCollaborator", "multipleCollaborators")]
        if not ufields: continue
        params = {"pageSize": 100, "fields[]": ufields}
        while True:
            for attempt in range(4):
                try:
                    r = requests.get(f"https://api.airtable.com/v0/{base}/{t['id']}", headers=H, params=params, timeout=60)
                    break
                except requests.RequestException:
                    if attempt == 3: raise
            data = r.json()
            for rec in data.get("records", []):
                for fn in ufields:
                    v = rec.get("fields", {}).get(fn)
                    for u in (v if isinstance(v, list) else [v] if v else []):
                        if isinstance(u, dict) and u.get("email"):
                            found.setdefault(u["email"].lower(), {"email": u["email"], "name": u.get("name") or "",
                                                                   "where": f"{t['name']}.{fn}"})
            if not data.get("offset"): break
            params["offset"] = data["offset"]
    return found

extra = 0
for key, u in airtable_people().items():
    if key in people: continue
    people[key] = {"email": u["email"], "name": u["name"], "role": "Requirements Viewer",
                   "level": f"named in {u['where']}, no access to the base"}
    extra += 1
say(f"People named in Airtable User fields without base access: {extra} (they become Requirements Viewers)")
for u in unknown: say(f"  - unknown level, skipped: {u}")

# ---------- existing roles, users, permissions ----------
code, j, t = call("GET", "/api/dynamic/Shesha/ShaRole/Crud/GetAll?maxResultCount=500")
if not ok(code, j): stop(f"cannot read roles (HTTP {code}): {t}")
roles = {r.get("name"): r.get("id") for r in items(j)}
code, j, t = call("GET", "/api/services/app/User/GetAll?MaxResultCount=1000")
if not ok(code, j): stop(f"cannot read users (HTTP {code}): {t}")
existing_users = {(u.get("userName") or "").lower() for u in items(j)} | \
                 {(u.get("emailAddress") or "").lower() for u in items(j)}
code, j, t = call("GET", "/api/services/app/Permission/GetAll")
if not ok(code, j): stop(f"cannot read permissions (HTTP {code}): {t}")
perm_names = set()
def walkp(n):
    if isinstance(n, list):
        for x in n: walkp(x)
    elif isinstance(n, dict):
        if n.get("name"): perm_names.add(n["name"])
        walkp(n.get("child") or n.get("children") or [])
walkp((j or {}).get("result"))
say("API checks passed: roles, users and permissions can be read.")

# ---------- 1. permissions ----------
say("\n## Permissions")
for name, disp in PERMS.items():
    if name in perm_names: say(f"- {name}: already exists"); continue
    if APPLY:
        code, j, t = call("POST", "/api/services/app/Permission/Create",
                          json={"name": name, "displayName": disp, "description": disp, "isDbPermission": True})
        if not ok(code, j): stop(f"could not create permission {name} (HTTP {code}): {t}")
    say(f"- {name}: {'created' if APPLY else 'will be created'}")

# ---------- 2. roles (created in the admin screens, checked here) ----------
say("\n## Roles")
missing = [r for r in ROLE_DESC if r not in roles]
for rname, desc in ROLE_DESC.items():
    say(f"- {rname}: {'found' if rname in roles else 'MISSING'} - should allow: {', '.join(ROLE_PERMS[rname])}")
if "User Administrator" not in roles:
    missing.append("User Administrator (Shesha built-in)")
if missing:
    say("\nCreate these roles in Requirements Studio first (Administration > Roles), giving each")
    say("the permissions listed above, then run this again:")
    for m in missing: say(f"  - {m}")
    if APPLY: stop("roles missing - no accounts were created.")

# ---------- 4. accounts and role links ----------
def username_for(email):
    base = re.sub(r"[^A-Za-z0-9._-]", "", email.split("@")[0]) or "user"
    return base
def new_password():
    alphabet = string.ascii_letters + string.digits
    while True:
        p = "".join(secrets.choice(alphabet) for _ in range(12)) + secrets.choice("!@#$%*") + secrets.choice(string.digits)
        if any(c.islower() for c in p) and any(c.isupper() for c in p): return p
def split_name(full, email):
    parts = (full or email.split("@")[0]).replace(".", " ").split()
    return (parts[0], " ".join(parts[1:]) or "-") if parts else ("User", "-")

# Passwords already handed out (kept across resets so people don't get new ones each time)
known_pw = {}
if os.path.exists(PWFILE):
    for r in csv.DictReader(open(PWFILE)):
        if r.get("email") and r.get("temporary_password"):
            known_pw[r["email"].lower()] = r["temporary_password"]

say("\n## Accounts")
new_pw_rows = []
created = skipped = linked = 0
for key, p in sorted(people.items()):
    uname = username_for(p["email"])
    first, last = split_name(p["name"], p["email"])
    who = f"{p['name'] or p['email']} ({p['level']} -> {p['role']})"
    if uname.lower() in existing_users or key in existing_users:
        say(f"- {who}: account already exists, left as it is"); skipped += 1; continue
    if not APPLY:
        say(f"- {who}: will be created as '{uname}'"); continue
    pw = known_pw.get(key) or new_password()   # same password as before a reset, if we have one
    body = {"userName": uname, "password": pw, "passwordConfirmation": pw,
            "firstName": first, "lastName": last, "emailAddress": p["email"],
            "requireChangePassword": True,
            "typeOfAccount": {"itemValue": 1, "item": "Internal"}}   # Boxfusion staff = internal account
    code, j, t = call("POST", "/api/services/app/UserManagement/Create", json=body)
    if not ok(code, j):
        say(f"- {who}: FAILED to create (HTTP {code}): {t}"); continue
    person_id = (j.get("result") or {}).get("id")
    new_pw_rows.append({"name": p["name"], "email": p["email"], "username": uname,
                        "temporary_password": pw, "role": p["role"]})
    created += 1
    roles_to_add = [p["role"]] + (["User Administrator"] if p["role"] == "Requirements Admin" else [])
    for rn in roles_to_add:
        rid = roles.get(rn)
        if not rid or not person_id:
            say(f"  ! could not link {rn}: role or person id missing"); continue
        code, j, t = call("POST", "/api/services/app/ShaRoleAppointedPersonActions/AddToRole",
                          json={"roleId": rid, "personId": person_id, "permissionedEntities": []})
        if ok(code, j): linked += 1
        else: say(f"  ! could not give {rn} (HTTP {code}): {t}")
    say(f"- {who}: created as '{uname}', role given")

if new_pw_rows:
    rows = {}
    if os.path.exists(PWFILE):
        for r in csv.DictReader(open(PWFILE)): rows[(r.get("email") or "").lower()] = r
    for r in new_pw_rows: rows[r["email"].lower()] = r          # one row per person, no duplicates
    with open(PWFILE, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["name", "email", "username", "temporary_password", "role"])
        w.writeheader(); w.writerows(rows.values())
    os.chmod(PWFILE, stat.S_IRUSR | stat.S_IWUSR)

say(f"\n## Summary\n- Accounts created: {created}\n- Already existed: {skipped}\n- Role links made: {linked}\n- Groups skipped: {len(groups)}")
if APPLY and new_pw_rows:
    say(f"- Temporary passwords: {os.path.basename(PWFILE)} (private; each person must change it at first sign-in)")
if not APPLY:
    say("\nDry run only. If the plan looks right, run:  python3 import-users.py --apply")
save_report()
print(f"\nReport: {os.path.basename(LOG)}")
