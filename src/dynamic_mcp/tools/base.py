"""Base classes for config-driven query tools: handlers, multi-step steps, and their registry."""

import re
from typing import Any, Dict, List, Optional

# Placeholder pattern: {{ name }}. Injects caller params into a stored config template.
TOKEN_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def substitute_params(template: Any, params: Dict[str, Any]) -> Any:
    """Recursively substitute {{name}} placeholders in a config template.

    - A whole-value token ("{{count}}") is replaced with the param's native type
      (int/bool/list/dict preserved).
    - An embedded token ("prefix-{{id}}") does string interpolation.
    Raises KeyError if a referenced placeholder was not supplied.
    """
    if isinstance(template, dict):
        return {k: substitute_params(v, params) for k, v in template.items()}
    if isinstance(template, list):
        return [substitute_params(v, params) for v in template]
    if isinstance(template, str):
        whole = TOKEN_RE.fullmatch(template.strip())
        if whole:
            key = whole.group(1)
            if key not in params:
                raise KeyError(f"missing pipeline parameter '{key}'")
            return params[key]

        def _repl(match: "re.Match") -> str:
            key = match.group(1)
            if key not in params:
                raise KeyError(f"missing pipeline parameter '{key}'")
            return str(params[key])

        return TOKEN_RE.sub(_repl, template)
    return template


def coerce_param_value(value, type_str):
    """Coerce a declared parameter value to its declared type.

    A value can arrive as a string, from a JSON tool call or a stored default, which breaks
    numeric aggregation stages ($limit: "100"). Returns the value unchanged on any failure
    or unknown type.
    """
    if value is None or not isinstance(type_str, str):
        return value
    t = type_str.strip().lower()
    try:
        if t in ("int", "integer") and not isinstance(value, bool):
            return int(value)
        if t in ("float", "number", "double", "decimal"):
            return float(value)
        if t in ("bool", "boolean"):
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
    except (ValueError, TypeError):
        return value
    return value


class QueryComponent:
    """What handlers and steps share: the data-domain database and the embedding/rerank client."""

    mongo = None  # MongoDBQueryServer for the data domain
    llm = None  # client with generate_embedding() and rerank()
    registry = None  # the HandlerRegistry this component was added to

    def bind(self, mongo, llm) -> None:
        self.mongo = mongo
        self.llm = llm

    async def embed(self, query_text: str) -> tuple:
        """Embed a query. Returns (vector, raw result); the vector is None when the result is unusable."""
        result = await self.llm.generate_embedding(query_text)
        vector = result.get("vector") if isinstance(result, dict) else result
        if not vector or not isinstance(vector, list):
            vector = None
        return vector, result


