"""Tests of what counts as a field of an update: what the client has sent, a null too, and nothing else."""

import pytest
from pydantic import BaseModel, ValidationError

from kwik.schemas import RoleUpdate, UserProfileUpdate, UserSelfUpdate
from kwik.schemas.mixins import AtLeastOneFieldMixin

NAME = "Anna"
PASSWORD = "correct horse battery"
NOTHING_GIVEN = "At least one field must be provided for update"


class ProjectUpdate(AtLeastOneFieldMixin):
    """An update of an application, with a column that may be null and a field that has a default."""

    team_id: int | None = None
    notify: bool = True


class AppUpdate(UserProfileUpdate):
    """An update of a user with a column of the application."""

    team_id: int | None = None


class AppSelfUpdate(UserSelfUpdate):
    """The same for one's own account."""

    team_id: int | None = None


@pytest.mark.parametrize("schema", [ProjectUpdate, AppUpdate, AppSelfUpdate])
def test_a_null_alone_is_an_update(schema: type[BaseModel]) -> None:
    """It takes the value away from a column that needs none."""
    changes = schema.model_validate({"team_id": None})

    assert changes.model_dump(exclude_unset=True) == {"team_id": None}


@pytest.mark.parametrize(
    "schema", [ProjectUpdate, AppUpdate, AppSelfUpdate, UserProfileUpdate, UserSelfUpdate, RoleUpdate]
)
@pytest.mark.parametrize("body", [{}, {"unknown": NAME}])
def test_nothing_is_no_update(schema: type[BaseModel], body: dict[str, str]) -> None:
    """Neither what the schema does not have nor the default of a field that was left out."""
    with pytest.raises(ValidationError, match=NOTHING_GIVEN):
        schema.model_validate(body)


@pytest.mark.parametrize("password", [PASSWORD, None])
def test_the_current_password_alone_is_no_update(password: str | None) -> None:
    """It is there for the change of an email, and is none itself."""
    with pytest.raises(ValidationError, match=NOTHING_GIVEN):
        AppSelfUpdate.model_validate({"current_password": password})
    assert AppSelfUpdate.model_validate({"current_password": password, "team_id": None}).team_id is None


@pytest.mark.parametrize(
    ("schema", "field"),
    [(AppUpdate, "name"), (AppUpdate, "is_active"), (AppSelfUpdate, "email"), (RoleUpdate, "is_active")],
)
def test_the_fields_of_kwik_refuse_a_null(schema: type[BaseModel], field: str) -> None:
    """Each of their columns needs a value."""
    with pytest.raises(ValidationError) as caught:
        schema.model_validate({field: None})

    assert [error["loc"] for error in caught.value.errors()] == [(field,)]
