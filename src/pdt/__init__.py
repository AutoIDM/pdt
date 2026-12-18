def __getattr__(name: str) -> str:
    # Reading package metadata is slow, and tab completion never needs the version.
    if name != "__version__":
        raise AttributeError(f"module 'pdt' has no attribute {name!r}")
    # A release, or a dev version for a pdt installed from a folder (pdt.version).
    from pdt import version
    value = version.current()
    globals()["__version__"] = value
    return value
