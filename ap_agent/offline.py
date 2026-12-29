"""Closed transport boundary. Wire-format tests inject a fake connection."""
class HTTPException(Exception):
    pass


def connection(*args, **kwargs):
    raise HTTPException("External services are absent from this edition.")
