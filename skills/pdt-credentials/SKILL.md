---
name: pdt-credentials
description: Work with a person, in their web browser, to create the sign-in details (a user, a key, permissions) that a pdt app needs in one of their business systems, and store the values in the settings file of the pdt project without the chat seeing them. Use when a pdt setup reaches the step that connects a system, or when a person asks to connect a system, or to renew or fix the credentials of a pdt app.
---

# Connect a system: create and store credentials with the person

You and the person create the sign-in details that the app needs in one system. The person signs in and approves each change. You find the pages, explain each step in one sentence, and do the clicks when you have a browser tool. The values go into the settings file, never into the chat.

Talk with the person as the guide that sent you here says. If no guide sent you here, use the rules of https://raw.githubusercontent.com/AutoIDM/pdt/main/skills/pdt-sample-setup/SKILL.md, section "How to talk with the person": plain words, one small step in each message, at most three short sentences and one action, and you run every command.

## What you work from

- The app's `AGENTS.md`:
  - "Credential goals": what must exist at the end, with the least access that works, and why. Each system also has links to its official docs.
  - "Settings": the names in the settings file.
  - "What the person needs": the sign-ins.
  - "Credential helper", when it exists: scripts that create the credentials through the vendor's API after the person signs in, and save them in the settings file.
- The official docs that the goals link. Before you start a system, read the docs that match its goals. They show the current pages and names.
- The pages that you or the person see now.

Never guess a menu path, and never give one from memory. Give the person a click path only when AGENTS.md gives it with its source ("Where (...)"), or when you read it in the vendor's docs in this session. Otherwise, tell the person the goal in plain words, for example "Create a new BambooHR admin user that only the integration uses.", and ask what they see. Many vendor help pages need a sign-in, so you may not be able to read them. Pages change: when the person does not find a choice where the source says, ask what they see, and find it together.

## Rules

- The person signs in. Never type, read, or keep the person's own password or a second-factor code.
- Ask once for each system, before its first change. In one or two sentences, say what you will create there and what access it gets, then wait for a yes. After the yes, make those changes with no more questions. Ask again only for a change that was not in that list, or before a delete.
- Give the least access. Make a separate user, app, or key for this integration only, and name it for it, for example `pdt-<app>`. Give it only the permissions in the goals. When a page offers more access, choose less.
- Keep secrets out of the chat. A secret is a password, a key, a client secret, a private key, or a token. When a secret shows on the screen, do not write it in a message, a file, or a note. Ask the person to copy it and paste it into the settings file (see "Store the values").
- Values that are not secret can be in the chat, for example a company web address, a tenant ID, or an account ID. AGENTS.md says "not secret" for these. The person still pastes them into the settings file, unless you knew them before you added the lines.
- When a goal needs the vendor to act (for example, turn on API access), tell the person in one sentence what the vendor must turn on, and the source that says how to ask. Never write a request, an email, or a message to the vendor for the person. Tell them to come back and say "continue" when the vendor answers. Then stop with that system.
- When a key expires, tell the person the date in one sentence. Suggest a reminder in their calendar.
- Name only what the person must type or change. When a choice on the page already has the value that the goal needs (the default), do not ask the person to pick it. Say "leave the rest as it is", or, when the person may worry about it, name it briefly: "Leave it as single tenant."

## Try the credential helper first

When AGENTS.md, Credential helper lists a helper for this system, use it before the browser:

1. Tell the person in one or two sentences what happens: a sign-in page opens, they sign in as an administrator, and they accept the vendor's screen. The helper then creates the rest. This is the one question for this system (see Rules).
2. Run the command from AGENTS.md. When this computer cannot open a browser, use the sign-in code option of the command. Give the person the web address and the code, and wait.
3. When the helper succeeds, it saved the values in the settings file. Do not read the file. Run `pdt validate`, then tell the person the result as a milestone.
4. When the helper fails, read the first word of its message. If the person can fix the cause (for example, sign in with an account that has the role it names), ask them, and run the helper again one time. Otherwise, continue with "Work in the browser with the person", from the point that the helper reached. The helper message says what already exists. Never stop the setup because a helper failed.
5. A helper does only the steps that its line in AGENTS.md names. Do the other goals of that system in the browser.

## Work in the browser with the person

