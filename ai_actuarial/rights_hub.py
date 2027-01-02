"""Authoritative, versioned project decisions for opted-in source components."""

from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime

from psycopg2.extras import Json

from . import content_hub, rights
from .rights_capture import PDF_METHOD, digest, inspect_bytes
from .rights_schema import initialize


class RightsPending(RuntimeError):
    def __init__(self, action, target, reason, *, language=None, evidence=None):
        self.action, self.target, self.reason = action, target, reason
        self.language = language
        self.evidence = evidence
        super().__init__(f"rights_review: {target}/{action}: {reason}")


def _entry(cursor, url):
    cursor.execute("SELECT to_regclass('rights_entries')")
    if not cursor.fetchone()[0]:
        return None
    cursor.execute("SELECT entry FROM rights_entries WHERE url=%s", (url,))
    row = cursor.fetchone()
    return row[0] if row else None


def _event(cursor, url, row=None, target=None):
    cursor.execute(
        "INSERT INTO rights_events SELECT COALESCE(MAX(revision),0)+1,%s,%s,%s,%s FROM rights_events",
        (
            url,
            row["evidence"]["evidence_version"] if row else None,
            row["sha256"] if row else None,
            target,
        ),
    )


def _lineage(cursor, entry):
    """The registered terms apply even if an intermediate observation is stale."""
    subjects, terms = set(), set()
    pending = [entry]
    while pending:
        current = pending.pop()
        subjects.update(
            [current["source_id"], current["native_id"], current["url"], *current["parents"]]
        )
        for url in current["terms"]:
            if url not in terms and url != entry["url"]:
                terms.add(url)
                if parent := _entry(cursor, url):
                    pending.append(parent)
    return list(subjects | terms), list(terms)


def _controls(cursor, entry, request):
    subjects, terms = _lineage(cursor, entry)
    scope = {
        **request,
        "source_id": entry["source_id"],
        "component": entry["component"],
        "source_language": entry["source_language"],
    }
    cursor.execute(
        "SELECT c.kind,c.revision,r.revision FROM rights_controls c "
        "LEFT JOIN rights_controls r ON r.release_of=c.revision WHERE c.subject=ANY(%s) "
        "AND c.release_of IS NULL AND (c.scope - 'valid_until') <@ %s::jsonb "
        "AND (c.scope->>'valid_until' IS NULL OR (c.scope->>'valid_until')::timestamptz > clock_timestamp())",
        (subjects, Json(scope)),
    )
    active, period = [], 0
    for kind, _, release in cursor.fetchall():
        if release:
            period = max(period, release)
        else:
            active.append(kind)
    if terms:
        # Incomplete checks can add a known prohibition, but cannot clear an earlier one.
        cursor.execute(
            "SELECT 1 FROM rights_evidence e WHERE e.url=ANY(%s) "
            "AND e.payload->'scope'->'prohibited_actions' ? %s AND NOT EXISTS ("
            "SELECT 1 FROM rights_evidence newer WHERE newer.url=e.url AND newer.revision>e.revision "
            "AND newer.payload->'evidence'->>'finding' IN ('found','not_found')) LIMIT 1",
            (terms, request["action"]),
        )
        if cursor.fetchone():
            active.append("explicit_deny")
    return active, period


def _latest(cursor, url, sha=None):
    cursor.execute(
        "SELECT payload FROM rights_evidence WHERE url=%s AND (%s IS NULL OR sha256=%s) "
        "ORDER BY revision DESC LIMIT 1",
        (url, sha, sha),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def _parents(cursor, entry, seen=()):
    return {
        url: fact
        for url in entry["terms"]
        if url not in seen
        and (fact := _latest(cursor, url))
        and _current(cursor, _entry(cursor, url), fact, (*seen, entry["url"]))
    }


def _current(cursor, entry, row, seen=()):
    scope = row["scope"]
    return (
        row["evidence"]["skill_version"] == entry["skill_version"]
        and row["evidence"]["source_version"] == row["sha256"]
        and scope["scope_ref"]
        == digest({key: value for key, value in scope.items() if key != "scope_ref"})
        and scope["access_ref"] == entry["access_ref"]
        and scope["native_id"] == entry["native_id"]
        and ("page:1" not in scope["locations"] or scope["method"] == PDF_METHOD)
        and scope["final_url"] == entry.get("final_url", entry["url"])
        and scope.get("expected_pages") == entry.get("expected_pages")
        and set(scope["terms"]) == set(entry["terms"])
        and scope["terms"]
        == {
            key: value["evidence"]["evidence_version"]
            for key, value in _parents(cursor, entry, seen).items()
        }
    )


def _permitted(entry, wanted, now):
    if wanted["purpose"] == "access" and wanted["action"] not in entry["access"]:
        return False
    return any(
        grant.get("basis_ref")
        and grant.get("target") == wanted["target"]
        and (
            grant.get("base_url") is None
            and wanted.get("base_url") is None
            or (
                bool(wanted.get("base_url"))
                and isinstance(grant.get("base_url"), str)
                and grant["base_url"].rstrip("/") == wanted["base_url"].rstrip("/")
            )
        )
        and grant.get("language") == wanted["language"]
        and grant.get("audience") == wanted["audience"]
        and wanted["action"] in grant.get("actions", [])
        and ("valid_until" not in grant or now < datetime.fromisoformat(grant["valid_until"]))
        for grant in entry.get("channels", [])
    )


def _lock(cursor, schema):
    cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (f"rights:{schema}",))


