from fastapi import APIRouter

from app.api.routes.free_access import router as free_access_router
from app.api.routes.free_guest import router as free_guest_router
from app.api.routes.app_update import router as app_update_router

from app.api.routes.health import (
    router as health_router,
)
from app.api.routes.auth import (
    router as auth_router,
)
from app.api.routes.user import (
    router as user_router,
)
from app.api.routes.subscription import (
    router as subscription_router,
)
from app.api.routes.vpn import (
    router as vpn_router,
)
from app.api.routes.payment import (
    router as payment_router,
)
from app.api.routes.trial import (
    router as trial_router,
)
from app.api.routes.support import (
    router as support_router,
)
from app.api.routes.notification import (
    router as notification_router,
)
from app.api.routes.admin import (
    router as admin_router,
)


router = APIRouter(
    prefix="/api/v1",
)


router.include_router(
    health_router
)

router.include_router(
    auth_router
)

router.include_router(
    user_router
)

router.include_router(
    subscription_router
)

router.include_router(
    vpn_router
)

router.include_router(
    payment_router
)

router.include_router(
    trial_router
)

router.include_router(
    support_router
)

router.include_router(
    notification_router
)

router.include_router(
    admin_router
)

router.include_router(free_access_router)
router.include_router(free_guest_router)
router.include_router(app_update_router)
