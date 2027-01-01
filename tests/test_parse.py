import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_replay.parse import parse_transcript


def user(text, ts="2026-11-19T10:00:00Z"):
    return {"type": "user", "timestamp": ts, "message": {"content": text}}


class ParseShapeTests(unittest.TestCase):
    def test_mixed_log_keeps_good_events_and_counts_bad_records(self):
        rows = [user("later", "2026-11-19T10:02:00Z"), None, [], 5, "junk",
                user("bad timestamp", 123),
                {"type": "user", "timestamp": "2026-11-19T10:01:00Z",
                 "message": ["not a message"]},
                {"type": ["not a type"]},
                user("first"),
                {"type": "future-record", "timestamp": "2026-11-19T10:01:00Z"},
                user("same timestamp, file order"),
                {"type": "ai-title"}]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            log.write_text("\n".join(map(json.dumps, rows)) + "\n{\n", encoding="utf-8")
            events, stats = parse_transcript(log)

        self.assertEqual(stats["lines"], 13)
        self.assertEqual(stats["unparsable"], 8)
        self.assertEqual(stats["ignored"], 1)
        self.assertEqual(stats["events"], 4)
        self.assertEqual([(event.kind, event.text) for event in events], [
            ("user", "first"), ("user", "same timestamp, file order"),
            ("unknown", "[record of type 'future-record' is not rendered]"), ("user", "later"),
        ])

    def test_unsupported_message_shapes_are_visible_without_copying_payloads(self):
        rows = [
            user([{"type": "text", "text": "before"}, "fictional-scalar-payload",
                  {"type": ["fictional-invalid-type"], "payload": "fictional-block-payload"},
                  None, {"type": "text", "text": "after"}]),
            user({"type": "text", "text": "fictional-unwrapped-payload"}),
            user(42),
            user(None),
            user([]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
            events, stats = parse_transcript(log)
            run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                  "-o", str(out)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            page = out.read_text(encoding="utf-8")
        self.assertEqual(stats["unparsable"], 0)
        self.assertEqual(stats["events"], 7)
        self.assertEqual([(e.kind, e.text) for e in events], [
            ("user", "before"),
            ("unknown", "[unrendered malformed message block]"),
            ("unknown", "[unrendered malformed message block]"),
            ("unknown", "[unrendered malformed message block]"),
            ("user", "after"),
            ("unknown", "[unrendered malformed message block]"),
            ("unknown", "[unrendered malformed message block]"),
        ])
        self.assertIn("7 events from 5 transcript lines", page)
        self.assertIn("[unrendered malformed message block]", page)
        self.assertNotIn("fictional-", page)

    def test_sorts_by_instant_across_offsets_and_optional_fractions(self):
        rows = [
            user("one millisecond later", "2026-11-19T10:00:00.001Z"),
            user("same instant, earlier in file", "2026-11-19T05:00:00-05:00"),
            user("last", "2026-11-19T10:01:00Z"),
            user("same instant, later in file", "2026-11-19T10:00:00Z"),
            user("first timed message", "2026-11-19T15:29:59+05:30"),
            user("no time available", None),
            user("fraction with one digit", "2026-11-19T10:00:00.1Z"),
            user("previous fraction padded", "2026-11-19T10:00:00.100Z"),
            user("sub-microsecond fraction", "2026-11-19T10:00:00.000000001Z"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            log.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
            events, stats = parse_transcript(log)
        self.assertEqual(stats["unparsable"], 0)
        self.assertEqual([event.text for event in events], [
            "no time available", "first timed message",
            "same instant, earlier in file", "same instant, later in file",
            "sub-microsecond fraction", "one millisecond later",
            "fraction with one digit", "previous fraction padded", "last",
        ])
        self.assertEqual(events[2].ts, "2026-11-19T05:00:00-05:00")

    def test_cli_preserves_indentation_and_boundary_newlines_in_message_text(self):
        # Indentation is semantic in code and Markdown; don't modify the initial
        # line of a multiline excerpt or remove its trailing newline.
        excerpt = "    if ready:\n        run()\n"
        reply = "\n\n    code example\n"
        rows = [user(excerpt), user("  \n\t "),
                {"type": "assistant", "message": {"content": [
                    {"type": "text", "text": reply}]}}]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
            run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                  "-o", str(out)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            page = out.read_text(encoding="utf-8")
            payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                                 .split("</script>", 1)[0])
            self.assertEqual([(e["kind"], e["text"], e["len"]) for e in payload],
                             [("assistant", reply, len(reply)), ("user", excerpt, len(excerpt))])

    def test_cli_reports_bad_record_and_exports_good_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("null\n" + json.dumps(user("ordinary replay message")) + "\n",
                           encoding="utf-8")
            run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                  "-o", str(out)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            page = out.read_text(encoding="utf-8")
            self.assertIn("ordinary replay message", page)
            self.assertIn("1 unparsable", page)

    def test_only_bad_records_does_not_overwrite_existing_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("null\n[]\n", encoding="utf-8")
            out.write_text("last good replay", encoding="utf-8")
            run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                  "-o", str(out)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 2, run.stderr)
            self.assertIn("no events from 2 lines", run.stderr)
            self.assertEqual(out.read_text(encoding="utf-8"), "last good replay")

    def test_cli_marks_omitted_nontext_tool_results_without_exporting_payloads(self):
        # Read and browser tools commonly return images, sometimes mixed with text.
        screenshot = {"type": "image", "source": {"type": "base64", "data": "fictional-image-data"}}
        document = {"type": "document", "source": {"type": "url", "url": "https://example.test/private-document"}}
        unknown = {"type": "future_media", "payload": "fictional-future-payload"}
        def result(call_id, content, error=False):
            return {"type": "user", "timestamp": "2026-11-19T10:00:00Z",
                    "message": {"content": [{"type": "tool_result", "tool_use_id": call_id,
                                            "content": content, "is_error": error}]}}
        rows = [
            result("image-only", [screenshot]),
            result("mixed", [{"type": "text", "text": "before image"}, screenshot,
                             {"type": "text", "text": "after image"}, document, unknown, 17], True),
            result("text-only", [{"type": "text", "text": "ordinary text"}]),
            result("empty", []),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
            run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                  "-o", str(out)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            page = out.read_text(encoding="utf-8")
            payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                                 .split("</script>", 1)[0])
            self.assertEqual([e["kind"] for e in payload], ["tool_result"] * 4)
            self.assertEqual([e["text"] for e in payload], [
                "[omitted image content]",
                "before image\n[omitted image content]\nafter image\n[omitted document content]"
                "\n[omitted unsupported content]\n[omitted unsupported content]",
                "ordinary text", "",
            ])
            self.assertEqual([e["err"] for e in payload], [False, True, False, False])
            for hidden in ("fictional-image-data", "private-document", "fictional-future-payload"):
                self.assertNotIn(hidden, page)
            self.assertNotIn("unparsable", page)

    def test_cli_omits_standalone_nontext_tool_result_blocks(self):
        # Some adapters emit a single content block rather than a block array.
        # Do not serialize media source metadata into the shareable replay.
        def result(content):
            return {"type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": "call", "content": content,
            }]}}
        rows = [
            result({"type": "image", "source": {"data": "fictional-image-payload"}}),
            result({"type": "document", "source": {"url": "https://example.test/fictional-document"}}),
            result({"count": 3, "status": "ordinary structured result"}),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
            run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                  "-o", str(out)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            page = out.read_text(encoding="utf-8")
        payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                             .split("</script>", 1)[0])
        self.assertEqual(payload[0]["text"], "[omitted image content]")
        self.assertEqual(payload[1]["text"], "[omitted document content]")
        self.assertEqual(json.loads(payload[2]["text"]),
                         {"count": 3, "status": "ordinary structured result"})
        self.assertNotIn("fictional-image-payload", page)
        self.assertNotIn("fictional-document", page)

    def test_cli_preserves_valid_rows_amid_malformed_message_payloads(self):
        malformed = [
            {"content": [{"type": "text", "text": 123}]},
            {"content": [{"type": "tool_result", "tool_use_id": "call", "content": [{"type": "text", "text": 42}]}]},
            {"content": [{"type": "tool_use", "id": ["call"], "name": "tool", "input": {}}]},
            {"content": "bad usage", "usage": ["invalid"]},
            {"content": "bad model", "model": {"invalid": True}, "usage": {"input_tokens": 1}},
            {"content": "bad count", "usage": {"input_tokens": "invalid"}},
            {"content": "bad cache", "usage": {"cache_creation": {"ephemeral_1h_input_tokens": -1}}},
        ]
        rows = [user("first valid row")]
        rows.extend({"type": "assistant", "message": msg} for msg in malformed)
        rows.append(user("last valid row"))
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
            run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                  "-o", str(out)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            page = out.read_text(encoding="utf-8")
            self.assertIn("first valid row", page)
            self.assertIn("last valid row", page)
            self.assertIn(f"{len(malformed)} unparsable", page)

    def test_cli_handles_invalid_tool_arguments_and_preserves_diffs(self):
        def call(name, arguments, call_id):
            return {"type": "assistant", "timestamp": "2026-11-19T10:00:00Z",
                    "message": {"content": [{
                "type": "tool_use", "id": call_id, "name": name, "input": arguments,
            }]}}

        rows = [
            user("before malformed calls"),
            call("Bash", "not an argument object", "bad-envelope"),
            call("Write", {"file_path": "note.txt", "content": 123}, "bad-write"),
            call("Edit", {"old_string": "before", "new_string": ["after"]}, "bad-edit"),
            call("Edit", {"old_string": "one", "new_string": "two"}, "good-edit"),
            call("Write", {"file_path": "note.txt", "content": "hello"}, "good-write"),
            user("after malformed calls"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
            run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                  "-o", str(out)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            page = out.read_text(encoding="utf-8")
            self.assertIn("1 unparsable", page)
            payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                                 .split("</script>", 1)[0])
            self.assertEqual(payload[0]["text"], "before malformed calls")
            self.assertEqual(payload[-1]["text"], "after malformed calls")
            self.assertEqual(len(payload), 6)
            self.assertEqual(json.loads(payload[1]["args"])["content"], 123)
            self.assertIsNone(payload[1]["diff"])
            self.assertEqual(json.loads(payload[2]["args"])["new_string"], ["after"])
            self.assertIsNone(payload[2]["diff"])
            self.assertEqual(payload[3]["diff"], ["-one", "+two"])
            self.assertEqual(payload[4]["diff"], ["+hello"])

    def test_cli_counts_ambiguous_json_rows_instead_of_replaying_them(self):
        rows = [
            json.dumps(user("before malformed rows")),
            '{"type":"user","message":{"content":"contradictory first","content":"contradictory last"}}',
            '{"type":"user","type":"assistant","message":{"content":"ambiguous role"}}',
            '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call","name":"Bash","input":{"duration":NaN}}]}}',
            '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call","name":"Bash","input":{"duration":Infinity}}]}}',
            json.dumps(user("after malformed rows")),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("\n".join(rows) + "\n", encoding="utf-8")
            run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                  "-o", str(out)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            page = out.read_text(encoding="utf-8")
            self.assertIn("4 unparsable", page)
            payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                                 .split("</script>", 1)[0])
            self.assertEqual([event["text"] for event in payload],
                             ["before malformed rows", "after malformed rows"])

    def test_cli_rejects_non_boolean_flags_and_falsey_invalid_usage(self):
        def bad_result(value):
            return {"type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": "call",
                "content": "bad result flag", "is_error": value,
            }]}}
        rows = [
            user("before malformed flags"),
            dict(user("bad sidechain flag"), isSidechain="false"),
            bad_result("false"),
            bad_result(0),
            {"type": "assistant", "message": {"content": "bad usage list", "usage": []}},
            {"type": "assistant", "message": {"content": "bad usage boolean", "usage": False}},
            {"type": "assistant", "message": {"content": "bad cache list", "usage": {"cache_creation": []}}},
            dict(user("main branch"), isSidechain=False),
            dict(user("side branch"), isSidechain=True),
            {"type": "assistant", "message": {"content": "empty usage is valid", "usage": {}}},
            {"type": "assistant", "message": {"content": "null usage is valid", "usage": None}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "good",
                                                     "content": "successful result", "is_error": False}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "failed",
                                                     "content": "failed result", "is_error": True}]}},
            user("after malformed flags"),
        ]
        for row in rows:
            row["timestamp"] = "2026-11-19T10:00:00Z"
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
            run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                  "-o", str(out), "--no-sidechains"], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            page = out.read_text(encoding="utf-8")
            self.assertIn("6 unparsable", page)
            payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                                 .split("</script>", 1)[0])
            self.assertEqual([event["text"] for event in payload], [
                "before malformed flags", "main branch", "empty usage is valid",
                "null usage is valid", "successful result", "failed result", "after malformed flags",
            ])
            self.assertEqual([e["err"] for e in payload if e["kind"] == "tool_result"], [False, True])

    def test_cli_keeps_good_rows_when_numeric_usage_or_nesting_cannot_be_replayed(self):
        call = '{"type":"assistant","timestamp":"2026-11-19T10:00:00Z","message":{"content":[{"type":"tool_use","id":"call","name":"Probe","input":{"value":%s}}]}}'
        # Valid JSON number syntax can overflow Python's float representation.
        # Extremely deep JSON cannot be decoded by the standard parser.
        huge_usage = '{"type":"assistant","message":{"model":"claude-sonnet-4","content":"invalid count","usage":{"input_tokens":' + '9' * 400 + '}}}'
        rows = [json.dumps(user("before malformed data")),
                call % "1e999", call % "-1e999",
                call % ("[" * 1500 + "0" + "]" * 1500),
                huge_usage, call % "1.25e3",
                json.dumps(user("after malformed data"))]
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("\n".join(rows) + "\n", encoding="utf-8")
            for flags in ([], ["--audit-only"]):
                run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                      "-o", str(out), *flags], capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn("4 unparsable", run.stdout if flags else out.read_text())
            payload = json.loads(out.read_text().split('<script id="events" type="application/json">', 1)[1]
                                 .split("</script>", 1)[0])
            self.assertEqual(len(payload), 3)
            self.assertEqual(payload[0]["text"], "before malformed data")
            self.assertEqual(json.loads(payload[1]["args"]), {"value": 1250.0})
            self.assertEqual(payload[2]["text"], "after malformed data")


