"""The results of `run.py` and their tables, for the terminal and in Markdown."""

from __future__ import annotations

import csv
import statistics
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

OLD, NEW = "1.18", "2.0"
WHOLE_FROM = 100


@dataclass(frozen=True)
class Numbers:
    """What Locust counted of one kind of request in one run. Times are in milliseconds."""

    requests: int
    failures: int
    # Of the requests that did not fail: Locust's own rate includes the others.
    rps: float
    p50: float
    p95: float
    p99: float

    def __str__(self) -> str:
        """Return the numbers in one line."""
        times = ", ".join(f"{name} {show(getattr(self, name))} ms" for name in ("p50", "p95", "p99"))
        return f"{show(self.rps)} requests/s, {times}, {self.failures} of {self.requests} failed"


@dataclass
class Result:
    """One configuration and its runs."""

    scenario: str
    # What the tables call each kind of request, by Locust's name of it.
    labels: dict[str, str]
    kwik: str
    workers: int
    users: int
    # What a reader has to know to read the numbers of the scenario.
    note: str = ""
    runs: list[dict[str, Numbers]] = field(default_factory=list)
    # Why the configuration did not come to its end.
    problem: str = ""
    # What was seen that is no failed request of a run.
    findings: list[str] = field(default_factory=list)
    load_before: tuple[float, ...] = ()
    load_after: tuple[float, ...] = ()

    def failures(self, request: str) -> int:
        """Return how many requests failed in all runs."""
        return sum(run[request].failures for run in self.runs)

    def median(self, request: str, number: str) -> float | None:
        """Return the median over the runs, or None when the configuration did not come to its end."""
        if self.problem:
            return None
        return statistics.median(getattr(run[request], number) for run in self.runs)

    def rps_of_runs(self, request: str) -> str:
        """Return the requests per second of each run, with a mark where requests failed."""
        return ", ".join(show(run[request].rps) + "!" * bool(run[request].failures) for run in self.runs) or "-"

    def is_clean(self) -> bool:
        """Return whether the configuration came to its end without a failed request."""
        return not self.problem and not any(self.failures(request) for request in self.labels)

    def remarks(self) -> list[str]:
        """Return what the tables do not say: why there are no numbers, which runs had failures, what else was seen."""
        remarks = [f"NOT MEASURED: {self.problem}"] if self.problem else []
        for request, label in self.labels.items():
            failed = [
                f"{run[request].failures} of {run[request].requests} in run {number}"
                for number, run in enumerate(self.runs, start=1)
                if run[request].failures
            ]
            if failed:
                remarks.append(f"FAILED REQUESTS, {label}: {', '.join(failed)}")
        where = f"{self.scenario}, kwik {self.kwik}, {count(self.workers, 'worker')}"
        return [f"{where}: {remark}" for remark in remarks + self.findings]


def read_numbers(file: Path, request: str) -> Numbers | None:
    """Read what Locust wrote of one kind of request at the end of a run, or None when no such request ended."""
    with file.open(newline="") as lines:
        row = next((row for row in csv.DictReader(lines) if row["Name"] == request), None)
    if row is None or row["Request Count"] == "0":
        return None
    requests, failures = int(row["Request Count"]), int(row["Failure Count"])
    rps = float(row["Requests/s"]) * (requests - failures) / requests
    return Numbers(requests, failures, rps, float(row["50%"]), float(row["95%"]), float(row["99%"]))


def in_order(results: list[Result]) -> list[Result]:
    """Return the results with 1.18 before 2.0 in each scenario: they are not always measured in this order."""
    places = {place: number for number, place in enumerate(dict.fromkeys((r.workers, r.scenario) for r in results))}
    return sorted(results, key=lambda r: (places[r.workers, r.scenario], r.kwik != OLD))


def notes(results: list[Result]) -> list[str]:
    """Return what a reader has to know of the scenarios that were measured."""
    return [f"{scenario}: {note}" for scenario, note in {r.scenario: r.note for r in results}.items() if note]


def show(value: float | None) -> str:
    """Return a number with three digits or more, or a dash for None."""
    if value is None:
        return "-"
    return f"{value:.0f}" if value >= WHOLE_FROM else f"{value:.3g}"


