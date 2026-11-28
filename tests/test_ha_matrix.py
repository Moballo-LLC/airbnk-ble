"""Release discovery tests."""

from scripts.ha_test_matrix import latest_release_months


def test_matrix_selects_available_stable_patches_across_year_boundary():
    available = [{"yanked": False}]
    releases = dict.fromkeys(
        ["2025.10.9", "2025.11.2", "2025.12.9", "2025.12.10", "2026.1.0"], available
    )
    releases.update({"2026.1.1": [{"yanked": True}], "2026.2.0b1": available})
    # The latest December patch has no matching test plugin yet.
    releases["2025.12.11"] = available
    releases["2026.2.0"] = available
    plugins = {"2026.1.0", "2025.12.10", "2025.11.2"}
    assert latest_release_months(releases, plugins) == [
        "2026.1.0",
        "2025.12.10",
        "2025.11.2",
    ]
