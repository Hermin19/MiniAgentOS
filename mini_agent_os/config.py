from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class KernelConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    database_path: Path = Path("mini_agent_os.db")
    default_priority: int = Field(default=5, ge=0, strict=True)
    default_token_budget: int = Field(default=5000, ge=0, strict=True)
    default_max_steps: int = Field(default=20, ge=0, strict=True)
    llm_timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
