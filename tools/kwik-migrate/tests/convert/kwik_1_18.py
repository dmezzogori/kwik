"""
The parameters in kwik 1.18.0 of what becomes a coroutine in 2.0, frozen here because its source becomes that of 2.0.

They are written as in a ``def``, without ``self`` and annotations, and with ``...`` for every default. None stands for
a method that is optional, and that only the docstring of its protocol describes. `create` and `update` of the CRUD
classes for roles and permissions, and `update` of that for users, are inherited in 1.18, and have the parameters of
`AutoCRUD`. This prints the other rows of the table, when it is run in ``tools/kwik-migrate`` with ``uv run python``::

    import ast, io, subprocess, tarfile
    from kwik_migrate.convert.manifest import Manifest

    archive = subprocess.run(["git", "archive", "v1.18.0:src"], capture_output=True, check=True, cwd="../..").stdout
    trees = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        for path in (name for name in files.getnames() if name.endswith(".py")):
            module = path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
            trees[module] = ast.parse(files.extractfile(path).read())

    def parameters(name):
        module = max((module for module in trees if name.startswith(f"{module}.")), key=len)
        node = trees[module]
        for part in name.removeprefix(f"{module}.").replace("<locals>.", "").split("."):
            inner = list(ast.walk(node))
            node = next((n for n in inner if getattr(n, "name", "") == part and hasattr(n, "body")), None)
            if node is None:
                imports = [n for n in inner if isinstance(n, ast.ImportFrom) and part in {a.name for a in n.names}]
                return parameters(f"{imports[0].module}.{part}") if imports else None
        args = node.args
        args.args = [arg for arg in args.args if arg.arg != "self"]
        for arg in (*args.args, *args.kwonlyargs, *filter(None, [args.kwarg])):
            arg.annotation = None
        args.defaults = [ast.Constant(...) for _ in args.defaults]
        args.kw_defaults = [value and ast.Constant(...) for value in args.kw_defaults]
        return ast.unparse(args)

    table = Manifest.load()
    names = {name for name, row in table.symbols.items() if row.name == name and row.fate == "coroutine"}
    names |= {f"{name}.{method}" for name, methods in table.protocols.items() for method in methods}
    for name in sorted(names):
        print(f'    "{name}": {parameters(name)!r},')
"""

