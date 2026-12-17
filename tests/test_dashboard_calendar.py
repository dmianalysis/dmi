#!/usr/bin/env python3
"""The dashboard's calendar, trend and freshness logic, run as JavaScript.

`web/dashboard.html` carries its pure logic between two sentinel
comments. This module extracts that block verbatim and executes it under
Node against frozen fixtures, so every assertion here is made against
the code the page actually runs — not against a string search for a
source fragment that could be present and still wrong.

What the three corrections must hold to:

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

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "web" / "dashboard.html"
FIXTURES = ROOT / "tests" / "fixtures"
REGISTRY = ROOT / "registry" / "unavailable_periods.json"
LIVE_TIMESERIES = ROOT / "data" / "outputs" / "published" / "dmi_timeseries.json"
#: Frozen slice of the published series across the October 2026 gap. Real
#: published values; see tests/fixtures/README.md.
GAP_TIMESERIES = FIXTURES / "dmi_timeseries_2026_gap.json"

START_SENTINEL = "// ===== DMI-DASHBOARD-LOGIC-START ====="
END_SENTINEL = "// ===== DMI-DASHBOARD-LOGIC-END ====="

QUINTILES = ["Q1", "Q2", "Q3", "Q4", "Q5"]

#: Names the extracted block exposes to the tests.
EXPORTED = (
    "dmiIsPeriod", "dmiMonthIndex", "dmiPeriodId", "dmiFormatPeriod",
    "dmiCalendarRange", "dmiObservedPeriods", "dmiBuildChartSeries",
    "dmiParseRegistry", "dmiClassifyGaps", "dmiThreeMonthTrend",
    "dmiHistoricalStats", "dmiFreshness",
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
    def release_ids() -> list:
        doc = json.loads((ROOT / "data/outputs/releases.json").read_text())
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


class TestGapClassification(_LogicTest):

    def classify(self, timeseries=None, registry=_DEFAULT, registry_status="ok",
                 release_ids=None):
        return self.js.call("dmiClassifyGaps", {
            "timeseries": timeseries or self.timeseries(LIVE_TIMESERIES),
            "registry": self.registry() if registry is _DEFAULT else registry,
            "registryStatus": registry_status,
            "releaseIds": self.release_ids() if release_ids is None else release_ids,
            "quintiles": QUINTILES,
        })

    def by_period(self, **kwargs):
        return {e["period"]: e for e in self.classify(**kwargs)["entries"]}

    def test_the_three_live_gaps_are_classified_distinctly(self):
        """§3: three absences, three different statuses, no overlap."""
        entries = self.by_period()
        self.assertEqual(
            {p: e["status"] for p, e in entries.items()},
            {
                "2025-10": "unclassified",
                "2026-01": "published_not_in_series",
                "2026-10": "approved_unavailable",
            },
        )

    def test_october_2026_carries_the_reviewed_reason_and_sources(self):
        """§3: an approved gap shows the authoritative text and a BLS link."""
        entry = self.by_period()["2026-10"]
        self.assertEqual(entry["status"], "approved_unavailable")
        self.assertEqual(entry["label"], "October 2026")
        registry_entry = next(p for p in self.registry()["periods"]
                              if p["release_id"] == "2026-10")
        self.assertEqual(entry["detail"], registry_entry["reason"])
        self.assertEqual(entry["approvedIn"], registry_entry["approved_in"])
        urls = {s["url"] for s in entry["sources"]}
        self.assertEqual(urls, {s["url"] for s in registry_entry["sources"]})
        self.assertTrue(all(u.startswith("https://www.bls.gov/") for u in urls),
                        urls)

    def test_january_2026_is_a_dataset_gap_not_an_approved_exception(self):
        """§7.11: a published release missing from the series is labelled so."""
        entry = self.by_period()["2026-01"]
        self.assertEqual(entry["status"], "published_not_in_series")
        self.assertNotEqual(entry["status"], "approved_unavailable")
        self.assertIn("2026-01", self.release_ids())
        self.assertNotIn("2026-01",
                         {p["release_id"] for p in self.registry()["periods"]})
        self.assertIn("historical dataset", entry["detail"])
        self.assertIn("not estimated", entry["detail"])
        self.assertEqual(entry["sources"], [])

    def test_unclassified_gap_gets_no_invented_reason(self):
        """§7.12: October 2025 is reported as absent, with nothing asserted."""
        entry = self.by_period()["2025-10"]
        self.assertEqual(entry["status"], "unclassified")
        self.assertIn("not yet classified", entry["headline"])
        self.assertIn("No reason is asserted", entry["detail"])
        self.assertEqual(entry["sources"], [])
        # It must not borrow October 2026's reviewed explanation.
        self.assertNotIn("appropriations", entry["detail"])
        self.assertNotIn("CPI comparison data", entry["detail"])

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
        """§7.13: a damaged or absent registry grants no approvals."""
        cases = {
            "unreachable": ("unavailable", None),
            "null": ("ok", None),
            "wrong type": ("ok", []),
            "no periods key": ("ok", {"description": "x"}),
            "periods not a list": ("ok", {"periods": {}}),
            "entry not an object": ("ok", {"periods": ["2026-10"]}),
            "bad period id": ("ok", {"periods": [
                {"release_id": "2026-13", "reason": "a documented reason here"}]}),
            "empty reason": ("ok", {"periods": [
                {"release_id": "2026-10", "reason": "   "}]}),
            "missing reason": ("ok", {"periods": [{"release_id": "2026-10"}]}),
            "duplicate entry": ("ok", {"periods": [
                {"release_id": "2026-10", "reason": "a documented reason here"},
                {"release_id": "2026-10", "reason": "a documented reason here"}]}),
        }
        for name, (status, doc) in cases.items():
            entries = self.by_period(registry=doc, registry_status=status)
            with self.subTest(case=name):
                self.assertEqual(entries["2026-10"]["status"], "status_unknown")
                self.assertIn("not an approved exception",
                              entries["2026-10"]["detail"])
                self.assertEqual(entries["2026-10"]["sources"], [])
                # The release manifest still identifies the dataset gap:
                # that classification does not depend on the registry.
                self.assertEqual(entries["2026-01"]["status"],
                                 "published_not_in_series")

    def test_a_valid_registry_is_accepted(self):
        parsed = self.js.call("dmiParseRegistry", self.registry())
        self.assertEqual(parsed["status"], "ok")
        self.assertEqual(sorted(parsed["byPeriod"]), ["2026-10"])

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
        """§5: no approved claim without a reviewed entry."""
        result = self.freshness(latest="2026-11", today="2027-02")
        self.assertEqual(result["status"], "awaiting_publication")
        self.assertTrue(result["stale"])
        self.assertEqual(result["pendingPeriods"], ["2026-12", "2027-01"])
        self.assertEqual(result["undocumentedPending"], ["2026-12", "2027-01"])
        self.assertIn("not an approved exception", result["detail"])
        # No claim that official source data exist for those months.
        self.assertIn("no claim is made", result["detail"])

    def test_a_partly_documented_gap_names_the_undocumented_months(self):
        registry = {"periods": [
            {"release_id": "2026-12", "reason": "a reviewed reason for this month"}]}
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
            "releaseIds": [],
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

    def test_the_registry_fetch_failure_is_non_fatal(self):
        """A non-OK response or a throw both yield an 'unavailable' status."""
        html = DASHBOARD.read_text()
        fetcher = html[html.index("async function fetchAvailabilityRegistry()"):
                       html.index("function renderSourceLinks(")]
        self.assertIn("if (!response.ok)", fetcher)
        self.assertEqual(fetcher.count("status: 'unavailable'"), 2)
        self.assertIn("catch (error)", fetcher)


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
