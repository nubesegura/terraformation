"""Identity of a state. Each edition turns its object names into a ``StateRef``."""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_WORKSPACE = "default"


@dataclass(frozen=True)
class StateRef:
    """Identifies a state: (project, workspace, path inside the project)."""

    project: str
    workspace: str = DEFAULT_WORKSPACE
    path: str = ""

    @property
    def sid(self) -> str:
        return f"{self.project}#{self.workspace}#{self.path}"


def split_sid(sid: str) -> StateRef:
    project, workspace, path = sid.split("#", 2)
    return StateRef(project, workspace, path)