def _read_action(entry):
    return "read_page" if entry["component"] == "article-page" else "fetch_file"


def check_redirect(origin, destination):
    if origin and (
        not destination
        or any(origin[key] != destination[key] for key in ("source_id", "native_id", "component"))
    ):
        raise RightsPending(_read_action(origin), "local", "unregistered redirect")


def _can_acquire(cursor, entry, actions, *, sha=None):
    current = _latest(cursor, entry["url"], sha)
    for action in actions:
        wanted = rights.request(action, "local", entry["source_language"])
        if sha or current:
            wanted["source_version"] = sha or current["sha256"]
        controls, _ = _controls(cursor, entry, wanted)
        if current and action in current["scope"].get("prohibited_actions", []):
            controls.append("explicit_deny")
        if not rights.first_access(
            action in entry["access"] and bool(entry["access_ref"]), controls
        )["execute"]:
            raise RightsPending(action, "local", "entry scope or effective restriction")


def _inspect(cursor, entry, raw, *, recheck=False):
    from hashlib import sha256

    sha = sha256(raw).hexdigest()
    prior = _latest(cursor, entry["url"], sha)
    if prior and not recheck and _current(cursor, entry, prior):
        return prior
    row = inspect_bytes(entry, raw, _parents(cursor, entry))
    cursor.execute(
        "INSERT INTO rights_evidence(evidence_version,url,sha256,payload) VALUES(%s,%s,%s,%s)",
        (row["evidence"]["evidence_version"], entry["url"], sha, Json(row)),
    )
    _event(cursor, entry["url"], row)
    return row


def capture(cursor, schema, url, source, raw, markdown):
    """Inside the normal raw ingest transaction, before saving or extracting any dates."""
    from hashlib import sha256

    entry = _entry(cursor, url)
    if not entry:
        return
    _lock(cursor, schema)
    entry = _entry(cursor, url)
    if source != entry["source_id"]:
        raise RightsPending("save", "local", "source mismatch")
    _can_acquire(
        cursor,
        entry,
        [_read_action(entry), "save"],
        sha=sha256(raw).hexdigest(),
    )
    row = _inspect(cursor, entry, raw)
    if "save" in row["scope"]["prohibited_actions"]:
        # The new evidence is the only permitted durable result of this capture.
        return RightsPending(
            "save",
            "local",
            "original prohibits saving",
            evidence={
                "component": entry["component"],
                "source_version": row["sha256"],
                "evidence_version": row["evidence"]["evidence_version"],
                "scope_ref": row["scope"]["scope_ref"],
            },
        )
    if markdown is not None:
        _require(cursor, [(url, row["sha256"])], ["convert"], "local", entry["source_language"])


def require_derivative(cursor, schema, version_id, identity=None, *, catalog_target=None):
    """Bind the preview and each Hub write to the stored original, not a supplied URL."""
    cursor.execute(
        "SELECT url_value_json,raw_sha256 FROM content_versions WHERE content_version_id=%s",
        (version_id,),
    )
    row = cursor.fetchone()
    if not row:
        raise ValueError("unknown derivative original")
    url, sha = content_hub._load_json(row[0]), row[1]
    if identity and (url, sha) != (identity["url"], identity["raw_sha256"]):
        raise ValueError("derivative original identity mismatch")
    if not _entry(cursor, url):
        return False
    _lock(cursor, schema)
    inputs = [(url, sha)]
    actions = ["title", "create_summary"]
    if catalog_target is None:
        entry = _entry(cursor, url)
        _require(cursor, inputs, ["convert"], "local", entry["source_language"])
    else:
        actions.append("infer")
    for language in ("zh", "en"):
        _require(cursor, inputs, actions, catalog_target or "local", language)
    return True


