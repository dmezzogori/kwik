"""
Nine users of ten ask for the first 20 users as the admin, one of ten for an answer that takes processor time.

As `mixed`, but the slow answer is asked for at a fixed rate, so that every server has the same slow work to do.
"""

import os

from locust import FastHttpUser, constant, constant_throughput, task

HEADERS = {"Authorization": f"Bearer {os.environ['BENCH_TOKEN']}"}


class Reader(FastHttpUser):
    """Reads the list, and sends the next request as soon as the answer to the last one is there."""

    wait_time = constant(0)
    weight = 9

    @task
    def read(self) -> None:
        """Read the list."""
        self.client.get("/api/v1/users/?limit=20", name="list", headers=HEADERS)


class Burner(FastHttpUser):
    """Asks for the slow answer every two seconds, or as soon as it has the last one when that takes longer."""

    wait_time = constant_throughput(0.5)
    weight = 1

    @task
    def burn(self) -> None:
        """Ask for the slow answer."""
        self.client.get("/api/v1/burn", name="burn")
