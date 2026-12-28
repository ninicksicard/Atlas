**[Live demo →](https://ninicksicard.github.io/Atlas/)**

# Project Atlas

**A local-first project registry and home base.**

A local-first UI over the project cards scattered across this machine: one
`project.yml` per project for identity, one `project.ui.yml` next to it for the
decisions made in the UI. The cards are the source of truth; this app is a view
over them.

## What it is, and what it is not

Atlas is **not project management software**. It has no tasks, schedules,
owners, deadlines, budgets or team chat, and it does not decide what work to do.

It is a **project registry** with a **review view**: which projects exist across
your drives and devices, which copies of each one are real, current or missing,
how projects relate, and what you have decided should happen next. A review mark
is a request an agent can carry out — rename, back up, consolidate, publish —
not a command Atlas executes on its own.

It is also the place you come back to when you need a project you have not
touched in a while: check which copy is current, then open it with its recorded
launch button.

Use it beside the tools that manage work. Those answer "what is left to do?";
Atlas answers "what do I have, and what should happen to it?"

## What you are looking at

The two test samples are **Project Atlas** itself and **Cat Toy** — a project
that exists as seven copies and four implementations. The dashboard shows every
card, its copies and their health; the detail panel is where you record which
copies exist, which project a card derives from, and what should happen next.

| Copies and identity | Review marks |
|---|---|
| ![copies](docs/screenshot.png) | ![review actions](docs/screenshot-actions.png) |

Adding a folder uses a real picker, not a text field:

![folder picker](docs/screenshot-add.png)

The dialog has two intents:

- **In the workspace** — the selected folder already belongs here, so the card
  is written inside it.
- **Import from a remote folder** — pick a folder on another drive, the phone
  or a mounted location. Atlas creates a local folder with the source's name in
  the workspace, writes a card, records the remote folder as the first copy, and
  puts an **import request** up for review. The local folder starts empty;
  the agent copies the files after you confirm, and the original is never moved
  or deleted.

A **What will happen** preview names the exact source, local folder and project
id before anything is created. The copy button works in both intents.

![import plan](docs/screenshot-import.png)

The card appears in Review with its source and destination recorded:

![created import card](docs/screenshot-import-created.png)

Multiple cards can be selected and turned into a merge request:

![merge selection](docs/screenshot-merge.png)

Paths have a small reveal button:

![open in file manager](docs/screenshot-reveal.png)

A consolidated project shows what was gathered and where it came from:

![bundled variants](docs/screenshot-bundled.png)

## Why a browser UI

The data is plain YAML and the server is a small JSON API, so the interface is
replaceable. A browser was chosen because it needs no packaging, runs from
`python3 app.py`, and can be reached from the phone over Meshnet the same way
the DSH GUI is. The trade-off is a second localhost port; if that becomes
annoying, a TUI or a GTK front-end can sit on the same API.

## Why

Projects on this machine exist in several copies, generations and families. The
registry needs to show **identity**, not folders: which copies exist, which are
missing, which project descends from which, and what should happen next. The UI
writes only the sidecar file, so hand-written metadata is never clobbered.

## Run

```bash
cd ~/Projects/project-atlas
python3 app.py                 # http://127.0.0.1:8765
python3 app.py --port 9000     # another port
```

## Review from chat

Type **`/atlas-review`** in the DSH composer. The workspace skill at
`~/Projects/.dsh/skills/atlas-review/SKILL.md` loads and works through the
review marks:

```bash
python3 ~/Projects/project-atlas/atlasctl review
```

The command prints each marked project, its copies and roles, consolidation
status, backup suggestions, and the `next` line. The agent then acts only on the
marks, asks about ambiguous ones, and writes the results back to
`project.ui.yml`.

```bash
./atlasctl review              # markdown brief
./atlasctl review --json       # machine-readable
./atlasctl review --project cat-toy
./atlasctl review --all
./atlasctl copies cat-toy      # why each copy is missing, and whether it is current
./atlasctl copies cat-toy --deep    # rsync dry run against the source copy
./atlasctl copies cat-toy --record  # store copies_audit, clear the cleanup mark
./atlasctl launch show cat-toy  # validate the card's launch button
./atlasctl state               # every card, one line each
./atlasctl libraries           # configured parts libraries
./atlasctl intake --path "<project folder>" --days 3 \
  --context "what you are working on"
```

The same brief is available from the UI's **Copy brief** button, but the CLI is
the stable interface for chat and scripts.

Only the Python standard library and PyYAML are needed. Roots are configured in
`config.json`; each root has a `label`, a `path`, and `writable`. Read-only
roots are indexed and linked, but only cards inside the writable workspace can
be edited. The optional `mirrors` list defines where whole project folders can
be backed up (for example `MyDrive/Projects`); those paths become the
suggestions shown in the review panel.

## GitHub

The top bar has a **GitHub** button. Paste a personal access token once and
Atlas keeps the account connected: the button shows `@login`, the project panel
shows the repository a project would go to, and the **Push allowed** mark adds
that repository to Review.

![GitHub panel](docs/screenshot-github.png)

Nothing is pushed by the UI. Like every other mark, `push_ok` is a request: the
agent runs the preflight, shows what would become public, and pushes only after
you confirm.

```bash
./atlasctl github status            # which account, which token file
./atlasctl github plan cat-toy      # files, size, secrets, target — no changes
./atlasctl github push cat-toy --yes
```

`plan` prints what would be committed, the branch and visibility, whether the
repository has to be created, and any credential-looking file. Exit status 1
means blocked. `push` initialises the repository if the folder has none, commits
everything not ignored, creates the GitHub repository through the API when the
card asks for it, pushes, records the result in `github.last_push`, and clears
`push_ok`. It also adds the repository URL to the card's `links` (kind
`github`), so the panel keeps a clickable link to the project.