class Hub:
    def __init__(self, database_url=None, schema=None):
        self.database_url = database_url
        self.schema = content_hub._validate_schema(schema or content_hub.HUB_SCHEMA)
        self.registered = None
        self._connection = None

    def start_run(self):
        """Freeze only the rollout membership for this run, never controls or grants."""
        with closing(self.connect()) as connection, connection.cursor() as cursor:
            content_hub._set_search_path(cursor, self.schema)
            cursor.execute("SELECT to_regclass('rights_entries')")
            if cursor.fetchone()[0]:
                cursor.execute("SELECT url FROM rights_entries")
                self.registered = {url for (url,) in cursor.fetchall()}
            else:
                self.registered = set()
        return self

    def connect(self):
        return content_hub._connect(self.database_url)

    @contextmanager
    def for_article(self, url):
        """Reuse the socket only. Each check commits and releases its lock before work starts."""
        if self.registered is not None and url not in self.registered:
            yield None
            return
        with closing(self.connect()) as connection:
            session = Hub(self.database_url, self.schema)
            session._connection = connection
            yield session

    @contextmanager
    def transaction(self, connection=None):
        connection = connection or self._connection
        with nullcontext(connection) if connection else closing(self.connect()) as conn:
            with conn, conn.cursor() as cursor:
                content_hub._set_search_path(cursor, self.schema)
                _lock(cursor, self.schema)
                yield cursor

    def register(self, entry):
        """Install an exact operator-approved scope; changing channels cannot remove a stop."""
        for key in (
            "source_id",
            "native_id",
            "source_language",
            "component",
            "url",
            "skill_version",
            "access_ref",
        ):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise ValueError(f"missing rights entry {key}")
        if not all(
            isinstance(entry.get(key), list) for key in ("parents", "terms", "channels", "access")
        ):
            raise ValueError("missing rights entry scope")
        if any(
            not isinstance(key, str) or not key.strip()
            for key in [*entry["parents"], *entry["terms"]]
        ):
            raise ValueError("unidentified parent or terms")
        if any(action not in {"read_page", "fetch_file", "save"} for action in entry["access"]):
            raise ValueError("unknown first-access action")
        if "expected_pages" in entry and (
            type(entry["expected_pages"]) is not int or entry["expected_pages"] < 1
        ):
            raise ValueError("invalid page count")
        for grant in entry["channels"]:
            if (
                not isinstance(grant, dict)
                or not isinstance(grant.get("actions"), list)
                or not all(
                    isinstance(grant.get(k), str) and grant[k].strip()
                    for k in ("audience", "language", "target", "basis_ref")
                )
                or not set(grant["actions"]) <= rights.ACTIONS.keys()
                or (
                    "base_url" in grant
                    and (not isinstance(grant["base_url"], str) or not grant["base_url"].strip())
                )
                or (
                    "valid_until" in grant
                    and (
                        not isinstance(grant["valid_until"], str)
                        or not rights.FORMATS.conforms(grant["valid_until"], "date-time")
                    )
                )
            ):
                raise ValueError("incomplete channel approval")
        if entry["source_id"] == "arxiv":
            import re

            paper = re.fullmatch(
                r"https://arxiv\.org/(abs|pdf|html)/((?:[a-zA-Z.-]+/\d{7}|\d{4}\.\d{4,5})v[1-9]\d*)(?:\.pdf)?",
                entry["url"],
            )
            if not paper:
                raise ValueError("arXiv requires an explicit official version")
            if paper[1] != "abs" and f"https://arxiv.org/abs/{paper[2]}" not in entry["terms"]:
                raise ValueError("arXiv original requires its version-specific declaration page")
        with self.transaction() as cursor:
            initialize(cursor, "hub")
            prior = _entry(cursor, entry["url"])
            if prior == entry:
                return
            if prior and (
                any(
                    prior[key] != entry[key]
                    for key in ("source_id", "native_id", "source_language", "component")
                )
                or not set(prior["parents"]) <= set(entry["parents"])
                or not set(prior["terms"]) <= set(entry["terms"])
            ):
                raise ValueError("registered rights identity cannot be rebound")
            cursor.execute(
                "INSERT INTO rights_entries VALUES(%s,%s) ON CONFLICT(url) DO UPDATE SET entry=EXCLUDED.entry",
                (entry["url"], Json(entry)),
            )
            _event(cursor, entry["url"])
        self.registered = None

    def entry(self, url):
        if self.registered is not None and url not in self.registered:
            return None
        with self.transaction() as cursor:
            return _entry(cursor, url)

    def has_entries(self, urls):
        """Read live enrollment for an operation at a lagging site, outside a collection run."""
        with closing(self.connect()) as connection, connection.cursor() as cursor:
            content_hub._set_search_path(cursor, self.schema)
            cursor.execute("SELECT to_regclass('rights_entries')")
            if not cursor.fetchone()[0]:
                return False
            cursor.execute("SELECT 1 FROM rights_entries WHERE url=ANY(%s) LIMIT 1", (urls,))
            return cursor.fetchone() is not None

    def acquire(self, url, *actions, discover=False, sha=None):
        if self.registered is None:
            self.start_run()
        if self.registered is not None and url not in self.registered:
            return None
        with self.transaction() as cursor:
            entry = _entry(cursor, url)
            if entry:
                if discover:
                    actions = (_read_action(entry), *actions)
                _can_acquire(cursor, entry, actions, sha=sha)
            return entry

    def inspect(self, url, raw, *, recheck=False):
        with self.transaction() as cursor:
            entry = _entry(cursor, url)
            if not entry:
                raise ValueError("inspection needs an approved entry")
            _can_acquire(cursor, entry, [_read_action(entry)])
            return _inspect(cursor, entry, raw, recheck=recheck)

    def before_save(self, url, raw, source=None):
        if self.registered is not None and url not in self.registered:
            return
        with self.transaction() as cursor:
            entry = _entry(cursor, url)
            if not entry:
                return
            refusal = capture(cursor, self.schema, url, source or entry["source_id"], raw, None)
        if refusal:
            raise refusal

    def existing(self, url, sha):
        with self.transaction() as cursor:
            row = _latest(cursor, url, sha)
            return row if row and _current(cursor, _entry(cursor, url), row) else None

    def stop(self, subject, kind, basis_ref, scope=None):
        if (
            not subject
            or not basis_ref
            or kind not in {"withdrawal", "explicit_deny", "manual_hold", "recheck"}
        ):
            raise ValueError("a stop needs a stable subject, kind and basis")
        if set(scope or {}) - set(rights.request("title", "local", "zh")):
            raise ValueError("invalid stop scope")
        with self.transaction() as cursor:
            initialize(cursor, "hub")
            cursor.execute(
                "INSERT INTO rights_controls(subject,scope,kind,basis_ref) VALUES(%s,%s,%s,%s) RETURNING revision",
                (subject, Json(scope or {}), kind, basis_ref),
            )
            revision = cursor.fetchone()[0]
            self._notify(cursor, subject, scope or {})
            return revision

    def release(self, revision, subject, scope, reviewer, authority, new_basis):
        if (
            not all(isinstance(v, str) and v.strip() for v in (reviewer, authority, new_basis))
            or reviewer == rights.ENGINE
        ):
            raise ValueError("explicit restoration requires operator authorization and a new basis")
        with self.transaction() as cursor:
            cursor.execute(
                "INSERT INTO rights_controls(subject,scope,kind,basis_ref,release_of,reviewer_ref,authority_ref) "
                "SELECT subject,scope,'release',%s,revision,%s,%s FROM rights_controls WHERE revision=%s "
                "AND subject=%s AND scope=%s AND kind<>'release' AND basis_ref<>%s RETURNING revision",
                (new_basis, reviewer, authority, revision, subject, Json(scope), new_basis),
            )
            if not cursor.fetchone():
                raise ValueError("release does not match the original stop")
            self._notify(cursor, subject, scope)

    @staticmethod
    def _notify(cursor, subject, scope):
        cursor.execute("SELECT entry FROM rights_entries")
        for (entry,) in cursor.fetchall():
            if subject in _lineage(cursor, entry)[0]:
                _event(cursor, entry["url"], target=scope.get("target"))

    def review(self, url, sha, review, *, conditions=None, supersedes=None):
        """Map a pre-existing independent approval with all its original scope and conditions."""
        with self.transaction() as cursor:
            row = _latest(cursor, url, sha)
            ev = row["evidence"]
            rights.validate(
                {"contract_version": "1.0.0", "evidence": ev, "rights_review": [review]}
            )
            wanted = {key: review[key] for key in rights.request("title", "local", "zh")}
            if (
                review["evidence_version"] != ev["evidence_version"]
                or review["project"] != rights.PROJECT
                or review["reviewer_ref"] == rights.ENGINE
                or review["rule_version"] == rights.RULE
                or rights._instant(review["reviewed_at"]) > datetime.now(UTC)
            ):
                raise ValueError("not an independent approval on this exact component")
            entry = _entry(cursor, url)
            active, period = _controls(cursor, entry, {**wanted, "source_version": sha})
            if active and review["decision"] in {"allow", "conditional"}:
                raise ValueError("active restriction")
            if supersedes:
                cursor.execute(
                    "SELECT 1 FROM rights_decisions WHERE decision_ref=%s AND request=%s "
                    "AND evidence_version=%s AND payload->'review'->>'decision'<>'deny'",
                    (supersedes, Json(wanted), ev["evidence_version"]),
                )
                if not cursor.fetchone():
                    raise ValueError("replacement must match an active non-deny")
            item = {
                "origin": "independent",
                "binding": rights.binding(ev),
                "review": review,
                "conditions": conditions or {},
            }
            if review["decision"] == "deny":
                restriction = {
                    **wanted,
                    **{
                        key: ev[key]
                        for key in ("source_id", "component", "source_language", "source_version")
                    },
                }
                if review.get("valid_until"):
                    restriction["valid_until"] = review["valid_until"]
                cursor.execute(
                    "INSERT INTO rights_controls(subject,scope,kind,basis_ref) VALUES(%s,%s,'explicit_deny',%s)",
                    (entry["native_id"], Json(restriction), review["basis_ref"]),
                )
                self._notify(cursor, entry["native_id"], wanted)
            return _save(cursor, item, wanted, period, supersedes)

    def decide(self, inputs, wanted, *, connection=None, declared=None):
        with self.transaction(connection) as cursor:
            return _decide(cursor, inputs, wanted, declared)

    def revision(self):
        with self.transaction() as cursor:
            cursor.execute("SELECT COALESCE(MAX(revision),0) FROM rights_events")
            return cursor.fetchone()[0]

    def weekly_inputs(self, bundle):
        members = bundle["members"]
        if not any(self.entry(member["url"]) for member in members):
            return []
        with self.transaction() as cursor:
            cursor.execute(
                "SELECT DISTINCT url,sha256 FROM rights_evidence WHERE url=ANY(%s)",
                ([member["url"] for member in members],),
            )
            return frozen_inputs(bundle["snapshot"], members, cursor.fetchall())

    def require(
        self,
        inputs,
        actions,
        target="local",
        language="zh",
        *,
        audience="internal",
        anchor=None,
        evidence_versions=None,
        base_url=None,
    ):
        with self.transaction() as cursor:
            if anchor is not None:
                cursor.execute("SELECT COALESCE(MAX(revision),0) FROM rights_events")
                if cursor.fetchone()[0] != anchor:
                    raise RightsPending(actions[0], target, "site controls need readback")
                if evidence_versions is not None and evidence_versions != [
                    (_latest(cursor, url, sha) or {}).get("evidence", {}).get("evidence_version")
                    for url, sha in inputs
                ]:
                    raise RightsPending(actions[0], target, "site evidence mismatch")
            return _require(cursor, inputs, actions, target, language, audience, base_url=base_url)