class QueryHandler(QueryComponent):
    """One kind of config-driven tool. A tool config selects it with ``"handler": "<name>"``.

    ``run`` is the tool itself: its signature becomes the tool's MCP input schema. The class
    attributes say which arguments come from the tool config and not from the caller.
    """

    name = ""
    aliases = ()  # other "handler" values that select this class
    needs_collection = True  # reject a tool whose config has no 'collection'
    config_fields = ()  # taken from the tool config whenever it sets them
    required_fields: Dict[str, str] = {}  # {field: what it is}; must be non-blank after the config is applied
    hidden_fields = ()  # never shown to callers and never taken from them

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # Argument-validation errors quote the function name; make it the handler's, not "run".
        if cls.name and "run" in cls.__dict__:
            cls.run.__name__ = cls.name

    async def run(self, **kwargs) -> Dict[str, Any]:
        raise NotImplementedError

    def prepare(self, tool_name: str, cfg: dict, kwargs: dict) -> dict:
        """Apply the tool config to a call's arguments. Mutates and returns kwargs.

        The stored config is the only source for what it sets; a caller cannot override it.
        """
        self.discard_hidden(cfg, kwargs)
        self.apply_collection(tool_name, cfg, kwargs)
        for field in self.config_fields:
            if cfg.get(field) is not None:
                kwargs[field] = cfg[field]
        for field, meaning in self.required_fields.items():
            if not kwargs.get(field) or not str(kwargs.get(field)).strip():
                raise ValueError(
                    f"Tool '{tool_name}' (handler: '{cfg.get('handler', tool_name)}') has no valid "
                    f"'{field}' in its config. Add '{field}' ({meaning}) to the tool's config entry in MongoDB."
                )
        return kwargs

    def hidden_parameters(self, cfg: dict) -> set:
        """Parameters to leave out of the listed schema for a tool with this config."""
        return set(self.hidden_fields)

    def discard_hidden(self, cfg: dict, kwargs: dict) -> None:
        """Drop any value the caller sent for a parameter that is hidden from callers."""
        for field in self.hidden_parameters(cfg):
            kwargs.pop(field, None)

    def apply_collection(self, tool_name: str, cfg: dict, kwargs: dict) -> None:
        """Use the config's collection when it has one; otherwise the caller's, if the handler needs one."""
        collection = cfg.get("collection")
        if collection and str(collection).strip():
            kwargs["collection"] = collection
            return
        current = kwargs.get("collection")
        if self.needs_collection and (current is None or not str(current).strip()):
            raise ValueError(
                f"Tool '{tool_name}' (handler: '{cfg.get('handler', tool_name)}') has no valid "
                f"'collection' field in its config. Add 'collection' to the tool's config entry in MongoDB."
            )

    def fold_params(self, cfg: dict, kwargs: dict, keep=("params",)) -> None:
        """Gather the tool's declared parameters into kwargs['params'], with defaults and types applied.

        Declared parameters arrive as top-level arguments on in-process calls and pre-nested
        under 'params' over MCP. Names in ``keep`` stay top-level.
        """
        declared = cfg.get("parameters", {}) or {}
        params = dict(kwargs.get("params") or {})
        for pname, pinfo in declared.items():
            if pname in kwargs and pname not in keep:
                params[pname] = kwargs.pop(pname)
            elif pname not in params and isinstance(pinfo, dict) and pinfo.get("default") is not None:
                params[pname] = pinfo.get("default")
            if pname in params and isinstance(pinfo, dict):
                params[pname] = coerce_param_value(params[pname], pinfo.get("type"))
        kwargs["params"] = params


class QueryStep(QueryComponent):
    """One kind of step in a multi-step function. A step selects it with ``"uses": "<name>"``."""

    uses = ""
    aliases = ()  # other "uses" values that select this class
    token_fields = ()  # step fields that may hold {{placeholders}}; checked when a function is defined

    def validate(self, step: dict, label: str) -> List[str]:
        """Return the problems with a step's config. Must not run anything."""
        return []

    async def run(self, step: dict, binds: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Run the step and return its raw rows (native BSON types, not serialized)."""
        raise NotImplementedError


class HandlerRegistry:
    """The handlers and steps available to one data domain."""

    def __init__(self):
        self._handlers: Dict[str, QueryHandler] = {}
        self._steps: Dict[str, QueryStep] = {}

    def add_handler(self, handler: QueryHandler) -> None:
        self._add(self._handlers, handler, (handler.name, *handler.aliases), "handler")

    def add_step(self, step: QueryStep) -> None:
        self._add(self._steps, step, (step.uses, *step.aliases), "step")

    def _add(self, table: dict, component: QueryComponent, names: tuple, kind: str) -> None:
        for name in names:
            if not name:
                raise ValueError(f"A query {kind} must set a name: {type(component).__name__}.")
            if name in table:
                raise ValueError(f"Query {kind} '{name}' is already registered.")
        for name in names:
            table[name] = component
        component.registry = self

    def handler(self, name: str) -> Optional[QueryHandler]:
        return self._handlers.get(name)

    def step(self, uses: str) -> Optional[QueryStep]:
        return self._steps.get(uses)

    def handler_names(self) -> List[str]:
        return sorted(self._handlers)

    def step_names(self) -> List[str]:
        return sorted(self._steps)

    def token_fields(self) -> set:
        """Every step field that some registered step fills from {{placeholders}}."""
        return {field for step in self._steps.values() for field in step.token_fields}

    def bind(self, mongo, llm) -> None:
        """Give every handler and step the data-domain database and the model client."""
        for component in (*self._handlers.values(), *self._steps.values()):
            component.bind(mongo, llm)
