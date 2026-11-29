# AGENTS.md

## Project Overview

This repository maintains the OpenWISP WireGuard Ansible role. Role tasks live
in `tasks/`, templates in `templates/`, and Molecule scenarios in `molecule/`.

## Source of Truth

- Use `README.md` for role behavior and development instructions.
- Use `.github/workflows/ci.yml` for CI dependencies, supported distributions,
  and validation commands.
- Use the GitHub issue and pull request templates for GitHub content.

## Development and Testing

- Preserve the role's public variables and existing deployment behavior.
- Add CI dependencies to `./install-ci-deps.sh` and cache them. Keep cache
  inputs in sync with the installer and dependency files. Follow the shared
  structure and internal naming in `.github/workflows/ci.yml`.
- Run `./runtests --syntax-check` for a focused check and `./runtests` for
  the default Molecule scenario. Use `./runtests --scenario-name=local` for
  the multi-distribution local scenario.
- Run focused checks and `./run-qa-checks` locally for CI and test-entry-point
  changes. Require the relevant full Molecule scenarios in CI.
