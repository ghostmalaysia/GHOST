"""GHOST Autonomy Console.

Wires the existing task manager, scheduler, tool selector and owner-gated
tool executor into the interactive CLI so GHOST can plan, queue and run
owner-authorized read-only tasks on its own.

Safety model:
- Only tools in tool_executor.SAFE_COMMANDS can ever run.
- Commands are fixed; no user arguments and no shell.
- Every action requires an active, exact-scope owner permission.
- Level 4 (critical) actions are always blocked.
"""

import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE_DIR))

from core.autonomy import (
    owner_auth,
    owner_authorization,
    scheduler,
    task_manager,
    tool_executor,
    tool_selector,
)

_PREFIXES = (
    "/tasks", "/task", "/schedule", "/due",
    "/tools", "/run", "/owner", "/autoplan",
)


def initialize():
    task_manager.initialize()
    scheduler.initialize()
    owner_authorization.ensure_schema()
    tool_executor.ensure_audit_schema()
    return True


def help_lines():
    return [
        "/tasks [status]   - Senarai tugas autonomi",
        "/task add [--priority X] [--risk N] TAJUK - Tambah tugas",
        "/task start|done|fail|block ID - Kemas kini status tugas",
        "/task show ID     - Lihat butiran tugas",
        "/schedule ID MASA - Jadualkan tugas (ISO8601 atau +30m/+2h/+1d)",
        "/due              - Jalankan tugas yang sudah tiba masa",
        "/tools TAJUK      - Cadang alat untuk sesuatu tugasan",
        "/run ID TOOL      - Jalankan alat dibenarkan (perlu kebenaran pemilik)",
        "/owner status|list|setup|grant|revoke - Kawalan pemilik",
        "/autoplan OBJEKTIF - Rancang dan daftar tugas secara automatik",
    ]


def handle_command(user_text, memory_context_provider=None):
    if not isinstance(user_text, str):
        return False

    text = user_text.strip()
    if not text.startswith("/"):
        return False

    name = text.split(maxsplit=1)[0].lower()
    if name not in _PREFIXES:
        return False

    rest = text[len(name):].strip()

    try:
        if name == "/tasks":
            _cmd_tasks(rest)
        elif name == "/task":
            _cmd_task(rest)
        elif name == "/schedule":
            _cmd_schedule(rest)
        elif name == "/due":
            _cmd_due(rest)
        elif name == "/tools":
            _cmd_tools(rest)
        elif name == "/run":
            _cmd_run(rest)
        elif name == "/owner":
            _cmd_owner(rest)
        elif name == "/autoplan":
            _cmd_autoplan(rest, memory_context_provider)
    except (ValueError, PermissionError) as error:
        print("GHOST: Arahan autonomi gagal:", error, "\n")
    except Exception as error:
        print("GHOST: Ralat autonomi:", error, "\n")

    return True


def _cmd_tasks(rest):
    initialize()
    status = rest.strip().lower() or None

    if status and status not in task_manager.STATUSES:
        print("Status tidak sah. Pilihan:", ", ".join(sorted(task_manager.STATUSES)))
        return

    tasks = task_manager.list_tasks(status)

    if not tasks:
        print("GHOST: Tiada tugas.\n")
        return

    print("\n--- TUGAS AUTONOMI ---")
    for task in tasks:
        flag = " [PERLU KELULUSAN]" if task["approval_required"] else ""
        print(
            f"#{task['id']} [{task['status']}] {task['priority']} "
            f"risk{task['risk_level']}{flag} - {task['title']}"
        )
    print()


