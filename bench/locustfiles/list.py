"""Ask for the first 20 users as the admin."""

import os

from locust import FastHttpUser, constant, task

HEADERS = {"Authorization": f"Bearer {os.environ['BENCH_TOKEN']}"}


class Reader(FastHttpUser):
    """Sends the next request as soon as the answer to the last one is there."""

    wait_time = constant(0)

    @task
    def read(self) -> None:
        """Read the list."""
        self.client.get("/api/v1/users/?limit=20", name="list", headers=HEADERS)
