"""Print the Bluetooth and USB requirements shipped by the installed Core."""

import json
from importlib.resources import files


def main() -> None:
    components = files("homeassistant.components")
    for domain in ("bluetooth", "usb"):
        manifest = components.joinpath(domain, "manifest.json")
        for requirement in json.loads(manifest.read_text())["requirements"]:
            print(requirement)


if __name__ == "__main__":
    main()
