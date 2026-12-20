"""What the overview's Test all button shows on itself after a run: PASS or
FAIL when something was tested, a neutral "Nothing tested" when every
connection was skipped as not set up. The page script runs in node."""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

import webui

_NODE = shutil.which("node")
needs_node = pytest.mark.skipif(_NODE is None, reason="node is not installed")

_HARNESS = """
const results = JSON.parse(process.argv[2]);
const listeners = {};
const overlays = [];
function el(id) {
  return { id, hidden: false, textContent: '', className: '', dataset: {},
    disabled: false, classList: { add() {}, remove() {}, toggle() {} },
    appendChild(c) { overlays.push(c); }, querySelector: () => null,
    remove() {}, addEventListener: (ev, fn) => { listeners[id] = fn; } };
}
const els = { 'test-all': el('test-all'), 'test-all-results': el('test-all-results'),
  'test-all-form': el('test-all-form'), 'failure-banners': el('failure-banners') };
globalThis.window = { addEventListener() {} };
globalThis.FormData = function () {};
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.document = {
  body: { dataset: { root: '' } },
  documentElement: { setAttribute() {}, getAttribute: () => 'dark' },
  getElementById: (id) => els[id] || null,
  createElement: () => el('new'),
  createTextNode: () => ({}),
  querySelector: () => null,
  querySelectorAll: () => [],
};
globalThis.fetch = async () => ({ ok: true, json: async () => ({
  results, banners_html: '' }) });
eval(require('fs').readFileSync(process.argv[3], 'utf8'));
(async () => {
  await new Promise((r) => setTimeout(r, 0));
  await listeners['test-all']();
  const last = overlays[overlays.length - 1];
  console.log(JSON.stringify([last.textContent, last.className]));
  process.exit(0);
})();
"""


def _shown(tmp_path, oks: list) -> tuple[str, str]:
    src = tmp_path / "s.js"
    src.write_text(webui.SCRIPT.replace("<script>", "").replace("</script>", ""),
                   encoding="utf-8")
    harness = tmp_path / "h.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    results = [{"key": f"k{i}", "title": f"T{i}", "ok": ok, "detail": "d"}
               for i, ok in enumerate(oks)]
    out = subprocess.run([_NODE, str(harness), json.dumps(results), str(src)],
                         capture_output=True, text=True, check=True).stdout
    text, cls = json.loads(out)
    return text, cls


@needs_node
def test_test_all_with_every_connection_skipped_says_nothing_was_tested(tmp_path):
    text, cls = _shown(tmp_path, [None, None])
    assert text == "Nothing tested"
    assert "pass" not in cls and "fail" not in cls


@needs_node
def test_test_all_with_no_results_says_nothing_was_tested(tmp_path):
    assert _shown(tmp_path, [])[0] == "Nothing tested"


@needs_node
def test_test_all_with_one_pass_and_the_rest_skipped_is_a_pass(tmp_path):
    text, cls = _shown(tmp_path, [True, None])
    assert text.startswith("PASS") and "pass" in cls


@needs_node
def test_test_all_with_a_failure_among_skips_is_a_fail(tmp_path):
    text, cls = _shown(tmp_path, [False, None])
    assert text.startswith("FAIL") and "fail" in cls