PARAMETERS: dict[str, str | None] = {
    "kwik.api.endpoints.login.impersonate": "user_id, user, token, settings, context, store",
    "kwik.api.endpoints.login.is_impersonating": "token",
    "kwik.api.endpoints.login.login_access_token": "form_data, settings, context, store",
    "kwik.api.endpoints.login.logout": "token, store",
    "kwik.api.endpoints.login.refresh": "body, settings, store",
    "kwik.api.endpoints.login.reset_password": "token, password, settings, context, store",
    "kwik.api.endpoints.login.stop_impersonating": "token, settings, context, store",
    "kwik.api.endpoints.login.test_token": "user",
    "kwik.api.endpoints.permissions.create_permission": "permission_in, context",
    "kwik.api.endpoints.permissions.delete_permission": "permission_id, context",
    "kwik.api.endpoints.permissions.purge_all_roles": "permission_id, context",
    "kwik.api.endpoints.permissions.read_available_roles_for_permission": "permission_id, context",
    "kwik.api.endpoints.permissions.read_permission_by_id": "permission_id, context",
    "kwik.api.endpoints.permissions.read_permissions": "q, context",
    "kwik.api.endpoints.permissions.read_roles_by_permission": "permission_id, context",
    "kwik.api.endpoints.permissions.update_permission": "permission_id, permission_in, context",
    "kwik.api.endpoints.roles.assign_permission_to_role": "role_id, assignment, context",
    "kwik.api.endpoints.roles.assign_user_to_role": "role_id, assignment, context, settings",
    "kwik.api.endpoints.roles.available_users_for_role": "role_id, context",
    "kwik.api.endpoints.roles.create_role": "role_in, context",
    "kwik.api.endpoints.roles.delete_role": "role_id, context",
    "kwik.api.endpoints.roles.read_available_permissions_for_role": "role_id, context",
    "kwik.api.endpoints.roles.read_permissions_by_role": "role_id, context",
    "kwik.api.endpoints.roles.read_role_by_id": "role_id, context",
    "kwik.api.endpoints.roles.read_roles": "q, context",
    "kwik.api.endpoints.roles.remove_all_permissions_from_role": "role_id, context",
    "kwik.api.endpoints.roles.remove_all_users_from_role": "role_id, context",
    "kwik.api.endpoints.roles.remove_permission_from_role": "role_id, permission_id, context",
    "kwik.api.endpoints.roles.remove_user_from_role": "role_id, user_id, context",
    "kwik.api.endpoints.roles.update_role": "role_id, role_in, context, settings",
    "kwik.api.endpoints.roles.users_with_role": "role_id, context",
    "kwik.api.endpoints.users.admin_reset_password": "user_id, obj_in, context, settings, token, store",
    "kwik.api.endpoints.users.create_user": "user_in, context",
    "kwik.api.endpoints.users.read_permissions_of_current_user": "user",
    "kwik.api.endpoints.users.read_roles_of_current_user": "user",
    "kwik.api.endpoints.users.read_user_by_id": "user_id, context",
    "kwik.api.endpoints.users.read_user_me": "user",
    "kwik.api.endpoints.users.read_user_permissions": "user_id, context",
    "kwik.api.endpoints.users.read_user_roles": "user_id, context",
    "kwik.api.endpoints.users.read_users": "q, context",
    "kwik.api.endpoints.users.update_my_password": "user, obj_in, context, token, store",
    "kwik.api.endpoints.users.update_myself": "user, user_in, context",
    "kwik.api.endpoints.users.update_password": "user_id, obj_in, context, token, store",
    "kwik.api.endpoints.users.update_user": "user_id, user_in, context, settings",
    "kwik.auth.memory.InMemoryAuthSessionStore.create": "session",
    "kwik.auth.memory.InMemoryAuthSessionStore.get": "session_id",
    "kwik.auth.memory.InMemoryAuthSessionStore.revoke": "session_id, *, at",
    "kwik.auth.memory.InMemoryAuthSessionStore.revoke_user": "user_id, *, at, except_session_id=...",
    "kwik.auth.memory.InMemoryAuthSessionStore.rotate": (
        "session_id, *, expected_token_id, new_token_id, expires_at, rotated_at"
    ),
    "kwik.auth.memory.InMemoryAuthSessionStore.update": "session",
    "kwik.auth.service.open_session": (
        "*, user_id, settings, store, impersonator_user_id=..., parent_session_id=..., now=..."
    ),
    "kwik.auth.service.refresh_session": "*, refresh_token, settings, store, now=...",
    "kwik.auth.service.require_active_session": "*, payload, store, now=...",
    "kwik.auth.service.revoke_session": "*, session_id, store, now=...",
    "kwik.auth.service.revoke_user_sessions": "*, user_id, store, except_session_id=..., now=...",
    "kwik.auth.store.AuthSessionStore.create": "session",
    "kwik.auth.store.AuthSessionStore.get": "session_id",
    "kwik.auth.store.AuthSessionStore.revoke": "session_id, *, at",
    "kwik.auth.store.AuthSessionStore.revoke_user": None,
    "kwik.auth.store.AuthSessionStore.rotate": "session_id, *, expected_token_id, new_token_id, expires_at, rotated_at",
    "kwik.auth.store.AuthSessionStore.update": "session",
    "kwik.crud.autocrud.AutoCRUD.create": "*, obj_in, context",
    "kwik.crud.autocrud.AutoCRUD.create_if_not_exist": "*, obj_in, context, filters, raise_on_error=...",
    "kwik.crud.autocrud.AutoCRUD.delete": "*, entity_id, context",
    "kwik.crud.autocrud.AutoCRUD.get": "*, entity_id, context",
    "kwik.crud.autocrud.AutoCRUD.get_if_exist": "*, entity_id, context",
    "kwik.crud.autocrud.AutoCRUD.get_multi": "*, skip=..., limit=..., sort=..., context, **filters",
    "kwik.crud.autocrud.AutoCRUD.update": "*, entity_id, obj_in, context",
    "kwik.crud.permissions.CRUDPermission.create": "*, obj_in, context",
    "kwik.crud.permissions.CRUDPermission.delete": "*, entity_id, context",
    "kwik.crud.permissions.CRUDPermission.get_by_name": "*, name, context",
    "kwik.crud.permissions.CRUDPermission.get_roles_assignable_to": "*, permission, context",
    "kwik.crud.permissions.CRUDPermission.get_roles_assigned_to": "*, permission",
    "kwik.crud.permissions.CRUDPermission.purge_all_roles": "*, permission_id, context",
    "kwik.crud.permissions.CRUDPermission.update": "*, entity_id, obj_in, context",
    "kwik.crud.roles.CRUDRole.assign_permission": "*, role, permission, context",
    "kwik.crud.roles.CRUDRole.assign_user": "*, role, user, context",
    "kwik.crud.roles.CRUDRole.create": "*, obj_in, context",
    "kwik.crud.roles.CRUDRole.get_by_name": "*, name, context",
    "kwik.crud.roles.CRUDRole.get_permissions_assignable_to": "*, role, context",
    "kwik.crud.roles.CRUDRole.get_permissions_assigned_to": "*, role",
    "kwik.crud.roles.CRUDRole.get_users_with": "*, role",
    "kwik.crud.roles.CRUDRole.get_users_without": "*, role_id, context",
    "kwik.crud.roles.CRUDRole.remove_all_permissions": "*, role, context",
    "kwik.crud.roles.CRUDRole.remove_all_users": "*, role, context",
    "kwik.crud.roles.CRUDRole.remove_permission": "*, role, permission, context",
    "kwik.crud.roles.CRUDRole.remove_user": "*, role, user, context",
    "kwik.crud.roles.CRUDRole.update": "*, entity_id, obj_in, context",
    "kwik.crud.users._CRUDUsers.admin_reset_password": "*, user_id, password, context",
    "kwik.crud.users._CRUDUsers.authenticate": "*, email, password, context",
    "kwik.crud.users._CRUDUsers.change_password": "*, user_id, obj_in, context",
    "kwik.crud.users._CRUDUsers.create": "*, obj_in, context",
    "kwik.crud.users._CRUDUsers.create_if_not_exist": "*, obj_in, context, filters, raise_on_error=...",
    "kwik.crud.users._CRUDUsers.get_by_email": "*, email, context",
    "kwik.crud.users._CRUDUsers.get_permissions": "*, user",
    "kwik.crud.users._CRUDUsers.get_roles": "*, user",
    "kwik.crud.users._CRUDUsers.has_permissions": "*, user, permissions",
    "kwik.crud.users._CRUDUsers.has_roles": "*, user, roles",
    "kwik.crud.users._CRUDUsers.reset_password": "*, email, password, context",
    "kwik.crud.users._CRUDUsers.update": "*, entity_id, obj_in, context",
    "kwik.dependencies.api_key._verify_api_key": "*, request, x_api_key=..., session",
    "kwik.dependencies.context._get_no_user_context": "session",
    "kwik.dependencies.context._get_user_context": "session, user",
    "kwik.dependencies.filter_query._filters": "filter_key=..., value=...",
    "kwik.dependencies.list_query._list_query": "pagination, sort, filters",
    "kwik.dependencies.pagination._parse_pagination_parameters": "request, skip=..., limit=...",
    "kwik.dependencies.permissions.forbid_privilege_escalation": "*, actor, settings, target=..., permissions=...",
    "kwik.dependencies.permissions.has_permission.<locals>.check_permissions": "user",
    "kwik.dependencies.settings._get_settings": "request",
    "kwik.dependencies.sorting_query._parse_sorting_query": "sorting=...",
    "kwik.dependencies.token._bearer_token": "credentials",
    "kwik.dependencies.token._get_auth_session_store": "request",
    "kwik.dependencies.token.get_token": "raw_token, settings, store",
    "kwik.dependencies.users._get_current_user": "token, session",
    "kwik.dependencies.users._resolve_current_user": "request, raw_token, settings, session, store",
    "kwik.security._assert_acting_account_active": "*, user, payload, session",
    "kwik.security.authenticate_from_token": "*, token, settings, session, store=...",
    "kwik.security.verify_password_reset_token": "token, settings, context",
    "kwik.testing.client.IdentityAwareTestClient.delete_as": "user, url, **kwargs",
    "kwik.testing.client.IdentityAwareTestClient.get_as": "user, url, **kwargs",
    "kwik.testing.client.IdentityAwareTestClient.patch_as": "user, url, **kwargs",
    "kwik.testing.client.IdentityAwareTestClient.post_as": "user, url, **kwargs",
    "kwik.testing.client.IdentityAwareTestClient.put_as": "user, url, **kwargs",
    "kwik.testing.client.IdentityAwareTestClient.token_for": "user",
    "kwik.testing.fixtures.core_fixtures.seed_admin_user": "*, session, settings",
    "kwik.testing.scenario.Scenario.build": "*, session, admin_user=...",
}
