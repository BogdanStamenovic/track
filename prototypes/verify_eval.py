"""Score verify.py against a saved, labelled corpus of listing pages.

    python prototypes/verify_eval.py ~/.local/share/track/verify-corpus-20261205 [-v]

The corpus directory holds `pages/index.jsonl` (one fetch per line: url, id,
status, final URL), `pages/<id>.html`, and `labels.json` ({id: {label, why}})
for the HTTP-200 pages. Pages are replayed offline, so a rule change can be
measured without touching any site. 404/410 count as "gone"; other non-200
answers have no knowable truth and are left out of the score, as are pages
the labellers marked "unclear".

The 2026-12-05 corpus is 690 URLs track had stored as listings (the R730
assignments plus the first Pi Zero run), labelled by two Sonnet readers who
never saw the rules. It lives outside the repo because it is 169 MB of
third-party HTML.
"""

from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

from track import verify

LABELS = ["live", "unavailable", "gone", "not_listing", "unclear", "unverifiable"]


def main(corpus: Path, verbose: bool) -> None:
    index = {
        json.loads(line)["url"]: json.loads(line)
        for line in (corpus / "pages" / "index.jsonl").open()
    }
    labels = json.loads((corpus / "labels.json").read_text())

    def truth(meta: dict) -> str:
        status = meta.get("status")
        if status in (404, 410):
            return "gone"
        if status == 200:
            return labels[meta["id"]]["label"]
        return "unverifiable"

    def replay(url: str) -> verify.Page:
        meta = index[url]
        html = (corpus / "pages" / f"{meta['id']}.html").read_text(errors="replace")
        return verify.Page(url, meta.get("status"), meta.get("final") or url, html,
                           meta.get("error"))

    rows = [(url, truth(meta), verify.verify(url, fetcher=replay)) for url, meta in index.items()]
    known = [r for r in rows if r[1] not in ("unverifiable", "unclear")]
    truly_live = sum(1 for r in known if r[1] == "live")
    reported = [r for r in known if r[2].state == "live"]
    hits = sum(1 for r in reported if r[1] == "live")
    dead = [r for r in known if r[1] != "live"]
    caught = sum(1 for r in dead if r[2].state != "live")

    print(f"corpus {len(rows)} URLs; truth knowable for {len(known)}; truly live {truly_live}")
    print(f"before (every find reported live): precision {truly_live}/{len(known)} "
          f"= {truly_live / len(known):.1%}")
    print(f"after (verified-live only): precision {hits}/{len(reported)} "
          f"= {hits / max(1, len(reported)):.1%}, recall {hits}/{truly_live} "
          f"= {hits / truly_live:.1%}")
    print(f"negative case: {caught}/{len(dead)} = {caught / len(dead):.1%} of known-dead "
          "or non-listing URLs come out not-live")

    confusion = collections.Counter((t, v.state) for _, t, v in rows)
    print("\ntruth \\ verdict " + "".join(f"{s:>12}" for s in verify.STATES))
    for label in LABELS:
        print(f"{label:16}" + "".join(f"{confusion[(label, s)]:12d}" for s in verify.STATES))
    if verbose:
        print()
        for url, label, v in rows:
            if label in ("unverifiable", "unclear") or (label == "live") == (v.state == "live"):
                continue
            print(f"{label:12} {v.state:12} {url[:90]} | {v.note[:70]}")


if __name__ == "__main__":
    main(Path(sys.argv[1]).expanduser(), "-v" in sys.argv[2:])
