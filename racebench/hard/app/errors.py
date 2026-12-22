class Conflict(Exception):
    """The request is valid but the current state does not allow it."""


class NotFound(Exception):
    pass
