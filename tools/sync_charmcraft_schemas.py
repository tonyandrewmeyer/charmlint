"""Vendor Charmcraft's JSON schemas into charmlint, or check the vendored copies.

charmlint validates ``charmcraft.yaml`` against three schemas, kept as package
data in ``src/charmlint/_schemas``:

* ``charmcraft.json``: Charmcraft's own ``schema/charmcraft.json`` at the
  release tag. Charmcraft generates it from its ``PlatformCharm`` and
  ``BasesCharm`` models, and its CI fails if the two differ.
* ``juju-config.json``: ``JujuConfig.model_json_schema()``, the schema of the
  ``config`` section.
* ``juju-actions.json``: ``JujuActions.model_json_schema()``, the schema of
  ``{"actions": <the actions section>}``. The model checks action names with a
  validator that isn't in its JSON schema, so the name rule (its regular
  expression, and not a Python keyword) is added as ``propertyNames``.

``charmcraft-constants.json`` holds the lists of bases that Charmcraft's
models check in validators rather than in the schema, from
``charmcraft.const``. ``source.json`` records the Charmcraft release they all
came from.

The models are read by installing that release of Charmcraft with
``uv run --with charmcraft==X --python 3.12``: Charmcraft doesn't build on
every Python charmlint supports, and charmlint must never import it itself.

Usage::

    python3 tools/sync_charmcraft_schemas.py           # Latest release, write.
    python3 tools/sync_charmcraft_schemas.py --version 4.5.0
    python3 tools/sync_charmcraft_schemas.py --check   # Fail if out of date.
    python3 tools/sync_charmcraft_schemas.py --print-latest

"The latest release" is the newest one that is at least a week old, as uv
won't install anything newer here (``exclude-newer`` in ``pyproject.toml``).

The script itself is stdlib-only.
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import json
import pathlib
import re
import subprocess  # ruff: ignore[S404]
import sys
import urllib.request

SCHEMA_DIR = pathlib.Path(__file__).resolve().parent.parent / "src" / "charmlint" / "_schemas"
PYPI_URL = "https://pypi.org/pypi/charmcraft/json"
# The same as `exclude-newer` in pyproject.toml, which uv applies here too.
MINIMUM_AGE = datetime.timedelta(days=7)
TAG_SCHEMA_URL = (
    "https://raw.githubusercontent.com/canonical/charmcraft/{version}/schema/charmcraft.json"
)

# Run inside the environment uv builds with Charmcraft installed. It prints a
# JSON object holding the three generated schemas.
GENERATOR = r"""
import json
import keyword
from typing import Annotated, Any

import pydantic
from charmcraft import const
from charmcraft.models import actions, config, project


def discriminator(data: Any) -> str:
    if hasattr(data, "platforms") or "platforms" in data:
        return "platformcharm"
    return "basescharm"


# The same union as Charmcraft's tools/schema.py.
Charm = Annotated[
    Annotated[project.PlatformCharm, pydantic.Tag("platformcharm")]
    | Annotated[project.BasesCharm, pydantic.Tag("basescharm")],
    pydantic.Discriminator(discriminator),
]

actions_schema = actions.JujuActions.model_json_schema()
name_regex = actions.JujuActions.__private_attributes__["_action_name_regex"].default
mapping = actions_schema["properties"]["actions"]["anyOf"][0]
assert mapping["type"] == "object", mapping
mapping["propertyNames"] = {
    "pattern": name_regex.pattern,
    "not": {"enum": sorted(keyword.kwlist)},
}

print(json.dumps({
    "project": pydantic.TypeAdapter(Charm).json_schema(),
    "config": config.JujuConfig.model_json_schema(),
    "actions": actions_schema,
    "constants": {
        "legacy-bases": sorted(const.LEGACY_BASES),
        "charm-plugin-bases": sorted(const.CHARM_PLUGIN_BASES),
        "reactive-plugin-bases": sorted(const.REACTIVE_PLUGIN_BASES),
        "devel-bases": sorted(const.DEVEL_BASE_STRINGS),
    },
}))
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--version", help="Charmcraft release (default: the latest on PyPI)")
    parser.add_argument(
        "--check", action="store_true", help="fail if the vendored schemas differ, write nothing"
    )
    parser.add_argument(
        "--print-latest", action="store_true", help="print the latest release's version, and stop"
    )
    args = parser.parse_args()
    if args.print_latest:
        print(latest_release())
        return 0

    version = args.version or latest_release()
    files = generate(version)
    if args.check:
        return check(files, version)
    SCHEMA_DIR.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (SCHEMA_DIR / name).write_text(text)
    print(f"Wrote the Charmcraft {version} schemas to {SCHEMA_DIR}")
    return 0


