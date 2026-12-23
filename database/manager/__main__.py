"""Start the manager: python3 -m manager (from the database/ directory)."""
import os
import sys
from pathlib import Path

import uvicorn

from .main import Manager, app


def main() -> int:
    token = os.environ.get("SPARQL_ACCESS_TOKEN", "")
    if not token:
        print("manager: SPARQL_ACCESS_TOKEN is not set", file=sys.stderr)
        return 1
    manager = app.state.manager = Manager(
        data_path=Path(os.environ.get("DATA_PATH", "data")).resolve(),
        token=token,
        port=int(os.environ.get("SPARQL_PORT", "7016")),
        trial_port=int(os.environ.get("TRIAL_PORT", "7018")),
    )
    server = uvicorn.Server(uvicorn.Config(
        app, host="0.0.0.0", port=int(os.environ.get("MANAGER_PORT", "7017")),
        timeout_graceful_shutdown=5))

    def shut_down():
        server.should_exit = True

    manager.shut_down = shut_down
    server.run()  # handles SIGTERM and SIGINT; stops QLever through the app's lifespan
    return 1 if manager.crashed else 0


if __name__ == "__main__":
    sys.exit(main())
