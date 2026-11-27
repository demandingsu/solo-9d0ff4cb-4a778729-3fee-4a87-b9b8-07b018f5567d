"""Flask web app for assembling a prop-continuity cut.

Run: `flask --app app run` or via `docker compose up`.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from typing import Any

from flask import (
    Flask,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from continuity import Model, Prop, Shot, Take, analyze
from merge import (
    LABEL_KEY,
    MISSING,
    describe_item,
    describe_value,
    merge_snapshots,
    prop_item_to_fields,
    prop_key,
    snapshot_from_take,
)

DATABASE_PATH = os.environ.get("DATABASE_PATH", os.path.join("instance", "film.db"))
MAX_PROPS = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS props (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    states TEXT NOT NULL,
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS shots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS takes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shot_id INTEGER NOT NULL REFERENCES shots(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    position INTEGER NOT NULL,
    locked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS take_props (
    take_id INTEGER NOT NULL REFERENCES takes(id) ON DELETE CASCADE,
    prop_id INTEGER NOT NULL REFERENCES props(id) ON DELETE CASCADE,
    entry_state TEXT NOT NULL,
    exit_state TEXT NOT NULL,
    PRIMARY KEY (take_id, prop_id)
);
"""

DEMO_PROP = ("杯子", ["满", "半", "空"])
DEMO_SHOTS = ["开场：桌面", "空镜：窗外", "特写：收回杯子"]
# (shot index, label, [(entry, exit), ...]) — the cup appears in shots 1 and 3
# only, so its shot-3 entry must match its shot-1 exit across the gap.
DEMO_TAKES = [
    (0, "A 满→半", [("满", "半")]),
    (0, "B 满→空", [("满", "空")]),
    (1, "A 窗外空镜", []),
    (1, "B 窗外空镜", []),
    (2, "A 半→空", [("半", "空")]),
    (2, "B 满→半", [("满", "半")]),
]


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "props-continuity-dev-key"),
        DATABASE_PATH=DATABASE_PATH,
    )
    if test_config:
        app.config.update(test_config)

    def db_path() -> str:
        path = app.config["DATABASE_PATH"]
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        return path

    def get_db() -> sqlite3.Connection:
        if "db" not in g:
            conn = sqlite3.connect(db_path(), isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            g.db = conn
        return g.db

    @app.teardown_appcontext
    def close_db(exception=None):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    @contextmanager
    def transaction():
        """Explicit transaction that works with isolation_level=None."""
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def init_db() -> None:
        conn = sqlite3.connect(db_path())
        try:
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def load_model(conn: sqlite3.Connection) -> Model:
        prop_rows = conn.execute(
            "SELECT id, name, states FROM props ORDER BY position, id"
        ).fetchall()
        props = [
            Prop(id=row["id"], name=row["name"], states=tuple(json.loads(row["states"])))
            for row in prop_rows
        ]
        shot_rows = conn.execute(
            "SELECT id, title FROM shots ORDER BY position, id"
        ).fetchall()
        shots: list[Shot] = []
        for shot_row in shot_rows:
            take_rows = conn.execute(
                "SELECT id, label, position, locked FROM takes "
                "WHERE shot_id = ? ORDER BY position, id",
                (shot_row["id"],),
            ).fetchall()
            takes = []
            for take_row in take_rows:
                presence_rows = conn.execute(
                    "SELECT prop_id, entry_state, exit_state FROM take_props "
                    "WHERE take_id = ?",
                    (take_row["id"],),
                ).fetchall()
                presence = {
                    row["prop_id"]: (row["entry_state"], row["exit_state"])
                    for row in presence_rows
                }
                takes.append(
                    Take(
                        id=take_row["id"],
                        label=take_row["label"],
                        position=take_row["position"],
                        locked=bool(take_row["locked"]),
                        presence=presence,
                    )
                )
            shots.append(
                Shot(
                    id=shot_row["id"],
                    title=shot_row["title"],
                    position=len(shots),
                    takes=takes,
                )
            )
        return Model(props=props, shots=shots)

    def next_position(conn: sqlite3.Connection, table: str, where: str = "", args=()):
        clause = f"WHERE {where}" if where else ""
        row = conn.execute(
            f"SELECT COALESCE(MAX(position), 0) + 1 AS next FROM {table} {clause}",
            args,
        ).fetchone()
        return row["next"]

    def renumber(conn: sqlite3.Connection, table: str, ids: list[int]) -> None:
        for position, item_id in enumerate(ids, start=1):
            conn.execute(
                f"UPDATE {table} SET position = ? WHERE id = ?", (position, item_id)
            )

    def form_presence(props: list[Prop], form) -> list[tuple[int, str, str]]:
        """Read per-prop appearance fields; raise ValueError on bad input."""
        rows = []
        for prop in props:
            if form.get(f"prop_{prop.id}_present") != "on":
                continue
            entry = form.get(f"prop_{prop.id}_entry", "")
            exit_state = form.get(f"prop_{prop.id}_exit", "")
            if entry not in prop.states or exit_state not in prop.states:
                raise ValueError(f"「{prop.name}」的入镜/离镜状态无效。")
            rows.append((prop.id, entry, exit_state))
        return rows

    def write_presence(conn, take_id: int, pairs: list[tuple[int, str, str]]) -> None:
        conn.execute("DELETE FROM take_props WHERE take_id = ?", (take_id,))
        for prop_id, entry, exit_state in pairs:
            conn.execute(
                "INSERT INTO take_props (take_id, prop_id, entry_state, exit_state) "
                "VALUES (?, ?, ?, ?)",
                (take_id, prop_id, entry, exit_state),
            )

    # ------------------------------------------------------------------
    # Optimistic three-way merge for take edits
    # ------------------------------------------------------------------

    JSON_BASELINE_FIELDS = (
        "baseline",
        "baseline_json",
        "base_snapshot",
        "base_state",
        "snapshot",
        "base",
        "original",
        "initial",
        "initial_state",
        "before",
        "old",
    )
    BASE_MARKERS = (
        "baseline",
        "original",
        "initial",
        "before",
        "orig",
        "base",
        "old",
    )
    TRUE_TOKENS = {"on", "true", "1", "yes", "checked", "y", "t"}
    FALSE_TOKENS = {"off", "false", "0", "no", "", "unchecked", "n", "f"}

    def truthy(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).strip().lower() in TRUE_TOKENS

    def baseline_view_object(take: Take, props: list[Prop]) -> dict:
        """JSON-able snapshot embedded in the edit form as its open-time base."""
        snapshot = snapshot_from_take(take, props)
        props_out: dict[str, dict] = {}
        for prop in props:
            item = snapshot[prop_key(prop.id)]
            if item[0] == "present":
                props_out[str(prop.id)] = {
                    "present": True,
                    "entry": item[1],
                    "exit": item[2],
                }
            else:
                # An untouched browser form submits the first option of both
                # selects even while the checkbox is clear; record the same
                # values so a no-op submit compares equal field by field.
                first = prop.states[0] if prop.states else ""
                props_out[str(prop.id)] = {
                    "present": False,
                    "entry": first,
                    "exit": first,
                }
        return {"label": take.label, "props": props_out}

    def flatten_json_body(body: Any) -> dict:
        """Accept nested JSON edit payloads and expose flat form-style keys."""
        flat: dict[str, Any] = {}
        if not isinstance(body, dict):
            return flat
        for key, value in body.items():
            if key in {"props", "presence", "presence_by_prop"} and isinstance(value, dict):
                for raw_pid, raw_value in value.items():
                    pid = str(raw_pid).removeprefix("prop_")
                    prefix = f"prop_{pid}"
                    if isinstance(raw_value, dict):
                        has_present_key = any(
                            k in raw_value
                            for k in ("present", "on", "checked")
                        )
                        present = raw_value.get(
                            "present",
                            raw_value.get("on", raw_value.get("checked", None)),
                        )
                        entry = raw_value.get(
                            "entry",
                            raw_value.get("entry_state", raw_value.get("in")),
                        )
                        exit_state = raw_value.get(
                            "exit",
                            raw_value.get("exit_state", raw_value.get("out")),
                        )
                        if present is not None:
                            flat[f"{prefix}_present"] = present
                        elif not has_present_key and (entry or exit_state):
                            # {"entry": ..., "exit": ...} implies on screen.
                            flat[f"{prefix}_present"] = True
                        if entry is not None:
                            flat[f"{prefix}_entry"] = entry
                        if exit_state is not None:
                            flat[f"{prefix}_exit"] = exit_state
                    elif isinstance(raw_value, (list, tuple)):
                        if len(raw_value) == 2 and all(
                            isinstance(v, str) for v in raw_value
                        ):
                            flat[f"{prefix}_present"] = True
                            flat[f"{prefix}_entry"] = raw_value[0]
                            flat[f"{prefix}_exit"] = raw_value[1]
                        elif raw_value and raw_value[0] in ("present", "absent"):
                            if raw_value[0] == "present":
                                flat[f"{prefix}_present"] = True
                                flat[f"{prefix}_entry"] = raw_value[1]
                                flat[f"{prefix}_exit"] = raw_value[2]
                            else:
                                flat[f"{prefix}_present"] = False
                        else:
                            flat[f"{prefix}_present"] = raw_value
                    else:
                        flat[f"{prefix}_present"] = raw_value
            else:
                flat[key] = value
        return flat

    def _normalize_prop_value(raw: Any) -> tuple | None:
        """Normalize one prop's baseline value to a canonical item tuple."""
        if raw is None:
            return None
        if isinstance(raw, (list, tuple)):
            if not raw:
                return None
            if raw[0] == "present":
                return ("present", raw[1] if len(raw) > 1 else None,
                        raw[2] if len(raw) > 2 else None)
            if raw[0] == "absent":
                return ("absent",)
            if len(raw) == 2 and all(isinstance(v, str) for v in raw):
                return ("present", raw[0], raw[1])
            return ("absent",) if not truthy(raw[0]) else None
        if isinstance(raw, dict):
            present = raw.get(
                "present", raw.get("on", raw.get("checked", raw.get("p", True)))
            )
            if not truthy(present):
                return ("absent",)
            entry = raw.get(
                "entry",
                raw.get("entry_state", raw.get("e", raw.get("in"))),
            )
            exit_state = raw.get(
                "exit",
                raw.get("exit_state", raw.get("x", raw.get("out"))),
            )
            return ("present", entry, exit_state)
        if isinstance(raw, bool):
            return ("present", None, None) if raw else ("absent",)
        if isinstance(raw, str):
            if raw.strip().lower() in FALSE_TOKENS or raw == "absent":
                return ("absent",)
            if raw.strip().lower() in TRUE_TOKENS or raw == "present":
                return ("present", None, None)
        return None

    def normalize_baseline_object(obj: Any, props: list[Prop]) -> dict | None:
        """Normalize a parsed JSON baseline object to canonical item keys."""
        if not isinstance(obj, dict):
            return None
        snap: dict = {}
        label = obj.get("label", obj.get("take_label", obj.get("name")))
        if isinstance(label, str):
            snap[LABEL_KEY] = label
        props_map = None
        for container in ("props", "presence", "presence_by_prop", "items", "take_props"):
            candidate = obj.get(container)
            if isinstance(candidate, dict):
                props_map = candidate
                break
        if props_map is not None:
            for raw_pid, raw_value in props_map.items():
                pid_text = str(raw_pid).removeprefix("prop_")
                if not pid_text.isdigit():
                    continue
                item = _normalize_prop_value(raw_value)
                if item is not None:
                    snap[prop_key(int(pid_text))] = item
        # Flat {"prop_1_entry": ..., "prop_1_present": ...} baseline objects.
        for prop in props:
            pid = prop.id
            present = obj.get(f"prop_{pid}_present")
            entry = obj.get(f"prop_{pid}_entry")
            exit_state = obj.get(f"prop_{pid}_exit")
            if present is None and entry is None and exit_state is None:
                continue
            if truthy(present) or (present is None and entry and exit_state):
                snap[prop_key(pid)] = ("present", entry, exit_state)
            else:
                snap[prop_key(pid)] = ("absent",)
        return snap or None

    def parse_structured_baseline(params, props: list[Prop]) -> dict | None:
        """Recognize ``base_label`` / ``base_prop_1_entry`` style fields."""
        keys = list(params.keys()) if hasattr(params, "keys") else []
        snap: dict = {}

        for key in keys:
            lowered = key.lower()
            if "label" in lowered and any(m in lowered for m in BASE_MARKERS):
                snap[LABEL_KEY] = params.get(key) or ""
                break

        for prop in props:
            pid = prop.id
            present_raw = entry_raw = exit_raw = None
            touched = False
            id_patterns = (
                re.compile(rf"prop[_\-]?{pid}(?:[_\-\.\]\[]|$)", re.IGNORECASE),
                re.compile(rf"(?:^|[_\-\.\[\]]){pid}(?:[_\-\.\]\[]|$)"),
            )
            for key in keys:
                lowered = key.lower()
                if not any(m in lowered for m in BASE_MARKERS):
                    continue
                if not any(p.search(lowered) for p in id_patterns):
                    continue
                touched = True
                if "entry" in lowered or re.search(r"[_\-\.\[\]]in$", lowered):
                    entry_raw = params.get(key)
                elif "exit" in lowered or "leave" in lowered or "out" in lowered \
                        or re.search(r"[_\-\.\[\]]x$", lowered):
                    exit_raw = params.get(key)
                elif "present" in lowered or "checked" in lowered \
                        or "visible" in lowered or re.search(r"[_\-\.\[\]]p$", lowered):
                    present_raw = params.get(key)
            if not touched:
                continue
            if present_raw is None and (entry_raw or exit_raw):
                present_raw = True
            if truthy(present_raw):
                snap[prop_key(pid)] = ("present", entry_raw, exit_raw)
            else:
                snap[prop_key(pid)] = ("absent",)
        return snap or None

    def extract_baseline(params, props: list[Prop], json_body: Any = None) -> dict | None:
        """Find and normalize the page-open snapshot; None means legacy write."""
        # A nested JSON payload may carry its baseline as an object directly.
        if isinstance(json_body, dict):
            for name in JSON_BASELINE_FIELDS:
                candidate = json_body.get(name)
                if isinstance(candidate, dict):
                    normalized = normalize_baseline_object(candidate, props)
                    if normalized:
                        return normalized
            if any(k in json_body for k in ("label", "props", "presence")) and \
                    "baseline" not in json_body and "base" not in json_body:
                # A bare snapshot body is its own baseline only when the
                # caller also sends changed values separately; do not guess.
                pass
        for name in JSON_BASELINE_FIELDS:
            raw = params.get(name)
            if raw is None or not isinstance(raw, str):
                continue
            try:
                obj = json.loads(raw)
            except (ValueError, TypeError):
                continue
            normalized = normalize_baseline_object(obj, props)
            if normalized:
                return normalized
        return parse_structured_baseline(params, props)

    def prop_snapshots_from_params(
        params, props: list[Prop], *, include_unrepresented: bool
    ) -> dict:
        """Read submitted prop items.

        With ``include_unrepresented`` every prop gets an item (unchecked ->
        absent), matching the legacy full-form overwrite.  Otherwise props
        whose fields are entirely missing from the payload are omitted so the
        merge can preserve them.
        """
        snap: dict = {}
        for prop in props:
            pid = prop.id
            prefix = f"prop_{pid}"
            present_raw = params.get(f"{prefix}_present")
            entry = params.get(f"{prefix}_entry")
            exit_state = params.get(f"{prefix}_exit")
            represented = any(
                field in params
                for field in (
                    f"{prefix}_present",
                    f"{prefix}_entry",
                    f"{prefix}_exit",
                    prefix,
                )
            )
            if not represented and not include_unrepresented:
                continue
            if truthy(present_raw):
                snap[prop_key(pid)] = ("present", entry or None, exit_state or None)
            else:
                snap[prop_key(pid)] = ("absent",)
        return snap

    def complete_partial_items(snapshot: dict, current: dict, props: list[Prop]) -> dict:
        """Fill state fields omitted by minimal/structured baseline clients."""
        result = dict(snapshot)
        for prop in props:
            key = prop_key(prop.id)
            item = result.get(key, MISSING)
            if item is MISSING or item is None:
                continue
            if item[0] == "present":
                entry = item[1]
                exit_state = item[2]
                current_item = current.get(key)
                fallback_entry = prop.states[0] if prop.states else None
                fallback_exit = prop.states[-1] if prop.states else fallback_entry
                if current_item and current_item[0] == "present":
                    fallback_entry = current_item[1] or fallback_entry
                    fallback_exit = current_item[2] or fallback_exit
                if not entry:
                    entry = fallback_entry
                if not exit_state:
                    exit_state = fallback_exit
                result[key] = ("present", entry, exit_state)
        return result

    def validate_merged_pairs(
        merged: dict, props: list[Prop]
    ) -> list[tuple[int, str, str]]:
        props_by_id = {prop.id: prop for prop in props}
        pairs: list[tuple[int, str, str]] = []
        for key, value in merged.items():
            if not (isinstance(key, tuple) and key and key[0] == "prop"):
                continue
            present, entry, exit_state = prop_item_to_fields(value)
            if not present:
                continue
            prop = props_by_id[key[1]]
            if entry not in prop.states or exit_state not in prop.states:
                raise ValueError(f"「{prop.name}」的入镜/离镜状态无效。")
            pairs.append((prop.id, entry, exit_state))
        pairs.sort(key=lambda pair: pair[0])
        return pairs

    def build_view(model: Model, report: dict) -> dict:
        report_by_id = {shot["shot_id"]: shot for shot in report["shots"]}
        shots_view = []
        for shot in model.shots:
            status = report_by_id[shot.id]
            takes_view = []
            for take in shot.takes:
                pairs = [
                    {
                        "prop_id": prop.id,
                        "prop": prop.name,
                        "entry": take.presence[prop.id][0],
                        "exit": take.presence[prop.id][1],
                    }
                    for prop in model.props
                    if prop.id in take.presence
                ]
                take_status = status["take_status"][take.id]
                baseline_object = baseline_view_object(take, model.props)
                takes_view.append(
                    {
                        "id": take.id,
                        "label": take.label,
                        "locked": take.locked,
                        "pairs": pairs,
                        "presence_by_prop": dict(take.presence),
                        "baseline": baseline_object,
                        "baseline_json": json.dumps(
                            baseline_object, ensure_ascii=False
                        ),
                        "viable": take_status["viable"],
                        "selected": take_status["selected"],
                    }
                )
            shots_view.append(
                {
                    "id": shot.id,
                    "title": shot.title,
                    "position": shot.position,
                    "locked_take_id": status["locked_take_id"],
                    "selected_take_id": status["selected_take_id"],
                    "failing": status["failing"],
                    "takes": takes_view,
                }
            )
        takes_by_id = {
            take.id: (shot, take)
            for shot in model.shots
            for take in shot.takes
        }
        selection_view = []
        for item in report["selection"]:
            shot, take = takes_by_id[item["take_id"]]
            selection_view.append(
                {
                    "shot_id": shot.id,
                    "shot_title": shot.title,
                    "take_id": take.id,
                    "take_label": take.label,
                }
            )
        return {
            "props": [
                {"id": prop.id, "name": prop.name, "states": list(prop.states)}
                for prop in model.props
            ],
            "shots": shots_view,
            "selection": selection_view,
            "report": report,
        }

    @app.route("/")
    def index():
        model = load_model(get_db())
        report = analyze(model)
        view = build_view(model, report)
        return render_template("index.html", max_props=MAX_PROPS, **view)

    @app.post("/props")
    def add_prop():
        name = (request.form.get("name") or "").strip()
        raw_states = (request.form.get("states") or "").strip()
        states = [s.strip() for s in raw_states.replace("，", ",").split(",")]
        states = [s for s in states if s]
        conn = get_db()
        count = conn.execute("SELECT COUNT(*) AS n FROM props").fetchone()["n"]
        if count >= MAX_PROPS:
            flash(f"最多只能跟踪 {MAX_PROPS} 件道具。", "error")
        elif not name:
            flash("道具名称不能为空。", "error")
        elif len(states) < 1:
            flash("至少需要一个状态。", "error")
        elif len(set(states)) != len(states):
            flash("道具状态不能重复。", "error")
        else:
            with transaction() as tx:
                position = next_position(tx, "props")
                tx.execute(
                    "INSERT INTO props (name, states, position) VALUES (?, ?, ?)",
                    (name, json.dumps(states, ensure_ascii=False), position),
                )
            flash(f"已添加道具「{name}」。", "ok")
        return redirect(url_for("index"))

    @app.post("/props/<int:prop_id>/delete")
    def delete_prop(prop_id: int):
        with transaction() as tx:
            tx.execute("DELETE FROM props WHERE id = ?", (prop_id,))
            ids = [
                row["id"]
                for row in tx.execute("SELECT id FROM props ORDER BY position, id")
            ]
            renumber(tx, "props", ids)
        flash("已删除道具，相关素材中的出镜记录一并清除。", "ok")
        return redirect(url_for("index"))

    @app.post("/shots")
    def add_shot():
        title = (request.form.get("title") or "").strip()
        if not title:
            flash("镜头标题不能为空。", "error")
            return redirect(url_for("index"))
        with transaction() as tx:
            position = next_position(tx, "shots")
            tx.execute(
                "INSERT INTO shots (title, position) VALUES (?, ?)", (title, position)
            )
        flash(f"已添加入片镜头「{title}」。", "ok")
        return redirect(url_for("index"))

    @app.post("/shots/<int:shot_id>/delete")
    def delete_shot(shot_id: int):
        with transaction() as tx:
            tx.execute("DELETE FROM shots WHERE id = ?", (shot_id,))
            ids = [
                row["id"]
                for row in tx.execute("SELECT id FROM shots ORDER BY position, id")
            ]
            renumber(tx, "shots", ids)
        flash("已删除镜头及其素材。", "ok")
        return redirect(url_for("index"))

    @app.post("/shots/<int:shot_id>/move")
    def move_shot(shot_id: int):
        direction = request.form.get("direction", "up")
        with transaction() as tx:
            ids = [
                row["id"]
                for row in tx.execute("SELECT id FROM shots ORDER BY position, id")
            ]
            if shot_id in ids:
                index = ids.index(shot_id)
                swap = index - 1 if direction == "up" else index + 1
                if 0 <= swap < len(ids):
                    ids[index], ids[swap] = ids[swap], ids[index]
                    renumber(tx, "shots", ids)
        return redirect(url_for("index"))

    @app.post("/shots/<int:shot_id>/takes")
    def add_take(shot_id: int):
        conn = get_db()
        model = load_model(conn)
        props = model.props
        shot = next((s for s in model.shots if s.id == shot_id), None)
        if shot is None:
            flash("镜头不存在。", "error")
            return redirect(url_for("index"))
        label = (request.form.get("label") or "").strip()
        if not label:
            label = f"条次 {len(shot.takes) + 1}"
        try:
            pairs = form_presence(props, request.form)
            with transaction() as tx:
                position = next_position(tx, "takes", "shot_id = ?", (shot_id,))
                cursor = tx.execute(
                    "INSERT INTO takes (shot_id, label, position, locked) "
                    "VALUES (?, ?, ?, 0)",
                    (shot_id, label, position),
                )
                write_presence(tx, cursor.lastrowid, pairs)
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            flash(f"已为「{shot.title}」添加素材「{label}」。", "ok")
        return redirect(url_for("index"))

    def wants_json_response() -> bool:
        accept = request.headers.get("Accept", "")
        return (
            request.is_json
            or request.args.get("format") == "json"
            or "application/json" in accept
        )

    def snapshot_client_object(snapshot: dict, props: list[Prop]) -> dict:
        props_out: dict[str, dict] = {}
        for prop in props:
            item = snapshot.get(prop_key(prop.id), ("absent",))
            if item and item[0] == "present":
                props_out[str(prop.id)] = {
                    "present": True,
                    "entry": item[1],
                    "exit": item[2],
                }
            else:
                props_out[str(prop.id)] = {"present": False}
        return {"label": snapshot.get(LABEL_KEY), "props": props_out}

    @app.get("/api/takes/<int:take_id>/snapshot")
    @app.get("/api/takes/<int:take_id>/baseline")
    def api_take_snapshot(take_id: int):
        """Page-open snapshot; also returned as an embeddable JSON string."""
        model = load_model(get_db())
        take = next(
            (t for shot in model.shots for t in shot.takes if t.id == take_id), None
        )
        if take is None:
            return jsonify({"ok": False, "error": "条次不存在。"}), 404
        obj = baseline_view_object(take, model.props)
        return jsonify(
            {
                "ok": True,
                "take_id": take_id,
                **obj,
                "baseline": json.dumps(obj, ensure_ascii=False),
            }
        )

    @app.post("/takes/<int:take_id>/edit")
    def edit_take(take_id: int):
        wants_json = wants_json_response()
        json_body = request.get_json(silent=True) if request.is_json else None
        if isinstance(json_body, dict):
            params = flatten_json_body(json_body)
        else:
            params = request.form

        outcome: dict[str, Any] = {"kind": "error"}
        try:
            # BEGIN IMMEDIATE serializes concurrent saves. Every read used by
            # the merge happens inside the transaction, so a second simultaneous
            # submit sees the first submitter's committed values.
            with transaction() as tx:
                model = load_model(tx)
                props = model.props
                props_by_id = {prop.id: prop for prop in props}
                take = next(
                    (t for shot in model.shots for t in shot.takes if t.id == take_id),
                    None,
                )
                if take is None:
                    outcome = {"kind": "not_found"}
                else:
                    current = snapshot_from_take(take, props)
                    base = extract_baseline(params, props, json_body)

                    raw_label = str(params.get("label") or "").strip()
                    if raw_label:
                        our_label = raw_label
                    elif base is not None and LABEL_KEY in base:
                        our_label = base[LABEL_KEY]
                    else:
                        # Blank label keeps the currently saved name.
                        our_label = current[LABEL_KEY]

                    ours: dict[Any, Any] = {LABEL_KEY: our_label}
                    ours.update(
                        prop_snapshots_from_params(
                            params,
                            props,
                            include_unrepresented=base is None,
                        )
                    )

                    if base is None:
                        # No page-open snapshot supplied (old client / plain
                        # API call): preserve the historical full-overwrite.
                        merged = ours
                        conflicts: list[dict] = []
                    else:
                        base = complete_partial_items(base, current, props)
                        ours = complete_partial_items(ours, current, props)
                        merged, conflicts = merge_snapshots(base, ours, current)

                    if conflicts:
                        outcome = {
                            "kind": "conflict",
                            "conflicts": conflicts,
                            "base": base,
                            "ours": ours,
                            "current": current,
                            "props_by_id": props_by_id,
                        }
                    else:
                        pairs = validate_merged_pairs(merged, props)
                        label_to_save = merged.get(LABEL_KEY) or current[LABEL_KEY]
                        tx.execute(
                            "UPDATE takes SET label = ? WHERE id = ?",
                            (label_to_save, take_id),
                        )
                        write_presence(tx, take_id, pairs)
                        report = analyze(load_model(tx))
                        outcome = {
                            "kind": "saved",
                            "label": label_to_save,
                            "merged": merged,
                            "props": props,
                            "report": report,
                        }
        except ValueError as exc:
            if wants_json:
                return jsonify({"ok": False, "error": str(exc)}), 400
            flash(str(exc), "error")
            return redirect(url_for("index"))
        except sqlite3.OperationalError as exc:
            # busy_timeout elapsed under heavy write contention.
            if "locked" in str(exc).lower():
                message = "当前保存的人较多，数据库暂时繁忙，请重试。"
                if wants_json:
                    return jsonify({"ok": False, "error": message, "retryable": True}), 503
                flash(message, "error")
                return redirect(url_for("index"))
            raise

        if outcome["kind"] == "not_found":
            message = "条次不存在，可能已被删除。"
            if wants_json:
                return jsonify({"ok": False, "error": message}), 404
            flash(message, "error")
            return redirect(url_for("index"))

        if outcome["kind"] == "conflict":
            props_by_id = outcome["props_by_id"]
            lines = [
                "保存冲突：整次提交已退回，本次没有写入任何改动。",
                "以下项目本页与人都做了修改且内容不一致：",
            ]
            conflicts_json = []
            for index, conflict in enumerate(outcome["conflicts"], start=1):
                key = conflict["key"]
                name = describe_item(key, props_by_id)
                base_text = describe_value(key, conflict["base"], props_by_id)
                ours_text = describe_value(key, conflict["ours"], props_by_id)
                current_text = describe_value(key, conflict["current"], props_by_id)
                lines.append(
                    f"{index}. {name}——打开时{base_text}；本页提交{ours_text}；"
                    f"别人刚保存为{current_text}。"
                )
                conflicts_json.append(
                    {
                        "item": name,
                        "key": list(key) if isinstance(key, tuple) else key,
                        "base": base_text,
                        "submitted": ours_text,
                        "current": current_text,
                    }
                )
            lines.append("请刷新页面取得最新场记后，再改冲突的项目。")
            message = "\n".join(lines)
            if wants_json:
                return (
                    jsonify(
                        {
                            "ok": False,
                            "conflict": True,
                            "error": message,
                            "conflicts": conflicts_json,
                            "current": snapshot_client_object(
                                outcome["current"], list(props_by_id.values())
                            ),
                        }
                    ),
                    409,
                )
            flash(message, "error")
            return redirect(url_for("index"))

        label = outcome["label"]
        if wants_json:
            return jsonify(
                {
                    "ok": True,
                    "take_id": take_id,
                    "label": label,
                    "snapshot": snapshot_client_object(
                        outcome["merged"], outcome["props"]
                    ),
                    "analysis": outcome["report"],
                }
            )
        flash(f"已按合并后的场记更新素材「{label}」，全片选片与可用条次已重算。", "ok")
        return redirect(url_for("index"))

    @app.post("/takes/<int:take_id>/delete")
    def delete_take(take_id: int):
        with transaction() as tx:
            row = tx.execute(
                "SELECT shot_id FROM takes WHERE id = ?", (take_id,)
            ).fetchone()
            if row:
                tx.execute("DELETE FROM takes WHERE id = ?", (take_id,))
                ids = [
                    r["id"]
                    for r in tx.execute(
                        "SELECT id FROM takes WHERE shot_id = ? ORDER BY position, id",
                        (row["shot_id"],),
                    )
                ]
                renumber(tx, "takes", ids)
        flash("已删除素材条次。", "ok")
        return redirect(url_for("index"))

    @app.post("/takes/<int:take_id>/toggle-lock")
    def toggle_lock(take_id: int):
        conn = get_db()
        row = conn.execute("SELECT locked FROM takes WHERE id = ?", (take_id,)).fetchone()
        if row is None:
            flash("条次不存在。", "error")
            return redirect(url_for("index"))

        if not row["locked"]:
            # Validate the candidate lock before committing. If the new lock
            # leaves the film unsolvable, roll back so the previous locks and
            # candidate lists remain exactly as they were.
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("UPDATE takes SET locked = 1 WHERE id = ?", (take_id,))
                report = analyze(load_model(conn))
                if report["valid"]:
                    conn.execute("COMMIT")
                    flash("已锁定条次，全片候选已更新。", "ok")
                else:
                    conn.execute("ROLLBACK")
                    reason = f"原因：{report['reason']}" if report["reason"] else ""
                    flash(
                        "该条次无法锁定：锁定后全片无解，原锁定与候选保持不变。" + reason,
                        "error",
                    )
            except Exception:
                conn.execute("ROLLBACK")
                raise
        else:
            with transaction() as tx:
                tx.execute("UPDATE takes SET locked = 0 WHERE id = ?", (take_id,))
            flash("已解锁条次，全片候选已更新。", "ok")
        return redirect(url_for("index"))

    @app.get("/api/analysis")
    def api_analysis():
        return jsonify(analyze(load_model(get_db())))

    @app.post("/demo")
    def load_demo():
        with transaction() as tx:
            tx.execute("DELETE FROM take_props")
            tx.execute("DELETE FROM takes")
            tx.execute("DELETE FROM shots")
            tx.execute("DELETE FROM props")
            tx.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('props','shots','takes')"
            )
            tx.execute(
                "INSERT INTO props (name, states, position) VALUES (?, ?, 1)",
                (DEMO_PROP[0], json.dumps(DEMO_PROP[1], ensure_ascii=False)),
            )
            prop_id = tx.execute(
                "SELECT id FROM props WHERE name = ?", (DEMO_PROP[0],)
            ).fetchone()["id"]
            for position, title in enumerate(DEMO_SHOTS, start=1):
                tx.execute(
                    "INSERT INTO shots (title, position) VALUES (?, ?)",
                    (title, position),
                )
            shot_ids = [
                row["id"] for row in tx.execute("SELECT id FROM shots ORDER BY position")
            ]
            counters: dict[int, int] = {}
            for shot_index, label, pairs in DEMO_TAKES:
                counters[shot_index] = counters.get(shot_index, 0) + 1
                cursor = tx.execute(
                    "INSERT INTO takes (shot_id, label, position, locked) "
                    "VALUES (?, ?, ?, 0)",
                    (shot_ids[shot_index], label, counters[shot_index]),
                )
                for entry, exit_state in pairs:
                    tx.execute(
                        "INSERT INTO take_props "
                        "(take_id, prop_id, entry_state, exit_state) VALUES (?, ?, ?, ?)",
                        (cursor.lastrowid, prop_id, entry, exit_state),
                    )
        flash("已载入示例影片：杯子隔一个镜头后再次入画。", "ok")
        return redirect(url_for("index"))

    @app.post("/reset")
    def reset():
        with transaction() as tx:
            tx.execute("DELETE FROM take_props")
            tx.execute("DELETE FROM takes")
            tx.execute("DELETE FROM shots")
            tx.execute("DELETE FROM props")
            tx.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('props','shots','takes')"
            )
        flash("已清空全部数据。", "ok")
        return redirect(url_for("index"))

    with app.app_context():
        init_db()

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
