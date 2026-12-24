from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr


class IPCConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    max_spawn_depth: int = Field(default=2, ge=0)
    max_children_per_parent: int = Field(default=5, ge=0)
    default_child_budget: int | None = Field(default=None, gt=0)


class MemoryConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    page_out_threshold_tokens: int = Field(default=3000, ge=0)
    keep_recent_messages: int = Field(default=4, ge=0)


class SchedulerConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)

    aging_interval_sec: float = Field(default=5.0, gt=0)
    aging_step: int = Field(default=1, ge=0)
    min_effective_priority: int = Field(default=0, ge=0)
    max_concurrent_llm: int = Field(default=1, ge=1)
    shared_tree_budget: bool = True
    cascade_on_quota: bool = True


class KernelConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    database_path: Path = Path("mini_agent_os.db")
    ipc: IPCConfig = Field(default_factory=IPCConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    default_priority: int = Field(default=5, ge=0, strict=True)
    default_token_budget: int = Field(default=5000, ge=0, strict=True)
    default_max_steps: int = Field(default=20, ge=0, strict=True)
    llm_timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)


class LLMConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    base_url: str
    api_key: SecretStr
    model: str = Field(min_length=1)
    timeout_sec: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    json_mode: Literal["json_object", "json_schema", "prompt_only"] = "json_object"
    max_tokens: int = Field(default=1024, gt=0, strict=True)


class PermissionPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    require_l1_approval: bool = False


class SandboxConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_root: Path = Path("workspaces")
    max_read_bytes: int = Field(default=16384, gt=0, strict=True)
    max_write_bytes: int = Field(default=1048576, gt=0, strict=True)
    max_grep_bytes: int = Field(default=1048576, gt=0, strict=True)
    max_import_bytes: int = Field(default=5242880, gt=0, strict=True)
    max_dir_entries: int = Field(default=200, gt=0, strict=True)
    max_output_chars: int = Field(default=4000, gt=0, le=4000, strict=True)
