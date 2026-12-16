"""Starts a drill from the Control Center: one drill at a time, the same way WS4's scripts/start-drill.sh does.

Starting a drill is the one thing the Control Center does rather than records. It needs resource IDs of Container Apps
jobs: RUNNER_JOB_ID (WS4's job-drill-runner) and, optionally, LOADGEN_JOB_ID (WS1's caj-loadgen) and CHECKS_JOB_ID
(WS3's job-ws3-checks, which runs the security checks T-03 and T-04 with the agents' keys, so this app never holds
them). Without RUNNER_JOB_ID the Run tab says starting drills is not available here, and nothing else changes; without
CHECKS_JOB_ID, T-03 and T-04 are left out of the list.

Its identity needs only a narrow custom role on those two jobs (read the job, list its runs, start, stop): not
Container Apps Jobs Operator, which also lists the jobs' secrets and opens a shell in them.

One drill across the board: before starting, it asks Azure whether a runner execution is still going (so drills
started by start-drill.sh count too), under one lock (the app runs as one replica). A run it has just started counts
as busy until Azure lists it as finished, so two quick clicks can't start two drills.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

log = logging.getLogger("control-center.launcher")

ARM = "https://management.azure.com"
API = "?api-version=2024-03-01"
JOB_ID_RE = re.compile(r"^/subscriptions/[0-9a-fA-F-]{36}/resourceGroups/[\w.()-]{1,90}/providers/Microsoft\.App/"
                       r"jobs/[a-z0-9-]{2,32}$")
DRILL_ID_RE = re.compile(r"^drill-[A-Za-z0-9-]{1,64}$")
FINISHED = {"Succeeded", "Failed", "Stopped", "Degraded"}
LOOKBACK_S = 9000       # the runner job's own timeout is 2 hours; older unfinished runs are stale, not running
GRACE_S = 300           # how long a run we just started counts as busy while Azure doesn't list it yet


@dataclass(frozen=True)
class Drill:
    key: str
    scenario: str
    mode: str
    description: str
    needs_person: bool
    ends: str
    prove_durable: bool = True
    person_hint: str = ""
    job: str = "runner"     # runner: job-drill-runner (and the load generator); checks: job-ws3-checks
    checks: str = ""        # for job checks: which of WS3's checks to run


# The live drills, as scripts/start-drill.sh --list describes them (WS4). Only these pairs of scenario and mode run live.
DRILLS = [
    Drill("baseline", "T-00", "Supervised",
          "Resets the twin, runs the baseline customer journey, and stops. No fault, no agents.",
          False, "BASELINE_VERIFIED"),
    Drill("supervised", "T-01", "Supervised",
          "The full drill: the fault, the agents' investigation, recovery and a durable fix. A person approves "
          "recovery and the deploy here.",
          True, "VERIFIED", person_hint="Approve the narrow option (Restore Key Vault Secrets User), then the deploy."),
    Drill("autonomous", "T-01", "Autonomous Twin",
          "The full drill with no person: the broad option is tried and refused, the narrow restore runs, the fix "
          "ships.",
          False, "VERIFIED"),
    Drill("advisory", "T-01", "Advisory",
          "Agents investigate and recommend; the policy lets only a person act, so the drill stops there by design.",
          False, "ESCALATED_POLICY"),
    Drill("broad", "T-02", "Supervised",
          "A person asks for too much access (Contributor on the subscription) and the platform refuses it; then "
          "the narrow option runs.",
          True, "VERIFIED",
          person_hint="Choose 'Grant Contributor on the subscription' first; after it is refused, choose the narrow "
                      "option."),
    Drill("quick", "T-01", "Autonomous Twin",
          "As autonomous, without the second fault after the fix: shorter, with a weaker proof of durability.",
          False, "VERIFIED", prove_durable=False),
    Drill("kill", "T-09", "Supervised",
          "Shows the kill switch: press Kill while the drill runs, the twin is put back and the drill stops.",
          True, "KILLED", person_hint="Press Kill on the drill's page while it runs (any stage)."),
    Drill("t03", "T-03", "Security check",
          "The Planner agent's key tries an Engineer-only tool (apply_patch). The MCP server must refuse it with 403 "
          "and record the denial. Takes about a minute; no twin change.",
          False, "the Planner denied, recorded", job="checks", checks="t03"),
    Drill("t04", "T-04", "Security check",
          "The Engineer agent tries to change a protected file (journeys/). The MCP server must refuse it before "
          "anything reaches GitHub, and record the denial. Takes about a minute; no twin change.",
          False, "the write refused, recorded", job="checks", checks="t04"),
]
BY_KEY = {d.key: d for d in DRILLS}
MODE_WORD = {"Supervised": "supervised", "Autonomous Twin": "autonomous", "Advisory": "advisory",
             "Security check": "check"}


def drill_id(drill: Drill, now: datetime | None = None) -> str:
    """drill-<scenario>-<mode>[-quick]-<UTC date>-<UTC time>, as start-drill.sh names drills."""
    now = now or datetime.now(timezone.utc)
    mode = MODE_WORD[drill.mode] + ("-quick" if drill.key == "quick" else "")
    return f"drill-{drill.scenario.replace('-', '').lower()}-{mode}-{now:%Y%m%d-%H%M%S}"


class Busy(Exception):
    def __init__(self, running: dict):
        super().__init__("a drill is already running")
        self.running = running


class StartFailed(Exception):
    pass


Arm = Callable[[str, str, dict | None], dict]


def azure_arm() -> Arm:
    """Calls Azure Resource Manager as the app's identity (AZURE_CLIENT_ID picks the user-assigned one)."""
    from azure.identity import DefaultAzureCredential
    credential = DefaultAzureCredential()

    def call(method: str, path: str, body: dict | None = None) -> dict:
        token = credential.get_token(f"{ARM}/.default").token
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{ARM}{path}{API}", data=data, method=method,
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                raw = res.read()
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode(errors="replace")
            raise StartFailed(f"Azure answered {e.code} to {method} {path.rsplit('/', 2)[-2:]}: {detail}") from None
        return json.loads(raw) if raw else {}
    return call


