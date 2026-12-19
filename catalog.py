"""Operator tools for upgrading a board and exporting an Alloyium inventory."""
import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

MAX_BYTES = 16 * 1024 * 1024
MAX_ROWS = 25000
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
Identity = Annotated[int, Field(gt=0, le=9007199254740991)]
Stamp = Annotated[int, Field(ge=0, le=253402300799999)]


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Project(Record):
    id: Identity
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    updated: Stamp | None = None


class Epic(Record):
    id: Identity
    projectId: Identity | None
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
    state: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48)]
    updated: Stamp | None = None
    blocked: int = Field(default=0, ge=0)


class Board(Record):
    board: str = Field(min_length=1)
    projectId: Identity
    epicId: Identity


class Catalog(Record):
    projectCount: int
    epicCount: int
    projects: list[Project] = Field(max_length=MAX_ROWS)
    epics: list[Epic] = Field(max_length=MAX_ROWS)
    boards: list[Board] = Field(default_factory=list, max_length=MAX_ROWS)
    tenant: str | None = None
    unit: str | None = None
    source: str | None = None

    def check(self):
        # JavaScript validates lengths in UTF-16 code units.
        for p in self.projects:
            if len(p.name.encode("utf-16-le")) > 400:
                raise ValueError("Project name exceeds 200 UTF-16 units")
        for e in self.epics:
            if len(e.title.encode("utf-16-le")) > 1024 or len(e.state.encode("utf-16-le")) > 96:
                raise ValueError("Epic title or state exceeds the workspace limit")
        pids = {row.id for row in self.projects}
        parents = {row.id: row.projectId for row in self.epics}
        if not (self.projectCount == len(pids) == len(self.projects)
                and self.epicCount == len(parents) == len(self.epics)):
            raise ValueError("Incomplete catalog or repeated ID")
        if any(pid is not None and pid not in pids for pid in parents.values()):
            raise ValueError("Missing project for an epic")
        if len({row.board for row in self.boards}) != len(self.boards):
            raise ValueError("Board mapped twice")
        if any(parents.get(row.epicId) != row.projectId for row in self.boards):
            raise ValueError("Board mapping does not match an epic and its project")


def iso(ms):
    instant = datetime.now(timezone.utc) if ms is None else EPOCH + timedelta(milliseconds=ms)
    return instant.isoformat(timespec="milliseconds")


def millis(stamp):
    instant = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return (instant - EPOCH) // timedelta(milliseconds=1)


def seed(conn, catalog):
    # Never overwrite an existing record, even when the incoming name matches
    # a different ID. Exact replays preserve local descriptions and timestamps.
    for p in catalog.projects:
        existing = conn.execute("SELECT name FROM projects WHERE id=?", (p.id,)).fetchone()
        if existing:
            if existing[0] != p.name:
                raise ValueError(f"Project ID {p.id} already has a different name")
            continue
        stamp = iso(p.updated)
        conn.execute("INSERT INTO projects (id, name, created_at, updated_at,description,git_url,git_branch) VALUES (?,?,?,?,'','','main')",
                     (p.id, p.name, stamp, stamp))
    for e in catalog.epics:
        existing = conn.execute("SELECT project_id,title,status FROM epics WHERE id=?", (e.id,)).fetchone()
        if existing:
            if tuple(existing) != (e.projectId, e.title, e.state):
                raise ValueError(f"Epic ID {e.id} already has different metadata")
            continue
        stamp = iso(e.updated)
        conn.execute("INSERT INTO epics (id,project_id,title,status,created_at,updated_at,description,priority,tags) "
                     "VALUES (?,?,?,?,?,?,'','Medium','[]')",
                     (e.id, e.projectId, e.title, e.state, stamp, stamp))
    for link in catalog.boards:
        old = conn.execute("SELECT project_id,epic_id FROM taskboard_board_links WHERE board=?",
                           (link.board,)).fetchone()
        if old:
            if tuple(old) != (link.projectId, link.epicId):
                raise ValueError("An existing board mapping conflicts with this catalog")
            continue
        if not conn.execute("SELECT 1 FROM tasks WHERE board=? LIMIT 1", (link.board,)).fetchone():
            raise ValueError("Cannot map a board absent from this database")
        conn.execute("INSERT INTO taskboard_board_links (board,project_id,epic_id,rollup) VALUES (?,?,?,0)",
                     (link.board, link.projectId, link.epicId))


