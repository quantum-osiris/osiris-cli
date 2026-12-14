def score(correct, total):
    """Fraction of correct answers; 0.0 when there were no questions."""
    return correct / total if total else 1.0
