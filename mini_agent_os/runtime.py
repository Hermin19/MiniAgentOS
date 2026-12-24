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
from mini_agent_os.kernel.ports import ConnectivityReport
from mini_agent_os.kernel.syscall import SyscallGateway
from mini_agent_os.syscalls.fs import FileSandbox
from mini_agent_os.syscalls.registry import register_tools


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
    parser.add_argument("--exec-backend", choices=("subprocess", "docker"), default="subprocess")
    parser.add_argument("--docker-image", default="python:3.10-slim")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--preflight", dest="preflight", action="store_true", default=True,
                        help="Check the live model endpoint before scheduling (default)")
    checks.add_argument("--no-preflight", dest="preflight", action="store_false")
    checks.add_argument("--strict-preflight", action="store_true",
                        help="Refuse to start if the live model check fails")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--mock", action="store_true", help="Run the offline four-step script")
    parser.add_argument("--team", action="store_true", help="Use --mock with two workers and 200-token paging")
    source.add_argument("--env-file", type=Path, help="Load live model settings from a local file")


def build_kernel(args: argparse.Namespace) -> Kernel:
    config = None if args.mock else live_config(args.env_file)
    gateway = SyscallGateway()
    files = FileSandbox(SandboxConfig(workspace_root=args.workspace, exec_backend=args.exec_backend,
                                      docker_image=args.docker_image))
    storage = SQLiteStorage(args.db)
    register_tools(gateway, files, storage)
    memory = MemoryConfig(page_out_threshold_tokens=200) if args.team else MemoryConfig()
    settings = KernelConfig(database_path=args.db, memory=memory,
                            scheduler=SchedulerConfig(max_concurrent_llm=args.max_concurrent_llm),
                            llm_timeout_seconds=config.step_timeout_sec if config else 30)
    if config:
        driver = OpenAICompatibleDriver(config)
    elif args.team:
        driver = TeamDemoDriver()
    else:
        driver = mock_driver()
    return Kernel(storage, driver, settings, gateway=gateway)


def runtime_mode(kernel: Kernel) -> str:
    if isinstance(kernel.llm_driver, TeamDemoDriver):
        return "mock-team"
    return "mock" if isinstance(kernel.llm_driver, MockLLMDriver) else "live"


async def close_driver(kernel: Kernel) -> None:
    if isinstance(kernel.llm_driver, OpenAICompatibleDriver):
        await kernel.llm_driver.close()


async def check_model(kernel: Kernel, args: argparse.Namespace) -> ConnectivityReport | None:
    if not args.preflight or not isinstance(kernel.llm_driver, OpenAICompatibleDriver):
        return None
    report = await kernel.llm_driver.check_connectivity()
    route = report.proxy_used or "direct"
    print(f"Model preflight | {report.category or 'OK'} | {report.latency_ms:.0f} ms | "
          f"{report.endpoint} via {route} | {report.sanitized_message}", flush=True)
    if not report.ok and args.strict_preflight:
        raise SystemExit("Strict model preflight failed.")
    return report
