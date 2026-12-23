"""Have the 500 items of a group changed. Every user has a group of its own, so none waits for the locks of another."""

from itertools import count

from locust import FastHttpUser, constant, task


class Updater(FastHttpUser):
    """Sends the next request as soon as the answer to the last one is there."""

    wait_time = constant(0)
    groups = count(1)

    def on_start(self) -> None:
        """Take the next group."""
        self.path = f"/api/v1/items/{next(self.groups)}/update"

    @task
    def update(self) -> None:
        """Update the group."""
        self.client.post(self.path, name="bulk_update")
