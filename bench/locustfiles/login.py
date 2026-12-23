"""Sign in as the admin with the right password."""

import os

from locust import FastHttpUser, constant, task

FORM = {"username": os.environ["BENCH_EMAIL"], "password": os.environ["BENCH_PASSWORD"]}


class Visitor(FastHttpUser):
    """Sends the next request as soon as the answer to the last one is there."""

    wait_time = constant(0)

    @task
    def sign_in(self) -> None:
        """Sign in."""
        self.client.post("/api/v1/login/access-token", name="login", data=FORM)
