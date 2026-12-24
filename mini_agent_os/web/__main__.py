import argparse

import uvicorn
from starlette.middleware.trustedhost import TrustedHostMiddleware

from mini_agent_os.runtime import add_runtime_arguments, build_kernel
from mini_agent_os.web.app import create_app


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
        kernel = build_kernel(args)
    except (OSError, ValueError) as exc:
        parser.error(f"{type(exc).__name__} - check workspace and model settings")
    app = create_app(kernel, workspace_root=args.workspace)
    if args.host in {"127.0.0.1", "localhost"}:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    print(f"MiniAgentOS Console   http://{args.host}:{args.port}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
