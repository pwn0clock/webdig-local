"""Regression checks for navigating a saved long document through Webdig."""
import json
import re

import pytest

from webdig import mcp_server, ops, store
from webdig.document import Block, Doc


@pytest.fixture
def manual(home):
    doc = Doc(url="https://example.org/orchard", title="Orchard handbook", kind="pdf")
    for i in range(240):
        section = "Harvest" if 200 <= i < 236 else "Planting"
        doc.blocks.append(Block(i, "para", f"Handbook paragraph {i}.", section=section, page=i // 20 + 1))
    store.save_doc(doc)
    return doc


def read_call(args):
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "read", "arguments": args}}
    return mcp_server.handle(message)["result"]


def test_mcp_read_rejects_unrecognized_navigation(manual):
    result = read_call({"doc": manual.id, "find": "harvest", "window": "30"})
    assert result["isError"]
    text = result["content"][0]["text"]
    assert "find" in text and "window" in text and "start" in text
    assert "Handbook paragraph 0." not in text
    assert mcp_server.TOOLS["read"]["inputSchema"]["additionalProperties"] is False


@pytest.mark.parametrize("filters,first,last", [({}, 0, 239), ({"page": 12}, 220, 239),
                                                ({"section": "Harvest"}, 200, 235)])
def test_continue_from_read_output_to_end(manual, filters, first, last):
    args = {"doc": manual.id, **filters}
    seen = []
    while args:
        result = read_call(args)
        assert not result["isError"]
        text = result["content"][0]["text"]
        group = [int(i) for i in re.findall(r"\[block (\d+);", text)]
        assert group and group[0] == first + len(seen)
        seen.extend(group)
        follow = next((line for line in text.splitlines() if line.startswith("Next read: ")), None)
        args = json.loads(follow.removeprefix("Next read: ")) if follow else None
    assert seen == list(range(first, last + 1))


def test_long_block_continuation_retains_every_character(home):
    text = "Harvest notes. " * 4200 + "End of appendix."
    doc = Doc(url="https://example.org/appendix", blocks=[Block(0, "para", text), Block(1, "para", "Afterword.")])
    store.save_doc(doc)
    seen = {0: "", 1: ""}
    args = {"doc": doc.id}
    while args:
        batch = ops.read(args["doc"], start=args.get("start", 0), start_char=args.get("start_char", 0))
        for b in batch["blocks"]:
            seen[b["block"]] += b["text"]
        args = batch["next_read"]
    assert seen == {0: text, 1: "Afterword."}
