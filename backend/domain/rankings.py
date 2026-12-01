"""Learn evaluator reliability, rank the slate and pin it to the ballot revision."""
from collections import Counter
from hashlib import sha256
from itertools import combinations
import json

from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb

from core.errors import DomainError
from core.jobs import enqueue
from domain.rehearsals import rehearsal, working
from domain.scores import Ref


class AnchorForm(BaseModel):
    code: Ref
    evaluator_code: Ref
    expected: list[Ref] = Field(min_length=2, max_length=10)
    observed: list[Ref] = Field(min_length=2, max_length=10)
    source_rehearsal: Ref | None = None
    independent: bool = False


class ProvenanceForm(BaseModel):
    source_rehearsal: Ref | None = None
    independent: bool = False


def provenance_of(form) -> str:
    if form.independent and form.source_rehearsal is not None:
        raise DomainError(422, "An independent calibration cannot cite a rehearsal source")
    if form.independent:
        return "independent"
    return "confirmed" if form.source_rehearsal is not None else "pending"


def anchor(conn, form, actor):
    if len(form.expected) != len(set(form.expected)) or len(set(form.observed)) != len(form.observed) or set(form.expected) != set(form.observed):
        raise DomainError(422, "Anchor must contain two complete rankings of the same distinct parts")
    provenance = provenance_of(form)
    if form.source_rehearsal is not None:
        rehearsal(conn, form.source_rehearsal)
    return conn.execute(
        "INSERT INTO evaluator_anchors(code,evaluator_code,expected,observed,source_rehearsal,provenance,"
        "provenance_by,provenance_at) VALUES (%s,%s,%s,%s,%s,%s,%s,now()) RETURNING *",
        (form.code, form.evaluator_code, form.expected, form.observed,
         form.source_rehearsal, provenance, actor),
    ).fetchone()


def correct_provenance(conn, code, form, actor):
    found = conn.execute("SELECT 1 FROM evaluator_anchors WHERE code=%s FOR UPDATE", (code,)).fetchone()
    if found is None:
        raise DomainError(404, "Calibration anchor not found")
    provenance = provenance_of(form)
    if form.source_rehearsal is not None:
        rehearsal(conn, form.source_rehearsal)
    return conn.execute(
        "UPDATE evaluator_anchors SET source_rehearsal=%s,provenance=%s,provenance_by=%s,provenance_at=now() "
        "WHERE code=%s RETURNING *",
        (form.source_rehearsal, provenance, actor, code),
    ).fetchone()


def registered(conn):
    return conn.execute("SELECT * FROM evaluator_anchors ORDER BY code").fetchall()


def aggregate(ballots, anchors, rehearsal_code):
    used, review = [], {}
    for entry in anchors:
        slot = review.setdefault(entry["evaluator_code"], {"used": [], "excluded": []})
        if entry["source_rehearsal"] == rehearsal_code:
            slot["excluded"].append({"code": entry["code"], "reason": "current_rehearsal",
                                     "source_rehearsal": entry["source_rehearsal"]})
        elif entry["provenance"] == "pending":
            slot["excluded"].append({"code": entry["code"], "reason": "provenance_pending",
                                     "source_rehearsal": entry["source_rehearsal"]})
        else:
            slot["used"].append(entry["code"])
            used.append(entry)
    totals, victories = Counter(), Counter()
    for entry in used:
        lookup = {code: i for i, code in enumerate(entry["observed"])}
        evaluator = entry["evaluator_code"]
        for earlier, later in combinations(entry["expected"], 2):
            totals[evaluator] += 1
            victories[evaluator] += lookup[earlier] < lookup[later]
    ranks = Counter()
    reliability = {}
    for item in ballots:
        voter = item["evaluator_code"]
        review.setdefault(voter, {"used": [], "excluded": []})
        accuracy = (victories[voter] + 1) / (totals[voter] + 2)
        reliability[voter] = accuracy
        weight = .25 + .75 * accuracy
        for index, code in enumerate(item["ranking"]):
            ranks[code] += weight * (len(item["ranking"]) - index - 1)
    return {"ranked": [{"code": key, "borda": value} for key, value in
                       sorted(ranks.items(), key=lambda item: (-item[1], item[0]))],
            "reliability": reliability, "ballot_count": len(ballots),
            "anchor_count": len(used), "excluded_anchor_count": len(anchors) - len(used),
            "anchor_review": {name: review[name] for name in sorted(review)}}


def result(conn, code, ref):
    row = conn.execute("SELECT * FROM rehearsal_rankings WHERE rehearsal_code=%s AND id=%s", (code, ref)).fetchone()
    if row is None:
        raise DomainError(404, "Ranking snapshot not found for this rehearsal")
    return row


def queue(conn, code):
    group = working(conn, code)
    votes = conn.execute(
        "SELECT evaluator_code,ranking FROM rehearsal_ballots WHERE rehearsal_code=%s ORDER BY evaluator_code",
        (code,)).fetchall()
    anchors = conn.execute(
        "SELECT code,evaluator_code,expected,observed,source_rehearsal,provenance "
        "FROM evaluator_anchors ORDER BY code").fetchall()
    payload = {"code": code, "revision": group["ballot_revision"], "ballots": votes, "anchors": anchors}
    return enqueue(conn, "rank_arrangements", payload)


def calculate(conn, payload):
    group = working(conn, payload["code"])
    if group["ballot_revision"] != payload["revision"]:
        raise DomainError(409, "The expected ballot revision changed during the request")
    votes = payload["ballots"]
    if len(votes) < 2:
        raise DomainError(409, "Two independent listening ballots are required")
    anchors = payload["anchors"]
    digest = sha256(json.dumps([votes, anchors], sort_keys=True).encode()).hexdigest()
    return conn.execute(
        "INSERT INTO rehearsal_rankings(rehearsal_code,ballot_revision,result,training_digest) "
        "VALUES (%s,%s,%s,%s) RETURNING *",
        (payload["code"], payload["revision"], Jsonb(aggregate(votes, anchors, payload["code"])), digest),
    ).fetchone()
