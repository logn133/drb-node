from fastapi import FastAPI
import routers.secondary_controller as secondary_controller
from config import bind_host
from internal import decoder_control, error_ring

app = FastAPI()
_ERRORS = error_ring.install("secondary-sdr")


@app.on_event("startup")
def _start_sdr_hotplug_watcher() -> None:
    # Anchors duplicate SDR serials on boot and whenever a dongle is plugged in.
    decoder_control.start_hotplug_watcher()


app.include_router(secondary_controller.create_secondary_router(), prefix="/secondary")


@app.get("/logs/errors")
def recent_errors(after: int = 0):
    """WARNING+ records since `after`, drained by edge-node for C2 (node-26#53)."""
    return _ERRORS.since(after)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host=bind_host(), port=8002, reload=True)
