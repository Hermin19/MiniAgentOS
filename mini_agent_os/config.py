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
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    base_url: str
    api_key: SecretStr
    model: str = Field(min_length=1)
    timeout_sec: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    json_mode: Literal["json_object", "json_schema", "prompt_only"] = "json_object"
    max_tokens: int = Field(default=1024, gt=0, strict=True)
    proxy_url: SecretStr | None = None
    trust_env: bool = True
    max_retries: int = Field(default=2, ge=0, le=5)
    retry_base_delay_sec: float = Field(default=0.5, ge=0, le=30, allow_inf_nan=False)
    retry_max_delay_sec: float = Field(default=4.0, ge=0, le=30, allow_inf_nan=False)

    def retry_delay(self, retry: int) -> float:
        return min(self.retry_base_delay_sec * 2 ** (retry - 1), self.retry_max_delay_sec)

    @property
    def step_timeout_sec(self) -> float:
        return self.timeout_sec * (self.max_retries + 1) + sum(
            self.retry_delay(i) for i in range(1, self.max_retries + 1)
        ) + 5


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
    exec_backend: Literal["subprocess", "docker"] = "subprocess"
    docker_image: str = Field(default="python:3.10-slim", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9./_:@-]*$")
    docker_memory_limit: str = Field(default="256m", pattern=r"^[1-9][0-9]*[bkmgBKMG]?$")
    docker_cpus: str = Field(default="1.0", pattern=r"^(?:[1-9][0-9]*(?:\.[0-9]+)?|0\.[0-9]*[1-9][0-9]*)$")
    docker_pids_limit: int = Field(default=64, gt=0, strict=True)
    docker_network: str = Field(default="none", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
