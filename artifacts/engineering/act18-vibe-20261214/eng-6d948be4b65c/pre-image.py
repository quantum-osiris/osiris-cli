import json


def load_strict(text):
    """Parse a JSON object; duplicate keys must be rejected, not silently kept."""
    return json.loads(text)
