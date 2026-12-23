#!/usr/bin/env python3
"""Runtime patch for immich_server: albums can opt out of normal searches.

Put `#hide-from-search` anywhere in an album's description and the assets in that album stop
showing up in the search box, on the web and in the phone app, for smart, filename, description,
path and OCR searches. Nothing is moved, archived or re-tagged, and the album itself, the timeline
and the people pages are unaffected. Remove the text from the description to undo it; no restart
or config change is needed either way.

To search everything, add `+all` as a word in the search: `+all dog on a beach`. The word is
removed before the search runs. `+all` on its own lists everything, newest first.

A search is only narrowed when ALL of these hold; otherwise it behaves exactly as upstream:
  - it comes from a logged-in session (web, phone). API keys are never narrowed, so scripts that
    walk the library through the API can't silently lose assets;
  - it is /search/smart or /search/metadata (not random, statistics or large-assets);
  - it doesn't name an album, an asset id or a checksum;
  - for "find similar", the source asset is not itself in a hidden album.

An asset in both a hidden album and a normal one is hidden.

Both request shapes are covered: the flat fields that web and mobile 4.0 send, and the 4.0
`filter` shape they are expected to move to.

STATUS: not in use since 2026-12-22 (Pacific), and reapply-archive-people-patch-on-restart.sh does not
run it. API-key clients are exempt by design, so it didn't help an app that searches with a key; those
can exclude albums themselves with the 4.0 filter (see README). To use it again, run it and restore its
block in the watcher script (added in commit 78b19e8).

Same rules as the sibling patches: exact text replacement against compiled output, every pattern in
every file must match its exact count or nothing is written (loud FAIL), and a marker line makes it
idempotent. --revert undoes exactly those replacements under the same rules.

    python3 patch_immich_search_hidden_albums.py [--container immich_server] [--revert] [--no-restart] [--dry-run]

Exits 0 if already in the wanted state or newly changed, 1 if the code doesn't match or on error.
"""
import argparse
import os
import subprocess
import tempfile

DIST = "/usr/src/app/server/dist"
SERVICE = f"{DIST}/services/search.service.js"
REPOSITORY = f"{DIST}/repositories/search.repository.js"
MARKER = "// [search-hidden-albums-patch] albums described #hide-from-search are left out of normal searches\n"

SERVICE_HELPERS = """\
    async applyHiddenAlbums(auth, dto) {
        if (!auth.session || auth.sharedLink) {
            return dto;
        }
        let includeAll = false;
        const strip = (text) => {
            if (typeof text !== 'string' || !/(^|\\s)\\+all(?=\\s|$)/i.test(text)) {
                return text;
            }
            includeAll = true;
            return text.replace(/(^|\\s)\\+all(?=\\s|$)/gi, ' ').replace(/\\s+/g, ' ').trim() || undefined;
        };
        const textFields = ['originalFileName', 'originalPath', 'description', 'ocr'];
        const result = { ...dto };
        for (const field of ['query', ...textFields]) {
            if (result[field] !== undefined) {
                result[field] = strip(result[field]);
            }
        }
        const stripBranch = (branch) => {
            const copy = { ...branch };
            for (const field of textFields) {
                if (!copy[field]) {
                    continue;
                }
                const operators = Object.entries(copy[field])
                    .map(([operator, value]) => [operator, strip(value)])
                    .filter(([, value]) => value !== undefined);
                copy[field] = operators.length > 0 ? Object.fromEntries(operators) : undefined;
            }
            return copy;
        };
        const branches = [];
        if (result.filter) {
            result.filter = stripBranch(result.filter);
            if (result.filter.or) {
                result.filter.or = result.filter.or.map((branch) => stripBranch(branch));
            }
            branches.push(result.filter, ...(result.filter.or ?? []));
        }
        const targeted = result.albumIds?.length > 0 || result.id || result.checksum ||
            branches.some((branch) => branch.albumIds?.any || branch.albumIds?.all || branch.id || branch.checksum);
        if (!includeAll && !targeted) {
            result.hideMarkedAlbums = !(result.queryAssetId && (await this.searchRepository.isInHiddenAlbum(result.queryAssetId)));
        }
        return result;
    }
"""

REPOSITORY_HELPERS = """\
const inHiddenAlbum = (assetId) => sql `exists (
    select 1 from "album_asset" as "hidden_aa"
    inner join "album" as "hidden_a" on "hidden_a"."id" = "hidden_aa"."albumId"
    where "hidden_aa"."assetId" = ${assetId}
      and "hidden_a"."deletedAt" is null
      and "hidden_a"."description" ilike '%#hide-from-search%'
)`;
const withoutHiddenAlbums = (qb) => qb.where(sql `not ${inHiddenAlbum(sql.ref('asset.id'))}`);
"""