def latest_release() -> str:
    """The newest Charmcraft release on PyPI that is old enough to install.

    Pre-releases and yanked releases don't count, and nor does a release
    newer than ``exclude-newer`` in ``pyproject.toml`` (a week), which uv
    would refuse to install here.
    """
    with urllib.request.urlopen(PYPI_URL, timeout=60) as response:  # ruff: ignore[S310]
        data = json.load(response)
    cutoff = datetime.datetime.now(datetime.UTC) - MINIMUM_AGE
    candidates = []
    for version, files in data["releases"].items():
        if not files or any(file["yanked"] for file in files):
            continue
        if not re.fullmatch(r"[0-9]+(\.[0-9]+)*", version):
            continue
        uploaded = min(
            datetime.datetime.fromisoformat(file["upload_time_iso_8601"]) for file in files
        )
        if uploaded <= cutoff:
            candidates.append(tuple(int(part) for part in version.split(".")))
    if not candidates:
        raise SystemExit("no Charmcraft release on PyPI is old enough to install")
    return ".".join(str(part) for part in max(candidates))


def generate(version: str) -> dict[str, str]:
    """Return the vendored files for *version*, by file name."""
    with urllib.request.urlopen(  # ruff: ignore[S310]
        TAG_SCHEMA_URL.format(version=version), timeout=60
    ) as response:
        tagged = response.read().decode()
    result = subprocess.run(  # ruff: ignore[S603]
        [  # ruff: ignore[S607]
            "uv",
            "run",
            "--quiet",
            "--no-project",
            "--python",
            "3.12",
            "--with",
            f"charmcraft=={version}",
            "python",
            "-I",
            "-c",
            GENERATOR,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    generated = json.loads(result.stdout)
    # The tagged file is what Charmcraft publishes, so that is what is
    # vendored. Charmcraft's CI keeps it equal to what the models generate;
    # say so loudly if a release ever ships without that holding.
    if json.loads(tagged) != generated["project"]:
        print(
            f"warning: schema/charmcraft.json at {version} differs from what its models "
            "generate; vendoring the tagged file",
            file=sys.stderr,
        )
    return {
        "charmcraft.json": tagged if tagged.endswith("\n") else tagged + "\n",
        "juju-config.json": _dump(generated["config"]),
        "juju-actions.json": _dump(generated["actions"]),
        "charmcraft-constants.json": _dump(generated["constants"]),
        "source.json": _dump({
            "charmcraft": version,
            "charmcraft.json": TAG_SCHEMA_URL.format(version=version),
            "juju-config.json": "charmcraft.models.config.JujuConfig.model_json_schema()",
            "juju-actions.json": (
                "charmcraft.models.actions.JujuActions.model_json_schema(), with the action "
                "name validator added as propertyNames"
            ),
            "charmcraft-constants.json": (
                "charmcraft.const: the bases that a validator in charmcraft.models.project "
                "checks against"
            ),
        }),
    }


def check(files: dict[str, str], version: str) -> int:
    """Compare *files* with the vendored copies, and report every difference."""
    stale = []
    for name, text in files.items():
        path = SCHEMA_DIR / name
        current = path.read_text() if path.exists() else ""
        if current == text:
            continue
        stale.append(name)
        diff = difflib.unified_diff(
            current.splitlines(keepends=True),
            text.splitlines(keepends=True),
            fromfile=f"vendored/{name}",
            tofile=f"charmcraft-{version}/{name}",
        )
        sys.stdout.writelines(diff)
    if stale:
        print(
            f"The vendored schemas differ from Charmcraft {version}: {', '.join(stale)}. "
            "Run `make charmcraft-schemas` to update them.",
            file=sys.stderr,
        )
        return 1
    print(f"The vendored schemas match Charmcraft {version}.")
    return 0


def _dump(data: object) -> str:
    return json.dumps(data, indent=2) + "\n"


if __name__ == "__main__":
    sys.exit(main())
