"""Entry point used by systemd: python -m app"""
import anyio.to_thread
import uvicorn

from .settings import settings


def main() -> None:
    config = uvicorn.Config(
        "app.main:app",
        host=settings.get("server.host", "127.0.0.1"),
        port=settings.get("server.port", 8420),
        limit_concurrency=settings.get("server.max_clients", 20) * 4,
        proxy_headers=True,
        log_config=None,
    )
    server = uvicorn.Server(config)

    async def run() -> None:
        # thread pool for blocking handlers (parsing, decoding, SQLite)
        anyio.to_thread.current_default_thread_limiter().total_tokens = settings.get("server.workers_threads", 24)
        await server.serve()

    anyio.run(run)


if __name__ == "__main__":
    main()
