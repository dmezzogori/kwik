from vendor_framework import Command

from app.common import load


def list_things(ctx):
    return load(ctx)


COMMANDS = [Command(run=list_things)]
