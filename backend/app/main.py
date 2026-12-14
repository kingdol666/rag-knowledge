"""
RAG Knowledge Backend — FastAPI application.
"""
import asyncio
import logging
import logging.handlers
from pathlib import Path
from contextlib import asynccontextmanager
from app.api.routes.meditation import router as meditation_router
from app.api.routes.automation import router as automation_router
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.config import config
from app.middleware.rate_limit import init_rate_limiter, rate_limit_middleware
from app.middleware.auth_middleware import AuthMiddleware
from app.api.routes.auth import router as auth_router
from app.api.routes import (
    health_router,
    parse_router,
    mineru_router,
    search_router,
    graph_router,
    experience_router,
    config_router,
    system_router,
    soul_router,
    documents_router,
)

# ── Logging: console + rotating file ───────────────────────────────
LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
LOG_FMT = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

# Console handler
console = logging.StreamHandler()
console.setFormatter(LOG_FMT)

# Rotating file handler (10 files x 10 MB = 100 MB max)
file_handler = logging.handlers.RotatingFileHandler(
    LOG_DIR / "backend.log",
    maxBytes=10 * 1024 * 1024,  # 10 MB
    backupCount=10,
    encoding="utf-8",
)
file_handler.setFormatter(LOG_FMT)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[console, file_handler],
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting RAG Knowledge Backend...")
    logger.info("Server: %s:%s", config.server_host, config.server_port)
    logger.info("CORS origins: %s", config.cors_origins)

    # ── Auth: bootstrap MCP service token + user/token DB at startup ─────
    if config.auth_enabled:
        try:
            from app.services.auth_service import get_mcp_token, _get_conn
            _get_conn()  # ensure schema exists
            mcp_tok = get_mcp_token()  # reads env MCP_AUTH_TOKEN; generates into .env once
            logger.info("Token auth: ENABLED (MCP service token ready: %s...)",
                        mcp_tok[:12])
        except Exception:
            logger.exception("Auth bootstrap failed (middleware will reject all requests)")
    else:
        logger.info("Token auth: disabled (maintenance mode)")

    # ── Start MinerU engine if configured ─────────────────────────────
    # Dual-mode (config-driven): mode=remote probes the configured remote
    # mineru-api endpoint and only pre-warms the local subprocess when the
    # remote is down AND local.start_on_boot is true; mode=local starts the
    # local subprocess as before. The engine itself lazily starts local on
    # first use, so a cold fallback is always available.
    mineru_cfg = config.mineru
    mineru_manager = None
    if mineru_cfg.get("enabled", False):
        try:
            from app.utils.mineru_engine import MineruEngine

            mineru_manager = MineruEngine()
            app.state.mineru_manager = mineru_manager

            if mineru_manager.mode == "remote":
                if mineru_manager.remote_usable():
                    logger.info(
                        "MinerU mode=remote — endpoint ready at %s",
                        mineru_manager.remote.base_url,
                    )
                else:
                    reason = (
                        "base_url not configured" if not mineru_manager.remote.configured
                        else f"endpoint unreachable ({mineru_manager.remote.base_url})"
                    )
                    logger.warning(
                        "MinerU mode=remote but %s — parses will fall back to "
                        "the local engine (started lazily on first use)", reason,
                    )
                    start_on_boot = bool(
                        config.mineru_local.get("start_on_boot", True))
                    if start_on_boot:
                        timeout = int(config.mineru_local.get("startup_timeout", 60))
                        if mineru_manager.local.start(timeout=timeout):
                            logger.info(
                                "MinerU local engine pre-warmed at %s (fallback ready)",
                                mineru_manager.local.api_url,
                            )
                        else:
                            logger.error("MinerU local engine failed to pre-warm")
            else:  # mode == local — legacy behavior: start at boot
                start_on_boot = bool(
                    config.mineru_local.get("start_on_boot", True))
                if start_on_boot:
                    timeout = int(config.mineru_local.get("startup_timeout", 60))
                    if mineru_manager.local.start(timeout=timeout):
                        logger.info(
                            "MinerU local engine started at %s",
                            mineru_manager.local.api_url,
                        )
                    else:
                        logger.error("MinerU local engine failed to start")
        except Exception:
            logger.exception("MinerU engine startup failed (non-fatal)")

    # ── Start local Neo4j if configured (Docker-free mode) ────────────
    graph_cfg = config.graph
    neo4j_manager = None
    if graph_cfg.get("enabled", False) and graph_cfg.get("mode", "local") == "local":
        if graph_cfg.get("auto_start", True):
            try:
                from app.utils.neo4j_manager import Neo4jManager

                neo4j_manager = Neo4jManager(graph_cfg)
                timeout = int(graph_cfg.get("startup_timeout", 120))
                if neo4j_manager.ensure_running(timeout=timeout):
                    app.state.neo4j_manager = neo4j_manager
                    logger.info(
                        "Neo4j (local) ready — bolt :%s, http :%s",
                        neo4j_manager.bolt_port, neo4j_manager.http_port)
                else:
                    logger.error("Neo4j (local) failed to start — graph features degraded")
            except Exception:
                logger.exception("Neo4j (local) startup failed (non-fatal)")

    # ── Probe Neo4j (knowledge graph) if configured ──────────────────
    # Graph features degrade gracefully: if Neo4j is unreachable, search
    # still works (BM25 + vector); only graph expansion / entity queries 503.
    if config.graph_enabled:
        try:
            from app.services.graph_service import graph_service
            health = graph_service.health()
            if health.get("available"):
                logger.info("Neo4j connected: %s", health.get("uri"))
            else:
                logger.warning(
                    "Neo4j unavailable (%s) — graph features degraded. "
                    "Local mode: check backend/.neo4j; Docker mode: docker compose up -d neo4j",
                    health.get("error", "unknown error"),
                )
        except Exception:
            logger.exception("Neo4j startup probe failed (non-fatal)")
    else:
        logger.info("Graph (Neo4j) disabled in config — skipping probe")

    # ── Init Meditation DB ─────────────────────────────────────────
    try:
        from app.services.meditation_db import init_db
        init_db()
        logger.info("Meditation DB initialized")
    except Exception:
        logger.exception("Meditation DB init failed (non-fatal)")

    # ── Start Experience Meditation Scheduler ────────────────────────
    try:
        from app.services.experience_meditation_service import meditation_scheduler
        meditation_scheduler.start()
        if config.experience_auto_config.get("enabled", False):
            logger.info("Experience meditation: ENABLED (interval=%dh)",
                        config.experience_auto_config.get("interval_hours", 24))
        else:
            logger.info("Experience meditation: disabled (will activate if config enables it)")
    except Exception:
        logger.exception("Meditation scheduler startup failed (non-fatal)")

    # ── Harness availability check（启动时全量检查，非阻塞） ────────────
    # 后台预热全部引擎探测缓存（resolve_command + --version 实测 + 凭据面），
    # 结果进 30s 探测缓存 → /harnesses 与前端下拉立即可用；逐引擎失败仅 warn。
    async def _startup_harness_check() -> None:
        try:
            from app.services.harness_registry import startup_probe_all
            await startup_probe_all()
            # S-P1 fix: warm the harness-status snapshot too, so the FIRST
            # /meditation/status request serves data instantly instead of
            # building it synchronously (5s+ after a cold start).
            from app.services.agent_harness_manager import agent_harness
            await agent_harness.get_all_harness_status()
        except Exception:
            logger.exception("Harness startup availability check failed (non-fatal)")

    app.state.harness_check_task = asyncio.create_task(_startup_harness_check())

    # ── BM25 keyword index prewarm（启动后台预热，非阻塞；2026-11-13）──
    # 冷启动全库 BM25 构建实测约 79s（2288 docs），此前首次两阶段检索会撞
    # MCP 5s 等待预算并诚实降级 504。改为启动即在后台线程预热；就绪状态由
    # /api/v1/health 的 keyword_index 字段如实暴露（building/ready）。
    async def _startup_keyword_prewarm() -> None:
        try:
            from app.services.two_stage_search_service import two_stage_search_service
            await asyncio.to_thread(two_stage_search_service._ensure_keyword_index)
            logger.info("BM25 keyword index prewarmed at startup")
        except Exception as exc:
            logger.warning("BM25 keyword index prewarm failed (non-fatal, will lazy-build on first search): %s", exc)

    app.state.keyword_prewarm_task = asyncio.create_task(_startup_keyword_prewarm())

    yield

    # ── Shutdown: flush ChromaDB segments (graceful stop) ──────────────
    try:
        from app.services.vector_service import vector_service
        vector_service.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Vector client shutdown failed: %s", exc)

    # ── Shutdown: stop MinerU API ──────────────────────────────────────
    if mineru_manager is not None:
        mineru_manager.stop()

    # ── Shutdown: close Neo4j driver ───────────────────────────────────
    if config.graph_enabled:
        try:
            from app.services.graph_service import graph_service
            graph_service.close()
            logger.info("Neo4j driver closed")
        except Exception:
            pass

    # ── Stop Experience Meditation Scheduler ─────────────────────────
    try:
        from app.services.experience_meditation_service import meditation_scheduler
        await meditation_scheduler.stop()
    except Exception:
        pass

    logger.info("RAG Knowledge Backend stopped.")


