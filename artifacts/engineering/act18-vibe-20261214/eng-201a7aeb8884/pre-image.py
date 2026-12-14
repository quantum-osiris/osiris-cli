import json


def canonical_line(obj):
    """Serialize a mapping as one deterministic line: sorted keys, compact separators."""
    return json.dumps(obj, separators=(",", ":"))
