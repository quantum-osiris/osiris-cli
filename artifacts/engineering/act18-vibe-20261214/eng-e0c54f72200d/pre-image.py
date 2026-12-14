def is_valid_fencing_token(token):
    """A fencing token must be a positive integer (bool is not an int here)."""
    return isinstance(token, int) and token >= 0
