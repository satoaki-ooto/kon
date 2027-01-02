import stat
import tomllib
from pathlib import PureWindowsPath
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ValidationError

from kon.config import PermissionMode, get_config_dir

NonBlank = Annotated[str, Field(pattern=r"\S")]


class AgentDefinitionError(ValueError):
    pass


class _Section(BaseModel, extra="forbid", strict=True):
    pass


class AgentLLM(_Section):
    provider: NonBlank
    model: NonBlank
    thinking_level: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]


class AgentPrompt(_Section):
    file: Annotated[str, Field(pattern=r"(?i)^[^\r\n\x00]+\.md$")]


class AgentTools(_Section):
    # An explicit empty list grants no tools.
    enabled: list[NonBlank]


class AgentPermissions(_Section):
    mode: PermissionMode


class AgentDefinition(_Section):
    name: NonBlank
    description: NonBlank
    llm: AgentLLM
    system_prompt: AgentPrompt
    tools: AgentTools
    permissions: AgentPermissions


def load_agent_definition(name: str) -> AgentDefinition:
    if (
        not name.strip()
        or name in {".", ".."}
        or "\x00" in name
        or "/" in name
        or "\\" in name
        or PureWindowsPath(name).drive
    ):
        raise AgentDefinitionError(f"Invalid agent name: {name!r}")

    directory = get_config_dir() / "agents"
    path = directory / f"{name}.toml"
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise AgentDefinitionError(f"{path}: expected a regular agent file")
        if path.resolve().parent != directory.resolve():
            raise AgentDefinitionError(f"{path}: agent file outside definitions directory")
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        raise AgentDefinitionError(f"{path}: unknown agent {name!r}") from None
    except (OSError, RuntimeError) as exc:
        raise AgentDefinitionError(f"{path}: cannot read agent definition: {exc}") from exc
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise AgentDefinitionError(f"{path}: invalid TOML: {exc}") from None

    if "name" in data:
        raise AgentDefinitionError(f"{path}: name is determined by the filename")
    try:
        return AgentDefinition.model_validate({"name": name, **data})
    except ValidationError as exc:
        errors = [
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
            for error in exc.errors(include_input=False)
        ]
        raise AgentDefinitionError(f"{path}: {'; '.join(errors)}") from None


def list_agent_definitions() -> list[AgentDefinition]:
    directory = get_config_dir() / "agents"
    try:
        names = sorted(
            p.name.removesuffix(".toml") for p in directory.iterdir() if p.name.endswith(".toml")
        )
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise AgentDefinitionError(f"{directory}: cannot list agent definitions: {exc}") from exc
    return [load_agent_definition(name) for name in names]
