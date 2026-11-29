from fastapi import FastAPI
import routers.secondary_controller as secondary_controller
from config import bind_host
from internal import decoder_control

app = FastAPI()


@app.on_event("startup")
def _start_sdr_hotplug_watcher() -> None:
    # Anchors duplicate SDR serials on boot and whenever a dongle is plugged in.
    decoder_control.start_hotplug_watcher()


app.include_router(secondary_controller.create_secondary_router(), prefix="/secondary")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host=bind_host(), port=8002, reload=True)
