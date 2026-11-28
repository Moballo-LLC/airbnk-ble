"""Select Core releases for the integration's CI compatibility tests."""

import json
import re
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

# These older Core releases predate the official version-matched plugin.
LEGACY_HARNESSES = {
    "2026.2.3": "0.13.316",
    "2026.4.0": "0.13.321",
    "2026.9.4": "0.13.367",
    "2026.10.4": "0.13.375",
}


def latest_release_months(releases: dict, harnesses: set[str]) -> list[str]:
    """Select the newest patch from each of the three latest testable months."""
    months: dict[tuple[int, int], list[int]] = {}
    for version, files in releases.items():
        if not re.fullmatch(r"\d{4}\.(?:[1-9]|1[0-2])\.\d+", version):
            continue
        if not any(not file["yanked"] for file in files):
            continue
        year, month, patch = map(int, version.split("."))
        months.setdefault((year, month), []).append(patch)
    if len(months) < 3:
        raise ValueError("Expected at least three stable Core release months")
    selected = []
    for year, month in sorted(months, reverse=True):
        for patch in sorted(months[year, month], reverse=True):
            core = f"{year}.{month}.{patch}"
            if core in harnesses:
                selected.append(core)
                break
            print(f"Core {core} awaits a matching test plugin", file=sys.stderr)
        if len(selected) == 3:
            return selected
    raise ValueError("Expected three stable Core months with matching plugins")


def metadata(package: str) -> dict:
    for attempt in range(3):
        try:
            with urlopen(
                f"https://pypi.org/pypi/{package}/json", timeout=20
            ) as response:
                return json.load(response)
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(1 + attempt)


def test_matrix() -> dict:
    official = {
        core
        for core, files in metadata("pytest-homeassistant")["releases"].items()
        if any(not file["yanked"] for file in files)
    }
    recent = latest_release_months(
        metadata("homeassistant")["releases"], official.union(LEGACY_HARNESSES)
    )
    minimum = json.loads((Path(__file__).parents[1] / "hacs.json").read_text())[
        "homeassistant"
    ]
    # Keep the final Python 3.13 Core exercised by our original CI job.
    targets = dict.fromkeys([*recent, minimum, "2026.2.3"])
    rows = []
    for core in targets:
        requires_python = metadata(f"homeassistant/{core}")["info"]["requires_python"]
        match = re.search(r">=\s*(3\.\d+)", requires_python)
        if not match:
            raise ValueError(f"Unknown Python requirement for Core {core}")
        if core in official:
            plugin = f"pytest-homeassistant[bluetooth]=={core}"
        else:
            plugin = f"pytest-homeassistant-custom-component=={LEGACY_HARNESSES[core]}"
        rows.append({"core": core, "python": match[1], "plugin": plugin})
    return {"include": rows}


if __name__ == "__main__":
    print(json.dumps(test_matrix(), separators=(",", ":")))
