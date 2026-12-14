"""Action rules — declared actions vs. observers wired up in src/."""

import ast

from .. import _ast, _files
from .. import _models as models
from ._base import Rule


class ActionMissingObserver(Rule):
    """Every declared action must be wired up to a handler.

    Any reference to the action's event in the charm's own ``src/`` counts,
    not only a ``framework.observe`` call: charms also observe through a
    wrapper method or a dict of event to handler. The rule stays quiet when
    it can't tell what is observed:

    * An action with an executable ``actions/<name>`` script, which ops
      runs directly rather than emitting an event.
    * A charm that refers to ``self.on[name].action`` with a name only
      known at run time, such as in a loop over action names.
    * A charm class (the one handed to ``ops.main``) built on a base class
      or mixin from outside ``src/``, which may observe the actions itself.
    """

    category = "ACTIONS"
    number = 1
    name = "action-missing-observer"
    description = "Action declared in charmcraft.yaml has no observer in src/"
    default_severity = models.Severity.WARNING

    def check(self, context: models.CharmContext) -> list[models.Diagnostic]:
        if not context.actions:
            return []
        modules = list(context.charm_sources())
        references = [_ast.action_references(module) for module in modules]
        if any(ref.dynamic for ref in references) or _inherits_unseen_base(modules):
            return []
        observed = {name for ref in references for name in ref.names}
        diagnostics: list[models.Diagnostic] = []
        for action_name in context.actions:
            if action_name.replace("-", "_") in observed:
                continue
            if _is_script_action(context, action_name):
                continue
            handler = "_on_" + action_name.replace("-", "_")
            diagnostics.append(
                self.diagnostic(
                    f"Action '{action_name}' has no observer "
                    f"(expected `framework.observe(self.on['{action_name}'].action, ...)`)",
                    fix_hint=(
                        f"Add `framework.observe(self.on['{action_name}'].action, "
                        f"self.{handler})` in __init__ and a matching handler"
                    ),
                )
            )
        return diagnostics


class ActionMissingAdditionalProperties(Rule):
    """Every declared action should state ``additionalProperties`` explicitly.

    Juju 4 flipped the default relative to Juju 3, so an action that
    omits the field accepts unknown parameters on one version and
    rejects them on the other. Either value silences the rule — the
    point is that the charm has made the choice, not that it made a
    particular one.

    Actions declared without a body (``do-thing:`` with no mapping) are
    flagged too: they have no ``additionalProperties`` either.
    """

    category = "ACTIONS"
    number = 2
    name = "action-missing-additional-properties"
    description = "Action does not explicitly set 'additionalProperties'"
    default_severity = models.Severity.WARNING
    reference_url = "https://canonical.com/juju/docs/charmcraft/stable/reference/files/charmcraft-yaml-file/#charmcraft-yaml-key-actions"

    def check(self, context: models.CharmContext) -> list[models.Diagnostic]:
        diagnostics: list[models.Diagnostic] = []
        for action_name, body in context.actions.items():
            if "additionalProperties" in body:
                continue
            diagnostics.append(
                self.diagnostic(
                    f"Action '{action_name}' does not set 'additionalProperties' — "
                    f"Juju 3 and Juju 4 default it differently",
                    fix_hint=(
                        f"Add `additionalProperties: false` to '{action_name}' "
                        f"(or `true` if unknown parameters are intended)"
                    ),
                )
            )
        return diagnostics


def _action_params(action: models.Yaml) -> models.Yaml:
    """Return the node holding an action's parameter definitions.

    Juju's schema puts parameters directly under ``params`` — that mapping
    *is* the JSON Schema ``properties`` object. Some charms nest an explicit
    ``properties`` key inside ``params`` instead, so unwrap that when present.
    """
    params = action.get("params")
    properties = params.get("properties")
    if isinstance(properties.value, dict):
        return properties
    return params


