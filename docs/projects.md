# Bring existing work into Projects

This guide covers the public Taskboard and the [Alloyium project registry](https://github.com/Alloyium-ai/alloyium/blob/main/docs/projects.md). Taskboard owns its project and epic IDs and membership. Alloyium keeps the team’s handoffs, decisions and local assignments. Sync is read-only and off by default.

## Upgrade an existing board

Stop the old application and take a restorable SQLite backup of `data/tasks.db` before starting the new image. Keep the old code and backup together. If you use SQLite WAL, use SQLite’s backup command or a consistent copy of the entire stopped data directory. Keep backups outside the checkout. To roll back, stop the new version and restore the old database and code as a pair.

**Preview first if you have a separate catalog.** Startup automatically runs the upgrade. If older systems already assigned numeric IDs, supply the [catalog and board mapping](#keep-ids-from-another-catalog) before the first new start. Run these commands at the repository root with the same `.env` as the service.

```sh
docker compose build taskboard
docker compose run --rm --no-deps taskboard python catalog.py migrate
```

The preview runs the actual migration on a temporary SQLite backup and reports counts and board mappings. Review it privately. The command below commits the same migration and starts the service.

```sh
docker compose run --rm --no-deps taskboard python catalog.py migrate --apply
docker compose up -d taskboard
```

| Existing data | Result |
| --- | --- |
| Compatible SQLite `projects` and `epics` tables | Existing positive integer IDs are kept, including same-name projects, empty projects, closed epics and epics without a parent. Conflicting identities or links stop the upgrade. |
| Tasks with explicit membership | Existing links are preserved. A task with only an epic inherits that epic’s parent when available. |
| Unassigned tasks with a nonblank `board` value | Each distinct board receives a persistent project and epic. The default `tasks` board uses `PROJECT_NAME` for the project name. Other projects use the board label. A supplied mapping takes precedence. |
| Blank board, no existing link | The task stays unassigned. Use **All boards** to review it. |
| Missing or blank task status | The task returns to Backlog with its original timestamps. |
| Later restarts | A migration marker prevents a second automatic assignment. Renames retain the original IDs. |

Automatic board epics follow their tasks. A blocked task takes precedence, an unfinished task keeps the epic open and an entirely completed set marks it done. An explicit status edit switches the epic to manual status. Moving an epic changes the project for its member tasks. Repeated titles never establish identity.

## Keep IDs from another catalog

Create a private `data/catalog-seed.json` using reviewed labels and positive integer IDs. Include the full project and epic counts. The optional `boards` list maps an exact existing SQLite board label to an imported pair. Multiple boards may share one epic. Include no credentials, task text, descriptions or repository paths.

```json
{
  "projectCount": 2,
  "epicCount": 2,
  "projects": [{"id": 17, "name": "Import recovery"}, {"id": 28, "name": "New workspace"}],
  "epics": [
    {"id": 33, "projectId": 17, "title": "Restore imports", "state": "Done", "updated": 1714521600000},
    {"id": 42, "projectId": null, "title": "Awaiting triage", "state": "Open"}
  ],
  "boards": [{"board": "tasks", "projectId": 17, "epicId": 33}]
}
```

`updated` is optional UTC time in Unix milliseconds. The board derives blocked counts from its tasks. It never imports tasks or changes their private fields from this file. Omit `boards` if you only have a catalog. A conflicting ID, mismatched relationship or missing mapped board rejects the transaction. An identical replay leaves existing records alone.

```sh
docker compose run --rm --no-deps taskboard python catalog.py migrate --from-json data/catalog-seed.json
docker compose run --rm --no-deps taskboard python catalog.py migrate --from-json data/catalog-seed.json --apply
docker compose up -d taskboard
```

For a native installation, run `python catalog.py --database /path/to/tasks.db migrate` with the same options and the service environment. Supply the database option before the subcommand. The CLI uses `data/tasks.db` by default. Keep the database offline during migration.

## Work with projects

The default view shows the original task board. Use the **Project** picker to search across boards, then select an epic or view the project’s full task list. The numeric ID distinguishes matching labels. Use the adjacent add and edit buttons to create a project, rename it or organize epics. The task editor can change a card’s project and epic. If the board requests an interactive key, use `TASKBOARD_API_KEY`. It remains in that tab’s memory until reload.

**Upgrading API clients.** With an interactive key set, clients need it for task list, detail, create, update, delete, move, start-work and stop-work requests as well as project and epic management. Configure the authorized HTTP client to inject it via the Authorization bearer header or the X-API-Key header. Keep it out of agent prompts, URLs and command history. Use a separate reader token for sync. Review existing automation before enabling a key on a previously unkeyed installation.

## Send a private snapshot to Alloyium

Choose one workspace unit approved to see the selected projects. Find its tenant and unit IDs in [the Alloyium setup guide](https://github.com/Alloyium-ai/alloyium/blob/main/docs/project-sync.md). Set `TENANT` and `UNIT` locally. Keep the source label stable across snapshot and live imports. A different label represents a different source.

```sh
docker compose run --rm --no-deps taskboard python catalog.py export \
  --tenant "$TENANT" --unit "$UNIT" --source engineering-board \
  --project 17 --project 28 --out data/inventory.json
```

Repeat `--project` for each approved project. Use `--all` only if the entire catalog, including unassigned epics, is approved. The command creates a new private file and refuses to overwrite any existing path. The file contains IDs, names, titles, dates, membership, status and blocked counts. Inspect it privately and move it to Alloyium’s private sync directory with mode `0600` under the workspace service owner. Preview the counts in Alloyium before applying. The [sync guide](https://github.com/Alloyium-ai/alloyium/blob/main/docs/project-sync.md#preview-apply-and-refresh) covers the exact commands and scheduled refresh.

## Enable the HTTPS reader

1. Configure a private interactive `TASKBOARD_API_KEY` and a **different**, randomly generated `TASKBOARD_SYNC_TOKEN`. Use a secret manager or private service environment. Set `TASKBOARD_SYNC_PROJECTS=17,28` to restrict the token to those IDs. Only use `all` for an explicitly approved full catalog, including future projects and unassigned epics.
2. Keep Taskboard private. Expose only the required inventory GET routes through an HTTPS reverse proxy to the Alloyium reader. Restrict the proxy and allowed client IPs. The new reader credential does not secure unrelated legacy HTTP and WebSocket routes.
3. Supply the raw reader token to Alloyium in its dedicated private file. Use the same ID selection, workspace and source as the snapshot. The reader never needs your interactive key, agent gateway token or a user session.
4. Run Alloyium’s dry run, apply and verify the project and epic counts. Repeat an unchanged apply to check for duplicates. After a rename or status edit, verify that the same IDs are updated.

Revoking the token stops future imports. Previously shared workspace records are retained. Change access in Alloyium if the audience changes.

## HTTP contract

| Method and path | Behavior |
| --- | --- |
| `GET /api/projects` and `GET /api/projects/{id}` | Project list and individual project. |
| `GET /api/epics` and `GET /api/epics/{id}` | Epic list and individual epic. Select one parent with `project_id` or use `unassigned=true` for epics without a parent. |
| `POST /api/projects` and `PATCH /api/projects/{id}` | Create or update a project using the interactive credential. Supply `name` when creating. |
| `POST /api/epics` and `PATCH /api/epics/{id}` | Supply `title` when creating. Use `project_id` to link or move an epic, or `null` to unlink it. |
| `GET /api/tasks`, `POST /api/tasks` and `PATCH /api/tasks/{id}` | Filter or assign with `project_id` and `epic_id`. An inconsistent pair is rejected. Task content stays outside the inventory. |

The reader uses `Authorization: Bearer` with its dedicated token. Project and epic list responses contain `inventory_version: 1`, a `revision`, `limit`, `offset`, `total`, `has_more` and a `projects` or `epics` array. Use up to 100 records per page and pass the first revision as `revision` on every later page across both lists. If a concurrent edit returns HTTP 409, discard the partial batch and start at the first page. Only publish a complete batch.

## Run checks locally

Use Python 3.11 or later with `requirements.txt` installed. Browser checks use Node 24 and Chrome or Chromium. The tests start their own disposable board.

```sh
python -m unittest discover -s tests -v
npm install --ignore-scripts --no-save --no-package-lock --no-audit playwright@1.66.0
PYTHON="$(command -v python)" QA_CHROMIUM="$(command -v chromium)" node tests/board-ui.mjs
```

Run the [cross-repository test](https://github.com/Alloyium-ai/alloyium/blob/main/docs/project-sync.md#verify-both-repositories) to exercise the complete SQLite to HTTPS to PostgreSQL path and check an Atlas session.
