from ..settings import load_settings
from .app import DynamicMCPServer


def create_app():
    return DynamicMCPServer(load_settings()).build_app()
