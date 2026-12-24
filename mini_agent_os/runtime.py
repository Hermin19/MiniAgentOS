"""Common composition root for the Shell and local Web console."""
import argparse
from pathlib import Path

from mini_agent_os.config import KernelConfig, MemoryConfig, SandboxConfig, SchedulerConfig
from mini_agent_os.demo_live import live_config
from mini_agent_os.drivers.llm import LLMResponse, MockLLMDriver, TeamDemoDriver
from mini_agent_os.drivers.openai_llm import OpenAICompatibleDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.acb import SyscallRequest
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.syscall import SyscallGateway
from mini_agent_os.syscalls.exec_py import PythonSandbox
from mini_agent_os.syscalls.fs import FileSandbox
from mini_agent_os.syscalls.ipc import register_ipc
from mini_agent_os.syscalls.memory import register_memory
from mini_agent_os.syscalls.sync import register_sync


def mock_driver() -> MockLLMDriver:
    def call(name: str, **args: str) -> LLMResponse:
        return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=100)

    return MockLLMDriver(default_script=[
        call("sys_noop"),
        call("sys_exec_py", code="print('Hello from MiniAgentOS')"),
        call("sys_ask_human", question="What should we call this demo?"),
        call("sys_exit", result="Mock demo complete"),
    ], delay=0.5)


def add_runtime_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", type=Path, default=Path("mini_agent_os.db"))
    parser.add_argument("--workspace", type=Path, default=Path("workspaces"))
    parser.add_argument("--max-concurrent-llm", type=int, default=1, help="Maximum concurrent model calls")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--mock", action="store_true", help="Run the offline four-step script")
    parser.add_argument("--team", action="store_true", help="Use --mock with two workers and 200-token paging")
    source.add_argument("--env-file", type=Path, help="Load live model settings from a local file")


def build_kernel(args: argparse.Namespace) -> Kernel:
    config = None if args.mock else live_config(args.env_file)
    gateway = SyscallGateway()
    files = FileSandbox(SandboxConfig(workspace_root=args.workspace))
    files.register(gateway)
    PythonSandbox(files).register(gateway)
    register_ipc(gateway)
    register_memory(gateway)
    register_sync(gateway)
    memory = MemoryConfig(page_out_threshold_tokens=200) if args.team else MemoryConfig()
    settings = KernelConfig(database_path=args.db, memory=memory,
                            scheduler=SchedulerConfig(max_concurrent_llm=args.max_concurrent_llm),
                            llm_timeout_seconds=config.timeout_sec + 5 if config else 30)
    if config:
        driver = OpenAICompatibleDriver(config)
    elif args.team:
        driver = TeamDemoDriver()
    else:
        driver = mock_driver()
    return Kernel(SQLiteStorage(args.db), driver, settings, gateway=gateway)


def runtime_mode(kernel: Kernel) -> str:
    if isinstance(kernel.llm_driver, TeamDemoDriver):
        return "mock-team"
    return "mock" if isinstance(kernel.llm_driver, MockLLMDriver) else "live"


async def close_driver(kernel: Kernel) -> None:
    if isinstance(kernel.llm_driver, OpenAICompatibleDriver):
        await kernel.llm_driver.close()
