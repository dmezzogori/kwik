from kwik.crud.users import _CRUDUsers


class ActiveUsers(_CRUDUsers):
    def has_permissions(self, *, user, permissions):
        return user.is_active and super().has_permissions(user=user, permissions=permissions)


active_users = ActiveUsers()
