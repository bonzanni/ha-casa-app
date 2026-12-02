"""#1437: neither the configurator nor the assistant proposes assigning a plugin to a
resident as the way to make something else work. In live use the configurator proposed
assigning a plugin, protected tools and all, to the resident to make a trigger run. These
pin the text the models read. A pin on TEXT, claiming nothing about runtime.
"""
from __future__ import annotations

import re
from pathlib import Path

DOCTRINE = (Path(__file__).resolve().parents[1]
            / "casa/rootfs/opt/casa/defaults/configurator/doctrine")


def _flat(path: Path) -> str:
    return re.sub(r"\s+", " ", path.read_text(encoding="utf-8"))


def test_safety_never_widens_a_resident_as_the_way_to_make_something_else_work():
    text = _flat(DOCTRINE / "safety.md")
    assert "## Widening a resident's tools" in text
    assert ("Propose it only when the operator asked for that resident to have that plugin, "
            "never as the way to make something else work") in text


def test_the_assistant_never_offers_itself_a_plugin_the_person_did_not_ask_for():
    text = _flat(Path(__file__).resolve().parents[1]
                 / "casa/rootfs/opt/casa/defaults/roles/resident/assistant/doctrine.md")
    assert ("Never offer or propose to have a plugin assigned to you unless the person "
            "asked for that plugin's tools") in text
