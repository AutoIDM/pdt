# Migrations

When a pdt release moves, renames, or retires a setting, pdt moves it in your project's files for you. pdt reads only the newest shape of each setting, so there is one way to write it, and the docs describe only that way.

## How a project knows its version

The project's `pdt.yml` records the pdt release whose settings the project has:

```yaml
# pdt.yml
# The pdt release whose settings this project has. pdt moves it forward.
pdt_version: "0.1.20"
```

`pdt init` writes it. A project without it has the settings of pdt 0.1.19, the last release before migrations. Don't edit it by hand: pdt moves it forward.

`pdt_version` is the release of the newest migration the project went through, not the pdt you last ran. A pdt release with no migration leaves `pdt.yml` as it is, so upgrading pdt does not change the file every time.

## When pdt migrates

Before any command that works on a project, pdt compares `pdt_version` with its own newest migration:

- **The project is older.** pdt runs each newer migration in order. It prints one `Migrated` line for each file a migration changed, then saves the new `pdt_version`. Commit the changed files, so your teammates get them too.
- **The project is the same.** pdt changes nothing.
- **The project is newer.** A teammate's newer pdt moved the settings, and this pdt cannot read them. pdt stops and tells you to run `pdt upgrade`.

`pdt upgrade` migrates after it raises the app pins. `pdt deploy --plan` changes no file: when a migration would change one, it stops and asks you to run a command without `--plan` first, such as `pdt validate`.

A migration edits the text of each file, so comments and the order of the other keys survive, and it moves each value to the same file and the same app it was in.

## When pdt cannot move a setting

When a migration finds a setting it cannot move, such as `web:` written on one line, pdt warns, leaves that file as it is, and stops there without saving a newer `pdt_version`. The warning and the table below say where the setting goes now. Move it by hand; the next command runs the migration again and goes on.

## A file from an older branch

A branch made before a migration can bring an old setting back after `pdt_version` moved on, for example a new app with `web.resources`. pdt reads only the newest settings, so `pdt validate` calls such a key unknown. Run the migrations again from the release before it:

```sh
pdt migrate --from 0.1.19
```

A migration leaves a file without the old setting as it is, so running it again is safe.

## Every migration

| pdt version | What moves |
| --- | --- |
| 0.1.20 | `web.resources.cpu` and `web.resources.memory` move to [`resources:`](settings.md#resources-keys), in the same file and app. `web.resources.timeout`, `min_instances`, `max_instances`, and `concurrency` move into [`web:`](settings.md#web-keys). |
