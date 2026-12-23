"""Ask for a page of users, without authentication."""

from locust import FastHttpUser, constant, task


class Reader(FastHttpUser):
    """Sends the next request as soon as the answer to the last one is there."""

    wait_time = constant(0)

    @task
    def read(self) -> None:
        """Read the page."""
        self.client.get("/api/v1/page", name="minimal")
