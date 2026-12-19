"""Operator-facing migration and export from a populated, pre-project board."""
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TENANT = "a8709325-f7d2-48c4-a119-d92fbbd89e03"


class CatalogTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "original.db"
        self.input = self.root / "seed.json"
        self.output = self.root / "out.json"
        self.seed = {
            "projectCount": 2, "epicCount": 2,
            "projects": [{"id": 50, "name": "Release"}, {"id": 81, "name": "Release"}],
            "epics": [
                {"id": 21, "projectId": 81, "title": "Old", "state": "Done", "updated": 1632159345678},
                {"id": 30, "projectId": None, "title": "Triage", "state": "Open"},
            ],
            "boards": [{"board": "tasks", "projectId": 81, "epicId": 21}],
        }
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE tasks (id INTEGER PRIMARY KEY, title TEXT, description TEXT,
                    status TEXT, created_at TEXT, updated_at TEXT, board TEXT);
                INSERT INTO tasks VALUES(8, 'private title', 'private text', 'Blocked',
                  '2024-01-01', '2024-01-02', 'tasks');
                INSERT INTO tasks VALUES(9, 'private title', 'private text', 'Done',
                  '2024-01-01', '2024-01-02', 'other');
            """)

    def run_cli(self, *args, fails=False):
        env = {"PATH": os.environ.get("PATH", ""), "PROJECT_NAME": "Legacy", "PYTHONUTF8": "1"}
        result = subprocess.run([sys.executable, str(ROOT / "catalog.py"), "--database", str(self.db), *args],
                                cwd=self.root, env=env, capture_output=True, text=True, timeout=20)
        if fails:
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", result.stderr)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def upgrade(self, *args, **kwargs):
        self.input.write_text(json.dumps(self.seed))
        return self.run_cli("migrate", "--from-json", self.input, *args, **kwargs)

    def export(self, *args, **kwargs):
        return self.run_cli("export", "--tenant", TENANT, "--unit", "team", "--source", "old-board",
                            "--out", self.output, *args, **kwargs)

    def test_upgrade_preserves_ids_and_preview_does_not_write(self):
        old = self.db.read_bytes()
        preview = self.upgrade()
        self.assertEqual(self.db.read_bytes(), old)
        self.assertEqual(preview["linkedTasks"], 2)
        self.assertEqual(preview["projects"], 3)
        self.assertEqual(preview["unlinkedEpics"], 1)
        applied = self.upgrade("--apply")
        self.assertEqual(applied, {**preview, "mode": "applied"})
        self.assertEqual(applied, self.upgrade("--apply"))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute(
                "SELECT project_id,epic_id,title,status FROM tasks WHERE id=8"
            ).fetchone(), (81, 21, "private title", "Blocked"))
            self.assertEqual(db.execute("SELECT count(*) FROM projects WHERE name='Release'").fetchone()[0], 2)

    def test_minimal_scoped_snapshot_and_explicit_all(self):
        self.upgrade("--apply")
        self.export(fails=True)
        self.export("--project", "99", fails=True)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.export("--project", "81"), {"projects": 1, "epics": 1})
        content = self.output.read_text()
        scoped = json.loads(content)
        self.assertNotIn("private", content)
        self.assertNotIn("boards", scoped)
        self.assertEqual(scoped["projects"][0]["id"], 81)
        self.assertEqual(scoped["epics"], [{
            "id": 21, "projectId": 81, "title": "Old", "state": "Done",
            "updated": 1632159345678, "blocked": 1,
        }])
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        self.export("--all", fails=True)
        self.assertEqual(self.output.read_text(), content)
        self.output.unlink()
        self.assertEqual(self.export("--all"), {"projects": 3, "epics": 3})
        full = json.loads(self.output.read_text())
        self.assertTrue(any(e["projectId"] is None for e in full["epics"]))
        self.assertEqual(full["projectCount"], len(full["projects"]))
        self.assertEqual(full["epicCount"], len(full["epics"]))

    def test_label_lengths_match_the_workspace(self):
        self.seed["projects"][0]["name"] = "🌿" * 101
        self.assertIn("UTF-16", self.upgrade("--apply", fails=True))
        self.seed["projects"][0]["name"] = "🌿" * 100
        self.assertEqual(self.upgrade()["linkedTasks"], 2)

    def test_reject_inconsistent_input_and_rollback_on_collision(self):
        before = self.db.read_bytes()
        self.seed["boards"][0]["projectId"] = 50
        self.upgrade("--apply", fails=True)
        self.seed["boards"][0]["projectId"] = 81
        self.seed["projectCount"] = 3
        self.upgrade("--apply", fails=True)
        self.assertEqual(before, self.db.read_bytes())
        self.seed["projectCount"] = 2
        self.upgrade("--apply")
        self.seed["projectCount"] = 3
        self.seed["projects"].insert(0, {"id": 401, "name": "Must roll back"})
        self.seed["epics"][0]["title"] = "Conflicting title"
        self.assertIn("Epic ID 21", self.upgrade("--apply", fails=True))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertIsNone(db.execute("SELECT id FROM projects WHERE id=401").fetchone())
            self.assertEqual(db.execute("SELECT title FROM epics WHERE id=21").fetchone(), ("Old",))
