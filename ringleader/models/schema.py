from typing import Any


def strict_object_schema(schema: Any) -> Any:
    # OpenAI strict output requires additionalProperties on every object.
    if not isinstance(schema, dict):
        return schema
    schema = dict(schema)
    if schema.get("type") == "object" and "additionalProperties" not in schema:
        schema["additionalProperties"] = False
    if "properties" in schema:
        schema["properties"] = {k: strict_object_schema(v) for k, v in schema["properties"].items()}
    if "items" in schema:
        items = schema["items"]
        if isinstance(items, list):
            schema["items"] = [strict_object_schema(i) for i in items]
        else:
            schema["items"] = strict_object_schema(items)
    for key in ("$defs", "definitions"):
        if key in schema:
            schema[key] = {k: strict_object_schema(v) for k, v in schema[key].items()}
    return schema