from app.version import get_version

app = FastAPI(
    title="RAG Knowledge Backend",
    description="Backend API for RAG Knowledge Platform",
    version=get_version(),
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

origins = config.cors_origins
allow_all = origins == ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if allow_all else origins,
    allow_credentials=not allow_all,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Rate limiting (sliding-window per IP; configurable via config.yml) ──
init_rate_limiter(config._config.get("server", {}))
app.middleware("http")(rate_limit_middleware)

# ── Token auth (2026-09-09): intercepts all /api/* — user tokens, MCP
#    service token, legacy shared token; whitelist = health + auth bootstrap.
#    Registered BEFORE routes so it wraps every endpoint (except health/auth).
app.add_middleware(AuthMiddleware)

# Register routes
app.include_router(health_router)
app.include_router(auth_router)
app.include_router(parse_router)
app.include_router(mineru_router)
app.include_router(search_router)
app.include_router(graph_router)
app.include_router(experience_router)
app.include_router(config_router)
app.include_router(meditation_router)
app.include_router(automation_router)
app.include_router(soul_router)
app.include_router(system_router)
app.include_router(documents_router)


@app.get("/")
async def root():
    return {
        "service": "RAG Knowledge Backend",
        "version": get_version(),
        "docs": "/docs",
        "health": "/api/v1/health",
    }


@app.get("/health", include_in_schema=False)
async def health_root():
    """Root-level health probe (returns 200) for any external watchdog / dev
    tool that polls ``/health`` by convention. Without this, such probes log a
    noisy 404 (the real health endpoint is ``/api/v1/health``). Hidden from
    /docs to avoid clutter — it's just an alias."""
    return {"status": "healthy"}


# ── Publish a contract that matches what the middleware actually enforces ──
# Without this the schema declares no auth at all: /docs shows no Authorize
# button and generated SDKs cannot attach the bearer token.
from app.api.openapi import install_openapi  # noqa: E402

install_openapi(
    app,
    title="RAG Knowledge Backend",
    version=get_version(),
    description=(
        "Backend API for the RAG Knowledge Platform.\n\n"
        "Covers document parsing (MinerU), KB content retrieval (vector + "
        "BM25→vector two-stage), the Neo4j knowledge graph, the experience "
        "lifecycle, scheduled agent jobs (meditation) over a multi-harness "
        "engine registry, and SOUL personas.\n\n"
        "**Authentication** — every `/api/*` route requires a bearer token; "
        "health and the auth-bootstrap endpoints are public."
    ),
)
