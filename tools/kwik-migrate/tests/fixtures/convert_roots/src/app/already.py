from app.common import load


async def entry(ctx):
    helper(ctx)


def helper(ctx):
    return load(ctx)
