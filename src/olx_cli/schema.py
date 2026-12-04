"""Validate the subset of OLX's page state consumed by the CLI."""
import json
from functools import lru_cache
from importlib.resources import files

from .client import Failure


def resource(name):
    return json.loads(files("olx_cli").joinpath("data", name).read_text(encoding="utf-8"))


@lru_cache
def shapes():
    return resource("shapes.json")


def drift(command, field, reason):
    return Failure(4, "drift", f"{command}: {field} {reason}.",
                   "Keep the last verified data and report the changed OLX response shape.")


TYPES = {
    "object": (dict,), "array": (list,), "integer": (int,), "number": (int, float),
    "string": (str,), "boolean": (bool,), "null": (type(None),),
}


def validate(value, kind, command, warnings=None):
    schema = shapes()
    warnings_out = warnings if warnings is not None else []

    def check(value, spec, path):
        if "$ref" in spec:
            spec = schema["$defs"][spec["$ref"].rsplit("/", 1)[1]]
        types = spec["type"]
        types = [types] if isinstance(types, str) else types
        if not any(type(value) in TYPES[name] for name in types):
            raise drift(command, path, "should be " + " or ".join(types))
        if type(value) is int and value < spec.get("minimum", value):
            raise drift(command, path, f"should be at least {spec['minimum']}")
        if type(value) is list:
            for index, item in enumerate(value):
                check(item, spec["items"], f"{path}[{index}]")
        if type(value) is dict:
            required = spec.get("required", [])
            for key, child in spec.get("properties", {}).items():
                field = f"{path}.{key}"
                if key not in value:
                    if key in required:
                        raise drift(command, field, "is missing")
                    warnings_out.append(f"{command}: {field} is missing.")
                    continue
                item = value[key]
                if key not in required and item is None:
                    warnings_out.append(f"{command}: {field} is null.")
                    continue
                try:
                    check(item, child, field)
                except Failure as error:
                    if key in required:
                        raise
                    warnings_out.append(str(error))
                    del value[key]
                else:
                    if key not in required and item in ("", [], {}):
                        warnings_out.append(f"{command}: {field} is empty.")

    check(value, schema["$defs"][kind], "state")