def frozen_inputs(snapshot, members, versions):
    """Bind a frozen weekly guide to its original versions, never to today's URLs alone."""
    from .publication_date_site import weekly_original_fingerprint

    frozen = (snapshot.get("metadata") or {}).get("weekly_original_dates_v1") or {}
    by_key = {(url, weekly_original_fingerprint(sha)): sha for url, sha in versions if sha}
    inputs = []
    for member in members:
        url = member["url"]
        original = frozen.get(url) or {}
        sha = by_key.get((url, original.get("original_fingerprint")))
        if (
            not sha
            or not member.get("first_seen")
            or original.get("snapshot_first_seen") != member["first_seen"]
        ):
            raise RightsPending("create_analysis", "weekly", "missing frozen original")
        inputs.append((url, sha))
    return inputs


def _save(cursor, item, wanted, period, supersedes=None):
    ref = digest(
        [
            item["binding"],
            wanted,
            item["review"]["rule_version"],
            period,
            item if item["origin"] == "independent" else None,
        ]
    )
    cursor.execute(
        "INSERT INTO rights_decisions VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(decision_ref) DO NOTHING",
        (ref, item["binding"]["evidence_version"], Json(wanted), period, Json(item), supersedes),
    )
    return ref


def _decide(cursor, inputs, wanted, declared=None, *, base_url=None):
    records, entries, periods = [], [], []
    now = datetime.now(UTC)
    for url, sha in inputs:
        entry = _entry(cursor, url)
        row = _latest(cursor, url, sha) if entry and sha else None
        if not row:
            return {"execute": False, "result": "pending", "input_components": []}
        entries.append(entry)
        controls, period = _controls(cursor, entry, {**wanted, "source_version": sha})
        if wanted["action"] in row["scope"].get("prohibited_actions", []):
            controls.append("explicit_deny")
        periods.append(period)
        cursor.execute(
            "SELECT decision_ref,payload FROM rights_decisions d WHERE evidence_version=%s AND request=%s AND period=%s "
            "AND NOT EXISTS(SELECT 1 FROM rights_decisions s WHERE s.supersedes=d.decision_ref)",
            (row["evidence"]["evidence_version"], Json(wanted), period),
        )
        reviews = [{**item, "decision_ref": ref} for ref, item in cursor.fetchall()]
        records.append(
            {
                **row,
                "current": _current(cursor, entry, row),
                "automatic": entry.get("automatic") is True,
                "controls": controls,
                "reviews": reviews,
                "conditions": {
                    k: v for item in reviews for k, v in item.get("conditions", {}).items()
                },
            }
        )
    actual = [rights.binding(record["evidence"]) for record in records]
    rule = rights.policy() if any(row["automatic"] for row in records) else None
    verdict = rights.evaluate(
        records,
        actual if declared is None else declared,
        wanted,
        now,
        rule,
        lambda: all(_permitted(entry, {**wanted, "base_url": base_url}, now) for entry in entries),
    )
    inputs_log = []
    for item, period in zip(verdict["decisions"], periods):
        ref = item.get("decision_ref") or _save(cursor, item, wanted, period)
        inputs_log.append({**item["binding"], "decision_ref": ref})
    if verdict["execute"]:
        task = {**wanted, "service_ref": digest(base_url.rstrip("/"))} if base_url else wanted
        cursor.execute(
            "INSERT INTO rights_tasks(task_ref,request,input_components) VALUES(%s,%s,%s) "
            "ON CONFLICT(task_ref) DO NOTHING",
            (digest([task, inputs_log]), Json(task), Json(inputs_log)),
        )
    return {
        "result": verdict["result"],
        "execute": verdict["execute"],
        "input_components": inputs_log,
    }