# {file: [(description, old, new, expected_count)]}
PATCHES_V40 = {
    SERVICE: [
        (
            "searchMetadata entry",
            "    async searchMetadata(auth, dto) {\n",
            SERVICE_HELPERS
            + "    async searchMetadata(auth, dto) {\n"
            "        dto = await this.applyHiddenAlbums(auth, dto);\n",
            1,
        ),
        (
            "searchSmart entry",
            "    async searchSmart(auth, dto) {\n",
            "    async searchSmart(auth, dto) {\n"
            "        const hadQuery = !!dto.query;\n"
            "        const original = dto;\n"
            "        dto = await this.applyHiddenAlbums(auth, dto);\n"
            "        if (hadQuery && !dto.query && !dto.queryAssetId) {\n"
            "            return this.searchMetadata(auth, { ...original, query: '+all', filter: dto.filter });\n"
            "        }\n",
            1,
        ),
        (
            "filter-shape search scope",
            "scope: { userIds, lockedOwnerId: auth.user.id, viewingUserId: auth.user.id } };\n",
            "scope: { userIds, lockedOwnerId: auth.user.id, viewingUserId: auth.user.id, "
            "hideMarkedAlbums: dto.hideMarkedAlbums } };\n",
            1,
        ),
    ],
    REPOSITORY: [
        (
            "helpers",
            "const searchOrderColumns = {\n",
            REPOSITORY_HELPERS + "const searchOrderColumns = {\n",
            1,
        ),
        (
            "searchMetadata",
            "        const items = await searchAssetBuilderLegacy(this.db, options)\n",
            "        const items = await searchAssetBuilderLegacy(this.db, options)\n"
            "            .$if(!!options.hideMarkedAlbums, withoutHiddenAlbums)\n",
            1,
        ),
        (
            "searchSmart",
            "            const items = await searchAssetBuilderLegacy(trx, options)\n",
            "            const items = await searchAssetBuilderLegacy(trx, options)\n"
            "                .$if(!!options.hideMarkedAlbums, withoutHiddenAlbums)\n",
            1,
        ),
        (
            "searchMetadataV3",
            "        const items = await searchAssetBuilder(this.db, options, scope)\n",
            "        const items = await searchAssetBuilder(this.db, options, scope)\n"
            "            .$if(!!scope.hideMarkedAlbums, withoutHiddenAlbums)\n",
            1,
        ),
        (
            "searchSmartV3",
            "            const items = await searchAssetBuilder(trx, options, scope)\n",
            "            const items = await searchAssetBuilder(trx, options, scope)\n"
            "                .$if(!!scope.hideMarkedAlbums, withoutHiddenAlbums)\n",
            1,
        ),
        (
            "isInHiddenAlbum",
            "    async getEmbedding(assetId) {\n",
            "    async isInHiddenAlbum(assetId) {\n"
            "        const { rows } = await sql `select ${inHiddenAlbum(sql `${assetId}::uuid`)} as \"hidden\"`.execute(this.db);\n"
            "        return rows[0].hidden;\n"
            "    }\n"
            "    async getEmbedding(assetId) {\n",
            1,
        ),
    ],
}
VARIANTS = [("4.0.x", PATCHES_V40)]


def log(msg: str) -> None:
    print(f"[patch-hidden-albums] {msg}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--container", default="immich_server")
    ap.add_argument("--revert", action="store_true", help="remove the patch instead of applying it")
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        content = {}
        for path in (REPOSITORY, SERVICE):
            local = os.path.join(tmp, os.path.basename(path))
            try:
                subprocess.run(["docker", "cp", f"{a.container}:{path}", local], check=True)
            except subprocess.CalledProcessError as e:
                log(f"FAIL: couldn't copy {path} out of {a.container}: {e}")
                return 1
            with open(local, encoding="utf-8") as f:
                content[path] = f.read()
        todo = [path for path in content if content[path].startswith(MARKER) == a.revert]
        if a.revert:
            # Service first: it calls a method that the reverted repository no longer has.
            todo.reverse()
        if not todo:
            log(f"{'not patched' if a.revert else 'already patched'} ({a.container} needs no change)")
            return 0
        chosen = None
        for version, forward in VARIANTS:
            patches = forward if not a.revert else {
                path: [(desc, new, old, exp) for desc, old, new, exp in entries] for path, entries in forward.items()}
            misfits = [
                f"{os.path.basename(path)}: {desc!r} matched {content[path].count(old)}, expected {exp}"
                for path in todo
                for desc, old, _, exp in patches[path]
                if content[path].count(old) != exp
            ]
            if not misfits:
                chosen = (version, patches)
                break
            log(f"  {version} patterns don't fit: " + "; ".join(misfits))
        if not chosen:
            log("FAIL: no known patch variant matches -- upstream code likely changed. Not touching any file. "
                "Needs a human to re-derive the patch against dist/services/search.service.js and "
                "dist/repositories/search.repository.js.")
            return 1
        version, patches = chosen
        log(f"using {version} patterns")
        for path in todo:
            for desc, old, new, exp in patches[path]:
                content[path] = content[path].replace(old, new)
                log(f"  {os.path.basename(path)}: {desc}: {exp} occurrence(s) {'reverted' if a.revert else 'patched'}")
        if a.dry_run:
            log(f"[dry-run] would {'revert' if a.revert else 'write'} the patch and restart={not a.no_restart}")
            return 0
        # Repository first: it is harmless on its own, while a patched service needs its new method.
        for path in todo:
            local = os.path.join(tmp, os.path.basename(path))
            with open(local, "w", encoding="utf-8") as f:
                f.write(content[path].removeprefix(MARKER) if a.revert else MARKER + content[path])
            try:
                subprocess.run(["docker", "cp", local, f"{a.container}:{path}"], check=True)
            except subprocess.CalledProcessError as e:
                log(f"FAIL: couldn't copy the changed {path} back into {a.container}: {e}")
                return 1
        log(f"{'reverted' if a.revert else 'patched'} {a.container}")
        if a.no_restart:
            log("--no-restart: the running process keeps the old code until restarted")
        else:
            subprocess.run(["docker", "restart", a.container], check=True, stdout=subprocess.DEVNULL)
            log(f"restarted {a.container}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
