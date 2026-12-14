---
name: uplink
description: Use Uplink to read the host machine's vitals (temperatures, CPU, memory, disk, uptime) and to list, start, stop and restart project containers or bring whole projects up and down. Use it whenever a task needs to know or change something on the host from inside a container.
---

# Uplink

Uplink is a small REST service on the host. It is the only way for an agent in a
container to see or act on the host machine. It has no shell and no generic
"run this command" route: every action is a fixed, named route, and anything not
listed here cannot be done through it.

Every request is written to the host's audit log, including refused ones.

## Connecting

Uplink listens on a Unix socket, not on a TCP port:

```
~/.local/state/uplink/uplink.sock
```

Every route except `/health` needs the bearer token from the `UPLINK_TOKEN`
environment variable. The host name in the URL is ignored; use `http://uplink`.

A small helper keeps the calls short:

```sh
uplink() {
    method=$1; path=$2; shift 2
    curl -sS --unix-socket ~/.local/state/uplink/uplink.sock \
         -X "$method" \
         -H "Authorization: Bearer $UPLINK_TOKEN" \
         "$@" "http://uplink$path"
}

uplink GET /health
```

Responses are JSON. Errors always have the same shape, with a non-2xx status:

```json
{"error": "protected", "detail": "judy is protected"}
```

Read `error` to decide what to do; `detail` is for people.

## Reading the host's vitals

All of these are read-only and safe to call at any time.

| Call | Returns |
| --- | --- |
| `GET /health` | `{"ok": true, "version": "..."}`; needs no token |
| `GET /system/stats` | everything below in one response, keyed `temps`, `memory`, `cpu`, `disk`, `uptime` |
| `GET /system/temps` | `{"sensors": {chip: [{"label", "current", "high", "critical"}]}}` |
| `GET /system/memory` | `{"ram": {"total", "used", "available", "percent"}, "swap": {"total", "used", "free", "percent"}}` |
| `GET /system/cpu` | `{"count", "percent", "per_core": [...], "load_average": {"1m", "5m", "15m"}}` |
| `GET /system/disk` | `{"mounts": [{"mount", "total", "used", "free", "percent"}]}` |
| `GET /system/uptime` | `{"boot_time", "uptime_seconds"}` |

- Sizes are in bytes, temperatures in degrees Celsius, percentages from 0 to 100.
- `/system/cpu` and `/system/stats` sample the CPU for 0.2 seconds before answering.
- `sensors` is empty on hosts where temperatures cannot be read; that is not an error.
- A disk mount that cannot be read comes back as `{"mount": "...", "error": "..."}`
  rather than failing the whole call.

Prefer one `GET /system/stats` over several separate calls when you need more
than one reading.

## Containers

| Call | Does |
| --- | --- |
| `GET /containers` | lists every container on the host: `name`, `image`, `state`, `status`, `project`, `controllable` |
| `GET /containers/{name}` | one container: `name`, `id`, `image`, `state`, `health`, `started_at`, `finished_at`, `exit_code`, `restart_count`, `project`, `controllable` |
| `POST /containers/{name}/start` | starts it, then returns the same fields as `GET /containers/{name}` |
| `POST /containers/{name}/stop` | stops it with a 10 second grace period, then returns its fields |
| `POST /containers/{name}/restart` | restarts it with the same grace period, then returns its fields |

You can look at every container, but you can only start, stop or restart one
whose `controllable` is `true`. That means:

- it belongs to a project folder in `~/Blackwall`, and
- it is not protected. The `judy` container, and every container in the `Judy`
  project, are protected so that Judy cannot stop itself. Every container in a
  project with a protected container is protected too, as the project is.

Check `controllable` before acting. Addressing a container by its ID instead of
its name does not get round either rule; Uplink checks the real name.

## Projects

A project is a folder directly inside `~/Blackwall` that devenv set up. Its
compose file lives on the host, out of every container's reach.