def _require(cursor, inputs, actions, target, language, audience="internal", *, base_url=None):
    if not inputs:
        raise RightsPending(actions[0], target, "missing inputs")
    decisions = []
    for action in actions:
        verdict = _decide(
            cursor, inputs, rights.request(action, target, language, audience), base_url=base_url
        )
        if not verdict["execute"]:
            reason = verdict["result"]
            observation = (
                _latest(cursor, *inputs[0])
                if len(inputs) == 1 and _entry(cursor, inputs[0][0])
                else None
            )
            evidence = None
            if observation:
                evidence = {
                    "evidence_version": observation["evidence"]["evidence_version"],
                    "scope_ref": observation["evidence"]["scope_ref"],
                    "component": observation["evidence"]["component"],
                    "locations": {
                        key: state
                        for key, state in observation["scope"]["locations"].items()
                        if state != "complete"
                    },
                }
            raise RightsPending(
                action,
                target,
                "channel" if reason == "allow" else reason,
                language=language,
                evidence=evidence,
            )
        decisions.extend(verdict["input_components"])
    return decisions


def projection_page(after, *, database_url=None, schema=None, limit=100, target=None):
    with Hub(database_url, schema).transaction() as cursor:
        cursor.execute("SELECT to_regclass('rights_events')")
        if not cursor.fetchone()[0]:
            return []
        cursor.execute(
            "SELECT revision,url,sha256,evidence_version,target FROM rights_events "
            "WHERE revision>%s ORDER BY revision LIMIT %s",
            (after, limit),
        )
        return [
            dict(
                revision=revision,
                **(
                    {"url_key": digest(url), "sha256": sha, "evidence_version": version}
                    if destination is None or destination == target
                    else {}
                ),
            )
            for revision, url, sha, version, destination in cursor.fetchall()
        ]