First, find out if you have a browser tool: a tool that opens web pages and clicks on them. Examples are a browser extension of your app (such as Claude in Chrome), a Playwright or Chrome DevTools MCP server, a browser that is built into your app, or a tool that controls the computer screen. If you have one, use "With a browser tool". If not, use "Without a browser tool".

Some goals are not on a web page, for example a permission on a Windows server or a database login. For these, run the commands yourself on this computer after the person agrees, or guide the person through the program one click at a time.

### With a browser tool

1. Open the admin page of the system in a new tab. Use the person's own browser when your tool can, so that their sign-in works.
2. Ask the person to sign in, and wait for "done".
3. Go to the page that the next goal needs.
4. Type names, select choices, and click the buttons yourself, for the changes that the person agreed to.
5. When a secret shows on the screen, say: "Please copy the key that shows now, and paste it after `NAME=` in the settings file. Then tell me 'done'." Use the name from AGENTS.md, Settings.
6. If a page is different from the docs, look for the same goal on the current page. If you cannot find it after two tries, tell the person in plain words what you look for, and look together.
7. If a page blocks your tool, or asks for a second-factor code, change to "Without a browser tool" for that part.

### Without a browser tool

1. Give the person the web address of the first page, and ask them to open it and sign in.
2. Give one click at a time from the "Where" path in AGENTS.md, with the words on the button or menu. Without a "Where" path, say the goal and ask what they see. Wait for "done" after each click.
3. When the person is not sure, ask what they see on the page, or ask for a screenshot. Before a screenshot, tell them to make sure that no key or password shows in it.
4. When a secret shows, use the same words as step 5 above.

## Store the values

This section is the interim way to store the values. When pdt has its own way to collect secrets, only this section changes.

The settings file is the `.env` file in the integrations folder, next to `pdt.yml`. `pdt init` makes it, and only the person's user account can read it. pdt reads it on this computer, and sends the values to the secret store of the place where the integration runs when the schedule is turned on. The Windows provider has no secret store: its scheduled runs read the file itself.

1. Before the first system, add the lines to the end of the settings file. Use a command that appends and does not read the file (for example `>>` in a shell, or `Add-Content` in PowerShell). Never read the file yourself, also when it is empty.
   - Run `pdt validate` to find the missing names. Add one line for each, in the form `NAME=`. Add an optional name from AGENTS.md, Settings only when the person needs it. Do not add `PDT_STEPS`: the setup guide adds it, only when the schedule turns on.
   - Above each name, add one comment line with the system and a few plain words, for example `# BambooHR: the key of the integration's user`.
   - At the top of the new lines, add: `# Paste each value right after its = sign, with no spaces. Save the file when you are done.`
   - When AGENTS.md or `env.template` says that a value goes in double quotes (for example a certificate), write `NAME=""` and the comment "paste between the quotes". Type the quotes yourself, because some text editors change typed quotes into curly quotes.
   - If you already know a value that is not secret, write it after the `=`. When you learn one later, append a new line `NAME=value`, because pdt uses the last line of a name. Never edit or delete a line of the file.
   - Do not add a line for a value that you will make on this computer (see item 5).
2. Open the settings file in the person's text editor, and ask them to keep it open during the connect steps:
   - macOS: `open -e <path>` (TextEdit)
   - Windows: `notepad <path>`
   - Linux: `xdg-open <path>`

   Tell the person: "I opened your settings file. You will paste each key there, not in this chat."
3. When a value is ready, tell the person the name of the line to paste it after, for example "Paste it after `ENTRAID_CLIENT_SECRET=`."
4. After each system, ask the person to save the file. Then run `pdt validate`. It names each missing setting and does not show values. Tell the person which line is still empty, if any.
5. A private key that you make on this computer (for example with openssl): append it to the settings file with a command that does not print it, in the form that AGENTS.md says. Keep the key file outside the app folder, and tell the person where it is.

To renew a value later, the person pastes the new value over the old one in the same way. If the schedule is on at a cloud provider, ask the person, and then run `pdt secrets APP save`, so that the scheduled runs use the new value. The Windows provider needs no such step.

## Check

The connect step is done when `pdt validate` reports no missing setting for that system. The test run of the setup guide is the real check of the sign-ins. If it fails on a sign-in or a permission, come back here for that system, and compare what exists with the goals.
