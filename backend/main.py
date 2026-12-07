from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .app.api import router
from .app.store import ApiError

FRONT = Path(__file__).resolve().parent.parent / "frontend"

app = FastAPI(title="Karshyhary", version="0.3.0")


@app.middleware("http")
async def no_cache_static(request: Request, call_next):
    """Статика не кэшируется: каждая перезагрузка получает свежие файлы."""
    response = await call_next(request)
    if not request.url.path.startswith("/api"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse(
        status_code=exc.status,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


app.include_router(router)
app.mount("/", StaticFiles(directory=FRONT, html=True), name="front")
