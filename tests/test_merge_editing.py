"""Tests for optimistic three-way merging of take edits.

Covers the lost-update fix: pages carry their open-time snapshot, saves merge
per item, and same-item/different-value races are rejected atomically.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402
from merge import (  # noqa: E402
    LABEL_KEY,
    merge_snapshots,
    prop_key,
)


class PureMergeTests(unittest.TestCase):
    def setUp(self):
        self.k_label = LABEL_KEY
        self.k_cup = prop_key(1)
        self.k_key = prop_key(2)
        self.base = {
            LABEL_KEY: "A",
            self.k_cup: ("present", "满", "半"),
            self.k_key: ("present", "有", "无"),
        }

    def test_unchanged_items_keep_current_others_work(self):
        ours = dict(self.base)  # this page changed nothing
        current = dict(self.base)
        current[self.k_key] = ("present", "有", "有")  # someone fixed the key
        merged, conflicts = merge_snapshots(self.base, ours, current)
        self.assertEqual(conflicts, [])
        self.assertEqual(merged[self.k_key], ("present", "有", "有"))

    def test_disjoint_changes_merge(self):
        ours = dict(self.base)
        ours[self.k_cup] = ("present", "满", "空")  # we changed the cup
        current = dict(self.base)
        current[self.k_key] = ("present", "有", "有")  # they fixed the key
        merged, conflicts = merge_snapshots(self.base, ours, current)
        self.assertEqual(conflicts, [])
        self.assertEqual(merged[self.k_cup], ("present", "满", "空"))
        self.assertEqual(merged[self.k_key], ("present", "有", "有"))

    def test_same_item_same_value_is_not_conflict(self):
        ours = dict(self.base)
        ours[self.k_key] = ("present", "有", "有")
        current = dict(self.base)
        current[self.k_key] = ("present", "有", "有")
        merged, conflicts = merge_snapshots(self.base, ours, current)
        self.assertEqual(conflicts, [])
        self.assertEqual(merged[self.k_key], ("present", "有", "有"))

    def test_same_item_different_value_conflicts(self):
        ours = dict(self.base)
        ours[self.k_key] = ("present", "有", "桌面")
        current = dict(self.base)
        current[self.k_key] = ("present", "有", "兜里")
        merged, conflicts = merge_snapshots(self.base, ours, current)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["key"], self.k_key)
        self.assertEqual(conflicts[0]["ours"], ("present", "有", "桌面"))
        self.assertEqual(conflicts[0]["current"], ("present", "有", "兜里"))

    def test_label_is_its_own_item(self):
        ours = dict(self.base)
        ours[LABEL_KEY] = "A2"
        current = dict(self.base)
        current[self.k_cup] = ("present", "满", "空")
        merged, conflicts = merge_snapshots(self.base, ours, current)
        self.assertEqual(conflicts, [])
        self.assertEqual(merged[LABEL_KEY], "A2")
        self.assertEqual(merged[self.k_cup], ("present", "满", "空"))

        # Label changed by both, differently -> one label conflict only.
        current[LABEL_KEY] = "A-final"
        merged, conflicts = merge_snapshots(self.base, ours, current)
        self.assertEqual([c["key"] for c in conflicts], [LABEL_KEY])

    def test_prop_triple_is_one_item(self):
        # We changed entry only, they changed exit only: still the same item.
        ours = dict(self.base)
        ours[self.k_cup] = ("present", "七分", "半")
        current = dict(self.base)
        current[self.k_cup] = ("present", "满", "空")
        _, conflicts = merge_snapshots(self.base, ours, current)
        self.assertEqual([c["key"] for c in conflicts], [self.k_cup])

    def test_item_absent_from_ours_is_preserved(self):
        # A prop added by someone else after our page opened is not in ours.
        ours = {LABEL_KEY: "A", self.k_cup: ("present", "满", "空")}
        current = dict(self.base)
        current[prop_key(9)] = ("present", "x", "y")
        merged, conflicts = merge_snapshots(self.base, ours, current)
        self.assertEqual(conflicts, [])
        self.assertEqual(merged[prop_key(9)], ("present", "x", "y"))


class WebMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "merge.db")
        self.app = create_app(
            {"TESTING": True, "DATABASE_PATH": self.db_path, "SECRET_KEY": "test"}
        )
        self.client = self.app.test_client()
        self.json_headers = {"Accept": "application/json"}
        self._build_film()

    def tearDown(self):
        self.tmpdir.cleanup()

    def _post(self, url, data, **kwargs):
        return self.client.post(url, data=data, **kwargs)

    def _build_film(self):
        # prop 1 cup, prop 2 key
        self.client.post("/props", data={"name": "杯子", "states": "满, 半, 空"})
        self.client.post("/props", data={"name": "钥匙", "states": "有, 无"})
        self.client.post("/shots", data={"title": "桌前"})
        self.client.post(
            "/shots/1/takes",
            data={
                "label": "A",
                "prop_1_present": "on",
                "prop_1_entry": "满",
                "prop_1_exit": "半",
                "prop_2_present": "on",
                "prop_2_entry": "有",
                "prop_2_exit": "无",
            },
        )

    def baseline(self, take_id=1):
        data = self.client.get(f"/api/takes/{take_id}/snapshot").get_json()
        return {"label": data["label"], "props": data["props"]}

    def edit_form(self, baseline, **overrides):
        """Full form payload matching what the rendered form submits."""
        data = {"label": baseline["label"], "baseline": json.dumps(baseline, ensure_ascii=False)}
        for pid, item in baseline["props"].items():
            if item.get("present"):
                data[f"prop_{pid}_present"] = "on"
                data[f"prop_{pid}_entry"] = item["entry"]
                data[f"prop_{pid}_exit"] = item["exit"]
        data.update(overrides)
        return data

    def test_page_embeds_baseline_snapshot(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('name="baseline"', html)
        self.assertIn("base_prop_2_exit", html)
        self.assertIn("base_label", html)

    def test_stale_tab_cup_edit_keeps_saved_key_fix(self):
        opened = self.baseline()

        # Tab A corrects the key exit state and saves.
        response_a = self._post(
            "/takes/1/edit",
            self.edit_form(opened, prop_2_exit="有"),
            headers=self.json_headers,
        )
        self.assertEqual(response_a.status_code, 200)

        # Tab B is still the old form; user only changes the cup.
        response_b = self._post(
            "/takes/1/edit",
            self.edit_form(opened, prop_1_exit="空"),
            headers=self.json_headers,
        )
        self.assertEqual(response_b.status_code, 200, response_b.get_data(as_text=True))
        props = response_b.get_json()["snapshot"]["props"]
        self.assertEqual(props["1"], {"present": True, "entry": "满", "exit": "空"})
        # The key correction made elsewhere must survive the stale save.
        self.assertEqual(props["2"], {"present": True, "entry": "有", "exit": "有"})

        persisted = self.baseline()["props"]
        self.assertEqual(persisted["2"]["exit"], "有")
        self.assertEqual(persisted["1"]["exit"], "空")

    def test_conflicting_key_change_rejects_entire_save(self):
        opened = self.baseline()
        self._post(
            "/takes/1/edit",
            self.edit_form(opened, prop_2_exit="有"),
            headers=self.json_headers,
        )
        # This stale page also rewrites the key, to a different value.
        response = self._post(
            "/takes/1/edit",
            self.edit_form(opened, prop_2_entry="无"),
            headers=self.json_headers,
        )
        self.assertEqual(response.status_code, 409)
        body = response.get_json()
        self.assertTrue(body["conflict"])
        self.assertEqual(len(body["conflicts"]), 1)
        self.assertIn("钥匙", body["conflicts"][0]["item"])
        # Current saved value is reported for refresh.
        self.assertEqual(body["current"]["props"]["2"]["exit"], "有")
        # Nothing from the rejected submission landed.
        current = self.baseline()["props"]["2"]
        self.assertEqual(current["entry"], "有")
        self.assertEqual(current["exit"], "有")

    def test_form_conflict_lists_items_in_html(self):
        opened = self.baseline()
        self._post("/takes/1/edit", self.edit_form(opened, prop_2_exit="有"))
        response = self._post(
            "/takes/1/edit",
            self.edit_form(opened, prop_2_entry="无"),
            follow_redirects=True,
        )
        html = response.get_data(as_text=True)
        self.assertIn("整次提交已退回", html)
        self.assertIn("钥匙", html)
        self.assertIn("冲突", html)

    def test_same_value_change_saves(self):
        opened = self.baseline()
        self._post(
            "/takes/1/edit",
            self.edit_form(opened, prop_2_exit="有"),
            headers=self.json_headers,
        )
        response = self._post(
            "/takes/1/edit",
            self.edit_form(opened, prop_2_exit="有"),
            headers=self.json_headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["ok"])

    def test_uncheck_vs_state_edit_conflicts_as_one_item(self):
        opened = self.baseline()
        # A unchecks the key entirely.
        unchecked = self.edit_form(opened)
        unchecked.pop("prop_2_present")
        response = self._post("/takes/1/edit", unchecked, headers=self.json_headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertFalse(
            response.get_json()["snapshot"]["props"]["2"].get("present", False)
        )
        # B's stale form keeps it checked but changes the exit state: same
        # grouped item, different value -> conflict, whole save rejected.
        response = self._post(
            "/takes/1/edit",
            self.edit_form(opened, prop_2_exit="有"),
            headers=self.json_headers,
        )
        self.assertEqual(response.status_code, 409)
        conflicts = response.get_json()["conflicts"]
        self.assertEqual(len(conflicts), 1)
        self.assertIn("钥匙", conflicts[0]["item"])
        # The key stays absent as A saved it.
        current = self.baseline()["props"]["2"]
        self.assertFalse(current.get("present", False))

    def test_both_uncheck_to_same_absent_value_saves(self):
        opened = self.baseline()
        unchecked_a = self.edit_form(opened)
        unchecked_a.pop("prop_2_present")
        self._post("/takes/1/edit", unchecked_a, headers=self.json_headers)

        unchecked_b = self.edit_form(opened)
        unchecked_b.pop("prop_2_present")
        response = self._post(
            "/takes/1/edit", unchecked_b, headers=self.json_headers
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertFalse(
            response.get_json()["snapshot"]["props"]["2"].get("present", False)
        )

    def test_nested_json_body_merges(self):
        opened = self.baseline()
        body = {
            "label": opened["label"],
            "baseline": opened,
            "props": {
                "1": {"present": True, "entry": "满", "exit": "空"},
                "2": {"present": True, "entry": "有", "exit": "无"},
            },
        }
        response = self.client.post(
            "/takes/1/edit", json=body, headers={"Accept": "application/json"}
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(
            response.get_json()["snapshot"]["props"]["1"]["exit"], "空"
        )

    def test_label_and_prop_are_independent_items(self):
        opened = self.baseline()
        # Someone renames the take.
        self._post(
            "/takes/1/edit",
            self.edit_form(opened, label="A-改"),
            headers=self.json_headers,
        )
        # Stale page changes only the key; old label in form must not revert.
        response = self._post(
            "/takes/1/edit",
            self.edit_form(opened, prop_1_exit="空"),
            headers=self.json_headers,
        )
        self.assertEqual(response.status_code, 200)
        snap = response.get_json()["snapshot"]
        self.assertEqual(snap["label"], "A-改")
        self.assertEqual(snap["props"]["1"]["exit"], "空")

    def test_rejected_save_is_atomic(self):
        opened = self.baseline()
        # Rename label elsewhere first.
        self._post(
            "/takes/1/edit",
            self.edit_form(opened, label="别人起的名"),
            headers=self.json_headers,
        )
        # Stale submit changes BOTH label (conflicting) and cup.
        response = self._post(
            "/takes/1/edit",
            self.edit_form(opened, label="我起的名", prop_1_exit="空"),
            headers=self.json_headers,
        )
        self.assertEqual(response.status_code, 409)
        current = self.baseline()
        self.assertEqual(current["label"], "别人起的名")
        # Cup change must also be rolled back ("整次退回").
        self.assertEqual(current["props"]["1"]["exit"], "半")

    def test_structured_base_fields_are_recognized(self):
        # A client that renders base_* hidden fields but no JSON baseline.
        response = self.client.post(
            "/takes/1/edit",
            data={
                "label": "A",
                "base_label": "A",
                "base_prop_1_present": "on",
                "base_prop_1_entry": "满",
                "base_prop_1_exit": "半",
                "base_prop_2_present": "on",
                "base_prop_2_entry": "有",
                "base_prop_2_exit": "无",
                # change cup only
                "prop_1_present": "on",
                "prop_1_entry": "满",
                "prop_1_exit": "空",
                "prop_2_present": "on",
                "prop_2_entry": "有",
                "prop_2_exit": "无",
            },
            headers=self.json_headers,
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["snapshot"]["props"]["1"]["exit"], "空")

    def test_legacy_post_without_baseline_still_overwrites(self):
        # Existing plain-form clients keep working.
        response = self.client.post(
            "/takes/1/edit",
            data={
                "label": "新名",
                "prop_1_present": "on",
                "prop_1_entry": "满",
                "prop_1_exit": "空",
            },
            headers=self.json_headers,
        )
        self.assertEqual(response.status_code, 200)
        snap = response.get_json()["snapshot"]
        self.assertEqual(snap["label"], "新名")
        self.assertNotIn("2", {k: v for k, v in snap["props"].items() if v.get("present")})

    def test_analysis_recomputed_from_merged_take(self):
        # Keep only the cup, then append a downstream take matching 半 -> 空.
        self.client.post("/props/2/delete")
        self.client.post("/shots", data={"title": "特写"})  # shot id 2
        self.client.post(
            "/shots/2/takes",
            data={"label": "C", "prop_1_present": "on",
                  "prop_1_entry": "半", "prop_1_exit": "空"},
        )
        report = json.loads(self.client.get("/api/analysis").data)
        self.assertTrue(report["valid"])
        self.assertEqual([item["take_id"] for item in report["selection"]], [1, 2])

        opened = self.baseline(1)
        # Merge an exit change: shot 1 now leaves the cup at 空, so the
        # downstream take entering 半 can no longer match.
        response = self._post(
            "/takes/1/edit",
            self.edit_form(opened, prop_1_exit="空"),
            headers=self.json_headers,
        )
        self.assertEqual(response.status_code, 200)
        analysis = response.get_json()["analysis"]
        self.assertFalse(analysis["valid"])
        self.assertEqual(analysis["failing_shot_id"], 2)
        report = json.loads(self.client.get("/api/analysis").data)
        self.assertFalse(report["valid"])
        self.assertEqual(report["failing_shot_id"], 2)


class ConcurrencyTests(unittest.TestCase):
    """Simulate simultaneous submits against a file-backed SQLite DB."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "race.db")
        self.app = create_app(
            {"TESTING": True, "DATABASE_PATH": self.db_path, "SECRET_KEY": "race"}
        )
        self.app.test_client().post(
            "/props", data={"name": "道具", "states": "s0,s1,s2,s3"}
        )
        self.app.test_client().post("/shots", data={"title": "s"})
        self.app.test_client().post(
            "/shots/1/takes",
            data={"label": "base", "prop_1_present": "on",
                  "prop_1_entry": "s0", "prop_1_exit": "s1"},
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def _baseline(self, client):
        data = client.get("/api/takes/1/snapshot").get_json()
        return {"label": data["label"], "props": data["props"]}

    def test_unique_label_races_exactly_one_wins(self):
        n = 8
        barrier = threading.Barrier(n)
        results = []
        lock = threading.Lock()
        baseline = self._baseline(self.app.test_client())
        base_json = json.dumps(baseline, ensure_ascii=False)

        def worker(i):
            client = self.app.test_client()
            barrier.wait()
            response = client.post(
                "/takes/1/edit?format=json",
                data={
                    "label": f"L{i}",
                    "baseline": base_json,
                    "prop_1_present": "on",
                    "prop_1_entry": "s0",
                    "prop_1_exit": "s1",
                },
            )
            with lock:
                results.append((i, response.status_code))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive(), "worker timed out")

        statuses = [status for _, status in results]
        self.assertEqual(statuses.count(200), 1, results)
        self.assertEqual(statuses.count(409), n - 1, results)
        current = self._baseline(self.app.test_client())
        winner = next(i for i, status in results if status == 200)
        self.assertEqual(current["label"], f"L{winner}")

    def test_identical_value_races_all_save(self):
        n = 6
        barrier = threading.Barrier(n)
        statuses = []
        lock = threading.Lock()
        baseline = self._baseline(self.app.test_client())
        base_json = json.dumps(baseline, ensure_ascii=False)

        def worker():
            client = self.app.test_client()
            barrier.wait()
            response = client.post(
                "/takes/1/edit",
                data={
                    "label": "same",
                    "baseline": base_json,
                    "prop_1_present": "on",
                    "prop_1_entry": "s0",
                    "prop_1_exit": "s2",
                },
                headers={"Accept": "application/json"},
            )
            with lock:
                statuses.append(response.status_code)

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(statuses, [200] * n, statuses)
        current = self._baseline(self.app.test_client())
        self.assertEqual(current["label"], "same")
        self.assertEqual(current["props"]["1"]["exit"], "s2")

    def test_mixed_label_and_prop_race_is_atomic(self):
        n = 6
        barrier = threading.Barrier(n)
        results = []
        lock = threading.Lock()
        baseline = self._baseline(self.app.test_client())
        base_json = json.dumps(baseline, ensure_ascii=False)

        def worker(i):
            client = self.app.test_client()
            barrier.wait()
            response = client.post(
                "/takes/1/edit?format=json",
                data={
                    "label": f"N{i}",
                    "baseline": base_json,
                    "prop_1_present": "on",
                    "prop_1_entry": "s0",
                    "prop_1_exit": f"s{i % 3 + 1}",
                },
            )
            with lock:
                results.append((i, response.status_code))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        winners = [i for i, status in results if status == 200]
        self.assertEqual(len(winners), 1, results)
        winner = winners[0]
        current = self._baseline(self.app.test_client())
        # Label and prop of the single committed transaction stay consistent.
        self.assertEqual(current["label"], f"N{winner}")
        self.assertEqual(current["props"]["1"]["exit"], f"s{winner % 3 + 1}")


if __name__ == "__main__":
    unittest.main()
