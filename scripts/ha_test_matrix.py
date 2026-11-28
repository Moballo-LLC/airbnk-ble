"""Select Core releases for the integration's CI compatibility tests."""

import json
import re
from pathlib import Path
from urllib.request import urlopen


def latest_release_months(releases: dict) -> list[str]:
    """Select the newest available stable patch in each of the last three months."""
    months: dict[tuple[int, int], int] = {}
    for version, files in releases.items():
        if not re.fullmatch(r"\d{4}\.(?:[1-9]|1[0-2])\.\d+", version):
            continue
        if not any(not file["yanked"] for file in files):
            continue
        year, month, patch = map(int, version.split("."))
        key = year, month
        months[key] = max(months.get(key, 0), patch)
    if len(months) < 3:
        raise ValueError("Expected at least three stable Core release months")
    return [
        f"{year}.{month}.{months[year, month]}"
        for year, month in sorted(months, reverse=True)[:3]
    ]


def metadata(package: str) -> dict:
    with urlopen(f"https://pypi.org/pypi/{package}/json", timeout=20) as response:
        return json.load(response)


def test_matrix() -> dict:
    recent = latest_release_months(metadata("homeassistant")["releases"])
    minimum = json.loads((Path(__file__).parents[1] / "hacs.json").read_text())[
        "homeassistant"
    ]
    # Keep the final Python 3.13 Core exercised by our original CI job.
    targets = dict.fromkeys([*recent, minimum, "2026.2.3"])
    official = metadata("pytest-homeassistant")["releases"]
    rows = []
    for core in targets:
        requires_python = metadata(f"homeassistant/{core}")["info"]["requires_python"]
        match = re.search(r">=\s*(3\.\d+)", requires_python)
        if not match:
            raise ValueError(f"Unknown Python requirement for Core {core}")
        plugin = "pytest-homeassistant-custom-component"
        if any(not file["yanked"] for file in official.get(core, [])):
            plugin = f"pytest-homeassistant[bluetooth]=={core}"
        rows.append({"core": core, "python": match[1], "plugin": plugin})
    return {"include": rows}


if __name__ == "__main__":
    print(json.dumps(test_matrix(), separators=(",", ":")))
