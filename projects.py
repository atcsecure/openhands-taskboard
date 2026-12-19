"""Stable Taskboard project and epic identities and the read-only inventory."""

import json
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

MAX_ID = 2**53 - 1  # Keep identifiers exact for JavaScript clients.
ID = Annotated[int, Field(strict=True, gt=0, le=MAX_ID)]
PathID = Annotated[int, Path(gt=0, le=MAX_ID)]
FilterID = Annotated[int | None, Query(gt=0, le=MAX_ID)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=MAX_ID)]
Revision = Annotated[str | None, Query(pattern=r"^[a-f0-9]{32}$")]


def now():
    return datetime.now(timezone.utc).isoformat()


def _valid_label(value, maximum):
    # Alloyium bounds JavaScript strings by UTF-16 units.
    return (isinstance(value, str) and bool(value.strip()) and "\0" not in value
            and len(value.encode("utf-16-le")) <= 2 * maximum)


def _check_generated(identifier):
    if not 0 < identifier <= MAX_ID:
        raise HTTPException(409, "No safe numeric catalog IDs remain")


def _columns(conn, table):
    return {row["name"]: row for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_columns(conn, table, optional):
    columns = _columns(conn, table)
    for name, definition in optional.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        elif definition == "INTEGER" and "INT" not in columns[name]["type"].upper():
            raise RuntimeError(f"Unsupported {table}.{name} schema. Map it to an integer ID first.")


def _prepare(conn, table, label, optional):
    """Accept compatible pre-existing catalogs. Never rebuild or renumber them."""
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
        id INTEGER PRIMARY KEY AUTOINCREMENT, {label} TEXT NOT NULL
    )""")
    cols = _columns(conn, table)
    if (label not in cols or "id" not in cols or cols["id"]["type"].upper() != "INTEGER"
            or [key for key in cols if cols[key]["pk"]] != ["id"]
            or any(c["notnull"] and c["dflt_value"] is None
                   for key, c in cols.items() if key not in {"id", label, *optional})):
        raise RuntimeError(f"Unsupported {table} schema. Back up and map the existing catalog before upgrading.")
    _add_columns(conn, table, optional)
    if table == "epics" and "state" in cols and "status" not in cols:
        conn.execute("UPDATE epics SET status=state WHERE state IS NOT NULL")
    if table == "epics":
        conn.execute("UPDATE epics SET status='Open' WHERE status IS NULL OR trim(status) = ''")
    stamp = now()
    conn.execute(f"""UPDATE {table}
                     SET created_at = coalesce(created_at, updated_at, ?),
                         updated_at = coalesce(updated_at, created_at, ?)
                     WHERE created_at IS NULL OR updated_at IS NULL""", (stamp, stamp))


def _validate_catalog(conn):
    for table, column, maximum in (("projects", "name", 200), ("epics", "title", 512)):
        extras = ", status" if table == "epics" else ""
        for row in conn.execute(f"SELECT id, {column}, created_at, updated_at{extras} FROM {table}"):
            if (not 0 < row["id"] <= MAX_ID or not _valid_label(row[column], maximum)
                    or (table == "epics" and not _valid_label(row["status"], 48))):
                raise RuntimeError(f"Invalid {table} identity, label or status")
            for key in ("created_at", "updated_at"):
                try:
                    when = datetime.fromisoformat(row[key].replace("Z", "+00:00"))
                    if when.year < 1970:
                        raise ValueError
                except (ValueError, AttributeError, TypeError) as exc:
                    raise RuntimeError(f"Invalid {table} {key}. Expected an ISO timestamp.") from exc


def _install_triggers(conn):
    # Reading the generation and page in one SQLite read transaction makes a
    # multi-request import restartable even with concurrent board edits.
    for table in ("projects", "epics"):
        for operation in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS inventory_{table}_{operation}
                AFTER {operation} ON {table} BEGIN
                UPDATE taskboard_inventory SET revision=lower(hex(randomblob(16)));
            END""")
    # All status-changing paths (including move, start-work and stop-work)
    # invalidate the same inventory. Private edits alone do not affect it.
    events = [
        ("insert", "INSERT", "NEW.epic_id IS NOT NULL", "NEW.epic_id"),
        ("delete", "DELETE", "OLD.epic_id IS NOT NULL", "OLD.epic_id"),
        ("update", "UPDATE OF status, epic_id",
         "OLD.status IS NOT NEW.status OR OLD.epic_id IS NOT NEW.epic_id", "OLD.epic_id, NEW.epic_id"),
    ]
    for name, event, changed, ids in events:
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS inventory_task_{name}
            AFTER {event} ON tasks WHEN {changed} BEGIN
            UPDATE epics SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE id IN ({ids});
        END""")


def board_link(conn, board, project_name, *, historical=False):
    link = conn.execute(
        "SELECT project_id, epic_id FROM taskboard_board_links WHERE board=?", (board,)
    ).fetchone()
    if link:
        return link["project_id"], link["epic_id"]
    if not board or not board.strip():
        return None, None
    name = project_name if board == "tasks" else board
    if not _valid_label(name, 200) or not _valid_label(board, 512):
        raise HTTPException(422, "Map this board to a project and epic before importing its tasks")
    created = updated = now()
    if historical:
        oldest, latest = conn.execute("""
            SELECT min(julianday(created_at)), max(julianday(updated_at))
            FROM tasks WHERE board=? AND project_id IS NULL AND epic_id IS NULL
        """, (board,)).fetchone()
        if oldest or latest:
            def iso(value):
                return conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ',?)", (value,)).fetchone()[0]
            created, updated = iso(oldest or latest), iso(latest or oldest)
    project = conn.execute(
        "INSERT INTO projects(name,created_at,updated_at,description,git_url,git_branch) VALUES(?,?,?,'','','main')",
        (name, created, updated)
    ).lastrowid
    epic = conn.execute(
        """INSERT INTO epics(project_id,title,created_at,updated_at,status,description,priority,tags)
           VALUES(?,?,?,?,'Open','','Medium','[]')""", (project, board, created, updated)
    ).lastrowid
    _check_generated(project)
    _check_generated(epic)
    conn.execute("INSERT INTO taskboard_board_links(board,project_id,epic_id,rollup) VALUES(?,?,?,1)",
                 (board, project, epic))
    return project, epic


def init_projects(conn, project_name, *, before_backfill=None):
    """Called inside init_db's single write transaction, including operator import."""
    if not conn.in_transaction:
        raise RuntimeError("Project migration requires a transaction")
    columns = _columns(conn, "tasks")
    if (not {"id", "title", "status", "created_at", "updated_at"} <= columns.keys()
            or columns["id"]["type"].upper() != "INTEGER" or not columns["id"]["pk"]):
        raise RuntimeError("Unsupported tasks schema. Map existing fields before upgrading.")
    _add_columns(conn, "tasks", {
        "description": "TEXT DEFAULT ''", "priority": "TEXT DEFAULT 'Medium'",
        "agent": "TEXT DEFAULT 'Unassigned'", "due_date": "TEXT",
        "board": "TEXT DEFAULT 'tasks'", "source_file": "TEXT", "source_ref": "TEXT",
        "project_id": "INTEGER", "epic_id": "INTEGER",
    })
    common = {"created_at": "TEXT", "updated_at": "TEXT", "description": "TEXT DEFAULT ''"}
    _prepare(conn, "projects", "name", {**common, "git_url": "TEXT DEFAULT ''", "git_branch": "TEXT DEFAULT 'main'"})
    _prepare(conn, "epics", "title", {
        **common, "project_id": "INTEGER", "status": "TEXT DEFAULT 'Open'",
        "priority": "TEXT DEFAULT 'Medium'", "owner": "TEXT", "tags": "TEXT DEFAULT '[]'",
    })
    conn.execute("""CREATE TABLE IF NOT EXISTS taskboard_board_links (
        board TEXT PRIMARY KEY, project_id INTEGER, epic_id INTEGER NOT NULL,
        rollup INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS taskboard_inventory (
        id INTEGER PRIMARY KEY CHECK(id=1), revision TEXT NOT NULL
    )""")
    for table, field in (("tasks", "project_id"), ("tasks", "epic_id"), ("tasks", "board"),
                         ("epics", "project_id"), ("taskboard_board_links", "epic_id"),
                         ("comments", "task_id"), ("action_items", "task_id")):
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_{field} ON {table}({field})")
    first_run = not conn.execute("SELECT 1 FROM taskboard_inventory").fetchone()
    if before_backfill:
        before_backfill(conn)
    if first_run:
        # Older move requests could clear status. Keep such work open
        # without changing historical timestamps or known task fields.
        conn.execute("""UPDATE tasks SET
            status=CASE WHEN status IS NULL OR trim(status)='' THEN 'Backlog' ELSE status END,
            description=coalesce(description,''), priority=coalesce(priority,'Medium'),
            agent=coalesce(agent,'Unassigned')
            WHERE status IS NULL OR trim(status)='' OR description IS NULL
               OR priority IS NULL OR agent IS NULL""")
        # Restore unambiguous membership first. Never match on a project or
        # epic title. After this upgrade explicit null assignments stay null.
        conn.execute("""UPDATE tasks SET project_id=(
            SELECT project_id FROM epics WHERE id=tasks.epic_id
        ) WHERE project_id IS NULL AND epic_id IS NOT NULL""")
    # Validate existing and explicitly seeded links BEFORE allocating new IDs.
    # An orphan must never silently adopt a newly generated parent.
    if conn.execute("""SELECT 1 FROM epics e LEFT JOIN projects p ON p.id=e.project_id
                       WHERE e.project_id IS NOT NULL AND p.id IS NULL LIMIT 1""").fetchone():
        raise RuntimeError("Existing epic refers to a missing project")
    for table in ("tasks", "taskboard_board_links"):
        if conn.execute(f"""SELECT 1 FROM {table} t
                            LEFT JOIN projects p ON p.id=t.project_id LEFT JOIN epics e ON e.id=t.epic_id
                            WHERE (t.project_id IS NOT NULL AND p.id IS NULL)
                            OR (t.epic_id IS NOT NULL AND (e.id IS NULL OR e.project_id IS NOT t.project_id))
                            LIMIT 1""").fetchone():
            raise RuntimeError(f"Invalid or conflicting {table} project and epic assignments")
    if first_run:
        boards = conn.execute("""SELECT DISTINCT board FROM tasks
            WHERE project_id IS NULL AND epic_id IS NULL AND trim(board) != '' ORDER BY board""").fetchall()
        for row in boards:
            board = row["board"]
            project, epic = board_link(conn, board, project_name, historical=True)
            conn.execute("""UPDATE tasks SET project_id=?, epic_id=?
                            WHERE board=? AND project_id IS NULL AND epic_id IS NULL""", (project, epic, board))
        conn.execute("INSERT INTO taskboard_inventory VALUES(1,lower(hex(randomblob(16))))")
    _validate_catalog(conn)
    _install_triggers(conn)


