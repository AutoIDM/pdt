# Migrations

When pdt moves, renames, or retires a setting, it moves the setting in your project's files for you. pdt reads only the newest shape of each setting, so there is one way to write it, and the docs describe only that way.

## How a project knows where it is

Each migration has an id: the time it was written, in seconds since 1970 UTC. The project's `pdt.yml` records the id of the newest migration the project went through:

```yaml
# pdt.yml
# The newest pdt migration this project went through. pdt moves it forward.
pdt_migration: 1797609708
```

`pdt init` writes it. A project without it went through no migration. Don't edit it by hand: pdt moves it forward.

A pdt release ships every migration up to its newest one, so each release points at a time. A release with no new migration leaves `pdt.yml` as it is, so upgrading pdt does not change the file every time.

## When pdt migrates

Before any command that works on a project, pdt compares `pdt_migration` with its own newest migration:

- **The project is older.** pdt runs each newer migration, oldest first. It prints one `Migrated` line for each file a migration changed, then saves the new `pdt_migration`. Commit the changed files, so your teammates get them too.
- **The project is the same.** pdt changes nothing.
- **The project is newer.** A teammate's newer pdt moved the settings, and this pdt cannot read them. pdt stops and tells you to run `pdt upgrade`.

`pdt upgrade` migrates after it raises the app pins. `pdt deploy --plan` changes no file: when a migration would change one, it stops and asks you to run a command without `--plan` first, such as `pdt validate`.

A migration edits the text of each file, so comments and the order of the other keys survive, and it moves each value to the same file and the same app it was in.

## When pdt cannot move a setting

When a migration finds a setting it cannot move, such as `web:` written on one line, pdt warns, leaves that file as it is, and stops there without saving a newer `pdt_migration`. The warning and the table below say where the setting goes now. Move it by hand; the next command runs the migration again and goes on.

## A file from an older branch

You never need to run a migration yourself: every pdt command does it first. The one exception is a branch made before a migration, which can bring an old setting back after `pdt_migration` moved on, for example a new app with `web.resources`. pdt reads only the newest settings, so `pdt validate` reports such a key as unknown or in the wrong place. Run every migration again with this command, which `pdt --help` does not list:

```sh
pdt migrate
```

A migration leaves a file without its old setting as it is, so running it again is safe.

## AGENTS.md

`pdt init` writes an `AGENTS.md` that tells an AI agent how to work in the project. pdt owns the text between its `pdt:begin` and `pdt:end` lines, and a migration replaces that text when pdt changes it. Write your own rules below `pdt:end`; pdt never changes them.

pdt leaves an `AGENTS.md` that it did not write as it is, and a migration does not bring back one you deleted. To get it back, run `pdt init` in the project.

## Writing a migration

For pdt contributors: the rules for a new migration are in [Migrations](../AGENTS.md#migrations) in AGENTS.md. In short, one migration makes one change in one file, `src/pdt/migrations/<id>.py`, named for the time it was written, and its docstring is the only place that describes the old shape.

## Every migration

| Id | Written | What moves |
| --- | --- | --- |
| [`1797609708`](../src/pdt/migrations/1797609708.py) | 2026-12-18 | `web.resources.cpu` and `web.resources.memory` move to [`resources:`](settings.md#resources-keys), in the same file and app. `web.resources.timeout`, `min_instances`, `max_instances`, and `concurrency` move into [`web:`](settings.md#web-keys). |
| [`1798050103`](../src/pdt/migrations/1798050103.py) | 2026-12-23 | pdt replaces its own text in the project's `AGENTS.md` with the newest version. The user's own rules stay. See [AGENTS.md](#agentsmd). |
| [`1798144807`](../src/pdt/migrations/1798144807.py) | 2026-12-24 | pdt's own text in the project's `AGENTS.md` names email alerts. The user's own rules stay. See [AGENTS.md](#agentsmd). |
| [`1798586930`](../src/pdt/migrations/1798586930.py) | 2026-12-29 | pdt's own text in the project's `AGENTS.md` names `PDT_OUTPUT_DIR` for every app. The user's own rules stay. See [AGENTS.md](#agentsmd). |
