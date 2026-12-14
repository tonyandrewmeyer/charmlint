"""Finding and parsing the Terraform modules a charm ships.

Many charms ship a Terraform module for the ``juju/juju`` provider beside
their code, conventionally in ``terraform/``, and some ship product modules
that compose several charms. This module finds them under a charm and parses
each into a :class:`~charmlint._models.TerraformModule`, so a rule reads
blocks and arguments, with the file and line each came from, rather than
HCL text.

Parsing needs `python-hcl2 <https://pypi.org/project/python-hcl2/>`_, which
is the optional ``terraform`` extra so that charmlint itself needs only
PyYAML. Without it, :data:`AVAILABLE` is false and nothing here parses, but
:func:`discover` still works, so the linter can say that a charm's module was
not checked.

The parse walks python-hcl2's lark tree rather than the dict that
``hcl2.loads`` returns: the dict has no line numbers (python-hcl2 8.x accepts
its ``with_meta`` option but does not add them), while every block and
argument in the tree knows the lines it spans. Values are still converted by
python-hcl2 itself, so they read the way its users expect.
"""

import os
import pathlib
from typing import Any

from . import _discovery, _yaml
from . import _models as models

# The one optional import in charmlint: the ``terraform`` extra. It is imported
# here rather than where it is used so that a missing extra is found once, at
# import time, and so that every other module can import this one freely.
try:
    import hcl2
    import lark
except ImportError:
    AVAILABLE = False
else:
    AVAILABLE = True

# The note the CLI prints when a charm has a Terraform module but the extra is
# not installed. It names no rule, so it stays true as Terraform rules are
# added.
SKIPPED_NOTE = (
    "Terraform module found but not checked: install charmlint[terraform] "
    "to run the Terraform rules"
)

# Directories that hold Terraform but not a module the charm ships, on top of
# the build, vendor and test directories that charm discovery already skips
# (which include ``tests`` and, being dotted, ``.terraform``).
_SKIP_DIRS = frozenset({"examples"})


def discover(charm_dir: pathlib.Path) -> list[pathlib.Path]:
    """Return the directories under *charm_dir* that hold a Terraform module.

    A module is a directory with a ``main.tf``. Examples, tests, Terraform's
    own ``.terraform`` cache and the usual build and vendor directories are
    skipped, as is any directory below *charm_dir* that is a charm in its own
    right: its modules are its own, found when that charm is linted.

    The result is sorted, with each directory before the ones inside it.
    """
    found: list[pathlib.Path] = []
    for root, dirs, files in os.walk(charm_dir):
        directory = pathlib.Path(root)
        dirs[:] = sorted(name for name in dirs if not _is_skipped(directory / name))
        if "main.tf" in files:
            found.append(directory)
    return found


def load(charm_dir: pathlib.Path, directory: pathlib.Path) -> models.TerraformModule:
    """Parse the module in *directory*, merging all of its ``*.tf`` files.

    Raises :class:`~charmlint._yaml.FileLoadError` naming the first file that
    cannot be read or parsed. A module with a broken file is not returned at
    all: a rule checking what is left would be checking a module Terraform
    itself refuses, and could misclassify it.

    Only call this when :data:`AVAILABLE` is true.
    """
    files = sorted(path for path in directory.glob("*.tf") if path.is_file())
    sources = [_relative(path, charm_dir) for path in files]
    blocks: list[models.TerraformBlock] = []
    for path, source in zip(files, sources, strict=True):
        blocks.extend(_load_file(path, source))
    kind = models.TerraformModuleKind.PRODUCT
    if _is_charm_module(blocks):
        kind = models.TerraformModuleKind.CHARM
    return models.TerraformModule(
        directory=_relative(directory, charm_dir),
        kind=kind,
        files=tuple(sources),
        blocks=tuple(blocks),
    )


def _is_skipped(directory: pathlib.Path) -> bool:
    name = directory.name
    if name in _SKIP_DIRS or _discovery.is_noise_dir(name):
        return True
    return _discovery.is_charm_dir(directory)


def _relative(path: pathlib.Path, charm_dir: pathlib.Path) -> str:
    return path.relative_to(charm_dir).as_posix()


def _load_file(path: pathlib.Path, source: str) -> list[models.TerraformBlock]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise _yaml.FileLoadError(path, f"could not read: {exc}") from exc
    try:
        tree = hcl2.parses_to_tree(text)
        _, blocks = _contents(tree.children[0], source)
    except lark.exceptions.UnexpectedInput as exc:
        # The first line says what was unexpected and where. The rest lists
        # every token the grammar would have accepted, which is noise here.
        message = str(exc).strip().splitlines()[0]
        line = exc.line if exc.line > 0 else None
        raise _yaml.FileLoadError(path, f"could not parse: {message}", line=line) from exc
    except (lark.exceptions.LarkError, RecursionError, RuntimeError, ValueError) as exc:
        raise _yaml.FileLoadError(path, f"could not parse: {exc}") from exc
    return list(blocks)


def _contents(
    body: "lark.Tree | None", source: str
) -> tuple[dict[str, models.TerraformAttribute], tuple[models.TerraformBlock, ...]]:
    """Return the arguments and nested blocks in a block's *body*.

    An empty block (``provider "juju" {}``) can have no body at all.
    """
    attributes: dict[str, models.TerraformAttribute] = {}
    blocks: list[models.TerraformBlock] = []
    for child in body.children if body is not None else ():
        if not isinstance(child, lark.Tree):
            continue
        if child.data == "attribute":
            attribute = _attribute(child, source)
            attributes[attribute.name] = attribute
        elif child.data == "block":
            blocks.append(_block(child, source))
    return attributes, tuple(blocks)


def _attribute(tree: "lark.Tree", source: str) -> models.TerraformAttribute:
    # An attribute is its name, the ``=`` token, and its expression.
    name, value = tree.children[0], tree.children[-1]
    return models.TerraformAttribute(
        name=str(_value(name)),
        value=_value(value),
        source=source,
        line=tree.meta.line,
        end_line=tree.meta.end_line,
    )


def _value(tree: "lark.Tree") -> Any:
    options = hcl2.SerializationOptions(
        with_comments=False, strip_string_quotes=True, preserve_heredocs=False
    )
    return hcl2.transform(tree).serialize(options)


def _block(tree: "lark.Tree", source: str) -> models.TerraformBlock:
    # A block is its keyword, its labels, and its body between the braces,
    # which are tokens rather than trees.
    words: list[str] = []
    body = None
    for child in tree.children:
        if not isinstance(child, lark.Tree):
            continue
        if child.data == "body":
            body = child
        else:
            words.append(str(_value(child)))
    attributes, blocks = _contents(body, source)
    return models.TerraformBlock(
        type=words[0],
        labels=tuple(words[1:]),
        attributes=attributes,
        blocks=blocks,
        source=source,
        line=tree.meta.line,
        end_line=tree.meta.end_line,
    )


def _is_charm_module(blocks: list[models.TerraformBlock]) -> bool:
    """Return whether *blocks* make up a charm module rather than a product module.

    A charm module deploys one charm: it has a ``juju_application``
    resource, and neither creates a model nor calls another module. A
    ``juju_model`` data source is fine; it only looks a model up.
    """
    resource_types = {
        block.labels[0] for block in blocks if block.type == "resource" and block.labels
    }
    calls_modules = any(block.type == "module" for block in blocks)
    return (
        "juju_application" in resource_types
        and "juju_model" not in resource_types
        and not calls_modules
    )
