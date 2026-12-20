from fastapi import FastAPI, Response
from contextlib import asynccontextmanager
import os
import routers.op25_controller as op25_controller
from internal.logger import create_logger
from internal import error_ring, audio_health
from internal.liquidsoap_config_utils import generate_liquid_script
from models import IcecastConfig
from config import settings, bind_host

LOGGER = create_logger(__name__)
_ERRORS = error_ring.install("op25")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.op25_debug_expose:
        LOGGER.warning(
            "OP25_DEBUG_EXPOSE=true — the op25 control API (:8001) and OP25's "
            "HTTP terminal (:8081) are bound to 0.0.0.0 and reachable by "
            "ANYTHING on this node's LAN with NO authentication. This is a "
            "debugging aid only; do not leave it set on a deployed node."
        )
    try:
        config = IcecastConfig(
            icecast_host=os.getenv("ICECAST_HOST", "localhost"),
            icecast_port=int(os.getenv("ICECAST_PORT", "8000")),
            icecast_mountpoint=os.getenv("ICECAST_MOUNT", "/radio"),
            icecast_password=os.getenv("ICECAST_SOURCE_PASSWORD", ""),
        )
        generate_liquid_script(config)
        LOGGER.info("op25.liq generated from environment variables.")
    except Exception as e:
        LOGGER.error(f"Failed to generate op25.liq: {e}")
    yield


app = FastAPI(lifespan=lifespan)

app.include_router(op25_controller.create_op25_router(), prefix="/op25")


_synced_event_seq = 0


def _sync_supervisor_events() -> None:
    """The audio supervisor is a separate process; replay its new events as log
    records here so every self-heal action rides the WARNING+ uplink (#53)."""
    global _synced_event_seq
    state = audio_health.read_state()
    for ev in (state or {}).get("events", []):
        if ev["seq"] > _synced_event_seq:
            _synced_event_seq = ev["seq"]
            if ev["level"] in ("WARNING", "ERROR"):
                (LOGGER.error if ev["level"] == "ERROR" else LOGGER.warning)(f"[self-heal] {ev['msg']}")


@app.get("/logs/errors")
def recent_errors(after: int = 0):
    """WARNING+ records since `after`, drained by edge-node for C2 (node-26#53)."""
    _sync_supervisor_events()
    return _ERRORS.since(after)


@app.get("/health")
def health(response: Response):
    """Real-function health for the Docker HEALTHCHECK and the checkin (WP-6)."""
    pgid = op25_controller._read_pgid()
    expected = pgid is not None  # pgid file is removed by an API stop; present = should be up
    report = audio_health.evaluate(expected, audio_health.read_procs(pgid), audio_health.read_state())
    if not report["healthy"]:
        response.status_code = 503
    return report


if __name__ == "__main__":
    # Launched directly (see Dockerfile CMD) instead of via `uvicorn main:app
    # --host ...` so the bind address is driven by OP25_DEBUG_EXPOSE (config.py)
    # rather than a value baked into the image at build time.
    import uvicorn

    uvicorn.run("main:app", host=bind_host(), port=8001, reload=True)
