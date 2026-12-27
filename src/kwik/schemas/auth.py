"""Schemas for the auth session endpoints."""

from pydantic import BaseModel, EmailStr


class RefreshRequest(BaseModel):
    """Request body of ``POST /login/refresh``: the refresh token to exchange."""

    refresh_token: str


class PasswordResetRequest(BaseModel):
    """Request body of ``POST /login/request-password-reset``: the email of the account that is to get a link."""

    email: EmailStr


class ResetTokenCheck(BaseModel):
    """Request body of ``POST /login/check-reset-token``: the token of a link for a new password."""

    token: str
