import re
import stat
import tomllib
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .config import CONFIG_DIR_NAME, PermissionMode, get_config_dir
from .llm.base import DEFAULT_THINKING_LEVELS

_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_SUFFIX = ".toml"

NonBlank = Annotated[str, Field(pattern=r"\S")]


class AgentDefinitionLookupError(Exception):
    pass


class InvalidAgentNameError(AgentDefinitionLookupError):
    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"Invalid agent name: {name!r}")


class UnknownAgentError(AgentDefinitionLookupError):
    def __init__(self, name: str, path: Path) -> None:
        self.name = name
        self.path = path
        super().__init__(f"{path}: unknown agent {name!r}")


class AgentDefinitionError(AgentDefinitionLookupError):
    def __init__(self, path: Path, field: str | None, message: str) -> None:
        self.path = path
        self.field = field
        location = f"{path}: {field}" if field is not None else str(path)
        super().__init__(f"{location}: {message}")


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AgentLLM(_Section):
    provider: NonBlank
    model: NonBlank
    thinking_level: str

    @field_validator("thinking_level")
    @classmethod
    def _known_thinking_level(cls, value: str) -> str:
        if value not in DEFAULT_THINKING_LEVELS:
            raise ValueError(f"unknown thinking level: {value!r}")
        return value


class AgentPrompt(_Section):
    file: NonBlank


class AgentTools(_Section):
    # An explicit empty list grants no tools.
    enabled: list[NonBlank]

    @field_validator("enabled")
    @classmethod
    def _unique_tools(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("tool names must be unique")
        return value


class AgentPermissions(_Section):
    mode: PermissionMode


class AgentDefinition(_Section):
    name: NonBlank
    description: NonBlank
    llm: AgentLLM
    system_prompt: AgentPrompt
    tools: AgentTools
    permissions: AgentPermissions


def _read_toml(path: Path) -> dict[str, Any]:
    # deliberate: stat-before-open has a TOCTOU race; the directory is user-owned.
    # Close it later with os.open(O_NONBLOCK) followed by fstat.
    try:
        info = path.stat()
    except FileNotFoundError:
        raise AgentDefinitionError(path, None, "dangling symlink") from None
    except OSError as exc:
        raise AgentDefinitionError(path, None, f"cannot read agent definition: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise AgentDefinitionError(path, None, "not a regular file")
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    # ValueError covers TOMLDecodeError and UnicodeDecodeError, plus interpreter
    # limits such as the integer-string conversion cap.
    except (ValueError, RecursionError) as exc:
        raise AgentDefinitionError(path, None, f"invalid TOML: {exc}") from None
    except OSError as exc:
        raise AgentDefinitionError(path, None, f"cannot read agent definition: {exc}") from exc


def _load_entry(path: Path, name: str) -> AgentDefinition:
    data = _read_toml(path)
    if "name" in data:
        raise AgentDefinitionError(path, "name", "name is determined by the filename")
    try:
        return AgentDefinition.model_validate({"name": name, **data})
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        field = ".".join(str(part) for part in error["loc"])
        raise AgentDefinitionError(path, field, error["msg"]) from None


def _listed_entries(directory: Path) -> list[Path]:
    try:
        return list(directory.iterdir())
    except FileNotFoundError as exc:
        if directory.is_symlink():
            raise AgentDefinitionError(directory, None, "dangling symlink") from None
        raise FileNotFoundError(directory) from exc
    except OSError as exc:
        raise AgentDefinitionError(
            directory, None, f"cannot list agent definitions: {exc}"
        ) from exc


def _agents_dir() -> Path:
    config_dir = get_config_dir()
    if not config_dir.is_absolute():
        # A relative XDG_CONFIG_HOME would resolve against the working directory
        # and let a project shadow user-wide definitions; fall back to the
        # user-wide home root instead, per XDG Base Directory conventions.
        config_dir = Path.home() / ".config" / CONFIG_DIR_NAME
    return config_dir / "agents"


def load_agent_definition(name: str) -> AgentDefinition:
    if not _NAME_PATTERN.fullmatch(name):
        raise InvalidAgentNameError(name)
    directory = _agents_dir()
    path = directory / f"{name}{_SUFFIX}"
    try:
        entries = _listed_entries(directory)
    except FileNotFoundError as exc:
        raise UnknownAgentError(name, path) from exc
    entry = next((candidate for candidate in entries if candidate.name == path.name), None)
    if entry is None:
        raise UnknownAgentError(name, path)
    return _load_entry(entry, name)


def list_agent_definitions() -> list[AgentDefinition]:
    directory = _agents_dir()
    try:
        entries = sorted(_listed_entries(directory), key=lambda entry: entry.name)
    except FileNotFoundError:
        return []
    definitions = []
    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(_SUFFIX):
            continue
        name = entry.name.removesuffix(_SUFFIX)
        if not _NAME_PATTERN.fullmatch(name):
            raise AgentDefinitionError(entry, None, f"invalid agent name: {name!r}")
        definitions.append(_load_entry(entry, name))
    return sorted(definitions, key=lambda definition: definition.name)
