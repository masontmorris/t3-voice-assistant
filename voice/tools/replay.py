"""Replay the recorded tool responses in fixtures/. An unrecorded request raises."""

from functools import cache

from voice.tools import registry
from voice.tools.record import FIXTURE, GATE_FIXTURE, mcp_key, read_fixture


@cache
def recorded():
    original, gate = read_fixture(FIXTURE), read_fixture(GATE_FIXTURE)
    return {kind: gate[kind] | original[kind] for kind in ("http", "mcp")}


class ReplayFetch:
    def __init__(self):
        self.urls = []
        self.responses = recorded()["http"]

    def __call__(self, url, timeout_s):
        self.urls.append(url)
        if url not in self.responses:
            raise AssertionError(f"unrecorded request {url}")
        return self.responses[url]


class ReplayMcp:
    def __init__(self):
        self.calls = []
        self.responses = recorded()["mcp"]

    def call_tool(self, name, arguments, timeout_s):
        self.calls.append((name, arguments))
        key = mcp_key(name, arguments)
        if key not in self.responses:
            raise AssertionError(f"unrecorded MCP request {key}")
        return self.responses[key]


def replay_registry(default_place="Denver", timeout_s=5.0, chat=None):
    fetch, mcp = ReplayFetch(), ReplayMcp()
    return registry.build(fetch, mcp, default_place, timeout_s, chat), fetch, mcp
