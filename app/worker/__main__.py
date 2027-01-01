"""Entry point for `python -m app.worker`."""
from .runner import run_worker_main

if __name__ == "__main__":
    raise SystemExit(run_worker_main())
