from app.common import load

CTX = object()


def setup_db():
    load(CTX)


if __name__ == "__main__":
    setup_db()
