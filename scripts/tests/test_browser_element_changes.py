"""Server browser snapshot differences and their rendering in tool output."""

import json
import shutil
import subprocess

import pytest

from tcode_agent.tools.builtin.browser import BrowserTool, _browser_worker_node_script


@pytest.mark.skipif(not shutil.which("node"), reason="browser worker requires Node.js")
def test_browser_element_changes():
    script, _, _ = _browser_worker_node_script().partition("async function main()")
    result = subprocess.check_output(
        ["node", "-"],
        input=script + """
const button = (name, extra = {}) => ({
  name, tag: "button", role: "button", enabled: true, editable: false, ...extra,
});
const before = [
  button("Save", { ref: "@e1", selector: "button:nth-of-type(1)" }),
  button("Dismiss"),
  button("Continue"),
  button("Continue"),
];
const after = [
  button("Save", { ref: "@e2", selector: "button:nth-of-type(2)", enabled: false }),
  button("Continue", { ref: "@e3" }),
  button("Continue", { ref: "@e4" }),
  ...Array.from({ length: 6 }, (_, index) => button("Confirm " + index)),
];
console.log(JSON.stringify(diffElements(before, after)));
""",
        text=True,
        timeout=10,
    )
    changes = json.loads(result)
    assert changes["changed"]["items"] == [
        {"role": "button", "label": "Save", "changes": {"enabled": [True, False]}},
    ]
    assert [item["label"] for item in changes["removed"]["items"]] == ["Dismiss"]
    assert changes["added"]["count"] == 6
    assert len(changes["added"]["items"]) == 5

    output = BrowserTool()._format_output({"element_changes": changes, "page_revision": 2})
    assert "interactive_element_changes (since previous observation):" in output
    assert '"enabled": [true, false]' in output
    assert "added (6)" in output
    assert "page_revision: 2" in output
