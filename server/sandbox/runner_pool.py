"""Run independent, generation-fenced Workers against the shared task queue."""

import asyncio


class ClassroomRunnerPool:
    def __init__(self, workers, clients):
        if not workers or len({w.runner_id for w in workers}) != len(workers):
            raise ValueError("Runner identities must be nonempty and unique")
        self.workers = tuple(workers)
        self.clients = tuple(clients)
        self.workspace_id = workers[0].workspace_id
        self.profile_version = workers[0].profile_version

    @property
    def accepting_tasks(self):
        return any(worker.accepting_tasks for worker in self.workers)

    @property
    def on_change(self):
        return self.workers[0].on_change

    @on_change.setter
    def on_change(self, callback):
        for worker in self.workers:
            worker.on_change = callback

    def wake(self, task_id=None):
        for worker in self.workers:
            worker.wake(task_id)

    async def run(self):
        tasks = [asyncio.create_task(worker.run()) for worker in self.workers]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self):
        await asyncio.gather(*(client.close() for client in self.clients))
