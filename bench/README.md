# Benchmarks

These scripts put kwik 2.0, which is asynchronous throughout, and kwik 1.18, the last synchronous version, under the same load and print their numbers side by side.

## What is measured

Requests per second and response times (the median, p95 and p99) of a server with one or more workers, started with `kwik.run` in production mode.

| Scenario | Users | Request | What it shows |
| --- | --- | --- | --- |
| `minimal` | 100 | A page of 20 users: one statement, no authentication | The cost of a request with kwik's database session |
| `list` | 100 | `GET /users/?limit=20` as the admin, of 1,000 users | A usual authenticated request |
| `list_store` | 100 | The same with an auth session store in SQL that works in the request's database session | The store, wired in as each version documents it; see below for 1.18 |
| `login` | 20 | `POST /login/access-token` with the right password | bcrypt, which takes nearly all of the time |
| `bulk_update` | 20 | Load 500 rows with `TimeStampsMixin`, change each, flush | Many rows in one transaction; every user has rows of its own |
| `mixed` | 90 and 10 | 90 users send the request of `list`, 10 ask for a slow answer (`burn`), all without a pause | Both kinds of request compete for a server at its limit |
| `mixed_rate` | 90 and 10 | The same, but each of the 10 asks once in two seconds | `list` beside a fixed amount of slow work |

Not measured: the network (all parts run on one machine), a proxy in front of the server, large answers, WebSockets, streaming, memory, and a database that is itself slow or busy.

### Where the versions differ

Both run the same application (`apps/minimal.py` and `apps/real.py`) with the same data. Where they differ, each is what a user of that version writes: a route is `def` in 1.18 and `async def` in 2.0, and the slow endpoint is a plain `def` in 1.18 and uses `run_blocking` in 2.0.

In **`list`**, and so in `list_store`, `mixed` and `mixed_rate`, 1.18 sends eight statements for a request and 2.0 four, besides those of the store. 1.18 loads the roles and the permissions of every user that it reads; in 2.0 a relationship is loaded only where the code asks for it. These rows therefore show more than the change to async. `minimal`, which tells 1.18 not to load the roles, and `bulk_update` send the same statements in both versions. `login` sends three statements in 1.18 and one in 2.0, which bcrypt hides.

In **`list_store`** the store comes from a dependency override in 1.18, as its handbook said, and from `auth_session_store_factory` in 2.0. With any entry in `dependency_overrides`, FastAPI works out the dependencies of the route again for each request. That is nearly all that 1.18 loses against `list`: in a trial an override without any store cost it as much. 1.18 also reads the row of the session twice for each request, and 2.0 once. So the ratio of the two versions in this row says little about async.

### The slow endpoint

`burn` is a loop in Python that takes some 40 ms of a processor and holds the interpreter's lock while it runs. FastAPI (1.18) and `run_blocking` (2.0) run it in a thread. The event loop goes on meanwhile, but the thread and the loop take turns with the lock, so a thread does not take such work out of the event loop's way. It does for work that frees the lock, such as bcrypt or waiting for a file or another server.

- In `mixed` the slow users wait for nothing but the answer. The version that answers `burn` faster therefore gets more of it to do, and `list` pays for that. Read both rows together: `mixed: list` alone compares two servers that do different amounts of slow work.
- In `mixed_rate` the slow users ask at a fixed rate, 5 requests per second in all. They start together, so their requests come ten at a time, and the times of `burn` are those of ten that run at once. As long as both versions keep up with it (the row `mixed_rate: burn` shows about 5), they do the same slow work, and the two numbers of `mixed_rate: list` can be compared.

## How to run it

It needs Docker, `uv` and the tag `v1.18.0` (`git fetch --tags`).

```bash
uv run python bench/run.py --scenario list
uv run python bench/run.py --scenario minimal list --kwik 2.0 --workers 2 --runs 1 --duration 10
uv run python bench/run.py --scenario all --workers 1 2 --markdown bench/results/2.0.0.md
```

The last command measures everything and takes about 50 minutes. `--help` lists the options. The script builds kwik 1.18 from its tag in a temporary directory, takes 2.0 from this checkout, starts PostgreSQL in a container of its own, and removes all of it at the end, also after an error or Ctrl-C.

