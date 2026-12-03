"""Record the real tool responses the offline tests replay.

    python -m voice.tools.record

Adds missing responses to fixtures/scenario-lookups.json, leaving the original fixtures/recorded.json intact.
It fetches geocodes and forecasts from Open-Meteo and asks `mcp-server-time` for the current time in each missing
time zone.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

from voice.tools import open_meteo
from voice.tools.mcp import StdioClient
from voice.tools.registry import mcp_command

FIXTURE = Path(__file__).parent / "fixtures" / "recorded.json"
GATE_FIXTURE = FIXTURE.with_name("scenario-lookups.json")
PLACES = ["Denver", "Tokyo", "Atlantis Nowhere", "Seattle", "Chicago", "Portland", "Atlanta", "Boston", "Austin",
          "Phoenix", "Miami", "Nashville"]


def mcp_key(name, arguments):
    return name + " " + json.dumps(arguments, sort_keys=True)


def read_fixture(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    original = read_fixture(FIXTURE)
    gate = (read_fixture(GATE_FIXTURE) if GATE_FIXTURE.is_file() else
            {"recorded_at": datetime.now(UTC).isoformat(timespec="seconds"), "http": {}, "mcp": {}})
    http, mcp_results = gate["http"].copy(), gate["mcp"].copy()
    missing_times = {}
    for name in PLACES:
        url = open_meteo.geocode_url(name)
        if url not in original["http"] and url not in http:
            http[url] = open_meteo.fetch_json(url, 10)
        place = open_meteo.parse_place(original["http"].get(url, http.get(url)))
        if place is None:
            continue
        forecast = open_meteo.forecast_url(place)
        if forecast not in original["http"] and forecast not in http:
            http[forecast] = open_meteo.fetch_json(forecast, 10)
        arguments = {"timezone": place.timezone}
        key = mcp_key("get_current_time", arguments)
        if key not in original["mcp"] and key not in mcp_results:
            missing_times[key] = arguments
    if missing_times:
        with StdioClient(mcp_command()) as mcp:
            for key, arguments in missing_times.items():
                mcp_results[key] = mcp.call_tool("get_current_time", arguments, 10)
    if http != gate["http"] or mcp_results != gate["mcp"]:
        gate.update(http=http, mcp=mcp_results)
        GATE_FIXTURE.write_text(json.dumps(gate, indent=2) + "\n", encoding="utf-8")
    print(f"{len(http)} HTTP and {len(mcp_results)} MCP responses in {GATE_FIXTURE.name}")


if __name__ == "__main__":
    main()
