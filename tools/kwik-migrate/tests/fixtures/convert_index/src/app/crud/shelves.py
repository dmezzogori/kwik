from app.models import Shelf


def get_shelf(*, context, shelf_id):
    return context.session.get(Shelf, shelf_id)
