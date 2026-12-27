"""End-to-end tests for the PLE agent harness, with no API key and no Docker.

These tests exercise the real ``serve.solve`` and the real ``taskbridge`` protocol
over a local WebSocket. The only things faked are the language model (a scripted
responder) and the evaluator (a socket that answers exec/read_file/write_file
against a temp directory). Everything else - the three roles, the time budgeting,
the fix rounds, the nudge on empty replies, and the done message - is the real
code.

Run with:
    python -m unittest discover -s tests -v

Requires the dependencies in requirements.txt (openai and websockets).
"""

import asyncio
import base64
import json
import os
import shutil
import sys
import tempfile
import types
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# serve.py reads MODEL_NAME at import time (the competition kit always sets it);
# provide defaults so the tests can import it without a real model.
os.environ.setdefault("MODEL_NAME", "test-model")
os.environ.setdefault("OPENAI_API_KEY", "sk-test")
os.environ.setdefault("OPENAI_BASE_URL", "http://127.0.0.1:1")

import serve  # noqa: E402  (import after sys.path and env fix)
import taskbridge  # noqa: E402
from websockets.asyncio.client import connect  # noqa: E402


class FakeModel:
    """Scripted stand-in for the model.

    Scripts are lists of tool-call dicts or plain-text strings, consumed in order
    per role. Planner, worker and verifier each have their own script, so the
    test does not depend on how many tool turns happen to be emitted. When a
    role's script runs out, it keeps returning its last item, which keeps the
    harness moving instead of raising IndexError.
    """

    def __init__(self, planner, worker, verifier):
        self.planner = list(planner)
        self.worker = list(worker)
        self.verifier = list(verifier)
        self.counts = {"planner": 0, "worker": 0, "verifier": 0}

    def _next(self, role):
        script = getattr(self, role)
        item = script[min(self.counts[role], len(script) - 1)]
        self.counts[role] += 1
        return item

    async def create(self, model, messages, **kwargs):
        system = messages[0]["content"]
        if "You plan an engineering task" in system:
            role = "planner"
        elif "You are an expert engineer" in system:
            role = "worker"
        else:
            role = "verifier"
        item = self._next(role)
        if isinstance(item, str):
            message = types.SimpleNamespace(
                content=item,
                tool_calls=None,
                # serve.py calls model_dump(exclude_none=True) to build the
                # conversation turn; a real pydantic message has it.
                model_dump=lambda exclude_none=True: {
                    "role": "assistant",
                    "content": item,
                },
            )
            finish = "stop"
        else:
            message = types.SimpleNamespace(
                content=None,
                tool_calls=[item],
                model_dump=lambda exclude_none=True: {
                    "role": "assistant",
                    "tool_calls": [item],
                },
            )
            finish = "tool_calls"
        return types.SimpleNamespace(
            usage=types.SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=5,
                prompt_tokens_details=None,
            ),
            choices=[
                types.SimpleNamespace(message=message, finish_reason=finish)
            ],
        )


def _tool(name, args, call_id):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