def _cmd_task(rest):
    initialize()
    parts = rest.split(maxsplit=2)

    if not parts:
        print("Cara guna: /task add [--priority X] [--risk N] TAJUK\n")
        return

    action = parts[0].lower()

    if action == "add":
        _add_task(rest)
        return

    if action == "show":
        if len(parts) < 2 or not parts[1].isdigit():
            print("Cara guna: /task show ID\n")
            return
        task = task_manager.get_task(int(parts[1]))
        if task is None:
            print("GHOST: Tugas tidak dijumpai.\n")
            return
        print("\n--- TUGAS ---")
        for key, value in task.items():
            print(f"{key}: {value}")
        print()
        return

    status_by_action = {
        "start": "in_progress",
        "done": "completed",
        "fail": "failed",
        "block": "blocked",
    }

    if action in status_by_action:
        if len(parts) < 2 or not parts[1].isdigit():
            print(f"Cara guna: /task {action} ID\n")
            return
        task_id = int(parts[1])
        task_manager.update_status(task_id, status_by_action[action])
        print(f"GHOST: Tugas #{task_id} -> {status_by_action[action]}.\n")
        return

    print("Arahan tugas tidak dikenali. Lihat /help.\n")


def _add_task(rest):
    tokens = rest.split()
    priority = "normal"
    risk_level = 1
    title_parts = []
    index = 1

    while index < len(tokens):
        token = tokens[index]
        if token == "--priority" and index + 1 < len(tokens):
            priority = tokens[index + 1].lower()
            index += 2
        elif token == "--risk" and index + 1 < len(tokens):
            try:
                risk_level = int(tokens[index + 1])
            except ValueError:
                raise ValueError("Risk mesti integer 1-4.")
            index += 2
        else:
            title_parts.append(token)
            index += 1

    title = " ".join(title_parts).strip()
    if not title:
        print("Cara guna: /task add [--priority X] [--risk N] TAJUK\n")
        return

    task_id = task_manager.add_task(
        title,
        priority=priority,
        risk_level=risk_level,
    )
    print(f"GHOST: Tugas #{task_id} ditambah - {title}")

    if risk_level == 4:
        print("GHOST: Tugasan risk 4 memerlukan kelulusan pemilik khusus.")
    print()


def _parse_run_at(value):
    value = value.strip()

    match = re.fullmatch(r"\+(\d+)([mhd])", value)
    if not match:
        return value

    amount = int(match.group(1))
    unit = match.group(2)
    delta = {
        "m": timedelta(minutes=amount),
        "h": timedelta(hours=amount),
        "d": timedelta(days=amount),
    }[unit]

    moment = datetime.now(timezone.utc) + delta
    return moment.isoformat(timespec="seconds")


def _cmd_schedule(rest):
    initialize()
    parts = rest.split(maxsplit=1)

    if len(parts) < 2 or not parts[0].isdigit():
        print("Cara guna: /schedule ID ISO8601 atau /schedule ID +30m\n")
        return

    task_id = int(parts[0])
    run_at = _parse_run_at(parts[1])
    schedule_id = scheduler.schedule_task(task_id, run_at)
    print(f"GHOST: Tugas #{task_id} dijadualkan (jadual #{schedule_id}) pada {run_at}.\n")


def _execute_task(title):
    try:
        selection = tool_selector.select_tools(title)
    except Exception as error:
        return {"executed": False, "reason": f"pemilih alat gagal: {error}"}

    available = selection.get("available_tools", [])
    safe_tools = [
        item for item in available
        if item.get("name") in tool_executor.SAFE_COMMANDS
    ]

    if not safe_tools:
        return {
            "executed": False,
            "reason": "tiada alat sistem yang selamat sepadan dengan tugasan",
        }

    tool = sorted(safe_tools, key=lambda item: item.get("risk_level", 9))[0]
    result = tool_executor.prepare_and_execute(title, tool["name"])

    if result.get("execution_performed"):
        return {"executed": True, "result": result}

    return {
        "executed": False,
        "reason": result.get("reason") or result.get("status", "disekat"),
        "result": result,
    }


