from kwik.crud import crud_users
from vendor_framework import Hook

CTX = object()


class PasswordCheck(Hook):
    def check(self, payload):
        return crud_users.get_by_email(email=payload.email, context=CTX)
