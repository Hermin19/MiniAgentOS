"""Common application tool set for Shell, Web and the live demo."""
from mini_agent_os.kernel.ports import StoragePort
from mini_agent_os.kernel.syscall import SyscallGateway
from mini_agent_os.syscalls.exec_py import PythonSandbox
from mini_agent_os.syscalls.file_share import register_file_share
from mini_agent_os.syscalls.fs import FileSandbox
from mini_agent_os.syscalls.ipc import register_ipc
from mini_agent_os.syscalls.memory import register_memory
from mini_agent_os.syscalls.runtime_info import register_runtime_info
from mini_agent_os.syscalls.sync import register_sync


def register_tools(gateway: SyscallGateway, files: FileSandbox, storage: StoragePort) -> None:
    files.register(gateway)
    PythonSandbox(files).register(gateway)
    register_ipc(gateway)
    register_memory(gateway)
    register_sync(gateway)
    register_file_share(gateway, files, storage)
    register_runtime_info(gateway)
