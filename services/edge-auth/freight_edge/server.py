"""Mark the replica unready when Uvicorn receives a shutdown signal."""

import uvicorn

from .app import create_app


class EdgeServer(uvicorn.Server):
    def __init__(self, app):
        self.app = app
        super().__init__(
            uvicorn.Config(
                app,
                host="0.0.0.0",
                port=8000,
                timeout_graceful_shutdown=30,
                access_log=False,
            )
        )

    def handle_exit(self, sig, frame):
        # Lifespan teardown runs after Uvicorn drains in-flight requests.
        self.app.state.stopping = True
        super().handle_exit(sig, frame)


if __name__ == "__main__":
    EdgeServer(create_app()).run()
