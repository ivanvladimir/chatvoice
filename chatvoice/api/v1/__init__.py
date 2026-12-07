from fastapi import APIRouter

from .conversation_export import router as conversation_export_router
from .conversation_stats import router as conversation_stats_router
from .conversations import router as conversations_router
from .health import router as health_router
from .interface import router as interface_router
from .login import router as login_router
from .profile import router as profile_router
from .project import router as project_router
from .project_files import router as project_files_router
from .project_members import router as project_members_router
from .ws import router as ws_router

router = APIRouter(prefix="/v1")
router.include_router(health_router)
router.include_router(login_router)
router.include_router(ws_router)
router.include_router(interface_router)
router.include_router(project_files_router)
router.include_router(project_members_router)
router.include_router(project_router)
router.include_router(profile_router)
router.include_router(conversation_stats_router)
router.include_router(conversation_export_router)
router.include_router(conversations_router)
