---
myst:
  html_meta:
    description: Reference for the charmlint command-line interface, including its options and exit codes.
---

# Command-line interface

```{eval-rst}
.. autoprogram:: charmlint._cli:_build_parser()
   :prog: charmlint
```

## Notes

charmlint prints a line starting `note:` to standard error when it has something to say about the run that isn't a finding. Notes go to standard error in every output format, so they never break JSON or SARIF output, and `--quiet` hides them. A note never changes the exit code.

| Note | Meaning |
|---|---|
| `Terraform module found but not checked` | A charm has a Terraform module, but the `terraform` extra isn't installed, so the `TERRAFORM` rules didn't run. Install `charmlint[terraform]` to run them. |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | No errors were found. With `--strict`, no errors or warnings were found. |
| 1 | At least one error was found. With `--strict`, at least one error or warning was found. |
| 2 | charmlint couldn't run: the path isn't a directory, the configuration is invalid, a rule named in `select` or `ignore` doesn't exist, or the command-line options are invalid. |

Findings at the `info` severity never change the exit code.