def assignment(conn, fields, current=None):
    """Resolve explicit null, omitted IDs and changes of project consistently."""
    project = fields.get("project_id", current["project_id"] if current else None)
    epic = fields.get("epic_id", current["epic_id"] if current else None)
    if current and "epic_id" not in fields and project != current["project_id"]:
        epic = None
    if epic is not None:
        row = conn.execute("SELECT project_id FROM epics WHERE id=?", (epic,)).fetchone()
        if not row:
            raise HTTPException(422, "Unknown epic")
        if "project_id" in fields and row["project_id"] != project:
            raise HTTPException(422, "Epic does not belong to this project")
        project = row["project_id"]
    if project is not None and not conn.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone():
        raise HTTPException(422, "Unknown project")
    return project, epic


# Projected columns are explicit. A sync reader must never see the repository,
# private descriptions, owner, metadata, individual tasks or comments.
PROJECT = "id, name, created_at, updated_at"
EPIC = """id, project_id, title, created_at, updated_at,
    (SELECT count(*) FROM tasks WHERE epic_id=epics.id AND status='Blocked') AS blocked,
    CASE WHEN EXISTS (SELECT 1 FROM taskboard_board_links WHERE epic_id=epics.id AND rollup=1)
        THEN CASE
            WHEN EXISTS (SELECT 1 FROM tasks WHERE epic_id=epics.id AND status='Blocked') THEN 'Blocked'
            WHEN EXISTS (SELECT 1 FROM tasks WHERE epic_id=epics.id AND status NOT IN ('Done','Cancelled','Closed')) THEN 'Open'
            WHEN EXISTS (SELECT 1 FROM tasks WHERE epic_id=epics.id) THEN 'Done'
            ELSE 'Open' END
        ELSE status END AS status"""


