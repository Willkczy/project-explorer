"""Stop with a message the command line prints."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)
