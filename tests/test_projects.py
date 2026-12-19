"""Public contract tests use isolated local SQLite and no external agents."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app


LEGACY = """
CREATE TABLE tasks (
    id INTEGER PRIMARY KEY, title TEXT, description TEXT,
    status TEXT, created_at TEXT, updated_at TEXT, board TEXT
);
INSERT INTO tasks VALUES
    (1,'Private','First','Done','2020-02-01','2020-03-01','tasks'),
    (2,'Private','Second','Blocked','2020-01-01','2020-04-01','tasks'),
    (3,'Private','Third','Done','2020-01-01','2020-01-01','Alpha');
"""
ADMIN = {"Authorization": "Bearer test-interactive"}
SYNC = {"Authorization": "Bearer test-reader"}


class ProjectsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = patch.multiple(
            app, DB_PATH=Path(directory.name) / "test.db", PROJECT_NAME="Alpha",
            TASKBOARD_API_KEY="", TASKBOARD_SYNC_TOKEN="", TASKBOARD_SYNC_PROJECTS="",
            ALWAYS_ALLOWED_IPS={"testclient", "127.0.0.1"}, ALLOWED_IPS=set(),
            OPENCLAW_ENABLED=False, OPENCLAW_TOKEN="",
        )
        config.start()
        self.addCleanup(config.stop)

    def seed(self, sql):
        with app.get_db() as conn:
            conn.executescript(sql)

    def enable_sync(self, scope="all"):
        app.TASKBOARD_API_KEY = "test-interactive"
        app.TASKBOARD_SYNC_TOKEN = "test-reader"
        app.TASKBOARD_SYNC_PROJECTS = scope

    def test_legacy_mapping_survives_rename_restart_unlink_and_new_tasks(self):
        self.seed(LEGACY)
        with TestClient(app.app) as c:
            projects = c.get("/api/projects").json()["projects"]
            self.assertEqual([p["name"] for p in projects], ["Alpha", "Alpha"])
            first, second = c.get("/api/tasks").json()
            self.assertEqual(first["priority"], "Medium")
            self.assertEqual(first["agent"], "Unassigned")
            self.assertEqual(first["project_id"], second["project_id"])
            self.assertEqual(first["epic_id"], second["epic_id"])
            epic = c.get(f"/api/epics/{first['epic_id']}").json()
            self.assertEqual((epic["status"], epic["blocked"], epic["auto_status"]), ("Blocked", 1, True))
            self.assertTrue(epic["created_at"].startswith("2020-01-01"))
            self.assertTrue(epic["updated_at"].startswith("2020-04-01"))
            completed = c.get("/api/tasks?board=Alpha").json()[0]
            self.assertNotEqual(first["project_id"], completed["project_id"])
            self.assertEqual(c.get(f"/api/epics/{completed['epic_id']}").json()["status"], "Done")
            c.patch(f"/api/projects/{first['project_id']}", json={"name": "Renamed"}).raise_for_status()
            c.patch("/api/tasks/2", json={"project_id": None, "epic_id": None}).raise_for_status()
        with TestClient(app.app) as c:
            self.assertEqual(c.get("/api/projects").json()["total"], 2)
            self.assertEqual(c.get("/api/epics").json()["total"], 2)
            self.assertIsNone(c.get("/api/tasks/2").json()["epic_id"])
            self.assertEqual(c.get(f"/api/epics/{first['epic_id']}").json()["status"], "Done")
            added = c.post("/api/tasks", json={"title": "New task", "source_ref": "r1"}).json()
            self.assertEqual((added["epic_id"], added["source_ref"]), (first["epic_id"], "r1"))
            self.assertEqual(c.get("/api/tasks/1").json()["description"], "First")

    def test_native_schema_preserves_ids_and_does_not_group_by_title(self):
        self.seed(LEGACY + """
            ALTER TABLE tasks ADD COLUMN project_id INTEGER;
            ALTER TABLE tasks ADD COLUMN epic_id INTEGER;
            CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT, description TEXT NOT NULL);
            CREATE TABLE epics (id INTEGER PRIMARY KEY, project_id INTEGER, title TEXT,
                                status TEXT, tags TEXT NOT NULL);
            INSERT INTO projects VALUES (77,'Alpha','Existing private description');
            INSERT INTO epics VALUES (88,77,'Existing','Closed','[]'), (99,NULL,'Detached',NULL,'[]');
            UPDATE tasks SET project_id=77 WHERE id=1;
            UPDATE tasks SET epic_id=88 WHERE id=2;
            UPDATE tasks SET epic_id=99 WHERE id=3;
        """)
        with TestClient(app.app) as c:
            self.assertEqual(c.get("/api/projects").json()["total"], 1)
            self.assertEqual(c.get("/api/epics").json()["total"], 2)
            self.assertEqual(c.get("/api/epics/88").json()["status"], "Closed")
            self.assertEqual(c.get("/api/epics/99").json()["status"], "Open")
            task = c.get("/api/tasks/1").json()
            self.assertEqual((task["project_id"], task["epic_id"]), (77, None))
            self.assertEqual(c.get("/api/tasks/2").json()["project_id"], 77)
            self.assertIsNone(c.get("/api/tasks/3").json()["project_id"])
            created = c.post("/api/epics", json={"title": "Default"}).json()
            self.assertEqual((created["status"], created["tags"]), ("Open", []))
            new = c.post("/api/tasks", json={"board": "legacy-client", "title": "New"}).json()
            self.assertEqual(c.get(f"/api/epics/{new['epic_id']}").json()["status"], "Open")

    def test_incompatible_schema_is_atomic(self):
        self.seed(LEGACY + "CREATE TABLE projects (project_uuid TEXT PRIMARY KEY, name TEXT);")
        with self.assertRaisesRegex(RuntimeError, "Unsupported projects schema"):
            app.init_db()
        with app.get_db() as conn:
            names = [v["name"] for v in conn.execute("PRAGMA table_info(tasks)")]
            self.assertNotIn("epic_id", names)
            self.assertNotIn("working_agent", names)
            self.assertEqual(conn.execute("SELECT count(*) FROM tasks").fetchone()[0], 3)

    def test_epics_move_atomically_and_task_reassignment_is_checked(self):
        with TestClient(app.app) as c:
            for _ in range(2):
                c.post("/api/projects", json={"name": "Shared"}).raise_for_status()
            c.post("/api/epics", json={"title": "New", "project_id": 1}).raise_for_status()
            c.post("/api/epics", json={"title": "Unassigned"}).raise_for_status()
            self.assertEqual(c.get("/api/epics?unassigned=true").json()["total"], 1)
            self.assertEqual(c.get("/api/epics?project_id=1&unassigned=true").status_code, 422)
            self.assertEqual(c.post("/api/epics", json={"project_id": 3, "title": "Missing"}).status_code, 422)
            for body in ({"project_id": 2, "epic_id": 1}, {"project_id": None, "epic_id": 1},
                         {"project_id": 1, "epic_id": 2}, {"epic_id": 300}, {"project_id": True}):
                self.assertEqual(c.post("/api/tasks", json={"title": "Fail", **body}).status_code, 422)
            for board in ("tasks", "other"):
                c.post("/api/tasks", json={"title": "New", "board": board, "epic_id": 1}).raise_for_status()
            self.assertEqual(len(c.get("/api/tasks").json()), 1)
            self.assertEqual(len(c.get("/api/tasks?all_boards=true").json()), 2)
            self.assertEqual(len(c.get("/api/tasks?epic_id=1").json()), 2)
            self.assertEqual(c.patch("/api/tasks/1", json={"project_id": 2, "epic_id": 1}).status_code, 422)
            c.patch("/api/epics/1", json={"project_id": 2}).raise_for_status()
            self.assertEqual(c.get("/api/tasks?project_id=1").json(), [])
            page = c.get("/api/tasks?project_id=2&epic_id=1&limit=1&offset=1&sort_by=id&sort_order=asc").json()
            self.assertEqual((page["total"], page["tasks"][0]["id"]), (2, 2))
            c.patch("/api/epics/1", json={"project_id": None}).raise_for_status()
            self.assertIsNone(c.get("/api/tasks/2").json()["project_id"])
            c.patch("/api/tasks/1", json={"project_id": 1}).raise_for_status()
            self.assertIsNone(c.get("/api/tasks/1").json()["epic_id"])

    def test_workflow_changes_refresh_the_rollup_and_manual_status_wins(self):
        self.enable_sync()
        with TestClient(app.app) as c:
            c.post("/api/tasks", json={"title": "New task"}, headers=ADMIN).raise_for_status()
            def check(status, blocked):
                page = c.get("/api/epics", headers=SYNC).json()
                self.assertEqual((page["epics"][0]["status"], page["epics"][0]["blocked"]),
                                 (status, blocked))
                return page["revision"]
            original = check("Open", 0)
            self.assertEqual(c.post("/api/tasks/1/start-work?agent=User").status_code, 401)
            c.post("/api/tasks/1/start-work?agent=User", headers=ADMIN).raise_for_status()
            c.post("/api/tasks/1/stop-work?outcome=blocked", headers=ADMIN).raise_for_status()
            self.assertNotEqual(check("Blocked", 1), original)
            self.assertEqual(c.get("/api/tasks", headers=ADMIN).json()[0]["open_action_items"], 1)
            c.post("/api/tasks/1/move?status=Done&agent=User", headers=ADMIN).raise_for_status()
            check("Done", 0)
            edited = c.patch("/api/epics/1", json={"status": "Closed"}, headers=ADMIN).json()
            self.assertFalse(edited["auto_status"])
            c.patch("/api/tasks/1", json={"status": "Blocked"}, headers=ADMIN).raise_for_status()
            check("Closed", 1)
            c.delete("/api/tasks/1", headers=ADMIN).raise_for_status()
            check("Closed", 0)

    def test_pagination_detects_concurrent_edits(self):
        self.enable_sync()
        with TestClient(app.app) as c:
            for name in ("Alpha", "Other", "Alpha2"):
                c.post("/api/projects", json={"name": name}, headers=ADMIN).raise_for_status()
            first = c.get("/api/projects?limit=1", headers=SYNC).json()
            self.assertEqual(first["inventory_version"], 1)
            self.assertTrue(first["has_more"])
            self.assertRegex(first["revision"], r"^[0-9a-f]{32}$")
            page = c.get("/api/projects?limit=1&offset=1&name_filter=ALPHA", headers=ADMIN).json()
            self.assertEqual((page["total"], page["projects"][0]["id"], page["has_more"]), (2, 3, False))
            c.post("/api/epics", json={"title": "Changed"}, headers=ADMIN).raise_for_status()
            for path in ("projects", "epics"):
                params = {"revision": first["revision"], "offset": 1, "limit": 1}
                self.assertEqual(c.get("/api/" + path, params=params, headers=SYNC).status_code, 409)
                self.assertEqual(c.get("/api/" + path + "?limit=101", headers=SYNC).status_code, 422)
            self.assertEqual(c.post("/api/projects", json={"name": "😃"*101}, headers=ADMIN).status_code, 422)

    def test_sync_scopes_and_rotation(self):
        self.enable_sync("2")
        with TestClient(app.app) as c:
            for name in ("Hidden", "Visible"):
                c.post("/api/projects", json={"name": name, "description": "secret", "git_url": "private"},
                       headers=ADMIN).raise_for_status()
            for parent in (None, 1, 2):
                c.post("/api/epics", json={"title": "One", "project_id": parent, "description": "secret",
                                          "owner": "private", "tags": ["internal"]}, headers=ADMIN).raise_for_status()
            self.assertEqual(c.get("/api/projects").status_code, 401)
            self.assertEqual(c.get("/api/projects", headers={"X-API-Key": "test-interactive"}).status_code, 200)
            self.assertEqual(c.get("/api/projects", headers=SYNC).json()["total"], 1)
            self.assertEqual(c.get("/api/epics", headers=SYNC).json()["total"], 1)
            self.assertEqual(c.get("/api/epics?unassigned=true", headers=SYNC).json()["total"], 0)
            for path in ("/api/projects/1", "/api/epics/1", "/api/epics/2"):
                self.assertEqual(c.get(path, headers=SYNC).status_code, 404)
            self.assertEqual(set(c.get("/api/projects/2", headers=SYNC).json()),
                             {"id", "name", "created_at", "updated_at"})
            self.assertEqual(set(c.get("/api/epics/3", headers=SYNC).json()),
                             {"id", "title", "status", "project_id", "blocked", "created_at", "updated_at"})
            for path in ("/api/tasks", "/api/tasks/1/comments", "/api/activity"):
                self.assertEqual(c.get(path, headers=SYNC).status_code, 403)
            for headers in (SYNC, {**SYNC, "X-API-Key": "test-interactive"}, {"X-API-Key": "test-reader"}):
                self.assertEqual(c.post("/api/projects", json={"name": "No"}, headers=headers).status_code, 403)
            self.assertEqual(c.patch("/api/epics/3", json={"status": "Done"}, headers=SYNC).status_code, 403)
        app.TASKBOARD_SYNC_TOKEN = "rotated"
        with TestClient(app.app) as c:
            self.assertEqual(c.get("/api/projects", headers=SYNC).status_code, 401)
            self.assertEqual(c.get("/api/projects", headers={"Authorization": "Bearer rotated"}).status_code, 200)

    def test_invalid_read_scopes_fail_closed(self):
        self.enable_sync()
        for scope in ("", "0", "-2", "1,1", "all,1", "9007199254740992"):
            app.TASKBOARD_SYNC_PROJECTS = scope
            with self.assertRaises(RuntimeError):
                app.sync_scope()
        app.TASKBOARD_SYNC_PROJECTS = "all"
        for key in ("", "test-reader"):
            app.TASKBOARD_API_KEY = key
            with self.assertRaises(RuntimeError):
                app.sync_scope()

    def test_generated_id_overflow_rolls_back_backfill_and_writes(self):
        max_id = 9007199254740991
        self.seed(LEGACY + f"""
            CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT);
            INSERT INTO projects VALUES({max_id}, 'Last safe ID');
        """)
        with self.assertRaisesRegex(app.HTTPException, "No safe numeric"):
            app.init_db()
        with app.get_db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM projects").fetchone()[0], 1)
            self.assertNotIn("epic_id", [r["name"] for r in conn.execute("PRAGMA table_info(tasks)")])
        self.seed("DELETE FROM tasks;")
        with TestClient(app.app) as c:
            self.assertEqual(c.post("/api/projects", json={"name": "Overflow"}).status_code, 409)
            self.assertEqual(c.post("/api/tasks", json={"title": "Overflow"}).status_code, 409)
            self.assertEqual(c.get("/api/projects").json()["total"], 1)
            self.assertEqual(c.get("/api/epics").json()["total"], 0)

    def test_conflicting_links_cannot_adopt_generated_ids(self):
        self.seed(LEGACY + """
            ALTER TABLE tasks ADD COLUMN project_id INTEGER;
            UPDATE tasks SET project_id=1 WHERE id=1;
        """)
        with self.assertRaisesRegex(RuntimeError, "conflicting tasks"):
            app.init_db()

    def test_invalid_legacy_schema_and_oversized_labels_fail_atomically(self):
        self.seed(LEGACY + """
            CREATE TABLE epics(id INTEGER PRIMARY KEY, project_id TEXT, title TEXT);
        """)
        with self.assertRaisesRegex(RuntimeError, "epics.project_id"):
            app.init_db()
        self.seed("DROP TABLE epics; ALTER TABLE tasks ADD COLUMN epic_id TEXT;")
        with self.assertRaisesRegex(RuntimeError, "tasks.epic_id"):
            app.init_db()
        self.seed("ALTER TABLE tasks DROP COLUMN epic_id; CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT);")
        with app.get_db() as conn:
            conn.execute("INSERT INTO projects VALUES(99,?)", ("😄" * 101,))
            conn.commit()
        with self.assertRaisesRegex(RuntimeError, "Invalid projects"):
            app.init_db()

    def test_missing_legacy_status_is_open(self):
        self.seed(LEGACY + """
            UPDATE tasks SET status=NULL, description=NULL WHERE id=3;
            UPDATE tasks SET status=' ' WHERE id=2;
        """)
        with TestClient(app.app) as c:
            rows = {t["id"]: t for t in c.get("/api/tasks?all_boards=true").json()}
            self.assertEqual(rows[3]["description"], "")
            self.assertEqual(rows[3]["updated_at"], "2020-01-01")
            self.assertEqual(rows[1]["status"], "Done")
            for task_id in (2, 3):
                self.assertEqual(rows[task_id]["status"], "Backlog")
                epic = c.get(f"/api/epics/{rows[task_id]['epic_id']}").json()
                self.assertEqual(epic["status"], "Open")

    def test_unassigned_legacy_tasks_and_private_repository_fields(self):
        self.seed(LEGACY + "UPDATE tasks SET board=NULL WHERE id=3;")
        self.enable_sync()
        with TestClient(app.app) as c:
            tasks = c.get("/api/tasks?all_boards=true", headers=ADMIN).json()
            blank = next(t for t in tasks if t["id"] == 3)
            self.assertIsNone(blank["board"])
            self.assertIsNone(blank["project_id"])
            self.assertIsNone(blank["epic_id"])
            payload = {"name": "Bootstrap", "git_url": "https://git.example/owner/test",
                       "git_branch": "main", "description": "private"}
            item = c.post("/api/projects", headers=ADMIN, json=payload).json()
            for k, value in payload.items():
                self.assertEqual(item[k], value)
            shared = c.get(f"/api/projects/{item['id']}", headers=SYNC).json()
            self.assertEqual(shared["name"], "Bootstrap")
            self.assertNotIn("git_url", shared)
            self.assertNotIn("git_branch", shared)
