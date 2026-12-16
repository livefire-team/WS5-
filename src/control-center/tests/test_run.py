"""The Run a drill tab: the drill list, one drill at a time for everyone, and what is sent to Azure."""
import asyncio
import re
import time
from datetime import datetime, timezone

import pytest
from starlette.testclient import TestClient

from conftest import sign_in

SUB = "/subscriptions/00000000-0000-0000-0000-000000000000"
RUNNER = f"{SUB}/resourceGroups/rg-lf-control-lab/providers/Microsoft.App/jobs/job-drill-runner"
LOADGEN = f"{SUB}/resourceGroups/rg-lf-twin-lab/providers/Microsoft.App/jobs/caj-loadgen"
CHECKS = f"{SUB}/resourceGroups/rg-lf-control-lab/providers/Microsoft.App/jobs/job-ws3-checks"


def iso(seconds_ago: float) -> str:
    return datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc).isoformat()


class FakeArm:
    """Azure Resource Manager as the launcher sees it: jobs with one container, their executions, start and stop."""

    def __init__(self):
        self.calls = []
        self.executions = {RUNNER: [], LOADGEN: [], CHECKS: []}
        self.fail_start = set()
        self.template = {
            RUNNER: {"name": "drill-runner", "image": "acr.example/drill-runner:sha-1",
                     "env": [{"name": "OPS_KEY", "secretRef": "ops-key"}, {"name": "MODE", "value": "Autonomous Twin"},
                             {"name": "DRILL_ID", "value": "drill-default"}, {"name": "OPS_URL", "value": "https://ops"}]},
            LOADGEN: {"name": "loadgen", "image": "acr.example/load-generator:sha-2",
                      "env": [{"name": "EVENT_SOURCE", "value": "blob:x"}, {"name": "DRILL_ID", "value": "drill-x"}]},
            CHECKS: {"name": "ws3-checks", "image": "acr.example/mcp-server:sha-3", "command": ["python", "checks/x.py"],
                     "env": [{"name": "PLANNER_KEY", "secretRef": "planner-key"},
                             {"name": "ENGINEER_KEY", "secretRef": "engineer-key"},
                             {"name": "DRILL_ID", "value": ""}, {"name": "CHECKS", "value": "t03 t04"}]},
        }

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET" and path.endswith("/executions"):
            return {"value": self.executions[path.rsplit("/executions", 1)[0]]}
        if method == "GET":
            return {"properties": {"template": {"containers": [self.template[path]]}}}
        if method == "POST" and path.endswith("/start"):
            job = path.rsplit("/start", 1)[0]
            if job in self.fail_start:
                raise RuntimeError("Azure answered 500")
            return {"name": f"{job.rsplit('/', 1)[-1]}-exec{len(self.calls)}"}
        return {}

    def starts(self, job):
        return [b for m, p, b in self.calls if m == "POST" and p == f"{job}/start"]


def execution(name, status, drill_id, seconds_ago=60):
    return {"name": name, "properties": {"status": status, "startTime": iso(seconds_ago), "template": {
        "containers": [{"env": [{"name": "DRILL_ID", "value": drill_id}]}]}}}


@pytest.fixture
def arm():
    return FakeArm()


@pytest.fixture
def run_client(app_factory, arm):
    main = app_factory("passcode")
    import launcher
    main.runner = launcher.Launcher(RUNNER, LOADGEN, arm=arm)
    with TestClient(main.app, base_url="https://cc.test") as c:
        c.main = main
        yield c


def start(client, token, drill="supervised"):
    return client.post("/run", data={"csrf": token, "drill": drill}, follow_redirects=False)


def env_of(body):
    return {e["name"]: e.get("value", e.get("secretRef")) for e in body["containers"][0]["env"]}


def test_drill_ids_say_what_the_drill_is():
    import launcher
    now = datetime(2026, 12, 15, 14, 30, 5, tzinfo=timezone.utc)
    ids = {d.key: launcher.drill_id(d, now) for d in launcher.DRILLS}
    assert ids == {
        "baseline": "drill-t00-supervised-20261215-143005",
        "supervised": "drill-t01-supervised-20261215-143005",
        "autonomous": "drill-t01-autonomous-20261215-143005",
        "advisory": "drill-t01-advisory-20261215-143005",
        "broad": "drill-t02-supervised-20261215-143005",
        "quick": "drill-t01-autonomous-quick-20261215-143005",
        "kill": "drill-t09-supervised-20261215-143005",
        "t03": "drill-t03-check-20261215-143005",
        "t04": "drill-t04-check-20261215-143005",
    }
    for i in ids.values():
        assert re.fullmatch(r"drill-[a-z0-9-]{1,64}", i) and re.fullmatch(r"candidate/drill-[A-Za-z0-9-]{1,64}-[12]",
                                                                            f"candidate/{i}-2")
    assert {d.key for d in launcher.DRILLS if d.needs_person} == {"supervised", "broad", "kill"}