def process_due(announce=True):
    initialize()
    due = scheduler.due_schedules()

    if not due:
        if announce:
            print("GHOST: Tiada tugas yang tiba masa.\n")
        return {"due": 0, "executed": 0, "blocked": 0}

    executed = 0
    blocked = 0

    for item in due:
        task_id = item["task_id"]
        title = item.get("title") or f"tugas #{task_id}"

        try:
            schedule_id = item["schedule_id"]
            print(f"GHOST: Menjalankan tugas #{task_id} - {title}")
            outcome = _execute_task(title)
            scheduler.mark_completed(schedule_id)

            if outcome["executed"]:
                result = outcome["result"]
                success = result.get("returncode") == 0
                new_status = "completed" if success else "failed"
                try:
                    task_manager.update_status(task_id, new_status)
                except (ValueError, PermissionError) as error:
                    print("GHOST: Gagal kemas kini status:", error)

                executed += 1
                print(
                    f"GHOST: {result.get('tool')} selesai "
                    f"(kod {result.get('returncode')}). Status: {new_status}"
                )
                output = (result.get("stdout") or "").strip()
                if output:
                    print(output)
                error_text = (result.get("stderr") or "").strip()
                if error_text:
                    print("stderr:", error_text)
            else:
                blocked += 1
                print(f"GHOST: Disekat - {outcome.get('reason')}")
        except Exception as error:
            blocked += 1
            print(f"GHOST: Tugas #{task_id} gagal diproses - {error}")

        print()

    print(
        f"GHOST: Autonomi selesai. Dilaksana: {executed}, "
        f"disekat: {blocked}.\n"
    )
    return {"due": len(due), "executed": executed, "blocked": blocked}


def _cmd_due(rest):
    process_due(announce=True)


def _cmd_tools(rest):
    if not rest:
        print("Cara guna: /tools TAJUK TUGASAN\n")
        return

    result = tool_selector.select_tools(rest)

    print(f"\nTUGAS: {result['task']}")
    print("PROFIL:", result.get("profile", "tiada"))
    print("STATUS:", result["status"])

    for item in result.get("recommended_tools", []):
        safe = " SELAMAT-DIJALANKAN" if item["name"] in tool_executor.SAFE_COMMANDS else ""
        available = ", ".join(item.get("available_in") or []) or "tiada"
        print(
            f" - {item['name']} | risiko {item['risk_level']} "
            f"| tersedia: {available}{safe}"
        )

    if result["status"] == "needs_clarification":
        print("Petua: sertakan kata kunci seperti 'system information', 'scan network', 'python'.")

    print()


def _cmd_run(rest):
    initialize()
    parts = rest.split()

    if len(parts) < 2 or not parts[0].isdigit():
        print("Cara guna: /run ID TOOL\n")
        return

    task_id = int(parts[0])
    tool_name = parts[1].strip().lower()

    task = task_manager.get_task(task_id)
    if task is None:
        print("GHOST: Tugas tidak dijumpai.\n")
        return

    result = tool_executor.prepare_and_execute(task["title"], tool_name)

    if not result.get("execution_performed"):
        reason = result.get("reason") or result.get("status", "disekat")
        print(f"GHOST: Tidak dijalankan - {reason}\n")
        return

    success = result.get("returncode") == 0
    new_status = "completed" if success else "failed"

    try:
        task_manager.update_status(task_id, new_status)
    except (ValueError, PermissionError) as error:
        print("GHOST: Gagal kemas kini status:", error)

    print(
        f"GHOST: {tool_name} selesai (kod {result.get('returncode')}). "
        f"Status: {new_status}"
    )
    output = (result.get("stdout") or "").strip()
    if output:
        print(output)
    error_text = (result.get("stderr") or "").strip()
    if error_text:
        print("stderr:", error_text)
    print()


def _prompt(label, default=""):
    value = input(label).strip()
    return value or default


