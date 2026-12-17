#!/usr/bin/env python3
"""The dashboard's calendar, trend and freshness logic, run as JavaScript.

`web/dashboard.html` carries its pure logic between two sentinel
comments. This module extracts that block verbatim and executes it under
Node against frozen fixtures, so every assertion here is made against
the code the page actually runs — not against a string search for a
source fragment that could be present and still wrong.

It runs the page's rendering code too. `_PageRuntime` evaluates the whole
inline script in a Node vm against a small stub DOM, so the chart
configuration, the gap descriptions and the historical cards are asserted
as the page builds them — the integration, not only the functions
underneath it.

What the corrections must hold to:

  calendar  The chart axis is a continuous monthly calendar. A month with
            no observation holds `null`, never 0, is never interpolated,
            extrapolated or carried forward, and Chart.js is told not to
            bridge it. September and November 2026 are two months apart on
            screen because October 2026 sits between them.

  trend     The displayed three-month trend is computed only from four
            observations on four consecutive calendar months ending at the
            displayed reference period. Otherwise it reports that it is
            unavailable, which is not the same statement as "stable".

  status    The reason a month is missing comes from the reviewed registry
            or the published release manifest. It is never inferred from
            the absence, and when availability metadata cannot be read the
            page says so rather than defaulting to current or approved.
            The two authorities carry independent validity: a failed
            release manifest is evidence of nothing, and never evidence
            that a release was not published.

  markers   An observation whose neighbouring months are both absent has
            no line segment on either side, so it is drawn with a point
            marker or it is not drawn at all. Continuous stretches keep
            none, and no marker bridges a gap.

  registry  The runtime check is the contract in
            scripts/unavailable_periods.py, not a subset of it: an entry
            the finalization gate would reject is never shown as a
            reviewed exception.

  quintile  Q1 is found by group_id. The historical comparisons are
            invariant to the order of dmi_by_group, and a missing or
            duplicated Q1 withholds the figures rather than substituting
            another income fifth.

Everything runs offline: no BLS access, no deployment, no network.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import unavailable_periods

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "web" / "dashboard.html"
FIXTURES = ROOT / "tests" / "fixtures"
REGISTRY = ROOT / "registry" / "unavailable_periods.json"
LIVE_TIMESERIES = ROOT / "data" / "outputs" / "published" / "dmi_timeseries.json"
RELEASES = ROOT / "data" / "outputs" / "releases.json"
#: Frozen slice of the published series across the October 2026 gap. Real
#: published values; see tests/fixtures/README.md.
GAP_TIMESERIES = FIXTURES / "dmi_timeseries_2026_gap.json"

START_SENTINEL = "// ===== DMI-DASHBOARD-LOGIC-START ====="
END_SENTINEL = "// ===== DMI-DASHBOARD-LOGIC-END ====="

QUINTILES = ["Q1", "Q2", "Q3", "Q4", "Q5"]

MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]

#: Names the extracted block exposes to the tests.
EXPORTED = (
    "dmiIsPeriod", "dmiMonthIndex", "dmiPeriodId", "dmiFormatPeriod",
    "dmiCalendarRange", "dmiObservedPeriods", "dmiBuildChartSeries",
    "dmiIsolatedPointRadii", "dmiParseRegistry", "dmiParseReleases",
    "dmiRegistryContract", "dmiReadsAsPlaceholder", "dmiClassifyGaps",
    "dmiThreeMonthTrend", "dmiHistoricalStats", "dmiSelectGroup",
    "dmiHistoricalContext", "dmiFreshness",
)

_NODE = shutil.which("node")

#: Sentinel for "no override": a registry argument of None means the
#: document itself is null, which is a case under test.
_DEFAULT = object()


def extract_logic_block() -> str:
    """The pure-logic block from the dashboard, verbatim."""
    html = DASHBOARD.read_text()
    if html.count(START_SENTINEL) != 1 or html.count(END_SENTINEL) != 1:
        raise AssertionError(
            "web/dashboard.html must carry exactly one "
            f"{START_SENTINEL} / {END_SENTINEL} pair"
        )
    match = re.search(
        re.escape(START_SENTINEL) + r"\n(.*?)\n\s*" + re.escape(END_SENTINEL),
        html,
        re.S,
    )
    assert match, "sentinels present but not in start/end order"
    return match.group(1)


def strip_comments(source: str) -> str:
    """Drop // and /* */ comments.

    The block's own documentation names the browser APIs it promises not
    to touch, so a scan over the raw text matches its explanation of the
    rule rather than a violation of it.
    """
    without_block = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return "\n".join(
        re.sub(r"//.*$", "", line) for line in without_block.splitlines()
    )


class _Runtime:
    """Evaluates the extracted block under Node, once per test class."""

    def __init__(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        base = Path(self._dir.name)
        self.module = base / "dashboard_logic.js"
        exports = ", ".join(EXPORTED)
        self.module.write_text(
            extract_logic_block() + f"\nmodule.exports = {{ {exports} }};\n"
        )
        self.driver = base / "driver.js"
        self.driver.write_text(
            "const fs = require('fs');\n"
            "const api = require(process.argv[2]);\n"
            "const req = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));\n"
            "try {\n"
            "  const fn = api[req.fn];\n"
            "  if (typeof fn !== 'function') throw new Error('no such export: ' + req.fn);\n"
            "  process.stdout.write(JSON.stringify(\n"
            "    { ok: true, result: fn.apply(null, req.args) }));\n"
            "} catch (err) {\n"
            "  process.stdout.write(JSON.stringify(\n"
            "    { ok: false, error: String(err && err.stack || err) }));\n"
            "}\n"
        )
        self._payload = base / "payload.json"

    def call(self, fn: str, *args):
        """Call an exported function and return its JSON-decoded result."""
        self._payload.write_text(json.dumps({"fn": fn, "args": list(args)}))
        proc = subprocess.run(
            [_NODE, str(self.driver), str(self.module), str(self._payload)],
            capture_output=True, text=True, timeout=120, cwd=self._dir.name,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"node exited {proc.returncode} for {fn}:\n{proc.stderr}"
            )
        payload = json.loads(proc.stdout)
        if not payload["ok"]:
            raise AssertionError(f"{fn} threw inside the dashboard logic:\n"
                                 f"{payload['error']}")
        return payload["result"]

    def close(self) -> None:
        self._dir.cleanup()


#: Globals the page's own rendering code needs, stubbed in the driver.
PAGE_EXPORTS = (
    "displayData", "renderHistoricalContext", "renderTimeSeriesChart",
    "renderGapNotes", "updateFreshnessBanner", "fetchAvailabilityRegistry",
    "fetchReleaseManifest", "dmiIsolatedPointRadii", "dmiClassifyGaps",
    "dmiHistoricalContext", "dmiBuildChartSeries",
    "DMI_ISOLATED_POINT_RADIUS", "DMI_PRIMARY_GROUP",
)

_PAGE_DRIVER = r"""
const fs = require('fs');
const vm = require('vm');

// A DOM small enough to read and large enough for the page: the dashboard
// uses getElementById, one querySelectorAll, textContent, innerHTML, hidden,
// style, classList and getContext, and nothing else.
function makeElement(id) {
    const el = {
        id: id,
        tagName: 'DIV',
        textContent: '',
        innerHTML: '',
        hidden: false,
        dataset: {},
        style: {},
        classes: Object.create(null)
    };
    el.classList = {
        add: function (name) { el.classes[name] = true; },
        remove: function (name) { delete el.classes[name]; },
        contains: function (name) { return Boolean(el.classes[name]); },
        toggle: function (name, force) {
            const on = force === undefined ? !el.classes[name] : Boolean(force);
            if (on) { el.classes[name] = true; } else { delete el.classes[name]; }
            return on;
        }
    };
    el.getContext = function () { return { canvas: el }; };
    return el;
}

const elements = Object.create(null);
const charts = [];
const logs = [];
const listeners = [];

const documentStub = {
    getElementById: function (id) {
        if (!(id in elements)) elements[id] = makeElement(id);
        return elements[id];
    },
    querySelectorAll: function () { return []; }
};

function Chart(ctx, config) {
    const self = this;
    self.config = config;
    self.destroyed = false;
    self.destroy = function () { self.destroyed = true; };
    self.update = function () {};
    charts.push({ canvas: ctx && ctx.canvas ? ctx.canvas.id : null, config: config });
}

function record(level) {
    return function () {
        const parts = [];
        for (let i = 0; i < arguments.length; i++) parts.push(String(arguments[i]));
        logs.push({ level: level, text: parts.join(' ') });
    };
}

function noFetch() {
    return Promise.reject(new Error(
        'the page fetched without a stub installed by the test'));
}