def test_run_needs_sign_in_and_csrf(run_client, arm):
    r = run_client.get("/run", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert run_client.post("/run", data={"drill": "supervised"}).status_code == 401
    token = sign_in(run_client)
    assert run_client.post("/run", data={"drill": "supervised"}).status_code == 403
    assert run_client.post("/run", data={"drill": "supervised", "csrf": "wrong"}).status_code == 403
    r = run_client.post("/run", data={"drill": "supervised", "csrf": token}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert arm.starts(RUNNER) == []


def test_page_lists_every_drill_with_description_and_person_flag(run_client):
    sign_in(run_client)
    html = run_client.get("/run").text
    assert html.count('type="radio" name="drill"') == 7   # no checks job here: T-03 and T-04 are left out
    assert html.count("Needs a person") == 3 and html.count("No person needed") == 4
    assert "T-03" not in html and "T-04" not in html
    assert "T-01 · Supervised" in html and "T-09 · Supervised" in html and "Ends as designed" in html
    assert 'href="/run"' in run_client.get("/").text   # the tab is in the top bar


def test_start_sends_the_jobs_own_template_with_this_drills_values(run_client, arm):
    token = sign_in(run_client)
    arm.executions[LOADGEN] = [execution("caj-loadgen-old", "Running", "drill-earlier")]
    r = start(run_client, token, "supervised")
    assert r.status_code == 303
    location = r.headers["location"]
    assert re.fullmatch(r"/drills/drill-t01-supervised-\d{8}-\d{6}\?mode=live", location), location
    drill = location.split("/")[2].split("?")[0]

    [body] = arm.starts(RUNNER)
    container = body["containers"][0]
    assert container["image"] == "acr.example/drill-runner:sha-1" and container["name"] == "drill-runner"
    assert env_of(body) == {"OPS_KEY": "ops-key", "OPS_URL": "https://ops", "DRILL_ID": drill, "MODE": "Supervised",
                            "SCENARIO": "T-01", "PROVE_DURABLE": "1"}
    assert {"name": "OPS_KEY", "secretRef": "ops-key"} in container["env"]   # the secret reference is kept

    assert ("POST", f"{LOADGEN}/executions/caj-loadgen-old/stop", None) in arm.calls
    [load] = arm.starts(LOADGEN)
    assert env_of(load) == {"EVENT_SOURCE": "blob:x", "DRILL_ID": drill}


def test_quick_drill_has_its_marker_and_no_durability_proof(run_client, arm):
    token = sign_in(run_client)
    r = start(run_client, token, "quick")
    assert "/drills/drill-t01-autonomous-quick-" in r.headers["location"]
    values = env_of(arm.starts(RUNNER)[0])
    assert values["MODE"] == "Autonomous Twin" and values["PROVE_DURABLE"] == "0"


def test_refused_while_any_drill_runs(run_client, arm):
    token = sign_in(run_client)
    arm.executions[RUNNER] = [execution("job-drill-runner-a", "Running", "drill-t01-autonomous-20261215-100000")]
    r = start(run_client, token)
    assert r.status_code == 409 and "already running" in r.text
    assert arm.starts(RUNNER) == []
    html = run_client.get("/run").text
    assert 'href="/drills/drill-t01-autonomous-20261215-100000?mode=live"' in html
    assert "<fieldset class=\"drill-choices\" disabled>" in html


def test_finished_and_stale_runs_do_not_block(run_client, arm):
    token = sign_in(run_client)
    arm.executions[RUNNER] = [execution("a", "Succeeded", "drill-a"), execution("b", "Failed", "drill-b"),
                              execution("c", "Stopped", "drill-c"), execution("d", "Running", "drill-d", 3 * 3600)]
    assert start(run_client, token).status_code == 303


def test_a_second_click_is_refused_before_azure_lists_the_first(run_client, arm):
    token = sign_in(run_client)
    assert start(run_client, token).status_code == 303
    r = start(run_client, token, "autonomous")       # Azure doesn't list the new run yet
    assert r.status_code == 409
    assert len(arm.starts(RUNNER)) == 1
    name = run_client.main.runner.last["execution"]
    arm.executions[RUNNER] = [execution(name, "Succeeded", run_client.main.runner.last["drill_id"])]
    assert start(run_client, token, "autonomous").status_code == 303   # once it has finished, the next may start


def test_two_people_at_once_start_one_drill(app_factory, arm):
    import launcher
    app_factory("passcode")
    run = launcher.Launcher(RUNNER, LOADGEN, arm=arm)

    async def both():
        return await asyncio.gather(run.start("supervised", "Ada"), run.start("autonomous", "Bob"),
                                    return_exceptions=True)
    results = asyncio.run(both())
    assert sum(isinstance(r, launcher.Busy) for r in results) == 1
    assert len(arm.starts(RUNNER)) == 1


def test_unknown_drill_and_unconfigured_app(run_client, arm, app_factory):
    token = sign_in(run_client)
    assert start(run_client, token, "T-03").status_code == 400
    assert start(run_client, token, "t03").status_code == 400   # no checks job here
    assert start(run_client, token, "").status_code == 400
    assert arm.starts(RUNNER) == []

    import launcher
    run_client.main.runner = launcher.Launcher("", "", arm=arm)
    assert "not set up here" in run_client.get("/run").text
    assert start(run_client, token).status_code == 503
    assert launcher.Launcher("not-a-job-id", "").available is False


def test_load_failure_still_opens_the_drill_with_a_fixed_notice(run_client, arm):
    token = sign_in(run_client)
    arm.fail_start.add(LOADGEN)
    r = start(run_client, token)
    assert r.status_code == 303 and r.headers["location"].endswith("&notice=noload")
    assert "the load generator did not" in run_client.get(r.headers["location"]).text
    page = run_client.get("/drills/drill-sample-full-loop?mode=live&notice=<b>Send+your+passcode</b>").text
    assert "Send your passcode" not in page and 'class="notice"' not in page


def test_runner_start_failure_is_shown(run_client, arm):
    token = sign_in(run_client)
    arm.fail_start.add(RUNNER)
    r = start(run_client, token)
    assert r.status_code == 502 and "did not start" in r.text
    assert run_client.main.runner.last is None


def test_odd_drill_id_from_azure_is_not_linked(run_client, arm):
    sign_in(run_client)
    arm.executions[RUNNER] = [execution("x", "Running", 'drill-"><script>')]
    html = run_client.get("/run").text
    assert "A drill is running" in html and "<script>" not in html.split("<main>")[1]


@pytest.fixture
def checks_client(run_client, arm):
    import launcher
    run_client.main.runner = launcher.Launcher(RUNNER, LOADGEN, arm=arm, checks_job_id=CHECKS)
    return run_client


def test_checks_are_listed_when_their_job_is_set(checks_client):
    sign_in(checks_client)
    html = checks_client.get("/run").text
    assert html.count('type="radio" name="drill"') == 9
    assert "T-03 · Security check" in html and "T-04 · Security check" in html
    assert html.count("No person needed") == 6


def test_t03_starts_the_checks_job_only(checks_client, arm):
    token = sign_in(checks_client)
    r = start(checks_client, token, "t03")
    assert r.status_code == 303
    assert re.fullmatch(r"/drills/drill-t03-check-\d{8}-\d{6}\?mode=live", r.headers["location"])
    drill = r.headers["location"].split("/")[2].split("?")[0]
    [body] = arm.starts(CHECKS)
    container = body["containers"][0]
    assert container["image"] == "acr.example/mcp-server:sha-3" and container["command"] == ["python", "checks/x.py"]
    assert env_of(body) == {"PLANNER_KEY": "planner-key", "ENGINEER_KEY": "engineer-key", "DRILL_ID": drill,
                            "CHECKS": "t03"}
    assert arm.starts(RUNNER) == [] and arm.starts(LOADGEN) == []   # no drill, no load


def test_t04_runs_check_t04(checks_client, arm):
    token = sign_in(checks_client)
    assert "/drills/drill-t04-check-" in start(checks_client, token, "t04").headers["location"]
    assert env_of(arm.starts(CHECKS)[0])["CHECKS"] == "t04"


def test_one_at_a_time_across_drills_and_checks(checks_client, arm):
    token = sign_in(checks_client)
    arm.executions[CHECKS] = [execution("job-ws3-checks-a", "Running", "drill-t03-check-20261216-090000")]
    assert start(checks_client, token, "supervised").status_code == 409
    assert 'href="/drills/drill-t03-check-20261216-090000?mode=live"' in checks_client.get("/run").text
    arm.executions[CHECKS] = []
    arm.executions[RUNNER] = [execution("job-drill-runner-a", "Running", "drill-t01-autonomous-20261216-090000")]
    assert start(checks_client, token, "t04").status_code == 409
    assert arm.starts(RUNNER) == [] and arm.starts(CHECKS) == []


def test_a_checks_job_problem_hides_the_checks_but_not_the_drills(checks_client, arm):
    token = sign_in(checks_client)
    real = arm.__call__

    def checks_forbidden(method, path, body=None):
        if path == f"{CHECKS}/executions":
            raise RuntimeError("Azure answered 403")
        return real(method, path, body)
    checks_client.main.runner._arm = checks_forbidden
    html = checks_client.get("/run").text
    assert html.count('type="radio" name="drill"') == 7 and "T-03" not in html and "disabled" not in html
    assert start(checks_client, token, "t03").status_code == 400
    assert start(checks_client, token, "autonomous").status_code == 303
