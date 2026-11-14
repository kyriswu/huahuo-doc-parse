"""Run exactly one HTTP owner; parsing concurrency is managed by WorkerPool."""
import argparse
import os
import uvicorn


def main():
    from .config import Settings
    settings = Settings()
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=settings.host)
    parser.add_argument("--port", type=int, default=settings.port)
    args = parser.parse_args()
    os.environ["DOCLING_PORT"] = str(args.port)
    os.environ["DOCLING_HOST"] = args.host
    uvicorn.run("service.api:app", host=args.host, port=args.port, workers=1, access_log=False)


if __name__ == "__main__":
    main()
