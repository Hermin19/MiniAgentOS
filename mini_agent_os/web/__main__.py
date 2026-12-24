import argparse
import asyncio

import uvicorn
from starlette.middleware.trustedhost import TrustedHostMiddleware

from mini_agent_os.drivers.storage import DatabaseLockedError
from mini_agent_os.runtime import add_runtime_arguments, build_kernel, check_model, close_driver
from mini_agent_os.web.app import create_app


async def serve(args: argparse.Namespace) -> None:
    kernel = build_kernel(args)
    try:
        await kernel.boot()
        report = await check_model(kernel, args)
        app = create_app(kernel, workspace_root=args.workspace, connectivity=report, close_on_shutdown=False)
        if args.host in {"127.0.0.1", "localhost"}:
            app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
        print(f"MiniAgentOS Console   http://{args.host}:{args.port}", flush=True)
        server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port,
                                              access_log=False, timeout_graceful_shutdown=3))
        await server.serve()
    finally:
        try:
            await kernel.close()
        finally:
            await close_driver(kernel)


def main() -> None:
    parser = argparse.ArgumentParser(description="MiniAgentOS Console")
    add_runtime_arguments(parser)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if args.team and not args.mock:
        parser.error("--team requires --mock")
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        pass
    except DatabaseLockedError as exc:
        parser.error(str(exc))
    except (OSError, ValueError) as exc:
        parser.error(f"{type(exc).__name__} - check workspace and model settings")


if __name__ == "__main__":
    main()
