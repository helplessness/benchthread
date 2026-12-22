"""The launcher must resolve the instance before importing the application."""

__all__ = ["app", "run_server", "ServerState"]


def __getattr__(name):
    if name not in __all__:
        raise AttributeError(name)
    from .app import ServerState, app, run_server

    globals().update(app=app, ServerState=ServerState, run_server=run_server)
    return globals()[name]
