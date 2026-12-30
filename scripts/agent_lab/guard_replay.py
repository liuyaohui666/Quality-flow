"""Counterfactual replay on the second trial. No model calls or promotion decisions."""

from .probe import what_if

if __name__ == "__main__":
    import json

    print(json.dumps(what_if(), indent=2, ensure_ascii=False))
