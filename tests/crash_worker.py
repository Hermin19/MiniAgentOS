"""Child interpreter for hard-crash integration tests; intentionally never closes."""
import asyncio
import sys

from mini_agent_os.drivers.llm import BaseLLMDriver, LLMResponse, MockLLMDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.acb import SyscallRequest
from mini_agent_os.kernel.core import Kernel


def response(name, **args):
    return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=10)


class InterruptedDriver(BaseLLMDriver):
    async def step(self, messages, available_syscalls):
        print("CHECKPOINT_READY", flush=True)
        await asyncio.Event().wait()


async def main():
    mode = sys.argv[2]
    driver = InterruptedDriver() if mode == "running" else MockLLMDriver(default_script=[
        response("sys_noop"), response("sys_ask_human", question="Continue?")
    ])
    kernel = Kernel(SQLiteStorage(sys.argv[1]), driver)
    await kernel.boot()
    await kernel.submit("survive forced termination")
    await kernel.run_until_idle()
    print("CHECKPOINT_READY", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
