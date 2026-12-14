from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import docker
from docker.errors import APIError, DockerException, NotFound
from requests import RequestException

from uplink.config import Config
from uplink.errors import UplinkError
from uplink.projects import is_protected, project_for_env

WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
STOP_TIMEOUT_SECONDS = 10


class DockerAPI(Protocol):
    def containers(self, all: bool = False) -> list[dict]: ...
    def inspect_container(self, container: str) -> dict: ...
    def start(self, container: str) -> None: ...
    def stop(self, container: str, timeout: int) -> None: ...
    def restart(self, container: str, timeout: int) -> None: ...


def connect() -> DockerAPI:
    return docker.from_env().api


def owning_project(labels: dict | None, config: Config) -> str | None:
    # devenv runs compose from envs_dir/<slug>, which compose labels as its working dir
    working_dir = (labels or {}).get(WORKING_DIR_LABEL)
    if not working_dir:
        return None
    env_dir = Path(working_dir).resolve()
    if env_dir.parent != config.envs_dir.resolve():
        return None
    return project_for_env(env_dir, config)


class Containers:
    def __init__(self, connect: Callable[[], DockerAPI], config: Config):
        self._connect = connect
        self._api: DockerAPI | None = None
        self.config = config

    def _refusal(
        self, name: str, project: str | None, owned: list[str]
    ) -> UplinkError | None:
        if name in self.config.protected:
            return UplinkError(403, "protected", f"{name} is protected")
        if project is not None and is_protected(project, owned, self.config):
            return UplinkError(
                403, "protected", f"{name} belongs to the protected project {project}"
            )
        if project is None:
            return UplinkError(
                403,
                "not_a_project",
                f"{name} does not belong to a devenv project in {self.config.projects_dir}",
            )
        return None

    def _call(self, fn: Callable[[DockerAPI], object]):
        try:
            if self._api is None:
                self._api = self._connect()
            return fn(self._api)
        except NotFound as e:
            raise UplinkError(
                404, "container_not_found", e.explanation or str(e)
            ) from None
        except APIError as e:
            raise UplinkError(502, "docker_error", e.explanation or str(e)) from None
        # docker-py lets a lost connection to the daemon through as a requests error
        except (DockerException, RequestException) as e:
            raise UplinkError(503, "docker_unavailable", str(e)) from None

    def _summary(self, entry: dict) -> dict:
        name = entry["Names"][0].lstrip("/") if entry.get("Names") else entry["Id"][:12]
        project = owning_project(entry.get("Labels"), self.config)
        return {
            "name": name,
            "image": entry.get("Image"),
            "state": entry.get("State"),
            "status": entry.get("Status"),
            "project": project,
        }

    def _summaries(self) -> list[dict]:
        entries = self._call(lambda api: api.containers(all=True))
        return [self._summary(e) for e in entries]

    def _owned(self, project: str | None) -> list[str]:
        if project is None:
            return []
        return [c["name"] for c in self._summaries() if c["project"] == project]

    def list(self) -> list[dict]:
        summaries = self._summaries()
        owned = defaultdict(list)
        for c in summaries:
            owned[c["project"]].append(c["name"])
        for c in summaries:
            refusal = self._refusal(c["name"], c["project"], owned[c["project"]])
            c["controllable"] = refusal is None
        return sorted(summaries, key=lambda c: c["name"])

    def _inspect(self, name: str) -> dict:
        if not CONTAINER_NAME.fullmatch(name):
            raise UplinkError(400, "invalid_name", f"not a container name: {name!r}")
        return self._call(lambda api: api.inspect_container(name))

    def _details(self, name: str) -> tuple[dict, UplinkError | None]:
        attrs = self._inspect(name)
        state = attrs.get("State") or {}
        config = attrs.get("Config") or {}
        real_name = attrs["Name"].lstrip("/")
        project = owning_project(config.get("Labels"), self.config)
        # the check uses the inspected name, so an ID or prefix cannot slip past the protected list
        refusal = self._refusal(real_name, project, self._owned(project))
        details = {
            "name": real_name,
            "id": attrs["Id"][:12],
            "image": config.get("Image"),
            "state": state.get("Status"),
            "health": (state.get("Health") or {}).get("Status"),
            "started_at": state.get("StartedAt"),
            "finished_at": state.get("FinishedAt"),
            "exit_code": state.get("ExitCode"),
            "restart_count": attrs.get("RestartCount"),
            "project": project,
            "controllable": refusal is None,
        }
        return details, refusal

    def get(self, name: str) -> dict:
        return self._details(name)[0]

    def _controllable(self, name: str) -> dict:
        details, refusal = self._details(name)
        if refusal:
            raise refusal
        return details

    def start(self, name: str) -> dict:
        target = self._controllable(name)["name"]
        self._call(lambda api: api.start(target))
        return self.get(target)

    def stop(self, name: str) -> dict:
        target = self._controllable(name)["name"]
        self._call(lambda api: api.stop(target, timeout=STOP_TIMEOUT_SECONDS))
        return self.get(target)

    def restart(self, name: str) -> dict:
        target = self._controllable(name)["name"]
        self._call(lambda api: api.restart(target, timeout=STOP_TIMEOUT_SECONDS))
        return self.get(target)
