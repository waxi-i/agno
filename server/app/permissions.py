"""Permission modes: which plugin tools a run gets, and whether they ask first.

A tool that changes something is one marked ``requires_confirmation``: a function
decorated with ``@tool(requires_confirmation=True)``, or a Toolkit function listed
in its ``requires_confirmation_tools``. Every other tool only reads.

    readonly  only the read tools
    confirm   every tool; a changing tool pauses the run until the user confirms it
    full      every tool; changing tools run without asking
"""

import copy
from collections import OrderedDict
from typing import Any, Dict, List

from agno.tools.function import Function
from agno.tools.toolkit import Toolkit

MODES = ("readonly", "confirm", "full")
DEFAULT_MODE = "confirm"


def _without_confirmation(function: Function) -> Function:
    copied = function.model_copy()
    copied.requires_confirmation = False
    return copied


def _writes(function: Any) -> bool:
    return isinstance(function, Function) and bool(function.requires_confirmation)


def _adjust_functions(functions: Dict[str, Function], mode: str) -> Dict[str, Function]:
    adjusted: Dict[str, Function] = OrderedDict()
    for name, function in functions.items():
        if not _writes(function):
            adjusted[name] = function
        elif mode == "full":
            adjusted[name] = _without_confirmation(function)
        elif mode == "confirm":
            adjusted[name] = function
    return adjusted


def tools_for_mode(tools: List[Any], mode: str) -> List[Any]:
    """The plugin tools as a run in this mode sees them. The originals are never changed."""
    if mode not in MODES:
        raise ValueError(f"unknown permission mode '{mode}'")
    result: List[Any] = []
    for tool in tools:
        if isinstance(tool, Toolkit):
            toolkit = copy.copy(tool)
            toolkit.functions = _adjust_functions(tool.functions, mode)
            toolkit.async_functions = _adjust_functions(tool.async_functions, mode)
            toolkit.requires_confirmation_tools = [
                name for name in tool.requires_confirmation_tools if mode == "confirm" and name in toolkit.functions
            ]
            result.append(toolkit)
        elif _writes(tool):
            if mode == "full":
                result.append(_without_confirmation(tool))
            elif mode == "confirm":
                result.append(tool)
        else:
            result.append(tool)
    return result


def writing_tool_names(tools: List[Any]) -> List[str]:
    """Names of the tools that change something, for the admin console."""
    names: List[str] = []
    for tool in tools:
        if isinstance(tool, Toolkit):
            names += [name for name, function in tool.functions.items() if _writes(function)]
            names += [name for name in tool.requires_confirmation_tools if name not in names]
        elif _writes(tool):
            names.append(tool.name)
    return names
