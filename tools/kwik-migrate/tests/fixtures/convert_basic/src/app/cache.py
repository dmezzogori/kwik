import redis


def _store():
    return redis.Redis()


def used(request):
    return _store().get("k")
