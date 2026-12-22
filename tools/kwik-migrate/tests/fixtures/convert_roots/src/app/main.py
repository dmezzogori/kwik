from fastapi import FastAPI
from kwik import Kwik
from kwik.settings import BaseKwikSettings

from app.api import router as r

s = BaseKwikSettings()


def seed(session, settings): ...


def make_lifespan(app): ...


app = Kwik(settings=s, api_router=r, seed_db=seed)
plain = FastAPI(lifespan=make_lifespan)
