"""Optional live demo. No API calls occur on import or during pytest."""
import argparse
import asyncio
import os
from pathlib import Path

from mini_agent_os.config import KernelConfig, LLMConfig, PermissionPolicy, SandboxConfig
from mini_agent_os.drivers.openai_llm import OpenAICompatibleDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.syscall import SyscallGateway
from mini_agent_os.syscalls.exec_py import PythonSandbox
from mini_agent_os.syscalls.fs import FileSandbox
from mini_agent_os.syscalls.ipc import register_ipc
from mini_agent_os.syscalls.memory import register_memory
from mini_agent_os.syscalls.sync import register_sync


def load_env_file(path: Path) -> None:
    """Minimal explicit dotenv reader; no shell expansion and no secret output."""
    allowed = {"LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_JSON_MODE"}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if separator and name in allowed:
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(name, value)


def live_config(env_file: Path | None) -> LLMConfig:
    if env_file:
        load_env_file(env_file)
    missing = [name for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL") if not os.getenv(name)]
    if missing:
        raise SystemExit("Set required environment variables: " + ", ".join(missing))
    return LLMConfig(base_url=os.environ["LLM_BASE_URL"], api_key=os.environ["LLM_API_KEY"],
                     model=os.environ["LLM_MODEL"], json_mode=os.getenv("LLM_JSON_MODE", "json_object"))


async def run_demo(args: argparse.Namespace) -> None:
    llm_config = live_config(args.env_file)
    gateway = SyscallGateway(PermissionPolicy(require_l1_approval=args.approve_writes))
    files = FileSandbox(SandboxConfig(workspace_root=args.workspace))
    files.register(gateway)
    PythonSandbox(files).register(gateway)
    register_ipc(gateway)
    register_memory(gateway)
    register_sync(gateway)
    driver = OpenAICompatibleDriver(llm_config)
    kernel = Kernel(SQLiteStorage(args.db), driver,
                    KernelConfig(llm_timeout_seconds=llm_config.timeout_sec + 5), gateway=gateway)
    try:
        await kernel.boot()
        pid = await kernel.submit(args.goal, max_steps=8, token_budget=20000)
        await kernel.run_until_idle()
        process = await kernel.storage.get_process(pid)
        print(f"PID {pid}: {process.status.value}; steps={process.step_count}; tokens={process.token_used}")
        if process.result:
            print(process.result)
        if process.error_reason:
            print(process.error_reason)
        if process.pending_syscall_json:
            print("Human input required; pending request saved in", args.db)
            print(process.pending_syscall_json)
        print("Workspace:", files.base / f"pid_{pid}")
        if process.status.value == "KILLED":
            raise SystemExit(1)
    finally:
        await kernel.close()
        await driver.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--db", type=Path, default=Path("live.db"))
    parser.add_argument("--workspace", type=Path, default=Path("workspaces"))
    parser.add_argument("--approve-writes", action="store_true")
    parser.add_argument("--goal", default="Write hello to hello.txt, read it back, then call sys_exit with the file content as result.")
    args = parser.parse_args()
    try:
        asyncio.run(run_demo(args))
    except KeyboardInterrupt:
        print("Interrupted; persistent state can be recovered with Kernel.boot().")
    except Exception as exc:
        # SDK exceptions may contain request data; never dump them with credentials.
        raise SystemExit(f"Live demo failed ({type(exc).__name__}); check endpoint, model, network and credentials.") from None


if __name__ == "__main__":
    main()
