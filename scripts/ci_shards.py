"""Full-PR timing pilot. Load the pytest plugin explicitly, never via conftest."""

from collections import Counter, defaultdict
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import re
import sys
from xml.etree import ElementTree


VERSIONS = ("3.12", "3.13")
GROUPS = ("c-g", "h-o", "rest")
PROTECTED = "tests/behavior_contracts/"
RESULTS = Path("test-results")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def group_for(path):
    for group in GROUPS[:2]:
        if re.fullmatch(rf"tests/test_[{group}][^/]*\.py", path):
            return group
    return "rest"


def select(inventory, group):
    require(inventory and len({key for key, _ in inventory}) == len(inventory),
            "empty inventory or duplicate node IDs")
    result = []
    for key, path in inventory:
        require(path.startswith("tests/") and path.endswith(".py") and key.startswith(path + "::"),
                f"invalid test path: {path}")
        if group_for(path) == group:
            result.append(key)
    require(result, f"empty group: {group}")
    return result


def run_identity():
    return {key: os.environ[key] for key in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")}


def save(name, group, inventory, selected, outcomes):
    RESULTS.mkdir(exist_ok=True)
    data = dict(schema=1, run=run_identity(), python=platform.python_version(), group=group,
                inventory=inventory, selected=selected, outcomes=outcomes)
    (RESULTS / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


def pytest_addoption(parser):
    parser.addoption("--ci-group", choices=GROUPS, required=True)


def pytest_configure(config):
    import pytest

    group = config.getoption("--ci-group")

    class Worker:
        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_collection_modifyitems(self, items):
            result = yield
            full = [(item.nodeid, item.path.relative_to(config.rootpath).as_posix()) for item in items]
            config.workeroutput["inventory"] = full
            items[:] = [item for item, (_, path) in zip(items, full) if group_for(path) == group]
            return result

    config.pluginmanager.register(Worker() if hasattr(config, "workerinput") else Controller(group))


def completed(events):
    if events[-2:] == ["teardown:passed", "finish"]:
        for status in ("passed", "skipped", "xfail"):
            if events[:-2] == ["setup:passed", "call:" + status]:
                return status
            if status != "passed" and events[:-2] == ["setup:" + status]:
                return status
    raise ValueError(f"invalid test lifecycle: {events}")


class Controller:
    def __init__(self, group):
        self.group = group
        self.started = []
        self.collections = []
        self.finishes = []
        self.events = defaultdict(list)
        self.errors = []

    def pytest_configure_node(self, node):
        self.started.append(node.gateway.id)

    def pytest_xdist_node_collection_finished(self, node, ids):
        self.collections.append((node.gateway.id, list(ids)))

    def pytest_testnodedown(self, node, error):
        output = getattr(node, "workeroutput", {})
        if error is not None or output.get("exitstatus") != 0 or output.get("shouldfail") or output.get("shouldstop"):
            self.errors.append(node.gateway.id)
        self.finishes.append((node.gateway.id, output.get("inventory")))

    def pytest_collectreport(self, report):
        if report.failed:
            self.errors.append(report.nodeid)

    def pytest_runtest_logreport(self, report):
        status = report.outcome
        if hasattr(report, "wasxfail"):
            status = "xfail" if report.skipped else "xpass"
        self.events[report.nodeid].append(report.when + ":" + status)

    def pytest_runtest_logfinish(self, nodeid):
        self.events[nodeid].append("finish")

    def proof(self):
        workers = Counter(self.started)
        require(not self.errors and len(self.started) == len(workers) == 4
                and Counter(i for i, _ in self.collections) == Counter(i for i, _ in self.finishes) == workers,
                f"incomplete or restarted workers: {self.started}, errors: {self.errors}")
        full = self.finishes[0][1]
        require(full and all(inv == full for _, inv in self.finishes), "worker inventories differ")
        selected = select(full, self.group)
        require(all(ids == selected for _, ids in self.collections), "unexpected xdist selection")
        require(set(self.events) == set(selected), "missing or extra completion")
        outcomes = {key: completed(self.events[key]) for key in selected}
        return full, selected, outcomes

    def pytest_sessionfinish(self, session, exitstatus):
        if exitstatus:
            return
        try:
            save("manifest", self.group, *self.proof())
        except ValueError as error:
            print(f"CI evidence rejected: {error}", file=sys.stderr)
            session.exitstatus = 1


def plain_ids(output):
    lines = output.strip().splitlines()
    require(lines, "empty plain collection")
    summary = re.fullmatch(r"(\d+)(?:/(\d+))? tests? collected(?: \((\d+) deselected\))? in .+", lines[-1])
    keys = [line for line in lines if line.startswith("tests/") and "::" in line]
    require(summary and int(summary[1]) == len(keys) == len(set(keys)) > 0
            and int(summary[2] or summary[1]) == len(keys) + int(summary[3] or 0),
            "ambiguous or incomplete plain collection")
    return keys


def xml_outcomes(xml, selected):
    # pytest's mangle_test_address splits only before the first parameter bracket.
    lookup = {}
    for key in selected:
        base, bracket, params = key.partition("[")
        path, *names = base.split("::")
        address = (".".join([path.removesuffix(".py").replace("/", "."), *names[:-1]]),
                   names[-1] + bracket + params)
        require(address not in lookup, f"ambiguous JUnit address: {address}")
        lookup[address] = key
    root = ElementTree.parse(xml).getroot()
    require(root.tag == "testsuites" and len(root) == 1 and root[0].tag == "testsuite", "bad JUnit")
    suite = root[0]
    require(int(suite.attrib["tests"]) == len(selected) > 0 and all(row.tag == "testcase" for row in suite)
            and suite.get("errors") == suite.get("failures") == "0", "incomplete JUnit")
    outcomes = {}
    for row in suite.findall("testcase"):
        key = lookup.pop((row.attrib["classname"], row.attrib["name"]))
        require(all(child.tag in {"properties", "system-out", "system-err", "skipped"} for child in row),
                f"failed JUnit case: {key}")
        skips = row.findall("skipped")
        require(len(skips) <= 1, "multiple skips")
        outcomes[key] = {"pytest.skip": "skipped", "pytest.xfail": "xfail"}[skips[0].attrib["type"]] if skips else "passed"
    require(not lookup and int(suite.attrib["skipped"]) == sum(v != "passed" for v in outcomes.values()),
            "missing cases or incorrect skips")
    return outcomes


def plain(name):
    ids = plain_ids(Path(name + ".collection").read_text(encoding="utf-8"))
    full = [[key, key.split("::", 1)[0]] for key in ids]
    outcomes = xml_outcomes(RESULTS / (name + ".xml"), ids)
    if name.startswith("linux-"):
        protected_passed(full, outcomes)
    save(name, name, full, ids, outcomes)


def check_summary(summary, outcomes):
    # Read the original Actions step summary offline. Never pipe the timed command.
    statuses, _, duration = summary.strip().partition(" in ")
    require(re.fullmatch(r"\d+(?:\.\d+)?s(?: \(\d+:\d\d:\d\d\))?", duration), "invalid pytest duration")
    counts = {}
    for entry in statuses.split(", "):
        match = re.fullmatch(r"(\d+) (passed|skipped|xfailed|deselected|warnings?)", entry)
        require(match, f"unexpected pytest status: {entry}")
        kind = "warning" if match[2] == "warnings" else match[2]
        require(kind not in counts, f"duplicate pytest status: {entry}")
        counts[kind] = int(match[1])
    counts.pop("warning", None)
    counts.pop("deselected", None)
    require(counts == Counter("xfailed" if v == "xfail" else v for v in outcomes.values()),
            "pytest summary differs from JUnit")


def protected_passed(inventory, outcomes):
    protected = [key for key, path in inventory if path.startswith(PROTECTED)]
    require(protected and all(outcomes[key] == "passed" for key in protected), "missing or skipped protected cases")


def environment():
    packages = sorted((d.name.lower(), d.version) for d in metadata.distributions())
    data = dict(python=platform.python_version(), image=os.environ["ImageVersion"], os=os.environ["ImageOS"],
                arch=os.environ["RUNNER_ARCH"],
                cache=os.environ["CACHE_HIT"], key=os.environ["CACHE_KEY"], packages=packages)
    require(data["cache"] == "true" and data["key"], "pilot requires an exact dependency cache hit")
    (RESULTS / "environment.json").write_text(json.dumps(data), encoding="utf-8")


def read_json(path):
    def unique(pairs):
        require(len(pairs) == len(dict(pairs)), f"duplicate keys: {path}")
        return dict(pairs)
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def evidence(folder, run, version, group, name):
    data = read_json(folder / (name + ".json"))
    env = read_json(folder / "environment.json")
    require(data["schema"] == 1 and data["run"] == run and data["group"] == group
            and data["python"] == env["python"] and re.fullmatch(re.escape(version) + r"\.\d+", data["python"]),
            f"stale or wrong manifest: {folder}")
    require(env["packages"] and env["key"] and env["image"] and env["os"] and env["arch"] and env["cache"] == "true",
            "incomplete environment")
    selected = data["selected"]
    require(xml_outcomes(folder / (name + ".xml"), selected) == data["outcomes"], "JUnit outcome mismatch")
    if name != "manifest":
        require(data["inventory"] == [[key, key.split("::", 1)[0]] for key in selected],
                "plain inventory differs from selection")
    return data, env


def verify(root, run):
    attempt = run["GITHUB_RUN_ATTEMPT"]
    cells = {(v, g): root / f"pytest-linux-{v}-{g}-{attempt}" for v in VERSIONS for g in GROUPS}
    require(set(root.iterdir()) == set(cells.values()), "expected exactly six Linux artifacts")
    results = {}
    for version in VERSIONS:
        inventory = environment_info = None
        union = Counter()
        outcomes = {}
        for group in GROUPS:
            folder = cells[version, group]
            require({p.name for p in folder.iterdir()} == {"manifest.json", "manifest.xml", "environment.json"},
                    f"wrong files in {folder}")
            data, env = evidence(folder, run, version, group, "manifest")
            if inventory is None:
                inventory, environment_info = data["inventory"], env
            require(data["inventory"] == inventory and env == environment_info, "collection or environment drift")
            require(data["selected"] == select(inventory, group), "incorrect partition")
            union.update(data["selected"])
            outcomes.update(data["outcomes"])
        require(union == Counter(key for key, _ in inventory), "incomplete or overlapping partitions")
        protected_passed(inventory, outcomes)
        results[version] = inventory, outcomes, environment_info
    return results


def windows(folder, run):
    return {name: evidence(folder, run, "3.13", name, name) for name in ("serial", "remaining")}


def check_plain(folder, name, data):
    check_summary((folder / (name + ".summary")).read_text(encoding="utf-8"), data["outcomes"])


def check_control(control, before):
    require(before["GITHUB_RUN_ATTEMPT"] == "1", "expected first attempt")
    results = {}
    for version in VERSIONS:
        name = f"linux-{version}-test-all"
        data, env = evidence(control / version, before, version, name, name)
        check_plain(control / version, name, data)
        protected_passed(data["inventory"], data["outcomes"])
        results[version] = data["inventory"], data["outcomes"], env
    smoke = windows(control / "windows", before)
    for name, (data, _) in smoke.items():
        check_plain(control / "windows", name, data)
    return results, smoke


def compare(control, candidate, before, after):
    """Compare downloaded receipts with independently supplied Actions run identities."""
    require(before["GITHUB_RUN_ATTEMPT"] == after["GITHUB_RUN_ATTEMPT"] == "1"
            and before["GITHUB_SHA"] != after["GITHUB_SHA"] and before["GITHUB_RUN_ID"] != after["GITHUB_RUN_ID"],
            "expected two distinct first attempts")
    original, smoke = check_control(control, before)
    results = verify(candidate / "linux", after)
    for version in VERSIONS:
        require(results[version] == original[version], f"Linux {version} differs from control")
    for name, (right, other) in windows(candidate / "windows", after).items():
        check_plain(candidate / "windows", name, right)
        left, env = smoke[name]
        require(env == other and left == dict(right, run=before), f"Windows {name} differs from control")


if __name__ == "__main__":
    command, *args = sys.argv[1:]
    if command == "verify":
        verify(Path(args[0]), run_identity())
        windows(Path(args[1]), run_identity())
    elif command == "control":
        check_control(Path(args[0]), read_json(Path(args[1])))
    elif command == "record":
        for name in args:
            if name != "group":
                plain(name)
        environment()
    elif command == "compare":
        control, candidate, before, after = map(Path, args)
        compare(control, candidate, read_json(before), read_json(after))
    else:
        raise SystemExit("expected verify, record, control or compare")
