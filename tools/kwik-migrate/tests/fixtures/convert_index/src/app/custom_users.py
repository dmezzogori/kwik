from kwik.crud.users import _CRUDUsers


class StrictUsers(_CRUDUsers):
    def has_permissions(self, *, user, permissions):
        return True
