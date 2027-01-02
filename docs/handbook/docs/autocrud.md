---
title: AutoCRUD
description: How AutoCRUD works and how to use it effectively in Kwik
---

AutoCRUD gives you a complete, consistent CRUD surface for your models without the boilerplate. It pairs cleanly with Kwik’s dependencies and patterns so you can focus on business logic.

## Quick Mental Model {#mental-model}

- Define a small subclass of `AutoCRUD` per model.
- Pass a `context` (session + user) to every call, and `await` it: every method that reaches the database is a coroutine.
- Get stable list endpoints with pagination, sorting, and filters out of the box.
- Let AutoCRUD set audit fields automatically when a user is available.

## The Generics Explained {#generics}

AutoCRUD’s type parameters define how it operates:

```python
from kwik.crud import AutoCRUD
from kwik.crud.context import UserCtx


class MyCRUD(AutoCRUD[UserCtx, Model, CreateSchema, UpdateSchema, int]): ...
```

- `Ctx`: one of `UserCtx`, `NoUserCtx`, or `MaybeUserCtx` from `kwik.crud.context`, or a context [with your own user](own-models.md#types), as `Context[User]`.
- `Model`: your SQLAlchemy model (subclass of `kwik.models.Base`).
- `CreateSchema` / `UpdateSchema`: Pydantic models used for input.
- `PkType`: the primary key type, usually `int`.

Important:

- If your model has audit columns (`creator_user_id`, `last_modifier_user_id`), you must use `UserCtx`, or a context with [your own user](own-models.md#types), which is never None. AutoCRUD validates this at construction and raises a `ValueError` otherwise.
- AutoCRUD takes the model type from the generics, so a class without them cannot be constructed. A base class of yours may leave it open: `class Repository[M: Base](AutoCRUD[UserCtx, M, ...])`. What nobody names is the default of the parameter, or else its bound, if that is a model. The constructor takes no arguments: `MyCRUD()`. Write a class statement, and not `Repository[Product]()`: Python tells that object its brackets too late, and it is refused.

## Context and Audit Fields {#context-audit}

AutoCRUD inspects your model for audit columns:

- If found, it will set `creator_user_id` on `create()` and `last_modifier_user_id` on `update()` when `context.user` is present.
- If you try to use `NoUserCtx`, `MaybeUserCtx` or `Context[User | None]` with a model that has audit columns, AutoCRUD raises a `ValueError` at instantiation time.
- Rows that your own code writes, without AutoCRUD, can have [who created and changed them](database.md#audit-user) too.

Example behavior (simplified):

```python
# sets creator_user_id if available
db_obj = await crud.create(obj_in=create_schema, context=context)
# sets last_modifier_user_id if available
db_obj = await crud.update(entity_id=42, obj_in=update_schema, context=context)
```

## Listing: Pagination, Sorting, Filters {#listing}

`get_multi()` implements the standard list flow with validation:

```python
count, rows = await crud.get_multi(
    context=context,
    skip=0,
    limit=100,
    sort=[("id", "desc")],
    status="active",  # any allowed filter field
)
```

Notes:

- Sorting uses a list of `(field, direction)` pairs. Rows with equal values come in the order of the primary key(s), so that pages neither repeat nor leave out a row. When no sort is given, that is the order, after the one of [`list_default_sort`](#expressions).
- Filters are passed as keyword arguments. AutoCRUD validates both sort and filter fields; invalid ones raise `BadRequestError`, a 400 for the client. So does a value that the column cannot hold: a text for a number, a number out of its range, a word that an enum does not have, or a text with a NUL character. For a network or MAC address (`INET`, `CIDR`, `MACADDR`) the list asks PostgreSQL with a small statement before; `filtered()` sends nothing, so there such a value is an error of your statement.
- Columns of JSON, ranges, `MONEY`, `TSVECTOR`, `HSTORE`, `OID` and `BIT` cannot be filtered by the texts of a query, nor can a list be sorted by a `JSON` column. A client gets the same `400` as for a field that is not allowed, also with `ALL_FIELDS`.
- In routes, prefer the `ListQuery` dependency to build these parameters consistently:

```python
from kwik.dependencies import ListQuery, UserContext
from kwik.schemas import Page, Paginated


@router.get("/", response_model=Paginated[MyProfile])
async def read_items(q: ListQuery, context: UserContext) -> Page[MyModel]:
    total, data = await crud.get_multi(context=context, **q)
    return {"total": total, "data": data}
```

`Paginated` is the schema of the response, and `Page` the type of what the endpoint returns, before it is serialized.

`limit` may be at most the setting `PAGINATION_MAX_LIMIT`, 1000 by default. A route that needs another bound gets a dependency of its own, whose bound the OpenAPI document shows:

```python
from typing import Annotated

from fastapi import Depends
from kwik.dependencies import PaginationParameters, bounded_pagination

ExportPage = Annotated[PaginationParameters, Depends(bounded_pagination(max_limit=5000))]


@router.get("/export", response_model=Paginated[MyProfile])
async def export_items(page: ExportPage, context: UserContext) -> Page[MyModel]:
    total, data = await crud.get_multi(context=context, **page)
    return {"total": total, "data": data}
```

### A list of a statement of your own {#own-statement}

`get_multi()` lists the whole table. For a list of some of its rows, write the select, and give it to `paginate()`. It returns the total and the page by the same rules: the filters are checked and converted, the sort is checked, and the [options for lists](#options) are loaded.

```python
from typing import Any

from sqlalchemy import select

from kwik.crud import AutoCRUD, UserCtx


class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    list_allowed_fields = {"id", "name", "status"}

    async def in_store(self, store_id: int, /, *, context: UserCtx, **query: Any) -> tuple[int, list[Product]]:
        in_stock = select(Stock.product_id).where(Stock.store_id == store_id)
        return await self.paginate(select(Product).where(Product.id.in_(in_stock)), context=context, **query)


@router.get("/stores/{store_id}/products", response_model=Paginated[ProductRead])
async def read_products(store_id: int, q: ListQuery, context: UserContext) -> Page[Product]:
    total, data = await crud_products.in_store(store_id, context=context, **q)
    return {"total": total, "data": data}
```

- **The statement selects the model, each row once.** A join to several rows, as to the stock of each store, repeats the product: the total and the pages are wrong then. Ask with `Product.id.in_(...)`, as here, or with `exists()`. A join to one row, as to the brand of a product, is fine.
- **It has no `LIMIT`, `OFFSET` or `DISTINCT`**: these go into the `in_(...)` too. `paginate()` raises `TypeError` for them, and for a select of anything else than the model, such as an alias of it.
- **It locks no rows.** A `with_for_update()` raises `TypeError`, since the count would lock every row that matches. Lock the rows of the page after you have read them.
- **An order of the statement** counts when the client asks for none, before [`list_default_sort`](#expressions). The primary key comes last in any case.
- **Loader options of the statement** stay beside those of the class for lists, so a list can load more than the others do. It cannot load the same relationship in another way: SQLAlchemy raises an error for that. A condition goes into `where()`: the total does not see a `with_loader_criteria()` of the statement, only one of the class.
- **Parameters of your method** come before a `/`, as `store_id` here. Without it a client could send `?filter_key=store_id`, and the request would end with an error 500.
- **To leave a filter out, do not give it.** `status=None` finds the rows that have no status.
- **`limit=None`** gives all rows, as for an export.

`filtered()` returns a statement with the filters and the [search](#search) of a list, checked in the same way, and sends nothing. The statement may select whatever it needs of the model. So "select all" on a screen gets the ids of every match, on all pages:

```python
from kwik.dependencies import Filters, Search


@router.get("/ids")
async def read_product_ids(filters: Filters, search: Search, context: UserContext) -> list[int]:
    matching = crud_products.filtered(select(Product.id), search=search, **filters)
    return list(await context.session.scalars(matching))
```

`filtered()` also applies the [criteria](#criteria) of the class for lists, and you may run its statement inside of another one. SQLAlchemy drops the options of a statement there, a `with_loader_criteria` among them, so a criteria that limits `Product`, also one for a base class or a mixin of it, is a condition in the `WHERE` of the statement:

```python
from sqlalchemy.orm import with_loader_criteria


class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    select_options = (with_loader_criteria(Product, Product.status != "withdrawn"),)


crud_products = ProductCRUD()

stock_on_sale = select(Stock).where(Stock.product_id.in_(crud_products.filtered(select(Product.id))))
```

- **The statement has to select from `Product` itself.** With an alias of it alone, or with `Product` in a subquery alone, `filtered()` raises `TypeError`: the condition would say nothing about the rows that are selected, and only join the table of `Product` to them. An alias beside `Product` is fine.
- **The condition is in `WHERE`**, also when `Product` is outer-joined: a row that has no product goes then.
- **A criteria on another class** stays an option, and a subclass of `Product` is another class too. It counts where SQLAlchemy puts it, as in a join or a subquery of a statement that you run as it is, and not inside of another statement. Write the condition there yourself: `Product.reviews.any(Review.status != "withdrawn")` instead of `Product.reviews.any()`.
- **An alias beside `Product`, or a subquery of your own on `Product`,** needs a condition of its own, since `filtered()` adds one for `Product` itself alone. SQLAlchemy applies the criteria to the subquery, and with `include_aliases=True` to the alias, but only in a statement that you run as it is: inside of another one the same statement gives other rows.
- **A model with two tables**, as a `Book` that has one of its own beside that of `Product`, may need `crud_books.filtered(select(Book.id).correlate(None))` inside of a statement that selects from `Book` too: without it SQLAlchemy raises an error about "auto-correlation".

### Fields that are no column {#expressions}

A table on a screen often shows more than the columns of the model, such as the name of the brand of a product. To sort and filter by such a value, give it a name in `list_expressions`:

```python
from sqlalchemy import Integer, func, select

brand_name = select(Brand.name).where(Brand.id == Product.brand_id).correlate(Product).scalar_subquery()


class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    list_allowed_fields = {"id", "name", "status", "brand_name", "name_length"}
    list_expressions = {
        "brand_name": brand_name,
        "name_length": func.length(Product.name, type_=Integer),
    }
    list_default_sort = (("brand_name", "asc"), ("name", "asc"))
```

`?sorting=brand_name:desc` and `?filter_key=brand_name&value=Acme` work then as for a column, in `get_multi()`, `paginate()` and `filtered()`. A name that `list_allowed_fields` does not have is for your own code, as in `list_default_sort`. `ALL_FIELDS` allows the columns only.

- **An expression has one value for each row of the model.** For a related row that is a subquery, tied to the model by its `where`. Write `correlate(Product)`, so that it also works in a statement that joins the brand. PostgreSQL runs it for the rows that it filters or sorts, which can be all of them. It cannot filter by a window function, so leave the name of one out of `list_allowed_fields`.
- **An expression that clients may use needs a type**, or the value of a filter could not be read. SQLAlchemy knows it for a column and for a subquery of one. Most functions need `type_=`.
- **A hybrid property needs no entry**: `list_allowed_fields` and `list_default_sort` take its name as it is. An entry with the name of an attribute of the model is refused, and so is one named like a parameter of a list, such as `limit`. For a column with such a name, take another one here: `{"max_items": Product.limit}`.

**`list_default_sort`** is the order when the client asks for none: pairs of a field and `"asc"` or `"desc"`. An order of [your own statement](#own-statement) comes before it, and the primary key after it. It may name what clients cannot sort by.

All of them are checked when the CRUD object is made, so a wrong name is a `ValueError` at the start of the application.

### Search {#search}

`list_search_fields` names the fields that a search looks in: columns, hybrid properties and [`list_expressions`](#expressions) that are texts. `Search` reads the text from `?search=`, and `paginate()` takes it:

```python
from kwik.dependencies import ListQuery, Search, UserContext


class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    list_allowed_fields = {"id", "name", "status"}
    list_expressions = {"brand_name": brand_name}
    list_search_fields = ("name", "brand_name")


@router.get("/", response_model=Paginated[ProductRead])
async def read_products(q: ListQuery, search: Search, context: UserContext) -> Page[Product]:
    total, data = await crud_products.paginate(select(Product), search=search, context=context, **q)
    return {"total": total, "data": data}
```

- **What it finds:** the rows that have the text in one of the fields, whatever the case. The spaces around it do not count, and an empty search is none. `%` and `_` stand for themselves. A search goes together with the filter, the sort and the page of the same request, and with a statement of your own. `filtered()` takes it too.
- **What it does not find:** the words of a text in two fields. Nobody finds `Acme lamp` when `Acme` is the brand and `lamp` the name. Give both in one a name in `list_expressions`, such as `"full_name": brand_name + literal(" ", String) + Product.name`, and search in that. A row where one of the two is missing has no such value: put `func.coalesce(brand_name, "")` in its place if there are such rows.
- **What clients can learn:** whoever may use the search can read a field letter by letter, also one that the response leaves out. So name only what it shows. `list_allowed_fields` does not matter here.
- **The errors:** a search of more than 100 characters answers `422`. A class without `list_search_fields` answers `400`, and a warning in the log says what to set. A field that is no text, such as a number or an enum, raises `ValueError` when the CRUD object is made: give a `cast(Product.number, String)` a name, and search in that. Kwik cannot tell this of a hybrid property, a synonym and a function without a type: if they are no texts, the first search is an error 500.
- **A column with a type of your own**, a `TypeDecorator`, is searched as it is stored, and not as Python reads it.
- **The case of letters** goes by the database: one with the `LC_CTYPE` `C` or `POSIX` knows only that of `a` to `z`. The official image of PostgreSQL has `en_US.utf8`, which knows `É` and `é` too.

PostgreSQL reads the whole table for a search. That is quick for some ten thousand rows. For more, make a trigram index on **each** column that is searched, since one without it is enough for the whole table to be read:

```python
from sqlalchemy import Index


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        Index("ix_products_name_trgm", "name", postgresql_using="gin", postgresql_ops={"name": "gin_trgm_ops"}),
    )
```

A migration has to run `CREATE EXTENSION IF NOT EXISTS pg_trgm` before it. The index helps from three characters on, and not for a subquery such as `brand_name`.

### Sorting without a CRUD class {#sort-query}

For a list that no CRUD class has, `sort_query` applies an order to any select. It raises `BadRequestError` for a field that is no mapped column of the model, and does not read `list_allowed_fields`, so check those first if you restrict sorting:

```python
from kwik.crud import sort_query

stmt = select(Product).where(Product.status == "active")
if sort:
    stmt = sort_query(model=Product, stmt=stmt, sort=sort)
```

## Core Methods {#methods}

All of them but `filtered()` are coroutines. They take keyword arguments only, except for the statement of `paginate()` and `filtered()`.

- `get(entity_id, context, options=None)` → Model | None: Fetch by id, with [`options`](#options) for this call. No row has an id that is too large for its column, so that is `None` too, and not an error of PostgreSQL.
- `get_if_exist(entity_id, context, options=None)` → Model: The same, or raise `EntityNotFoundError`.
- `get_multi(context, skip=0, limit=100, sort=None, **filters)` → `(count, list[Model])`: List with pagination/sorting/filters.
- `paginate(statement, context, skip=0, limit=100, sort=None, search=None, **filters)` → `(count, list[Model])`: The same for the rows that [a statement of your own](#own-statement) selects, with a [search](#search).
- `filtered(statement, search=None, **filters)` → `Select`: The statement with the filters and the search of a list, [for every match without a page](#own-statement). No coroutine.
- `create(obj_in, context)` → Model: Insert a new row; applies `creator_user_id` if available.
- `create_if_not_exist(obj_in, context, filters: dict[str, str], raise_on_error=False)` → Model: Insert or return existing; raises `DuplicatedEntityError` if `raise_on_error=True` and a match exists. When another transaction creates the user, role or permission at the same time, `crud_users`, `crud_roles` and `crud_permissions` return that one. The names of roles and permissions are stored in lower case and without spaces around them, and the domain of an email in lower case. The three find a row here also by the name or the email as you wrote it, and so does `get_by_name`. `crud_users.get_by_email` compares exactly with the email that is stored.
- `update(entity_id, obj_in, context)` → Model: Update a row with the fields that the client has sent; applies `last_modifier_user_id` if available. In its schema write `name: Given[str] = None`, with `Given` of `kwik.schemas`, for a column that needs a value: the client may leave the field out, and a null is a 422. With `str | None` a null reaches the column, and takes its value away if the column may be empty. An update can also [replace a collection](#replace).
- `create_from_values(values, context)` and `update_from_values(entity_id, values, context)` → Model: The same from a mapping of attributes to values, [for what the server decides](#server-values).
- `delete(entity_id, context, options=())` → Model: Delete and return the deleted object, [without its relationships](#options) unless `options` name them.

`create()` and `update()` flush the row and return it read again from the database, so the values that the database made, such as `id` and `creation_time`, can be read at once. None of the methods commits: the [request does](writing-endpoints.md#dependencies).

### Values of the server {#server-values}

A row often has columns that no client may set, such as a position or a status, or its schema has a field that is no column. Put the values together in an override of `create()` and hand them on with `create_from_values()`, which does all that `create()` does after the schema: it applies `creator_user_id`, flushes the row and reads it again.

```python
class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    async def create(self, *, obj_in: ProductCreate, context: UserCtx) -> Product:
        values = obj_in.model_dump(include={"name", "price"}) | {"status": "draft"}
        return await self.create_from_values(values=values, context=context)
```

`update_from_values()` is the same for `update()`. Nothing checks the values. So name the fields that you take from the schema, as with `include` here: the whole `model_dump()` has whatever a client has added to a schema with `extra="allow"`. A name that the model does not have raises `TypeError`. The two do not call `create()` and `update()`: `crud_users.create_from_values()` would not hash a password.

### Duplicates {#duplicates}

A check before a write does not see what another request writes at the same time; a unique constraint does. With `refuse_duplicates = True`, the methods that create and update a row raise `DuplicatedEntityError`, a 409, when a unique constraint or unique index of the model refuses it, or one of the table that the model inherits from, and the transaction can go on:

```python
class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    refuse_duplicates = True
```

Every other violation, such as that of a foreign key, stays an `IntegrityError`. Without the switch a duplicate is one too, and ends the transaction. The error has the name of the constraint as `constraint`, for a model with more than one, and does not show it to the client. For a write of your own, put `refuse_duplicate` around it:

```python
from kwik.crud import refuse_duplicate

async with refuse_duplicate(context.session, Product, constraints={"uq_products_code"}):
    context.session.add(Product(code=code))
```

`constraints` says which ones make a duplicate, also one that only a migration has created; without it each one counts that the model declares. The block runs in a savepoint and is flushed at its end, which costs two statements: leave it out of a loop over many rows.

## Loading Relationships {#select-options}

An async session loads nothing when an attribute is read, so an object comes with its columns only. Name what else it needs in `select_options`, as SQLAlchemy loader options:

```python
from sqlalchemy.orm import joinedload


class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    select_options = (joinedload(Product.creator),)
```

`get()`, `get_if_exist()`, `get_multi()` and `create_if_not_exist()` read with the options, and `create()` and `update()` return the object with them loaded. The options also load deferred columns (`undefer`).

`update()` reads the row again after the write and unloads every relationship of its object that `select_options` does not name, also one that a query of your own had loaded before. If a response contains it, name it in `select_options`, or load it again after the update with `await context.session.refresh(product, ["creator"])`. In a class that [leaves rows out](#criteria) use `get()` for that, with the options that are shown there.

### Options for each purpose {#options}

A list often shows less than the page about one row, and a deletion shows nothing at all. `list_options` are for lists, `update_options` for the row that an update is about to change, and each call of `get()`, `get_if_exist()` and `delete()` takes `options` of its own:

```python
from sqlalchemy.orm import joinedload, selectinload


class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    select_options = (joinedload(Product.creator), selectinload(Product.reviews))
    list_options = (joinedload(Product.creator),)


crud_products = ProductCRUD()

product = await crud_products.get_if_exist(entity_id=1, context=context, options=())  # its columns alone
```

| Call | Loads |
|---|---|
| `get()`, `get_if_exist()` | its `options`, or `select_options` without any |
| `create_if_not_exist()`, and what `create()`, `update()`, `create_from_values()` and `update_from_values()` return | `select_options` |
| `get_multi()`, `paginate()`, and the lists that Kwik makes itself | `list_options`, or `select_options` if the class has none |
| `update()` and `update_from_values()`, before they write | `update_options`, and the `select_options` first in a class that [replaces `get()`](#overriding) |
| `delete()` | its `options`, by default nothing, and the `select_options` first in such a class |
| `crud_users.get_by_email()`, and so the login with a password, the link for a forgotten password and the reset | nothing |

- **`options` take the place of those of the class**, and do not add to them. `options=()` loads nothing, and so does `list_options = ()` in every list.
- **The lists that Kwik makes itself** are those of users, roles or permissions by what they have to do with each other. They apply the options of the class for the rows that they return: `crud_roles.get_users_with()` and `get_users_without()` those of `crud_users`, `crud_users.get_roles()` those of `crud_roles`, and so on. So do the routes that answer with them, as `GET /roles/{id}/users`.
- **Name in `update_options`** a relationship that is read while the update sets the values, as by a `@validates` of the model, and a many-to-one with `delete-orphan` that it sets. A [collection that it replaces](#replace) needs no option. Without any, an update takes an object that the session holds as it is, and does not read it again before it writes, unless the class replaces `get()`.
- **An answer with the deleted row** that shows a relationship needs `options=crud_products.select_options` in the call of `delete()`. The deletion itself loads the collections whose rows go along or lose their foreign key, and the object of a many-to-one that goes along, so these would be there without it. It goes by no option there: what `options` load of them is for the answer, and costs a statement more. For any other many-to-one, a `viewonly` relationship and one with `passive_deletes` the request ends with a [500](writing-endpoints.md#relationships), and the row stays.

### An update that replaces a collection {#replace}

An update can set a relationship, and then the new rows take the place of all the old ones. They are objects of the model: a nested schema in `obj_in` becomes dicts, which SQLAlchemy refuses with an `AttributeError`.

```python
await crud_products.update_from_values(
    entity_id=product_id, values={"reviews": [Review(text="The only one")]}, context=context
)
```

SQLAlchemy deletes the old rows, or takes their foreign key away, as the mapping says. So that none stays behind, Kwik reads them all from the database first, whatever the session holds of them. The same goes for the object of a one-to-one, for a many-to-many, where the rows between the two go, and for a `synonym` or an `association_proxy` of one. A many-to-one changes only the product itself, and costs nothing more.

- **It costs** one statement for the row, and one for each relationship that is replaced.
- **Rows that the class leaves out are safe.** With `selectinload(Product.reviews.and_(Review.status != "withdrawn"))` in `select_options` or `update_options` an update that sets the reviews is a `TypeError`, before it writes anything: `ProductCRUD cannot replace 'reviews': an and_() in its options leaves out rows of Review, which would be deleted unseen`. So it is with a [`with_loader_criteria`](#criteria) for them. Add, change and delete the reviews one by one then, with the CRUD class for them, or replace them through a class whose options do not leave any out. An `and_()` in `list_options`, in the `options` of a call or in a statement of your own does not count: all the old rows go.
- **The object of a one-to-one may take two steps.** Where its foreign key has a unique constraint, as it usually has, and the mapping deletes the old object, the update is an `IntegrityError`: SQLAlchemy writes the new object before it deletes the old one, and PostgreSQL refuses two for one product. So take the old one away first, which also works with a foreign key that cannot be null:

    ```python
    new = Detail(text="The new one")
    await crud_products.update_from_values(entity_id=product_id, values={"detail": None}, context=context)
    await crud_products.update_from_values(entity_id=product_id, values={"detail": new}, context=context)
    ```

- **What waits in the session is flushed first**, also with autoflush off. So do not add the new rows to the session yourself: they have no foreign key yet, and if that cannot be null, PostgreSQL refuses them with an `IntegrityError`. The update adds them.
- **Rows behind the old ones**, as the comments of a review, go along if the mapping says so. But the update deletes none of them unseen that a `with_loader_criteria` of `select_options` or `update_options` hides. If such a row refers to an old one, PostgreSQL then refuses the update, with an `IntegrityError`, unless it deletes these rows itself by an `ON DELETE`, as [for a deletion](#criteria). An `and_()` for the comments does not keep them. A hidden row to which an old one refers, and that would go along, as by a many-to-one with `cascade="all"`, is left where it is, and the update goes through.
- **What an old row has loaded itself** is taken as the session has it, whatever the criteria say. If its comments are held in part, and would go along, PostgreSQL refuses the update, and a hidden comment that is held goes too.

### Rows that the options leave out {#criteria}

A `with_loader_criteria` in `select_options` says which rows there are, and not what is loaded. So one for the model itself counts in every call of the table, whatever the other options are:

```python
from sqlalchemy.orm import with_loader_criteria


class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    select_options = (with_loader_criteria(Product, Product.status != "withdrawn"),)
```

A criteria for a mixin or a base class needs `include_aliases=True`, as in `with_loader_criteria(Withdrawable, lambda cls: cls.status != "withdrawn", include_aliases=True)`. Without it SQLAlchemy leaves the criteria out of a select of a class that has the mixin or is derived from the base, and applies it only to related rows that come by a join, as with `joinedload()`. So Kwik raises `ValueError` when the object is made, or, where the options are a property, in the calls that use them. Only for a base class with a table of its own, from which the class of a related row is derived, nothing says so. With `include_aliases=True` the criteria hides rows of the model too. If it is meant for related rows alone, write it where they are loaded: `selectinload(Product.reviews.and_(Review.status != "withdrawn"))`. Either way an update cannot [replace the reviews](#replace).

`get()` finds no product that is withdrawn, no list has one, and `update()` and `delete()` raise `EntityNotFoundError` for it. A user whom such an option of `crud_users` hides cannot sign in. One in `list_options` counts in the lists alone. An inner join, as `joinedload(Product.brand, innerjoin=True)`, leaves rows out too, but only in the calls that load it. Kwik cannot tell, and so `delete()` deletes a product without a brand, and `update()` changes it and then raises `NoResultFound`: write a criteria for a rule about which rows there are.

An `update()` or `update_from_values()` that withdraws a product raises the `NoResultFound` of SQLAlchemy, since it reads the product again at its end, and so does a `create()`, `create_from_values()` or `create_if_not_exist()` that writes a product as withdrawn. In a request that is a 500, and nothing is written. To withdraw a product, change the row that `get_if_exist()` returns, as `product.status = "withdrawn"`. There you set `last_modifier_user_id` yourself, unless [`KWIK_RECORD_AUDIT_USER`](database.md#audit-user) is on.

It does not change what somebody may do: `has_permissions()`, `has_roles()` and the [escalation guard](authentication.md#escalation-guard) count every row.

A refresh of your own, `await context.session.refresh(product, ["reviews"])`, does not go by it when the session held the product before the class has read it. This does, and keeps what `select_options` load:

```python
product = await crud_products.get(
    entity_id=product.id,
    context=context,
    options=(*crud_products.select_options, selectinload(Product.reviews)),
)
```

A criteria for related rows, as one for the comments of a review, counts for what a call loads. `get()` and `update()` read [only their own row](#held) again, and a list none that the session holds. Such a row keeps what it has loaded, hidden rows too: if your code has read a review with all its comments, each product of the same session shows the withdrawn ones behind it, whatever the criteria say. A role that the session holds keeps its rows also in `crud_roles.get()`. Let the row forget the relationship before the call, and it is loaded by the criteria, or take a new session:

```python
context.session.expire(review, ["comments"])
product = await crud_products.get(entity_id=product.id, context=context)
```

`delete()` takes along the rows behind the relationships of the product that the mapping says, all of them, also when the session holds only some, or the `options` of the call load only some. But it deletes none of these unseen that a criteria hides, as a review that is withdrawn. PostgreSQL then refuses to delete the product, with an `IntegrityError`. If such rows should go too, let the database delete them: that takes an `ON DELETE` in the foreign key, and with `passive_deletes=True` SQLAlchemy leaves them to it and does not read them first:

```python
class Product(Base, RecordInfoMixin):
    ...
    reviews: Mapped[list[Review]] = relationship(cascade="all, delete-orphan", passive_deletes=True)


class Review(Base):
    ...
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
```

An update that [replaces a collection](#replace) would leave the hidden rows behind or delete them unseen. So it is a `TypeError`, before the update writes anything, if a `with_loader_criteria` of `select_options` or `update_options` is for the class of these rows, or for a base class or a mixin of it: `ProductCRUD cannot replace 'reviews': a with_loader_criteria of its options hides rows of Review, which would stay behind or be deleted`. Add, change and delete the reviews one by one then, with the CRUD class for them.

In a deletion SQLAlchemy takes two things as the session has them, whatever the criteria say. One is a collection that a row behind the product has loaded, as the comments of a review: if it is held in part, PostgreSQL refuses the deletion, and a hidden comment in it is deleted. The other is a row to which the product refers with a cascade that deletes it, if something else in your code still holds its object.

### An object that the session already holds {#held}

What `get()` does with an object that the session already holds depends on the options:

- Without any, of the class or of the call, it returns the held object and sends no query.
- With some it reads the row again. The object then has the current values of the row and the relationships that the options name; others that it had loaded are unloaded. Changes that you made to it are flushed first. Where the session does not flush, with autoflush off or inside of a flush, as in a `before_flush` handler, each attribute with such a change keeps it, and all the others are read again. Only the `version_id_col` of a model that has one stays too, so that the next flush raises a `StaleDataError` if somebody else has written the row since. A method of yours that hides rows sees an attribute with an unsaved change as you left it, and of a changed collection only what the object had and what you changed, so flush before the call if a rule goes by it. If the row is gone, or the options leave it out, the answer is `None`, and the object keeps what it had.
- With `options=()` and a [`with_loader_criteria`](#criteria) in `select_options` it asks the database whether the row is there, and returns the held object as it is.

A role is different: `crud_roles.get()` always selects it, for the current `user_count`, but leaves a role that the session holds as it is. Its values and what it has loaded stay, also when somebody else has changed the row since, and only what the options name and it had not loaded is loaded.

`get()` and `update()` read no other row again. The options may reach other rows that the session holds, such as the user in `product.creator`. These keep the relationships that they have loaded and the changes that are not saved yet. They also keep the values of their columns, when somebody else has changed the row since: `await context.session.refresh(product.creator)` reads one again, and unloads its relationships.

A rule about rights may go by such rows, as a `permission_names` that reads `user.roles`. In a session that stays open for long it sees them as they were. Before you ask it again there, call [`authenticate_from_payload`](authentication.md#open-connections), which reads everything again that the options of `crud_users` reach, or take a new session. That check does not leave the other rows alone: it unloads from each row that it reads again the relationships that the options do not name, so that a rule which loads them itself finds the current ones.

## Allowed Fields for List Queries {#allowed-fields}

Clients can sort and filter a list by the fields that `list_allowed_fields` of the class names, and by no field without it:

```python
class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    list_allowed_fields = {"id", "name", "status"}
```

A client that can filter by a column can work out its value, also when the response leaves the column out. So name only what the response shows. The names hold for the filters that your own code gives to `get_multi()` too; one that clients must not have goes into [a statement of your own](#own-statement). Another field raises `BadRequestError` → HTTP 400 with `Invalid filter field 'x'` or `Invalid sort field 'x'`, which does not tell whether the model has a column of the name. If the class has no `list_allowed_fields` at all, a warning in the log says what to set. A name that neither the model nor [`list_expressions`](#expressions) has, or that is a relationship, raises `ValueError` when the CRUD object is made.

`ALL_FIELDS`, of `kwik.crud`, allows every mapped column, except those whose name contains `password`, `secret`, `token` or `hash`. It allows none of the `list_expressions`. The name rule is a safety net, not a guarantee: a column `iban` or `pin` passes it.

```python
from kwik.crud import ALL_FIELDS


class CategoryCRUD(AutoCRUD[UserCtx, Category, CategoryCreate, CategoryUpdate, int]):
    list_allowed_fields = ALL_FIELDS
```

## Complete Example {#example}

Here’s a compact example mirroring the pattern from the home page.

```python
from decimal import Decimal
from pydantic import BaseModel
from sqlalchemy.orm import Mapped, mapped_column, relationship

from kwik.crud import AutoCRUD
from kwik.crud.context import UserCtx
from kwik.models import Base, RecordInfoMixin
from kwik.models.plain import Permission, Role, User  # noqa: F401 - Kwik's tables, or your own


# Model with audit fields (from RecordInfoMixin)
class Product(Base, RecordInfoMixin):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    price: Mapped[Decimal]
    status: Mapped[str]

    creator: Mapped[User] = relationship(foreign_keys="Product.creator_user_id")


class ProductCreate(BaseModel):
    name: str
    price: Decimal
    status: str = "active"


class ProductUpdate(BaseModel):
    name: str | None = None
    price: Decimal | None = None
    status: str | None = None


class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    list_allowed_fields = {"id", "name", "status"}


crud_products = ProductCRUD()
```

Use it in routes exactly like the Endpoints guide shows: inject `UserContext`, accept `ListQuery`, return `Paginated[...]` responses, and add `has_permission(...)` where appropriate.

## Overriding Methods {#overriding}

Override a method to add a business rule, and call `super()` for the rest. Keep it a coroutine with the same name and keyword arguments, `context` included, because the other methods call it that way: `update()` and `delete()` fetch the row with `get_if_exist()`, which reads it with `get()`. A rule in `get()` therefore holds for all of them:

```python
from collections.abc import Sequence

from sqlalchemy.sql.base import ExecutableOption


class OwnProductCRUD(ProductCRUD):
    async def get(
        self, *, entity_id: int, context: UserCtx, options: Sequence[ExecutableOption] | None = None
    ) -> Product | None:
        product = await super().get(entity_id=entity_id, context=context, options=options)
        return product if product is not None and product.creator_user_id == context.user.id else None
```

An override of `get()` or `get_if_exist()` has to take the [`options`](#options) and hand them on, since the other methods give them. A class whose override does not is a `TypeError` when Python reads it, with the line to write. So is one for roles or permissions with a `delete()` that does not take them, because Kwik's routes give them there.

What keeps a row from `get()` in such a class keeps it from a write too: `update()` and `delete()` ask for the row with the `select_options`, as `get()` does, and read it a second time if the `update_options`, or the `options` of `delete()`, name something else. The routes of Kwik do not ask `get()` of such a class for less either. But a call of your own with `options`, as `options=()`, may load less. An attribute that a `with_expression` of `select_options` fills is None then, or its `default_expr`, without an error, and a rule that refuses by it lets the row through. If your code makes such calls, an override that reads a relationship of the row, or such an attribute, adds the option to what it hands on:

```python
class SoldProductCRUD(ProductCRUD):
    async def get_if_exist(
        self, *, entity_id: int, context: UserCtx, options: Sequence[ExecutableOption] | None = None
    ) -> Product:
        wanted = self.select_options if options is None else options
        product = await super().get_if_exist(
            entity_id=entity_id, context=context, options=(*wanted, joinedload(Product.creator))
        )
        if not product.creator.is_active:
            raise self.not_found_error(entity_id)
        return product
```

`get_multi()` does not go through `get()`: a rule for lists needs an override of its own, which gives [a statement with the rule](#own-statement) to `paginate()`.

The same holds for somebody whom a rule in `crud_users.get()` [hides](#parts), as an account that is suspended: a bearer token, an API key, a refresh, an impersonation, the link of an invitation and a [login through somebody else](authentication.md#linked-logins) ask it, and refuse whom it does not find. The login with a password and the link for a forgotten password go by `get_by_email()` and do not ask it. Put the rule into both methods, or such a user still gets a token, with which every request that needs the user is refused. A [`with_loader_criteria`](#criteria) in the `select_options` counts in both. With a bearer token or a key `get()` gets a context without a user, since nobody is signed in yet: a rule that reads `context.user.id` there is a `500`, and what the method raises is the answer.

For an error of your own when no row has the id, override `not_found_error()`, which is no coroutine. `get_if_exist()` raises what it returns, and so do `update()` and `delete()`:

```python
class ProductCRUD(AutoCRUD[UserCtx, Product, ProductCreate, ProductUpdate, int]):
    def not_found_error(self, entity_id: int) -> EntityNotFoundError:
        return EntityNotFoundError(f"There is no product {entity_id}")
```

### The users, roles and permissions of Kwik {#parts}

Kwik’s endpoints and dependencies use the object `crud_users`. To change what they do, give Kwik an instance of a class of yours:

```python
from kwik.crud import CRUDUsers, MaybeUserCtx, use_crud_users
from kwik.models.plain import Permission, Role, User  # noqa: F401 - Kwik's tables, or your own


class AppUsers(CRUDUsers[User]):
    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        return await super().authenticate(email=email.lower(), password=password, context=context)


crud_users = use_crud_users(AppUsers())
```

The class in the brackets is the one of your application for users, [your own](own-models.md) or that of `kwik.models.plain`. An object for another class is a `TypeError`.

What `use_crud_users` returns is the object that `kwik.crud.crud_users` is too. It hands on to yours, so it does not matter which of the two a module imports, and a type checker knows the methods that your class adds to the first. Make the call beside your models, after them, in a module that the application imports before it uses `crud_users`. It counts for the whole process, and there is one. A second call is a `RuntimeError`, and so is one after Kwik has used its own object, with the file and the line of that first use.

`use_crud_roles`, `use_crud_permissions` and `use_crud_api_keys` do the same for `crud_roles`, `crud_permissions` and `crud_api_keys`, with the classes `CRUDRoles[Role]`, `CRUDPermissions[Permission]` and `CRUDApiKeys[ApiKey]`.

Derive the class from `CRUDUsers` so that it keeps every method Kwik calls: besides those above these are `get_by_email`, `authenticate`, `change_password`, `reset_password`, `admin_reset_password`, `set_first_password`, `permission_names`, `dormant_permission_names`, `has_permissions`, `get_permissions` and `get_roles`. Kwik awaits each and passes `context=`. An override that is a plain function, or that takes no `context`, fails at the first request that needs it.

### What a schema writes {#declared-columns}

The rows of users, roles and permissions say what somebody may do. So `create()` and `update()` of `crud_users`, `crud_roles` and `crud_permissions` write a field only if the schema declares it and the class has a column of that name. [Kwik's routes](writing-endpoints.md#own-schemas) and an endpoint of yours can take a column of yours with a schema of yours:

```python
from kwik.dependencies import NoUserContext
from kwik.schemas import UserProfile, UserRegistration

from myapp.models import User
from myapp.users import crud_users


class SignUp(UserRegistration):
    language: str  # a column of your `User`, for the mails that it gets


@router.post("/sign-up", response_model=UserProfile)
async def sign_up(user_in: SignUp, context: NoUserContext) -> User:
    return await crud_users.create(obj_in=user_in, context=context)
```

Anybody can send this request, so the schema has nothing that gives its sender something: no column that says what somebody may do, and none that says which rows they see, as the [company](own-models.md#example) of the people who see each other. Where a new account needs such a value, the server decides it, with [`create_from_values()`](#server-values).

- **The values are those of `model_dump()`**, and `create()` also writes the defaults of the schema. `crud_users.create()` writes the hash in place of the `password`, and none when the schema lets that be None, for an account [without a password](authentication.md#without-a-password).
- **Anything else in the dump is passed over**: what a client has added to a schema with `extra="allow"`, a computed field, an alias, and a name that a serializer adds.
- **A field with which no column is written is passed over too**, such as a relationship or a name that the class does not have. An override of `create()` or `update()` can read it.
- **A synonym of a column, a hybrid property with a setter, or a second attribute for a column of Kwik is a `TypeError`.** Declare the column by the name of its attribute, or write the value in an override with one of the two methods below.
- **`id`, `hashed_password`, `creation_time`, `last_modification_time`, `creator_user_id` and `last_modifier_user_id` are for the server**, and so is any other primary key. A schema that declares one which the class has is a `TypeError` at each use, also under another name that the class gives to the column. For such a value use [`create_from_values()` or `update_from_values()`](#server-values).

An override that dumps the schema itself gets the whole dump, and `create_from_values()` and `update_from_values()` write all that they are given, a `hashed_password` of a client too. So name the fields that you mean, and put the values of the server beside them:

```python
from kwik.crud import CRUDUsers, MaybeUserCtx
from kwik.schemas import UserProfileUpdate


class AppUsers(CRUDUsers[User]):
    async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> User:
        sent = obj_in.model_dump(include={"name", "surname", "email", "is_active"}, exclude_unset=True)
        values = sent | {"reviewed": False}  # a column of your `User`
        return await self.update_from_values(entity_id=entity_id, values=values, context=context)
```

A taken email is a [`DuplicatedEntityError`](#duplicates) there as well. For a taken name `crud_roles` and `crud_permissions` raise one from `create()` and `update()` alone: put `refuse_duplicate` around the other two. `include` does not hold back what a serializer of the whole schema adds, nor, with `extra="allow"`, what a client sends under the name of a field that has an alias.

Whoever may send the schema may set its columns. So leave out of a schema for one's own account what an administrator should decide. A class of yours that is derived from `AutoCRUD` directly takes everything in the dump, as before.

### Another object in a test {#replacing-in-tests}

`kwik.testing.using` replaces such an object for the length of a block, also one that the application has given, and takes `crud_users`, `crud_roles`, `crud_permissions`, `crud_api_keys` and [`settings`](writing-endpoints.md#use-settings):

```python
from kwik.testing import using


async def test_a_login_that_fails(client, monkeypatch):
    users = AppUsers()
    monkeypatch.setattr(users, "authenticate", refuse)
    with using(crud_users=users):
        response = await client.post("/api/v1/login/access-token", data=credentials)
```

Inside of the block, patch the object that you give, as here, and not `crud_users`. pytest takes a patch back when the test is over. By then the block has ended and `crud_users` hands on to another object, which the undo reaches in place of yours: either it raises an `AttributeError`, and what else the test has patched stays, or that object is left with a method of yours. Which of the two depends on the version of pytest. A test without `using` can patch `crud_users` itself.

`using` can also stand above a function, as `@using(crud_users=AppUsers())`, and is then a block around each call. Above an `async def`, or a fixture with a `yield`, it is a `TypeError`: their code runs after the call, when the block would be over. Write the block inside of these. A class is a `TypeError` too: write the block in each test, or in a fixture that the tests of the class use.

With pytest 9.2 one kind of patch through `crud_users` is not undone: that of an attribute for which your class has a property with a setter, or a slot. Patch the object that you gave to `use_crud_users` for these.

### Another rule for permissions {#permission-source}

By default a user holds what their active roles grant. For another rule, such as a level or a plan, override `permission_names`, and only this: the permissions of a route, the lists of `GET /users/me/permissions`, the [escalation guard](authentication.md#escalation-guard) and every impersonation go by it.

```python
class StaffUsers(CRUDUsers[User]):
    async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:
        level = await context.session.scalar(select(Staff.level).where(Staff.user_id == user.id))
        return LEVELS.get(level, frozenset())  # yours: the names that each level gives


crud_users = use_crud_users(StaffUsers())
```

To give something besides the roles, add to what `await super().permission_names(user=user, context=context)` returns. Write the names in lower case. The method runs in every request that needs a permission, so keep it to one quick query.

The guard also protects an account by what its roles grant and your method leaves out: an inactive role may be activated again. If your rule has nothing to do with roles, and the database still has some from before, override `dormant_permission_names` too and return an empty `frozenset()`.

The rule may read a column that Kwik's routes write, on a user or on a role: the guard then looks at [what each write gives](authentication.md#rights-by-column). Where nobody is signed in it cannot, as in a registration. So the rule must not rest on what people say about themselves there, as the email. A class that replaces `has_permissions` or `get_permissions` instead, as was the way before Kwik 2.3, works as before. The two have to agree there, and roles go on protecting an account whatever `get_permissions` returns.

## Tips {#tips}

- Mind the two “context” types: routes inject `UserContext` (dependency), while AutoCRUD generics use `UserCtx`/`NoUserCtx` (from `kwik.crud.context`). They’re related but not the same.
- Override methods to add business rules (e.g., soft‑delete, invariants), as [shown above](#overriding).
- If you need conflict‑free create, use `create_if_not_exist` with a filter dict that uniquely identifies the row.
- Name in `list_allowed_fields` what clients need to find rows, and nothing that a response leaves out.
