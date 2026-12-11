"""Conformance helper for addon packages: call ``check_addon(MyModule)`` from the addon's own tests."""

from .addon import AddonContractError, AddonInfo, validate_addon
from .server.base import ToolModule


def check_addon(module_cls: type) -> AddonInfo:
    """Raise AddonContractError unless the class is a ToolModule that follows the contract."""
    if not (isinstance(module_cls, type) and issubclass(module_cls, ToolModule)):
        raise AddonContractError(f"{module_cls!r} is not a ToolModule subclass.")
    info = validate_addon(module_cls)
    module = module_cls()
    if module.name != info.name:
        raise AddonContractError(f"Module name '{module.name}' differs from info.name '{info.name}'.")
    if tuple(module.requires) != tuple(info.requires):
        raise AddonContractError(f"Module requires {tuple(module.requires)}; info says {tuple(info.requires)}.")
    return info