def show_load(load: tuple[float, ...]) -> str:
    """Return the load averages of the last 1, 5 and 15 minutes."""
    return " ".join(f"{value:.1f}" for value in load)


def count(number: int, what: str) -> str:
    """Return a number with its noun."""
    return f"{number} {what}{'' if number == 1 else 's'}"


def text_table(rows: list[list[str]]) -> str:
    """Return rows, the first of which is the header, as aligned text."""
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return "\n".join("  ".join(map(str.ljust, row, widths)).rstrip() for row in rows)


def markdown_table(rows: list[list[str]]) -> str:
    """Return rows, the first of which is the header, as a table in Markdown."""
    header, *others = ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join([header, "|" + " --- |" * len(rows[0]), *others])


def result_table(results: list[Result]) -> str:
    """Return the table for the terminal: a row for each configuration and kind of request."""
    header = ["scenario", "kwik", "workers", "users", "requests/s", "p50 ms", "p95 ms", "p99 ms", "failed"]
    rows = [[*header, "requests/s of each run", "load before", "load after"]]
    for result in in_order(results):
        for request, label in result.labels.items():
            medians = [show(result.median(request, number)) for number in ("rps", "p50", "p95", "p99")]
            spread = [str(result.failures(request)), result.rps_of_runs(request)]
            load = [show_load(result.load_before), show_load(result.load_after)]
            rows.append([label, result.kwik, str(result.workers), str(result.users), *medians, *spread, *load])
    return text_table(rows)


def markdown(conditions: list[str], versions: list[list[str]], results: list[Result]) -> str:
    """Return a page with the conditions and, for each number of workers, a table with the versions side by side."""
    parts = ["## Conditions", "\n".join(f"- {condition}" for condition in conditions), markdown_table(versions)]
    for workers in dict.fromkeys(result.workers for result in results):
        chosen = [result for result in in_order(results) if result.workers == workers]
        parts += [f"## {count(workers, 'worker')}", markdown_table(_side_by_side(chosen))]
        parts += ["Each run, and the load average (1, 5 and 15 minutes):", markdown_table(_runs(chosen))]
    if noted := notes(results):
        parts += ["## Notes", "\n".join(f"- {note}" for note in noted)]
    if remarks := [remark for result in in_order(results) for remark in result.remarks()]:
        parts += ["## Remarks", "\n".join(f"- {remark}" for remark in remarks)]
    return "\n\n".join(parts) + "\n"


def _side_by_side(results: list[Result]) -> list[list[str]]:
    """Return the medians of both versions, a row for each kind of request."""
    header = ["Scenario", "Users", f"requests/s {OLD}", f"requests/s {NEW}", f"{NEW} / {OLD}"]
    header += [f"{number} ms {kwik}" for number in ("p50", "p95", "p99") for kwik in (OLD, NEW)]
    rows = [[*header, f"failed {OLD}", f"failed {NEW}"]]
    for scenario in dict.fromkeys(result.scenario for result in results):
        by_kwik = {result.kwik: result for result in results if result.scenario == scenario}
        pair = [by_kwik.get(OLD), by_kwik.get(NEW)]
        measured = pair[0] or pair[1]
        for request, label in measured.labels.items():
            old, new = (result.median(request, "rps") if result else None for result in pair)
            row = [label, str(measured.users), show(old), show(new), f"{new / old:.2f}" if old and new else "-"]
            for number in ("p50", "p95", "p99"):
                row += [show(result.median(request, number) if result else None) for result in pair]
            rows.append(row + [str(result.failures(request)) if result else "-" for result in pair])
    return rows


def _runs(results: list[Result]) -> list[list[str]]:
    """Return the requests per second of each run, a row for each configuration and kind of request."""
    rows = [["Scenario", "kwik", "requests/s of each run", "Load before", "Load after"]]
    for result in results:
        load = [show_load(result.load_before), show_load(result.load_after)]
        rows += [[label, result.kwik, result.rps_of_runs(request), *load] for request, label in result.labels.items()]
    return rows