def _select(conn, table, *, private=False, where="", args=(), limit=-1, offset=0):
    columns = PROJECT if table == "projects" else EPIC
    if private:
        if table == "projects":
            columns += ", description, git_url, git_branch"
        else:
            columns += """, description, owner, priority, tags,
                EXISTS (SELECT 1 FROM taskboard_board_links
                        WHERE epic_id=epics.id AND rollup=1) AS auto_status"""
    rows = conn.execute(f"SELECT {columns} FROM {table} {where} ORDER BY id LIMIT ? OFFSET ?",
                        (*args, limit, offset))
    result = [dict(row) for row in rows]
    if private and table == "epics":
        for item in result:
            item["auto_status"] = bool(item["auto_status"])
            try:
                tags = json.loads(item["tags"] or "[]")
                item["tags"] = tags if isinstance(tags, list) else []
            except ValueError:
                item["tags"] = []
    return result


def inventory(conn):
    """Return only fields suitable for a scoped Alloyium snapshot."""
    return _select(conn, "projects"), _select(conn, "epics")


def _detail(conn, table, record_id, private):
    rows = _select(conn, table, private=private, where="WHERE id=?", args=(record_id,))
    if not rows:
        raise HTTPException(404, "Project or epic not found")
    return rows[0]


def _page(conn, table, private, limit, offset, revision, where="", args=()):
    conn.execute("BEGIN")
    current = conn.execute("SELECT revision FROM taskboard_inventory WHERE id=1").fetchone()[0]
    if revision is not None and revision != current:
        raise HTTPException(409, "Inventory changed. Restart at the first page.")
    total = conn.execute(f"SELECT count(*) FROM {table} {where}", args).fetchone()[0]
    rows = _select(conn, table, private=private, where=where, args=args, limit=limit, offset=offset)
    return {table: rows, "inventory_version": 1, "revision": current, "total": total,
            "limit": limit, "offset": offset, "has_more": offset + len(rows) < total}


