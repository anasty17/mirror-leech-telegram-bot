from ..mega_client import parse_mega_link


def mega(url, password=""):
    return {"mega": parse_mega_link(url, password)}

