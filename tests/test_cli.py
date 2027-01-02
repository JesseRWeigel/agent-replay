import base64
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_replay import cli


class OutputPathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "input.jsonl"
        self.original = (json.dumps({
            "type": "user",
            "message": {"role": "user", "content": [{"type": "text", "text": "Keep this transcript."}]},
        }) + "\n").encode()
        self.source.write_bytes(self.original)

    def run_cli(self, output, *options):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli.main([str(self.source), "-o", str(output), *options])
        return code, err.getvalue()

    def test_export_rejects_source_and_aliases(self):
        symlink = self.root / "symbolic.html"
        symlink.symlink_to(self.source)
        hardlink = self.root / "hard.html"
        os.link(self.source, hardlink)
        for path in (self.source, symlink, hardlink):
            with self.subTest(output=path.name):
                self.source.write_bytes(self.original)
                code, err = self.run_cli(path)
                self.assertEqual(self.source.read_bytes(), self.original)
                self.assertEqual(code, 2)
                self.assertIn("same file", err)

    def test_audit_only_never_writes_even_with_matching_paths(self):
        code, _ = self.run_cli(self.source, "--audit-only")
        self.assertEqual(code, 0)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_audit_only_reports_same_refusal_as_export(self):
        from tests.test_redact import key
        hidden = base64.b64encode(key("ghp_", 36).encode()).decode()
        self.source.write_text(json.dumps({
            "type": "user",
            "message": {"content": "Encoded fixture: " + hidden},
        }) + "\n", encoding="utf-8")
        output = self.root / "replay.html"
        output.write_bytes(b"previous valid replay")
        for options in ((), ("--audit-only",), ("--audit-only", "--allow-leaks")):
            with self.subTest(options=options):
                code, err = self.run_cli(output, *options)
                self.assertEqual(code, 1, err)
                self.assertIn("base64-encoded", err)
                self.assertEqual(output.read_bytes(), b"previous valid replay")

    def test_audit_diagnostics_never_echo_matched_credentials(self):
        # The complete two-character password was previously exposed in stdout,
        # and the first six characters of the decoded token in stderr.
        from tests.test_redact import key
        secret = key("ghp_", 36)
        hidden = base64.b64encode(secret.encode()).decode()
        self.source.write_text(json.dumps({
            "type": "user",
            "message": {"content": 'password="q!"\n' + ('plain text. ' * 20) + 'Encoded fixture: ' + hidden},
        }) + "\n")
        output = self.root / "replay.html"
        for options in (("--audit-only",), ()):
            with self.subTest(options=options):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cli.main([str(self.source), "-o", str(output), *options])
                self.assertEqual(code, 1)
                self.assertFalse(output.exists())
                self.assertNotIn("q!", out.getvalue())
                self.assertNotIn(secret[:6], err.getvalue())
                self.assertIn("base64-encoded", err.getvalue())
                self.assertIn("offset", err.getvalue())

    def test_max_output_limits_inline_diff_preview(self):
        records = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Write", "id": "w",
                 "input": {"content": "A" * 100 + "\n" + "B" * 100}},
                {"type": "tool_use", "name": "Edit", "id": "e",
                 "input": {"old_string": "C" * 100, "new_string": "D" * 100}},
            ]}},
        ]
        self.source.write_text("\n".join(map(json.dumps, records)) + "\n")
        output = self.root / "replay.html"
        code, err = self.run_cli(output, "--max-output", "20")
        self.assertEqual(code, 0, err)
        page = output.read_text()
        payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                             .split("</script>", 1)[0])
        for event, prefix in zip(payload, ("+A", "-C")):
            self.assertEqual(len("".join(event["diff"])), 20)
            self.assertTrue(event["diff"][0].startswith(prefix))
            self.assertEqual(event["diff_trunc"], 182)
        self.assertIn("diff preview truncated", page)
        code, err = self.run_cli(output, "--max-output", "0")
        self.assertEqual(code, 0, err)
        payload = json.loads(output.read_text().split(
            '<script id="events" type="application/json">', 1)[1].split("</script>", 1)[0])
        self.assertEqual([event["diff"] for event in payload], [[], []])
        self.assertEqual([event["diff_trunc"] for event in payload], [202, 202])
        previous = output.read_bytes()
        with self.assertRaises(SystemExit) as error:
            self.run_cli(output, "--max-output", "-1")
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(output.read_bytes(), previous)

    def test_export_redacts_title_tool_and_model_labels_without_changing_cost(self):
        # Low-entropy assignments are intentionally not credential-shaped enough
        # for the independent scanner: verify the exported text literally.
        labels = ("titleprivateword", "toolprivateword", "modelprivateword")
        tool = "Probe\nADMIN_PASSWORD=" + labels[1]
        model = "claude-sonnet-custom\nADMIN_PASSWORD=" + labels[2]
        records = [
            {"type": "assistant", "message": {"model": model,
                "usage": {"input_tokens": 1000000}, "content": [
                    {"type": "tool_use", "name": tool, "id": "probe", "input": {}}
                ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "probe", "content": "done"}
            ]}},
        ]
        self.source.write_text("\n".join(map(json.dumps, records)) + "\n")
        output = self.root / "replay.html"
        code, err = self.run_cli(output, "--title", "Run\nADMIN_PASSWORD=" + labels[0])
        self.assertEqual(code, 0, err)
        page = output.read_text()
        for label in labels:
            with self.subTest(label=label):
                self.assertNotIn(label, page)
        self.assertIn("Run\nADMIN_PASSWORD=[redacted:assigned-secret]", page)
        self.assertIn("Probe\nADMIN_PASSWORD=[redacted:assigned-secret]", page)
        self.assertIn("claude-sonnet-custom\nADMIN_PASSWORD=[redacted:assigned-secret]", page)
        self.assertIn("$3.00", page)
        self.assertIn("1 of 1 billed responses used family-rate", page)
        payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                             .split("</script>", 1)[0])
        self.assertEqual(payload[0]["tool"], payload[1]["tool"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main([str(self.source), "--audit-only", "--title",
                             "Run\nADMIN_PASSWORD=" + labels[0]])
        self.assertEqual(code, 0)
        self.assertIn("4  assigned-secret", out.getvalue())

    def test_export_redacts_multiline_assignments_inside_tool_arguments(self):
        labels = ("fixturepasswordone", "fixturepasswordtwo", "fixturepasswordthree")
        record = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Write", "id": "write",
             "input": {"file_path": "fixture.env",
                       "content": "before\nADMIN_PASSWORD=" + labels[0] + "\nafter",
                       "nested": [{"script": "start\nSERVICE_TOKEN=" + labels[1] + "\nend"}],
                       "password": labels[2], "enabled": True, "count": 2}},
        ]}}
        self.source.write_text(json.dumps(record) + "\n")
        output = self.root / "replay.html"
        code, err = self.run_cli(output)
        self.assertEqual(code, 0, err)
        page = output.read_text()
        for label in labels:
            with self.subTest(label=label):
                self.assertNotIn(label, page)
        payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                             .split("</script>", 1)[0])
        self.assertIn("+ADMIN_PASSWORD=[redacted:assigned-secret]", payload[0]["diff"])
        args = json.loads(payload[0]["args"])
        self.assertEqual(args["nested"][0]["script"],
                         "start\nSERVICE_TOKEN=[redacted:assigned-secret]\nend")
        self.assertEqual(args["password"], "[redacted:assigned-secret]")
        self.assertTrue(args["enabled"])
        self.assertEqual(args["count"], 2)

    def test_export_redacts_full_quoted_secret_arguments(self):
        record = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Probe", "id": "probe",
             "input": {"password": "q7!", "nested": [
                 {"service_token": 'fictional"suffix', "client_secret": "test'apostrophe",
                  "note": "ordinary \"quotation\"", "enabled": True}]}}
        ]}}
        self.source.write_text(json.dumps(record) + "\n")
        output = self.root / "replay.html"
        code, err = self.run_cli(output)
        self.assertEqual(code, 0, err)
        page = output.read_text()
        payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                             .split("</script>", 1)[0])
        args = json.loads(payload[0]["args"])
        self.assertEqual(args["password"], "[redacted:assigned-secret]")
        self.assertEqual(args["nested"][0]["service_token"], "[redacted:assigned-secret]")
        self.assertEqual(args["nested"][0]["client_secret"], "[redacted:assigned-secret]")
        self.assertEqual(args["nested"][0]["note"], 'ordinary "quotation"')
        self.assertTrue(args["nested"][0]["enabled"])
        for leaked in ("q7!", "suffix", "apostrophe"):
            self.assertNotIn(leaked, page)

    def test_cli_redacts_short_http_headers_in_tool_input_and_result(self):
        records = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "id": "probe",
                 "input": {"command": "curl -H 'X-Api-Key: fixture-header-secret' https://example.test"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "probe",
                 "content": "HTTP/1.1 200 OK\nSet-Cookie: sid=fictional-session; HttpOnly\nContent-Type: text/plain"}]}},
        ]
        self.source.write_text("\n".join(map(json.dumps, records)) + "\n")
        output = self.root / "replay.html"
        code, err = self.run_cli(output)
        self.assertEqual(code, 0, err)
        page = output.read_text()
        self.assertNotIn("fixture-header-secret", page)
        self.assertNotIn("fictional-session", page)
        payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                             .split("</script>", 1)[0])
        args = json.loads(payload[0]["args"])
        self.assertEqual(args["command"], "curl -H 'X-Api-Key: [redacted:assigned-secret]' https://example.test")
        self.assertEqual(payload[1]["text"],
                         "HTTP/1.1 200 OK\nSet-Cookie: [redacted:assigned-secret]\nContent-Type: text/plain")

    def test_export_still_replaces_an_existing_distinct_output(self):
        output = self.root / "replay.html"
        output.write_text("old output", encoding="utf-8")
        code, _ = self.run_cli(output)
        self.assertEqual(code, 0)
        self.assertIn("Keep this transcript.", output.read_text(encoding="utf-8"))
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_unpaired_surrogate_does_not_create_or_truncate_output(self):
        self.source.write_text(json.dumps({
            "type": "user",
            "message": {"content": "broken \ud800 transcript"},
        }) + "\n", encoding="utf-8")
        output = self.root / "replay.html"
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    output.write_bytes(b"previous valid replay")
                code, err = self.run_cli(output)
                self.assertEqual(code, 2)
                self.assertIn("UTF-8", err)
                if existing:
                    self.assertEqual(output.read_bytes(), b"previous valid replay")
                else:
                    self.assertFalse(output.exists())

    def test_valid_unicode_remains_visible(self):
        self.source.write_text(json.dumps({
            "type": "user",
            "message": {"content": "日本語 🌱"},
        }) + "\n", encoding="utf-8")
        output = self.root / "replay.html"
        code, err = self.run_cli(output)
        self.assertEqual(code, 0, err)
        self.assertIn("日本語 🌱", output.read_text(encoding="utf-8"))

    def test_invalid_utf8_row_counted_and_valid_neighbors_preserved(self):
        self.source.write_bytes(
            b'{"type":"user","message":{"content":"first intact"}}\n'
            b'{"type":"user","message":{"content":"corrupt \xff row"}}\n'
            + '{"type":"user","message":{"content":"日本語 � 🌱 last intact"}}\n'.encode("utf-8")
        )
        output = self.root / "replay.html"
        code, err = self.run_cli(output)
        self.assertEqual(code, 0, err)
        page = output.read_text(encoding="utf-8")
        self.assertIn("2 events from 3 transcript lines, 1 unparsable", page)
        self.assertIn("first intact", page)
        self.assertIn("日本語 � 🌱 last intact", page)
        self.assertNotIn("corrupt", page)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main([str(self.source), "--audit-only"])
        self.assertEqual(code, 0)
        self.assertIn("3 lines, 2 events, 1 unparsable", out.getvalue())

    def test_only_invalid_utf8_refuses_to_replace_output(self):
        self.source.write_bytes(b'{"type":"user","message":{"content":"\xff"}}\n')
        output = self.root / "replay.html"
        output.write_bytes(b"previous valid replay")
        code, err = self.run_cli(output)
        self.assertEqual(code, 2)
        self.assertIn("produced no events", err)
        self.assertEqual(output.read_bytes(), b"previous valid replay")

    def test_output_io_error_is_reported_without_traceback(self):
        for output in (self.root / "missing" / "replay.html", self.root):
            with self.subTest(output=output):
                code, err = self.run_cli(output)
                self.assertEqual(code, 2)
                self.assertIn("Could not write replay", err)
                self.assertNotIn("Traceback", err)

    def test_failed_publish_preserves_previous_output_and_cleans_temp(self):
        output = self.root / "replay.html"
        output.write_bytes(b"previous valid replay")
        before = set(self.root.iterdir())
        with patch("agent_replay.cli.os.replace", side_effect=OSError("injected failure")) as replace:
            code, err = self.run_cli(output)
        self.assertTrue(replace.called)
        self.assertEqual(code, 2)
        self.assertIn("Could not write replay", err)
        self.assertEqual(output.read_bytes(), b"previous valid replay")
        self.assertEqual(set(self.root.iterdir()), before)

    def test_export_to_symlink_updates_target_without_replacing_link(self):
        target = self.root / "real.html"
        target.write_bytes(b"old output")
        alias = self.root / "alias.html"
        alias.symlink_to(target)
        code, err = self.run_cli(alias)
        self.assertEqual(code, 0, err)
        self.assertTrue(alias.is_symlink())
        self.assertIn("Keep this transcript.", target.read_text(encoding="utf-8"))

