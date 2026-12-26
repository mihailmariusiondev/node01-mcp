"""Skill search, listing and loading for hosts without SEP-2640 skills/list.

claude.ai and ChatGPT give custom connectors no skill catalogue, so a model only finds
skills through tools. Retire search_skills/load_skill once FastMCP ships skills/list
(PrefectHQ/fastmcp#5016, #5057) and both web hosts consume it
(https://modelcontextprotocol.io/extensions/client-matrix).
Skills carry no category, so `node01-skills classify` (run after skill updates, and started in the
background by any search or listing that finds a skill unfiled or changed; never awaited on the
request path) has Jev file each into the configured taxonomy and caches the result. search_skills
then runs TypeSafe's hierarchical-classification beam search
(https://docs.typesafe.ai/cookbooks/hierarchical_classification): categories first, then the
skills of the top few, ranked by the geometric mean of the edge probabilities. BM25 stays
alongside as an independent second ranking.
"""

from __future__ import annotations

import asyncio
import contextlib
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unicodedata

from fastmcp.server.providers.skills._common import parse_frontmatter
from fastmcp.server.transforms.search.bm25 import _BM25Index
from typesafe_sdk import Choice, Noul, RetryPolicy, TypeSafeAPIError, TypeSafeClient, TypeSafeError

from node01_mcp.runtime import config, environment, xdg_dir

SKILL_FILE = "SKILL.md"
TEXT_MATCHES = 5
BEAM = 3  # category paths kept, and skills returned
MAX_CHOICES = 255  # API limit per Choice
MIN_SCORE = 0.05
INLINE_SCORE = 0.8  # geometric mean, so it needs both edges high
INLINE_SEPARATION = 2  # top/second: near 1 is ambiguous (confidence docs)
SEPARATION_CAP = 1000  # top/second blows up as the runner-up nears zero
EPSILON = 1e-9
MIN_CALL_SECONDS = 1.0  # not worth starting the second request with less than this left
CLASSIFIER_VERSION = 2  # bump when the classification prompt or logic changes
CLASSIFY_WORKERS = 6  # ~4k tokens per request: far under 80 requests and 100k tokens per second
CLASSIFY_BUDGET = 60.0  # retry budget per classification request
GUARD_TOKENS = 60_000  # 64k per request; the top categories ride in call 2, the lead twice
QUESTION_TOKENS = 30_000  # 32k cover the state plus the longest question
CHARS_PER_TOKEN = 3
CATEGORY_CACHE = xdg_dir("XDG_DATA_HOME", ".local/share") / "skill-categories.json"
CATEGORY_LOCK = CATEGORY_CACHE.with_suffix(".lock")
REFILE_PAUSE = 600  # seconds between background refiles, so a skill that keeps failing is not retried per request
OTHER = "other"
UNCLASSIFIED = "unclassified"
NO_SKILL = "no_skill"
NONE_OF = "none_of_these"
MAX_FILE_BYTES = 100_000
BINARY_SNIFF = 8192
NUL = b"\x00"
PYCACHE = "__pycache__"
ERROR = "error"
CATEGORY = "category"
NEEDS = "needs_skill"
ROUTER_SCORE = 0.7
USAGE = "usage: node01-skills search <request> | list [category|all] | classify | load <name> [file]\n"
WHICH = "which::"
REVERSED = "::reversed"
ASK_WHICH = (
    "Which of these skills should be loaded to handle the request in `request`? "
    f"Answer {NONE_OF} if none of them does what is asked."
)


def catalog(roots: list[str]) -> dict[str, dict[str, Any]]:
    """Keyed by directory name, which is what `npx skills` and the harnesses use; the frontmatter
    name is kept as an alias for `load` (they differ for hook-development, "Hook Development").
    First root wins on duplicates, as with the harness skill directories. Every skill is served:
    what a harness shows its own model (Claude's skillOverrides) is that harness's business."""
    skills: dict[str, dict[str, Any]] = {}
    for root in roots:
        for path in sorted(Path(root).glob(f"*/{SKILL_FILE}")):
            meta, _ = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
            description = " ".join(str(meta.get("description", "")).split())
            skills.setdefault(
                path.parent.name,
                {
                    "dir": path.parent,
                    "description": description,
                    "alias": str(meta.get("name", "")),
                },
            )
    return skills


def plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def keyword_ranked(query: str, skills: dict[str, dict[str, Any]], top_k: int) -> list[str]:
    names = list(skills)
    index = _BM25Index()
    index.build([plain(f"{n} {n.replace('-', ' ')} {skills[n]['description']}") for n in names])
    return [names[i] for i in index.query(plain(query), top_k)]


def text_matches(query: str, skills: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    return [entry(n, skills) for n in keyword_ranked(query, skills, TEXT_MATCHES)]


def entry(name: str, skills: dict[str, dict[str, Any]]) -> dict[str, str]:
    return {"name": name, "description": skills[name]["description"]}


def taxonomy(settings: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {
        **dict(sorted(settings["categories"].items())),
        OTHER: {
            "what": "Anything that fits none of the other categories.",
            "not_for": "Anything that clearly fits another category.",
        },
    }


def stamp(settings: dict[str, Any]) -> str:
    """Everything besides the description that changes a skill's category."""
    return json.dumps([CLASSIFIER_VERSION, settings["model"], taxonomy(settings)])


def digest(description: str, stamped: str) -> str:
    return hashlib.sha256(f"{stamped}\0{description}".encode()).hexdigest()[:16]


def read_cache() -> dict[str, dict[str, Any]]:
    """Whatever valid entries the file holds; a damaged file reads as empty."""
    try:
        data = json.loads(CATEGORY_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {n: e for n, e in data.items() if isinstance(n, str) and isinstance(e, dict)}


def write_cache(cached: dict[str, dict[str, Any]]) -> None:
    """Atomic: a private temp file in the same directory, then rename over the cache."""
    with tempfile.NamedTemporaryFile(
        "w", dir=CATEGORY_CACHE.parent, suffix=".tmp", delete=False, encoding="utf-8"
    ) as tmp:
        json.dump(cached, tmp, ensure_ascii=False)
    os.replace(tmp.name, CATEGORY_CACHE)


def filed_from(
    cached: dict[str, dict[str, Any]], skills: dict[str, dict[str, Any]], known: dict[str, Any]
) -> dict[str, list[str]]:
    """Categories per skill; entries of the wrong shape or with an unknown category are skipped."""
    filed: dict[str, list[str]] = {}
    for name, found in cached.items():
        category, also = found.get("category"), found.get("also")
        if name not in skills or not isinstance(category, str) or category not in known:
            continue
        extra = [c for c in also if isinstance(c, str)] if isinstance(also, list) else []
        filed[name] = [c for c in dict.fromkeys([category, *extra]) if c in known]
    return filed


def filing(skills: dict[str, dict[str, Any]], settings: dict[str, Any]) -> dict[str, list[str]]:
    """Categories per skill from the cache. An edited skill keeps its last categories until
    `classify` redoes it."""
    return filed_from(read_cache(), skills, taxonomy(settings))


def memberships(filed: dict[str, list[str]]) -> dict[str, list[str]]:
    members: dict[str, list[str]] = {}
    for name, categories in filed.items():
        for category in categories:
            members.setdefault(category, []).append(name)
    return members


CLIENTS: dict[tuple[str, str], TypeSafeClient] = {}
CLIENTS_LOCK = threading.Lock()  # the classify workers all ask for the client at once


def client(settings: dict[str, Any]) -> TypeSafeClient | None:
    """One pooled client per key and model (new ones cost a TLS handshake)."""
    key = environment({"env_names": [settings["key_name"]]}).get(settings["key_name"])
    if not key:
        return None
    with CLIENTS_LOCK:
        try:
            if (key, settings["model"]) not in CLIENTS:
                CLIENTS[key, settings["model"]] = TypeSafeClient(
                    api_key=key, model=settings["model"]
                )
        except TypeSafeError:  # the SDK rejects a malformed key at creation
            return None
        return CLIENTS[key, settings["model"]]


def close_clients() -> int:
    with CLIENTS_LOCK:
        closed = len(CLIENTS)
        while CLIENTS:
            CLIENTS.popitem()[1].close()
    return closed


def pair(key: str, instructions: str, criteria: dict[str, Any]) -> dict[str, Choice]:
    """The same Choice twice, options reversed: jev-1.13 leans to the first option."""
    return {
        key: Choice(instructions=instructions, criteria=criteria),
        key + REVERSED: Choice(
            instructions=instructions, criteria=dict(reversed(criteria.items()))
        ),
    }


def blend(response: Any, key: str) -> tuple[dict[str, float], list[str]]:
    """Average of both orders, and the top option of each."""
    forward, backward = response.choices[key], response.choices[key + REVERSED]
    mean = {o: (p + backward.probabilities[o]) / 2 for o, p in forward.probabilities.items()}
    return mean, [forward.choice, backward.choice]


def tokens(*parts: Any) -> float:
    """Rough size of a request payload; the API takes 64k tokens per request."""
    return len(json.dumps(parts, ensure_ascii=False, default=str)) / CHARS_PER_TOKEN


def file_skill(name: str, skill: dict[str, Any], settings: dict[str, Any]) -> tuple[str, list[str]]:
    """One request per skill: the state is only the skill the questions are about."""
    jev_client = client(settings)
    if jev_client is None:
        raise TypeSafeError("no usable API key")
    response = jev_client.system_one(
        {"skill": {"name": name, "description": skill["description"]}},
        pair(CATEGORY, "Which category does the skill in `skill` belong to?", taxonomy(settings)),
        timeout=CLASSIFY_BUDGET,
        retry=RetryPolicy(timeout=CLASSIFY_BUDGET),
    )
    mean, tops = blend(response, CATEGORY)
    best = max(mean, key=mean.__getitem__)
    return best, [t for t in dict.fromkeys(tops) if t != best]  # a split skill is filed twice


def category_tokens(names: list[str], skills: dict[str, dict[str, Any]]) -> float:
    """Option text of one category as one Choice question: names plus descriptions."""
    return sum(len(n) + len(skills[n]["description"]) for n in names) / CHARS_PER_TOKEN


def problems_in(
    skills: dict[str, dict[str, Any]], filed: dict[str, list[str]], taxonomy_size: int
) -> list[str]:
    """Size limits the search relies on; any hit stops the new cache from being published."""
    members = memberships(filed)
    found = [
        f"category {c} has {len(ns)} skills; a Choice takes {MAX_CHOICES - 1} plus none_of_these"
        for c, ns in members.items()
        if len(ns) >= MAX_CHOICES
    ]
    if taxonomy_size > MAX_CHOICES - 1:  # call 1 offers every category plus no_skill
        found.append(
            f"the taxonomy has {taxonomy_size} categories including other; "
            f"call 1 takes {MAX_CHOICES - 1} before no_skill"
        )
    sizes = sorted((category_tokens(ns, skills) for ns in members.values()), reverse=True)
    if sizes and sizes[0] > QUESTION_TOKENS:
        found.append(
            f"the largest category needs ~{sizes[0]:.0f} tokens in one question "
            f"(limit {QUESTION_TOKENS}); split it"
        )
    if sizes and (worst := sum(sizes[:BEAM]) + sizes[0]) > GUARD_TOKENS:  # the lead is asked twice
        found.append(
            f"call 2 can need ~{worst:.0f} tokens ({BEAM} largest categories plus the lead "
            f"again; limit {GUARD_TOKENS}); split a category"
        )
    return found


def pending(
    skills: dict[str, dict[str, Any]], cached: dict[str, dict[str, Any]], settings: dict[str, Any]
) -> list[str]:
    """Skills with no valid category, or whose description, model or taxonomy changed since filing."""
    stamped, have = stamp(settings), filed_from(cached, skills, taxonomy(settings))
    return [
        n
        for n, s in skills.items()
        if n not in have or cached[n].get("hash") != digest(s["description"], stamped)
    ]


def refile_if_stale(skills: dict[str, dict[str, Any]], settings: dict[str, Any]) -> None:
    """Start `classify` in the background when the cache lags the skills; never waits for it."""
    if not pending(skills, read_cache(), settings):
        return
    with contextlib.suppress(FileNotFoundError):
        if time.time() - CATEGORY_LOCK.stat().st_mtime < REFILE_PAUSE:
            return
    CATEGORY_LOCK.parent.mkdir(parents=True, exist_ok=True)
    CATEGORY_LOCK.touch()  # classify's own flock keeps two runs from overlapping
    state = xdg_dir("XDG_STATE_HOME", ".local/state")
    state.mkdir(parents=True, exist_ok=True)
    log = (state / "classify.log").open("a")  # its failures stay readable
    subprocess.Popen(  # noqa: S603 - fixed argv
        [sys.executable, "-m", "node01_mcp.skills", "classify"],
        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def classify_all(cfg: dict[str, Any] | None = None) -> int:
    """Offline pass: file every new or changed skill. The new cache is checked against the size
    limits and only then published; a limit problem keeps the previous cache. Exit status 1 when
    anything failed or any limit was hit."""
    settings = cfg if cfg is not None else config()
    skills = catalog(settings["server"]["skill_roots"])
    CATEGORY_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with CATEGORY_LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # a second pass waits, then finds nothing left to do
        stamped, known = stamp(settings["skills"]), taxonomy(settings["skills"])
        cached = {n: e for n, e in read_cache().items() if n in skills}
        todo = pending(skills, cached, settings["skills"])
        failed: list[str] = []
        with ThreadPoolExecutor(CLASSIFY_WORKERS) as pool:
            jobs = {pool.submit(file_skill, n, skills[n], settings["skills"]): n for n in todo}
            for job in as_completed(jobs):
                name = jobs[job]
                try:
                    category, also = job.result()
                except (TypeSafeError, KeyError, ValueError, AttributeError):
                    failed.append(name)
                    continue
                cached[name] = {"hash": digest(skills[name]["description"], stamped)}
                cached[name]["category"] = category
                if also:
                    cached[name]["also"] = also
        found = problems_in(skills, filed_from(cached, skills, known), len(known))
        if not found:  # failures never block the skills that did succeed; size limits do
            write_cache(cached)
    split = sum(1 for e in cached.values() if e.get("also"))
    sys.stdout.write(
        f"{len(skills)} skills: {len(todo) - len(failed)} filed, {len(failed)} failed, "
        f"{len(skills) - len(todo)} reused, {split} split between two categories"
        f"{'; cache NOT updated' if found else ''}\n"
    )
    if failed:
        shown = ", ".join(sorted(failed)[:5]) + (", ..." if len(failed) > 5 else "")
        found.insert(0, f"{len(failed)} skills failed (they keep their old entry): {shown}")
    for line in found:
        sys.stderr.write(f"classify: {line}\n")
    return 1 if found else 0


def path_score(*edges: float) -> float:
    """Length-normalised path probability: product(edges) ** (1 / decisions)."""
    return math.prod(max(p, EPSILON) for p in edges) ** (1 / len(edges))


def ask(jev_client: TypeSafeClient, deadline: float, state: Any, questions: Any) -> Any:
    """Every request gets what is left of the search's one deadline, retries included."""
    left = deadline - time.monotonic()
    if left < MIN_CALL_SECONDS:
        raise TimeoutError("deadline")
    return jev_client.system_one(state, questions, timeout=left, retry=RetryPolicy(timeout=left))


def skill_options(names: list[str], skills: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {n: skills[n]["description"] for n in names} | {
        NONE_OF: "None of these skills does what the request asks."
    }


def shortlist(
    query: str,
    edges: dict[str, float],
    members: dict[str, list[str]],
    skills: dict[str, dict[str, Any]],
) -> tuple[dict[str, list[str]], list[str]]:
    """Categories call 2 can afford, best first (the first is the lead), and why some were cut."""
    cuts: list[str] = []
    candidates: dict[str, list[str]] = {}
    for c in sorted((c for c in edges if c in members), key=lambda c: -edges[c])[:BEAM]:
        if candidates and edges[c] < MIN_SCORE**2:
            continue  # its path score is at most sqrt(edge): it cannot reach the top list
        names = members[c]
        if len(names) >= MAX_CHOICES:  # defensive: `classify` refuses to publish such a category
            names = keyword_ranked(query, {n: skills[n] for n in names}, MAX_CHOICES - 1)
            cuts.append(f"{c} was cut to its {len(names)} best keyword matches")
        if (
            tokens(query, ASK_WHICH, skill_options(names, skills)) > QUESTION_TOKENS
        ):  # state + question
            names = []
            cuts.append(f"{c} was skipped: its options exceed one question's budget")
        if names:  # a Choice with only none_of_these asks nothing
            candidates[c] = names

    def request_tokens() -> float:  # the lead's options ride twice, once per order
        lead = next(iter(candidates.values()))
        return tokens(
            query,
            [skill_options(ns, skills) for ns in candidates.values()],
            skill_options(lead, skills),
        )

    while len(candidates) > 1 and request_tokens() > GUARD_TOKENS:
        cuts.append(f"{candidates.popitem()[0]} was dropped: request too large")
    if candidates and request_tokens() > GUARD_TOKENS:  # nothing left to drop: do not send it
        cuts.append(f"{next(iter(candidates))} was skipped: request too large")
        candidates.clear()
    return candidates, cuts


def jev(
    query: str,
    skills: dict[str, dict[str, Any]],
    filed: dict[str, list[str]],
    settings: dict[str, Any],
    deadline: float,
) -> tuple[dict[str, Any], bool]:
    """The recommendation, and whether it is clear enough to load inline."""
    jev_client = client(settings)
    if jev_client is None:
        return {"unavailable": "no usable API key"}, False
    members = memberships(filed)
    if not members:
        return {"unavailable": "skills not categorized yet"}, False
    options = {c: d for c, d in taxonomy(settings).items() if c in members and c != OTHER}
    if OTHER in members:  # a catch-all name tells the model nothing: list what is in it
        options[OTHER] = {
            "what": "Requests that need one of these skills: " + ", ".join(sorted(members[OTHER])),
            "not_for": "Requests that fit another category.",
        }
    options[NO_SKILL] = {
        "what": "Requests answered from general knowledge or conversation, with no tools, "
        "files, accounts or documented procedure.",
        "not_for": "Any request that acts on files, accounts, devices or online services.",
    }
    result: dict[str, Any] = {}
    router = settings.get("router_skill", "")
    gate = router in skills and router in filed
    if router and not gate:  # a mistyped router name must show, not silently switch the gate off
        result["gate_off"] = f"router_skill {router!r} is not a filed skill"
    try:
        if tokens(query, options) * 2 > GUARD_TOKENS:  # both option orders
            return {"unavailable": "categories too large for one request"}, False
        # Call 1 (fan-out): the category Choice (both option orders) and the gate Noul.
        first = ask(
            jev_client,
            deadline,
            {"request": query},
            {
                **pair(
                    CATEGORY, "Which category does the request in `request` belong to?", options
                ),
                NEEDS: Noul(
                    instructions="Does handling the request in `request` need a specialised "
                    "skill or tool workflow, rather than a plain answer?"
                ),
                **(
                    {
                        router: Noul(
                            instructions="Is the request in `request` a job for this skill: "
                            f"{skills[router]['description']}"
                        )
                    }
                    if gate
                    else {}
                ),
            },
        )
        used = [first.usage]
        # needs_skill is informational: it sees no catalogue, so it cannot veto a load.
        result["needs_skill"] = round(first.nouls[NEEDS].noul, 2)
        edges, tops = blend(first, CATEGORY)
        steady = tops[0] == tops[1]
        confident = False
        if max(edges, key=edges.__getitem__) == NO_SKILL:
            result["no_skill"] = round(edges[NO_SKILL], 2)
            result["top"] = []
        else:
            candidates, cuts = shortlist(query, edges, members, skills)
            if cuts:
                result["note"] = "; ".join(cuts)
            result["top"] = []
            if candidates:
                lead = next(iter(candidates))  # the top category also gets the reversed order
                questions: dict[str, Choice] = {}
                for c, names in candidates.items():
                    key = f"{WHICH}{c}"
                    if c == lead:
                        questions |= pair(key, ASK_WHICH, skill_options(names, skills))
                    else:
                        questions[key] = Choice(
                            instructions=ASK_WHICH, criteria=skill_options(names, skills)
                        )
                second = ask(jev_client, deadline, {"request": query}, questions)
                used.append(second.usage)
                chances = {}
                for c in candidates:
                    if c == lead:
                        chances[c], lead_tops = blend(second, f"{WHICH}{c}")
                    else:
                        chances[c] = second.choices[f"{WHICH}{c}"].probabilities
                steady = steady and lead_tops[0] == lead_tops[1]
                best: dict[str, tuple[float, str]] = {}  # skill -> best path (split skills twice)
                rejected = [edges[NO_SKILL]]  # no skill at all: one decision deep
                for c, chance in chances.items():
                    for n, p in chance.items():
                        score = path_score(edges[c], p)
                        if n == NONE_OF:
                            rejected.append(score)
                        elif score > best.get(n, (0, ""))[0]:
                            best[n] = (score, c)
                paths = sorted(((s, n, c) for n, (s, c) in best.items()), reverse=True)[:BEAM]
                result["top"] = [
                    {**entry(n, skills), "category": c, "score": round(s, 2)}
                    for s, n, c in paths
                    if s >= MIN_SCORE
                ]
                # The rival is the best alternative of any kind: another skill, or a rejection.
                rival = max([s for s, _, _ in paths[1:2]] + rejected)
                ratio = paths[0][0] / max(rival, EPSILON)
                result["separation"] = round(min(ratio, SEPARATION_CAP), 1)
                confident = (  # unrounded numbers decide; the output rounds
                    steady
                    and not cuts
                    and paths[0][2] == lead
                    and paths[0][0] >= INLINE_SCORE
                    and ratio >= INLINE_SEPARATION
                )
        if gate and (score := first.nouls[router].noul) >= ROUTER_SCORE:
            router_entry = {**entry(router, skills), "category": filed[router][0], "score": round(score, 2)}
            result["top"] = [router_entry, *(t for t in result["top"] if t["name"] != router)][:BEAM]
            result.pop("no_skill", None)
            confident = True
        if not steady:
            result["order_disagrees"] = True  # reversing the options changed a top Choice
        result["usage"] = {
            "requests": len(used),
            "input_tokens": sum(u.input_tokens or 0 for u in used),
            "output_tokens": sum(u.output_tokens or 0 for u in used),
        }
        return result, confident
    except TimeoutError:  # keeps whatever was learned before the deadline ran out
        return {**result, "unavailable": "deadline"}, False
    except TypeSafeAPIError as exc:
        return {"unavailable": f"HTTP {exc.status}"}, False
    except (TypeSafeError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"unavailable": type(exc).__name__}, False


def ranked(
    query: str,
    skills: dict[str, dict[str, Any]],
    settings: dict[str, Any],
    deadline: float,
) -> tuple[dict[str, Any], bool, int]:
    refile_if_stale(skills, settings)
    filed = filing(skills, settings)
    recommended, confident = jev(query, skills, filed, settings, deadline)
    return recommended, confident, len(skills) - len(filed)


def keyword_safe(query: str, skills: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    try:
        return text_matches(query, skills)
    except Exception:  # noqa: BLE001 - the keyword ranking is the fallback and must always answer
        return []


async def search(query: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    # The one deadline covers the Jev calls (retries included) and the wait for them. Reading the
    # catalogue, the BM25 ranking and the inline file read are not under it: they are local,
    # ~0.4 s together (measured), and a thread cannot be cancelled mid-read; no fallback exists.
    started = time.monotonic()
    settings = cfg if cfg is not None else await asyncio.to_thread(config)
    deadline = started + settings["skills"]["timeout"]
    skills = await asyncio.to_thread(catalog, settings["server"]["skill_roots"])
    job = asyncio.create_task(
        asyncio.to_thread(ranked, query, skills, settings["skills"], deadline)
    )
    matches = await asyncio.to_thread(keyword_safe, query, skills)
    unfiled = 0
    try:
        recommended, confident, unfiled = await asyncio.wait_for(
            job, max(deadline - time.monotonic(), 0.001)
        )
    except TimeoutError:
        recommended, confident = {"unavailable": "deadline"}, False
    except Exception as exc:  # noqa: BLE001 - whatever breaks, the keyword matches still go out
        recommended, confident = {"unavailable": type(exc).__name__}, False
    result = {"recommended": recommended, "text_matches": matches}
    if unfiled:
        result["note"] = (
            f"{unfiled} skills are not categorized yet (node01-skills classify); "
            "recommended skips them, text_matches covers all."
        )
    if confident and not unfiled:  # confidence means little while skills are unranked
        # Saves the model a load_skill round trip, the slowest step on web hosts.
        result["loaded"] = await asyncio.to_thread(
            load, recommended["top"][0]["name"], SKILL_FILE, settings, skills
        )
    return result


async def list_skills(category: str = "", cfg: dict[str, Any] | None = None) -> str:
    """Plain text catalogue: names per category, one category's descriptions, or `all`."""
    settings = cfg if cfg is not None else await asyncio.to_thread(config)
    skills = await asyncio.to_thread(catalog, settings["server"]["skill_roots"])
    await asyncio.to_thread(refile_if_stale, skills, settings["skills"])
    filed = await asyncio.to_thread(filing, skills, settings["skills"])
    groups: dict[str, list[str]] = {}
    for name in sorted(skills, key=str.casefold):  # a split skill is listed under both
        for c in filed.get(name, [UNCLASSIFIED]):
            groups.setdefault(c, []).append(name)
    described = lambda names: [f"{n}: {skills[n]['description']}" for n in names]  # noqa: E731
    wanted = category.strip().casefold()
    if not wanted:
        return "\n".join(f"{c}: {', '.join(groups[c])}" for c in sorted(groups))
    if wanted == "all":
        return "\n".join(f"# {c}\n" + "\n".join(described(groups[c])) for c in sorted(groups))
    for c in groups:
        if c.casefold() == wanted:
            return "\n".join(described(groups[c]))
    return f"Unknown category {category!r}; categories: {', '.join(sorted(groups))}"


def load(
    name: str,
    file: str = SKILL_FILE,
    cfg: dict[str, Any] | None = None,
    skills: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if skills is None:
        skills = catalog((cfg or config())["server"]["skill_roots"])
    if not name.strip():
        return {ERROR: "Empty skill name; find one with search_skills."}
    if name not in skills:  # the exact key wins; an alias (frontmatter name) must be unambiguous
        aliases = sorted(k for k, v in skills.items() if v["alias"] == name)
        if len(aliases) > 1:
            return {ERROR: f"Ambiguous skill name {name!r}: it is the alias of {', '.join(aliases)}; load one by its exact name."}
        name = aliases[0] if aliases else name
    if name not in skills:
        return {ERROR: f"Unknown skill {name!r}; find it with search_skills."}
    root = skills[name]["dir"].resolve()
    try:
        path = (root / file).resolve()
    except (OSError, RuntimeError, ValueError):
        path = root
    if not path.is_relative_to(root) or not path.is_file():
        return {ERROR: f"No file {file!r} in skill {name!r}; pick one from its files list."}
    with path.open("rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    if NUL in data[:BINARY_SNIFF]:
        return {ERROR: f"{file!r} in skill {name!r} is binary; load a text file."}
    result: dict[str, Any] = {"name": name, "file": file}
    result["content"] = data[:MAX_FILE_BYTES].decode("utf-8", errors="replace")
    if len(data) > MAX_FILE_BYTES:
        result["truncated"] = True
    if file == SKILL_FILE:
        result["files"] = sorted(
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file()
            and p.name != SKILL_FILE
            and PYCACHE not in p.parts
            and p.resolve().is_relative_to(root)
        )
    return result


def main() -> None:
    """Terminal entry: `node01-skills` search <request> / list [category|all] / classify / load."""
    match sys.argv[1:]:
        case ["--help"] | ["-h"]:
            sys.stdout.write(USAGE)
            return
        case ["search", *words] if words:
            result = asyncio.run(search(" ".join(words)))
        case ["list"] | ["list", _]:
            sys.stdout.write(asyncio.run(list_skills(*sys.argv[2:])) + "\n")
            raise SystemExit(0)
        case ["classify"]:
            raise SystemExit(classify_all())
        case ["load", name]:
            result = load(name)
        case ["load", name, file]:
            result = load(name, file)
        case _:
            sys.stderr.write(USAGE)
            raise SystemExit(2)
    sys.stdout.write(json.dumps(result, indent=1, ensure_ascii=False) + "\n")
    raise SystemExit(1 if ERROR in result else 0)


if __name__ == "__main__":
    main()
