from app.crud import crud_books


def load(ctx, *args):
    return crud_books.get(entity_id=1, context=ctx)
