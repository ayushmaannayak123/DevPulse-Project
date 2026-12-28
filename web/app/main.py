import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pathlib import Path

from fastapi.responses import FileResponse

from app.api.routes import router
from app.config import get_settings
from app import metering
from app.db import async_session_maker, engine, init_db
from app.services.cache import prune_cache
from app.services.github_client import GitHubClient

settings = get_settings()
logging.basicConfig(level=settings.log_level)
logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs every full URL at INFO


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    async with async_session_maker() as session:
        await prune_cache(session)
    yield
    await engine.dispose()
    await GitHubClient.close_shared()


app = FastAPI(
    title="DevPulse",
    description="Describe a problem, find the right GitHub repo, and see how healthy it really is.",
    version="0.4.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def eval_metering(request: Request, call_next):
    """Opt-in usage report for the eval harness. Normal traffic is untouched."""
    if request.headers.get("x-devpulse-eval") != "1":
        return await call_next(request)
    meter = metering.start()
    response = await call_next(request)
    response.headers.update(metering.to_headers(meter))
    return response


app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.cors_origins.split(",") if o.strip()],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router, prefix="/api/v1")


INDEX_HTML = Path(__file__).parent / "static" / "index.html"


@app.get("/", include_in_schema=False)
async def root():
    return FileResponse(INDEX_HTML)


@app.get("/health")
async def health():
    return {"status": "ok"}