class TruncationEvidenceTests(unittest.TestCase):
    def test_cli_discloses_truncated_write_and_arguments(self):
        import re
        import subprocess
        import sys

        lines = [f"line {i:02}" for i in range(40)] + ["important final line"]
        calls = [
            {"type": "tool_use", "name": "Write", "id": "write",
             "input": {"file_path": "sample.txt", "content": "\n".join(lines)}},
            {"type": "tool_use", "name": "Probe", "id": "probe",
             "input": {"description": "x" * 150}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "synthetic.jsonl"
            output = Path(tmp) / "replay.html"
            source.write_text(json.dumps({"type": "assistant",
                                          "message": {"content": calls}}) + "\n")
            run = subprocess.run(
                [sys.executable, "-m", "agent_replay.cli", str(source),
                 "-o", str(output), "--max-output", "64"],
                capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            page = output.read_text()
            rows = json.loads(re.search(
                r'<script id="events" type="application/json">(.*?)</script>',
                page, re.S).group(1))
            self.assertEqual(rows[0]["diff"][-1], " … 1 more lines")
            self.assertEqual(len("".join(rows[0]["diff"][:-1])), 64)
            self.assertEqual(rows[0]["diff_trunc"], 40 * 8 - 64)
            self.assertEqual(rows[1]["args_trunc"],
                             len(json.dumps(calls[1]["input"], indent=1)) - 64)
            self.assertIn("arguments truncated", page)

    def test_cli_structured_result_uses_requested_output_limit(self):
        import re
        import subprocess
        import sys

        result = {"summary": "x" * 4200, "status": "final status marker"}
        content = json.dumps(result)
        records = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Probe", "id": "probe", "input": {}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "probe", "content": result}]}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "synthetic.jsonl"
            output = Path(tmp) / "replay.html"
            source.write_text("\n".join(map(json.dumps, records)) + "\n")
            for limit in (6000, 4100):
                with self.subTest(limit=limit):
                    run = subprocess.run(
                        [sys.executable, "-m", "agent_replay.cli", str(source),
                         "-o", str(output), "--max-output", str(limit)],
                        capture_output=True, text=True)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    rows = json.loads(re.search(
                        r'<script id="events" type="application/json">(.*?)</script>',
                        output.read_text(), re.S).group(1))
                    self.assertEqual(rows[1]["text"], content[:limit])
                    self.assertEqual(rows[1].get("trunc", 0), max(0, len(content) - limit))
