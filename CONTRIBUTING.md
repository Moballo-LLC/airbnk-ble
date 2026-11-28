# Contributing

## Development Setup

```bash
python3.14 -m venv .venv
source .venv/bin/activate
pip install -r requirements_test.txt
python scripts/ha_transport_requirements.py > .venv/transport.txt
pip install -r .venv/transport.txt
python -m pip check
# Optional for local split-library work:
# pip install -e ../pyairbnk
ruff check .
mypy custom_components/airbnk_ble
pytest
```

For the declared minimum, install `-r requirements_test_legacy.txt homeassistant==2026.4.0` in a fresh Python 3.14 environment. CI tests the most recent stable patch with a matching test plugin in each of the last three Core months with available test plugins, the HACS minimum, and Core 2026.2.3 on Python 3.13. Run `python scripts/ha_test_matrix.py` to see the exact versions and test plugins.

## Standards Notes

- Keep `custom_components/airbnk_ble/manifest.json` aligned with current Home Assistant custom-integration guidance.
- Do not add runtime requirements to the manifest when Home Assistant Core already ships them.
- Keep the repo HACS-valid first, while documenting any remaining Home Assistant Core blockers in `custom_components/airbnk_ble/quality_scale.yaml`.