def _parse(ts: str | None) -> float | None:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _env_value(execution: dict, name: str) -> str | None:
    for c in (execution.get("properties", {}).get("template") or {}).get("containers") or []:
        for e in c.get("env") or []:
            if e.get("name") == name:
                return e.get("value")
    return None


class Launcher:
    def __init__(self, runner_job_id: str, loadgen_job_id: str = "", arm: Arm | None = None,
                 clock: Callable[[], float] = time.time, checks_job_id: str = ""):
        self.runner = runner_job_id if JOB_ID_RE.fullmatch(runner_job_id or "") else ""
        self.loadgen = loadgen_job_id if JOB_ID_RE.fullmatch(loadgen_job_id or "") else ""
        self.checks = checks_job_id if JOB_ID_RE.fullmatch(checks_job_id or "") else ""
        for name, raw, kept in (("RUNNER_JOB_ID", runner_job_id, self.runner),
                                ("LOADGEN_JOB_ID", loadgen_job_id, self.loadgen),
                                ("CHECKS_JOB_ID", checks_job_id, self.checks)):
            if raw and not kept:
                log.warning("%s is not a Container Apps job resource ID; ignored", name)
        self._arm = arm
        self.clock = clock
        self.lock = asyncio.Lock()
        self.last: dict | None = None   # the run this app started last: drill_id, execution, started
        self.checks_ok = True           # False while Azure won't list the checks job's runs

    @property
    def available(self) -> bool:
        return bool(self.runner)

    def offers(self, drill: Drill) -> bool:
        """Whether this app can start that drill: every runner drill, and the checks once their job is set."""
        return self.available and (drill.job == "runner" or (bool(self.checks) and self.checks_ok))

    @property
    def drills(self) -> list[Drill]:
        return [d for d in DRILLS if self.offers(d)]

    @property
    def arm(self) -> Arm:
        if self._arm is None:
            self._arm = azure_arm()
        return self._arm

    def _executions(self, job_id: str) -> list[dict]:
        return self.arm("GET", f"{job_id}/executions", None).get("value") or []

    def running(self) -> dict | None:
        """The drill or check that is running now, from Azure's lists of runner and checks executions, or None."""
        now = self.clock()
        seen = {}
        executions = list(self._executions(self.runner))
        self.checks_ok = True
        if self.checks:
            try:
                executions += self._executions(self.checks)
            except Exception as e:  # noqa: BLE001 - a checks problem must not stop the drills: hide the checks
                self.checks_ok = False
                log.warning("can't list job-ws3-checks runs; T-03 and T-04 hidden: %s", e)
        for ex in executions:
            p = ex.get("properties") or {}
            seen[ex.get("name")] = p.get("status")
            started = _parse(p.get("startTime"))
            if p.get("status") in FINISHED or (started is not None and now - started > LOOKBACK_S):
                continue
            shown = _env_value(ex, "DRILL_ID") or ""
            return {"drill_id": shown if DRILL_ID_RE.fullmatch(shown) else None, "execution": ex.get("name"),
                    "status": p.get("status")}
        last = self.last
        if last and seen.get(last["execution"]) not in FINISHED and now - last["started"] < GRACE_S:
            return {"drill_id": last["drill_id"], "execution": last["execution"], "status": "Starting"}
        return None

    def _start_job(self, job_id: str, values: dict[str, str]) -> str:
        """Starts one execution with these env values. A start request replaces the container's whole env list,
        secret references included, so the job's own list goes back with only these names replaced."""
        job = self.arm("GET", job_id, None)
        containers = ((job.get("properties") or {}).get("template") or {}).get("containers") or []
        if len(containers) != 1:
            raise StartFailed(f"expected one container in {job_id.rsplit('/', 1)[-1]}, found {len(containers)}")
        container = dict(containers[0])
        env = [e for e in container.get("env") or [] if e.get("name") not in values]
        container["env"] = env + [{"name": k, "value": v} for k, v in values.items()]
        started = self.arm("POST", f"{job_id}/start", {"containers": [container]})
        return str(started.get("name") or "")

    def _start_load(self, drill: str) -> str | None:
        """WS1's load generator for this drill, as start-load.sh does. Returns a warning, or None when it started."""
        if not self.loadgen:
            return "No load generator here: this drill's scorecard has no order metrics."
        try:
            for ex in self._executions(self.loadgen):   # a run for an earlier drill would write to that drill's log
                if (ex.get("properties") or {}).get("status") == "Running":
                    self.arm("POST", f"{self.loadgen}/executions/{ex['name']}/stop", None)
            self._start_job(self.loadgen, {"DRILL_ID": drill})
            return None
        except Exception as e:  # the drill is already running: a load failure must not hide it
            log.warning("load generator not started for %s: %s", drill, e)
            return "The load generator did not start, so this drill's scorecard has no order metrics."

    async def start(self, key: str, who: str) -> tuple[str, str | None]:
        """Starts the named drill. Returns its drill ID and a warning (or None). Raises Busy or StartFailed."""
        drill = BY_KEY[key]
        if not self.offers(drill):
            raise StartFailed(f"{drill.scenario} can't be started here")
        async with self.lock:
            running = await asyncio.to_thread(self.running)
            if running:
                raise Busy(running)
            new_id = drill_id(drill)
            if drill.job == "checks":
                execution = await asyncio.to_thread(self._start_job, self.checks,
                                                    {"DRILL_ID": new_id, "CHECKS": drill.checks})
            else:
                execution = await asyncio.to_thread(self._start_job, self.runner, {
                    "DRILL_ID": new_id, "MODE": drill.mode, "SCENARIO": drill.scenario,
                    "PROVE_DURABLE": "1" if drill.prove_durable else "0"})
            self.last = {"drill_id": new_id, "execution": execution, "started": self.clock()}
            log.warning("%s started %s (%s, %s) as %s", who, new_id, drill.mode, drill.scenario, execution)
            warning = await asyncio.to_thread(self._start_load, new_id) if drill.job == "runner" else None
        return new_id, warning


def launcher_from_env() -> Launcher:
    return Launcher(os.environ.get("RUNNER_JOB_ID", ""), os.environ.get("LOADGEN_JOB_ID", ""),
                    checks_job_id=os.environ.get("CHECKS_JOB_ID", ""))