def _label(maximum):
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=maximum)]


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def values(self, *, partial):
        data = self.model_dump(exclude_unset=partial)
        if any(v is None and k not in ("project_id", "owner") for k, v in data.items()):
            raise HTTPException(422, "A non-null value is required")
        for key, maximum in (("name", 200), ("title", 512), ("status", 48)):
            if key in data and not _valid_label(data[key], maximum):
                raise HTTPException(422, f"Invalid {key}")
        if "tags" in data:
            data["tags"] = json.dumps(data["tags"])
        return data


class ProjectEdit(_Payload):
    name: _label(200) | None = None
    description: str = Field(default="", max_length=8000)
    git_url: str = Field(default="", max_length=2048)
    git_branch: _label(255) = "main"


class ProjectCreate(ProjectEdit):
    name: _label(200)


class EpicEdit(_Payload):
    title: _label(512) | None = None
    project_id: ID | None = None
    status: _label(48) = "Open"
    description: str = Field(default="", max_length=32768)
    priority: _label(48) = "Medium"
    owner: _label(100) | None = None
    tags: list[_label(100)] = Field(default_factory=list, max_length=100)


class EpicCreate(EpicEdit):
    title: _label(512)


def _write(conn, table, payload, record_id=None):
    # SQL identifiers below come only from the explicit Pydantic fields.
    fields = payload.values(partial=record_id is not None)
    if not fields:
        raise HTTPException(422, "No fields to change")
    conn.execute("BEGIN IMMEDIATE")
    if "project_id" in fields:
        assignment(conn, fields)
    fields["updated_at"] = now()
    if record_id is None:
        fields["created_at"] = fields["updated_at"]
        columns = ", ".join(fields)
        placeholders = ", ".join("?" for _ in fields)
        record_id = conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
                                 tuple(fields.values())).lastrowid
        _check_generated(record_id)
    else:
        assignments = ", ".join(f"{key}=?" for key in fields)
        result = conn.execute(f"UPDATE {table} SET {assignments} WHERE id=?", (*fields.values(), record_id))
        if not result.rowcount:
            raise HTTPException(404, "Project or epic not found")
        if table == "epics":
            if "status" in fields:
                conn.execute("UPDATE taskboard_board_links SET rollup=0 WHERE epic_id=?", (record_id,))
            if "project_id" in fields:
                # Move the whole epic, including the legacy automatic assignment.
                for child in ("tasks", "taskboard_board_links"):
                    conn.execute(f"UPDATE {child} SET project_id=? WHERE epic_id=?",
                                 (fields["project_id"], record_id))
    item = _detail(conn, table, record_id, private=True)
    conn.commit()
    return item


