import contextlib
import io
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

from core.autonomy import (
    agent,
    owner_authorization,
    scheduler,
    task_manager,
    tool_executor,
    tool_registry,
    tool_selector,
)


class AutonomyAgentTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_file = self.root / "autonomy.db"
        self.inventory_file = self.root / "inventory.json"
        self.uname = shutil.which("uname") or "/bin/uname"

        self.inventory_file.write_text(json.dumps({
            "environments": {
                "termux": {
                    "uname": {"available": True, "path": self.uname}
                },
                "kali": {},
            }
        }))

        self.patches = [
            patch.object(task_manager, "DB_PATH", self.db_file),
            patch.object(scheduler, "DB_PATH", self.db_file),
            patch.object(owner_authorization, "DB_FILE", self.db_file),
            patch.object(tool_executor, "INVENTORY_FILE", self.inventory_file),
        ]
        for item in self.patches:
            item.start()

        agent.initialize()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def run_command(self, text, provider=None):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            handled = agent.handle_command(text, provider)
        return handled, output.getvalue()

    def add_permission(
        self,
        task,
        tool="uname",
        environment="termux",
        risk=3,
        status="active",
        expires=None,
    ):
        conn = sqlite3.connect(self.db_file)
        conn.execute("""
            INSERT INTO owner_permissions (
                permission_name, tool_name, environment,
                scope_type, scope_value, max_risk_level,
                granted_by, created_at, expires_at, status
            ) VALUES (?, ?, ?, 'exact_task', ?, ?, 'test', ?, ?, ?)
        """, (
            "test permission",
            tool,
            environment,
            task,
            risk,
            owner_authorization.now(),
            expires,
            status,
        ))
        conn.commit()
        conn.close()

    def schedule_in_past(self, task_id):
        past = (
            datetime.now(timezone.utc) - timedelta(minutes=5)
        ).isoformat(timespec="seconds")
        return scheduler.schedule_task(task_id, past)

    def test_plain_chat_is_not_handled(self):
        handled, _ = self.run_command("hello GHOST")
        self.assertFalse(handled)

    def test_add_and_list_task(self):
        handled, output = self.run_command("/task add Inspect system information")
        self.assertTrue(handled)
        self.assertIn("ditambah", output)

        handled, output = self.run_command("/tasks")
        self.assertTrue(handled)
        self.assertIn("Inspect system information", output)

        tasks = task_manager.list_tasks()
        self.assertEqual(len(tasks), 1)

    def test_task_flags_are_parsed(self):
        self.run_command("/task add --priority high --risk 2 Inspect disk space")

        task = task_manager.list_tasks()[0]
        self.assertEqual(task["priority"], "high")
        self.assertEqual(task["risk_level"], 2)
        self.assertEqual(task["title"], "Inspect disk space")

    def test_schedule_relative_time(self):
        task_id = task_manager.add_task("Inspect system information")
        self.run_command(f"/schedule {task_id} +30m")

        self.assertEqual(scheduler.due_schedules(), [])

    def test_due_executes_authorized_task(self):
        task_id = task_manager.add_task("Inspect system information")
        self.add_permission("Inspect system information")
        self.schedule_in_past(task_id)

        fake_result = {
            "status": "executed",
            "execution_performed": True,
            "tool": "uname",
            "returncode": 0,
            "stdout": "Linux",
            "stderr": "",
        }

        with patch.object(
            tool_executor, "prepare_and_execute", return_value=fake_result
        ):
            summary = agent.process_due(announce=False)

        self.assertEqual(summary["due"], 1)
        self.assertEqual(summary["executed"], 1)
        self.assertEqual(task_manager.get_task(task_id)["status"], "completed")
        self.assertEqual(scheduler.due_schedules(), [])

    def test_due_blocks_without_permission_and_never_executes(self):
        task_id = task_manager.add_task("Inspect system information")
        self.schedule_in_past(task_id)

        with patch("core.autonomy.tool_executor.subprocess.run") as mock_run:
            summary = agent.process_due(announce=False)

        mock_run.assert_not_called()
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(task_manager.get_task(task_id)["status"], "pending")
        self.assertEqual(scheduler.due_schedules(), [])

    def test_run_executes_allowlisted_tool_without_shell(self):
        task_id = task_manager.add_task("Inspect system information")
        self.add_permission("Inspect system information")

        completed = subprocess.CompletedProcess(
            [self.uname, "-a"], 0, "Linux test\n", ""
        )

        with patch(
            "core.autonomy.tool_executor.subprocess.run",
            return_value=completed,
        ) as mock_run:
            handled, output = self.run_command(f"/run {task_id} uname")

        self.assertTrue(handled)
        self.assertIn("Linux test", output)
        mock_run.assert_called_once()
        self.assertFalse(mock_run.call_args.kwargs.get("shell"))
        self.assertEqual(task_manager.get_task(task_id)["status"], "completed")

    def test_run_blocks_non_allowlisted_tool(self):
        task_id = task_manager.add_task("Inspect system information")
        self.add_permission("Inspect system information")

        with patch("core.autonomy.tool_executor.subprocess.run") as mock_run:
            _, output = self.run_command(f"/run {task_id} nmap")

        mock_run.assert_not_called()
        self.assertIn("blocked_command_not_allowlisted", output)
        self.assertEqual(task_manager.get_task(task_id)["status"], "pending")

    def test_selector_falls_back_without_knowledge_file(self):
        missing = self.root / "missing_tool_knowledge.json"
        with patch.object(tool_registry, "KNOWLEDGE_FILE", missing):
            result = tool_selector.select_tools("Inspect system information")

        self.assertEqual(result["profile"], "system_diagnostics")
        names = {item["name"] for item in result["available_tools"]}
        self.assertIn("uname", names)

    def test_autoplan_enqueues_task_steps(self):
        plan = {
            "objective": "Kawal sistem",
            "understanding": "Semak status sistem",
            "facts": [],
            "assumptions": [],
            "unknowns": [],
            "plan": ["Inspect system information", "Inspect uptime"],
            "risk_level": 1,
            "risks": [],
            "approval_required": False,
            "approval_reason": "",
            "status": "planned",
        }

        with patch(
            "core.intelligence.reasoning_engine.ask_reasoning",
            return_value=plan,
        ):
            handled, output = self.run_command("/autoplan kawal sistem")

        self.assertTrue(handled)
        self.assertIn("2 tugas didaftarkan", output)
        self.assertEqual(len(task_manager.list_tasks()), 2)

    def test_execute_prepared_runs_and_audits(self):
        prepared = {
            "status": "dry_run_ready",
            "task": "Inspect system information",
            "tool": "uname",
            "environment": "termux",
            "command_preview": [self.uname, "-a"],
            "shell": False,
            "risk_level": 1,
            "execution_mode": "dry_run",
        }

        completed = subprocess.CompletedProcess(
            [self.uname, "-a"], 0, "Linux\n", ""
        )

        with patch(
            "core.autonomy.tool_executor.subprocess.run",
            return_value=completed,
        ) as mock_run:
            result = tool_executor.execute_prepared(prepared)

        self.assertEqual(result["status"], "executed")
        self.assertTrue(result["execution_performed"])
        self.assertFalse(mock_run.call_args.kwargs.get("shell"))

        conn = sqlite3.connect(self.db_file)
        total = conn.execute(
            "SELECT COUNT(*) FROM execution_audit"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(total, 1)

    def test_execute_prepared_rejects_tampered_command(self):
        prepared = {
            "status": "dry_run_ready",
            "tool": "nmap",
            "command_preview": ["/usr/bin/nmap", "-sV"],
            "shell": False,
        }

        with patch("core.autonomy.tool_executor.subprocess.run") as mock_run:
            result = tool_executor.execute_prepared(prepared)

        mock_run.assert_not_called()
        self.assertEqual(result["status"], "blocked_invalid_command")
        self.assertFalse(result["execution_performed"])

    def test_execute_prepared_rejects_extra_arguments(self):
        prepared = {
            "status": "dry_run_ready",
            "tool": "uname",
            "command_preview": [self.uname, "-a", "--help"],
            "shell": False,
        }

        with patch("core.autonomy.tool_executor.subprocess.run") as mock_run:
            result = tool_executor.execute_prepared(prepared)

        mock_run.assert_not_called()
        self.assertEqual(result["status"], "blocked_invalid_command")

    def test_level_four_task_cannot_start(self):
        self.run_command("/task add --risk 4 Delete project files")

        task = task_manager.list_tasks()[0]
        _, output = self.run_command(f"/task start {task['id']}")

        self.assertIn("kelulusan pemilik", output.lower())
        self.assertEqual(task_manager.get_task(task["id"])["status"], "pending")


if __name__ == "__main__":
    unittest.main(verbosity=2)
