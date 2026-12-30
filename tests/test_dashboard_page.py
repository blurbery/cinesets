# CineSets by blurbery (https://github.com/blurbery/cinesets)
# Copyright (C) 2026 blurbery
# SPDX-License-Identifier: AGPL-3.0-or-later
# Additional terms under AGPL-3.0 section 7 apply: see NOTICE.
"""The dashboard page's own logic (tests/dashboard_page.js), run with Node where there is one."""
import os
import shutil
import subprocess

import pytest

from test_web_ux import static

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_page.js")


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_the_pages_state_and_forms():
    done = subprocess.run(["node", SCRIPT], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_whole_section_is_a_plain_checkbox_that_says_what_it_does():
    script, page = static("app.js"), static("index.html")
    section = script[script.index("function renderCollections()"):script.index("const ownDot")]
    whole = section[section.index('const sw = el("input"'):section.index("sw.addEventListener")]
    assert "role:" not in whole and 'class: "check"' in whole          # a switch has no "partly on" to announce
    assert "including ${out} hidden" in script and page.count("Saved immediately") >= 2
