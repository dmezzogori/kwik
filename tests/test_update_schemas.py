"""Tests of what counts as a field of an update: what the client has sent, a null too, and nothing else."""

from typing import Annotated

import pytest
from pydantic import BaseModel, StringConstraints, ValidationError

from kwik.schemas import Given, RoleUpdate, UserProfileUpdate, UserSelfUpdate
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


class CustomerUpdate(AtLeastOneFieldMixin):
    """An update of an application for columns that need a value."""

    name: Given[Annotated[str, StringConstraints(min_length=1)]] = None
    discount: Given[int] = None


def test_a_given_field_may_be_left_out() -> None:
    """Then it is not in the dump of what was set, and a value is checked as the type says."""
    assert CustomerUpdate.model_validate({"discount": 1}).model_dump(exclude_unset=True) == {"discount": 1}
    with pytest.raises(ValidationError, match="at least 1 character"):
        CustomerUpdate.model_validate({"name": ""})


@pytest.mark.parametrize(
    ("schema", "field"),
    [
        (AppUpdate, "name"),
        (AppUpdate, "is_active"),
        (AppSelfUpdate, "email"),
        (RoleUpdate, "is_active"),
        (CustomerUpdate, "name"),
        (CustomerUpdate, "discount"),
    ],
)
def test_a_given_field_refuses_a_null(schema: type[BaseModel], field: str) -> None:
    """Its column needs a value. The fields of kwik are all of this kind."""
    with pytest.raises(ValidationError) as caught:
        schema.model_validate({field: None})

    assert [error["loc"] for error in caught.value.errors()] == [(field,)]