const sandbox = {
    document: documentStub,
    window: { addEventListener: function (name) { listeners.push(name); } },
    console: { log: record('log'), warn: record('warn'), error: record('error') },
    fetch: noFetch,
    Chart: Chart,
    __elements: elements,
    __charts: charts,
    __logs: logs,
    __listeners: listeners
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

function safe(value) {
    return JSON.parse(JSON.stringify(value, function (key, inner) {
        return typeof inner === 'function' ? '[function]' : inner;
    }));
}

function dumpElements() {
    const out = {};
    for (const id of Object.keys(elements)) {
        const el = elements[id];
        out[id] = {
            textContent: el.textContent,
            innerHTML: el.innerHTML,
            hidden: el.hidden,
            classes: Object.keys(el.classes).sort(),
            style: Object.assign({}, el.style)
        };
    }
    return out;
}

(async function () {
    const source = fs.readFileSync(process.argv[2], 'utf8');
    const req = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
    try {
        vm.runInContext(source, sandbox, { filename: 'dashboard-inline.js' });
        const result = await vm.runInContext(
            '(async function () {' + req.code + '\n})()', sandbox,
            { filename: 'test-snippet.js' });
        process.stdout.write(JSON.stringify({
            ok: true,
            result: result === undefined ? null : safe(result),
            elements: dumpElements(),
            charts: safe(charts),
            logs: logs,
            listeners: listeners
        }));
    } catch (err) {
        process.stdout.write(JSON.stringify({
            ok: false, error: String((err && err.stack) || err)
        }));
    }
})();
"""


def extract_page_script() -> str:
    """The dashboard's whole inline script, verbatim.

    One export line is appended so the test can reach names the page
    declares with `const`, which a separate script in the same vm context
    cannot see. Nothing else is added, removed or rewritten: the code under
    test is the code the browser runs.
    """
    html = DASHBOARD.read_text()
    blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    inline = [b for b in blocks if "function renderTimeSeriesChart" in b]
    if len(inline) != 1:
        raise AssertionError(
            f"expected exactly one inline dashboard script, found {len(inline)}")
    exports = ", ".join(PAGE_EXPORTS)
    return inline[0] + f"\n;globalThis.__page = {{ {exports} }};\n"


class _PageRuntime:
    """Runs the dashboard's real rendering code against a stub DOM."""

    def __init__(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        base = Path(self._dir.name)
        self.page = base / "dashboard_page.js"
        self.page.write_text(extract_page_script())
        self.driver = base / "page_driver.js"
        self.driver.write_text(_PAGE_DRIVER)
        self._payload = base / "payload.json"

    def run(self, code: str) -> dict:
        """Evaluate `code` inside the page's context; return what it did.

        The result carries the snippet's return value, every element the
        page touched, every Chart configuration it built and everything it
        logged.
        """
        self._payload.write_text(json.dumps({"code": code}))
        proc = subprocess.run(
            [_NODE, str(self.driver), str(self.page), str(self._payload)],
            capture_output=True, text=True, timeout=120, cwd=self._dir.name,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"node exited {proc.returncode}:\n{proc.stdout}\n{proc.stderr}")
        payload = json.loads(proc.stdout)
        if not payload["ok"]:
            raise AssertionError(f"the dashboard threw:\n{payload['error']}")
        return payload

    def close(self) -> None:
        self._dir.cleanup()


@unittest.skipIf(_NODE is None, "node is required to execute the dashboard "
                                "logic; install Node.js (CI pins it with "
                                "actions/setup-node)")
class _PageTest(unittest.TestCase):
    """Base class owning one page runtime per class."""

    @classmethod
    def setUpClass(cls):
        cls.page = _PageRuntime()

    @classmethod
    def tearDownClass(cls):
        cls.page.close()

    @staticmethod
    def timeseries(path: Path = GAP_TIMESERIES) -> dict:
        return json.loads(path.read_text())

    @staticmethod
    def registry() -> dict:
        return json.loads(REGISTRY.read_text())

    @staticmethod
    def releases_doc() -> dict:
        return json.loads(RELEASES.read_text())

    @staticmethod
    def release(period: str = "2026-11") -> dict:
        return json.loads(
            (ROOT / f"data/outputs/dmi_release_{period}.json").read_text())

    def display(self, release=None, timeseries=None, registry=_DEFAULT,
                registry_status="ok", releases=_DEFAULT,
                releases_status="ok") -> dict:
        """Run the page's own displayData() over real published documents."""
        payload = {
            "release": self.release() if release is None else release,
            "timeseries": self.timeseries() if timeseries is None else timeseries,
            "availability": {
                "registry": {
                    "status": registry_status,
                    "doc": self.registry() if registry is _DEFAULT else registry,
                },
                "releases": {
                    "status": releases_status,
                    "doc": self.releases_doc() if releases is _DEFAULT else releases,
                },
            },
        }
        return self.page.run(
            f"const payload = {json.dumps(payload)};\n"
            "__page.displayData(payload.release, payload.timeseries, "
            "payload.availability);\n"
            "return null;"
        )


@unittest.skipIf(_NODE is None, "node is required to execute the dashboard "
                                "logic; install Node.js (CI pins it with "
                                "actions/setup-node)")
class _LogicTest(unittest.TestCase):
    """Base class owning one Node runtime per class."""

    @classmethod
    def setUpClass(cls):
        cls.js = _Runtime()

    @classmethod
    def tearDownClass(cls):
        cls.js.close()

    @staticmethod
    def timeseries(path: Path = GAP_TIMESERIES) -> dict:
        return json.loads(path.read_text())

    @staticmethod
    def registry() -> dict:
        return json.loads(REGISTRY.read_text())

    @staticmethod
    def releases_doc() -> dict:
        return json.loads(RELEASES.read_text())

    @staticmethod
    def release_ids() -> list:
        doc = json.loads(RELEASES.read_text())
        return [r["release_id"] for r in doc["releases"]]

    def series(self, timeseries=None):
        return self.js.call("dmiBuildChartSeries",
                            timeseries or self.timeseries(), QUINTILES)


# -- The extracted block is genuinely pure -----------------------------------


class TestLogicBlockIsPure(unittest.TestCase):
    """The block must stay DOM-free, or the tests stop being about the page."""

    def test_block_has_exactly_one_sentinel_pair(self):
        html = DASHBOARD.read_text()
        self.assertEqual(html.count(START_SENTINEL), 1)
        self.assertEqual(html.count(END_SENTINEL), 1)
        self.assertLess(html.index(START_SENTINEL), html.index(END_SENTINEL))

    def test_block_touches_no_browser_state(self):
        """No DOM, no I/O, no clock: otherwise it is not what Node can run.

        Checked on the block alone; the rendering code below the end
        sentinel is free to use all of these.
        """
        code = strip_comments(extract_logic_block())
        for forbidden in ("document.", "window.", "fetch(", "new Date",
                          "Date.now", "localStorage", "XMLHttpRequest"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, code)
        # The stripper must not be what makes this pass.
        self.assertIn("function dmiBuildChartSeries(", code)

    def test_block_defines_every_exported_name(self):
        block = extract_logic_block()
        for name in EXPORTED:
            with self.subTest(name=name):
                self.assertIn(f"function {name}(", block)


# -- 1-5: the calendar axis --------------------------------------------------


class TestCalendarAxis(_LogicTest):

    def test_axis_is_a_complete_monthly_calendar(self):
        """§7.1: every month from start to end, October 2026 included."""
        series = self.series()
        self.assertEqual(
            series["labels"],
            ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"],
        )
        self.assertIn("2026-10", series["labels"])
        self.assertEqual(series["missingPeriods"], ["2026-10"])

    def test_axis_covers_the_live_series_without_dropping_a_month(self):
        """The real published series yields one slot per calendar month."""
        series = self.series(self.timeseries(LIVE_TIMESERIES))
        labels = series["labels"]
        self.assertEqual(labels[0], "2011-01")
        self.assertEqual(len(set(labels)), len(labels))
        # Consecutive by construction: each label is one month after the last.
        for earlier, later in zip(labels, labels[1:]):
            with self.subTest(pair=(earlier, later)):
                self.assertEqual(
                    self.js.call("dmiMonthIndex", later)
                    - self.js.call("dmiMonthIndex", earlier), 1)
        # October 2026 is a slot on the axis and has no observation.
        self.assertIn("2026-10", labels)
        self.assertIn("2026-10", series["missingPeriods"])

    def test_september_and_november_are_separated_by_october(self):
        """§7.2: the two observed months are not adjacent on the axis."""
        series = self.series()
        labels = series["labels"]
        sep, oct_, nov = (labels.index(p) for p in ("2026-09", "2026-10", "2026-11"))
        self.assertEqual(oct_ - sep, 1)
        self.assertEqual(nov - oct_, 1)
        self.assertEqual(nov - sep, 2, "November must sit two months after September")

    def test_every_quintile_is_null_for_october_2026(self):
        """§7.3: `null`, never 0, and never a carried-forward value."""
        series = self.series()
        index = series["labels"].index("2026-10")
        september = series["labels"].index("2026-09")
        self.assertEqual(len(series["datasets"]), len(QUINTILES))
        for dataset in series["datasets"]:
            with self.subTest(quintile=dataset["label"]):
                value = dataset["data"][index]
                self.assertIsNone(value)
                self.assertNotEqual(value, 0)
                self.assertIsNot(value, 0.0)
                # Not carried forward from the previous observed month.
                self.assertIsNotNone(dataset["data"][september])

    def test_no_missing_month_anywhere_is_filled(self):
        """A gap is null for every quintile, in the live series too."""
        series = self.series(self.timeseries(LIVE_TIMESERIES))
        for period in series["missingPeriods"]:
            index = series["labels"].index(period)
            for dataset in series["datasets"]:
                with self.subTest(period=period, quintile=dataset["label"]):
                    self.assertIsNone(dataset["data"][index])

    def test_span_gaps_is_disabled(self):
        """§7.4: Chart.js is told not to bridge a null, per dataset and chart."""
        series = self.series()
        for dataset in series["datasets"]:
            with self.subTest(quintile=dataset["label"]):
                self.assertIs(dataset["spanGaps"], False)
        # The chart configuration states it too, so a future Chart.js
        # default cannot reconnect the line.
        html = DASHBOARD.read_text()
        render = html[html.index("function renderTimeSeriesChart(timeseriesData) {"):]
        render = render[:render.index("\n        // Initialize on page load")]
        options = render[render.index("new Chart(ctx, {"):].split("scales:")[0]
        self.assertIn("spanGaps: false", options,
                      "the chart configuration must disable gap spanning")
        self.assertIn("spanGaps: false", render.split("new Chart(ctx, {")[0],
                      "each dataset must disable gap spanning")

    def test_observed_values_are_unchanged(self):
        """§7.5: the transformation preserves every published value exactly."""
        for source in (GAP_TIMESERIES, LIVE_TIMESERIES):
            timeseries = self.timeseries(source)
            series = self.series(timeseries)
            expected = {(o["period"], o["group_id"]): o["dmi"]
                        for o in timeseries["observations"]}
            labels = series["labels"]
            seen = 0
            for dataset in series["datasets"]:
                for label, value in zip(labels, dataset["data"]):
                    key = (label, dataset["label"])
                    if key in expected:
                        seen += 1
                        with self.subTest(source=source.name, key=key):
                            self.assertEqual(value, expected[key])
                    else:
                        with self.subTest(source=source.name, key=key):
                            self.assertIsNone(value)
            with self.subTest(source=source.name):
                self.assertEqual(seen, len(expected),
                                 "every observation must appear on the axis")

    def test_quintile_labels_are_preserved_in_order(self):
        series = self.series()
        self.assertEqual([d["label"] for d in series["datasets"]], QUINTILES)


# -- 6-9: the three-month trend ----------------------------------------------


UNAVAILABLE = "Not available — insufficient consecutive monthly data"


def q1_series(pairs):
    """Q1 observations from (period, dmi) pairs."""
    return [{"period": p, "group_id": "Q1", "dmi": v} for p, v in pairs]


class TestThreeMonthTrend(_LogicTest):

    def q1(self, path: Path = GAP_TIMESERIES):
        return [o for o in self.timeseries(path)["observations"]
                if o["group_id"] == "Q1"]

    def test_nonconsecutive_window_yields_no_trend(self):
        """§7.6: July, August, September and November produce no trend.

        These are the last four *observed* Q1 readings at November 2026.
        The old code averaged them in pairs and reported a direction; the
        window is not four consecutive months, so there is no trend to
        report.
        """
        trend = self.js.call("dmiThreeMonthTrend", self.q1(), "2026-11")
        self.assertFalse(trend["available"])
        self.assertEqual(trend["label"], UNAVAILABLE)
        self.assertEqual(trend["missingPeriods"], ["2026-10"])
        self.assertEqual(trend["requiredPeriods"],
                         ["2026-08", "2026-09", "2026-10", "2026-11"])
        self.assertNotIn("delta", trend)

    def test_unavailable_trend_is_not_described_as_stable_or_zero(self):
        """§4: the wording must distinguish absence from no change."""
        trend = self.js.call("dmiThreeMonthTrend", self.q1(), "2026-11")
        reason = trend["reason"]
        self.assertIn("October 2026", reason)
        self.assertIn("four consecutive months", reason)
        self.assertIn("not a reading of zero change", reason)
        self.assertIn("not a stable trend", reason)
        for word in ("Stable", "Increasing", "Decreasing"):
            with self.subTest(word=word):
                self.assertNotIn(word, trend["label"])

    def test_four_consecutive_months_reproduce_the_existing_trend(self):
        """§7.7: an unbroken window keeps the original arithmetic."""
        q1 = self.q1()
        trend = self.js.call("dmiThreeMonthTrend", q1, "2026-09")
        self.assertTrue(trend["available"])
        self.assertEqual(trend["requiredPeriods"],
                         ["2026-06", "2026-07", "2026-08", "2026-09"])
        by_period = {o["period"]: o["dmi"] for o in q1}
        values = [by_period[p] for p in trend["requiredPeriods"]]
        expected = ((values[2] + values[3]) / 2) - ((values[0] + values[1]) / 2)
        self.assertAlmostEqual(trend["delta"], expected, places=12)

    def test_classification_thresholds_are_unchanged(self):
        """The +/-0.1 thresholds and their labels behave as before."""
        cases = {
            -0.4: ("decreasing", "↓ Decreasing"),
            -0.11: ("decreasing", "↓ Decreasing"),
            -0.1: ("stable", "→ Stable"),
            0.0: ("stable", "→ Stable"),
            0.1: ("stable", "→ Stable"),
            0.11: ("increasing", "↑ Increasing"),
            0.6: ("increasing", "↑ Increasing"),
        }
        for delta, (direction, label) in cases.items():
            # Four consecutive months whose pair-averages differ by `delta`.
            observations = q1_series([
                ("2026-06", 7.0), ("2026-07", 7.0),
                ("2026-08", 7.0 + delta), ("2026-09", 7.0 + delta),
            ])
            trend = self.js.call("dmiThreeMonthTrend", observations, "2026-09")
            with self.subTest(delta=delta):
                self.assertTrue(trend["available"])
                self.assertAlmostEqual(trend["delta"], delta, places=9)
                self.assertEqual(trend["direction"], direction)
                self.assertEqual(trend["label"], label)

    def test_three_observations_do_not_crash(self):
        """§7.8: the old `>= 3` check read a fourth element that was absent."""
        observations = q1_series([
            ("2026-07", 7.1), ("2026-08", 7.2), ("2026-09", 7.3),
        ])
        trend = self.js.call("dmiThreeMonthTrend", observations, "2026-09")
        self.assertFalse(trend["available"])
        self.assertEqual(trend["label"], UNAVAILABLE)
        self.assertEqual(trend["missingPeriods"], ["2026-06"])

    def test_short_and_empty_inputs_are_refused_not_computed(self):
        for pairs in ([], [("2026-09", 7.1)],
                      [("2026-08", 7.0), ("2026-09", 7.1)]):
            trend = self.js.call("dmiThreeMonthTrend", q1_series(pairs), "2026-09")
            with self.subTest(count=len(pairs)):
                self.assertFalse(trend["available"])
                self.assertEqual(trend["label"], UNAVAILABLE)

    def test_an_older_observation_is_never_reused_to_fill_the_window(self):
        """§4: a gap is not closed by reaching further back for a value."""
        observations = q1_series([
            ("2026-04", 6.0), ("2026-05", 6.1), ("2026-06", 6.2),
            ("2026-07", 6.3), ("2026-09", 6.4),
        ])
        trend = self.js.call("dmiThreeMonthTrend", observations, "2026-09")
        self.assertFalse(trend["available"])
        self.assertEqual(trend["missingPeriods"], ["2026-08"])

    def test_trend_requires_the_window_to_end_at_the_reference_period(self):
        """A complete older window does not stand in for the current one."""
        observations = q1_series([
            ("2026-06", 7.0), ("2026-07", 7.1),
            ("2026-08", 7.2), ("2026-09", 7.3),
        ])
        self.assertTrue(
            self.js.call("dmiThreeMonthTrend", observations, "2026-09")["available"])
        later = self.js.call("dmiThreeMonthTrend", observations, "2026-11")
        self.assertFalse(later["available"])
        self.assertEqual(later["missingPeriods"], ["2026-10", "2026-11"])

    def test_missing_reference_period_is_refused(self):
        for reference in (None, "", "not-a-period", "2026-13"):
            trend = self.js.call("dmiThreeMonthTrend", self.q1(), reference)
            with self.subTest(reference=reference):
                self.assertFalse(trend["available"])
                self.assertEqual(trend["label"], UNAVAILABLE)


class TestHistoricalStats(_LogicTest):

    def test_historical_stats_use_observed_data_only(self):
        """§7.9: average and percentile come from observations, nothing else."""
        q1 = [o for o in self.timeseries(LIVE_TIMESERIES)["observations"]
              if o["group_id"] == "Q1"]
        current = 7.5
        stats = self.js.call("dmiHistoricalStats", q1, current)
        values = [o["dmi"] for o in q1]
        self.assertTrue(stats["available"])
        self.assertEqual(stats["count"], len(values),
                         "no month is added to or removed from the sample")
        self.assertAlmostEqual(stats["average"], sum(values) / len(values),
                               places=12)
        self.assertAlmostEqual(stats["vsAverage"], current - stats["average"],
                               places=12)
        at_or_below = sum(1 for v in values if v <= current)
        self.assertEqual(stats["percentile"],
                         round((at_or_below / len(values)) * 100))

    def test_a_gap_changes_only_the_observation_count(self):
        """Removing a month does not insert a substitute value."""
        full = q1_series([("2026-06", 7.0), ("2026-07", 7.2),
                          ("2026-08", 7.4), ("2026-09", 7.6)])
        with_gap = [o for o in full if o["period"] != "2026-08"]
        stats_full = self.js.call("dmiHistoricalStats", full, 7.5)
        stats_gap = self.js.call("dmiHistoricalStats", with_gap, 7.5)
        self.assertEqual(stats_full["count"], 4)
        self.assertEqual(stats_gap["count"], 3)
        self.assertAlmostEqual(stats_gap["average"], (7.0 + 7.2 + 7.6) / 3,
                               places=12)

    def test_no_observations_reports_unavailable(self):
        stats = self.js.call("dmiHistoricalStats", [], 7.5)
        self.assertFalse(stats["available"])
        self.assertEqual(stats["count"], 0)


# -- 10-13, 16: missing-month classification and freshness -------------------


#: A registry entry that satisfies the full reviewed contract, used as the
#: starting point for the negative cases: every rejection below is one
#: field away from an entry both implementations accept.
VALID_ENTRY = {
    "release_id": "2026-10",
    "reason": "the required official CPI comparison data are unavailable",
    "detail": (
        "BLS did not publish October 2025 CPI because of the 2025 lapse in "
        "federal government appropriations, and October 2025 is the 12-month "
        "base month for October 2026 inflation."
    ),
    "sources": [{
        "title": "BLS, Consumer Price Index Archived News Releases",
        "url": "https://www.bls.gov/bls/news-release/cpi.htm",
    }],
    "approved_in": "dmianalysis/dmi#40",
}


def without(mapping: dict, *fields: str) -> dict:
    """A copy of `mapping` with `fields` removed."""
    return {k: v for k, v in mapping.items() if k not in fields}


#: Months used only to build registry fixtures. They are deliberately
#: months the published series is NOT missing, and months no reviewer has
#: considered: a fixture must never read as a classification of a real
#: gap, and classifying October 2025 is a reviewer's decision, not a
#: test's. See docs/known-issues/TIMESERIES_CALENDAR_GAPS.md section 3.
HYPOTHETICAL_MONTHS = ("2023-04", "2023-09", "2024-02")


def registry_fixture(*release_ids: str) -> dict:
    """A registry document with one valid reviewed entry per month.

    Each entry is ``VALID_ENTRY`` — which satisfies the whole contract in
    ``scripts/unavailable_periods.py`` — with its month substituted, so a
    configuration of zero, one or several entries can be built without
    reading the live registry. Tests that need a *particular* number of
    reviewed entries use this; tests about the live registry assert only
    what stays true as reviewers add entries to it.
    """
    return {
        "description": (
            "Test fixture. Hypothetical reviewed exceptions; classifies "
            "no real month."
        ),
        "periods": [dict(VALID_ENTRY, release_id=rid) for rid in release_ids],
    }


def gap_fixture(absent, *, published=(), approved=(), months=None):
    """A self-contained calendar scenario.

    ``(timeseries, releases, registry)`` for a short consecutive span in
    which ``absent`` months carry no observation, ``published`` months
    appear in the release manifest and ``approved`` months carry a valid
    reviewed registry entry. Every classification the dashboard can reach
    is expressible here without depending on which months the published
    series happens to be missing today.
    """
    months = list(months or FIXTURE_MONTHS)
    absent = set(absent)
    timeseries = {
        "start_period": months[0],
        "end_period": months[-1],
        "observations": [
            {"period": period, "group_id": group, "dmi": 7.0 + index}
            for index, period in enumerate(months)
            if period not in absent
            for group in QUINTILES
        ],
    }
    releases = {
        "schema_version": "3.1.0",
        "releases": [{"release_id": period}
                     for period in months if period not in absent
                     or period in published],
    }
    registry = {
        "description": (
            "Test fixture. Hypothetical reviewed exceptions; classifies "
            "no real month."
        ),
        "periods": [dict(VALID_ENTRY, release_id=period)
                    for period in approved],
    }
    return timeseries, releases, registry


#: A series carrying a published month whose observations are absent.
#:
#: January 2026 was that case in the live data until it was restored
#: (dmianalysis/dmi, "Restore January 2026"). The classification is a real
#: code path and must stay covered, so it is covered by a fixture rather
#: than by whatever the production series happens to be missing today.
#: Pinning a live month would make this suite fail the moment the data
#: were corrected — which is exactly what happened.
PUBLISHED_BUT_ABSENT = "2026-07"
DATASET_GAP_MONTHS = ["2026-05", "2026-06", "2026-07", "2026-08"]

def gap_timeseries_through_december() -> dict:
    """The frozen gap fixture, extended by a hypothetical December 2026.

    December 2026 is not published and these values are invented: the
    point is only that November stops being isolated the moment a month
    follows it. Everything up to November is the frozen fixture, so the
    before and after differ by exactly one month.
    """
    doc = json.loads(GAP_TIMESERIES.read_text())
    november = [o for o in doc["observations"] if o["period"] == "2026-11"]
    assert len(november) == len(QUINTILES), november
    for observation in november:
        following = dict(observation)
        following["period"] = "2026-12"
        following["dmi"] = observation["dmi"] + 0.1
        doc["observations"].append(following)
    doc["observations_count"] = len(doc["observations"])
    doc["end_period"] = "2026-12"
    return doc


#: A six-month span for gap_fixture(). Long enough to hold three
#: differently classified absences at once and still leave observed
#: months either side of each.
FIXTURE_MONTHS = ["2024-01", "2024-02", "2024-03", "2024-04", "2024-05",
                  "2024-06", "2024-07", "2024-08"]


def dataset_gap_fixture():
    """``(timeseries, releases)``: four published months, one absent."""
    timeseries = {
        "start_period": DATASET_GAP_MONTHS[0],
        "end_period": DATASET_GAP_MONTHS[-1],
        "observations": [
            {"period": period, "group_id": group, "dmi": 7.0 + index}
            for index, period in enumerate(DATASET_GAP_MONTHS)
            if period != PUBLISHED_BUT_ABSENT
            for group in QUINTILES
        ],
    }
    releases = {
        "schema_version": "3.1.0",
        "releases": [{"release_id": period} for period in DATASET_GAP_MONTHS],
    }
    return timeseries, releases


class TestGapClassification(_LogicTest):

    def classify(self, timeseries=None, registry=_DEFAULT, registry_status="ok",
                 releases=_DEFAULT, releases_status="ok"):
        return self.js.call("dmiClassifyGaps", {
            "timeseries": timeseries or self.timeseries(LIVE_TIMESERIES),
            "registry": self.registry() if registry is _DEFAULT else registry,
            "registryStatus": registry_status,
            "releases": self.releases_doc() if releases is _DEFAULT else releases,
            "releasesStatus": releases_status,
            "quintiles": QUINTILES,
        })

    def by_period(self, **kwargs):
        return {e["period"]: e for e in self.classify(**kwargs)["entries"]}

    def test_the_live_gaps_are_classified_from_the_authorities(self):
        """§3: each absence gets the status its sources support.

        Derived from the registry, the manifest and the series rather
        than pinned to the months absent today: the published data
        change, and an expectation written as a list of months turns a
        correction to the data into a test failure.
        """
        entries = self.by_period()
        approved = {p["release_id"] for p in self.registry()["periods"]}
        published = set(self.release_ids())
        expected = {}
        for period in entries:
            if period in approved:
                expected[period] = "approved_unavailable"
            elif period in published:
                expected[period] = "published_not_in_series"
            else:
                expected[period] = "unclassified"
        self.assertEqual({p: e["status"] for p, e in entries.items()}, expected)
        # Whatever the data hold, no month may be published and approved
        # at once, and every absence must land in exactly one bucket.
        self.assertEqual(approved & published, set())
        self.assertTrue(entries, "the live series has no calendar gap to classify")

    def test_no_published_release_is_missing_from_the_live_series(self):
        """The January defect, asserted against the published data."""
        series = self.series(self.timeseries(LIVE_TIMESERIES))
        absent = sorted(set(self.release_ids()) & set(series["missingPeriods"]))
        self.assertEqual(absent, [],
                         "a published release is absent from the series")

    def test_every_approved_gap_carries_its_own_reviewed_text(self):
        """§3: an approved gap shows the registry's text, entry by entry.

        Over whatever the registry holds, so adding a reviewed entry
        extends the coverage instead of breaking it.
        """
        entries = self.by_period()
        reviewed = {p["release_id"]: p for p in self.registry()["periods"]}
        self.assertTrue(reviewed, "the live registry holds no reviewed entry")
        for release_id, registry_entry in reviewed.items():
            if release_id not in entries:
                continue  # that month is in the series; nothing to classify
            with self.subTest(period=release_id):
                entry = entries[release_id]
                self.assertEqual(entry["status"], "approved_unavailable")
                self.assertEqual(entry["detail"], registry_entry["reason"])
                self.assertEqual(entry["approvedIn"],
                                 registry_entry["approved_in"])
                urls = {s["url"] for s in entry["sources"]}
                self.assertEqual(urls,
                                 {s["url"] for s in registry_entry["sources"]})
                self.assertTrue(all(u.startswith("https://") for u in urls),
                                urls)

    def test_the_reviewed_october_2026_entry_is_shown_as_approved(self):
        """The one classification this PR must leave exactly as it is."""
        registry_entry = next(
            (p for p in self.registry()["periods"]
             if p["release_id"] == "2026-10"), None)
        self.assertIsNotNone(registry_entry,
                             "2026-10 must stay a reviewed exception")
        self.assertEqual(registry_entry["approved_in"], "dmianalysis/dmi#40")
        entry = self.by_period()["2026-10"]
        self.assertEqual(entry["status"], "approved_unavailable")
        self.assertEqual(entry["label"], "October 2026")

    def dataset_gap(self, **kwargs):
        """The published-but-absent entry from the fixture."""
        timeseries, releases = dataset_gap_fixture()
        kwargs.setdefault("timeseries", timeseries)
        kwargs.setdefault("releases", releases)
        return self.by_period(**kwargs)[PUBLISHED_BUT_ABSENT]

    def test_a_published_month_absent_from_the_series_is_a_dataset_gap(self):
        """§7.11: a published release missing from the series is labelled so.

        The condition January 2026 was in before it was restored.
        """
        entry = self.dataset_gap()
        self.assertEqual(entry["status"], "published_not_in_series")
        self.assertNotEqual(entry["status"], "approved_unavailable")
        self.assertIn("historical dataset", entry["detail"])
        self.assertIn("not estimated", entry["detail"])
        self.assertEqual(entry["sources"], [])
        self.assertTrue(entry["publicationVerified"])

    def test_a_dataset_gap_is_the_only_gap_in_that_fixture(self):
        timeseries, releases = dataset_gap_fixture()
        classified = self.classify(timeseries=timeseries, releases=releases)
        self.assertEqual(classified["missingPeriods"], [PUBLISHED_BUT_ABSENT])

    def test_unclassified_gap_gets_no_invented_reason(self):
        """§7.12: an absence neither authority covers asserts nothing.

        On a fixture, not on whichever live month happens to be
        unclassified today: a reviewer may classify October 2025 at any
        time, and that decision must not turn this assertion into a
        failure.
        """
        timeseries, releases, registry = gap_fixture(
            absent=["2024-04"], approved=["2024-06"])
        entry = self.by_period(timeseries=timeseries, releases=releases,
                               registry=registry)["2024-04"]
        self.assertEqual(entry["status"], "unclassified")
        self.assertIn("not yet classified", entry["headline"])
        self.assertIn("No reason is asserted", entry["detail"])
        self.assertEqual(entry["sources"], [])
        # It must not borrow the reviewed month's explanation.
        self.assertNotIn("appropriations", entry["detail"])
        self.assertNotIn("CPI comparison data", entry["detail"])
        self.assertNotIn("approvedIn", entry)

    def test_every_live_unclassified_gap_asserts_nothing(self):
        """The same rule against the published data, without naming a month."""
        approved = {p["release_id"] for p in self.registry()["periods"]}
        published = set(self.release_ids())
        for period, entry in self.by_period().items():
            if period in approved or period in published:
                continue
            with self.subTest(period=period):
                self.assertEqual(entry["status"], "unclassified")
                self.assertIn("No reason is asserted", entry["detail"])
                self.assertEqual(entry["sources"], [])
                self.assertNotIn("appropriations", entry["detail"])

    def test_a_registry_with_no_entries_approves_nothing(self):
        """Zero valid entries: every absence falls through to the manifest."""
        timeseries, releases, _ = gap_fixture(
            absent=["2024-03", "2024-06"], published=["2024-06"])
        entries = self.by_period(timeseries=timeseries, releases=releases,
                                 registry=registry_fixture())
        self.assertEqual(entries["2024-03"]["status"], "unclassified")
        self.assertEqual(entries["2024-06"]["status"],
                         "published_not_in_series")
        for entry in entries.values():
            self.assertNotEqual(entry["status"], "approved_unavailable")

    def test_several_reviewed_entries_are_each_applied_to_their_own_month(self):
        """Multiple valid entries: each covers its month and no other."""
        timeseries, releases, registry = gap_fixture(
            absent=["2024-03", "2024-05", "2024-07"],
            approved=["2024-03", "2024-07"], published=["2024-05"])
        self.assertEqual(len(registry["periods"]), 2)
        entries = self.by_period(timeseries=timeseries, releases=releases,
                                 registry=registry)
        self.assertEqual(
            {p: e["status"] for p, e in entries.items()},
            {"2024-03": "approved_unavailable",
             "2024-05": "published_not_in_series",
             "2024-07": "approved_unavailable"})
        for period in ("2024-03", "2024-07"):
            self.assertEqual(entries[period]["approvedIn"],
                             VALID_ENTRY["approved_in"])
        self.assertEqual(entries["2024-05"]["sources"], [])

    def test_an_approved_reason_is_never_applied_to_another_month(self):
        """A registry entry covers its own month and no other."""
        entries = self.by_period()
        approved = {p["release_id"] for p in self.registry()["periods"]}
        for period, entry in entries.items():
            if period not in approved:
                with self.subTest(period=period):
                    self.assertNotEqual(entry["status"], "approved_unavailable")
                    self.assertEqual(entry["sources"], [])

    def test_unreadable_registry_is_conservative(self):
        """§7.13: a damaged or absent registry grants no approvals.

        The release manifest stays readable throughout, so the dataset-gap
        classification — which depends on the manifest alone — must survive
        every one of these.
        """
        cases = {
            "unreachable": ("unavailable", None),
            "null": ("ok", None),
            "wrong type": ("ok", []),
            "no periods key": ("ok", {"description": "x"}),
            "periods not a list": ("ok", {"periods": {}}),
            "entry not an object": ("ok", {"periods": ["2026-10"]}),
            "bad period id": ("ok", {"periods": [dict(VALID_ENTRY,
                                                      release_id="2026-13")]}),
            "empty reason": ("ok", {"periods": [dict(VALID_ENTRY, reason="   ")]}),
            "missing reason": ("ok", {"periods": [without(VALID_ENTRY, "reason")]}),
            "duplicate entry": ("ok", {"periods": [dict(VALID_ENTRY),
                                                   dict(VALID_ENTRY)]}),
        }
        timeseries, releases = dataset_gap_fixture()
        for name, (status, doc) in cases.items():
            entries = self.by_period(registry=doc, registry_status=status)
            with self.subTest(case=name):
                entry = entries["2026-10"]
                self.assertEqual(entry["status"], "status_unknown")
                self.assertFalse(entry["approvalVerified"])
                self.assertEqual(entry["unverified"], ["registry"])
                self.assertEqual(entry["sources"], [])
                self.assertNotIn("approvedIn", entry)
                # Nothing from the reviewed entry leaks into the text.
                self.assertNotIn("appropriations", entry["detail"])
                # The manifest is still readable, so "no release was
                # published for this month" remains an established fact.
                self.assertTrue(entry["publicationVerified"])
                self.assertIn("No DMI release was published", entry["detail"])
                self.assertIn("could not be verified", entry["detail"])
                # And the manifest alone still identifies a dataset gap:
                # a classification the registry has no part in.
                gap = self.by_period(registry=doc, registry_status=status,
                                     timeseries=timeseries, releases=releases)
                self.assertEqual(gap[PUBLISHED_BUT_ABSENT]["status"],
                                 "published_not_in_series")

    def test_the_live_registry_is_accepted_whatever_it_holds(self):
        """Derived: reviewers add entries, and that must not fail here."""
        document = self.registry()
        parsed = self.js.call("dmiParseRegistry", document)
        self.assertEqual(parsed["status"], "ok")
        self.assertEqual(sorted(parsed["byPeriod"]),
                         sorted(p["release_id"] for p in document["periods"]))

    def test_a_registry_of_any_size_is_accepted(self):
        """§2: zero, one and several valid reviewed entries."""
        for months in ((), HYPOTHETICAL_MONTHS[:1], HYPOTHETICAL_MONTHS):
            with self.subTest(entries=len(months)):
                parsed = self.js.call("dmiParseRegistry",
                                      registry_fixture(*months))
                self.assertEqual(parsed["status"], "ok")
                self.assertEqual(sorted(parsed["byPeriod"]), sorted(months))

    def test_a_series_with_no_gaps_produces_no_notes(self):
        timeseries = {
            "start_period": "2026-06", "end_period": "2026-08",
            "observations": [
                {"period": p, "group_id": q, "dmi": 7.0}
                for p in ("2026-06", "2026-07", "2026-08") for q in QUINTILES
            ],
        }
        classified = self.classify(timeseries=timeseries)
        self.assertEqual(classified["entries"], [])
        self.assertEqual(classified["missingPeriods"], [])


class TestFreshness(_LogicTest):

    def freshness(self, latest="2026-11", today="2026-12",
                  registry=_DEFAULT, registry_status="ok"):
        return self.js.call("dmiFreshness", {
            "latestPeriod": latest,
            "todayPeriod": today,
            "registry": self.registry() if registry is _DEFAULT else registry,
            "registryStatus": registry_status,
        })

    def test_november_2026_is_the_latest_published_period(self):
        """§5: a successful November release reads as November, and current."""
        result = self.freshness()
        self.assertEqual(result["latestPeriod"], "2026-11")
        self.assertEqual(result["latestPeriodLabel"], "November 2026")
        self.assertEqual(result["status"], "current")
        self.assertFalse(result["stale"])
        self.assertEqual(result["pendingPeriods"], [])

    def test_october_2026_stays_visible_as_unavailable(self):
        """§5: the documented gap is still named while November is current."""
        result = self.freshness()
        named = {item["period"]: item for item in result["documentedUnavailable"]}
        self.assertIn("2026-10", named)
        self.assertEqual(named["2026-10"]["label"], "October 2026")
        self.assertIn("CPI comparison data", named["2026-10"]["reason"])
        self.assertTrue(named["2026-10"]["sources"])

    def test_documented_unavailability_is_not_a_delay(self):
        """§7.10: a reviewed gap must not read as an operational delay.

        With September published and the calendar at November, October is
        pending — and it is a reviewed exception, so the banner stays
        current and says so.
        """
        result = self.freshness(latest="2026-09", today="2026-11")
        self.assertEqual(result["status"], "documented_gap")
        self.assertFalse(result["stale"])
        self.assertEqual(result["pendingPeriods"], ["2026-10"])
        self.assertEqual(result["documentedPending"], ["2026-10"])
        self.assertEqual(result["undocumentedPending"], [])
        self.assertIn("reviewed exception", result["detail"])
        self.assertNotIn("delayed release", result["detail"].split("rather than")[0])

    def test_an_undocumented_gap_is_not_presented_as_approved(self):
        """§5: no approved claim without a reviewed entry.

        The registry is supplied here, like the latest period and the
        calendar date: whether any particular month is a reviewed
        exception is a reviewer's decision, and this is a statement
        about months that are not. A registry that approves nothing and
        one that approves unrelated months must both leave these two
        undocumented.
        """
        for registry in ({"periods": []},
                         registry_fixture(*HYPOTHETICAL_MONTHS)):
            with self.subTest(reviewed=len(registry["periods"])):
                result = self.freshness(latest="2026-11", today="2027-02",
                                        registry=registry)
                self.assertEqual(result["status"], "awaiting_publication")
                self.assertTrue(result["stale"])
                self.assertEqual(result["pendingPeriods"],
                                 ["2026-12", "2027-01"])
                self.assertEqual(result["undocumentedPending"],
                                 ["2026-12", "2027-01"])
                self.assertIn("not an approved exception", result["detail"])
                # No claim that official source data exist for those months.
                self.assertIn("no claim is made", result["detail"])

    def test_no_pending_month_is_called_approved_without_a_live_entry(self):
        """The same rule against the live registry, whatever it holds.

        Derived, so a reviewed entry for a month that is pending here
        moves it from one list to the other instead of failing.
        """
        reviewed = {p["release_id"] for p in self.registry()["periods"]}
        result = self.freshness(latest="2026-11", today="2027-02")
        self.assertTrue(result["pendingPeriods"])
        self.assertEqual(
            result["undocumentedPending"],
            [p for p in result["pendingPeriods"] if p not in reviewed])
        self.assertEqual(
            result["documentedPending"],
            [p for p in result["pendingPeriods"] if p in reviewed])

    def test_a_partly_documented_gap_names_the_undocumented_months(self):
        # A complete entry: a half-written one is no longer read as
        # approval anywhere, including here.
        registry = {"periods": [dict(VALID_ENTRY, release_id="2026-12")]}
        result = self.freshness(latest="2026-11", today="2027-02",
                                registry=registry)
        self.assertEqual(result["status"], "awaiting_publication")
        self.assertEqual(result["documentedPending"], ["2026-12"])
        self.assertEqual(result["undocumentedPending"], ["2027-01"])
        self.assertIn("January 2027", result["detail"])

    def test_metadata_failure_is_never_read_as_current_or_approved(self):
        """§7.16 / §5: an unreadable registry yields an explicit unknown."""
        for status, doc in (("unavailable", None), ("ok", {"periods": "nope"})):
            result = self.freshness(registry=doc, registry_status=status)
            with self.subTest(status=status, doc=doc):
                self.assertEqual(result["status"], "metadata_unavailable")
                self.assertNotEqual(result["status"], "current")
                self.assertTrue(result["stale"])
                self.assertIn("could not be read", result["detail"])
                self.assertIn("cannot be confirmed", result["detail"])
                # The latest published period is still reported.
                self.assertEqual(result["latestPeriodLabel"], "November 2026")

    def test_an_unreadable_latest_period_is_not_treated_as_current(self):
        for latest in (None, "", "2026-13", "nonsense"):
            result = self.freshness(latest=latest)
            with self.subTest(latest=latest):
                self.assertEqual(result["status"], "metadata_unavailable")
                self.assertTrue(result["stale"])

    def test_an_unreadable_calendar_month_is_not_treated_as_current(self):
        for today in (None, "", "2026-00", "December"):
            result = self.freshness(today=today)
            with self.subTest(today=today):
                self.assertEqual(result["status"], "metadata_unavailable")
                self.assertTrue(result["stale"])

    def test_the_current_calendar_month_is_not_counted_as_pending(self):
        """A reference month whose data are not due yet is not a gap.

        December 2026 data are not expected while December 2026 is still
        running, so November remains current rather than overdue.
        """
        for day_of_month in ("2026-12",):
            result = self.freshness(latest="2026-11", today=day_of_month)
            with self.subTest(today=day_of_month):
                self.assertEqual(result["status"], "current")
                self.assertEqual(result["pendingPeriods"], [])

    def test_month_adjacency_does_not_depend_on_a_date_object(self):
        """§5: adjacency is string arithmetic across a year boundary."""
        result = self.freshness(latest="2026-12", today="2027-01")
        self.assertEqual(result["status"], "current")
        self.assertEqual(result["pendingPeriods"], [])
        rolled = self.freshness(latest="2026-11", today="2027-01")
        self.assertEqual(rolled["pendingPeriods"], ["2026-12"])


# -- 16: the page degrades rather than failing -------------------------------


class TestDegradedMetadata(_LogicTest):
    """§7.16: the chart does not depend on availability metadata."""

    def test_the_chart_renders_without_any_registry(self):
        series = self.series()
        self.assertEqual(len(series["labels"]), 6)
        classified = self.js.call("dmiClassifyGaps", {
            "timeseries": self.timeseries(),
            "registry": None,
            "registryStatus": "unavailable",
            "releases": None,
            "releasesStatus": "unavailable",
            "quintiles": QUINTILES,
        })
        # The gap is still shown, with its status reported as unknown.
        self.assertEqual([e["period"] for e in classified["entries"]], ["2026-10"])
        self.assertEqual(classified["entries"][0]["status"], "status_unknown")

    def test_the_page_reports_an_unreadable_status_in_the_banner(self):
        """The rendering code's failure path states the limitation."""
        html = DASHBOARD.read_text()
        handler = html[html.index("async function updateFreshnessBanner()"):
                       html.index("// Switch quintile tab")]
        self.assertIn("catch (error)", handler)
        self.assertIn("Status unavailable", handler)
        self.assertIn("neither currency nor an approved exception", handler)

    def test_a_metadata_fetch_failure_is_non_fatal(self):
        """Each availability fetch has a failure path that reports a status.

        Asserted on behaviour in TestManifestFetchFailures, which runs the
        page's own fetch wrappers against every failure mode. This keeps
        the structural requirement visible beside the other degradation
        tests: both wrappers must guard the response and catch a throw.
        """
        html = DASHBOARD.read_text()
        for name, end in (("fetchAvailabilityRegistry",
                           "async function fetchReleaseManifest()"),
                          ("fetchReleaseManifest",
                           "function renderSourceLinks(")):
            fetcher = html[html.index(f"async function {name}()"):
                           html.index(end)]
            with self.subTest(fetcher=name):
                self.assertIn("if (!response.ok)", fetcher)
                self.assertIn("catch (error)", fetcher)
                self.assertEqual(fetcher.count("status: 'unavailable'"), 2)


# -- Isolated observations stay visible --------------------------------------


class TestIsolatedPointRadii(_LogicTest):
    """`pointRadius: 0` plus `spanGaps: false` erases a lone observation.

    A point with no neighbour has no segment to either side, so with
    markers off it is drawn as nothing at all. November 2026 — after a
    null October and at the end of the axis — was invisible.
    """

    def radii(self, data, radius=3.5):
        return self.js.call("dmiIsolatedPointRadii", data, radius)

    def test_an_isolated_observation_is_marked(self):
        self.assertEqual(
            self.radii([1.0, 2.0, None, 4.0, None, 6.0, 7.0]),
            [0, 0, 0, 3.5, 0, 0, 0],
        )

    def test_a_continuous_series_gets_no_markers(self):
        """§1: the uncluttered look of a continuous line is preserved."""
        self.assertEqual(self.radii([1.0, 2.0, 3.0, 4.0, 5.0]), [0, 0, 0, 0, 0])

    def test_an_isolated_last_point_is_marked(self):
        """The November 2026 case: isolated and at the end of the axis."""
        self.assertEqual(self.radii([1.0, 2.0, None, 4.0]), [0, 0, 0, 3.5])

    def test_an_isolated_first_point_is_marked(self):
        """Off the start of the axis counts as an absent neighbour."""
        self.assertEqual(self.radii([1.0, None, 3.0, 4.0]), [3.5, 0, 0, 0])

    def test_a_single_observation_is_marked(self):
        self.assertEqual(self.radii([5.0]), [3.5])

    def test_a_connected_endpoint_is_not_marked(self):
        self.assertEqual(self.radii([1.0, 2.0]), [0, 0])

    def test_a_missing_month_never_gets_a_radius(self):
        radii = self.radii([None, None, 3.0, None, None])
        self.assertEqual(radii, [0, 0, 3.5, 0, 0])

    def test_empty_and_all_null_series_are_handled(self):
        self.assertEqual(self.radii([]), [])
        self.assertEqual(self.radii([None, None]), [0, 0])

    def test_non_numeric_values_are_treated_as_absent(self):
        """A string or NaN is not an observation and draws no marker."""
        self.assertEqual(self.radii([1.0, "2.0", 3.0]), [3.5, 0, 3.5])

    def test_the_radius_is_the_caller_s(self):
        self.assertEqual(self.radii([1.0], 6), [6])

    def test_the_live_series_marks_exactly_the_isolated_months(self):
        """Every quintile of the published series, checked against the axis.

        The expectation is the *rule* — a value with no neighbour either
        side — spelled out here independently of the implementation, and
        applied to whatever the published series holds. Which month is
        isolated changes with every release; that it is marked, and that
        nothing else is, does not. The month cases themselves are
        asserted on the frozen fixture below.
        """
        series = self.series(self.timeseries(LIVE_TIMESERIES))
        for dataset in series["datasets"]:
            data = dataset["data"]
            expected = []
            for i, value in enumerate(data):
                previous = data[i - 1] if i > 0 else None
                following = data[i + 1] if i + 1 < len(data) else None
                lone = value is not None and previous is None and following is None
                expected.append(3.5 if lone else 0)
            with self.subTest(quintile=dataset["label"]):
                self.assertEqual(self.radii(data), expected)

    def test_the_frozen_fixture_marks_november_2026_and_nothing_else(self):
        """The real case this was written for, on frozen data.

        tests/fixtures/dmi_timeseries_2026_gap.json: June-September and
        November 2026, exactly as published. October is absent, so
        November has no neighbour on either side.
        """
        series = self.series()
        labels = series["labels"]
        self.assertEqual(labels[-1], "2026-11")
        for dataset in series["datasets"]:
            radii = self.radii(dataset["data"])
            with self.subTest(quintile=dataset["label"]):
                self.assertEqual(radii[labels.index("2026-11")], 3.5)
                self.assertEqual(radii[labels.index("2026-10")], 0)
                self.assertEqual(radii[labels.index("2026-09")], 0)
                self.assertEqual([r for r in radii if r], [3.5])

    def test_november_connects_normally_once_december_exists(self):
        """§1: a marker is for isolation, not for being the last month.

        The same frozen fixture with one more month appended. November
        gains a neighbour, so its marker goes and no other appears: the
        next release must not leave a stray dot behind.
        """
        before = self.series()
        after = self.series(gap_timeseries_through_december())
        labels = after["labels"]
        self.assertEqual(labels[-1], "2026-12")
        self.assertEqual(len(labels), len(before["labels"]) + 1)
        for dataset in after["datasets"]:
            radii = self.radii(dataset["data"])
            with self.subTest(quintile=dataset["label"]):
                self.assertEqual(radii[labels.index("2026-11")], 0)
                self.assertEqual(radii[labels.index("2026-12")], 0)
                self.assertEqual([r for r in radii if r], [],
                                 "no month is isolated once December exists")
                # The gap itself is untouched: October is still absent.
                self.assertIsNone(dataset["data"][labels.index("2026-10")])
        self.assertEqual(after["missingPeriods"], ["2026-10"])

    def test_an_isolated_point_is_marked_in_every_quintile(self):
        """§1: all five, not only the one the page opens on."""
        series = self.series()
        for dataset in series["datasets"]:
            radii = self.radii(dataset["data"])
            with self.subTest(quintile=dataset["label"]):
                self.assertEqual(radii[-1], 3.5)
                self.assertEqual([r for r in radii if r], [3.5])


class TestRenderedChartConfiguration(_PageTest):
    """The chart the page actually builds, not the series feeding it."""

    def timeseries_chart(self, **kwargs):
        run = self.display(**kwargs)
        charts = [c for c in run["charts"] if c["canvas"] == "dmi-timeseries"]
        self.assertEqual(len(charts), 1, "the page must build one line chart")
        return charts[0]["config"]

    def test_november_2026_is_drawn_for_every_quintile(self):
        """§1: a visible marker where there is no line to either side."""
        config = self.timeseries_chart()
        labels = config["data"]["labels"]
        november = labels.index("2026-11")
        october = labels.index("2026-10")
        self.assertEqual(len(config["data"]["datasets"]), len(QUINTILES))
        for dataset in config["data"]["datasets"]:
            with self.subTest(quintile=dataset["label"]):
                radii = dataset["pointRadius"]
                self.assertIsInstance(radii, list)
                self.assertEqual(len(radii), len(labels))
                self.assertGreater(radii[november], 0,
                                   "the isolated observation must be drawn")
                self.assertIsNotNone(dataset["data"][november])
                # The gap itself is still empty.
                self.assertEqual(radii[october], 0)
                self.assertIsNone(dataset["data"][october])

    def test_continuous_months_keep_their_uncluttered_look(self):
        """§1: no marker anywhere a line already connects the point."""
        config = self.timeseries_chart()
        for dataset in config["data"]["datasets"]:
            radii = dataset["pointRadius"]
            with self.subTest(quintile=dataset["label"]):
                # June-September 2026 are continuous and stay unmarked.
                self.assertEqual(radii[:4], [0, 0, 0, 0])
                self.assertEqual(sum(1 for r in radii if r), 1)

    def test_markers_are_drawn_in_the_line_colour(self):
        """A 12%-alpha fill would make the marker invisible."""
        config = self.timeseries_chart()
        for dataset in config["data"]["datasets"]:
            with self.subTest(quintile=dataset["label"]):
                self.assertEqual(dataset["pointBackgroundColor"],
                                 dataset["borderColor"])
                self.assertEqual(dataset["pointBorderColor"],
                                 dataset["borderColor"])
                self.assertNotEqual(dataset["pointBackgroundColor"],
                                    dataset["backgroundColor"])

    def test_the_marker_is_reachable_by_pointer_and_touch(self):
        config = self.timeseries_chart()
        for dataset in config["data"]["datasets"]:
            with self.subTest(quintile=dataset["label"]):
                self.assertGreaterEqual(dataset["pointHitRadius"], 8)
                self.assertGreaterEqual(dataset["pointHoverRadius"], 4)

    def test_the_rendered_chart_never_bridges_a_gap(self):
        """§1: markers must not come at the cost of a bridged month."""
        config = self.timeseries_chart()
        self.assertIs(config["options"]["spanGaps"], False)
        for dataset in config["data"]["datasets"]:
            with self.subTest(quintile=dataset["label"]):
                self.assertIs(dataset["spanGaps"], False)

    def test_the_live_series_renders_a_marker_for_each_isolated_month(self):
        """The rendered chart agrees with the rule, on the published data.

        Derived from the series rather than from a month name: a release
        that ends a gap removes a marker, and that is correct, not a
        regression.
        """
        timeseries = self.timeseries(LIVE_TIMESERIES)
        config = self.timeseries_chart(timeseries=timeseries)
        labels = config["data"]["labels"]
        self.assertEqual(labels[0], timeseries["start_period"])
        for dataset in config["data"]["datasets"]:
            data, radii = dataset["data"], dataset["pointRadius"]
            isolated = {
                labels[i] for i, value in enumerate(data)
                if value is not None
                and (i == 0 or data[i - 1] is None)
                and (i + 1 == len(data) or data[i + 1] is None)
            }
            with self.subTest(quintile=dataset["label"]):
                marked = {labels[i] for i, r in enumerate(radii) if r}
                self.assertEqual(marked, isolated)
                for period in marked:
                    self.assertGreater(radii[labels.index(period)], 0)

    def test_the_frozen_fixture_renders_one_marker_at_november_2026(self):
        """The month case, on frozen published values."""
        config = self.timeseries_chart()
        labels = config["data"]["labels"]
        for dataset in config["data"]["datasets"]:
            radii = dataset["pointRadius"]
            with self.subTest(quintile=dataset["label"]):
                self.assertGreater(radii[labels.index("2026-11")], 0)
                self.assertEqual(sum(1 for r in radii if r), 1)

    def test_the_rendered_marker_goes_when_december_arrives(self):
        """§1: the rendered chart, not only the pure function."""
        config = self.timeseries_chart(
            timeseries=gap_timeseries_through_december())
        labels = config["data"]["labels"]
        self.assertEqual(labels[-1], "2026-12")
        for dataset in config["data"]["datasets"]:
            with self.subTest(quintile=dataset["label"]):
                self.assertEqual(sum(1 for r in dataset["pointRadius"] if r), 0)
                self.assertIsNone(dataset["data"][labels.index("2026-10")])
                self.assertIs(dataset["spanGaps"], False)


# -- 2: the release manifest fails independently of the registry -------------


MALFORMED_MANIFESTS = {
    "null": None,
    "a list": [],
    "a string": "releases",
    "no releases key": {"schema_version": "3.1.0"},
    "releases not a list": {"releases": {}},
    "releases is a string": {"releases": "2026-11"},
    "empty release list": {"releases": []},
    "release not an object": {"releases": ["2026-11"]},
    "release id missing": {"releases": [{"published_at": "2026-12-16"}]},
    "release id not a period": {"releases": [{"release_id": "2026-13"}]},
    "release id not a string": {"releases": [{"release_id": 202611}]},
    "duplicate release id": {"releases": [{"release_id": "2026-11"},
                                          {"release_id": "2026-11"}]},
}


class TestReleaseManifestValidity(_LogicTest):
    """§2: releases.json carries its own availability and validity status."""

    def test_the_live_manifest_is_accepted(self):
        parsed = self.js.call("dmiParseReleases", self.releases_doc())
        self.assertEqual(parsed["status"], "ok")
        self.assertEqual(parsed["ids"], sorted(self.release_ids()))

    def test_every_malformed_manifest_is_rejected(self):
        for name, doc in MALFORMED_MANIFESTS.items():
            with self.subTest(case=name):
                parsed = self.js.call("dmiParseReleases", doc)
                self.assertEqual(parsed["status"], "invalid")
                self.assertEqual(parsed["ids"], [])

    def test_an_empty_manifest_is_not_evidence_of_nothing_published(self):
        """A manifest naming no release establishes nothing about any month."""
        parsed = self.js.call("dmiParseReleases", {"releases": []})
        self.assertEqual(parsed["status"], "invalid")


class TestReleaseManifestFailureHandling(_LogicTest):
    """§2: a failed release manifest never becomes evidence of non-publication."""

    def classify(self, **kwargs):
        return TestGapClassification.classify(self, **kwargs)

    def live_gap_months(self):
        """The calendar months absent from the published series, as it is."""
        return self.series(self.timeseries(LIVE_TIMESERIES))["missingPeriods"]

    #: One absence covered by neither authority and one reviewed
    #: exception, in a fixed span. Which live month is unclassified is a
    #: reviewer's decision; which fixture month is, is not.
    UNCOVERED = "2024-04"
    REVIEWED = "2024-06"

    def covered_and_uncovered(self, **kwargs):
        """Classify a span holding one uncovered and one reviewed gap."""
        timeseries, releases, registry = gap_fixture(
            absent=[self.UNCOVERED, self.REVIEWED], approved=[self.REVIEWED])
        kwargs.setdefault("timeseries", timeseries)
        kwargs.setdefault("releases", releases)
        kwargs.setdefault("registry", registry)
        return self.by_period(**kwargs)

    def by_period(self, **kwargs):
        return {e["period"]: e for e in self.classify(**kwargs)["entries"]}

    def test_an_unreachable_manifest_leaves_publication_unverified(self):
        entries = self.covered_and_uncovered(releases=None,
                                             releases_status="unavailable")
        entry = entries[self.UNCOVERED]
        self.assertEqual(entry["status"], "status_unknown")
        self.assertFalse(entry["publicationVerified"])
        self.assertEqual(entry["unverified"], ["releases"])

    def test_a_failed_manifest_never_says_no_release_was_published(self):
        """The defect: absence from the series read as non-publication."""
        for name, doc in dict(MALFORMED_MANIFESTS,
                              unreachable=None).items():
            status = "unavailable" if name == "unreachable" else "ok"
            entries = self.by_period(releases=doc, releases_status=status)
            for period, entry in entries.items():
                if entry["status"] == "approved_unavailable":
                    continue
                with self.subTest(case=name, period=period):
                    self.assertEqual(entry["status"], "status_unknown")
                    self.assertNotIn("No DMI release was published",
                                     entry["detail"])
                    self.assertNotIn("no published release", entry["detail"])
                    self.assertIn("could not be verified", entry["detail"])
                    self.assertIn("absent from this series".lower(),
                                  entry["headline"].lower())

    def test_the_neutral_text_names_the_absence_and_nothing_else(self):
        entry = self.covered_and_uncovered(
            releases=None, releases_status="unavailable")[self.UNCOVERED]
        self.assertIn("no observation in the published time series",
                      entry["detail"])
        self.assertIn("could not be read", entry["detail"])
        self.assertIn("No reason is asserted", entry["detail"])
        self.assertEqual(entry["sources"], [])

    def test_an_approved_exception_survives_a_manifest_failure(self):
        """§2: independently verifiable classifications are preserved."""
        entry = self.covered_and_uncovered(
            releases=None, releases_status="unavailable")[self.REVIEWED]
        self.assertEqual(entry["status"], "approved_unavailable")
        self.assertTrue(entry["approvalVerified"])
        self.assertFalse(entry["publicationVerified"])
        self.assertEqual(entry["detail"], VALID_ENTRY["reason"])
        self.assertEqual(entry["approvedIn"], VALID_ENTRY["approved_in"])

    def test_every_live_approved_exception_survives_a_manifest_failure(self):
        """The same, over whatever the live registry holds."""
        entries = self.by_period(releases=None, releases_status="unavailable")
        reviewed = {p["release_id"]: p for p in self.registry()["periods"]}
        for release_id, registry_entry in reviewed.items():
            if release_id not in entries:
                continue
            with self.subTest(period=release_id):
                entry = entries[release_id]
                self.assertEqual(entry["status"], "approved_unavailable")
                self.assertTrue(entry["approvalVerified"])
                self.assertFalse(entry["publicationVerified"])
                self.assertEqual(entry["detail"], registry_entry["reason"])

    def test_a_dataset_gap_survives_a_registry_failure(self):
        """§2: the mirror case, established by the manifest alone."""
        timeseries, releases = dataset_gap_fixture()
        entry = self.by_period(
            registry=None, registry_status="unavailable",
            timeseries=timeseries, releases=releases)[PUBLISHED_BUT_ABSENT]
        self.assertEqual(entry["status"], "published_not_in_series")
        self.assertTrue(entry["publicationVerified"])
        self.assertFalse(entry["approvalVerified"])

    def test_simultaneous_metadata_failure_asserts_nothing(self):
        """§2: both authorities down, no classification claimed.

        Against the live series, because every gap in it must fall back
        to the same neutral answer however the two authorities are
        configured; the months themselves are derived, never pinned.
        """
        classified = self.classify(registry=None, registry_status="unavailable",
                                   releases=None, releases_status="unavailable")
        self.assertEqual(classified["registryStatus"], "unavailable")
        self.assertEqual(classified["releasesStatus"], "unavailable")
        self.assertEqual(sorted(classified["missingPeriods"]),
                         sorted(self.live_gap_months()))
        self.assertTrue(classified["entries"],
                        "the live series has no calendar gap to classify")
        for entry in classified["entries"]:
            with self.subTest(period=entry["period"]):
                self.assertEqual(entry["status"], "status_unknown")
                self.assertEqual(entry["unverified"], ["registry", "releases"])
                self.assertEqual(entry["sources"], [])
                self.assertIn("neither could the reviewed", entry["detail"])
                # Nothing is asserted in either direction: not that a
                # release was published, not that one was not, and not
                # that any month is an approved exception.
                self.assertNotIn("No DMI release was published", entry["detail"])
                self.assertNotIn("reviewed exception",
                                 entry["headline"].lower())
                self.assertNotIn("appropriations", entry["detail"])
                self.assertNotIn("approvedIn", entry)

    def test_a_caller_that_supplies_no_manifest_status_gets_the_safe_one(self):
        """A forgotten status must not read as a readable empty manifest."""
        classified = self.js.call("dmiClassifyGaps", {
            "timeseries": self.timeseries(LIVE_TIMESERIES),
            "registry": self.registry(),
            "registryStatus": "ok",
            "quintiles": QUINTILES,
        })
        self.assertEqual(classified["releasesStatus"], "invalid")
        statuses = {e["period"]: e["status"] for e in classified["entries"]}
        approved = {p["release_id"] for p in self.registry()["periods"]}
        for period, status in statuses.items():
            with self.subTest(period=period):
                self.assertEqual(
                    status,
                    "approved_unavailable" if period in approved
                    else "status_unknown")

    def test_a_missing_manifest_status_is_safe_on_a_fixture_too(self):
        """The same, where the configuration is fixed rather than live."""
        timeseries, _, registry = gap_fixture(
            absent=[self.UNCOVERED, self.REVIEWED], approved=[self.REVIEWED])
        classified = self.js.call("dmiClassifyGaps", {
            "timeseries": timeseries,
            "registry": registry,
            "registryStatus": "ok",
            "quintiles": QUINTILES,
        })
        self.assertEqual(classified["releasesStatus"], "invalid")
        statuses = {e["period"]: e["status"] for e in classified["entries"]}
        self.assertEqual(statuses, {self.UNCOVERED: "status_unknown",
                                    self.REVIEWED: "approved_unavailable"})

    def test_both_sources_valid_still_classifies_every_live_gap(self):
        """The regression guard: the normal path is unchanged.

        Derived, not pinned: the months absent from the published series
        change when the data are corrected, and they just did.
        """
        approved = {p["release_id"] for p in self.registry()["periods"]}
        published = set(self.release_ids())
        statuses = {p: e["status"] for p, e in self.by_period().items()}
        self.assertEqual(sorted(statuses), sorted(self.live_gap_months()))
        for period, status in statuses.items():
            with self.subTest(period=period):
                if period in approved:
                    self.assertEqual(status, "approved_unavailable")
                elif period in published:
                    self.assertEqual(status, "published_not_in_series")
                else:
                    self.assertEqual(status, "unclassified")


class TestManifestFetchFailures(_PageTest):
    """§2: the page's own fetch wrappers, over every failure mode."""

    def fetch_result(self, responder: str, fn: str) -> dict:
        return self.page.run(
            f"globalThis.fetch = {responder};\n"
            f"const result = await __page.{fn}();\n"
            "return { status: result.status, hasDoc: result.doc !== null };"
        )

    RESPONDERS = {
        "http 404": "function () { return Promise.resolve({ ok: false, "
                    "status: 404, json: function () { return Promise.resolve({}); } }); }",
        "http 500": "function () { return Promise.resolve({ ok: false, "
                    "status: 500, json: function () { return Promise.resolve({}); } }); }",
        "network failure": "function () { return Promise.reject("
                           "new TypeError('Failed to fetch')); }",
        "synchronous throw": "function () { throw new TypeError('Failed to fetch'); }",
        "malformed json": "function () { return Promise.resolve({ ok: true, "
                          "status: 200, json: function () { return Promise.reject("
                          "new SyntaxError('Unexpected token < in JSON')); } }); }",
    }

    def test_every_manifest_fetch_failure_reports_unavailable(self):
        for name, responder in self.RESPONDERS.items():
            with self.subTest(case=name, fetch="fetchReleaseManifest"):
                run = self.fetch_result(responder, "fetchReleaseManifest")
                self.assertEqual(run["result"]["status"], "unavailable")
                self.assertFalse(run["result"]["hasDoc"])

    def test_every_registry_fetch_failure_reports_unavailable(self):
        for name, responder in self.RESPONDERS.items():
            with self.subTest(case=name, fetch="fetchAvailabilityRegistry"):
                run = self.fetch_result(responder, "fetchAvailabilityRegistry")
                self.assertEqual(run["result"]["status"], "unavailable")
                self.assertFalse(run["result"]["hasDoc"])

    def test_a_successful_fetch_returns_the_document(self):
        run = self.page.run(
            "globalThis.fetch = function () { return Promise.resolve({ ok: true, "
            "status: 200, json: function () { return Promise.resolve("
            "{ releases: [{ release_id: '2026-11' }] }); } }); };\n"
            "const result = await __page.fetchReleaseManifest();\n"
            "return { status: result.status, ids: result.doc.releases.length };"
        )
        self.assertEqual(run["result"]["status"], "ok")
        self.assertEqual(run["result"]["ids"], 1)

    def test_a_failure_is_logged_and_not_thrown(self):
        run = self.fetch_result(self.RESPONDERS["http 500"],
                                "fetchReleaseManifest")
        self.assertTrue(any("Release manifest returned HTTP 500" in entry["text"]
                            for entry in run["logs"]), run["logs"])


class TestRenderedGapNotes(_PageTest):
    """§2 and §5: the descriptions the page actually puts on screen."""

    def gap_html(self, **kwargs) -> str:
        run = self.display(timeseries=self.timeseries(LIVE_TIMESERIES), **kwargs)
        self.assertFalse(run["elements"]["timeseries-gaps"]["hidden"])
        return run["elements"]["timeseries-gaps-list"]["innerHTML"]

    #: One absence no authority covers, beside one reviewed exception.
    #: Which live month is uncovered is a reviewer's decision; which
    #: fixture month is, is not.
    UNCOVERED = "2024-04"
    REVIEWED = "2024-06"

    def fixture_html(self, **kwargs) -> str:
        """The gap notes for a span holding one of each kind of gap."""
        timeseries, releases, registry = gap_fixture(
            absent=[self.UNCOVERED, self.REVIEWED], approved=[self.REVIEWED])
        kwargs.setdefault("releases", releases)
        kwargs.setdefault("registry", registry)
        run = self.display(timeseries=timeseries, **kwargs)
        self.assertFalse(run["elements"]["timeseries-gaps"]["hidden"])
        return run["elements"]["timeseries-gaps-list"]["innerHTML"]

    def test_the_heading_names_the_series_not_publication(self):
        """§2: the section is about months missing from this series."""
        html = DASHBOARD.read_text()
        self.assertIn(
            '<h3 class="gap-notes-title" id="timeseries-gaps-title">'
            'Months missing from the historical series</h3>', html)
        self.assertNotIn("Months with no published DMI", html)

    def test_the_intro_separates_absence_from_non_publication(self):
        html = DASHBOARD.read_text()
        intro = html[html.index('id="timeseries-gaps"'):
                     html.index('id="timeseries-gaps-list"')]
        self.assertIn("absent from this", intro)
        self.assertIn("not evidence that no DMI release", intro)
        self.assertIn("marked with a dot", intro)

    def test_every_live_gap_is_named_on_the_page(self):
        """Derived from the series: the months absent from it change."""
        html = self.gap_html()
        series = self.page.run(
            f"const t = {json.dumps(self.timeseries(LIVE_TIMESERIES))};\n"
            "return __page.dmiBuildChartSeries(t, "
            f"{json.dumps(QUINTILES)}).missingPeriods;")["result"]
        self.assertTrue(series, "the live series has no calendar gap")
        for period in series:
            year, month = period.split("-")
            label = f"{MONTH_NAMES[int(month) - 1]} {year}"
            with self.subTest(month=label):
                self.assertIn(label, html)
        self.assertEqual(html.count("<li>"), len(series))

    def test_every_reviewed_exception_shows_its_reason_and_sources(self):
        """Over whatever the live registry holds, entry by entry."""
        html = self.gap_html()
        absent = set(self.page.run(
            f"const t = {json.dumps(self.timeseries(LIVE_TIMESERIES))};\n"
            "return __page.dmiBuildChartSeries(t, "
            f"{json.dumps(QUINTILES)}).missingPeriods;")["result"])
        shown = [e for e in self.registry()["periods"]
                 if e["release_id"] in absent]
        self.assertTrue(shown, "no reviewed exception is on the page")
        self.assertIn("reviewed exception", html)
        for entry in shown:
            with self.subTest(period=entry["release_id"]):
                self.assertIn(entry["reason"], html)
                self.assertIn(entry["approved_in"], html)
                for source in entry["sources"]:
                    self.assertIn(source["url"], html)

    def test_a_failed_manifest_renders_neutral_language(self):
        """§2: no claim on screen that a release was not published.

        On a fixture holding one uncovered gap and one reviewed one, so
        the test does not depend on the live registry leaving some month
        unclassified — a reviewer may classify every one of them.
        """
        html = self.fixture_html(releases=None, releases_status="unavailable")
        self.assertIn("status could not be verified", html)
        self.assertIn("no observation in the published time series", html)
        self.assertNotIn("No DMI release was published", html)
        self.assertNotIn("not yet classified", html)
        # The independently verifiable classification is still shown.
        self.assertIn("reviewed exception", html)
        self.assertIn(VALID_ENTRY["reason"], html)

    def test_a_malformed_manifest_renders_neutral_language(self):
        html = self.fixture_html(releases={"releases": []})
        self.assertIn("status could not be verified", html)
        self.assertNotIn("No DMI release was published", html)

    def test_a_failed_manifest_never_claims_non_publication_live(self):
        """The same rule against the published data, without a month name."""
        for document, status in ((None, "unavailable"),
                                 ({"releases": []}, "ok")):
            with self.subTest(status=status):
                html = self.gap_html(releases=document, releases_status=status)
                self.assertNotIn("No DMI release was published", html)
                self.assertNotIn("not yet classified", html)

    def test_simultaneous_failures_render_neutral_language(self):
        html = self.gap_html(registry=None, registry_status="unavailable",
                             releases=None, releases_status="unavailable")
        self.assertIn("status could not be verified", html)
        # No reviewed reason, no approval, no source links, and no claim
        # about publication.
        self.assertNotIn('gap-status approved_unavailable', html)
        self.assertNotIn("appropriations", html)
        self.assertNotIn("Approved in", html)
        self.assertNotIn("bls.gov", html)
        self.assertNotIn("No DMI release was published", html)

    def test_a_failed_registry_still_names_a_dataset_gap(self):
        """The manifest alone, on a fixture: no live month is pinned."""
        timeseries, releases = dataset_gap_fixture()
        run = self.display(timeseries=timeseries, releases=releases,
                           registry=None, registry_status="unavailable")
        html = run["elements"]["timeseries-gaps-list"]["innerHTML"]
        self.assertIn("Release published, but absent from this series", html)
        self.assertIn("July 2026", html)
        self.assertNotIn("appropriations", html)


# -- The series cannot speak for the release manifest ------------------------


def series_without(timeseries: dict, *periods: str) -> dict:
    """The same series with those months' observations removed.

    The declared span is left alone: the months stay on the calendar and
    stay missing from the data, which is the condition under test.
    """
    dropped = set(periods)
    return dict(timeseries, observations=[
        o for o in timeseries["observations"] if o["period"] not in dropped])


def manifest_with(*release_ids: str) -> dict:
    return {"schema_version": "3.1.0",
            "releases": [{"release_id": rid} for rid in release_ids]}


class TestTrendRefusalSpeaksOnlyForTheSeries(_LogicTest):
    """The trend's inputs are the time series, so its refusal says only that.

    A month absent from the series is not thereby a month for which no
    release was published — January 2026 is the standing counter-example,
    a published release whose observations are not in the series. The
    refusal names what the series carries and leaves publication to the
    release manifest.
    """

    def trend(self, observations, reference="2026-11"):
        return self.js.call("dmiThreeMonthTrend", observations, reference)

    def q1(self, timeseries=None):
        source = timeseries or self.timeseries()
        return [o for o in source["observations"] if o["group_id"] == "Q1"]

    def test_one_missing_month_is_described_as_absent_from_the_series(self):
        reason = self.trend(self.q1())["reason"]
        self.assertIn("The published time series carries no observation for "
                      "October 2026", reason)
        self.assertIn("Whether a DMI release was published for that month is "
                      "not established here", reason)

    def test_the_refusal_never_asserts_non_publication(self):
        reason = self.trend(self.q1())["reason"]
        for claim in ("No observation is published",
                      "no published release",
                      "was not published",
                      "no DMI release was published"):
            with self.subTest(claim=claim):
                self.assertNotIn(claim, reason)

    def test_two_missing_months_keep_the_plural_right(self):
        observations = self.q1(series_without(self.timeseries(), "2026-09"))
        trend = self.trend(observations)
        self.assertEqual(trend["missingPeriods"], ["2026-09", "2026-10"])
        self.assertIn("carries no observation for September 2026 and "
                      "October 2026", trend["reason"])
        self.assertIn("published for those months is not established here",
                      trend["reason"])

    def test_the_distinction_from_no_change_is_kept(self):
        """The earlier requirement still holds alongside the new wording."""
        reason = self.trend(self.q1())["reason"]
        self.assertIn("four consecutive months", reason)
        self.assertIn("not a reading of zero change", reason)
        self.assertIn("not a stable trend", reason)


class TestPublishedMonthMissingFromTheSeries(_PageTest):
    """September 2026 published, its observations absent from the series.

    The condition January 2026 is really in, moved inside the trend
    window so both surfaces have to describe the same month at once. The
    trend must not call it unpublished, and the gap notes must call it
    published — from the release manifest, which is the only thing that
    can say so.
    """

    def source(self):
        """The frozen gap fixture minus September 2026.

        Frozen, not live: this scenario needs September absent, August
        present with July before it, and November isolated, all at once.
        Those are properties of a particular six-month window, and the
        published series stops having them the moment it grows.
        """
        return series_without(self.timeseries(GAP_TIMESERIES), "2026-09")

    def scenario(self, **kwargs):
        """That series, with 2026-09 published in the manifest."""
        return self.display(
            timeseries=self.source(),
            releases=manifest_with("2026-09", "2026-11"),
            **kwargs)

    def test_the_month_is_absent_from_the_series_under_test(self):
        """The fixture is the condition, not a coincidence of the data."""
        timeseries = self.source()
        periods = {o["period"] for o in timeseries["observations"]}
        self.assertNotIn("2026-09", periods)
        self.assertIn("2026-08", periods)
        self.assertIn("2026-11", periods)
        self.assertIn("2026-09", manifest_with("2026-09")["releases"][0].values())

    def test_the_trend_does_not_call_a_published_month_unpublished(self):
        detail = self.scenario()["elements"]["trend-detail"]["textContent"]
        self.assertIn("The published time series carries no observation for "
                      "September 2026 and October 2026", detail)
        self.assertIn("Whether a DMI release was published for those months "
                      "is not established here", detail)
        for claim in ("No observation is published",
                      "no published release",
                      "was not published"):
            with self.subTest(claim=claim):
                self.assertNotIn(claim, detail)

    def test_the_gap_notes_call_it_published_from_the_manifest(self):
        html = self.scenario()["elements"]["timeseries-gaps-list"]["innerHTML"]
        self.assertIn("September 2026", html)
        self.assertIn("Release published, but absent from this series", html)
        self.assertIn("gap in the historical dataset", html)

    def test_the_two_surfaces_stay_consistent(self):
        """Neither contradicts the other about the same month."""
        run = self.scenario()
        detail = run["elements"]["trend-detail"]["textContent"]
        html = run["elements"]["timeseries-gaps-list"]["innerHTML"]
        # The trend names the month and withholds publication status.
        self.assertIn("September 2026", detail)
        self.assertIn("is not established here", detail)
        # The notes supply it, and nothing in the trend denies it.
        self.assertIn("A DMI release was published for this month", html)
        self.assertNotIn("A DMI release was published", detail)
        # October 2026 keeps its reviewed exception alongside.
        self.assertIn("No DMI published — reviewed exception", html)
        self.assertIn("October 2026", detail)

    def test_the_chart_still_shows_the_month_as_a_gap(self):
        """The series is what the chart draws, whatever the manifest says."""
        run = self.scenario()
        config = next(c["config"] for c in run["charts"]
                      if c["canvas"] == "dmi-timeseries")
        labels = config["data"]["labels"]
        september = labels.index("2026-09")
        for dataset in config["data"]["datasets"]:
            with self.subTest(quintile=dataset["label"]):
                self.assertIsNone(dataset["data"][september])
                self.assertEqual(dataset["pointRadius"][september], 0)
                # August 2026 still has July before it, so it keeps its
                # line and no marker. November 2026 is still isolated.
                self.assertIsNotNone(dataset["data"][labels.index("2026-08")])
                self.assertEqual(
                    dataset["pointRadius"][labels.index("2026-08")], 0)
                self.assertGreater(
                    dataset["pointRadius"][labels.index("2026-11")], 0)

    def test_an_unreadable_manifest_leaves_both_surfaces_neutral(self):
        """With no manifest, neither surface claims publication either way."""
        run = self.display(
            timeseries=series_without(self.timeseries(LIVE_TIMESERIES), "2026-09"),
            releases=None, releases_status="unavailable")
        detail = run["elements"]["trend-detail"]["textContent"]
        html = run["elements"]["timeseries-gaps-list"]["innerHTML"]
        self.assertIn("is not established here", detail)
        self.assertIn("status could not be verified", html)
        self.assertNotIn("No DMI release was published", html)


class TestChartTooltipSpeaksOnlyForTheSeries(_PageTest):
    """The tooltip reads the series, so it reports the series."""

    def tooltip(self):
        return self.page.run(
            f"const p = {json.dumps({'release': self.release(), 'timeseries': self.timeseries(), 'availability': {'registry': {'status': 'ok', 'doc': self.registry()}, 'releases': {'status': 'ok', 'doc': self.releases_doc()}}})};\n"
            "__page.displayData(p.release, p.timeseries, p.availability);\n"
            "const chart = __charts.find(c => c.canvas === 'dmi-timeseries');\n"
            "const label = chart.config.options.plugins.tooltip.callbacks.label;\n"
            "return {\n"
            "  missing: label({ parsed: { y: null }, dataset: { label: 'Q1' } }),\n"
            "  undefinedValue: label({ parsed: {}, dataset: { label: 'Q3' } }),\n"
            "  present: label({ parsed: { y: 7.5 }, dataset: { label: 'Q1' } })\n"
            "};"
        )["result"]

    def test_a_missing_month_reads_as_absent_from_the_series(self):
        """Invoked: the real callback, not a search of the source."""
        result = self.tooltip()
        self.assertEqual(result["missing"], "Q1: no observation in this series")
        self.assertEqual(result["undefinedValue"],
                         "Q3: no observation in this series")

    def test_the_tooltip_never_asserts_non_publication(self):
        result = self.tooltip()
        for claim in ("no published DMI", "not published", "no release"):
            with self.subTest(claim=claim):
                self.assertNotIn(claim, result["missing"])

    def test_an_observed_month_is_unchanged(self):
        self.assertEqual(self.tooltip()["present"], "Q1: 7.50")


# -- 3: runtime registry validation matches the reviewed contract ------------


def _registry(entry: dict) -> dict:
    return {"description": "fixture", "periods": [entry]}


#: Entries the reviewed Python gate would reject, each one field away from
#: an entry it accepts. The runtime must reject every one of them too, or a
#: half-written entry could appear on the page as a reviewed exception.
REJECTED_ENTRIES = {
    "only an id and a one-character reason":
        {"release_id": "2026-10", "reason": "x"},
    "only an id": {"release_id": "2026-10"},
    "reason one character": dict(VALID_ENTRY, reason="x"),
    "reason too short": dict(VALID_ENTRY, reason="too short to review"),
    "reason is a placeholder": dict(VALID_ENTRY, reason="TBD, to be reviewed later"),
    "reason says the job failed":
        dict(VALID_ENTRY, reason="the monthly job failed and will be rerun"),
    "reason not a string": dict(VALID_ENTRY, reason=42),
    "detail missing": without(VALID_ENTRY, "detail"),
    "detail too short": dict(VALID_ENTRY, detail="BLS did not publish it."),
    "detail is a placeholder":
        dict(VALID_ENTRY, detail="Placeholder: the full explanation will be "
                                 "written up in a later pull request."),
    "detail not a string": dict(VALID_ENTRY, detail=None),
    "approval missing": without(VALID_ENTRY, "approved_in"),
    "approval is a bare number": dict(VALID_ENTRY, approved_in="40"),
    "approval has no repository": dict(VALID_ENTRY, approved_in="#40"),
    "approval has no number": dict(VALID_ENTRY, approved_in="dmianalysis/dmi"),
    "approval is a url":
        dict(VALID_ENTRY,
             approved_in="https://github.com/dmianalysis/dmi/pull/40"),
    "approval not a string": dict(VALID_ENTRY, approved_in=40),
    "sources missing": without(VALID_ENTRY, "sources"),
    "sources empty": dict(VALID_ENTRY, sources=[]),
    "sources not a list": dict(VALID_ENTRY, sources={}),
    "source not an object": dict(VALID_ENTRY, sources=["https://www.bls.gov/"]),
    "source has no url": dict(VALID_ENTRY, sources=[{"title": "BLS CPI"}]),
    "source has no title":
        dict(VALID_ENTRY, sources=[{"url": "https://www.bls.gov/"}]),
    "source title blank":
        dict(VALID_ENTRY, sources=[{"title": "  ", "url": "https://www.bls.gov/"}]),
    "source url is http":
        dict(VALID_ENTRY, sources=[{"title": "BLS CPI", "url": "http://www.bls.gov/"}]),
    "source url is not a url":
        dict(VALID_ENTRY, sources=[{"title": "BLS CPI", "url": "see the BLS site"}]),
    "source url not a string":
        dict(VALID_ENTRY, sources=[{"title": "BLS CPI", "url": None}]),
    "source has an extra field":
        dict(VALID_ENTRY, sources=[{"title": "BLS CPI",
                                    "url": "https://www.bls.gov/",
                                    "note": "added by hand"}]),
    "entry has an extra field": dict(VALID_ENTRY, note="added by hand"),
    "release id not a period": dict(VALID_ENTRY, release_id="2026-13"),
    "release id is a year": dict(VALID_ENTRY, release_id="2026"),
    "release id not a string": dict(VALID_ENTRY, release_id=202610),
}


class TestRegistryValidationContract(_LogicTest):
    """§3: the runtime check is the reviewed contract, not a subset of it."""

    def parse(self, doc):
        return self.js.call("dmiParseRegistry", doc)

    def test_the_reviewed_registry_is_accepted(self):
        """Over whatever reviewers have put in it."""
        document = self.registry()
        parsed = self.parse(document)
        self.assertEqual(parsed["status"], "ok")
        self.assertEqual(sorted(parsed["byPeriod"]),
                         sorted(p["release_id"] for p in document["periods"]))

    def test_the_fixture_entry_is_accepted(self):
        """The negative cases below are each one field from this."""
        parsed = self.parse(_registry(dict(VALID_ENTRY)))
        self.assertEqual(parsed["status"], "ok")
        self.assertEqual(sorted(parsed["byPeriod"]), ["2026-10"])

    def test_an_incomplete_entry_is_never_a_reviewed_exception(self):
        """§3: including an entry carrying only an id and reason 'x'."""
        for name, entry in REJECTED_ENTRIES.items():
            with self.subTest(case=name):
                parsed = self.parse(_registry(entry))
                self.assertEqual(parsed["status"], "invalid", name)
                self.assertEqual(parsed["byPeriod"], {})

    def test_an_incomplete_entry_is_not_shown_as_approved(self):
        """The same entries, through classification and onto the page."""
        for name, entry in REJECTED_ENTRIES.items():
            with self.subTest(case=name):
                classified = TestGapClassification.classify(
                    self, registry=_registry(entry))
                statuses = {e["period"]: e for e in classified["entries"]}
                self.assertEqual(classified["registryStatus"], "invalid")
                self.assertEqual(statuses["2026-10"]["status"], "status_unknown")
                self.assertEqual(statuses["2026-10"]["sources"], [])

    def test_a_duplicate_entry_is_rejected(self):
        """§3: two entries for one month, even if both are well formed."""
        doc = {"periods": [dict(VALID_ENTRY), dict(VALID_ENTRY)]}
        self.assertEqual(self.parse(doc)["status"], "invalid")

    def test_an_unknown_top_level_field_is_rejected(self):
        doc = dict(_registry(dict(VALID_ENTRY)), approved=True)
        self.assertEqual(self.parse(doc)["status"], "invalid")

    def test_every_placeholder_phrase_is_caught(self):
        """§3: placeholder rejection, phrase by phrase, as whole words."""
        contract = self.js.call("dmiRegistryContract")
        for phrase in contract["placeholders"]:
            with self.subTest(phrase=phrase):
                self.assertTrue(self.js.call("dmiReadsAsPlaceholder",
                                             f"Reason: {phrase} for this month"))
                reason = (f"the data are {phrase} for this reference month, "
                          "pending review")
                self.assertEqual(
                    self.parse(_registry(dict(VALID_ENTRY, reason=reason)))["status"],
                    "invalid")

    def test_a_placeholder_inside_a_longer_word_is_not_a_match(self):
        """Whole words only: 'unknowns' and 'tbdx' are not placeholders."""
        for text in ("the remaining unknowns are documented below",
                     "series tbdx is unaffected by this exception"):
            with self.subTest(text=text):
                self.assertFalse(self.js.call("dmiReadsAsPlaceholder", text))

    def test_the_reviewed_reason_is_not_read_as_a_placeholder(self):
        self.assertFalse(self.js.call(
            "dmiReadsAsPlaceholder",
            self.registry()["periods"][0]["reason"]))
        self.assertFalse(self.js.call(
            "dmiReadsAsPlaceholder",
            self.registry()["periods"][0]["detail"]))


class TestRegistryContractMatchesPython(_LogicTest):
    """§3: the two implementations of one contract cannot drift apart.

    The Python gate in `scripts.unavailable_periods` decides whether an
    entry may exist. This asserts the dashboard applies the same rule, so
    the published copy can never be displayed under a weaker standard than
    the gate that approved it — and so that strengthening one side without
    the other fails here rather than in a browser.
    """

    def test_the_constants_are_the_same_on_both_sides(self):
        contract = self.js.call("dmiRegistryContract")
        self.assertEqual(contract["minReason"], unavailable_periods.MIN_REASON_CHARS)
        self.assertEqual(contract["minDetail"], unavailable_periods.MIN_DETAIL_CHARS)
        self.assertEqual(contract["placeholders"],
                         list(unavailable_periods.PLACEHOLDERS))
        self.assertEqual(contract["entryFields"],
                         sorted(unavailable_periods.ENTRY_FIELDS))
        self.assertEqual(contract["sourceFields"],
                         sorted(unavailable_periods.SOURCE_FIELDS))
        self.assertEqual(contract["topFields"], ["description", "periods"])

    def test_python_rejects_everything_the_runtime_rejects(self):
        """Neither side is weaker: the same documents fail on both."""
        documents = {name: _registry(entry)
                     for name, entry in REJECTED_ENTRIES.items()}
        documents["duplicate entry"] = {"periods": [dict(VALID_ENTRY),
                                                    dict(VALID_ENTRY)]}
        documents["unknown top-level field"] = dict(
            _registry(dict(VALID_ENTRY)), approved=True)
        for name, doc in documents.items():
            with self.subTest(case=name):
                _, problems = unavailable_periods.check_registry(doc)
                self.assertTrue(problems,
                                f"the Python gate accepts {name!r}; the runtime "
                                f"check must not be stricter than the contract")
                self.assertEqual(
                    self.js.call("dmiParseRegistry", doc)["status"], "invalid",
                    f"the runtime accepts {name!r}, which the gate rejects")

    def test_both_sides_accept_the_reviewed_registry(self):
        doc = self.registry()
        entries, problems = unavailable_periods.check_registry(doc)
        self.assertEqual(problems, [])
        self.assertEqual(sorted(entries),
                         sorted(p["release_id"] for p in doc["periods"]))
        self.assertEqual(self.js.call("dmiParseRegistry", doc)["status"], "ok")

    def test_both_sides_agree_on_registries_of_every_size(self):
        """§2: zero, one and several entries, through both validators."""
        for months in ((), HYPOTHETICAL_MONTHS[:1], HYPOTHETICAL_MONTHS):
            doc = registry_fixture(*months)
            with self.subTest(entries=len(months)):
                entries, problems = unavailable_periods.check_registry(doc)
                self.assertEqual(problems, [])
                self.assertEqual(sorted(entries), sorted(months))
                parsed = self.js.call("dmiParseRegistry", doc)
                self.assertEqual(parsed["status"], "ok")
                self.assertEqual(sorted(parsed["byPeriod"]), sorted(months))

    def test_a_reviewed_entry_is_still_the_only_way_to_approve_a_month(self):
        """§2: growth must not loosen the gate.

        Every rejected entry stays rejected when it sits beside valid
        ones, so adding reviewed entries can never carry an unreviewed
        one in with them.
        """
        for name, entry in REJECTED_ENTRIES.items():
            doc = registry_fixture(*HYPOTHETICAL_MONTHS)
            # Appended as it is: for several of these the defect *is*
            # the release_id, and substituting a good one would repair
            # the entry under test.
            doc["periods"].append(entry)
            with self.subTest(case=name):
                parsed = self.js.call("dmiParseRegistry", doc)
                self.assertEqual(parsed["status"], "invalid", name)
                self.assertEqual(parsed["byPeriod"], {})
                _, problems = unavailable_periods.check_registry(doc)
                self.assertTrue(problems, name)

    def test_the_python_validation_contract_is_not_weakened(self):
        """A guard on the gate itself, which this change must not touch."""
        self.assertEqual(unavailable_periods.MIN_REASON_CHARS, 20)
        self.assertEqual(unavailable_periods.MIN_DETAIL_CHARS, 40)
        self.assertEqual(unavailable_periods.ENTRY_FIELDS,
                         {"release_id", "reason", "detail", "sources",
                          "approved_in"})
        self.assertEqual(unavailable_periods.SOURCE_FIELDS, {"title", "url"})
        for phrase in ("todo", "tbd", "fixme", "unknown", "placeholder", "n/a",
                       "job failed", "run failed", "workflow failed",
                       "to be determined"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, unavailable_periods.PLACEHOLDERS)


# -- 4: Q1 is identified by group_id, never by position ----------------------


def _release(groups, reference_period="2026-11"):
    """A minimal release document carrying the given dmi_by_group rows."""
    return {"reference_period": reference_period, "dmi_by_group": groups}


def _rows(**values):
    return [{"group_id": gid, "dmi": dmi, "inflation": dmi - 4.0, "slack": 4.0}
            for gid, dmi in values.items()]


class TestQuintileIdentification(_LogicTest):
    """§4: `dmi_by_group[0]` assumed an order nothing guarantees."""

    def select(self, groups, group_id="Q1"):
        return self.js.call("dmiSelectGroup", groups, group_id)

    def test_the_group_is_found_by_id(self):
        selection = self.select(_rows(Q1=7.0, Q2=8.0))
        self.assertTrue(selection["available"])
        self.assertEqual(selection["group"]["group_id"], "Q1")
        self.assertEqual(selection["group"]["dmi"], 7.0)

    def test_a_reordered_list_finds_the_same_group(self):
        """§4: the lookup does not depend on position."""
        forwards = _rows(Q1=7.0, Q2=8.0, Q3=9.0, Q4=10.0, Q5=11.0)
        backwards = list(reversed(forwards))
        self.assertEqual(self.select(forwards)["group"],
                         self.select(backwards)["group"])
        self.assertEqual(self.select(backwards)["group"]["dmi"], 7.0)

    def test_a_missing_group_is_refused_not_substituted(self):
        """§4: no other quintile stands in for Q1."""
        selection = self.select(_rows(Q2=8.0, Q3=9.0))
        self.assertFalse(selection["available"])
        self.assertEqual(selection["reason"], "absent")
        self.assertEqual(selection["count"], 0)
        self.assertIsNone(selection["group"])

    def test_a_duplicated_group_is_refused_not_guessed(self):
        """§4: two rows claiming Q1 means neither is used."""
        groups = [{"group_id": "Q1", "dmi": 7.0}, {"group_id": "Q2", "dmi": 8.0},
                  {"group_id": "Q1", "dmi": 9.0}]
        selection = self.select(groups)
        self.assertFalse(selection["available"])
        self.assertEqual(selection["reason"], "duplicate")
        self.assertEqual(selection["count"], 2)
        self.assertIsNone(selection["group"])

    def test_junk_rows_are_ignored(self):
        groups = [None, "Q1", 7, ["Q1"], {"group_id": "Q1", "dmi": 7.0}]
        selection = self.select(groups)
        self.assertTrue(selection["available"])
        self.assertEqual(selection["group"]["dmi"], 7.0)

    def test_an_empty_or_absent_list_is_refused(self):
        for groups in ([], None):
            with self.subTest(groups=groups):
                self.assertFalse(self.select(groups)["available"])

    def test_the_live_release_resolves_q1(self):
        release = json.loads(
            (ROOT / "data/outputs/dmi_release_2026-11.json").read_text())
        selection = self.select(release["dmi_by_group"])
        self.assertTrue(selection["available"])
        self.assertEqual(selection["group"]["group_id"], "Q1")


class TestHistoricalContextIsAboutQ1(_LogicTest):
    """§4: the whole panel's computation, as one tested unit."""

    def context(self, release, timeseries=None):
        return self.js.call("dmiHistoricalContext", release,
                            timeseries if timeseries is not None
                            else self.timeseries(), None)

    @staticmethod
    def _observations(periods, by_group):
        return {
            "start_period": periods[0], "end_period": periods[-1],
            "observations": [
                {"period": period, "group_id": gid, "dmi": dmi + i}
                for i, period in enumerate(periods)
                for gid, dmi in by_group.items()
            ],
        }

    def test_statistics_are_invariant_to_the_order_of_dmi_by_group(self):
        """§4: the regression. Reordering changes nothing."""
        timeseries = self.timeseries()
        forwards = _rows(Q1=7.561448022029223, Q2=7.6, Q3=7.7, Q4=7.8, Q5=7.9)
        permutations = {
            "as published": forwards,
            "reversed": list(reversed(forwards)),
            "q5 first": [forwards[4]] + forwards[:4],
            "q3 first": [forwards[2]] + [r for r in forwards if r["group_id"] != "Q3"],
        }
        baseline = None
        for name, groups in permutations.items():
            context = self.context(_release(groups), timeseries)
            with self.subTest(order=name):
                self.assertTrue(context["groupAvailable"])
                self.assertEqual(context["groupId"], "Q1")
                self.assertEqual(context["currentDMI"], 7.561448022029223)
                if baseline is None:
                    baseline = context
                else:
                    self.assertEqual(context["stats"], baseline["stats"])
                    self.assertEqual(context["trend"], baseline["trend"])
                    self.assertEqual(context["currentDMI"],
                                     baseline["currentDMI"])

    def test_the_wrong_quintile_is_never_measured_against_q1_history(self):
        """Q5 first used to be read as the current Q1 level."""
        timeseries = self.timeseries()
        reordered = list(reversed(
            _rows(Q1=7.0, Q2=8.0, Q3=9.0, Q4=10.0, Q5=20.0)))
        self.assertEqual(reordered[0]["group_id"], "Q5")
        context = self.context(_release(reordered), timeseries)
        self.assertEqual(context["currentDMI"], 7.0)
        self.assertNotEqual(context["currentDMI"], 20.0)

    def test_the_history_is_q1_observations_only(self):
        """§4: the comparison sample is Q1's, whatever the release says."""
        timeseries = self.timeseries()
        q1_count = sum(1 for o in timeseries["observations"]
                       if o["group_id"] == "Q1")
        context = self.context(_release(_rows(Q1=7.5, Q2=8.0)), timeseries)
        self.assertEqual(context["stats"]["count"], q1_count)
        self.assertEqual(len(context["observedPeriods"]), q1_count)

    def test_a_missing_q1_withholds_every_figure(self):
        """§4: conservative. No average, no percentile, no substitute."""
        context = self.context(_release(_rows(Q2=8.0, Q3=9.0)))
        self.assertFalse(context["groupAvailable"])
        self.assertEqual(context["groupProblem"], "absent")
        self.assertIsNone(context["currentDMI"])
        self.assertFalse(context["stats"]["available"])
        self.assertEqual(context["stats"]["reason"], "no_current_value")

    def test_a_duplicate_q1_withholds_every_figure(self):
        groups = _rows(Q2=8.0) + [{"group_id": "Q1", "dmi": 7.0},
                                  {"group_id": "Q1", "dmi": 9.0}]
        context = self.context(_release(groups))
        self.assertFalse(context["groupAvailable"])
        self.assertEqual(context["groupProblem"], "duplicate")
        self.assertEqual(context["groupCount"], 2)
        self.assertIsNone(context["currentDMI"])
        self.assertFalse(context["stats"]["available"])

    def test_the_trend_still_depends_only_on_q1_observations(self):
        """A missing Q1 row does not fabricate or suppress the trend inputs."""
        timeseries = self.timeseries()
        with_q1 = self.context(_release(_rows(Q1=7.5)), timeseries)
        without_q1 = self.context(_release(_rows(Q2=8.0)), timeseries)
        self.assertEqual(with_q1["trend"], without_q1["trend"])
        self.assertFalse(with_q1["trend"]["available"])

    def test_a_q1_without_a_numeric_dmi_is_refused(self):
        context = self.context(_release([{"group_id": "Q1", "dmi": None}]))
        self.assertTrue(context["groupAvailable"])
        self.assertIsNone(context["currentDMI"])
        self.assertFalse(context["stats"]["available"])

    def test_a_series_with_no_q1_history_is_refused(self):
        timeseries = {
            "start_period": "2026-06", "end_period": "2026-07",
            "observations": [{"period": "2026-06", "group_id": "Q2", "dmi": 8.0}],
        }
        context = self.context(_release(_rows(Q1=7.0)), timeseries)
        self.assertFalse(context["stats"]["available"])
        self.assertEqual(context["stats"]["reason"], "no_observations")

    def test_the_live_documents_reproduce_the_published_figures(self):
        release = json.loads(
            (ROOT / "data/outputs/dmi_release_2026-11.json").read_text())
        context = self.context(release, self.timeseries(LIVE_TIMESERIES))
        q1_row = next(r for r in release["dmi_by_group"]
                      if r["group_id"] == "Q1")
        self.assertEqual(context["currentDMI"], q1_row["dmi"])
        self.assertTrue(context["stats"]["available"])
        # Derived from the published series, not pinned: the count moves
        # with every release and with any correction to the history.
        expected = sum(1 for o in self.timeseries(LIVE_TIMESERIES)["observations"]
                       if o["group_id"] == "Q1")
        self.assertEqual(context["stats"]["count"], expected)
        self.assertFalse(context["trend"]["available"],
                         "October 2026 breaks the four-month window")


class TestRenderedHistoricalCards(_PageTest):
    """§4 and §5: the cards as the page writes them."""

    def cards(self, **kwargs) -> dict:
        return self.display(**kwargs)["elements"]

    def test_the_panel_names_the_quintile(self):
        html = DASHBOARD.read_text()
        self.assertIn("Historical Context — Q1, the lowest income fifth", html)
        self.assertIn("Q1 vs Q1 Average", html)
        self.assertIn("Q1 Percentile Rank", html)
        self.assertIn("Q1 Trend (3mo)", html)

    def test_the_card_details_name_q1(self):
        cards = self.cards(timeseries=self.timeseries(LIVE_TIMESERIES))
        self.assertIn("Q1 mean", cards["vs-avg-detail"]["textContent"])
        self.assertIn("Q1 observations", cards["vs-avg-detail"]["textContent"])
        self.assertIn("Q1 history", cards["percentile-detail"]["textContent"])

    def test_the_cards_are_computed_from_the_q1_row_not_the_first_row(self):
        """§4: reordering the release must not move the cards."""
        release = self.release()
        reordered = dict(release,
                         dmi_by_group=list(reversed(release["dmi_by_group"])))
        self.assertEqual(reordered["dmi_by_group"][0]["group_id"], "Q5")
        timeseries = self.timeseries(LIVE_TIMESERIES)
        published = self.cards(timeseries=timeseries)
        shuffled = self.cards(release=reordered, timeseries=timeseries)
        for card in ("vs-avg", "percentile", "vs-avg-detail",
                     "percentile-detail", "trend", "trend-detail"):
            with self.subTest(card=card):
                self.assertEqual(shuffled[card]["textContent"],
                                 published[card]["textContent"])
                self.assertEqual(shuffled[card]["innerHTML"],
                                 published[card]["innerHTML"])

    def test_a_missing_q1_row_shows_no_figure_and_says_why(self):
        release = self.release()
        without_q1 = dict(release, dmi_by_group=[
            r for r in release["dmi_by_group"] if r["group_id"] != "Q1"])
        cards = self.cards(release=without_q1,
                           timeseries=self.timeseries(LIVE_TIMESERIES))
        self.assertEqual(cards["vs-avg"]["textContent"], "--")
        self.assertEqual(cards["percentile"]["textContent"], "--")
        for card in ("vs-avg-detail", "percentile-detail"):
            text = cards[card]["textContent"]
            with self.subTest(card=card):
                self.assertIn("no Q1 value", text)
                self.assertIn("No other income fifth is substituted", text)

    def test_a_duplicated_q1_row_shows_no_figure_and_says_why(self):
        release = self.release()
        doubled = dict(release,
                       dmi_by_group=release["dmi_by_group"]
                       + [dict(release["dmi_by_group"][0], dmi=99.0)])
        cards = self.cards(release=doubled,
                           timeseries=self.timeseries(LIVE_TIMESERIES))
        self.assertEqual(cards["vs-avg"]["textContent"], "--")
        self.assertEqual(cards["percentile"]["textContent"], "--")
        self.assertIn("lists Q1 2 times",
                      cards["vs-avg-detail"]["textContent"])
        self.assertNotIn("99", cards["vs-avg"]["innerHTML"])

    def test_the_unemployment_card_is_read_by_group_id(self):
        """The same positional read, in the summary cards above."""
        release = self.release()
        reordered = dict(release,
                         dmi_by_group=list(reversed(release["dmi_by_group"])))
        published = self.cards()["summary-cards"]["innerHTML"]
        shuffled = self.cards(release=reordered)["summary-cards"]["innerHTML"]
        self.assertEqual(published, shuffled)
        self.assertIn("U-3 rate (national)", published)

    def test_the_trend_refusal_is_rendered_as_prose(self):
        cards = self.cards(timeseries=self.timeseries(LIVE_TIMESERIES))
        self.assertEqual(cards["trend"]["textContent"], UNAVAILABLE)
        self.assertIn("four consecutive months ending November 2026",
                      cards["trend-detail"]["textContent"])
        self.assertEqual(cards["trend"]["style"]["fontSize"], "1rem")


# -- Calendar helpers --------------------------------------------------------


class TestCalendarHelpers(_LogicTest):

    def test_period_round_trip(self):
        for period in ("2011-01", "2025-10", "2026-01", "2026-10", "2026-12"):
            index = self.js.call("dmiMonthIndex", period)
            with self.subTest(period=period):
                self.assertEqual(self.js.call("dmiPeriodId", index), period)

    def test_invalid_periods_are_rejected(self):
        for value in ("2026-13", "2026-00", "26-01", "2026-1", "", None, 202601):
            with self.subTest(value=value):
                self.assertFalse(self.js.call("dmiIsPeriod", value))
                self.assertIsNone(self.js.call("dmiMonthIndex", value))

    def test_calendar_range_spans_year_boundaries(self):
        self.assertEqual(
            self.js.call("dmiCalendarRange", "2025-11", "2026-02"),
            ["2025-11", "2025-12", "2026-01", "2026-02"])
        self.assertEqual(self.js.call("dmiCalendarRange", "2026-03", "2026-03"),
                         ["2026-03"])
        self.assertEqual(self.js.call("dmiCalendarRange", "2026-05", "2026-04"), [])
        self.assertEqual(self.js.call("dmiCalendarRange", "bad", "2026-04"), [])

    def test_period_formatting(self):
        self.assertEqual(self.js.call("dmiFormatPeriod", "2026-10"), "October 2026")
        self.assertEqual(self.js.call("dmiFormatPeriod", "2026-01"), "January 2026")


if __name__ == "__main__":
    unittest.main()
