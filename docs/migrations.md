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

A branch made before a migration can bring an old setting back after `pdt_migration` moved on, for example a new app with `web.resources`. pdt reads only the newest settings, so `pdt validate` reports such a key as unknown or in the wrong place. Run every migration again:

```sh
pdt migrate
```

A migration leaves a file without its old setting as it is, so running it again is safe.

## Writing a migration

For pdt contributors. Each migration is one module, `src/pdt/migrations/m<id>_<what>.py`:

- **One migration, one change.** A migration retires, renames, or moves one setting or one file, such as `web.resources` or an app's old settings file name. Two changes are two migrations, even when one release makes both. Its `<what>` names the change, and its summary fits on one line.
- **Its id is the time you write it.** Take `date -u +%s`. Migrations run in id order. If another migration with a newer id reaches the main branch before yours, rename yours to a newer id, so a project that already went through that one still runs yours.
- **It describes the old shape, and nothing else does.** The module's docstring shows the old and the new shape, and its row in the table below says where each key went. pdt keeps no message or table for the old shape anywhere else: once the migration ships, `pdt validate` gives the old key only the message any unknown or misplaced key gets.
- **It is safe to run again.** It finds the old shape in each file by itself, and leaves a file without it as it is. When it finds a value it cannot move, it leaves that file as it is and returns a note that names the file, the line, and what to do by hand.
- **It edits the text.** Use `base.edit_config_files`, which keeps comments, key order, and each file's line endings.
- **It is listed and tested.** Add it last to `MIGRATIONS` in `migrations/__init__.py`, add its row to the table below, and add a `tests/test_migration_<what>.py`.

## Every migration

| Id | Written | What moves |
| --- | --- | --- |
| `1797609708` web_resources_moved | 2026-12-18 | `web.resources.cpu` and `web.resources.memory` move to [`resources:`](settings.md#resources-keys), in the same file and app. `web.resources.timeout`, `min_instances`, `max_instances`, and `concurrency` move into [`web:`](settings.md#web-keys). |
