---
name: airtable-migration
description: >
  Migrates Airtable requirements-matrix data into the Shesha RequirementsStudio backend.
  Use this skill when the user asks to migrate, sync, or import data from Airtable into the
  application, or when running any of the four migration phases: schema analysis, mapping review,
  migration execution, or balancing report generation. Reads configuration from
  migration.config.json in the project root.
---

# Airtable → Shesha Migration

## Zero Data Loss Policy

**No Airtable field may be silently dropped.** Every field in every Airtable table MUST be accounted for in `references/entity-map.json` — either:
- **Mapped**: listed in `fields`, `fk_fields`, or `mm_fields` with a concrete Shesha property
- **Explicitly skipped**: listed in `skip_fields_by_table` with a documented reason

Fields are only acceptable in `skip_fields_by_table` when:
1. They are **reverse-link fields** (Airtable computed back-references with no data of their own), OR
2. They are **attachment blobs** (`multipleAttachments`) with no corresponding `StoredFile` property, OR
3. The data has been confirmed by the user as not needed in Shesha

If a property is added to a Shesha entity AFTER records have already been migrated, use `--reconcile` to back-fill the missing data into already-existing records.

## Overview

Run the phases in order; each one can be run again safely:

| Phase | Command | Output |
|---|---|---|
| 0a. People | `python .claude/skills/airtable-migration/scripts/export-collaborators.py` | `airtable-collaborators.csv` (private) |
| 0b. Set-up | `python .claude/skills/airtable-migration/scripts/setup-config.py --apply` | Roles, clickable links, Owner field, Attachments tabs |
| 0c. Accounts | `python .claude/skills/airtable-migration/scripts/import-users.py --apply` | Accounts + `users-PRIVATE-passwords.csv` (private) |
| 1. Analyze | `python .claude/skills/airtable-migration/scripts/analyze.py` | `migration-state/{base-name}/mapping-report.md` |
| 2. Review | User + Claude review and fix issues | Updated entity files / enum-map.json |
| 3. Migrate | `python .claude/skills/airtable-migration/scripts/migrate.py` | `migration-state/{base-name}/balancing-report.md` |
| 3b. Reconcile | `python .claude/skills/airtable-migration/scripts/migrate.py --reconcile` | Updates existing records with new/missing fields |
| 4. Report | Read balancing-report.md | Summary to user |

All scripts run from the **project root** (where `migration.config.json` lives). Every output file is written into `migration-state/{base-name}/` — one folder per Airtable base, keeping multi-base runs cleanly separated.

**Order matters:** run the accounts step (0c) **before** Migrate (3). The migration links each
Airtable "User" field (e.g. a view's Owner) to the matching Requirements Studio person by email;
anyone without an account then falls back to text in Notes and is reported. If accounts are added
later, run `migrate.py --reconcile` to link them.

## Phase 0: People, roles and screens

Forms and roles are stored in the Requirements Studio database, so a fresh or restored database
needs this set-up again. All three scripts read `migration.config.json` from the project root
and print no secrets. Each has a dry run (no `--apply`) that shows the plan and changes nothing.

**0a. `export-collaborators.py`** — reads who has access to the Airtable base, and at what level,
through Airtable's *Get base collaborators* API (open to all plans; needs `schema.bases:read` or
`workspacesAndBases:read`). Writes `airtable-collaborators.csv` (name, email, level). Keep it
private; don't commit it.

**0b. `setup-config.py`** — configuration that lives in the database:
- creates the roles **Requirements Admin**, **Requirements Editor** and **Requirements Viewer**;
- on every `*-details` form, replaces each URL text field (`mockupUrl`, `viewUrl`, `devOpsWiUrl`,
  `devOpsBoardUrl`) with a **link component** that keeps the field's label and opens in a new tab.
  The link's Content and URL are JS settings (`return data?.<field> ?? '';`), so the address is not
  HTML-escaped; a hidden text field bound to the same property stays next to it, because Shesha only
  loads properties that input fields ask for. Duplicate or hand-placed links for the same field are removed;
- adds an **Owner** person picker under Module on the view details form;
- adds an **Attachments** tab (file list, owner = the record) to every details form, which shows
  the files the migration uploads;
