"""Exercise generated replay JavaScript with synthetic events and minimal DOM controls."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from agent_replay import cli


@unittest.skipUnless(shutil.which("node"), "Node is needed to execute replay JavaScript")
class SearchTests(unittest.TestCase):
    def test_search_finds_diff_and_preserves_escaped_text_and_markers(self):
        records = [
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Write", "id": "write",
                 "input": {"file_path": "demo.txt", "content": "unique needle <tag>"}},
                {"type": "text", "text": "mark amp & <tag> [redacted:example]"},
            ]}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.jsonl"
            output = Path(tmp) / "replay.html"
            source.write_text("\n".join(map(json.dumps, records)) + "\n")
            self.assertEqual(cli.main([str(source), "-o", str(output)]), 0)
            result = subprocess.run([
                "node", "-e", r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const page = fs.readFileSync(process.argv[1], 'utf8');
const events = page.match(/<script id="events" type="application\/json">([\s\S]*?)<\/script>/)[1];
const script = page.match(/<script>([\s\S]*?)<\/script>/)[1];
const nodes = {};
const document = {
  getElementById(id) {
    return nodes[id] ||= {value: '', checked: false, listeners: {},
      addEventListener(name, fn) {this.listeners[name] = fn;}};
  },
};
document.getElementById('events').textContent = events;
vm.runInNewContext(script, {document});
const search = (query) => {
  nodes.q.value = query;
  nodes.q.listeners.input();
  return nodes.list.innerHTML;
};
let shown = search('needle');
assert.match(shown, /unique <mark>needle<\/mark> &lt;tag&gt;/);
assert.equal(nodes.pos.textContent, '1 / 1 of 2');
shown = search('mark amp');
assert.match(shown, /<mark>mark<\/mark> <mark>amp<\/mark> &amp; &lt;tag&gt;/);
assert.match(shown, /<span class="redacted"[^>]*>\[example\]<\/span>/);
shown = search('<tag>');
assert.match(shown, /<mark>&lt;tag&gt;<\/mark>/);
assert.equal(nodes.pos.textContent, '1 / 2 of 2');
""", str(output)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
