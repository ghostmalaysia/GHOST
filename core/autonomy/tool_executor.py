import os
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))

from core.autonomy import owner_authorization, permission_guard

INVENTORY_FILE = BASE_DIR / "memory" / "tool_inventory.json"

# Fixed read-only commands.
# No user-supplied arguments and no shell execution.
SAFE_COMMANDS = {
    "uname": ["-a"],
    "whoami": [],
    "uptime": [],
    "df": ["-h"],
    "free": ["-h"],
    "ps": [],
}

AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS execution_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT,
    tool TEXT,
    environment TEXT,
    risk_level INTEGER,
    status TEXT NOT NULL,
    returncode INTEGER,
    command TEXT,
    output_excerpt TEXT,
    created_at TEXT NOT NULL
);
"""


def _db_path():
    return owner_authorization.DB_FILE


def ensure_audit_schema():
    _db_path().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_db_path())
    try:
        conn.executescript(AUDIT_SCHEMA)
        conn.commit()
    finally:
        conn.close()
    return True


def ensure_inventory():
    """Create a minimal termux inventory if none exists yet."""
    if INVENTORY_FILE.exists():
        return True

    try:
        termux = {}
        for name in SAFE_COMMANDS:
            path = shutil.which(name)
            termux[name] = {
                "available": path is not None,
                "path": path,
            }

        inventory = {
            "scanned_at": datetime.now(timezone.utc).isoformat(),
            "tool_count": len(SAFE_COMMANDS),
            "environments": {"termux": termux},
            "errors": {"kali": "not scanned by minimal inventory"},
        }

        INVENTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        INVENTORY_FILE.write_text(
            json.dumps(inventory, indent=2),
            encoding="utf-8",
        )
        return True
    except OSError:
        return False



def prepare_execution(task, tool_name, environment="termux"):
    if tool_name not in SAFE_COMMANDS:
        return {
            "status": "blocked_command_not_allowlisted",
            "execution_performed": False
        }

    if environment != "termux":
        return {
            "status": "blocked_environment_not_enabled",
            "execution_performed": False
        }

    policy = permission_guard.evaluate_tool_request(
        task=task,
        tool_name=tool_name,
        environment=environment
    )

    if not policy.get("execution_allowed"):
        return {
            **policy,
            "execution_performed": False
        }

    if not INVENTORY_FILE.exists() and not ensure_inventory():
        return {
            "status": "blocked_inventory_missing",
            "execution_performed": False
        }

    try:
        inventory = json.loads(INVENTORY_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {
            "status": "blocked_inventory_unreadable",
            "execution_performed": False
        }

    details = (
        inventory.get("environments", {})
        .get(environment, {})
        .get(tool_name, {})
    )

    tool_path = details.get("path")

    if not details.get("available") or not tool_path:
        return {
            "status": "blocked_tool_unavailable",
            "execution_performed": False
        }

    executable = Path(tool_path)

    if not executable.is_file() or not os.access(tool_path, os.X_OK):
        return {
            "status": "blocked_executable_invalid",
            "execution_performed": False
        }

    command = [tool_path] + SAFE_COMMANDS[tool_name]

    return {
        "status": "dry_run_ready",
        "task": task,
        "tool": tool_name,
        "environment": environment,
        "command_preview": command,
        "shell": False,
        "risk_level": policy["risk_level"],
        "execution_mode": "dry_run",
        "execution_performed": False
    }


def _truncate(text, limit=4000):
    if not isinstance(text, str):
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[truncated]"


def _record_execution(prepared, result):
    try:
        ensure_audit_schema()
        conn = sqlite3.connect(_db_path())
        try:
            conn.execute("""
                INSERT INTO execution_audit (
                    task, tool, environment, risk_level,
                    status, returncode, command, output_excerpt, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                prepared.get("task", ""),
                prepared.get("tool", ""),
                prepared.get("environment", ""),
                prepared.get("risk_level"),
                result.get("status", "unknown"),
                result.get("returncode"),
                json.dumps(result.get("command_preview", [])),
                _truncate(
                    (result.get("stdout", "") + result.get("stderr", "")),
                    500,
                ),
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ))
            conn.commit()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        # Execution already happened; audit is best-effort.
        pass