- fixes the tabs that list related records (e.g. a project's Releases): their "this record only"
  filter was written into the data source URL, where Shesha replaces it with the table's own empty
  filter, so every record showed. Each is switched to an entity data source with a permanent filter
  on the open record (`{{data.id}}`), as Shesha's page generator does;
- saves through `ConfigurationStudio/UpdateItem` and clears the client-side form cache.

**0c. `import-users.py`** — one account per person, via `UserManagement/Create` (account type
Internal, must change password at first sign-in) and `ShaRoleAppointedPersonActions/AddToRole`:

| Airtable level | Role | Permissions |
|---|---|---|
| owner / create | Requirements Admin (+ Shesha's User Administrator) | rs:view, rs:edit, rs:delete |
| edit | Requirements Editor | rs:view, rs:edit |
| comment / read | Requirements Viewer | rs:view |
| named in a User field (e.g. Owner) but no access to the base | Requirements Viewer | rs:view |

A copied base keeps the people picked in User fields even when they have no access to the copy
(Airtable shows them with a no-access symbol); they get Viewer accounts so their records can be
linked. Temporary passwords go only to `users-PRIVATE-passwords.csv` (owner-readable only) and are
reused for the same email on later runs, so people keep the same password after a database reset.
Existing accounts are left alone. It also creates the permissions `rs:view`, `rs:edit` and `rs:delete`.

> Not yet automated: granting those permissions to the roles, and making record types require them,
> so Viewers are view-only. Until then any signed-in user can edit.

## Prerequisites

```powershell
pip install requests   # only dependency beyond stdlib (Python 3.9+)
```

Check `migration.config.json` has: `airtable_pat`, `airtable_base_id`, `shesha_url`, `shesha_username`, `shesha_password`, `module_namespace`.

Optional config keys:
- `domain_dir` — folder holding the backend's domain entity classes (`…/Shesha.RequirementsStudio.Domain/Domain`). Found automatically when the scripts run from the project root; set it when running elsewhere.
- `project_root` — where to search for the domain folder (default: current folder).

**Airtable token scopes:** `data.records:read`, `schema.bases:read` (also used to read collaborators), and `data.recordComments:read` (to export record comments — without it the migration still runs and the report says comments were not exported).

## Backend Compatibility (automatic)

All three scripts read the backend's C# entity classes (`schema_tools.py`) and fit `entity-map.json` to the backend that is actually running, so a version difference shows up in the reports instead of as 404s and silent gaps:

- **Projects:** backends without a `ProjectsDefinition` entity use `BaseProject` for projects (link tables such as `ModuleDefinitionProject` point at `baseProject`). The Airtable Projects table then migrates into `BaseProject` records (`projects_fallback` in `entity-map.json`), and every "Project" link uses the `baseProject` key. Each migrated record's owning `baseProject` is still the base-level BaseProject.
- **Property names:** `shesha_alternatives` lists other names a property has had (e.g. Menu `parentMenu`/`parent`); the first that exists is used.
- **Text lengths:** `[StringLength]` becomes `max_length`; longer text is truncated and reported.
- **Reference list values:** the backend's `RefListRs*` enums are read too; an `enum-map.json` value the backend doesn't have falls back to that enum's `_fallback` value and is reported.
- **Missing pieces:** a mapped table, property or link table the backend doesn't have is removed from the run and listed under **Backend Compatibility** in every report.

Without the source (no `domain_dir`), `migrate.py` probes each entity's API instead: a 404 marks the table or link table as unavailable, and a missing `ProjectsDefinition` triggers the same Projects fallback.

## Phase 1: Schema Analysis

```powershell
python .claude/skills/airtable-migration/scripts/analyze.py
```

- Fetches live Airtable schema and compares against `references/entity-map.json`
- Outputs `migration-state/{base-name}/mapping-report.md` — read this with the user
- Outputs `migration-state/{base-name}/field-issues.json` — machine-readable for debugging

**Read the report and take action on ALL issues before proceeding.** The zero data loss policy means no field may be left unmapped without explicit documented justification.

### Issue Type A — Enum value mismatch
Airtable has a singleSelect option not in `references/enum-map.json`.

**Options (ask user):**
1. Add a new value to the Shesha C# enum + create a migration → then add mapping to `enum-map.json`
2. Map to the closest existing value → update `enum-map.json` directly
3. Accept null (data loss — only if user explicitly confirms this value is not needed)

### Issue Type B — Unmapped Airtable field
Field exists in Airtable but has no Shesha property. **Per zero data loss policy, this requires action.**

**Options (ask user):**
1. Add a new property to the entity class + create a migration → add to `entity-map.json`
2. If the field is a reverse-link or attachment blob with no entity property → add to `skip_fields_by_table` with a comment

Reverse-link fields (e.g., "Used by Views", "Used by Background Jobs") are safe to skip because the link is captured from the other side (e.g., ViewDefinition.RequiredApis).

### Issue Type C — Multiple links where Shesha has single FK
E.g., Airtable "Module" is `multipleRecordLinks` but `ViewDefinition.Module` is a single FK. The migration takes only the FIRST linked record.

`analyze.py` lists these fields under **Multiple Links Into a Single FK**, and every record that actually has more than one link appears in the balancing report's **Data Warnings**.

**Options (ask user):**
1. Change entity to `IList<T>` + junction entity + migration (big change)
2. Accept first-only behaviour (warn user about potential data loss)

### Issue Type D — Schema divergence across bases
Each of the 20+ Airtable bases may have different table/field names or extra columns.

Create a `migration-state/overrides.json` to override mappings for this specific base:
```json
{
  "field_aliases": {
    "Modules": { "Module Name": "Name" }
  },
  "extra_skip_fields": {
    "Views": ["Legacy Field"]
  }
}
```
Then pass `--map migration-state/custom-map.json` if a fully custom map is needed.

## Phase 2: Review & Fix

After reviewing the report, make code changes if needed:

- **Add enum values**: Edit the relevant `RefListRs*.cs` enum file, add the new value, create a migration (use `domain-model` skill), then add the integer mapping to `references/enum-map.json`
- **Add entity properties**: Use the `domain-model` skill to add properties and create migrations
- **Update field mapping**: Edit `references/entity-map.json` (add fields to `fields`, `fk_fields`, or `mm_fields`, or to `skip_fields_by_table`)

Confirm the backend has been restarted and builds successfully before Phase 3.

## Phase 3: Migration Execution

```powershell
# Dry run first — validates transforms without writing to Shesha.
# Needs no Shesha login, and never writes id-map.json or junction-map.json,
# so it cannot affect the next live run.
python .claude/skills/airtable-migration/scripts/migrate.py --dry-run

# Live migration
python .claude/skills/airtable-migration/scripts/migrate.py

# Migrate single table (for debugging or partial re-runs)
python .claude/skills/airtable-migration/scripts/migrate.py --table "Notifications"
```

**Strategy:**
- **Pre-flight**: fits the entity map to the backend (see Backend Compatibility)
- **Pass 1**: Creates all entity records with simple fields + FK references. Saves Airtable ID → Shesha GUID in `migration-state/id-map.json`. Airtable rows with no field values at all are skipped (listed in `skipped-records.json` and the report; `--keep-empty-rows` to keep them)
- **Pass 1b**: Sets FK links whose target was created after the record itself (self-references such as Menu → Parent or Entity → Base Class, or tables later in `migration_order`)
- **Pass 2**: Creates M:M junction entity records using the ID map. Each link created is recorded in `migration-state/junction-map.json`
- **Pass 3**: Exports Airtable record comments to `comments.md` / `comments.json` (Shesha has no place for them yet; `--no-comments` to skip)
- **Pass 4**: Uploads Airtable attachments as Shesha stored files on the migrated record (see Known Mapping Decisions 5)

**Restartability**: Already-migrated records (in `id-map.json`) and links (in `junction-map.json`) are skipped. Safe to re-run after failures: no duplicate records or links. Airtable requests that time out or lose the connection are retried (up to 6 times, with a growing wait) before the run stops.

**Base-level project:** the BaseProject created for the Airtable base gets status Active and the description "Migrated from Airtable base {name} ({id})".

**No silent loss:** anything that is saved but loses data — an option missing from `enum-map.json`, text truncated by `max_length`, a second link dropped by a single FK, a link to a record that was not migrated — is listed under **Data Warnings** in the balancing report and in `warnings.json`.

**Upgrading from a run made before `junction-map.json` existed:** the script reads the links that already exist in Shesha and rebuilds `junction-map.json` first, so only missing links are created. If the link tables can't be read, it falls back to creating links only for records inserted in the current run, and says so.

## Phase 3b: Reconcile (Back-fill Missing Fields)

Use `--reconcile` when a new entity property was added AFTER the initial migration and existing records need to be updated with the missing data.

```powershell
# Reconcile all tables
python .claude/skills/airtable-migration/scripts/migrate.py --reconcile

# Reconcile a single table (e.g., after adding Mechanism to NotificationDefinition)
python .claude/skills/airtable-migration/scripts/migrate.py --reconcile --table "Notifications"
```

**How reconcile works:**
- For records already in `id-map.json`: calls UPDATE (not CREATE) with the current full field mapping
- For records NOT yet in `id-map.json`: creates them normally
- Pass 2 (junction creation): creates only links missing from `junction-map.json`, so reconcile also back-fills M:M links added to `entity-map.json` later

**When to reconcile:**
- A `multiselect_enum` or `multiselect_text` field was added to `entity-map.json` after migration
- A new entity property was added and records need the back-filled value
- The `mechanism` field on `NotificationDefinition` was populated after initial migration

## Phase 4: Balancing Report

Reports are saved to `migration-state/{base-name}/balancing-report.md` (a folder per base keeps multi-base runs organised). A top-level copy is also written to `migration-state/balancing-report.md` for quick access.

After migration, read the report and present a summary:
- Source record count vs inserted/updated count per table
- Number of failed records
- Any errors from `migration-state/{base-name}/errors.json` (each error names the Airtable table and record ID)
- Any data warnings from `migration-state/{base-name}/warnings.json`
- **Lossy Value Mappings**: Airtable options stored as a value shared with other options (e.g. "Req Ready" and "Tested" both → Done) — a BA decision
- **Airtable Comments**: exported to `comments.md`

`verify.py` then checks every record × every mapped field, the generated Name, FK links and **M:M links** (each expected link must exist in its link table). Empty rows skipped on purpose are counted separately, not as missing.

If failures exist, investigate `errors.json`, fix the root cause, and re-run Phase 3 (already-inserted records are automatically skipped).

## Supported Field Types in entity-map.json

| Type | Airtable source | Shesha storage | Notes |
|---|---|---|---|
| `text` | singleLineText, multilineText, url | `string` | Add `"max_length": N` to truncate to the entity's `StringLength`; each truncation is reported as a data warning |
| `number` | number | `int`/`decimal` | |
| `bool` | checkbox | `bool` | |
| `date` | date | `DateTime` | ISO date only (no time) |
| `enum` | singleSelect | `long?` (reflist) | Maps via `enum-map.json` |
| `multiselect_enum` | multipleSelects | `long?` (bitflags reflist) | OR-combined bitmask; enum values MUST be powers of 2 |
| `multiselect_text` | multipleSelects | `string` | Values joined with `", "` |
| `person` | singleCollaborator / multipleCollaborators | `Person` reference | Matched to an existing Person by email, then by name; if there is none, the value is kept as text through `fold_fields` and reported. Run the accounts step first |

## Entity → Airtable Table Mapping

| Airtable Table | Shesha Entity | Notes |
|---|---|---|
| (base itself) | BaseProject | Created once per migration run |
| Projects | ProjectsDefinition | |
| Modules | ModuleDefinition | |
| Releases | ReleaseDefinition | |
| Roles | RoleDefinition | |
| Entities | EntityDefinition | |
| Services | ServiceDefinition | |
| APIs | ApiDefinition | |
| Background Jobs | BackgroundJobDefinition | |
| Notifications | NotificationDefinition | |
| Config | ConfigDefinition | |
| Reports | ReportDefinition | |
| Views | ViewDefinition | |
| View Reqs | ViewRequirement | |
| Other Reqs | OtherRequirement | |
| Menu | MenuDefinition | |
| RefLists | RefListDefinition | |
| RefListItems | RefListItemDefinition | |

Full field mappings and M:M junction definitions are in `references/entity-map.json`.
Enum value mappings (Airtable option name → Shesha integer) are in `references/enum-map.json`.

## Known Mapping Decisions (Pre-documented)

1. **Status field**: every Airtable status keeps its own value. `RefListRsStatus` has ReqReady=10, ReadyForTesting=11, Tested=12, InProduction=13, PreExistingModule=14, PartiallyImplemented=15, FullyImplemented=16, Implemented=17, Ready=18 (added to the backend 2026-12-15), and `RefListRsReleaseStatus` has Todo=7, ReqReady=8, ReadyForTesting=9, Tested=10, InProduction=11. On a backend without those values, `adapt_enum_map` uses each enum's `_fallback` (the old mapping, e.g. Req Ready→Done) and the reports list it under Lossy Value Mappings.

1b. **"N/A" options**: `RefListRsEntityType` NotApplicable=6 and `RefListRsItemType` NotApplicable=5 store N/A as N/A (blank on backends without them).

2. **ServiceType**: Airtable uses "Entity CRUD Service"/"Custom Service" (behaviour types), Shesha uses transport types. Maps to EntityCrud=6 and Custom=7 in `RefListRsServiceType`.

3. **ReportType**: "Excel Download" → ExcelDownload(6), "Pdf Report" → PdfReport(7) in `RefListRsReportType`.

4. **ViewType**: "Picker"→Picker(7), "Workflow"→Workflow(8). All mapped.

5. **Attachments**: Airtable `multipleAttachments` fields are uploaded in pass 4 as Shesha stored files owned by the migrated record (`POST /api/StoredFile/Upload` with `ownerId` + `ownerType`). `attachment-map.json` prevents duplicate uploads. They show on any form that has a file list for the record — add one in the form designer where missing. `--no-attachments` (or `"migrate_attachments": false`) skips this.

6. **Notification Mechanism**: Airtable `multipleSelects` field → `RefListRsNotificationType` bitflags (Email=1, SMS=2, Push=4, InApp=8, Webhook=16, SignalR=32). Stored as `MechanismLkp` bigint. If records were migrated before mechanism was added, run `--reconcile --table "Notifications"` to back-fill.

7. **API Other Standard Restrictions**: Airtable `multipleSelects` (e.g., "Restrict by Facility Context") → joined as comma-separated string into `ApiDefinition.OtherStandardRestrictions` (max 500 chars). If records were migrated before this was added, run `--reconcile --table "APIs"`.

8. **View Reqs "Name"**: The Airtable "View Reqs" table has no "Name" field. `ViewRequirement.Name` is built as `{Num} - {Requirement}` (`name_prefix_field` + `name_field`), cut to the property's length, so the Airtable requirement number is kept. `--reconcile` fills it in on records migrated before this existed.

10. **Fields with no property of their own (`fold_fields`)**: kept as labelled lines in a text property instead of being dropped — Views "Owner" and "Process Type" → `notes` ("Owner: Melissa Ndlovu"); Releases "Release Namev", "Start Date", "BA", "Dev", "Tester" → `description`. People fields (`singleCollaborator`) are no longer skipped by type, so `analyze.py` lists any that are neither mapped nor folded.

11. **Fields mapped after review against the backend source**: Background Jobs "Logic / Requirements", "Triggering Schedule", and links "Uses Notification Templates" / "Uses Configs" / "Uses Other Reqs" (`BackgroundJobUsedNotification` etc.); Reports "Report Filters", "Report Layout", "Data Filtering Logic"; View Reqs "Separate DevOps Card"; RefListItems "Status"; Menu "View to Link to" (`MenuDefinitionLinkedView`); Config "Logic / Requirements" → `logicRequirements`.

12. **Comments**: Airtable record comments are exported to `comments.md` (with author and date), not stored in Shesha. Open question: store them as Shesha Notes on each record.

9. **Reverse-link fields (skipped)**: Fields like "Used by Views", "Used by Background Jobs", "Used by View Reqs" are Airtable reverse-link computed fields — they have no data of their own. The relationship is captured from the owning side (e.g., ViewDefinition.RequiredApis). These are the ONLY legitimately skippable fields under the zero data loss policy.

## Multi-Base Strategy

For each of the 20+ Airtable bases:
1. Update `migration.config.json` with the new `airtable_base_id`
2. Run Phase 1 to check for schema differences in that base
3. If different table/field names exist, create `migration-state/overrides.json`
4. Run Phase 3 — each base gets its own `BaseProject` record; the `id-map.json` accumulates cross-base state
5. Reports save to `migration-state/{base-name}/` — separate folder per base keeps them organised

To reset and re-migrate a specific base, delete its entries from `id-map.json` (the Airtable record IDs starting with `rec...` for that base, plus the `BASE_{baseId}` key) and the matching entries from `junction-map.json` (keys are `Junction|recThis|recOther`).