def router(get_db, manager, authorize):
    api = APIRouter(prefix="/api")

    def reader(request: Request):
        if request.state.inventory_scope is None:
            authorize(request)
        return request.state.inventory_scope

    def detail(table, record_id, scope):
        with get_db() as conn:
            item = _detail(conn, table, record_id, private=scope is None)
            parent = record_id if table == "projects" else item["project_id"]
            if scope not in (None, "all") and parent not in scope:
                raise HTTPException(404, "Project or epic not found")
            return item

    def page(table, scope, limit, offset, revision, filters, args):
        if scope not in (None, "all"):
            column = "id" if table == "projects" else "project_id"
            filters.append(f"{column} IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(scope))
        where = "WHERE " + " AND ".join(filters) if filters else ""
        with get_db() as conn:
            return _page(conn, table, scope is None, limit, offset, revision, where, args)

    @api.get("/projects")
    def projects(limit: Limit = 100, offset: Offset = 0, revision: Revision = None,
                 name_filter: str | None = None, id: FilterID = None, scope=Depends(reader)):
        filters, args = [], []
        if name_filter:
            filters.append("instr(lower(name),lower(?)) > 0")
            args.append(name_filter)
        if id is not None:
            filters.append("id=?")
            args.append(id)
        return page("projects", scope, limit, offset, revision, filters, args)

    @api.get("/epics")
    def epics(limit: Limit = 100, offset: Offset = 0, revision: Revision = None,
              project_id: FilterID = None, unassigned: bool = False, scope=Depends(reader)):
        filters, args = [], []
        if project_id is not None:
            if unassigned:
                raise HTTPException(422, "Choose a project or unassigned epics")
            filters.append("project_id=?")
            args.append(project_id)
        if unassigned:
            filters.append("project_id IS NULL")
        return page("epics", scope, limit, offset, revision, filters, args)

    @api.get("/projects/{project_id}")
    def project(project_id: PathID, scope=Depends(reader)):
        return detail("projects", project_id, scope)

    @api.get("/epics/{epic_id}")
    def epic(epic_id: PathID, scope=Depends(reader)):
        return detail("epics", epic_id, scope)

    async def write(table, payload, record_id=None):
        with get_db() as conn:
            result = _write(conn, table, payload, record_id)
        await manager.broadcast({"type": "inventory_updated"})
        return result

    @api.post("/projects", status_code=201, dependencies=[Depends(authorize)])
    async def create_project(payload: ProjectCreate):
        return await write("projects", payload)

    @api.patch("/projects/{project_id}", dependencies=[Depends(authorize)])
    async def edit_project(project_id: PathID, payload: ProjectEdit):
        return await write("projects", payload, project_id)

    @api.post("/epics", status_code=201, dependencies=[Depends(authorize)])
    async def create_epic(payload: EpicCreate):
        return await write("epics", payload)

    @api.patch("/epics/{epic_id}", dependencies=[Depends(authorize)])
    async def edit_epic(epic_id: PathID, payload: EpicEdit):
        return await write("epics", payload, epic_id)

    return api
