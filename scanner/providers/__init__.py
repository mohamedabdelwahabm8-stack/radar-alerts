"""Data providers. Webull is imported lazily so the SDK stays optional."""
from .alpaca import AlpacaProvider
from .fixture import FixtureProvider


def __getattr__(name):
    if name == "WebullProvider":
        from .webull import WebullProvider
        return WebullProvider
    raise AttributeError(name)


__all__ = ["AlpacaProvider", "FixtureProvider", "WebullProvider"]
