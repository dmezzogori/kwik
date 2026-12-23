# Benchmarks

These scripts put kwik 2.0, which is asynchronous throughout, and kwik 1.18, the last synchronous version, under the same load and print their numbers side by side.

## What is measured

Requests per second and response times (the median, p95 and p99) of a server with one or more workers, started with `kwik.run` in production mode.

| Scenario | Request | What it shows |
| --- | --- | --- |
| `minimal` | A page of 20 users: one statement, no authentication | The cost of a request with kwik's database session |
| `list` | `GET /users/?limit=20` as the admin, of 1,000 users | A usual authenticated request |
| `list_store` | The same with an auth session store in SQL that works in the request's database session | What the store adds |
| `login` | `POST /login/access-token` with the right password | bcrypt, which takes nearly all of the time |
| `bulk_update` | Load 500 rows with `TimeStampsMixin`, change each, flush | Many rows in one transaction; every user has rows of its own |
| `mixed` | Nine users of ten send the request of `list`, one of ten asks for an answer that takes some 40 ms of a processor | What a slow endpoint does to the others |

The two versions run the same application (`apps/minimal.py` and `apps/real.py`) with the same data. Where they differ, each is what a user of that version writes: a route is `def` in 1.18 and `async def` in 2.0, the store comes from a dependency override in 1.18 and from `auth_session_store_factory` in 2.0, and the slow endpoint of `mixed` is a plain `def` in 1.18 and uses `run_blocking` in 2.0. In `mixed` each kind of request has a row of its own; the row to look at is `mixed: list`.

Not measured: the network (all parts run on one machine), a proxy in front of the server, large answers, WebSockets, streaming, memory, and a database that is itself slow or busy.

## How to run it

It needs Docker, `uv` and the tag `v1.18.0` (`git fetch --tags`).

```bash
uv run python bench/run.py --scenario list
uv run python bench/run.py --scenario minimal list --kwik 2.0 --workers 2 --runs 1 --duration 10
uv run python bench/run.py --scenario all --workers 1 2 --markdown bench/results/2.0.0.md
```

The last command measures everything and takes about 45 minutes. `--help` lists the options. The script builds kwik 1.18 from its tag in a temporary directory, takes 2.0 from this checkout, starts PostgreSQL in a container of its own, and removes all of it at the end, also after an error or Ctrl-C. If the script itself is killed, `docker ps --filter label=kwik-bench` shows a container that is left.

**The machine must be quiet.** Stop what else uses the processor, and record the output of `uptime` with the results.

On Linux the server gets three cores, PostgreSQL two and Locust three, each with all its threads, so that they do not take time from each other. With fewer than eight cores give the CPUs by hand (`--server-cpus 0,1 --postgres-cpus 2 --locust-cpus 3`); `lscpu -e` shows which CPUs are threads of one core. Without that, and on macOS, nothing is pinned and the output says so.

## How to read the output

- The numbers are medians over the runs. "requests/s of each run" shows how far the runs are apart: a difference between the versions that is not clearly larger than that means nothing.
- The load is a closed loop: 100 users (20 for `login`) send the next request as soon as they have the answer to the last one. The response times are therefore those of a server at its limit, not of one with little to do.
- "failed" counts the failed requests of all runs. They are not part of the requests per second, but their times are part of the percentiles. A run with failures has a `!`, and a configuration that did not come to its end, for example because the server died, has no medians; a line below the table says what happened. The exit status is then 1.
- Locust rounds times above 100 ms to 10 ms, and above 1,000 ms to 100 ms.
- Requests that are open at the end of a run are waited for, for 30 seconds, and count. A server that is stuck therefore shows long times and failures, not a small number of good answers.
- A line below the table also says when Locust used more than 90% of a CPU. The numbers of that configuration may then be those of Locust and not those of the server.
- `bench/results/raw/<time>/` has the CSV files and the logs of every run. git ignores it.

Results of different machines do not compare, and neither do results of different days on a machine that was not quiet. Compare only the two versions within one call.

## Why kwik 1.18 gets 45 connections

Version 2.0 runs with its default pool, which is 10 connections and an overflow of 20 for each worker. With the same pool, 1.18 blocks itself under this load. FastAPI runs the functions of 1.18 on 40 threads: all of them come to wait for a connection, while the requests that hold the 30 connections wait for a thread. Nothing moves until the pool gives up after 10 seconds, and the requests that waited fail. The comparison would measure that and little else, so 1.18 gets 20 connections and an overflow of 25. `--default-pool` gives it its default pool, for those who want to see it.

A worker of 1.18 can block itself when it has at least as many users as connections and threads together, which is 85 with 45 connections. With 100 users on one worker it still happens, in `list_store` in nearly every run and in `list` in some: the runs then have failed requests. `--old-pool 65` gives it enough connections for 100 users.