class FakeEvaluator:
    """Emulates the evaluator side of the PLE serve protocol.

    It receives the task frame, answers exec/read_file/write_file from a temp
    directory, and returns the final message on done.
    """

    def __init__(self, workdir_root):
        self.root = workdir_root
        self.frames = []

    def _path(self, path):
        if path == "/app":
            return self.root
        if path.startswith("/app/"):
            return os.path.join(self.root, path[len("/app/"):])
        return os.path.join(self.root, path.lstrip("/"))

    async def handle(self, ws, instruction, total_sec):
        await ws.send(
            json.dumps(
                {
                    "type": "task",
                    "instruction": instruction,
                    "workdir": "/app",
                    "limits": {"agent_timeout_sec": total_sec},
                }
            )
        )
        async for frame in ws:
            msg = json.loads(frame)
            self.frames.append(msg)
            kind = msg.get("type")
            if kind == "exec":
                command = msg["command"]
                output = ""
                if "cat " in command:
                    target = self._path(command.split("cat ", 1)[1].strip())
                    try:
                        with open(target, encoding="utf-8", errors="replace") as f:
                            output = f.read()
                    except OSError as exc:
                        output = f"ERROR {exc}"
                elif "ls" in command:
                    try:
                        output = "\n".join(sorted(os.listdir(self.root)))
                    except OSError:
                        output = ""
                await ws.send(
                    json.dumps(
                        {
                            "type": "result",
                            "id": msg["id"],
                            "ok": True,
                            "exit_code": 0,
                            "output": output,
                            "truncated": False,
                            "timed_out": False,
                        }
                    )
                )
            elif kind == "read_file":
                data = open(self._path(msg["path"]), "rb").read()
                await ws.send(
                    json.dumps(
                        {
                            "type": "result",
                            "id": msg["id"],
                            "ok": True,
                            "content_b64": base64.b64encode(data).decode(),
                            "size": len(data),
                            "truncated": False,
                        }
                    )
                )
            elif kind == "write_file":
                target = self._path(msg["path"])
                os.makedirs(os.path.dirname(target), exist_ok=True)
                data = base64.b64decode(msg["content_b64"])
                mode = "ab" if msg.get("append") else "wb"
                with open(target, mode) as f:
                    f.write(data)
                await ws.send(
                    json.dumps(
                        {
                            "type": "result",
                            "id": msg["id"],
                            "ok": True,
                            "size": os.path.getsize(target),
                        }
                    )
                )
            elif kind == "done":
                return msg["final_message"]
        return None


async def _run_case(planner, worker, verifier, instruction, total_sec=3600):
    """Runs one full solve() against the fake evaluator and returns a result."""
    model = FakeModel(planner, worker, verifier)
    # Swap in the fake model without touching serve.py's client setup: agent()
    # calls client.chat.completions.create(...), so we replace the client.
    real_client = serve.client
    serve.client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=model.create))
    )
    root = tempfile.mkdtemp(prefix="harness_test_")
    port = _free_port()
    server = asyncio.create_task(taskbridge.serve_forever(serve.solve, port))
    await asyncio.sleep(0.2)
    evaluator = FakeEvaluator(root)
    final = None
    try:
        async with connect(f"ws://127.0.0.1:{port}") as ws:
            final = await asyncio.wait_for(
                evaluator.handle(ws, instruction, total_sec), 60
            )
    finally:
        server.cancel()
        try:
            await server
        except BaseException:
            pass
        serve.client = real_client
        # Capture the output before removing the temp dir so the assertions can
        # read it after this helper returns.
        content = None
        out = os.path.join(root, "out", "report.txt")
        if os.path.exists(out):
            with open(out, encoding="utf-8") as f:
                content = f.read()
        shutil.rmtree(root, ignore_errors=True)
    return {
        "final": final,
        "content": content,
        "counts": model.counts,
        "frames": evaluator.frames,
    }


