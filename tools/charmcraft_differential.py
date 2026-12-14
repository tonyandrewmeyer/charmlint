"""Compare charmlint's charmcraft.yaml validation with Charmcraft's real models.

For every charm in the corpus, this assembles the project the way Charmcraft
does (``charmcraft.preprocess``), validates it with Charmcraft's own pydantic
models, and validates it with charmlint's built-in validator and vendored
schema (the check behind CHARMCRAFT-004 and CHARMCRAFT-015). It fails if the
two disagree about whether any charm is valid.

The models are the same ``PlatformCharm``/``BasesCharm`` union that
Charmcraft's ``tools/schema.py`` generates the JSON schema from, chosen by
whether ``platforms`` is there.

Only ``type: charm`` projects without ``extensions`` are compared, as those
are the only ones charmlint checks. A charm whose files charmlint can't load
is left out too: charmlint reports that as ``FATAL`` instead.

Run it with Charmcraft and the charmlint checkout installed, on a Python that
Charmcraft builds on::

    uv run --no-project --python 3.12 --with charmcraft==4.5.0 --with-editable . \\
        python -I tools/charmcraft_differential.py --corpus ~/.cache/hyrum/charms

``--known`` names a JSON file of disagreements that are already understood
(a mapping of charm name to the reason), which are reported but don't fail
the run. A known charm that no longer disagrees is reported too, so the list
can be pruned, but doesn't fail the run either. Every disagreement is written
to ``--out`` as JSON lines.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import pathlib
import sys
from typing import Annotated, Any

import pydantic
import yaml
from charmcraft import parts as charmcraft_parts
from charmcraft import preprocess
from charmcraft.models import project as charmcraft_project
from craft_application import errors as craft_errors
from craft_application import util as craft_util

from charmlint import _yaml as charmlint_yaml
from charmlint._rules import charmcraft_compat

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import corpus_run  # ruff: ignore[E402]


def _discriminator(data: Any) -> str:
    if hasattr(data, "platforms") or "platforms" in data:
        return "platformcharm"
    return "basescharm"


# The same union as Charmcraft's tools/schema.py.
Charm = Annotated[
    Annotated[charmcraft_project.PlatformCharm, pydantic.Tag("platformcharm")]
    | Annotated[charmcraft_project.BasesCharm, pydantic.Tag("basescharm")],
    pydantic.Discriminator(_discriminator),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--corpus", type=pathlib.Path, default=corpus_run.DEFAULT_CORPUS)
    parser.add_argument("--out", type=pathlib.Path, default=pathlib.Path("differential.jsonl"))
    parser.add_argument("--known", type=pathlib.Path, help="JSON file of understood disagreements")
    parser.add_argument("--min-charms", type=int, default=500)
    args = parser.parse_args()

    charms = list(corpus_run.charm_dirs(args.corpus)) if args.corpus.is_dir() else []
    if len(charms) < args.min_charms:
        raise SystemExit(
            f"{args.corpus}: {len(charms)} charms, expected at least {args.min_charms}"
        )
    known = json.loads(args.known.read_text()) if args.known else {}

    # Charmcraft registers its plugins when it starts; the parts validator
    # refuses a plugin it hasn't heard of.
    charmcraft_parts.setup_parts()
    adapter = pydantic.TypeAdapter(Charm)

    counts = {"compared": 0, "valid": 0, "invalid": 0, "skipped": 0, "unreadable": 0}
    disagreements = []
    for charm_dir, name in charms:
        theirs = _charmcraft_errors(charm_dir, adapter)
        ours = _charmlint_errors(charm_dir)
        if isinstance(ours, str):
            counts["unreadable"] += 1
            continue
        if theirs is None or ours is None:
            counts["skipped"] += 1
            continue
        counts["compared"] += 1
        if bool(theirs) == bool(ours):
            counts["invalid" if theirs else "valid"] += 1
            continue
        disagreements.append({
            "charm": str(charm_dir.relative_to(args.corpus)),
            "name": name,
            "charmcraft": theirs,
            "charmlint": ours,
            "known": known.get(name),
        })

    with args.out.open("w") as f:
        for record in disagreements:
            f.write(json.dumps(record, sort_keys=True) + "\n")
    new = [d for d in disagreements if d["known"] is None]
    stale = sorted(set(known) - {d["name"] for d in disagreements})
    summary = {
        **counts,
        "disagreements": len(disagreements),
        "new": len(new),
        "charmcraft-only-invalid": sum(bool(d["charmcraft"]) for d in disagreements),
        "charmlint-only-invalid": sum(bool(d["charmlint"]) for d in disagreements),
        "known-no-longer-disagreeing": stale,
    }
    print(json.dumps(summary, indent=2))
    for record in new:
        side = "Charmcraft" if record["charmcraft"] else "charmlint"
        errors = record["charmcraft"] or record["charmlint"] or [""]
        print(f"{record['charm']}: only {side} calls it invalid: {errors[0]}", file=sys.stderr)
    for name in stale:
        print(f"{name}: listed in --known, but no longer disagrees", file=sys.stderr)
    return 1 if new else 0


def _charmcraft_errors(charm_dir: pathlib.Path, adapter: pydantic.TypeAdapter) -> list[str] | None:
    """Charmcraft's errors for the charm, or ``None`` if it isn't compared."""
    try:
        with (charm_dir / "charmcraft.yaml").open() as f:
            data = craft_util.safe_yaml_load(f)
    except yaml.YAMLError as exc:
        # Charmcraft's loader also refuses duplicate keys, which charmlint's
        # doesn't, so this is a verdict rather than a reason to skip.
        return [f"charmcraft.yaml: {exc}".replace("\n", " ")]
    except (OSError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("type") != "charm" or "extensions" in data:
        return None
    try:
        # Part sources such as "." are read relative to the working
        # directory, which for Charmcraft is the project.
        with contextlib.chdir(charm_dir):
            _validate(data, charm_dir, adapter)
    except pydantic.ValidationError as exc:
        return [
            f"{'.'.join(str(p) for p in error['loc'])}: {error['msg']}" for error in exc.errors()
        ]
    except (craft_errors.CraftError, yaml.YAMLError, ValueError, TypeError) as exc:
        return [str(exc).replace("\n", " ")]
    return []


def _validate(
    data: dict[str, Any], charm_dir: pathlib.Path, adapter: pydantic.TypeAdapter
) -> None:
    """Preprocess and validate *data* as Charmcraft's ``from_yaml_file`` does."""
    preprocess.add_default_parts(data)
    preprocess.add_metadata(charm_dir, data)
    preprocess.add_config(charm_dir, data)
    preprocess.add_actions(charm_dir, data)
    adapter.validate_python(data)


def _charmlint_errors(charm_dir: pathlib.Path) -> list[str] | str | None:
    """charmlint's errors for the charm, ``None`` if it's skipped, or why it can't be read."""
    try:
        charmcraft = charmlint_yaml.load(charm_dir / "charmcraft.yaml")
        metadata = charmlint_yaml.load(charm_dir / "metadata.yaml")
        project = charmlint_yaml.charmcraft_project(charm_dir, charmcraft, metadata)
    except charmlint_yaml.FileLoadError as exc:
        return str(exc)
    if project is None:
        return None
    errors = [problem.message for problem in project.problems]
    errors.extend(
        f"{violation.location}: {violation.message}"
        for violation in charmcraft_compat._project_violations(project)  # ruff: ignore[SLF001]
    )
    return errors


if __name__ == "__main__":
    sys.exit(main())
