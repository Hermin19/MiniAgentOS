"""Run the WO01 mock demonstration with a temporary on-disk SQLite database."""
import asyncio
import tempfile
from pathlib import Path

from mini_agent_os.drivers.llm import LLMResponse, MockLLMDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.acb import SyscallRequest
from mini_agent_os.kernel.core import Kernel


def response(name: str, **args: str) -> LLMResponse:
    return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=100)


async def show(kernel: Kernel) -> None:
    print("PID  STATUS          STEPS  TOKENS  RESULT / REASON")
    for acb in await kernel.storage.list_processes():
        print(f"{acb.pid:<4} {acb.status.value:<15} {acb.step_count:<6} {acb.token_used:<7} {acb.result or acb.error_reason or '-'}")


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="mini_agent_os_") as directory:
        path = Path(directory) / "demo.db"
        normal = [response("sys_noop"), response("sys_noop"), response("sys_exit", result="completed")]
        human = [response("sys_noop"), response("sys_ask_human", question="Continue?"), response("sys_exit", result="approved")]
        driver = MockLLMDriver(default_script=normal, delay=0.01)
        kernel = Kernel(SQLiteStorage(path), driver)
        try:
            await kernel.boot()
            await kernel.submit("normal task")
            await kernel.submit("low budget task", token_budget=150)
            human_pid = await kernel.submit("human approval task")
            driver.scripts[human_pid] = human
            await kernel.run_until_idle()
            print("Dispatch order:", driver.calls)
            await show(kernel)
        finally:
            await kernel.close()
        del kernel

        print("\nNew kernel and new mock driver, same database:")
        kernel = Kernel(SQLiteStorage(path), MockLLMDriver(scripts={human_pid: human}))
        try:
            await kernel.boot()
            await show(kernel)
            await kernel.resume_human(human_pid, "approved")
            await kernel.run_until_idle()
            print("\nAfter human reply:")
            await show(kernel)
        finally:
            await kernel.close()


if __name__ == "__main__":
    asyncio.run(main())