def execute_prepared(prepared, timeout=20):
    """Execute a prepared dry-run result using a fixed allowlist only.

    No shell is used and no user-supplied arguments are accepted. The
    command comes exclusively from SAFE_COMMANDS via prepare_execution.
    """
    if not isinstance(prepared, dict):
        return {"status": "blocked_not_prepared", "execution_performed": False}

    if prepared.get("status") != "dry_run_ready":
        return {
            **prepared,
            "execution_performed": False,
        }

    tool_name = prepared.get("tool")
    command = prepared.get("command_preview")

    if (
        tool_name not in SAFE_COMMANDS
        or prepared.get("shell") is not False
        or not isinstance(command, list)
        or not command
        or not all(isinstance(item, str) and item for item in command)
    ):
        return {
            "status": "blocked_invalid_command",
            "execution_performed": False,
        }

    expected_args = SAFE_COMMANDS[tool_name]
    executable = command[0]

    # Defense in depth: the binary and arguments must match the allowlist
    # exactly, even if a caller tampers with the prepared structure.
    resolved = shutil.which(tool_name)
    same_binary = (
        Path(executable).name == tool_name
        or (
            resolved is not None
            and os.path.realpath(executable) == os.path.realpath(resolved)
        )
    )

    if command[1:] != expected_args or not same_binary:
        return {
            "status": "blocked_invalid_command",
            "execution_performed": False,
        }

    if not Path(executable).is_file() or not os.access(executable, os.X_OK):
        return {
            "status": "blocked_executable_invalid",
            "execution_performed": False,
        }

    try:
        completed = subprocess.run(
            command,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        result = {
            "status": "execution_failed",
            "execution_performed": True,
            "tool": tool_name,
            "risk_level": prepared.get("risk_level"),
            "command_preview": command,
            "shell": False,
            "error": str(error),
        }
        _record_execution(prepared, result)
        return result

    result = {
        "status": "executed",
        "execution_performed": True,
        "tool": tool_name,
        "environment": prepared.get("environment"),
        "risk_level": prepared.get("risk_level"),
        "command_preview": command,
        "shell": False,
        "returncode": completed.returncode,
        "stdout": _truncate(completed.stdout),
        "stderr": _truncate(completed.stderr),
    }
    _record_execution(prepared, result)
    return result


def prepare_and_execute(task, tool_name, environment="termux", timeout=20):
    prepared = prepare_execution(task, tool_name, environment)

    if prepared.get("status") != "dry_run_ready":
        return prepared

    return execute_prepared(prepared, timeout=timeout)


def run_tests():
    tests = []

    tests.append((
        "No owner permission",
        prepare_execution(
            "Inspect system information", "uname"
        ),
        "blocked_owner_permission_required"
    ))

    tests.append((
        "Tool not allowlisted",
        prepare_execution("Run network scan", "nmap"),
        "blocked_command_not_allowlisted"
    ))

    tests.append((
        "Kali execution not enabled",
        prepare_execution(
            "Inspect system information", "uname", "kali"
        ),
        "blocked_environment_not_enabled"
    ))

    tests.append((
        "Level 4 action blocked",
        prepare_execution("Delete project files", "uname"),
        "blocked_level4_approval_required"
    ))

    with patch.object(
        permission_guard,
        "check_permission",
        return_value=True
    ):
        authorized = prepare_execution(
            "Inspect system information", "uname"
        )

        disk = prepare_execution(
            "Inspect disk space", "df"
        )

    tests.append((
        "Matching owner permission (simulated)",
        authorized,
        "dry_run_ready"
    ))

    tests.append((
        "No shell execution",
        disk,
        "dry_run_ready"
    ))

    passed = 0
    print("=== GHOST TOOL EXECUTOR TESTS ===")

    for name, result, expected in tests:
        success = result["status"] == expected

        if name == "No shell execution" and success:
            success = result.get("shell") is False

        print("[PASS]" if success else "[FAIL]", name)

        if not success:
            print("Expected:", expected)
            print("Actual:", result)

        passed += int(success)

    print(f"\nRESULT: {passed}/{len(tests)} tests passed")
    print("Actual commands executed: 0")
    print("Real permission records created: 0")


if __name__ == "__main__":
    run_tests()
