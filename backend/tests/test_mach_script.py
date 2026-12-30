"""Behaviour of `mach`, the agents' command for running work on a paired machine."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import http.client
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mach"


def load_mach():
    loader = importlib.machinery.SourceFileLoader("mach_script_test", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@contextlib.contextmanager
def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def exec_result(payload, **overrides):
    result = {
        "request_id": payload["request_id"],
        "stdout": "",
        "stderr": "",
        "exit_code": 0,
        "truncated": False,
    }
    result.update(overrides)
    return result


class MachCancellationTest(unittest.TestCase):
    def test_ctrl_c_requests_cancel_for_the_exact_command(self):
        mach = load_mach()
        host = {"id": "h_test", "name": "Host", "online": True}
        mach._hosts = lambda: [host]
        calls = []

        def call(path, payload=None, method="GET", retry_until=None):
            calls.append((path, payload, method))
            if path.endswith("/exec"):
                raise KeyboardInterrupt
            return {"ok": True}

        mach._call = call
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = mach.main(["-m", "Host", "sleep 30"])

        self.assertEqual(result, 130)
        self.assertEqual(calls[0][2], "POST")
        request_id = calls[0][1]["request_id"]
        self.assertRegex(request_id, r"^[a-f0-9]{16}$")
        self.assertEqual(
            calls[1],
            (
                f"/api/connect/hosts/h_test/commands/{request_id}/cancel",
                {},
                "POST",
            ),
        )
        self.assertIn("asked Host to stop", stderr.getvalue())


class MachTargetingTest(unittest.TestCase):
    def test_exact_host_id_wins_over_another_hosts_name_substring(self):
        mach = load_mach()
        hosts = [
            {"id": "h_exact", "name": "Desk", "online": True},
            {"id": "h_other", "name": "h_exact backup", "online": True},
        ]
        self.assertEqual(mach._matches(hosts, "h_exact"), [hosts[0]])

    def test_name_substring_stays_explicit_about_ambiguity(self):
        mach = load_mach()
        hosts = [
            {"id": "h_one", "name": "Build desk", "online": True},
            {"id": "h_two", "name": "Desk laptop", "online": True},
        ]
        self.assertEqual(mach._matches(hosts, "desk"), hosts)

    def test_exact_name_wins_over_longer_names_containing_it(self):
        mach = load_mach()
        hosts = [
            {"id": "h_web", "name": "Web", "online": True},
            {"id": "h_staging", "name": "web-staging", "online": True},
        ]
        self.assertEqual(mach._matches(hosts, "web"), [hosts[0]])
        self.assertEqual(mach._matches(hosts, "stag"), [hosts[1]])

    def test_invalid_timeout_is_a_bounded_user_error(self):
        mach = load_mach()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            mach.main(["-m", "Host", "-t", "later", "echo ok"])
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("whole number of seconds, at least 1", stderr.getvalue())

    def test_timeout_below_one_second_is_not_silently_clamped(self):
        mach = load_mach()
        mach._hosts = mock.Mock()

        for raw_timeout in ("0", "-5"):
            with self.subTest(raw_timeout=raw_timeout), \
                    contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as raised:
                mach.main(["-m", "Host", "-t", raw_timeout, "echo ok"])
            self.assertEqual(raised.exception.code, 1)

        mach._hosts.assert_not_called()

    def test_missing_machine_value_fails_without_a_network_call(self):
        mach = load_mach()
        mach._hosts = mock.Mock()
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mach.main(["-m"])

        mach._hosts.assert_not_called()
        self.assertIn("needs a machine name", stderr.getvalue())

    def test_remote_exit_and_truncation_are_reported(self):
        mach = load_mach()
        mach._hosts = lambda: [{"id": "h_test", "name": "Host", "online": True}]
        mach._call = lambda _path, payload, *_args, **_kwargs: exec_result(
            payload, stdout="out", stderr="err", exit_code=7, truncated=True,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = mach.main(["-m", "Host", "echo ok"])
        self.assertEqual(result, 7)
        self.assertEqual(stdout.getvalue(), "out")
        self.assertIn("err", stderr.getvalue())
        self.assertIn("output was truncated", stderr.getvalue())

    def test_double_dash_allows_a_command_that_looks_like_a_mach_option(self):
        mach = load_mach()
        mach._hosts = lambda: [{"id": "h_test", "name": "Host", "online": True}]
        calls = []
        mach._call = lambda path, payload=None, method="GET", retry_until=None: (
            calls.append(payload) or exec_result(payload)
        )

        result = mach.main(["-m", "Host", "--", "--list"])

        self.assertEqual(result, 0)
        self.assertEqual(calls[0]["cmd"], "--list")

    def test_cwd_uses_the_structured_remote_field(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Host", "online": True,
            "platform": "Linux 6.8",
        }]
        calls = []
        mach._call = lambda path, payload=None, method="GET", retry_until=None: (
            calls.append((path, payload, method))
            or exec_result(payload, stdout="/srv/app\n")
        )

        with contextlib.redirect_stdout(io.StringIO()):
            result = mach.main(["-m", "Host", "-C", "/srv/app", "pwd"])

        self.assertEqual(result, 0)
        self.assertEqual(calls[0][1]["cwd"], "/srv/app")
        self.assertEqual(calls[0][1]["cmd"], "pwd")

    def test_a_description_travels_apart_from_the_command(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Host", "online": True,
            "platform": "Linux 6.8",
        }]
        calls = []
        mach._call = lambda path, payload=None, method="GET", retry_until=None: (
            calls.append(payload) or exec_result(payload)
        )

        mach.main(["-m", "Host", "-d", " Check free\n disk space ", "df -h"])
        mach.main(["-m", "Host", "--describe", "x" * 500, "df -h"])
        mach.main(["-m", "Host", "df -h"])

        self.assertEqual(calls[0]["description"], "Check free disk space")
        self.assertEqual(calls[0]["cmd"], "df -h")
        self.assertEqual(len(calls[1]["description"]), 120)
        self.assertNotIn("description", calls[2])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            mach.main(["-m", "Host", "-d", " ", "df -h"])

    def test_cwd_rejects_a_path_relative_to_the_runner_service(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Host", "online": True,
            "platform": "Linux 6.8",
        }]
        mach._call = mock.Mock()
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mach.main(["-m", "Host", "-C", "projects/app", "pwd"])

        mach._call.assert_not_called()
        self.assertIn("must be an absolute path", stderr.getvalue())

    def test_windows_drive_path_is_accepted_as_remote_cwd(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Desk", "online": True,
            "platform": "Windows 11",
        }]
        calls = []
        mach._call = lambda path, payload=None, method="GET", retry_until=None: (
            calls.append(payload) or exec_result(payload)
        )

        result = mach.main(["-m", "Desk", "-C", "C:\\work\\app", "cd"])

        self.assertEqual(result, 0)
        self.assertEqual(calls[0]["cwd"], "C:\\work\\app")

    def test_windows_cwd_rejects_a_path_relative_to_the_current_drive(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Desk", "online": True,
            "platform": "Windows 11",
        }]
        mach._call = mock.Mock()
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mach.main(["-m", "Desk", "-C", "\\work\\app", "cd"])

        mach._call.assert_not_called()
        self.assertIn("must be an absolute path", stderr.getvalue())

    def test_posix_script_preserves_shell_and_template_syntax(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Host", "online": True,
            "platform": "Linux 6.8",
        }]
        calls = []
        mach._call = lambda path, payload=None, method="GET", retry_until=None: (
            calls.append((path, payload, method))
            or exec_result(payload, stdout="ok\n")
        )
        script = "set -eu\nname=kept\nprintf '%s\\n' '{{$name, $_ := .Networks}}'\n"

        with mock.patch.object(mach.sys, "stdin", io.StringIO(script)), \
                contextlib.redirect_stdout(io.StringIO()):
            result = mach.main([
                "-m", "Host", "--script", "--shell", "bash",
            ])

        self.assertEqual(result, 0)
        self.assertEqual(calls[0][1]["script"], script)
        self.assertEqual(calls[0][1]["shell"], "bash")
        self.assertNotIn("cmd", calls[0][1])

    def test_literal_script_keeps_cwd_as_structured_data(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Host", "online": True,
            "platform": "Linux 6.8",
        }]
        calls = []
        mach._call = lambda path, payload=None, method="GET", retry_until=None: (
            calls.append((path, payload, method))
            or exec_result(payload, stdout="ok\n")
        )
        script = "set -eu\nname='$literal'\nprintf '%s\\n' \"$name\"\n"

        with mock.patch.object(mach.sys, "stdin", io.StringIO(script)), \
                contextlib.redirect_stdout(io.StringIO()):
            result = mach.main([
                "-m", "Host", "-C", "/srv/app", "--script", "--shell", "bash",
            ])

        self.assertEqual(result, 0)
        payload = calls[0][1]
        self.assertNotIn("cmd", payload)
        self.assertEqual(payload["script"], script)
        self.assertEqual(payload["shell"], "bash")
        self.assertEqual(payload["cwd"], "/srv/app")

    def test_script_input_is_bounded_before_payload_construction(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Host", "online": True,
            "platform": "Linux 6.8",
        }]
        mach._call = mock.Mock()
        # Exercise the resource boundary without allocating a huge fixture.
        mach._MAX_REQUEST_BODY_BYTES = 32
        stdin = io.StringIO("x" * 100)

        with mock.patch.object(mach.sys, "stdin", stdin), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            mach.main(["-m", "Host", "--script"])

        self.assertEqual(stdin.tell(), 33)
        mach._call.assert_not_called()

    def test_script_input_budget_counts_utf8_bytes_not_characters(self):
        mach = load_mach()
        mach._MAX_REQUEST_BODY_BYTES = 32
        for script, accepted in [("é" * 16, True), ("é" * 17, False)]:
            with self.subTest(accepted=accepted), \
                    mock.patch.object(mach.sys, "stdin", io.StringIO(script)), \
                    contextlib.redirect_stderr(io.StringIO()):
                if accepted:
                    self.assertEqual(mach._read_script(), script)
                else:
                    with self.assertRaises(SystemExit):
                        mach._read_script()

    def test_script_above_64_kib_is_transmitted_intact_as_utf8_json(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Host", "online": True,
            "platform": "Linux 6.8",
        }]
        script = "# café 🛰 '$literal'\n" * 20_000 + "printf ready\n"
        captured = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                captured.append(json.loads(body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(exec_result(captured[-1])).encode())

            def log_message(self, *args):
                pass

        with serve(Handler) as server, mock.patch.dict(os.environ, {
            "API_BASE_URL": f"http://127.0.0.1:{server.server_port}",
            "AGENT_TOKEN": "test-token",
        }), mock.patch.object(mach.sys, "stdin", io.StringIO(script)):
            self.assertEqual(mach.main(["-m", "Host", "--script", "--shell", "bash"]), 0)
        self.assertEqual(captured[0]["script"], script)
        self.assertNotIn("cmd", captured[0])

    def test_empty_and_nul_scripts_are_still_rejected(self):
        mach = load_mach()
        for script in ("", " \n", "echo bad\x00"):
            with self.subTest(script=script), \
                    mock.patch.object(mach.sys, "stdin", io.StringIO(script)), \
                    contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                mach._read_script()

    def test_windows_literal_script_has_no_cmd_length_ceiling(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Desk", "online": True,
            "platform": "Windows 11",
        }]
        calls = []
        mach._call = lambda path, payload=None, method="GET", retry_until=None: (
            calls.append(payload) or exec_result(payload)
        )
        script = "Write-Output 'ready'\n" + ("#" * 12_000)

        with mock.patch.object(mach.sys, "stdin", io.StringIO(script)):
            result = mach.main(["-m", "Desk", "--script"])

        self.assertEqual(result, 0)
        self.assertEqual(calls[0]["script"], script)
        self.assertNotIn("cmd", calls[0])

    def test_windows_runner_rejects_an_unsupported_shell_locally(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Desk", "online": True,
            "platform": "Windows 11",
        }]
        mach._call = mock.Mock()
        stderr = io.StringIO()

        with mock.patch.object(mach.sys, "stdin", io.StringIO("echo ready\n")), \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mach.main(["-m", "Desk", "--script", "--shell", "cmd.exe"])

        mach._call.assert_not_called()
        self.assertIn("supports powershell or pwsh", stderr.getvalue())



    def test_windows_command_limit_counts_utf16_units(self):
        mach = load_mach()
        mach._hosts = lambda: [{
            "id": "h_test", "name": "Desk", "online": True,
            "platform": "Windows 11",
        }]
        mach._call = mock.Mock()
        command = "echo " + ("🚀" * 4_000)

        with contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            mach.main(["-m", "Desk", command])

        self.assertLess(len(command), mach._MAX_WINDOWS_COMMAND_CHARS)
        self.assertGreater(
            mach._windows_command_units(command),
            mach._MAX_WINDOWS_COMMAND_CHARS,
        )
        mach._call.assert_not_called()

    def test_posix_inline_command_is_not_limited_by_old_character_guard(self):
        mach = load_mach()
        mach._hosts = lambda: [{"id": "h_test", "name": "Host", "online": True,
                                "platform": "Linux"}]
        sent = []
        mach._call = lambda path, payload=None, *a, **k: (
            sent.append(payload) or exec_result(payload)
        )
        command = "printf ready # " + "é" * 70_000
        self.assertEqual(mach.main(["-m", "Host", command]), 0)
        self.assertEqual(sent[0]["cmd"], command)

    def test_silent_remote_failure_has_a_diagnostic(self):
        mach = load_mach()
        mach._hosts = lambda: [{"id": "h_test", "name": "Host", "online": True}]
        mach._call = lambda _path, payload, *_args, **_kwargs: exec_result(
            payload, exit_code=2,
        )
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            result = mach.main(["-m", "Host", "false"])

        self.assertEqual(result, 2)
        self.assertIn("exited 2 without producing output", stderr.getvalue())

    def test_invalid_command_result_is_a_bounded_user_error(self):
        mach = load_mach()
        mach._hosts = lambda: [{"id": "h_test", "name": "Host", "online": True}]
        mach._call = lambda _path, payload, *_args, **_kwargs: exec_result(
            payload, stdout=["not", "text"],
        )
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            mach.main(["-m", "Host", "true"])

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("invalid command result", stderr.getvalue())

    def test_command_result_requires_complete_matching_request_identity(self):
        mach = load_mach()
        for result in ({}, {
            "request_id": "wrong",
            "stdout": "",
            "stderr": "",
            "exit_code": 0,
            "truncated": False,
        }):
            with self.subTest(result=result), \
                    contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as raised:
                mach._command_result(result, "expected")
            self.assertEqual(raised.exception.code, 2)


class MachStreamingTest(unittest.TestCase):
    HOST = {"id": "h_test", "name": "Host", "online": True}

    def streaming_mach(self, views, calls=None):
        """A Möbius that starts the command, then answers output reads."""
        mach = load_mach()
        mach._hosts = lambda: [self.HOST]
        views = list(views)
        state = {"request_id": None}

        def call(path, payload=None, method="GET", retry_until=None):
            if calls is not None:
                calls.append((path, payload, method))
            if path.endswith("/exec"):
                state["request_id"] = payload["request_id"]
                return {"request_id": payload["request_id"], "state": "running"}
            if "/output?" in path:
                view = views.pop(0)
                if callable(view):
                    view = view(state["request_id"])
                return {"request_id": state["request_id"], **view}
            return {"ok": True}

        mach._call = call
        return mach, state

    @staticmethod
    def result(exit_code=0, stdout="", stderr="", truncated=False):
        return {"stdout": stdout, "stderr": stderr, "exit_code": exit_code,
                "truncated": truncated}

    def run_mach(self, mach, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = mach.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_output_prints_as_it_arrives_then_exits_with_remote_status(self):
        calls = []
        mach, _state = self.streaming_mach([
            {"chunks": [{"seq": 0, "stream": "stdout", "text": "step 1\n"}],
             "next": 1, "gap": False, "result": None},
            {"chunks": [{"seq": 1, "stream": "stderr", "text": "warn\n"}],
             "next": 2, "gap": False, "result": None},
            lambda request_id: {
                "chunks": [], "next": 2, "gap": False, "output_seq": 2,
                "result": {"request_id": request_id,
                           **self.result(3, "step 1\n", "warn\n")}},
        ], calls)
        code, out, err = self.run_mach(mach, ["-m", "Host", "-t", "7200", "make"])

        self.assertEqual(code, 3)
        # Streamed text is printed once; the final result is not repeated.
        self.assertEqual(out, "step 1\n")
        self.assertEqual(err, "warn\n")
        exec_payload = calls[0][1]
        self.assertTrue(exec_payload["stream"])
        self.assertEqual(exec_payload["timeout"], 7200)
        self.assertIn("after=1", calls[2][0])
        self.assertIn("after=2", calls[3][0])

    def test_finished_output_drains_every_retained_page_before_exiting(self):
        mach = load_mach()
        mach._hosts = lambda: [self.HOST]
        rid = "a" * 16
        calls = []

        def call(path, payload=None, method="GET", retry_until=None):
            calls.append(path)
            after = int(path.split("after=")[1].split("&")[0])
            result = {"request_id": rid, **self.result(4)}
            return {"request_id": rid, "chunks": [
                {"seq": after, "stream": "stdout", "text": f"{after}\n"}],
                "next": after + 1, "available_next": 3,
                "output_seq": 3, "result": result}

        mach._call = call
        code, out, err = self.run_mach(mach, ["-m", "Host", "--output", rid])
        self.assertEqual((code, out, err), (4, "0\n1\n2\n", ""))
        self.assertEqual(len(calls), 3)
        self.assertIn("after=2", calls[-1])

    def test_output_does_not_apply_attach_preview_limit(self):
        mach = load_mach()
        mach._hosts = lambda: [self.HOST]
        rid = "b" * 16
        body = "x" * (mach._ATTACH_BACKLOG_CHARS + 1)
        mach._call = lambda path, *a, **k: {
            "request_id": rid,
            "chunks": [{"seq": 0, "stream": "stdout", "text": body}],
            "next": 1, "available_next": 1, "output_seq": 1,
            "result": {"request_id": rid, **self.result()},
        }
        code, out, err = self.run_mach(mach, ["-m", "Host", "--output", rid])
        self.assertEqual((code, out, err), (0, body, ""))

    def test_runner_without_live_output_prints_the_final_result(self):
        mach, state = self.streaming_mach([])

        def call(path, payload=None, method="GET", retry_until=None):
            if path.endswith("/exec"):
                state["request_id"] = payload["request_id"]
                return {"request_id": payload["request_id"], "state": "running"}
            return {"request_id": state["request_id"], "chunks": [], "next": 0,
                    "gap": False, "output_seq": None,
                    "result": {"request_id": state["request_id"],
                               **self.result(0, "all at once\n")}}

        mach._call = call
        code, out, _err = self.run_mach(mach, ["-m", "Host", "uname"])
        self.assertEqual((code, out), (0, "all at once\n"))

    def test_lost_live_output_is_announced_and_the_final_output_follows(self):
        mach, state = self.streaming_mach([])

        def call(path, payload=None, method="GET", retry_until=None):
            if path.endswith("/exec"):
                state["request_id"] = payload["request_id"]
                return {"request_id": payload["request_id"], "state": "running"}
            return {"request_id": state["request_id"],
                    "chunks": [{"seq": 0, "stream": "stdout", "text": "a\n"}],
                    "next": 1, "gap": False, "output_seq": 3,
                    "result": {"request_id": state["request_id"],
                               **self.result(0, "a\nb\nc\n")}}

        mach._call = call
        code, out, err = self.run_mach(mach, ["-m", "Host", "job"])
        self.assertEqual(code, 0)
        self.assertEqual(out, "a\na\nb\nc\n")
        self.assertIn("some live output was not delivered", err)

    def test_ctrl_c_while_attached_stops_following_without_cancelling(self):
        mach = load_mach()
        mach._hosts = lambda: [self.HOST]
        calls = []

        def call(path, payload=None, method="GET", retry_until=None):
            calls.append((path, method))
            raise KeyboardInterrupt

        mach._call = call
        code, _out, err = self.run_mach(mach, ["-m", "Host", "--attach", "b" * 16])
        self.assertEqual(code, 130)
        self.assertEqual(len(calls), 1)
        self.assertIn("/commands/" + "b" * 16 + "/output?after=0", calls[0][0])
        self.assertIn("keeps running", err)

    def test_ctrl_c_while_streaming_a_started_command_cancels_it(self):
        calls = []
        mach, _state = self.streaming_mach([], calls)
        original = mach._call

        def call(path, payload=None, method="GET", retry_until=None):
            if "/output?" in path:
                calls.append((path, payload, method))
                raise KeyboardInterrupt
            return original(path, payload, method, retry_until)

        mach._call = call
        code, _out, err = self.run_mach(mach, ["-m", "Host", "sleep 99"])
        self.assertEqual(code, 130)
        self.assertTrue(calls[-1][0].endswith("/cancel"))
        self.assertIn("asked Host to stop", err)

    def test_commands_lists_running_ids_and_labels(self):
        mach = load_mach()
        mach._hosts = lambda: [self.HOST]
        mach._call = lambda path, *args, **kwargs: {
            "running": [{"id": "c" * 16, "state": "running",
                         "started_at": mach.time.time() - 5, "timeout": 3600,
                         "label": "docker build ."}],
            "recent": [{"id": "d" * 16, "finished_at": mach.time.time() - 2,
                        "outcome": "completed", "exit_code": 0,
                        "label": "Check free disk space"}],
        }
        code, out, _err = self.run_mach(mach, ["-m", "Host", "--commands"])
        self.assertEqual(code, 0)
        self.assertIn("c" * 16 + "  running", out)
        self.assertIn("docker build .", out)
        self.assertIn("d" * 16 + "  finished", out)
        self.assertIn("(exit 0)  Check free disk space", out)


class MachFollowEdgeTest(unittest.TestCase):
    HOST = {"id": "h_test", "name": "Host", "online": True}

    def run_mach(self, mach, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = mach.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_gives_up_after_the_time_limit_when_no_result_arrives(self):
        mach = load_mach()
        mach._hosts = lambda: [self.HOST]
        clock = {"now": 1000.0}

        def call(path, payload=None, method="GET", retry_until=None):
            if path.endswith("/exec"):
                return {"request_id": payload["request_id"], "state": "running"}
            clock["now"] += 30  # each silent long-poll takes time
            rid = path.split("/commands/")[1].split("/")[0]
            return {"request_id": rid, "chunks": [], "next": 0, "result": None}

        mach._call = call
        with mock.patch.object(mach.time, "monotonic", lambda: clock["now"]):
            code, _out, err = self.run_mach(
                mach, ["-m", "Host", "-t", "5", "sleep 999"],
            )
        self.assertEqual(code, 124)
        self.assertIn("may be offline", err)
        self.assertIn("--attach", err)

    def test_attach_shows_only_the_latest_backlog(self):
        mach = load_mach()
        mach._hosts = lambda: [self.HOST]
        big = [{"seq": i, "stream": "stdout", "text": f"{i:06d}" + "x" * 993 + "\n"}
               for i in range(100)]
        rid = "a" * 16
        mach._call = lambda path, *a, **k: {
            "request_id": rid, "chunks": big, "next": 100, "output_seq": 100,
            "result": {"request_id": rid, "stdout": "", "stderr": "",
                       "exit_code": 0, "truncated": False},
        }
        code, out, err = self.run_mach(mach, ["-m", "Host", "--attach", rid])
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out), mach._ATTACH_BACKLOG_CHARS)
        self.assertTrue(out.endswith("x\n"))
        self.assertIn("000099", out)
        self.assertNotIn("000000", out)
        self.assertIn("showing the latest output", err)
        self.assertNotIn("not delivered", err)

    def test_a_sequence_jump_is_announced_and_the_final_output_follows(self):
        mach = load_mach()
        mach._hosts = lambda: [self.HOST]
        state = {}

        def call(path, payload=None, method="GET", retry_until=None):
            if path.endswith("/exec"):
                state["rid"] = payload["request_id"]
                return {"request_id": state["rid"], "state": "running"}
            return {"request_id": state["rid"], "next": 4, "output_seq": 4,
                    "chunks": [{"seq": 0, "stream": "stdout", "text": "a\n"},
                               {"seq": 3, "stream": "stdout", "text": "d\n"}],
                    "result": {"request_id": state["rid"], "stdout": "a\nb\nc\nd\n",
                               "stderr": "", "exit_code": 0, "truncated": False}}

        mach._call = call
        code, out, err = self.run_mach(mach, ["-m", "Host", "job"])
        self.assertEqual(code, 0)
        self.assertIn("some output was not kept", err)
        self.assertTrue(out.endswith("a\nb\nc\nd\n"))

    def test_attach_rejects_anything_but_a_command_id(self):
        mach = load_mach()
        mach._hosts = mock.Mock()
        for bad in ("../hosts?x=1", "-t", "abc"):
            with self.subTest(bad=bad), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                mach.main(["-m", "Host", "--attach", bad])
        mach._hosts.assert_not_called()

    def test_time_limit_beyond_a_year_is_refused_locally(self):
        mach = load_mach()
        mach._hosts = mock.Mock()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            mach.main(["-m", "Host", "-t", str(mach._MAX_TIMEOUT + 1), "true"])
        mach._hosts.assert_not_called()


class MachHttpErrorTest(unittest.TestCase):
    def test_lost_post_response_retries_same_request_and_admission_deadline(self):
        mach = load_mach()
        mach._hosts = lambda: [{"id": "h_test", "name": "Host", "online": True}]
        sent = []

        def open_request(req, timeout):
            body = json.loads(req.data)
            sent.append(body)
            if len(sent) == 1:
                raise http.client.IncompleteRead(b'{"request_id":')
            return io.BytesIO(json.dumps(exec_result(body)).encode())

        with mock.patch.dict(os.environ, {
            "API_BASE_URL": "http://mobius.test", "AGENT_TOKEN": "test-token",
        }), mock.patch.object(mach._API_OPENER, "open", side_effect=open_request), \
                mock.patch.object(mach.time, "sleep"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mach.main(["-m", "Host", "echo ok"]), 0)

        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertLessEqual(sent[0]["admission_deadline"] - mach.time.time(), 10)
        self.assertGreater(sent[0]["admission_deadline"] - mach.time.time(), 0)

    def test_connection_reset_after_lost_post_response_names_recovery_id(self):
        mach = load_mach()
        rid = "c" * 16
        with mock.patch.dict(os.environ, {
            "API_BASE_URL": "http://mobius.test", "AGENT_TOKEN": "test-token",
        }), mock.patch.object(mach._API_OPENER, "open", side_effect=ConnectionResetError("reset")), \
                contextlib.redirect_stderr(io.StringIO()) as stderr, \
                self.assertRaises(SystemExit) as raised:
            mach._call("/api/connect/hosts/h/exec", {"request_id": rid}, "POST")
        self.assertEqual(raised.exception.code, 2)
        self.assertIn(rid, stderr.getvalue())
        self.assertIn("--attach", stderr.getvalue())

    def test_request_budget_includes_json_escaping_metadata_and_utf8(self):
        mach = load_mach()
        for script in ('"' * 20, "é" * 20, "\n" * 20):
            payload = {"script": script, "shell": "bash"}
            encoded_size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            for limit in (encoded_size - 1, encoded_size):
                with self.subTest(script=script, limit=limit), mock.patch.dict(os.environ, {
                    "API_BASE_URL": "http://mobius.test",
                    "AGENT_TOKEN": "test-token",
                }), mock.patch.object(mach, "_MAX_REQUEST_BODY_BYTES", limit), \
                        mock.patch.object(mach._API_OPENER, "open", return_value=io.BytesIO(b'{}')) as opened, \
                        contextlib.redirect_stderr(io.StringIO()):
                    if limit < encoded_size:
                        with self.assertRaises(SystemExit):
                            mach._call("/api/connect/hosts/h/exec", payload, "POST")
                        opened.assert_not_called()
                    else:
                        self.assertEqual(mach._call("/api/connect/hosts/h/exec", payload, "POST"), {})
                        self.assertEqual(len(opened.call_args.args[0].data), encoded_size)


    def test_short_calls_use_a_bounded_network_timeout(self):
        mach = load_mach()
        response = io.BytesIO(b'{"hosts":[]}')
        with mock.patch.dict(os.environ, {
            "API_BASE_URL": "http://mobius.test",
            "AGENT_TOKEN": "test-token",
        }), mock.patch.object(
            mach._API_OPENER, "open", return_value=response,
        ) as open_request:
            result = mach._call("/api/connect/hosts")

        self.assertEqual(result, {"hosts": []})
        self.assertEqual(open_request.call_args.kwargs["timeout"], 30)

    def test_exec_call_uses_the_remaining_retry_window(self):
        mach = load_mach()
        response = io.BytesIO(b'{"stdout":"ready"}')
        with mock.patch.dict(os.environ, {
            "API_BASE_URL": "http://mobius.test",
            "AGENT_TOKEN": "test-token",
        }), mock.patch.object(
            mach._API_OPENER, "open", return_value=response,
        ) as open_request, mock.patch.object(
            mach.time, "monotonic", return_value=100,
        ):
            result = mach._call(
                "/api/connect/hosts/h/exec",
                {"request_id": "a" * 16},
                "POST",
                retry_until=145,
            )

        self.assertEqual(result, {"stdout": "ready"})
        self.assertEqual(open_request.call_args.kwargs["timeout"], 45)

    def test_success_response_must_be_a_json_object(self):
        mach = load_mach()
        response = io.BytesIO(b'[]')
        with mock.patch.dict(os.environ, {
            "API_BASE_URL": "http://mobius.test",
            "AGENT_TOKEN": "test-token",
        }), mock.patch.object(
            mach._API_OPENER, "open", return_value=response,
        ), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as raised:
            mach._call("/api/connect/hosts")

        self.assertEqual(raised.exception.code, 2)

    def test_transient_exec_failure_retries_the_same_request(self):
        mach = load_mach()
        error = urllib.error.HTTPError(
            "http://mobius.test/api/connect/hosts/h/exec",
            502,
            "upstream error",
            {},
            io.BytesIO(b"upstream error"),
        )
        responses = [error, io.BytesIO(b'{"stdout":"ready"}')]
        with mock.patch.dict(os.environ, {
            "API_BASE_URL": "http://mobius.test",
            "AGENT_TOKEN": "test-token",
        }), mock.patch.object(
            mach._API_OPENER, "open", side_effect=responses,
        ), mock.patch.object(mach.time, "sleep") as sleep:
            result = mach._call(
                "/api/connect/hosts/h/exec",
                {"request_id": "a" * 16},
                "POST",
                mach.time.monotonic() + 10,
            )

        self.assertEqual(result, {"stdout": "ready"})
        self.assertEqual(sleep.call_count, 1)

    def test_non_object_json_error_body_stays_a_bounded_user_error(self):
        mach = load_mach()
        error = urllib.error.HTTPError(
            "http://mobius.test/api/connect/hosts", 500, "error", {},
            io.BytesIO(b'["unexpected"]'),
        )
        with mock.patch.dict(os.environ, {
            "API_BASE_URL": "http://mobius.test",
            "AGENT_TOKEN": "test-token",
        }), mock.patch.object(mach._API_OPENER, "open", side_effect=error):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                mach._call("/api/connect/hosts")
        self.assertEqual(raised.exception.code, 2)
        self.assertIn('["unexpected"]', stderr.getvalue())

    def test_empty_http_error_has_a_diagnostic_and_closes_its_response(self):
        mach = load_mach()
        body = io.BytesIO(b"")
        error = urllib.error.HTTPError(
            "http://mobius.test/api/connect/hosts", 418, "teapot", {}, body,
        )
        with mock.patch.dict(os.environ, {
            "API_BASE_URL": "http://mobius.test",
            "AGENT_TOKEN": "test-token",
        }), mock.patch.object(mach._API_OPENER, "open", side_effect=error):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
                mach._call("/api/connect/hosts")

        self.assertIn("HTTP 418 (teapot)", stderr.getvalue())
        self.assertTrue(body.closed)

    def test_authenticated_requests_ignore_proxy_environment(self):
        direct_requests = []
        proxy_requests = []

        class DirectHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                direct_requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"hosts":[]}')

            def log_message(self, _format, *_args):
                pass

        class ProxyHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                proxy_requests.append(self.path)
                self.send_response(502)
                self.end_headers()

            def log_message(self, _format, *_args):
                pass

        with serve(DirectHandler) as direct, serve(ProxyHandler) as proxy, \
                mock.patch.dict(os.environ, {
                    "API_BASE_URL": f"http://127.0.0.1:{direct.server_port}",
                    "AGENT_TOKEN": "test-owner-token",
                    "HTTP_PROXY": f"http://127.0.0.1:{proxy.server_port}",
                    "http_proxy": f"http://127.0.0.1:{proxy.server_port}",
                    "NO_PROXY": "",
                    "no_proxy": "",
                }):
            mach = load_mach()
            result = mach._call("/api/connect/hosts")

        self.assertEqual(result, {"hosts": []})
        self.assertEqual(direct_requests, ["/api/connect/hosts"])
        self.assertEqual(proxy_requests, [])

    def test_redirect_is_refused_before_authorization_can_move_origins(self):
        mach = load_mach()
        received_authorization = []

        class DestinationHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                received_authorization.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"hosts":[]}')

            def log_message(self, _format, *_args):
                pass

        with serve(DestinationHandler) as destination:
            target = f"http://127.0.0.1:{destination.server_port}/captured"

            class RedirectHandler(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.end_headers()

                def log_message(self, _format, *_args):
                    pass

            with serve(RedirectHandler) as redirector, mock.patch.dict(os.environ, {
                "API_BASE_URL": f"http://127.0.0.1:{redirector.server_port}",
                "AGENT_TOKEN": "test-owner-token",
            }):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), \
                        self.assertRaises(SystemExit) as raised:
                    mach._call("/api/connect/hosts")

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("redirected an authenticated request", stderr.getvalue())
        self.assertEqual(received_authorization, [])


class MachResponseValidationTest(unittest.TestCase):
    def test_machine_list_requires_named_host_objects(self):
        mach = load_mach()
        mach._call = lambda *_args, **_kwargs: {"hosts": [{"online": True}]}
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            mach._hosts()

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("invalid machine list", stderr.getvalue())

    def test_machine_list_rejects_non_boolean_status_and_non_string_platform(self):
        mach = load_mach()
        valid = {
            "id": "h_test", "name": "Host", "online": True,
            "paired": True, "platform": "Linux 6.8",
        }
        for field, value in (("online", 1), ("paired", "yes"), ("platform", 42)):
            host = {**valid, field: value}
            mach._call = lambda *_args, host=host, **_kwargs: {"hosts": [host]}
            with self.subTest(field=field), \
                    contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as raised:
                mach._hosts()
            self.assertEqual(raised.exception.code, 2)



class MachIncompleteOutputTest(unittest.TestCase):
    def test_capture_failure_is_visible_without_changing_known_success(self):
        mach = load_mach()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = mach._print_result({
                "request_id": "a" * 16, "stdout": "", "stderr": "",
                "exit_code": 0, "truncated": False,
                "output_error": "disk full",
            }, "a" * 16, bodies=False)
        self.assertEqual(code, 0)
        self.assertIn("output is incomplete: disk full", stderr.getvalue())

if __name__ == "__main__":
    unittest.main()


class MachValidationDetailTest(unittest.TestCase):
    def test_request_validation_errors_read_as_messages(self):
        mach = load_mach()
        body = json.dumps({"detail": [
            {"loc": ["body", "timeout"], "msg": "Input should be less than or equal to 3600"},
        ]}).encode()
        error = urllib.error.HTTPError(
            "http://mobius.test/api/connect/hosts/h/exec", 422, "Unprocessable",
            {}, io.BytesIO(body),
        )
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {
            "API_BASE_URL": "http://mobius.test", "AGENT_TOKEN": "t",
        }), mock.patch.object(mach._API_OPENER, "open", side_effect=error), \
                contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            mach._call("/api/connect/hosts/h/exec", {}, "POST")
        self.assertEqual(
            stderr.getvalue().strip(),
            "mach: Input should be less than or equal to 3600",
        )