class ToolResultAttributionTests(unittest.TestCase):
    @staticmethod
    def fixture():
        def call(uuid, name, call_id, ts, side=False):
            return {
                "type": "assistant", "uuid": uuid, "timestamp": ts, "isSidechain": side,
                "message": {"content": [{"type": "tool_use", "name": name,
                                        "id": call_id, "input": {}}]},
            }

        def result(text, call_id, ts, parent=None, side=False):
            return {
                "type": "user", "parentUuid": parent, "timestamp": ts, "isSidechain": side,
                "message": {"content": [{"type": "tool_result", "tool_use_id": call_id,
                                        "is_error": True, "content": text}]},
            }

        return [
            # Out-of-file-order branch records, with a reused tool ID across two main branches.
            result("first main result", "reused", "2026-11-19T10:00:02Z", "read-call"),
            call("write-call", "Write", "reused", "2026-11-19T10:00:03Z"),
            call("read-call", "Read", "reused", "2026-11-19T10:00:01Z"),
            result("second main result", "reused", "2026-11-19T10:00:04Z", "write-call"),
            result("ambiguous main result", "reused", "2026-11-19T10:00:05Z"),
            call("sub-call", "Bash", "reused", "2026-11-19T10:00:06Z", True),
            result("side result", "reused", "2026-11-19T10:00:07Z", "sub-call", True),
            call("sub-only", "Grep", "cross", "2026-11-19T10:00:08Z", True),
            result("other branch result", "cross", "2026-11-19T10:00:09Z"),
            call("ordinary", "Glob", "unique", "2026-11-19T10:00:10Z"),
            result("unique result", "unique", "2026-11-19T10:00:11Z"),
            result("missing result", "missing", "2026-11-19T10:00:12Z"),
            call("main-cross-call", "List", "cross-with-main", "2026-11-19T10:00:13Z"),
            call("side-cross-call", "Search", "cross-with-main", "2026-11-19T10:00:14Z", True),
            # An explicitly cross-scope parent must not fall back to a unique main call,
            # even when the sidechain's actual call is filtered from the replay.
            result("conflicting parent", "cross-with-main", "2026-11-19T10:00:15Z",
                   "side-cross-call"),
            call("duplicated-uuid", "Edit", "dup", "2026-11-19T10:00:16Z"),
            call("duplicated-uuid", "Write", "dup", "2026-11-19T10:00:17Z"),
            result("duplicate parent", "dup", "2026-11-19T10:00:18Z", "duplicated-uuid"),
        ]

    def test_results_do_not_inherit_last_matching_id_across_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            log.write_text("\n".join(map(json.dumps, self.fixture())) + "\n")
            events, stats = parse_transcript(log)
        self.assertEqual([(e.text, e.tool) for e in events if e.kind == "tool_result"], [
            ("first main result", "Read"),
            ("second main result", "Write"),
            ("ambiguous main result", ""),
            ("side result", "Bash"),
            ("other branch result", ""),
            ("unique result", "Glob"),
            ("missing result", ""),
            ("conflicting parent", ""),
            ("duplicate parent", ""),
        ])
        self.assertEqual(stats["unlinked_tool_results"], 5)

    def test_cli_keeps_ambiguous_results_visible_with_an_explicit_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "test.jsonl"
            out = Path(tmp) / "replay.html"
            log.write_text("\n".join(map(json.dumps, self.fixture())) + "\n")
            for flags in ([], ["--no-sidechains"]):
                with self.subTest(flags=flags):
                    run = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                          "-o", str(out), *flags], capture_output=True, text=True)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    page = out.read_text()
                    payload = json.loads(page.split('<script id="events" type="application/json">', 1)[1]
                                         .split("</script>", 1)[0])
                    results = {e["text"]: e["tool"] for e in payload if e["kind"] == "tool_result"}
                    self.assertEqual(results["first main result"], "Read")
                    self.assertEqual(results["second main result"], "Write")
                    self.assertEqual(results["ambiguous main result"], "")
                    self.assertEqual(results["other branch result"], "")
                    self.assertEqual(results["unique result"], "Glob")
                    self.assertEqual(results["missing result"], "")
                    self.assertEqual(results["conflicting parent"], "")
                    self.assertEqual(results["duplicate parent"], "")
                    self.assertEqual("side result" in results, not flags)
                    self.assertIn("5 unlinked tool results", page)
                    self.assertTrue(all(e["err"] for e in payload if e["kind"] == "tool_result"))
                    audit = subprocess.run([sys.executable, "-m", "agent_replay.cli", str(log),
                                            "--audit-only", *flags], capture_output=True, text=True)
                    self.assertEqual(audit.returncode, 0, audit.stderr)
                    self.assertIn("5 unlinked tool results", audit.stdout)