| Call | Does |
| --- | --- |
| `GET /projects` | lists projects: `name`, `path`, `protected`, `trusted` (`null` when Uplink cannot read Claude Code's state), and `containers` (each with `name`, `state`, `status`) |
| `POST /projects/{name}/up` | starts the project's container, building its image if needed |
| `POST /projects/{name}/down` | stops the project's container, without removing it |
| `POST /projects/{name}/restart` | restarts the project's container, then starts Claude remote control in it |
| `POST /projects/{name}/ensure-running` | brings the project up if it is not running, and starts remote control unless it already runs |
| `POST /projects/{name}/trust` | marks the project's folder as trusted in Claude Code, so remote control can start in it |
| `POST /projects` | creates a new project, as a job; see below |
| `GET /jobs/{id}` | how a creation job is going |
| `GET /characters` | each project and the character it plays |

`up` and `down` answer only when the command finishes, which can take several
minutes while images build. Give the request a long timeout, longer than the
host's limit, which is 15 minutes by default:

```sh
uplink POST /projects/blog/up --max-time 960
```

The response tells you how it went:

```json
{
  "command": ["/usr/bin/docker", "compose", "--project-directory", "...", "-f", "...", "up", "-d"],
  "exit_code": 0,
  "timed_out": false,
  "stdout": "...",
  "stderr": ""
}
```

- A `200` only means Uplink ran the command. Check `exit_code`: anything other
  than `0` means `docker compose` itself failed, and `stderr` usually says why.
- `"timed_out": true` means the run was killed at the host's limit and
  `exit_code` is `null`.
- `stdout` and `stderr` hold the last 64 KiB of output each.
- Only one action runs per project at a time. A second one gets `409 busy`.
- Project names must match `^[A-Za-z0-9][A-Za-z0-9._-]*$`. A project is
  protected when its own name is, or when any of its containers is. Protected
  projects are listed with `"protected": true`, and every action on them is
  refused.

### Restarting a project, or making sure it runs

`restart` answers like `up`, with one more field, `remote`, once the container is
back:

```json
{
  "command": ["/usr/bin/docker", "compose", "--project-directory", "...", "-f", "...", "restart"],
  "exit_code": 0,
  "timed_out": false,
  "stdout": "...",
  "stderr": "",
  "remote": {"unit": "uplink-remote-blog", "status": "started"}
}
```

`ensure-running` is the gentle one: it changes nothing that is already running.

```json
{
  "started": true,
  "up": {"command": ["/usr/bin/docker", "compose", "...", "up", "-d"], "exit_code": 0, "...": "..."},
  "remote": {"unit": "uplink-remote-blog", "status": "started"}
}
```

- `started` says whether the container had to be brought up; `up` holds that run,
  or is `null` when it was already running.
- `remote.status` is `started`, `already_running`, `untrusted` or `failed`, the
  last two with a `detail`. On `restart`, `failed` can also mean the previous
  session would not stop, in which case no new one is started.
- `untrusted` means the project's folder is not trusted in Claude Code, so a
  session would only wait on the trust prompt and none was started. The
  container is still up. Check `trusted` in `GET /projects` before starting one.
  `restart` stops the current session before it checks, so restarting an
  untrusted project leaves it with no session until it is trusted.
- `failed` with a `detail` about Claude Code's trust means Uplink could not read
  its state file. Trusting will fail too; report it. `trusted` is then `null`
  in `GET /projects`.
- `remote` is `null` when the restart or the `up` failed; check `exit_code` first.
- Use `ensure-running` when you only need a project to be available. `restart`
  ends whatever its agent was doing, so use it only when that is the point.

### Trusting a project

Projects Uplink creates are trusted as their last step. One made before that, or
whose trust was lost, is listed with `"trusted": false`; trust it once, then use
`ensure-running`:

```sh
uplink POST /projects/only-tmux.nvim/trust
```

```json
{"project": "only-tmux.nvim", "path": "/home/kaerosol/Blackwall/only-tmux.nvim",
 "trusted": true, "changed": true}
```

`changed` is `false` when it was already trusted, and nothing is written. Only
this route and creation trust a folder; starting or restarting a project never
does. Protected projects are refused, as for every other action.

### Creating a project

Write the new agent's soul first, to `~/Blackwall/Judy/flush/<name>_soul.md`. Then
check the character is free with `GET /characters`, and ask for the project:

```sh
uplink POST /projects -H 'Content-Type: application/json' \
       -d '{"name": "Bartmoss", "fork": "karshPrime/agent-bartmoss", "character": "Bartmoss"}'
```

Use `repo` in place of `fork` for a repository that is not a fork. Only
repositories of the owners the host allows are accepted. To start from anyone
else's repository, give `upstream` instead, as in `"upstream": "someone/thing"`:
Uplink forks it first, into the host's GitHub account with a prefix the host sets
(`agent-thing` by default), and clones the fork. A fork by that name that already
exists is never reused, so that job fails; pick another repository or report it. The answer is `202` with a
job; poll it until it is `done` or `failed`:

```sh
uplink GET /jobs/<id>
```

```json
{"id": "...", "project": "Bartmoss", "repo": "karshPrime/agent-bartmoss",
 "state": "running", "step": "init",
 "output": "...", "created_at": "...", "finished_at": null}
```

- `state` is `queued`, `running`, `done` or `failed`; `step` is `fork` (only for
  `upstream`), `init`, `env`, `soul`, `commit` or `trust` while it runs, and on failure names the step that failed.
- `trust` marks the new project's folder as trusted in Claude Code's shared
  `.claude.json`, so `ensure-running` can start its session without anyone
  answering the trust prompt. Only creation does this; starting or restarting a
  project never trusts a folder.
- `output` holds the tail of what the job printed; read it when a job fails.
- A failed job leaves the half-made project in place. Report it rather than
  asking again: the name is now taken.
- The new project's container is left stopped. Use `ensure-running` to start it.
- The soul is read when you ask, so changing the file afterwards changes nothing.
  It must be a plain file, not a symlink, and at most 64 KiB.
- Jobs live in memory, so they are gone if Uplink restarts. `GET /projects` still
  shows whether the project was made.

`GET /characters` answers `{"characters": [{"project": "Judy", "character": "Judy"}, ...]}`,
with `null` for a project that plays no character.

## Errors

| Status | `error` | Meaning | What to do |
| --- | --- | --- | --- |
| 400 | `invalid_name` | not a valid container or project name | fix the name; do not retry as is |
| 400 | `invalid_repo` | not exactly one of `fork`, `repo` or `upstream`, or not `<owner>/<repo>` | fix the request |
| 400 | `invalid_character` | the character is not 1 to 40 letters, spaces, `.`, `'` or `-`, starting with a letter | pick another |
| 400 | `invalid_soul` | the soul file is a symlink, not a regular file, over 64 KiB or not UTF-8 | rewrite it as a plain file |
| 401 | `unauthorised` | token missing or wrong | check `UPLINK_TOKEN` is set and sent |
| 403 | `owner_not_allowed` | the host does not allow cloning, or forking, that owner's repositories | use an allowed owner, or report it |
| 403 | `protected` | the container or project is protected | stop; this is deliberate |
| 403 | `not_a_project` | the container does not belong to a project in `~/Blackwall` | stop; Uplink will never control it |
| 403 | `outside_projects` | the project folder is a symlink or resolves outside `~/Blackwall` | stop |
| 404 | `soul_not_found` | there is no `<name>_soul.md` in the soul folder | write the soul first |
| 404 | `job_not_found` | no job with that id, or Uplink restarted | check `GET /projects` instead |
| 404 | `container_not_found` | no container by that name | list containers and check the name |
| 404 | `project_not_found` | no such folder, or devenv has not set it up | list projects and check the name |
| 404 | `not_found` | no such route | check the path against this guide |
| 405 | `method_not_allowed` | wrong HTTP method for the route | check GET or POST |
| 409 | `busy` | an `up` or `down` is already running on that project | wait for it to finish, then try again |
| 409 | `already_exists` | a project, or a creation in progress, already has that name | pick another name |
| 409 | `character_taken` | another project already plays that character | pick another character |
| 422 | `invalid_request` | the request body is malformed or has unknown fields | fix the body |
| 500 | `trust_failed` | Claude Code's state could not be read or written; it was left as it was | report it |
| 500 | `setup_failed` | `up` could not make the folders the container mounts | report it; nothing was started |
| 500 | `internal_error` | something went wrong inside Uplink itself | report it, with what you asked for |
| 502 | `docker_error` | Docker refused the action | read `detail`; retrying the same action rarely helps |
| 503 | `docker_unavailable` | Uplink cannot reach Docker, or the host has no `docker` command | wait and try once more; report it if it persists |
| 503 | `gh_unavailable` | the host's `gh` cannot be found, which `upstream` needs | use `fork` or `repo`, or report it |
| 503 | `copier_unavailable` | the host's `copier` cannot be found, which creating a project needs | report it; nothing on your side will fix it |
| 503 | `systemd_unavailable` | the host has no `systemctl` or `systemd-run`, which `restart` and `ensure-running` need | report it; nothing was changed |

A `403` is an answer, not a fault. Do not look for another way to do the same
thing.

## Good habits

- Read before you write: check `GET /containers/{name}` or `GET /projects` first,
  so you act on the right thing and know its current state.
- Do not poll quickly. Every call is logged and the CPU readings cost 0.2 seconds
  each. Every 30 seconds is plenty for watching vitals, and back off further if
  nothing is changing.
- Never run several `up` or `down` calls on the same project at once; you will
  only get `409 busy`.
- Treat a non-zero `exit_code` from `up` as a failure, even though the status is
  `200`.
- Keep the token out of logs, output and files you write.

## Examples

Check whether the host is running hot:

```sh
uplink GET /system/temps
```

Restart a project's container after checking Uplink may control it:

```sh
uplink GET /containers/blog-dev        # "controllable": true
uplink POST /containers/blog-dev/restart
```

Bring a project up and confirm it worked:

```sh
uplink POST /projects/blog/up --max-time 960   # check "exit_code": 0
uplink GET /projects                           # blog's containers now "running"
```