Only `kill -9` of the script itself leaves something behind: the container, the server with its workers, and the temporary directory. These commands find them:

```bash
docker ps --filter label=kwik-bench
pgrep -af "kwik (real|minimal):app"
ls -d "${TMPDIR:-/tmp}"/kwik-bench-*
```

**The machine must be quiet.** Stop what else uses the processor, and record the output of `uptime` with the results.

On Linux the server gets three cores, PostgreSQL two and Locust three, each with all its threads, so that they do not take time from each other. With fewer than eight cores give the CPUs by hand (`--server-cpus 0,1 --postgres-cpus 2 --locust-cpus 3`); `lscpu -e` shows which CPUs are threads of one core. Without that, and on macOS, nothing is pinned and the output says so.

## How to read the output

- The numbers are medians over the runs. "requests/s of each run" shows how far the runs are apart: a difference between the versions that is not clearly larger than that means nothing. All runs of a configuration use the same server process, so they do not show how much one start of a server differs from the next.
- The load is a closed loop: the users send the next request as soon as they have the answer to the last one (all but the slow users of `mixed_rate`). The response times are therefore those of a server at its limit, not of one with little to do.
- In `login` one worker already uses all three cores of the server, because bcrypt works outside of the interpreter's lock. A second worker adds nothing.
- "failed" counts the failed requests of all runs. They are not part of the requests per second, but their times are part of the percentiles. A run with failures has a `!`, and a configuration that did not come to its end, for example because the server died, has no medians; a line below the table says what happened. The exit status is then 1. Failed requests of the warm-up get a line too, and change nothing else.
- Requests that are open at the end of a run are waited for, for 30 seconds, and count. A server that is stuck therefore shows long times and failures, not a small number of good answers.
- "load before" and "load after" are the load averages of the last 1, 5 and 15 minutes. The load before a configuration contains that of the one measured before it, so only the first one shows whether the machine was quiet. The versions swap their order from one scenario to the next: 1.18 is first in the first scenario, 2.0 in the second, and so on. The tables always have 1.18 first.
- Locust rounds times above 100 ms to 10 ms, and above 1,000 ms to 100 ms.
- A line below the table says when Locust used more than 90% of a CPU. The numbers of that configuration may then be those of Locust and not those of the server. Locust looks every 10 seconds, and the first time tells it nothing, so runs shorter than 20 seconds never get this line.
- `bench/results/raw/<time>/` has the CSV files and the logs of every run. git ignores it.

The results for the release of 2.0.0 are in [results/2.0.0.md](results/2.0.0.md).

Results of different machines do not compare, and neither do results of different days on a machine that was not quiet. Compare only the two versions within one call.

## Why kwik 1.18 gets 65 connections

Version 2.0 runs with its default pool: 10 connections and an overflow of 20 for each worker. 1.18 has the same default, and blocks itself with it under this load. FastAPI runs the functions of 1.18 on 40 threads: all of them come to wait for a connection, while the requests that hold the connections wait for a thread. Nothing moves until the pool gives up after 10 seconds, and the requests that waited fail. The comparison would measure that and little else. It can happen when a worker has at least as many users as connections and threads together, so with 100 users and 40 threads it takes more than 60 connections to rule it out.

The 65 connections stay open, without an overflow. SQLAlchemy closes a connection of the overflow when it is not needed at that moment and opens a new one soon after, and 1.18 would pay for a choice of this benchmark. `--default-pool` gives 1.18 its default pool, for those who want to see it, and `--old-pool` another number of connections.

2.0 cannot block itself in this way, but its requests wait for its 30 connections too: with 100 users on one worker up to 70 of them do, and that time is part of the percentiles. Where a request holds its connection for long, the wait can reach the 10 seconds after which the pool gives up. In a trial of `bulk_update` with 100 users on a busy machine 1 to 3% of the requests of 2.0 failed for that reason, and none of 1.18 with its 65 connections. `bulk_update` therefore has 20 users, fewer than either version has connections. In `mixed` with one worker the slowest requests of 2.0 come near the 10 seconds too.
