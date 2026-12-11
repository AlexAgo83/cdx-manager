from importlib import import_module

from .errors import CdxError

__all__ = [
    "ALLOWED_PROVIDERS",
    "CdxError",
    "DEFAULT_PROVIDER",
    "create_session_service",
    "create_session_store",
    "main",
]

_EXPORT_MODULES = {
    "ALLOWED_PROVIDERS": ".session_service",
    "DEFAULT_PROVIDER": ".session_service",
    "create_session_service": ".session_service",
    "create_session_store": ".session_store",
    "main": ".cli",
}


def __getattr__(name):
    module = _EXPORT_MODULES.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value
