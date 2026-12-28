"""gh, GitHub's command line, as steward runs it: one call, bounded in time, that refuses with what gh said
(`gh`), the JSON pages `gh api --paginate` prints (`pages`, `items`), and a GraphQL connection past its
first page (`every`)."""

from __future__ import annotations

import json
import subprocess
from contextlib import suppress

from steward import children, scrub
from steward.refusals import Marked, Refusal, Written

GH_WAIT = 60  # seconds a gh read may take


class Unanswered(Refusal):
    """gh gave no answer in the seconds it may take."""


def gh(*args: str, partial: bool = False, wait: int | None = None) -> str:
    """What `gh <args>` printed, a read or `pr merge`'s one write. It runs in a process group of its own,
    which never outlives the call, and refuses once `wait` seconds pass (`GH_WAIT`) or when gh fails, quoting
    gh behind a marker; with `partial`, a GraphQL answer gh fails for that still holds data, beside errors
    for some of it, is what it printed too."""
    named, wait = " ".join(args[:3]), GH_WAIT if wait is None else wait
    try:
        with children.group(
            ["gh", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ) as child:
            try:
                out, err = child.communicate(timeout=wait)
            except subprocess.TimeoutExpired:
                raise Unanswered(f"gh {named} gave no answer in {wait} s") from None
    except OSError as error:
        raise Refusal(f"gh {named} could not run: {error.strerror}") from None
    answered = False
    if child.returncode and partial:
        with suppress(ValueError, AttributeError):  # no JSON object: gh's own failure
            answered = bool(json.loads(out).get("data"))
    if child.returncode and not answered:
        said = scrub.exposed(err.strip() or out.strip()).decode(errors="replace")  # may be JSON
        raise Refusal(*Marked((f"gh {named} failed",)).marked("Gh said", Written(said)))
    return out.decode(errors="replace")


def pages(text: str) -> list:
    """Each JSON value `gh api --paginate` printed, one per page, one after another."""
    decoder, pages, text = json.JSONDecoder(), [], text.strip()
    at = 0
    while at < len(text):
        page, at = decoder.raw_decode(text, at)
        pages.append(page)
        at = len(text) - len(text[at:].lstrip())
    return pages


def items(text: str) -> list:
    """The items of a REST list that `gh api --paginate` printed, every page's."""
    return [item for page in pages(text) for item in page]


def every(node: dict, connection: str, kind: str, fields: str) -> list[dict]:
    """Every item of `connection` on `node`, a `kind` read with its id and a first page of them: those, or,
    when GitHub says there are more, all of them read again, `fields` of each, one request per 100."""
    if not any(node[connection]["pageInfo"].values()):
        return node[connection]["nodes"]
    query = f"""query($id: ID!, $endCursor: String) {{ node(id: $id) {{ ... on {kind} {{
      {connection}(first: 100, after: $endCursor) {{
        pageInfo {{ hasNextPage endCursor }} nodes {{ {fields} }}
      }}
    }} }} }}"""
    read = pages(gh("api", "graphql", "--paginate", "-f", f"query={query}", "-f", f"id={node['id']}"))
    return [item for page in read for item in page["data"]["node"][connection]["nodes"]]
