# Uplink

A small REST server that runs on the host so the `judy` container can act on
it without the Docker socket or a shell. Every action is a fixed, named route.
There is no generic "run this command" endpoint.

Agents calling Uplink from a container should start with [skills.md](skills.md).

## Uplink and agent-base

Uplink is the host side of a setup built with
[agent-base](https://github.com/karshosphere/agent-base). agent-base gives each
project its own Claude Code container; Uplink lets the agents in those containers
look after the host and each other without being handed Docker or a shell. The
two are separate tools, but the dependency runs one way: agent-base works
without Uplink, while most of Uplink assumes the layout agent-base and its
`devenv` command leave behind.

| Part of Uplink | Needs agent-base |
| --- | --- |
| `/health`, `/system/*` | no |
| listing containers | no |
| starting, stopping and restarting containers | yes: only containers whose compose project lives in `envs_dir` |
| `/projects` and its actions | yes |
| creating projects, `/characters` | yes |

What Uplink relies on, and has to follow if agent-base changes it:

- every project is a folder directly inside `projects_dir`, and its compose file,
  `.env` and `.copier-answers.yml` live in `envs_dir/<slug>`, out of every
  container's reach;
- the slug is the folder name in lower case, with every run of characters other
  than letters, digits, `_` and `-` turned into a single `-`;
- the `.env` gives `PROJECT_ROOT`, `PROJECT_SLUG`, which names the container, and
  `CHARACTER`, the name the agent goes by;
- the template's questions, such as `fork_url` and `character`, and its rule for
  character names;
- the project's soul at `.shard/soul.md`;
- the folders every compose file mounts from `~/.local/blackice`, `claude`,
  `claude-managed` and `configs/vim`, which `up` makes before starting a container;
- the container mounts the project at the same path as on the host and has
  `claude` installed, so remote control can run in it.

Nothing in agent-base refers to Uplink. A host without Uplink runs its projects
with `devenv` by hand; Uplink adds a fixed, audited way for the agents to do the
same few things themselves.

[![Copier](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/copier-org/copier/master/img/badge/badge-grayscale-inverted-border-orange.json)](https://github.com/karshosphere/template-python)

## How it is reached

Uplink listens on a Unix socket, not TCP:

```
~/.local/state/uplink/uplink.sock   (mode 0660)
```

Every route except `/health` needs `Authorization: Bearer <token>`. The token is
in `~/.config/uplink/token`, and `install.sh` writes a copy to
`~/.config/uplink/judy.env` as `UPLINK_TOKEN` for the container's env file.

```sh
curl --unix-socket ~/.local/state/uplink/uplink.sock \
     -H "Authorization: Bearer $UPLINK_TOKEN" \
     http://uplink/health
```

Errors always come back as `{"error": "<code>", "detail": "<text>"}`. Anything
unexpected is `500 internal_error`, with the traceback in the journal.

## Routes

| Method | Path      | Returns                                                                  |
| ------ | --------- | ------------------------------------------------------------------------ |
| GET    | `/health` | `{"ok": true, "version": "…"}`, the release version, no auth needed |

### System (read only)

| Method | Path             | Returns                                               |
| ------ | ---------------- | ----------------------------------------------------- |
| GET    | `/system/stats`  | everything below in one call                          |
| GET    | `/system/temps`  | sensor readings per chip: label, current, high, critical |
| GET    | `/system/memory` | RAM and swap: total, used, available or free, percent |
| GET    | `/system/cpu`    | core count, overall and per-core usage, load averages |
| GET    | `/system/disk`   | usage for each mount in `disk_mounts`                 |
| GET    | `/system/uptime` | boot time and uptime in seconds                       |

Sizes are in bytes and temperatures in degrees Celsius. CPU usage is sampled
over 0.2 seconds, so `/system/cpu` and `/system/stats` take that long to answer.

### Containers

| Method | Path                         | Does                                              |
| ------ | ---------------------------- | ------------------------------------------------- |
| GET    | `/containers`                | list all: name, image, state, status, project, controllable |
| GET    | `/containers/{name}`         | one container's state, health, timings and project |
| POST   | `/containers/{name}/start`   | start a stopped container                         |
| POST   | `/containers/{name}/stop`    | stop a running container (10 second grace period) |
| POST   | `/containers/{name}/restart` | restart                                           |

Listing covers every container on the host. Start, stop and restart only touch
a container that devenv started for a project: compose labels it with the folder
it ran from (`com.docker.compose.project.working_dir`), and that must be the
project's folder in `envs_dir`. Anything else gets `403 not_a_project`.
Containers named in `protected` (by default `judy`), and every container
belonging to a project in `protected_projects` (by default `Judy`, matched in any letter case),
get `403 protected`, so Judy cannot stop itself. So does every container of a project
with a container in `protected`, as that project is protected too (see below). Both checks use the name Docker reports, so
addressing a container by ID does not get round them.

### Projects

| Method | Path                  | Does                                                  |
| ------ | --------------------- | ----------------------------------------------------- |
| GET    | `/projects`           | folders in `projects_dir` that devenv set up, and their containers |
| POST   | `/projects/{name}/up` | start the project's container, building it if needed |
| POST   | `/projects/{name}/down` | stop the project's container, without removing it   |
| POST   | `/projects/{name}/restart` | restart the container, then start Claude remote control in it |
| POST   | `/projects/{name}/ensure-running` | start the container only if it is not running, then remote control unless it already runs |
| POST   | `/projects/{name}/trust` | mark the project's folder as trusted in Claude Code |
| POST   | `/projects`           | create a project from agent-base, as a job; answers `202` |
| GET    | `/jobs/{id}`          | a creation job's state, step and output              |
| GET    | `/characters`         | each project and the character it plays              |

Projects are set up by devenv, from [agent-base](https://github.com/karshosphere/agent-base).
A project name must match `^[A-Za-z0-9][A-Za-z0-9._-]*$` and be a real folder
directly inside `projects_dir` (not a symlink). Its compose file must be at
`envs_dir/<slug>/compose.yaml`, where the slug is the folder name in lower case,
as devenv names it, and the `.env` beside it must give that folder as
`PROJECT_ROOT`. Anything else is refused before Docker is touched.
Projects in `protected_projects`, and projects any of whose containers are in
`protected`, are listed, marked `"protected": true`, but `up`, `down`, `restart`
and `ensure-running` on them get `403 protected`. Protecting a container
therefore holds whether it is reached through `/containers` or through its
project.

Uplink does what agent-base's `devenv.sh` would, without needing it on the host. `up`,
`down` and `restart` run `docker compose up -d`, `stop` and `restart` against the
project's compose file in `envs_dir`, leaving out any `PROJECT_ROOT`,
`PROJECT_SLUG`, `CHARACTER` or `CHARACTER_SLUG` in Uplink's own environment so the
project's `.env` decides them. Before starting a container, `up` makes the folders
every compose file mounts, `~/.local/blackice/claude`, `claude-managed` and
`configs/vim`, since Docker would otherwise make them owned by root, and writes
`claude-managed/managed-settings.json` if there is none. It answers
`500 setup_failed` when it cannot.

`restart` and `ensure-running` start Claude remote control in the project's
container once it is up: `claude remote-control --permission-mode auto`, named
after the project's character, or its container when it has none. It resumes the
last session with `--continue`, and starts a new one when there is nothing to
resume. It runs as its own systemd user
unit, `uplink-remote-<slug>`, so the session outlives a restart of Uplink, and its
output is in `journalctl --user -u uplink-remote-<slug>`. `restart` stops that
unit before restarting the container, and reports `remote` as failed without
starting a new session if it will not stop; `ensure-running` leaves a running one alone.
Both need `systemctl` and `systemd-run` on the host, and answer
`503 systemd_unavailable` without touching the project when either is missing.

### Creating projects

`POST /projects` takes `{"name": "<folder>", "fork": "<owner>/<repo>", "character": "<name>"}`,
or `repo` in place of `fork` for a repository that is not a fork, or `upstream`
for any other GitHub repository, which Uplink forks first. It answers
`202` with a job, and `GET /jobs/{id}` follows it through its steps: `fork`, only
for `upstream`, forks the repository with the host's `gh` login, `init`
runs `copier copy` to render the project from `template` and clone the repository
as `main/`, `env` moves the compose file, `.env` and `.copier-answers.yml` into
`envs_dir` and commits them to the git repository there, which it creates on first
use, `soul` puts the soul in place, `commit` commits it, and `trust` marks the
project's folder as trusted in Claude Code's shared
`~/.local/blackice/claude/.claude.json`, so `ensure-running` can start its session
without anyone answering the trust prompt on the host. The job is `queued`,
`running`, `done` or `failed`, and a failed job names the step it stopped at and
leaves what it made in place. The new container is left stopped.

A fork is named `fork_prefix` followed by the repository's name, under whichever
account `gh` is logged in as: with the default prefix, `someone/thing` becomes
`<login>/agent-thing`. The job fails rather than reuse a fork: when a repository by
that name already exists, since another project may be working in it, and when the
account already has a fork of that repository under another name, which GitHub
would return instead. If GitHub has not made the fork's commits available after
about three minutes, the job says so in its output and tries to clone it anyway.
The job's `repo` names the repository that was cloned.

Before a job is queued, the request is refused when:

- the `fork` or `repo` owner is not in `allowed_repo_owners` (`403 owner_not_allowed`),
- the `upstream` owner is not in `allowed_upstream_owners`, which is `["*"]`, any
  owner, by default, and `[]` to turn `upstream` off (`403 owner_not_allowed`),
- `upstream` is given and `gh_command` cannot be found (`503 gh_unavailable`),
- the name already exists in `projects_dir` or `envs_dir` (`409 already_exists`),
- another project already plays that character, as recorded in its `.env` by
  devenv (`409 character_taken`), or
- there is no soul at `soul_dir/<name>_soul.md`, or it is a symlink, not a
  regular file, over 64 KiB or not UTF-8 (`404 soul_not_found`, `400 invalid_soul`).

The soul is read once, when the request arrives, and never through a symlink: the
soul folder belongs to an agent, which could otherwise point it at a secret.
Uplink builds every argument to `copier copy` itself, from its own settings, so a
request cannot choose the template, the mounts or the capabilities of the new
container. The compose file moves to `envs_dir` before anything starts, out of the
project's reach, as for any project devenv makes. Creations run one at a time, and
jobs are kept in memory, so a restart of Uplink forgets them.

The trust prompt is a real safeguard, so only creation and
`POST /projects/{name}/trust` answer it; `up`, `restart` and `ensure-running`
never trust a folder. The trust route is for projects made before creation
trusted them, or whose entry was lost. It is refused for protected projects,
waits its turn behind other actions on the project, is recorded in the audit
log, and answers `"changed": false` without writing anything when the folder is
already trusted. A file it cannot read or write gives `500 trust_failed` and is
left as it was. `restart` and `ensure-running` read the file before starting
remote control, and when the folder is not trusted they start nothing and
answer `"status": "untrusted"` in `remote`, since the session would only wait on
the prompt; a file they cannot read gives `"status": "failed"` instead. `restart`
stops the old session first, so restarting an untrusted project leaves it with
none. `GET /projects` reports `trusted` for each project, or `null` when the file
cannot be read. The trust step changes only
the new project's `hasTrustDialogAccepted`, keeps every other key, saves the
previous file as `.claude.json.uplink-backup` and creates the file when it is
missing. It writes through a temporary file and a rename, and tries once more if
a running session changed the file in the meantime. The folder is the one
agent-base's compose file mounts into every container, so it is not a setting,
and the file and its backup are never read or written through a symlink. A file that is not valid JSON, or cannot be read, fails the job at
`trust` and is left as it was.

`GET /characters` lists each project with the character devenv recorded for it,
or `null` when it has none.

Judy lives in `~/Blackwall/Judy/` like any other project. devenv keeps every
compose file in `envs_dir`, which no container mounts, so nothing that can reach
Uplink can change what `up` runs. That matters because `docker compose up` on a
hostile compose file would amount to root on the host. `up` does rebuild a project's
image from its `.shard/Dockerfile`, which that project's agent can edit, but the
compose file still decides the mounts and drops every capability.

`up` and `down` run synchronously, so `up` can take minutes while it builds.
The response carries the command, its exit code and the last 64 KiB of stdout
and stderr. A run longer than `command_timeout_seconds` is killed and comes back
with `"timed_out": true`. Only one action runs per project at a time; a second
gets `409 busy`.

## Install

On the host, as your own user (never root), with [uv](https://docs.astral.sh/uv/)
installed and your user in the `docker` group:

```sh
make start        # runs deploy/install.sh
```

It creates the config and state directories, generates a token if there is none,
installs Uplink into `~/.local/bin` and enables the `uplink` systemd user
service. uv picks the Python version that `pyproject.toml` requires and
downloads it if the host does not have it. After pulling changes, run
`make restart`. To keep the service running while you are logged out:

```sh
loginctl enable-linger "$USER"
```

To stop the service, or to install the current code and start it again:

```sh
make stop
make restart      # stops it if it is running, then runs deploy/install.sh
```

If the install fails, `make restart` starts the service again and
exits with an error, so Uplink is not left stopped.

## Config

`~/.config/uplink/config.toml`, or the file named in `UPLINK_CONFIG`. Every key
is optional; unknown keys stop the service from starting. Without the default
file Uplink runs on the defaults, but a file named in `UPLINK_CONFIG` that does
not exist stops it from starting.

```toml
projects_dir = "~/Blackwall"
envs_dir     = "~/.local/blackice/devenv"
soul_dir     = "~/Blackwall/Judy/flush"
allowed_repo_owners = ["karshPrime"]
allowed_upstream_owners = ["*"]
socket_path  = "~/.local/state/uplink/uplink.sock"
token_file   = "~/.config/uplink/token"
audit_log    = "~/.local/state/uplink/audit.log"
protected    = ["judy"]
protected_projects = ["Judy"]
disk_mounts  = ["/", "/home"]
command_timeout_seconds = 900
copier_command = "copier"
template     = "gh:karshosphere/agent-base"
gh_command   = "gh"
fork_prefix  = "agent-"
```

`copier_command` and `gh_command` are looked up on the service's `PATH`, which
under systemd is short. If either lives somewhere like `~/.local/bin`, as
`uv tool install copier` leaves it, give its full path, as in
`copier_command = "/home/<you>/.local/bin/copier"`. `docker` and `git` must be on
that `PATH` too. `gh` must be logged in for the service's user; forks go to that
account. `template` is what new projects are rendered from, and only the host
sets it. `d_command`, from releases that ran `devenv.sh`, is ignored.
`fork_prefix` may hold only letters, digits, `.`, `_` and `-`, and can be empty.

## Audit log

Every request is appended to `~/.local/state/uplink/audit.log` as one JSON
line with its time, method, path, status and duration. The same lines go to
stdout, so `journalctl --user -u uplink` has them too.

## Smoke test

After installing on the host:

```sh
sock=~/.local/state/uplink/uplink.sock
token=$(cat ~/.config/uplink/token)

systemctl --user status uplink
stat -c '%a' "$sock"                                    # 660
curl -s --unix-socket "$sock" http://uplink/health      # {"ok":true,...}
curl -s --unix-socket "$sock" http://uplink/nowhere \
     -H "Authorization: Bearer $token"                  # {"error":"not_found",...}
curl -s --unix-socket "$sock" http://uplink/system/stats # {"error":"unauthorised",...}
curl -s --unix-socket "$sock" http://uplink/system/stats \
     -H "Authorization: Bearer $token"                  # temps, memory, cpu, disk, uptime
curl -s --unix-socket "$sock" http://uplink/containers \
     -H "Authorization: Bearer $token"                  # every container on the host
curl -s --unix-socket "$sock" -X POST http://uplink/containers/judy/stop \
     -H "Authorization: Bearer $token"                  # {"error":"protected",...}
curl -s --unix-socket "$sock" http://uplink/projects \
     -H "Authorization: Bearer $token"                  # every project devenv set up
curl -s --unix-socket "$sock" -X POST http://uplink/projects/uplink/up \
     -H "Authorization: Bearer $token"                  # exit code and output of docker compose up
tail -n 2 ~/.local/state/uplink/audit.log
```

## Development

```sh
make build            # install the locked dependencies
make test
make format           # format in place
make format-dry-run   # list files that need formatting
```

The tests use fakes in place of Docker, psutil and subprocess, so they run in a
container with no Docker socket.

The package version comes from the release tags through setuptools-scm, so there is nothing to bump. In CI it is the version being released; locally it is worked out from `git describe`, which gives a development version such as `0.0.1.dev1+g1234abc` before the first tag, or `0.0.0` without git.



## Copier Update

The project uses [Copier](https://copier.readthedocs.io/en/stable/) to manage its template. When the template is updated, the project can be easily brought up to date by running the following command from the project root:

```bash
$ copier update --defaults --answers-file .copier-py-answers.yml
```
When the `--defaults` option is used, copier update skips all previously answered questions and prompts only for newly introduced ones.