def _free_port():
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class E2EHarnessTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end behaviour of the real harness loop."""

    INSTRUCTION = "Create /app/out/report.txt containing HELLO-123 and 42."

    def _planner(self):
        return [
            _tool("bash", {"command": "ls -la /app"}, "c1"),
            "PLAN: create /app/out/report.txt containing HELLO-123 and 42.",
        ]

    def _worker_full(self, content="REPORT: HELLO-123 42", sid="c2"):
        return [
            _tool("write_file", {"path": "/app/out/report.txt", "content": content}, sid),
            _tool("bash", {"command": "cat /app/out/report.txt"}, f"{sid}b"),
            f"Summary: wrote /app/out/report.txt with {content!r}.",
        ]

    def _verifier(self, replies):
        # replies is a list; each verifier turn consumes the next one. If there
        # are fewer verifier turns than replies, the last reply repeats.
        return replies

    async def _content(self, result):
        return result["content"]

    async def test_happy_path_passes_on_first_verdict(self):
        result = await _run_case(
            self._planner(),
            self._worker_full(),
            ["PASS"],
            self.INSTRUCTION,
        )
        self.assertEqual(result["final"], "Summary: wrote /app/out/report.txt with 'REPORT: HELLO-123 42'.")
        self.assertEqual(await self._content(result), "REPORT: HELLO-123 42")
        self.assertEqual(result["counts"]["verifier"], 1)
        self.assertIn("done", [f.get("type") for f in result["frames"]])

    async def test_verifier_issue_fixes_and_passes(self):
        result = await _run_case(
            self._planner(),
            [
                _tool("write_file", {"path": "/app/out/report.txt", "content": "REPORT: HELLO-123 42"}, "c2"),
                _tool("bash", {"command": "cat /app/out/report.txt"}, "c2b"),
                "Summary: wrote /app/out/report.txt.",
                _tool("write_file", {"path": "/app/out/report.txt", "content": "REPORT FIXED: HELLO-123 42"}, "c3"),
                "Summary: fixed /app/out/report.txt.",
            ],
            ["1. /app/out/report.txt is missing the number 42", "PASS"],
            self.INSTRUCTION,
        )
        self.assertEqual(await self._content(result), "REPORT FIXED: HELLO-123 42")
        self.assertEqual(result["counts"]["verifier"], 2)

    async def test_stops_after_max_fix_rounds(self):
        # Verifier always flags a gap; harness must do exactly 2 fix rounds then
        # send done, not hang and not loop forever.
        result = await _run_case(
            self._planner(),
            [
                _tool("write_file", {"path": "/app/out/report.txt", "content": "REPORT: HELLO-123 42"}, "c2"),
                _tool("bash", {"command": "cat /app/out/report.txt"}, "c2b"),
                "Summary: wrote /app/out/report.txt.",
                _tool("write_file", {"path": "/app/out/report.txt", "content": "REPORT v2: HELLO-123 42"}, "c3"),
                "Summary: v2 written.",
                _tool("write_file", {"path": "/app/out/report.txt", "content": "REPORT v3: HELLO-123 42"}, "c4"),
                "Summary: v3 written.",
            ],
            ["1. missing 42", "1. still missing 42", "1. still missing 42"],
            self.INSTRUCTION,
        )
        self.assertEqual(result["counts"]["verifier"], 2)
        self.assertIn("done", [f.get("type") for f in result["frames"]])
        # The final message must be the worker's last summary, not a hang.
        self.assertIsInstance(result["final"], str)
        self.assertTrue(result["final"])

    async def test_empty_worker_reply_gets_nudge(self):
        # Worker starts with an empty reply; the harness should nudge it to
        # continue rather than treat that as a final answer.
        result = await _run_case(
            self._planner(),
            [
                "",
                _tool("write_file", {"path": "/app/out/report.txt", "content": "REPORT: HELLO-123 42"}, "c2"),
                _tool("bash", {"command": "cat /app/out/report.txt"}, "c2b"),
                "Summary: wrote /app/out/report.txt.",
            ],
            ["PASS"],
            self.INSTRUCTION,
        )
        self.assertEqual(await self._content(result), "REPORT: HELLO-123 42")
        self.assertEqual(result["counts"]["worker"], 4)  # empty, tool, tool, summary

    async def test_short_task_uses_direct_worker(self):
        # Tasks under 900 s skip planner and verifier entirely (per serve.py).
        result = await _run_case(
            self._planner(),
            [
                _tool("write_file", {"path": "/app/out/report.txt", "content": "SHORT OK 7"}, "c2"),
                "Summary: short done.",
            ],
            ["PASS"],  # never consumed
            self.INSTRUCTION,
            total_sec=600,
        )
        self.assertEqual(await self._content(result), "SHORT OK 7")
        self.assertEqual(result["counts"]["planner"], 0)
        self.assertEqual(result["counts"]["verifier"], 0)
        self.assertGreaterEqual(result["counts"]["worker"], 1)

    async def test_no_model_call_after_complete_when_verifier_passes(self):
        # Once the verifier says PASS, no further worker or verifier turns occur.
        result = await _run_case(
            self._planner(),
            self._worker_full(),
            ["PASS", "1. should never be used"],
            self.INSTRUCTION,
        )
        self.assertEqual(result["counts"]["verifier"], 1)


if __name__ == "__main__":
    unittest.main()
