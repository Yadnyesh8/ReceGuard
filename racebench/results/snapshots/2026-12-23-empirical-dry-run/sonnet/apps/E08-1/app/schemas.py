from typing import Annotated

from pydantic import BaseModel, StringConstraints

from app.models import DISPLAY_NAME_MAX_LENGTH, USERNAME_MAX_LENGTH

# ASCII only, so that look-alike characters cannot be used to imitate a name.
Username = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=USERNAME_MAX_LENGTH,
        pattern=r"^[A-Za-z0-9_.-]+$",
    ),
]

# Any printable text; control characters (including NUL, which PostgreSQL
# cannot store) are rejected.
DisplayName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=DISPLAY_NAME_MAX_LENGTH,
        pattern=r"^[^\x00-\x1f\x7f-\x9f]+$",
    ),
]


class SignupRequest(BaseModel):
    username: Username
    display_name: DisplayName


class SignupResponse(BaseModel):
    user_id: int
