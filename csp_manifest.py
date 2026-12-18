"""Keep Immich 4.x's CSP hash manifest in step with an edited index.html.

From Immich v4.0.0 helmet is on by default and its Content-Security-Policy only lets an inline
<script>/<style> run if its sha256 is listed. Those hashes are computed at web build time into
/build/www/.csp.json and merged into the policy when the server starts. Any patch that changes
the text of an inline block in index.html (patch_immich_archive_people_frontend.py renames the
entry chunk that SvelteKit's inline bootstrap script imports) must add the new hash, or the
browser refuses to run the bootstrap and the web UI loads as a blank page.

Hashes are only ever added, never removed: a stale hash allows nothing that is still served.
Before v4 there is no .csp.json; then this does nothing.
"""
import base64
import hashlib
import json
import re

CSP_MANIFEST = "/build/www/.csp.json"

# Same rule as Immich's web/vite.config.ts: inline <script>/<style> elements without a src attribute.
_INLINE_RE = re.compile(r"<(script|style)\b([^>]*)>(.*?)</\1\s*>", re.S | re.I)
_SRC_ATTR_RE = re.compile(r"(?:^|\s)src\s*=", re.I)


def inline_hashes(html: str) -> dict:
    """Return {'script-src': [...], 'style-src': [...]} for every inline block in html."""
    out = {"script-src": [], "style-src": []}
    for tag, attrs, body in _INLINE_RE.findall(html):
        if _SRC_ATTR_RE.search(attrs):
            continue
        digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode()
        entry = f"'sha256-{digest}'"
        key = f"{tag.lower()}-src"
        if entry not in out[key]:
            out[key].append(entry)
    return out


def merge(manifest: dict, html: str) -> tuple:
    """Add any missing inline hashes from html to manifest. Returns (new_manifest, added_count)."""
    merged = {k: list(v) for k, v in manifest.items()}
    added = 0
    for key, hashes in inline_hashes(html).items():
        bucket = merged.setdefault(key, [])
        for h in hashes:
            if h not in bucket:
                bucket.append(h)
                added += 1
    return merged, added


def sync(container: str, html: str, tmpdir: str, read_file, write_file, exists, log) -> None:
    """Make the container's CSP manifest cover every inline block of html (the new index.html).

    read_file/write_file/exists are the calling script's own docker helpers. Raises on a manifest
    it can't parse, so the caller fails loudly instead of shipping a page the browser will block.
    """
    if not exists(container, CSP_MANIFEST):
        log(f"  no {CSP_MANIFEST} (pre-4.0 Immich): no CSP hashes to update")
        return
    manifest = json.loads(read_file(container, CSP_MANIFEST, tmpdir))
    merged, added = merge(manifest, html)
    if added:
        write_file(container, CSP_MANIFEST, json.dumps(merged, indent=2) + "\n", tmpdir)
        log(f"  added {added} inline hash(es) to {CSP_MANIFEST} (read by the server at startup)")
    else:
        log(f"  {CSP_MANIFEST} already covers index.html's inline blocks")
