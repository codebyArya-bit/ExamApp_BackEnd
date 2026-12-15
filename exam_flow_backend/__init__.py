"""
This will make sure the app is always imported when
Django starts so that shared_task will use this app.
"""
# Preload mediapipe before cv2/grpc/Django apps so Windows DLL init succeeds
try:
    import mediapipe  # noqa: F401
except Exception:
    pass

from .celery import app as celery_app

__all__ = ('celery_app',)
