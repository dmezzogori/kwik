from kwik.runner import AsyncRunner
from kwik.settings import BaseKwikSettings


def make_settings() -> BaseKwikSettings:
    return BaseKwikSettings()


runner = AsyncRunner(make_settings)
