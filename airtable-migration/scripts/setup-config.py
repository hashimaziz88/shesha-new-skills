#!/usr/bin/env python3
"""
Set-up that a reset wipes (forms and roles live in the database), done by script:

  1. Roles: makes sure "Requirements Admin", "Requirements Editor" and
     "Requirements Viewer" exist in the Shesha.RequirementsStudio module.
  2. Links: on every *-details form, each URL text field (Mockup URL, View URL, DevOps WI URL,
     DevOps Board URL) is replaced by a link component with the same label, pointing at that
     record's own value (a JS setting: return data?.field), so the URL is not HTML-escaped, opening in a new tab.
     Extra or hand-placed links for the same field are removed.
  3. Owner: adds an Owner person picker under Module on the view details form.
  4. Attachments: adds an Attachments tab (file list) to every details form, showing the
     files stored against the record (including those uploaded by the migration).
  5. Related-record tabs: tabs whose "this record only" filter was written into the URL (and so
     was lost, showing every record) are switched to an entity data source with a permanent
     filter on the open record.

  python3 setup-config.py                 -> DRY RUN: shows what would change
  python3 setup-config.py --apply         -> makes the changes
  python3 setup-config.py --apply --only view-definition-details   -> one form only (for testing)

Safe to run again: anything already in place is left alone.
"""
import copy, json, os, re, sys
import requests

APPLY = "--apply" in sys.argv
ONLY = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else None
here = os.getcwd()   # run from the project root, like the other skill scripts
_cfg_arg = sys.argv[sys.argv.index("--config") + 1] if "--config" in sys.argv else "migration.config.json"
cfg = json.load(open(os.path.join(here, _cfg_arg)))
URL = cfg.get("shesha_url", "http://localhost:21021").rstrip("/")
MODULE = "Shesha.RequirementsStudio"
URL_PROPS = {"mockupUrl": "Open mockup", "viewUrl": "Open view", "devOpsWiUrl": "Open work item",
             "devOpsBoardUrl": "Open board"}
ROLES = {"Requirements Admin": "Everything, including managing users",
         "Requirements Editor": "Create and edit requirements",
         "Requirements Viewer": "View requirements only"}

s = requests.Session()
def call(method, path, **kw):
    r = s.request(method, URL + path, timeout=60, **kw)
    try: return r.status_code, r.json()
    except Exception: return r.status_code, {"raw": r.text[:300]}
def ok(code, j): return code == 200 and isinstance(j, dict) and j.get("success", True) is not False

code, j = call("POST", "/api/TokenAuth/Authenticate",
               json={"userNameOrEmailAddress": cfg["shesha_username"], "password": cfg["shesha_password"]})
if not ok(code, j): sys.exit(f"Sign-in failed (HTTP {code}). Is the app running?")
s.headers["Authorization"] = "Bearer " + j["result"]["accessToken"]
print(f"# Set-up - {'LIVE' if APPLY else 'DRY RUN (nothing changed)'}")

# module id + list of forms, from the configuration tree
code, tree = call("GET", "/api/services/app/ConfigurationStudio/GetFlatTree")
nodes = (tree.get("result") or []) if isinstance(tree, dict) else []
if isinstance(nodes, dict): nodes = nodes.get("items") or nodes.get("nodes") or []
module_id = next((n.get("moduleId") for n in nodes
                  if n.get("itemType") == "form" and str(n.get("name", "")).endswith("-details")
                  and n.get("moduleId")), None)
details_forms = sorted({n["name"] for n in nodes if n.get("itemType") == "form"
                        and str(n.get("name", "")).endswith("-details") and n.get("moduleId") == module_id})
if not module_id: sys.exit("Could not find the Shesha.RequirementsStudio module in the configuration tree.")

# ---------- 1. roles ----------
print("\n## Roles")
for name, label in ROLES.items():
    code, j = call("GET", "/api/services/app/ConfigurationStudio/GetItem",
                   params={"module": MODULE, "name": name, "itemType": "role"})
    if ok(code, j) and j.get("result"):
        print(f"- {name}: exists"); continue
    if APPLY:
        code, j = call("POST", "/api/services/app/ConfigurationStudio/CreateItem",
                       json={"moduleId": module_id, "folderId": None, "itemType": "role", "discriminator": "role",
                             "name": name, "label": label, "description": label})
        print(f"- {name}: {'created' if ok(code, j) else f'FAILED (HTTP {code}) {str(j)[:200]}'}")
    else:
        print(f"- {name}: will be created")

