"""Tests for charmlint._terraform and the Terraform modules in a CharmContext."""

import pathlib
import subprocess
import sys
import textwrap

import pytest

from charmlint import _linter, _terraform
from charmlint import _models as models
from charmlint._cli import main
from charmlint._linter import build_context, lint
from tests.conftest import make_full_charm, write_charmcraft_yaml

needs_parser = pytest.mark.skipif(
    not _terraform.AVAILABLE, reason="needs the terraform extra (python-hcl2)"
)

CHARM_MODULE = """\
resource "juju_application" "app" {
  name       = var.app_name
  model_uuid = var.model_uuid
  charm {
    name    = "test-charm"
    channel = var.channel
  }
}
"""

PRODUCT_MODULE = """\
resource "juju_model" "model" {
  name = "cos"
}

module "app" {
  source = "./charm"
}
"""


def write_tf(directory: pathlib.Path, content: str, filename: str = "main.tf") -> pathlib.Path:
    """Write a Terraform file, creating its directory, and return its path."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(textwrap.dedent(content))
    return path


def load_module(charm_dir: pathlib.Path, directory: str = "terraform") -> models.TerraformModule:
    return _terraform.load(charm_dir, charm_dir / directory)


class TestDiscover:
    def test_finds_the_terraform_directory(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        assert _terraform.discover(tmp_charm) == [tmp_charm / "terraform"]

    def test_finds_a_module_at_the_charm_root(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm, CHARM_MODULE)
        assert _terraform.discover(tmp_charm) == [tmp_charm]

    def test_finds_nested_modules_outermost_first(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm / "terraform", PRODUCT_MODULE)
        write_tf(tmp_charm / "terraform" / "charm", CHARM_MODULE)
        write_tf(tmp_charm / "terraform" / "modules" / "db", CHARM_MODULE)
        assert _terraform.discover(tmp_charm) == [
            tmp_charm / "terraform",
            tmp_charm / "terraform" / "charm",
            tmp_charm / "terraform" / "modules" / "db",
        ]

    def test_a_directory_without_main_tf_is_not_a_module(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm / "terraform", CHARM_MODULE, "application.tf")
        assert _terraform.discover(tmp_charm) == []

    def test_no_terraform(self, tmp_charm: pathlib.Path):
        assert _terraform.discover(tmp_charm) == []

    @pytest.mark.parametrize(
        "skipped",
        [
            "tests",
            "terraform/tests",
            "terraform/tests/setup",
            "examples",
            "terraform/examples/basic",
            "terraform/.terraform/modules/charm",
            ".tox/py3/lib",
            "build",
            "node_modules/x",
            "venv",
            "docs",
        ],
    )
    def test_skips_examples_tests_and_build_noise(self, tmp_charm: pathlib.Path, skipped: str):
        write_tf(tmp_charm / skipped, CHARM_MODULE)
        assert _terraform.discover(tmp_charm) == []

    def test_skips_a_charm_inside_the_charm(self, tmp_charm: pathlib.Path):
        inner = tmp_charm / "charms" / "other"
        inner.mkdir(parents=True)
        write_charmcraft_yaml(inner, {"name": "other"})
        write_tf(inner / "terraform", CHARM_MODULE)
        assert _terraform.discover(tmp_charm) == []


@needs_parser
class TestClassification:
    def test_charm_module(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        assert load_module(tmp_charm).kind == models.TerraformModuleKind.CHARM

    def test_a_juju_model_data_source_is_still_a_charm_module(self, tmp_charm: pathlib.Path):
        write_tf(
            tmp_charm / "terraform",
            CHARM_MODULE + 'data "juju_model" "model" {\n  name = var.model\n}\n',
        )
        assert load_module(tmp_charm).kind == models.TerraformModuleKind.CHARM

    def test_product_module(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm / "terraform", PRODUCT_MODULE)
        assert load_module(tmp_charm).kind == models.TerraformModuleKind.PRODUCT

    def test_a_juju_model_resource_makes_a_product_module(self, tmp_charm: pathlib.Path):
        write_tf(
            tmp_charm / "terraform",
            CHARM_MODULE + 'resource "juju_model" "model" {\n  name = "x"\n}\n',
        )
        assert load_module(tmp_charm).kind == models.TerraformModuleKind.PRODUCT

    def test_application_and_module_call_is_a_product_module(self, tmp_charm: pathlib.Path):
        write_tf(
            tmp_charm / "terraform",
            CHARM_MODULE + 'module "db" {\n  source = "git::https://example.com/db"\n}\n',
        )
        assert load_module(tmp_charm).kind == models.TerraformModuleKind.PRODUCT

    def test_no_application_is_a_product_module(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm / "terraform", 'resource "juju_offer" "o" {\n  name = "x"\n}\n')
        assert load_module(tmp_charm).kind == models.TerraformModuleKind.PRODUCT

    def test_classification_looks_across_files(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        write_tf(tmp_charm / "terraform", 'module "db" {\n  source = "./db"\n}\n', "db.tf")
        assert load_module(tmp_charm).kind == models.TerraformModuleKind.PRODUCT


@needs_parser
class TestMerging:
    @pytest.fixture
    def module(self, tmp_charm: pathlib.Path) -> models.TerraformModule:
        directory = tmp_charm / "terraform"
        write_tf(directory, CHARM_MODULE)
        write_tf(
            directory,
            """\
            variable "app_name" {
              type    = string
              default = "test-charm"
            }

            variable "channel" {
              type = string
            }
            """,
            "variables.tf",
        )
        write_tf(
            directory,
            """\
            output "application" {
              value = juju_application.app
            }

            output "provides" {
              value = {
                metrics = {
                  kind     = "endpoint"
                  name     = juju_application.app.name
                  endpoint = "metrics-endpoint"
                }
              }
            }
            """,
            "outputs.tf",
        )
        write_tf(
            directory,
            """\
            terraform {
              required_version = ">= 1.6"
              required_providers {
                juju = {
                  source  = "juju/juju"
                  version = "~> 1.0"
                }
              }
            }

            provider "juju" {}
            """,
            "versions.tf",
        )
        # Not a .tf file, so not part of the module.
        (directory / "README.md").write_text("# Module\n")
        return load_module(tmp_charm)

    def test_files(self, module: models.TerraformModule):
        assert module.directory == "terraform"
        assert module.main == "terraform/main.tf"
        assert module.files == (
            "terraform/main.tf",
            "terraform/outputs.tf",
            "terraform/variables.tf",
            "terraform/versions.tf",
        )

    def test_blocks_from_every_file(self, module: models.TerraformModule):
        assert [(b.type, b.labels, b.source) for b in module.blocks] == [
            ("resource", ("juju_application", "app"), "terraform/main.tf"),
            ("output", ("application",), "terraform/outputs.tf"),
            ("output", ("provides",), "terraform/outputs.tf"),
            ("variable", ("app_name",), "terraform/variables.tf"),
            ("variable", ("channel",), "terraform/variables.tf"),
            ("terraform", (), "terraform/versions.tf"),
            ("provider", ("juju",), "terraform/versions.tf"),
        ]

    def test_resources(self, module: models.TerraformModule):
        assert [b.name for b in module.resources()] == ["app"]
        assert [b.name for b in module.resources("juju_application")] == ["app"]
        assert list(module.resources("juju_model")) == []
        assert list(module.data_sources()) == []

    def test_variables(self, module: models.TerraformModule):
        variables = module.variables()
        assert list(variables) == ["app_name", "channel"]
        default = variables["app_name"].get("default")
        assert default is not None
        assert default.value == "test-charm"
        assert variables["channel"].get("default") is None

    def test_outputs(self, module: models.TerraformModule):
        outputs = module.outputs()
        application = outputs["application"].get("value")
        assert application is not None
        assert application.value == "${juju_application.app}"
        provides = outputs["provides"].get("value")
        assert provides is not None
        assert provides.value == {
            "metrics": {
                "kind": "endpoint",
                "name": "${juju_application.app.name}",
                "endpoint": "metrics-endpoint",
            }
        }

    def test_providers(self, module: models.TerraformModule):
        assert [b.name for b in module.providers()] == ["juju"]
        requirements = module.required_providers()
        assert requirements["juju"].value == {"source": "juju/juju", "version": "~> 1.0"}
        assert requirements["juju"].source == "terraform/versions.tf"
        (settings,) = module.blocks_of("terraform")
        required_version = settings.get("required_version")
        assert required_version is not None
        assert required_version.value == ">= 1.6"

    def test_module_calls(self, module: models.TerraformModule):
        assert module.module_calls() == {}

    def test_nested_blocks(self, module: models.TerraformModule):
        (app,) = module.resources("juju_application")
        (charm,) = app.nested("charm")
        assert charm.labels == ()
        assert charm.name == ""
        name = charm.get("name")
        assert name is not None
        assert name.value == "test-charm"
        channel = charm.get("channel")
        assert channel is not None
        assert channel.value == "${var.channel}"

    def test_module_calls_by_name(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm / "terraform", PRODUCT_MODULE)
        calls = load_module(tmp_charm).module_calls()
        assert list(calls) == ["app"]
        source = calls["app"].get("source")
        assert source is not None
        assert source.value == "./charm"


@needs_parser
class TestValues:
    @pytest.mark.parametrize(
        ("hcl", "value"),
        [
            ('"text"', "text"),
            ("3", 3),
            ("1.5", 1.5),
            ("true", True),
            ("null", None),
            ('["a", var.b]', ["a", "${var.b}"]),
            ('"pre-${var.c}"', "pre-${var.c}"),
            ("var.config", "${var.config}"),
            ("merge(var.a, var.b)", "${merge(var.a, var.b)}"),
            ("<<-EOT\n    hello\n  EOT", "hello"),
        ],
    )
    def test_value(self, tmp_charm: pathlib.Path, hcl: str, value: object):
        write_tf(tmp_charm / "terraform", f"locals {{\n  x = {hcl}\n}}\n")
        (local_values,) = load_module(tmp_charm).blocks_of("locals")
        attribute = local_values.get("x")
        assert attribute is not None
        assert attribute.value == value


@needs_parser
class TestLines:
    def test_block_and_attribute_lines(self, tmp_charm: pathlib.Path):
        write_tf(
            tmp_charm / "terraform",
            """\
            # A comment.

            resource "juju_application" "app" {
              name = var.app_name

              charm {
                name = "test-charm"
              }
              config = merge(var.config, {
                a = 1
              })
            }
            """,
        )
        (app,) = load_module(tmp_charm).resources()
        assert (app.line, app.end_line) == (3, 12)
        name = app.get("name")
        assert name is not None
        assert (name.line, name.end_line) == (4, 4)
        config = app.get("config")
        assert config is not None
        assert (config.line, config.end_line) == (9, 11)
        (charm,) = app.nested("charm")
        assert (charm.line, charm.end_line) == (6, 8)
        charm_name = charm.get("name")
        assert charm_name is not None
        assert charm_name.line == 7

    def test_lines_are_per_file(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm / "terraform", "\n\n" + CHARM_MODULE)
        write_tf(tmp_charm / "terraform", 'variable "a" {}\n', "variables.tf")
        module = load_module(tmp_charm)
        assert [(b.source, b.line) for b in module.blocks] == [
            ("terraform/main.tf", 3),
            ("terraform/variables.tf", 1),
        ]


@needs_parser
class TestParseFailure:
    def test_load_raises_with_the_file_and_line(self, tmp_charm: pathlib.Path):
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        write_tf(tmp_charm / "terraform", 'variable "a" {\n  type = = string\n}\n', "bad.tf")
        with pytest.raises(_linter._yaml.FileLoadError) as excinfo:
            load_module(tmp_charm)
        assert excinfo.value.path == tmp_charm / "terraform" / "bad.tf"
        assert excinfo.value.line == 2
        assert excinfo.value.reason.startswith("could not parse: ")
        assert "Expected one of" not in excinfo.value.reason

    def test_lint_reports_fatal_and_carries_on(self, tmp_charm: pathlib.Path):
        make_full_charm(tmp_charm)
        write_tf(tmp_charm / "terraform", 'resource "juju_application" "app" {\n')
        write_tf(tmp_charm / "other", CHARM_MODULE)
        context = build_context(tmp_charm)
        assert [m.directory for m in context.terraform] == ["other"]
        diagnostics = list(lint(tmp_charm))
        fatal = [d for d in diagnostics if d.rule_id == "FATAL"]
        assert len(fatal) == 1
        assert fatal[0].path == "terraform/main.tf"
        assert fatal[0].line is not None
        assert fatal[0].message.startswith("Could not load main.tf: could not parse: ")

    def test_fatal_is_reported_even_when_its_line_says_ignore(self, tmp_charm: pathlib.Path):
        make_full_charm(tmp_charm)
        write_tf(tmp_charm / "terraform", "x = = 1 # charmlint: ignore\n")
        fatal = [d for d in lint(tmp_charm) if d.rule_id == "FATAL"]
        assert [(d.path, d.line) for d in fatal] == [("terraform/main.tf", 1)]

    def test_multi_charm_fatal_path_names_the_charm(self, tmp_path: pathlib.Path):
        for name in ("one", "two"):
            (tmp_path / name / "src").mkdir(parents=True)
            make_full_charm(tmp_path / name)
        write_tf(tmp_path / "two" / "terraform", "x = = 1\n")
        fatal = [d for d in lint(tmp_path) if d.rule_id == "FATAL"]
        assert [d.path for d in fatal] == ["two/terraform/main.tf"]


class TestCharmContext:
    @needs_parser
    def test_context_holds_every_module(self, tmp_charm: pathlib.Path):
        make_full_charm(tmp_charm)
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        write_tf(tmp_charm / "terraform" / "product", PRODUCT_MODULE)
        context = build_context(tmp_charm)
        assert [m.directory for m in context.terraform_modules()] == [
            "terraform",
            "terraform/product",
        ]
        charm_modules = context.terraform_modules(models.TerraformModuleKind.CHARM)
        assert [m.directory for m in charm_modules] == ["terraform"]
        product_modules = context.terraform_modules(models.TerraformModuleKind.PRODUCT)
        assert [m.directory for m in product_modules] == ["terraform/product"]
        assert context.unparsed_terraform == []
        assert context.load_failures == []

    def test_no_terraform(self, tmp_charm: pathlib.Path):
        make_full_charm(tmp_charm)
        context = build_context(tmp_charm)
        assert context.terraform == []
        assert context.unparsed_terraform == []

    @needs_parser
    def test_no_note_with_the_parser(self, tmp_charm: pathlib.Path):
        make_full_charm(tmp_charm)
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        assert lint(tmp_charm).notes == []


@needs_parser
class TestNoqa:
    def test_a_diagnostic_in_a_tf_file_can_be_suppressed(self, tmp_charm: pathlib.Path):
        write_tf(
            tmp_charm / "terraform",
            'variable "model" { # charmlint: ignore[METADATA-001]\n}\n',
        )
        diagnostic = models.Diagnostic(
            rule_id="METADATA-001",
            severity=models.Severity.INFO,
            message="x",
            path="terraform/main.tf",
            line=1,
        )
        assert _linter._apply_noqa(tmp_charm, [diagnostic]) == []


class TestWithoutTheExtra:
    @pytest.fixture(autouse=True)
    def no_parser(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(_terraform, "AVAILABLE", False)

    def test_rules_see_no_modules(self, tmp_charm: pathlib.Path):
        make_full_charm(tmp_charm)
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        write_tf(tmp_charm / "terraform" / "product", "this is not HCL")
        context = build_context(tmp_charm)
        assert context.terraform == []
        assert list(context.terraform_modules()) == []
        assert context.unparsed_terraform == ["terraform", "terraform/product"]
        assert context.load_failures == []

    def test_report_notes_the_skipped_module(self, tmp_charm: pathlib.Path):
        make_full_charm(tmp_charm)
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        report = lint(tmp_charm)
        assert report.notes == [_terraform.SKIPPED_NOTE]
        assert report.error_count == 0

    def test_no_note_without_a_module(self, tmp_charm: pathlib.Path):
        make_full_charm(tmp_charm)
        assert lint(tmp_charm).notes == []

    def test_note_once_for_several_charms(self, tmp_path: pathlib.Path):
        for name in ("one", "two", "three"):
            (tmp_path / name / "src").mkdir(parents=True)
            make_full_charm(tmp_path / name)
            write_tf(tmp_path / name / "terraform", CHARM_MODULE)
        assert lint(tmp_path).notes == [_terraform.SKIPPED_NOTE]

    def test_cli_prints_the_note_once(
        self, tmp_charm: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ):
        make_full_charm(tmp_charm)
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        write_tf(tmp_charm / "terraform" / "product", PRODUCT_MODULE)
        assert main([str(tmp_charm)]) == 0
        captured = capsys.readouterr()
        assert captured.err.count(_terraform.SKIPPED_NOTE) == 1
        assert f"note: {_terraform.SKIPPED_NOTE}\n" in captured.err
        assert _terraform.SKIPPED_NOTE not in captured.out

    def test_cli_note_keeps_json_output_clean(
        self, tmp_charm: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ):
        make_full_charm(tmp_charm)
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        main([str(tmp_charm), "--format", "json"])
        captured = capsys.readouterr()
        assert _terraform.SKIPPED_NOTE in captured.err
        assert _terraform.SKIPPED_NOTE not in captured.out

    def test_cli_prints_no_note_without_a_module(
        self, tmp_charm: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ):
        make_full_charm(tmp_charm)
        main([str(tmp_charm)])
        assert "note:" not in capsys.readouterr().err

    def test_quiet_drops_the_note(
        self, tmp_charm: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ):
        make_full_charm(tmp_charm)
        write_tf(tmp_charm / "terraform", CHARM_MODULE)
        main([str(tmp_charm), "--quiet"])
        assert "note:" not in capsys.readouterr().err


def test_runs_without_python_hcl2_installed(tmp_charm: pathlib.Path):
    """Linting works, and says what it skipped, when python-hcl2 cannot be imported.

    The other tests stand the extra's absence in by patching
    ``AVAILABLE``. This one blocks the import itself, in a fresh
    interpreter, so it also covers the optional import.
    """
    make_full_charm(tmp_charm)
    write_tf(tmp_charm / "terraform", CHARM_MODULE)
    script = textwrap.dedent(
        """\
        import sys

        # A None entry makes the import raise ImportError.
        sys.modules["hcl2"] = None
        from charmlint import _terraform
        from charmlint._cli import main

        assert not _terraform.AVAILABLE
        sys.exit(main(sys.argv[1:]))
        """
    )
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
        [sys.executable, "-c", script, str(tmp_charm)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.count(_terraform.SKIPPED_NOTE) == 1