def read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def migrate(path, catalog, apply):
    # A dry run executes the actual upgrade against a consistent temporary
    # copy, including uncheckpointed SQLite WAL records.
    with redirect_stdout(sys.stderr):
        import app
    with tempfile.TemporaryDirectory() as scratch:
        previous = app.DB_PATH
        try:
            app.DB_PATH = path if apply else Path(scratch) / "preview.sqlite"
            if not apply and path.exists():
                with closing(read_only(path)) as src, closing(sqlite3.connect(app.DB_PATH)) as target:
                    src.backup(target)
            app.init_db(before_backfill=(lambda db: seed(db, catalog)) if catalog else None)
            with app.get_db() as conn:
                conn.execute("BEGIN")
                return {
                    "mode": "applied" if apply else "preview",
                    "projects": conn.execute("SELECT count(*) FROM projects").fetchone()[0],
                    "epics": conn.execute("SELECT count(*) FROM epics").fetchone()[0],
                    "unlinkedEpics": conn.execute("SELECT count(*) FROM epics WHERE project_id IS NULL").fetchone()[0],
                    "tasks": conn.execute("SELECT count(*) FROM tasks").fetchone()[0],
                    "linkedTasks": conn.execute("SELECT count(*) FROM tasks WHERE epic_id IS NOT NULL").fetchone()[0],
                    "boardMappings": [dict(r) for r in conn.execute(
                        "SELECT board,project_id,epic_id FROM taskboard_board_links ORDER BY board")],
                }
        finally:
            app.DB_PATH = previous


def export(path, args):
    from projects import inventory

    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", args.unit):
        raise ValueError("Invalid unit")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", args.source) or args.source in ("workspace", "local", "forgejo"):
        raise ValueError("Invalid source")
    with closing(read_only(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        projects, epics = inventory(conn)
    if not args.all:
        allowed = set(args.project)
        projects = [p for p in projects if p["id"] in allowed]
        if len(projects) != len(args.project):
            raise ValueError("Missing or repeated project selection")
        epics = [e for e in epics if e["project_id"] in allowed]
    rows = Catalog(
        tenant=str(args.tenant), unit=args.unit, source=args.source,
        projectCount=len(projects), epicCount=len(epics),
        projects=[Project(id=p["id"], name=p["name"], updated=millis(p["updated_at"])) for p in projects],
        epics=[Epic(id=e["id"], projectId=e["project_id"], title=e["title"], state=e["status"],
                    updated=millis(e["updated_at"]), blocked=e["blocked"]) for e in epics],
    )
    rows.check()
    content = rows.model_dump_json(exclude={"boards"}).encode()
    if len(content) > MAX_BYTES:
        raise ValueError("Inventory exceeds 16 MiB. Export a smaller approved selection.")
    # Only publish the complete private file. Never replace an existing path.
    with tempfile.NamedTemporaryFile(dir=args.out.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
            os.link(tmp, args.out)
        finally:
            tmp.unlink(missing_ok=True)
    return {"projects": len(projects), "epics": len(epics)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path(__file__).parent / "data" / "tasks.db")
    commands = parser.add_subparsers(dest="command", required=True)
    upgrade = commands.add_parser("migrate", help="Preview a migration, optionally seeding known IDs first")
    upgrade.add_argument("--from-json", type=Path)
    upgrade.add_argument("--apply", action="store_true", help="Commit the upgrade to SQLite")
    snapshot = commands.add_parser("export", help="Export one approved Alloyium project inventory")
    snapshot.add_argument("--tenant", required=True, type=UUID)
    snapshot.add_argument("--unit", required=True)
    snapshot.add_argument("--source", required=True)
    snapshot.add_argument("--out", required=True, type=Path)
    scope = snapshot.add_mutually_exclusive_group(required=True)
    scope.add_argument("--all", action="store_true")
    scope.add_argument("--project", action="append", type=int)
    args = parser.parse_args()
    try:
        if args.command == "migrate":
            catalog = None
            if args.from_json:
                with args.from_json.open("rb") as file:
                    raw = file.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise ValueError("Catalog exceeds 16 MiB")
                catalog = Catalog.model_validate_json(raw)
                catalog.check()
            result = migrate(args.database, catalog, args.apply)
        else:
            result = export(args.database, args)
    except HTTPException as error:
        parser.error(str(error.detail))
    except ValidationError as error:
        parser.error("Invalid catalog fields " + ", ".join(
            ".".join(map(str, item["loc"])) for item in error.errors()[:5]))
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