The token is a classic token with the `repo` scope, or a fine-grained token with
*Contents: read and write* plus *Administration: write* if Atlas should create
repositories. It is stored in `~/.config/project-atlas/github.json` (override
with `github.auth_file` in `config.json` or `$ATLAS_GITHUB_AUTH`), mode 600,
never in a card, never in `.git/config`, and never in an API response — the UI
only ever sees the last four characters. If that directory is not writable the
server falls back to `<workspace>/.atlas-work/github.json` and says so in the
dialog.

The push refuses to run when a credential-looking file would be committed:
`.env`, `*.pem`, `*.key`, `id_rsa*`, `networks.json`, `mqtt_config.json`,
`ugit_token.py`, `secrets.*`, private-key blocks and GitHub/AWS token shapes.
Files listed in the project's own `.gitignore` are not staged, so the usual fix
is to ignore them, not to delete them. Password-like assignments are reported as
warnings instead, because tutorials and fixtures contain them.

Atlas's own card backups (`project.ui.yml.bak`, `*.bak`, `.atlas-*`) are added to
`.git/info/exclude` on each push, so they never enter a repository.

## Codeberg

The top bar also has a **Codeberg** button. Codeberg runs Forgejo, so Atlas
validates the token against `https://codeberg.org/api/v1/user` and shows the
account the same way it does GitHub. A project card also gets a **Codeberg**
push section next to GitHub, with its own repository, visibility, branch and
**Push allowed (Codeberg)** mark.

