from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.config.config import settings, sync_initial_settings
from app.database.connection import connect_to_db, disconnect_from_db
from app.database.initialization import initialize_database
from app.exception.exceptions import setup_exception_handlers
from app.log.logger import get_application_logger, setup_access_logging
from app.middleware.middleware import setup_middlewares
from app.router.routes import setup_routers
from app.scheduler.scheduled_tasks import start_scheduler, stop_scheduler
from app.service.key.key_manager import get_key_manager_instance
from app.utils.helpers import get_current_version

logger = get_application_logger()

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
STATIC_DIR = PROJECT_ROOT / "app" / "static"
TEMPLATES_DIR = PROJECT_ROOT / "app" / "templates"

# 初始化模板引擎，并添加全局变量
templates = Jinja2Templates(directory="app/templates")


# --- Helper functions for lifespan ---
async def _setup_database_and_config(app_settings):
    """Initializes database, syncs settings, and initializes KeyManager."""
    initialize_database()
    logger.info("Database initialized successfully")
    await connect_to_db()
    await sync_initial_settings()
    await get_key_manager_instance(app_settings.API_KEYS, app_settings.VERTEX_API_KEYS)
    logger.info("Database, config sync, and KeyManager initialized successfully")


async def _shutdown_database():
    """Disconnects from the database."""
    await disconnect_from_db()


def _start_scheduler():
    """Starts the background scheduler."""
    try:
        start_scheduler()
        logger.info("Scheduler started successfully.")
        return True
    except Exception as e:
        # Error text can contain configuration or credentials.
        logger.error("Scheduler startup failed (%s)", type(e).__name__)
        return False


def _stop_scheduler():
    """Stops the background scheduler."""
    stop_scheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Never serve a partially initialized data plane as healthy."""
    app.state.ready = False
    app.state.scheduler_status = "not_started"
    logger.info("Application starting up...")
    try:
        try:
            await _setup_database_and_config(settings)
        except Exception as error:
            logger.critical("Core initialization failed (%s)", type(error).__name__)
            # Avoid printing upstream exception text (may contain credentials).
            raise RuntimeError("Gateway core initialization failed") from None

        app.state.scheduler_status = "running" if _start_scheduler() else "degraded"
        app.state.ready = True
        yield
    finally:
        app.state.ready = False
        logger.info("Application shutting down...")
        try:
            _stop_scheduler()
        except Exception as error:
            logger.warning("Scheduler shutdown failed (%s)", type(error).__name__)
        try:
            await _shutdown_database()
        except Exception as error:
            logger.error("Database cleanup failed (%s)", type(error).__name__)


def create_app() -> FastAPI:
    """
    创建并配置FastAPI应用程序实例

    Returns:
        FastAPI: 配置好的FastAPI应用程序实例
    """

    # 创建FastAPI应用
    current_version = get_current_version()
    app = FastAPI(
        title="RX Balance Gateway API",
        description="RX Balance · Local-first Gemini and OpenAI-compatible gateway development preview",
        version=current_version,
        lifespan=lifespan,
    )

    if not hasattr(app, "state"):
        from starlette.datastructures import State

        app.state = State()
    app.state.ready = False
    app.state.scheduler_status = "not_started"
    # 配置静态文件
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # 配置中间件
    setup_middlewares(app)

    # 配置异常处理器
    setup_exception_handlers(app)

    # 配置路由
    setup_routers(app)

    # 配置访问日志API密钥隐藏
    setup_access_logging()

    return app
