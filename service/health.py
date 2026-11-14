"""Container health check follows the service's effective CLI/env port."""
import json
import urllib.request
from pathlib import Path


def main():
    value = json.loads(Path("/tmp/docling-cpu-health.json").read_bytes())
    # Fixed loopback host and numeric port, with no environment HTTP proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{int(value['port'])}/ready", timeout=4) as response:
        if response.status != 200 or not json.load(response)["ready"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