class ActionMissingDescription(Rule):
    """Every declared action should document what it does.

    ``juju actions <app>`` lists each action with its description; without
    one, operators have to read the charm source to find out what running
    the action will do.
    """

    category = "ACTIONS"
    number = 3
    name = "action-missing-description"
    description = "Action declared without a description"
    default_severity = models.Severity.WARNING
    reference_url = "https://canonical.com/juju/docs/charmcraft/stable/reference/files/charmcraft-yaml-file/#charmcraft-yaml-key-actions"

    def check(self, context: models.CharmContext) -> list[models.Diagnostic]:
        diagnostics: list[models.Diagnostic] = []
        for action_name, action in context.actions.items():
            description = action.get("description").value
            if isinstance(description, str) and description.strip():
                continue
            diagnostics.append(
                self.diagnostic(
                    f"Action '{action_name}' is missing a description",
                    path=action.source,
                    line=action.line,
                    fix_hint=(
                        f"Add a `description:` to the '{action_name}' action explaining "
                        f"what it does and when to run it"
                    ),
                )
            )
        return diagnostics


class ActionParamMissingDescription(Rule):
    """Every action parameter should document what it controls.

    Parameter descriptions are surfaced by ``juju actions --schema``, so a
    parameter without one leaves operators guessing at accepted values.
    """

    category = "ACTIONS"
    number = 4
    name = "action-param-missing-description"
    description = "Action parameter declared without a description"
    default_severity = models.Severity.INFO
    reference_url = "https://canonical.com/juju/docs/charmcraft/stable/reference/files/charmcraft-yaml-file/#charmcraft-yaml-key-actions"

    def check(self, context: models.CharmContext) -> list[models.Diagnostic]:
        diagnostics: list[models.Diagnostic] = []
        for action_name, action in context.actions.items():
            for param_name, param in _action_params(action).items():
                # A parameter written as a bare scalar (``verbose: boolean``)
                # is a shorthand Juju does not accept; leave it to whichever
                # rule validates the parameter schema itself.
                if not isinstance(param.value, dict):
                    continue
                description = param.get("description").value
                if isinstance(description, str) and description.strip():
                    continue
                diagnostics.append(
                    self.diagnostic(
                        f"Action '{action_name}' parameter '{param_name}' "
                        f"is missing a description",
                        path=param.source,
                        line=param.line,
                        fix_hint=(
                            f"Add a `description:` to the '{param_name}' parameter of the "
                            f"'{action_name}' action"
                        ),
                    )
                )
        return diagnostics


def _is_script_action(context: models.CharmContext, action_name: str) -> bool:
    """Whether *action_name* has an executable ``actions/<name>`` that ops runs directly."""
    relative = f"actions/{action_name}"
    return (context.charm_dir / relative).is_file() and _files.is_executable(
        context.charm_dir, relative
    )


# Bases that add no observers, so a charm class may list them freely.
_INERT_BASES = frozenset({"object", "typing.Generic"})


def _inherits_unseen_base(modules: list[models.Module]) -> bool:
    """Whether a class handed to ``ops.main`` has a base outside *modules*.

    Such a base (``ops_sunbeam``'s, say, or a mixin from a shared package)
    may observe actions in code charmlint can't read. A base defined in
    *modules* is followed in turn, since its observers were collected
    with the rest.
    """
    classes: dict[str, tuple[ast.ClassDef, _ast.Imports]] = {}
    entry_points: set[str] = set()
    for module in modules:
        imports = _ast.Imports.of(module)
        for node in module.walk(ast.ClassDef):
            classes.setdefault(node.name, (node, imports))
        entry_points |= _main_arguments(module, imports)
    seen: set[str] = set()
    pending = [name for name in entry_points if name in classes]
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        node, imports = classes[name]
        for base in node.bases:
            resolved = imports.resolve(base)
            if resolved in _ast.CHARM_BASES or resolved in _INERT_BASES:
                continue
            local = resolved.rsplit(".", 1)[-1] if resolved else None
            if local not in classes:
                return True
            pending.append(local)
    return False


def _main_arguments(module: models.Module, imports: _ast.Imports) -> set[str]:
    """Return the class names handed to ``ops.main(...)`` in *module*."""
    names: set[str] = set()
    for call in module.walk(ast.Call):
        if _ast.call_target(call, imports) not in _ast.OPS_MAIN_TARGETS or not call.args:
            continue
        name = _ast.dotted_name(call.args[0])
        if name is not None:
            names.add(name.rsplit(".", 1)[-1])
    return names