Create an access token under *Settings → Applications* at
[codeberg.org/user/settings/applications](https://codeberg.org/user/settings/applications)
and paste it into the dialog. If Codeberg asks for scopes, `read:user` is enough
to connect; add `write:repository` if Atlas should push or create repositories.
The token is stored in `~/.config/project-atlas/codeberg.json`
(override with `codeberg.auth_file` in `config.json` or `$ATLAS_CODEBERG_AUTH`),
mode 600, outside every project. The UI only ever sees the last four characters.

![Codeberg panel](docs/screenshot-codeberg.png)

```bash
./atlasctl codeberg status          # which account, which token file
./atlasctl codeberg connect         # validate and store a token
./atlasctl codeberg repos           # repositories the token can see
./atlasctl codeberg plan cat-toy    # files, size, secrets, target — no changes
./atlasctl codeberg push cat-toy --yes
```

The plan and push behave like GitHub's: `plan` reports what would be committed
and blocks on credential-looking files; `push` initialises the repository,
commits, creates the Codeberg repository when the card asks for it, pushes,
records the result in `codeberg.last_push`, and clears
`actions.codeberg_push_ok`. Like GitHub, it adds the repository URL to `links`
with kind `codeberg`.

## A copy on another device

Open Atlas from another device — a laptop, the phone over Meshnet — pick a card,
and its panel has **Copy to this device** under *On another device*. Nothing is
downloaded through the browser: Atlas makes the project a send-only folder in
the Syncthing daemon on this machine and offers it to the device you are
browsing from. Syncthing moves the bytes and keeps the copy current, so closing
the page changes nothing.

![copy to a device](docs/screenshot-sync.png)

The **Devices** list under *Roots* is the overview: click a device to filter the
grid to the projects shared with it, and the cards carry the same device count.

![devices and their projects](docs/screenshot-devices.png)

The device is recognised by its address: the daemon already knows which peer is
`192.0.2.58`, so the picker preselects the machine you are holding. Every paired
device is in the list too, and a browser on the PC itself picks one by hand.

One step happens on the device: Syncthing shows a folder offer and it needs one
**Accept** the first time. Turning on *Auto Accept* there — per device, in
Syncthing's advanced settings — makes every later share arrive with no
interaction at all.

- **send-only** — changes at the PC flow to the device; changes made on the
  device do not flow back, so a stray edit cannot damage the original.
- **ignored** — `node_modules`, `.venv*`, `__pycache__`, `*.pyc` and friends
  stay on the PC by default (`syncthing.ignore` overrides the list).
- **not in the card** — nothing is written into `project.ui.yml`; the daemon
  holds the share, so one removed outside Atlas simply disappears from the
  panel.
- **Stop sharing** deletes the folder from the daemon. The copy already on the
  device stays where it is and stops updating.

### A device that has nothing yet

The same section ends with **Download .tar.gz**: a streamed archive of the
project folder with one top-level directory, so `tar -xzf` drops a ready folder.
It skips `node_modules`, `.venv*`, `__pycache__`, `*.pyc` and the other things
that only make sense on the machine that built them, and it refuses anything
over `archive.max_gb` (4 GB by default) unless you add `?force=1` — a project
that large wants the share, not a browser.

```bash
curl -s http://192.0.2.187:8765/api/project/cat-toy/archive | tar -xz -C ~/Projects
```

### Bootstrapping a brand-new machine

1. Open Atlas from the new machine and download the **Project Atlas** card with
   **Download .tar.gz**. That is the only transfer that does not need Syncthing.
2. Unpack it and run the peer script — no sudo, it installs Syncthing 2.x under
   `$HOME` and supervises it with a systemd *user* unit:

   ```bash
   tar -xzf project-atlas.tar.gz -C ~/Projects
   ~/Projects/project-atlas/scripts/peer-setup.sh --atlas http://192.0.2.187:8765
   ```

3. The script reads the new machine's device ID, adds this PC as a device with
   **Auto Accept** on, sets the folder shares should land in, and announces
   itself to Atlas. The project panel then shows *"`<name>` wants to pair"* with
   a **Pair** button — one click, and the device joins the picker.

   The announce matters because of direction: a device can usually reach the
   Atlas port but not this machine's Syncthing port 22000, so Atlas records the
   address the device reported and dials outwards. Pairing by the printed device
   ID is also possible (`Pair by device ID` in the same panel) for a machine that
   cannot reach either port.

   ![pairing request](docs/screenshot-pair.png)

4. Share anything, including `project-atlas` itself: every later share lands
   without a tap because Auto Accept is already on. That is also how the code
   stays current on the new machine — edit `static/app.js` here and the peer has
   it seconds later.

The GUI address and API key are read from the daemon's own
`~/.local/state/syncthing/config.xml`; `syncthing.api_key`, `syncthing.gui` and
`syncthing.config_xml` in `config.json` override that. A daemon that is not
running is reported in the panel instead of failing the page. Sharing is a
config change on this machine, so it inherits the rest of Atlas's posture: no
login, LAN or Meshnet only — and so is the download route, which serves project
folders to anything on the LAN.

## Relaunch from the UI

The power button in the top bar replaces the running process with a fresh one,
so edits to `app.py`, `atlas/*.py` and `config.json` take effect without going
back to the terminal. The page shows a spinner, waits for the new process to
answer on the same port, and reloads itself.

The server answers the request first, then hands over:

- **systemd** — when Atlas runs inside a user unit (`INVOCATION_ID` is set and
  the cgroup names a `.service`), it runs `systemctl --user restart <unit>` and
  systemd starts the replacement. Nothing escapes the unit.
- **detached re-exec** — otherwise a small shell waits for the old pid to exit
  and then execs the original command line in its own session. It survives the
  terminal that started the old server and keeps logging to the same file.
- **blocked** — inside a sandbox whose PID 1 is not a supervisor (`bwrap` from a
  tool sandbox, a bare container), the replacement would be killed together with
  the namespace. Atlas refuses, says so in the UI, and asks you to start it from
  a terminal or a unit instead.

`server.relaunch` in `config.json` overrides that: `auto` (default), `always`
(skip the sandbox check) or `off` (hide the action). `server.log_file` pins the
log the replacement writes to; by default it reuses the file the current process
is logging to, then `<workspace>/.atlas-work/atlas-server.log`.

## Launch buttons

A card can carry one or more buttons that open or run the project. There is no
automatic detection and no button on cards that do not declare one: the field
is written after an agent inspects the project, from the **Launch button
requested** mark in *Review actions*.

The button lives under `launch:` in `project.ui.yml`; a hand-written `launch:`
in `project.yml` is read as a fallback. `atlasctl` is the only writer, and the
web UI never sends that block.

```yaml
launch:
  - label: Launch
    kind: command
    argv: [".venv/bin/python", "app.py"]
    cwd: .
    url: http://127.0.0.1:8000
    note: Starts the development server in the project's venv.
  - label: Preview parts in f3d
    kind: open
    app: f3d
    paths: [stls/bracket.stl, stls/lid.stl]
```

| `kind` | What the button does |
|---|---|
| `command` | Starts `argv` on the Atlas host in `cwd` (default: the project folder), detached. The browser opens `url` when one is set. |
| `open` | Opens `paths` with `app`. Without `app`, one file is opened with the desktop default handler. Use `app` for a slicer, SolidCraft, FreeCAD, f3d, … |
| `url` | Opens a URL in the browser that clicked the button. |

The same three kinds cover what an inspection usually finds: a Python project
with a venv gets `command`; a hardware project with an assembly gets `open` in
SolidCraft or the slicer; a set of STL parts that belong together gets `open`
with f3d or the slicer's plate window; a service already running gets `url`.
The agent picks the one that matches, probes the installed applications first,
and does not guess.

### Requesting a button

1. Open a card and tick **Launch button requested** under *Review actions*, then
   **Save review**. If you have a specific target, say so in the review note
   ("open it in SolidCraft", "start the venv app on port 8000").
2. Run **`/atlas-review`**. For one project, **`/atlas-launch`** loads the full
   playbook. The agent inspects the folder, the entry points and the installed
   apps; it writes one button (or a small set, when two views really matter),
   or none with an explanation.
3. The button appears under the project summary after **Rescan** (the page
   caches its scan). Clicking it runs the recorded recipe.

```bash
./atlasctl launch show cat-toy           # buttons, resolved command, problems
./atlasctl launch set cat-toy --file button.json
./atlasctl launch set cat-toy --button-json '{"kind":"url","url":"https://example.com"}'
./atlasctl launch clear cat-toy
```

`launch show` validates programs, paths and cwd and exits 1 on a broken button.
`launch set` validates before writing and clears `actions.launch`; `launch
clear` removes the sidecar block and clears the mark. The inspection playbook is
`~/Projects/.dsh/skills/atlas-launch/SKILL.md`.

### What it can and cannot do

- The button executes on the machine running Atlas, not on the phone that
  clicked it; a `url` button opens in the clicking browser.
- There is no shell. `argv` is a list and `cwd` must stay inside the project
  folder. Use a script in the project when a pipeline is genuinely needed.
- The web API does not accept a `launch` block. `atlasctl` (a local action by
  you or the agent) is the only writer, and the launch endpoint requires the
  `X-Atlas-Action: launch` header and only runs a button already on the card.
  That header stops a random web page from posting to Atlas; it is not
  authentication. Anyone who can reach the port can click the button, like
  every other action in Atlas.
- Output goes to `<workspace>/.atlas-work/launch/<project>.log`. A command that
  exits non-zero immediately reports its log tail instead of a silent failure.
- GUI buttons need a desktop session. When Atlas runs from a user service
  without `DISPLAY`/`WAYLAND_DISPLAY`/the session bus, `open` buttons say so.
- No built-in 3D or document viewer is included. `open` hands the files to the
  application you already use, including several files in one process.

## What it shows

- **Projects** — every `project.yml` found under the configured roots, merged
  with its `project.ui.yml`.
- **Copies** — each path with a role (`source`, `mirror`, `backup`, `variant`,
  `stale`), a state dot, file count, bytes and the newest content date. A copy
  that is not reachable says **why**: a hollow red dot means its volume is not
  mounted (the drive is unplugged), a filled one means the folder was not found
  on a volume that *is* mounted. A reachable copy also carries a freshness
  verdict against the source copy: `current`, `behind`, `folder newer` or
  `differs`, from file count, bytes and newest mtime. `atlasctl copies --deep`
  replaces that estimate with an rsync dry run. The card summarises the
  decision: `1 source · 4 variants · 2 stale · 1 offline`, not just "7 copies".
- **Links** — typed edges: `related`, `template`, `derived_from`,
  `duplicate_of`, `supersedes`, `eda`, `cad`, `firmware`, `docs`, `library`.
  Targets may point at a card, a library, or an external identifier.
- **Presentation** — the detail panel has **Overview** and **Presentation**
  tabs under the project header. Presentation renders the project's own
  `README.md` — headings, tables, code blocks, task lists, diagrams and images
  — together with a metric strip and a copy map built from the card. Images
  are read only from inside the project folder. The tab does not repeat the
  project header or launch controls. The `presentation` review mark asks the
  agent to add or update `README.md` as a deliberate presentation page with
  structure, visuals and diagrams; it is a request, so the agent still shows
  its plan first.
- **Consolidation and cleanup** — `consolidate` asks the agent to copy every
  variant into `variants/<slug>/` inside the project folder. Originals are never
  moved or deleted; the result is recorded under `consolidation` with the source
  path, file count and status of each variant. `cleanup` asks it to audit the
  copies afterwards — which volume is offline, which copy is behind the source,
  which one duplicates a gathered variant — then fix the copy roles and record
  `copies_audit`. Nothing is deleted either way.
- **Backup suggestions** — mirrors configured in `config.json` produce
  suggestions such as `MyDrive/Projects/cat-toy`. They only fill the field when
  you click one; nothing is copied automatically.
- **Review marks** — `rename_ok`, `publish_ok`, `archive_ok`, `consolidate`,
  `cleanup`, `analyze`, `launch`, `import_ok`, `backup_to`, `push_ok`,
  `codeberg_push_ok`, `presentation`, plus a free-text
  review note. They are **requests, not commands**: unchecked means do nothing,
  and the agent proposes a plan before acting. `analyze` asks the agent to read
  the code, filenames and file types and improve the card's summary, role,
  family, tags and variant notes. `launch` asks it to inspect how the project
  opens or runs and add a matching button (see *Launch buttons*).
  `import_ok` asks it to copy `import.from` into
  the local folder. `cleanup` asks it to reconcile the copies after gathering
  (`atlasctl copies <id> --deep --record`). `push_ok` asks it to publish the
  folder to the GitHub repository set in the card's `github` block;
  `codeberg_push_ok` does the same for the `codeberg` block.
- **Launch buttons** — a card with a `launch` block shows its buttons under the
  project summary and an **open** flag in its grid card. The label, kind and
  exact command are in the button tooltip and in *Review actions*, so the
  action is visible before a click. A card without a block shows nothing;
  nothing is guessed from the file type.
- **Import requests** — a card created for a folder outside the workspace keeps
  that folder as its source and an `import` block. `import_ok` flags it for
  review; `/atlas-review` copies the source into the local folder without
  overwriting the cards and records the result. The toggle can be cleared after
  the import, exactly like the other marks.
- **Devices** — under *Roots* in the bottom-left sidebar, every paired Syncthing
  device is listed with a connection dot and the number of projects shared with
  it. Click a device to filter the cards to exactly those projects; each shared
  card also carries a device-count badge, so a synced project is visible without
  opening it. The section stays in place when the daemon is down.
- **Multiple selection** — shift-click selects a range, Ctrl/⌘-click toggles
  individual cards. The selection panel lets you choose the target project and
  record a merge request: the target gets a `merge` block, each member gets
  `merge_into: <target>`. No files move; `/atlas-review` plans the merge.
- **Open in file manager** — the small folder icon next to a project path or a
  copy path opens that folder in the desktop file manager. It goes through the
  D-Bus `FileManager1` interface, so it works even when the server runs in a
  sandbox without an X11 socket.

The **Copy brief** button in the review view produces a markdown summary you
can hand to the agent.

## Files

```
project-atlas/
├── app.py               # web entry point
├── atlasctl             # CLI: review, state, intake, launch, github, codeberg
├── config.json          # roots, mirrors, port, scan depth, forge defaults
├── atlas/
│   ├── store.py         # scanning, merging, atomic YAML writes
│   ├── intake.py        # downloads triage, archive inspection, libraries
│   ├── github.py        # token store, API client, preflight, push
│   ├── codeberg.py      # Codeberg account, repository lookup and creation
│   ├── launch.py        # card-declared buttons: validate, resolve, execute
│   ├── sync.py          # Syncthing share: copy a project to another device
│   ├── export.py        # tar.gz streaming behind the Download button
│   └── server.py        # JSON API + static files
├── scripts/peer-setup.sh # make a new machine a sync peer (no root)
├── static/              # index.html, style.css, app.js, favicon
├── tests/test_store.py  # card lifecycle tests
├── tests/test_github.py # auth store, plan, secret scan, push
├── tests/test_codeberg.py # token store, API client, repositories, Codeberg push
├── tests/test_launch.py # launch schema, resolution, execution, card writes
├── tests/test_sync.py   # device detection, share, pairing, peer state
├── tests/test_export.py # archive contents and chunked streaming
├── project.yml          # this project's identity card
└── project.ui.yml       # this project's UI state
```

## Downloads intake

**`/atlas-intake`** triages what landed in `~/Downloads` while you were working
on a project. It reads the project folder, archive contents (including
SolidCraft `.sc` documents), configured libraries, and the context you give it,
then groups the downloads:

```bash
./atlasctl intake \
  --path "~/Projects/3D Printer/Chiron" \
  --days 2 \
  --context "baseplate for the 3D printer, 120mm fan mount, Manta M8P"
```

- **Project-specific** — matches a distinctive project token (`chiron`,
  `m8p`, `manta`) and is proposed for `<project>/reference/`.
- **Library candidate** — a reusable part type (fan, PSU, board, motor) with no
  project identity; proposed for `_library/<category>/<size>/`.
- **Already present** — exact content embedded in a project archive, same
  name/size, or an archive whose extracted folder already exists.
- **Needs a look** — recent CAD with no clear signal.

It is read-only and never moves or deletes a download. The agent copies after
confirmation, checks for credentials, and may add a `library` link to the
project's `project.ui.yml`:

```yaml
links:
  - kind: library
    target: workspace-library
    note: "120mm fan reference models"
```

Libraries live in `config.json`:

```json
"libraries": [
  { "name": "workspace-library", "path": "~/Projects/_library", "writable": true },
  { "name": "3d-model-library", "path": "…/MyDrive/Projects/3D Model Library", "writable": false }
]
```

## Card contract

`project.yml` is written by a human or an agent. `project.ui.yml` is written by
this app. On every save the previous UI file is kept as `project.ui.yml.bak`, and
writes are atomic. Unknown keys in either file are preserved.

```yaml
# project.yml — identity
id: cat-toy
name: Cat Toy
summary: One line.
role: hardware
family: cat-toy
tags: [micropython, esp32]
next: "Pick the canonical generation."
updated: 2026-11-22
notes: |
  Prose, observations, history.
```

```yaml
# project.ui.yml — decisions
version: 1
actions:
  rename_ok: true
  publish_ok: false
  archive_ok: false
  consolidate: false
  analyze: false
  launch: false
  import_ok: false
  backup_to: /run/media/…/MyDrive/Projects/cat-toy
review: "What the agent should do next."
copies:
  - path: /run/media/…/CatToy
    role: source
    note: "8 files, flat MicroPython era"
links:
  - kind: template
    target: smart-iot-template
    note: "The framework it descends from"
import:
  requested_at: 2026-12-05
  from: /run/media/…/MyDrive/Projects/CatToy
  to: ~/Projects/cat-toy
  status: requested
  completed_at: ''
  files: 0
  note: ""
consolidation:
  completed_at: 2026-11-22
  items:
    - slug: micropython-flat
      from: /run/media/…/CatToy
      to: variants/micropython-flat
      files: 8
      status: copied
merge:
  requested_at: 2026-11-22
  target: cat-toy
  members: [cat-toy-v2]
  note: "One project, two generations"
launch:
  - label: Open in SolidCraft
    kind: open
    app: ~/apps/launch_scripts/solidcraft.sh
    paths: [chassis.sc]
    note: Opens the editable assembly, not just the exports.
github:
  repo: ninicksicard/cat-toy
  visibility: private
  branch: main
  create: true
  last_push:
    at: 2026-11-30T09:14:02
    commit: e2664d7155c277f072fd12705f8d3fdc1868f06d
    url: https://github.com/ninicksicard/cat-toy
    branch: main
    files: 42
    bytes: 380112
updated: 2026-11-22
```

A member card only carries `merge_into: cat-toy` until the merge is executed.
`actions.push_ok` is the request for the `github` block;
`actions.codeberg_push_ok` is the request for the `codeberg` block. Each block
is the destination and, after a push, the record. All of it lives in
`project.ui.yml`; no secret is ever written there.

`actions.launch` is the request for a `launch` block. `atlasctl launch set`
writes the block, validates it against the project folder and clears the mark;
the block is validated again when the button runs. The same block may be
hand-written in `project.yml` as a fallback; the sidecar wins when both exist.

An imported card always carries an `import` block. `status` starts as
`requested` when the import was asked for, or `offered` when only the card was.
The agent records `completed_at` and `files` and clears `actions.import_ok`
after the copy; the source path is never edited or removed.

## API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/state` | All projects, roots, stats, GitHub/Codeberg connections |
| `GET` | `/api/project/<id>` | One merged project |
| `GET` | `/api/project/<id>/git` | Local ahead/behind state of the folder against its upstream |
| `GET` | `/api/project/<id>/presentation` | Project README text and metadata for the Presentation tab |
| `GET` | `/api/project/<id>/asset?path=<image>` | An image inside the project folder, for the README renderer |
| `GET` | `/api/browse?path=<dir>&hidden=0` | Folder picker listings |
| `GET` | `/api/discover?root=<label>&depth=2` | Shallow scan of a root |
| `POST` | `/api/add` | Create a card for a folder; `folder` names the local folder, `import_ok` records the import request |
| `PUT` | `/api/project/<id>` | Save the UI sidecar |
| `POST` | `/api/merge` | Record a merge request across cards |
| `POST` | `/api/reveal` | Open a folder in the file manager |
| `POST` | `/api/project/<id>/launch` | Run one recorded button; requires `X-Atlas-Action: launch` |
| `POST` | `/api/rescan` | Drop the scan cache |
| `POST` | `/api/relaunch` | Replace the server process; answers before it exits |
| `GET` | `/api/health` | Liveness plus the boot id the relaunch poll compares |
| `GET` | `/api/github` | Connection status (never the token) |
| `GET` | `/api/github/repos` | Repositories the token can see |
| `POST` | `/api/github/connect` | Validate a token and store it |
| `POST` | `/api/github/disconnect` | Delete the stored token |
| `POST` | `/api/github/plan` | Preflight a push without touching anything |
| `GET` | `/api/codeberg` | Codeberg connection status (never the token) |
| `GET` | `/api/codeberg/repos` | Repositories the Codeberg token can see |
| `POST` | `/api/codeberg/connect` | Validate a Codeberg token and store it |
| `POST` | `/api/codeberg/disconnect` | Delete the stored Codeberg token |
| `POST` | `/api/codeberg/plan` | Preflight a Codeberg push without touching anything |

There is deliberately no push endpoint: the web UI records intent, the CLI acts.
The same is true of launch buttons: the API runs a button that is already on the
card, but only `atlasctl launch` can write one.

## Tests

```bash
python3 -m unittest discover -s tests -t . -v
```

## Known limits

- The UI cannot edit `project.yml` (by design); identity changes go through the
  agent or an editor.
- A card on a read-only root is visible but not editable. Add a card in the
  workspace and point its copies at the read-only folder.
- Scan depth is a blunt instrument; nested project layouts deeper than four
  levels need a card nearer the root or a deeper config.
- Consolidation is planned and executed by the agent from the mark; it is not a
  one-click copy button, and it is not idempotent yet.
- An import is a request too: the UI creates the local folder and the card, and
  the agent performs the copy. An offline drive or phone leaves the request
  pending rather than failing the add.
- Mirror suggestions are per project. A workspace-wide "mirror everything I
  gather" pass is not implemented.
- The `/atlas-review` and `/atlas-launch` skills are workspace-scoped
  (`~/Projects/.dsh/skills`). A session opened inside a subproject that has its
  own `.git` will not see them unless they are also placed in that project or
  in `~/.dsh/skills`.
- A push commits every file that is not ignored, including the two card files.
  Since the push record is written into `project.ui.yml` afterwards, that one
  file stays modified until the next push; no separate commit is created for it.
- The UI caches its scan. After the agent pushes (or edits any card), press
  **Rescan** to see the new state.
- A push never force-pushes, never deletes a remote branch and never repoints an
  `origin` that already points somewhere other than the chosen repository.
- The ahead/behind badge compares `HEAD` with the remote-tracking ref left by the
  last fetch or push. It never contacts the forge by itself; run `git fetch` in
  the project when a fresh comparison matters.
- Connecting an account stores a token with the scopes you chose; Atlas has no
  way to request narrower ones, and disconnecting only forgets it locally — revoke
  it on GitHub or Codeberg as well if it may have been exposed.
- A project can publish to GitHub, Codeberg, or both. Each destination has its
  own block (`github`, `codeberg`) and its own review mark (`push_ok`,
  `codeberg_push_ok`); the agent runs `atlasctl github|codeberg plan` and
  `push` for the mark that is set.
- No authentication. Bind to loopback only. With the default `0.0.0.0` host,
  anyone on the mesh can read the registry, the connected account name and the
  review marks, and can mark things for review; they cannot read the token, and
  a push still needs the agent and a person to agree on it.
- A launch button runs a fixed command on this host, not in a sandbox. There is
  no built-in 3D or document viewer: `open` hands the files to an installed
  application. Any peer that can reach the port can trigger a button, like the
  other actions; bind to loopback if that matters.
- Anyone who can reach the port can also press **Relaunch** (a few seconds of
  downtime, no data loss). Set `server.relaunch` to `"off"` if that matters on
  your network.