# ---------- helpers for form markup ----------
def walk_lists(node):
    """Yield every components list in the markup tree."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "components" and isinstance(v, list): yield v
            if isinstance(v, (dict, list)): yield from walk_lists(v)
    elif isinstance(node, list):
        for x in node: yield from walk_lists(x)

def tpl(prop):
    # Shesha "JS setting": the link's Content and Href are worked out by code that returns the
    # record's own value, unescaped (mustache templates are not used by this component)
    return {"_mode": "code", "_code": f"return data?.{prop} ?? '';", "_value": ""}

def link_from(field):
    """A link component that takes the place of a URL text field, keeping its label."""
    prop = field["propertyName"]
    return {"id": f"auto-link-{prop}", "type": "link", "componentName": prop, "propertyName": prop,
            "label": field.get("label") or prop, "hideLabel": False,
            "labelAlign": field.get("labelAlign", "right"), "parentId": field.get("parentId"),
            "isDynamic": False, "version": 6, "direction": "vertical", "justifyContent": "left",
            "target": "_blank", "href": tpl(prop), "content": tpl(prop), "visible": True,
            "stylingBox": {"_type": "styleBox"}, "desktop": {"font": {}, "dimensions": {}}}

def hidden_field(prop, label, parent_id):
    """Invisible text field bound to the URL property. Shesha only loads the properties of
    input fields, so without it the link would have no value to show."""
    return {"id": f"auto-hidden-{prop}", "type": "textField", "componentName": f"{prop}Value",
            "propertyName": prop, "label": label, "hideLabel": True, "hidden": True,
            "parentId": parent_id, "isDynamic": False, "version": 6, "textType": "text",
            "labelAlign": "right", "editMode": "inherited"}

def attachments_tab(tabs_comp, owner_type):
    tab_id = "auto-tab-attachments"
    return {"id": tab_id, "key": tab_id, "title": "Attachments", "visible": True,
            "components": [{"id": "auto-attachments", "type": "attachmentsEditor",
                            "componentName": "attachments", "propertyName": "attachments",
                            "label": "Attachments", "hideLabel": True, "labelAlign": "right",
                            "parentId": tab_id, "isDynamic": False, "version": 1,
                            "ownerId": "{data.id}", "ownerType": owner_type, "filesCategory": None,
                            "allowAdd": True, "allowDelete": True, "allowReplace": True,
                            "allowRename": True, "isDragger": False, "visible": True}]}

def all_components(node):
    for comps in walk_lists(node):
        for c in comps:
            if isinstance(c, dict): yield c

def fix_form(markup: dict, form_name: str, model_type: str = "") -> list:
    changes = []
    text_props = {c.get("propertyName") for c in all_components(markup)
                  if c.get("type") == "textField" and c.get("propertyName") in URL_PROPS}
    for comps in list(walk_lists(markup)):
        i = 0
        while i < len(comps):
            c = comps[i]
            if not isinstance(c, dict): i += 1; continue
            prop, ctype, cid = c.get("propertyName"), c.get("type"), str(c.get("id", ""))
            # 1. URL text field -> replaced by a labelled, clickable link in the same place
            if ctype == "textField" and prop in URL_PROPS and not cid.startswith("auto-hidden-"):
                comps[i] = link_from(c)
                comps.insert(i + 1, hidden_field(prop, c.get("label") or prop, c.get("parentId")))
                changes.append(f"{prop}: text field replaced by a link (value still loaded by a hidden field)")
                i += 2; continue
            # 1b. each auto link keeps a hidden field next to it so its value is loaded
            if ctype == "link" and cid == f"auto-link-{prop}" and \
                    not any(isinstance(x, dict) and x.get("id") == f"auto-hidden-{prop}" for x in comps):
                comps.insert(i + 1, hidden_field(prop, c.get("label") or prop, c.get("parentId")))
                changes.append(f"{prop}: hidden field added so the link's value is loaded"); i += 2; continue
            # 2. other links for the same field (an earlier extra link, or one placed by hand) -> removed
            if ctype == "link" and prop in text_props and cid != f"auto-link-{prop}":
                comps.pop(i); changes.append(f"{prop}: duplicate link removed"); continue
            if ctype == "link" and cid.startswith("auto-link-") and not prop:
                comps.pop(i); changes.append("old extra link removed"); continue
            # 3. any remaining URL link -> record's value, unescaped, opens in a new tab
            if ctype == "link" and (prop in URL_PROPS) and c.get("href") != tpl(prop):
                c.update({"href": tpl(prop), "content": tpl(prop), "target": "_blank", "hideLabel": False})
                changes.append(f"{prop}: link now uses the record's value")
            # 4. owner picker on the view details form, right under Module
            if (form_name == "view-definition-details" and ctype == "autocomplete" and prop == "module"
                    and not any(isinstance(x, dict) and x.get("propertyName") == "owner" for x in comps)):
                owner = copy.deepcopy(c)
                owner.update({"id": "auto-fld-owner", "componentName": "owner", "propertyName": "owner",
                              "label": "Owner", "entityType": "Shesha.Domain.Person"})
                comps.insert(i + 1, owner); changes.append("Owner person picker added under Module"); i += 1
            # 4b. tabs that list related records: keep only this record's ones
            done = fix_tab_filter(c)
            if done: changes.append(done)
            # 5. an Attachments tab on the record's lower set of tabs
            if ctype == "tabs" and model_type and c is last_tabs(markup) and \
                    not any(t.get("id") == "auto-tab-attachments" for t in c.get("tabs", [])):
                c.setdefault("tabs", []).append(attachments_tab(c, model_type))
                changes.append("Attachments tab added")
            i += 1
    return changes

FILTER_URL = re.compile(r"/api/dynamic/([\w.]+)/(\w+)/Crud/GetAll\?filter=")
FILTER_VAR = re.compile(r"""var:\s*\\?["']([\w.]+)\\?["']\s*\}\s*,\s*data\.id""")

def fix_tab_filter(c):
    """A tab table whose 'this record only' filter is written into its URL loses that filter,
    because Shesha adds the table's own (empty) filter parameter on top. Switch it to an entity
    data source with a permanent filter on the open record ({{data.id}}), the way Shesha's own
    page generator does it. Returns a description, or None if nothing to change."""
    if c.get("type") != "dataContext" or c.get("sourceType") != "Url":
        return None
    ep = c.get("endpoint")
    code = ep.get("_code") if isinstance(ep, dict) else (ep if isinstance(ep, str) else "")
    m_url, m_var = FILTER_URL.search(code or ""), FILTER_VAR.search(code or "")
    if not (m_url and m_var):
        return None
    module, entity = m_url.group(1), m_url.group(2)
    prop = m_var.group(1)
    prop = prop[:-3] if prop.endswith(".id") else prop
    c["sourceType"] = "Entity"
    if not c.get("entityType"):
        c["entityType"] = {"name": entity, "module": module}
    c["endpoint"] = None
    c["permanentFilter"] = {"and": [{"==": [{"var": prop},
                            {"evaluate": [{"expression": "{{data.id}}", "required": True, "type": "mustache"}]}]}]}
    return f"tab '{c.get('label') or entity}': now filtered to this record ({prop})"

def last_tabs(markup):
    found = [c for c in all_components(markup) if c.get("type") == "tabs"]
    return found[-1] if found else None

# ---------- 2 + 3. forms ----------
print("\n## Forms")
total = 0
for name in details_forms:
    if ONLY and name != ONLY: continue
    code, j = call("GET", "/api/services/app/ConfigurationStudio/GetItem",
                   params={"module": MODULE, "name": name, "itemType": "form"})
    item = (j or {}).get("result") if ok(code, j) else None
    if not item or not item.get("markup"):
        print(f"- {name}: could not read (HTTP {code})"); continue
    markup = json.loads(item["markup"])
    changes = fix_form(markup, name, item.get("modelType") or "")
    if not changes: continue
    total += len(changes)
    for ch in changes: print(f"- {name}: {ch}{'' if APPLY else ' (planned)'}")
    if APPLY:
        new_markup = json.dumps(markup)
        full = dict(item); full["markup"] = new_markup
        attempts = [("full item", full),
                    ("id + markup", {"id": item["id"], "markup": new_markup}),
                    ("id + _jObject", {"id": item["id"], "_jObject": {"markup": new_markup}})]
        saved = False
        for label, body in attempts:
            code, j = call("PUT", "/api/services/app/ConfigurationStudio/UpdateItem", json=body)
            if ok(code, j):
                print(f"  saved ({label})"); saved = True; break
            err = (j or {}).get("error") or {}
            detail = err.get("details") or err.get("message") or str(j)[:300]
            vals = "; ".join(v.get("message", "") for v in (err.get("validationErrors") or []))
            print(f"  ! save attempt '{label}' failed (HTTP {code}): {detail} {vals}".strip())
        if not saved:
            print(f"  ! {name}: NOT saved - paste these lines to Claude")
if total == 0: print("- nothing to change")
if APPLY:
    # browsers keep a cached copy of each form; ask Shesha to drop it so the new version shows
    code, j = call("POST", "/api/services/app/ConfigurationItem/CleanClientSideCache")
    print(f"\nForm cache cleared: {'yes' if ok(code, j) else f'no (HTTP {code})'}")
if not APPLY: print("\nDry run only. To make these changes:  python3 setup-config.py --apply")
else: print("\nDone. Refresh the page in the browser (Cmd+Shift+R) to see the changes.")