def _cmd_owner(rest):
    initialize()
    parts = rest.split(maxsplit=1)
    action = parts[0].lower() if parts else "status"
    argument = parts[1].strip() if len(parts) > 1 else ""

    if action == "status":
        configured = (
            owner_auth.AUTH_FILE.is_file()
            and not owner_auth.AUTH_FILE.is_symlink()
        )
        print("\n--- STATUS PEMILIK ---")
        print("Pengesahan pemilik:", "AKTIF" if configured else "BELUM DITETAPKAN")
        if not configured:
            print("Jalankan /owner setup untuk menetapkan passphrase pemilik.")

        summary = owner_authorization.permission_summary()
        print(
            "Kebenaran aktif:", summary["active"],
            "| dibatalkan:", summary["revoked"],
        )
        print()
        return

    if action == "list":
        owner_authorization.list_permissions()
        return

    if action == "setup":
        try:
            owner_auth.setup_owner_auth()
        except (FileExistsError, ValueError) as error:
            print("GHOST:", error)
        return

    if action == "grant":
        tool_name = _prompt("Alat (contoh uname): ")
        environment = _prompt("Persekitaran [termux]: ", "termux")
        scope = _prompt("Skop tugas tepat (mesti sama dengan tajuk tugas): ")
        risk_text = _prompt("Tahap risiko maksimum 1-3 [1]: ", "1")
        expiry_text = _prompt("Tamat dalam jam (kosong = tiada): ")
        name = _prompt(
            "Nama kebenaran [Autonomi]: ",
            f"Autonomi {tool_name}".strip(),
        )

        try:
            risk = int(risk_text)
            expiry = int(expiry_text) if expiry_text else None
            granted = owner_authorization.grant_permission(
                name, tool_name, environment, scope, risk, expiry
            )
            if granted:
                print("GHOST: Kebenaran autonomi aktif.\n")
            else:
                print("GHOST: Kebenaran tidak diberikan.\n")
        except ValueError as error:
            print("GHOST: Kebenaran tidak sah:", error, "\n")
        return

    if action == "revoke":
        if not argument.isdigit():
            print("Cara guna: /owner revoke ID\n")
            return
        owner_authorization.revoke_permission(int(argument))
        return

    print("Arahan pemilik tidak dikenali. Guna /owner status|list|setup|grant|revoke.\n")


def _cmd_autoplan(rest, memory_context_provider=None):
    objective = rest.strip()
    if not objective:
        print("Cara guna: /autoplan OBJEKTIF\n")
        return

    from core.intelligence.reasoning_engine import ask_reasoning

    context = ""
    if callable(memory_context_provider):
        try:
            context = memory_context_provider(objective) or ""
        except Exception:
            context = ""

    try:
        plan = ask_reasoning(objective, memory_context=context)
    except Exception as error:
        print("GHOST: Perancangan gagal:", error, "\n")
        return

    print("\n===== PELAN AUTONOMI =====")
    print("Objektif:", plan.get("objective", objective))
    print("Risiko:", plan.get("risk_level", 1))
    print("Status:", plan.get("status", "planned"))

    if plan.get("approval_required"):
        print("Kelulusan pemilik:", plan.get("approval_reason", "diperlukan"))

    risk_level = int(plan.get("risk_level", 1))
    created = []

    for step in plan.get("plan", []):
        if isinstance(step, str):
            text = step
        elif isinstance(step, dict):
            text = " ".join(
                str(value) for value in step.values()
                if isinstance(value, str) and value.strip()
            )
        else:
            continue

        text = " ".join(text.split())[:200]
        if not text:
            continue

        task_id = task_manager.add_task(
            text,
            priority="normal",
            risk_level=risk_level,
        )
        created.append(task_id)
        print(f"  [#{task_id}] {text}")

    if created:
        print(
            f"\nGHOST: {len(created)} tugas didaftarkan. "
            "Guna /schedule ID +1h kemudian /due.\n"
        )
    else:
        print("\nGHOST: Tiada langkah pelan yang boleh didaftarkan.\n")
