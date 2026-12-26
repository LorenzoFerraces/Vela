import asyncio
import sys
from pathlib import Path

# Running this file directly does not put `backend` on sys.path; `app` lives there.
_backend_root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_backend_root))


async def main() -> None:
    from app.core.containers.docker_orchestrator import DockerOrchestrator
    from app.core.smoke import SMOKE_DEPLOY

    info = await DockerOrchestrator().deploy(SMOKE_DEPLOY)
    print(info)


asyncio.run(main())
