# Model3D opt-in Python evidence path (Issue #100, step 4) — design

Status: **proposal for review, nothing implemented.** D1 (A1), D3 (strict
failure) and D5 (byte-level FBX evidence) were decided in review; §8 lists what
is still open. Written against `origin/main`
at `920034e` (updater, `unity-rs==0.7.1`) and unity-rs `main`. Line numbers are
from that updater commit.

## 1. Goal and non-goals

Goal: an opt-in path that lets a reviewer check, from recorded data alone, that

1. the bytes the UnityFS parser saw are the bytes whose SHA-256 is recorded;
2. each recorded Unity object row (`file_index`, `path_id`, class) belongs to a
   known root entry of *those* bytes;
3. each such row produced exactly the bytes that were later handed to a writer.

Non-goals (these stay true after this work; the validator enforces the first):

- `animation_clip_coverage_proven` stays `False`; `AnimationClipCoverage.complete`
  stays `False`; `require_proven_animation_coverage`
  (`updater/model3d_pipeline.py:1821`) is untouched. Evidence is about the rows
  that *were written*. An absent row says nothing about other objects.
- No production publication, no `ENABLE_MODEL3D_PUBLICATION` change.
- No resource→serialized-file resolution, no serialized externals, no
  `AssetBundle.dependencies` interpretation, no use of entry names/paths as identity.
- No remote-side verification, cross-host single-writer, CAS or rollback (step 5).
- No Node binding.

## 2. What is bound today, hop by hop

| # | Hop | Code | What ties the hop to the previous one |
| --- | --- | --- | --- |
| H0 | Bundle download → temp file → `os.replace` | `updater/net/download.py:176,215` | Only a header/declared-size check (`validate_unityfs_bundle`, `net/integrity.py:24`). No digest of the stored bytes. |
| H1 | Parse | `sync_worker.py:665` → `unity_rs_adapter.py:687` `UnityRs(path)` | Path re-opened by the Rust loader (`Studio::open_with_options` → `load_path_with_options`). It reads the file lazily through a `Source` (with a read-ahead window since 0.7.0), and the `Source` contract assumes the bytes never change; an in-place change during parsing is not detected. No digest of what was parsed. |
| H2 | Object rows | `unity_objects.py:55` `UnityObjectFact.identity = (bundle_name, file_index, path_id)` | `file_index` is the runtime index. Nothing says which root entry it came from or that it belongs to the bytes of H0. |
| H3 | Native TypeTree → Python tree → payload | `unity_rs_adapter.py:543-545` (`read_type_tree_json` → `orjson.loads`), `unity_objects.py:141` / `:605` (`orjson.dumps(..., OPT_INDENT_2)`) | The native JSON is **not** the written payload; it is re-serialized by `orjson`. Container clips are serialized twice (`:141` for validation, `:605` for the write). |
| H4 | Output file | `unity_objects.py:398` (`atomic_write_bytes(staged_path, clip.payload)`), `:605` | Payload bytes exist in memory, then a disk round trip. |
| H5 | Producer reread | `model3d_producer.py:170-172` `validate_contained_file(...).read_bytes()` | Validate-then-open (two path resolutions), no digest compare. |
| H6 | Artifact and writer | `model3d_publication.py:416` `_make_artifact` (size + `sha256`), `model3d_pipeline.py:1305-1310` `upload(target_digest, key, payload)`, `model3d_rclone.py:786` (`payload` must be `bytes`) | First place a digest exists, computed from whatever H5 returned. |

Consequence: H0→H1, H1→H2 and H4→H5 are unbound; H3 is a transform that evidence
must name rather than hide.

## 3. Decisions (recommendation first)

**D1. How the bounded loader reaches Python.** Recommended: a small, read-only
Python binding in unity-rs (new minor, `0.8.0`), Python only.

| Option | Verdict |
| --- | --- |
| A. Python binding over `AssetCollection::load_unityfs_v8_snapshot` | **Recommended.** It is the only option that gives the budget, the entry→`file_index` mapping and the verified digest from the real loader. |
| B. Updater hashes bytes and calls existing `UnityRs.from_bytes` | Gives "same bytes and digest" only. No mapping, no budget, so H2 stays unbound. Useful only as an interim step. |
| C. Rust helper binary the updater shells out to | A second process boundary and a second serialization of the mapping with nothing gained over A. Rejected. |
| D. Node binding too | Out of scope; not needed by the updater. |

Sub-choice: A1 (Python passes `bytes` + expected digest) vs A2 (Rust opens, reads
once, hashes, returns the digest). Recommended **A1 first**: it wraps the existing
Rust API unchanged, and the fd-pinning policy stays next to the updater's other
file-safety helpers. A2 is a later memory optimisation (A1 holds the bundle in
Python plus a copy inside the binding; memory has **not** been measured).

**D2. Where the digest comes from (digest origin).** v1 records the origin and
supports one value; a second is a later slice.

- `extraction_read` (v1): the extraction process opens the file once, reads it,
  hashes it, passes exactly those bytes. Closes validation/open races and the
  H1 lazy-read problem. Does **not** detect replacement between download and
  extraction.
- `download_stream` (later): hash chunks while `_write_download_response` stores
  them and persist the digest next to the cached bundle; extraction compares.
  Closes the H0→H1 window. Needs a cache-metadata change and an audit of how
  `plan.py` reuses cached bundles; **I have not audited that code**, so this is
  not part of v1.

**D3. Failure policy when the opt-in is on.** Recommended: strict. Any digest,
size, loader-refusal or binding mismatch raises a typed `Model3DEvidenceError`
for that bundle. There is **no fallback to the path loader**: a fallback would
produce outputs while the flag claims evidence. The flag is off by default and
only honoured together with `collect_model3d_facts`, so legacy extraction is
byte-for-byte unchanged when it is off.

**D4. Persistence.** v1: evidence is a canonical-JSON sidecar written by the
offline harness; its SHA-256 is computed, not embedded. Binding `evidence_sha256`
into the publication `intent.json` needs a staging schema bump
(`STAGING_SCHEMA_VERSION`, strict field sets at `model3d_publication.py:1311-1314`, currently version 3)
and belongs to the live-wiring slice.

**D5. Which rows get object evidence.** JSON TypeTree objects that reach the
candidate: AnimationClip (74), GameObject (1), Material (21), Avatar (90)
(`unity_objects.py:44-52`). FBX model/textures get byte-level evidence only.
Images and other legacy outputs are not covered.

## 4. Design

### 4.1 unity-rs Python surface (Stage U)

Facts from the Rust side: `UnityFsSnapshotLoad` exposes the collection only by
shared reference; `Region` is `Arc`-backed, so cloning the collection is cheap;
`Studio::from_collection` takes an owned collection. The binding can therefore
build `studio = Studio::from_collection(load.collection().clone())` and copy the
entry rows out; the pairing is then by construction inside the binding.

Proposed surface (names are placeholders for the unity-rs review):

```python
class UnityFsSnapshot:                      # immutable
    @staticmethod
    def load(data: bytes, expected_sha256: bytes, *, unity_version: str,
             label: str, budget: Mapping[str, int] | None = None) -> "UnityFsSnapshot": ...
    studio: UnityRs                          # same class the adapter already wraps
    sha256: bytes                            # verified by the loader against the owned bytes
    size: int
    entries: tuple[UnityFsLoadedEntry, ...]  # entry_ordinal, entry_size, kind, file_index|resource_index
    def file_index_for_entry(self, entry_ordinal: int) -> int | None: ...
    def entry_ordinal_for_file(self, file_index: int) -> int | None: ...
    usage: UnityFsRuntimeUsage
    budget: Mapping[str, int]                # EFFECTIVE limits after the loader's clamp
```

Requirements for that PR (acceptance, not implementation):

- Keyword/`Mapping` budget only lowers limits; a value above the default raises
  `ValueError` instead of being clamped silently, and the effective budget is
  readable so the evidence records what actually applied.
- Typed exceptions for `DigestMismatch`, `BudgetExceeded(category)`,
  `UnsupportedInput(kind)`, `Load`; no partial object is ever returned.
- Releases the GIL during the load (existing `py.detach` pattern).
- No Python-reachable method may mutate or rebuild the collection or the
  mapping (a grep of the Python crate finds `&mut self` only on three
  iterators and a writer). Reviewed and covered by a test, because the mapping is only
  meaningful for the exact collection it was captured with.
- Differential test: for the same bytes, `UnityFsSnapshot.studio` and
  `UnityRs.from_bytes` give identical `objects()` and `read_type_tree_json`.
- `tools/check_python_api_surface.py` currently classifies the loader as
  "intentionally not wired to Python"; reclassify. Node classification stays.
- `.pyi`, `REWRITE_STATUS.md`, and a version bump are the maintainer's release step.

### 4.2 Snapshot acquisition (updater)

One helper, used only on the opt-in path:

1. `os.open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)`; `fstat` must be a regular
   file; size must be `0 < size ≤ maximum_snapshot_bytes` (hard cap 512 MiB).
   Follow the component checks of `model3d_rclone._check_path_components` /
   `_open_pinned_file` (`model3d_rclone.py:345-398`) by lifting the generic parts
   into `updater/security.py` rather than importing private rclone helpers. Its
   rclone-specific mode and ownership checks, and its rejection of group/world-
   writable ancestors, are rclone policy; applying the last one to the bundle
   cache is an open question (§8.6).
2. Read exactly `size` bytes, then require a further read to return EOF
   (detects growth). Re-`fstat`; `st_dev`, `st_ino`, `st_size`, `st_mtime_ns`
   must be unchanged. This is a best-effort tripwire; **the digest is what is
   trusted**, not the stat tuple.
3. `data = bytes(...)`, `digest = sha256(data)`. The UnityFS declared size must
   equal `len(data)` (same rule as `net/integrity.py:53`).
4. `UnityFsSnapshot.load(data, digest, ...)`; the loader hashes the owned bytes
   again, and the Python side asserts `snapshot.sha256 == digest`.

### 4.3 Evidence schema v1

One document per bundle extraction attempt. Canonical JSON (sorted keys, UTF-8,
no insignificant whitespace). Hex digests are lowercase 64 characters. No
absolute paths appear anywhere.

```jsonc
{
  "schema": "sekai.model3d.evidence/1",
  "snapshot": {
    "sha256": "…", "size": 123456,
    "origin": "extraction_read",                 // v1: only this value
    "observed": {"st_size": 123456, "st_mtime_ns": 1, "st_dev": 1, "st_ino": 1}, // tripwire data, not identity
    "loader": {"name": "unity-rs.load_unityfs_v8_snapshot", "version": "0.8.0",
               "budget": {…effective…}, "usage": {…}},
    "unity_version": "<project UNITY_VERSION>"
  },
  "entries": [                                   // verbatim from the real loader
    {"entry_ordinal": 0, "entry_size": 99, "kind": "resource", "resource_index": 0},
    {"entry_ordinal": 1, "entry_size": 12, "kind": "serialized_file", "file_index": 0}
  ],
  "objects": [                                   // only objects whose output was written
    {
      "row": 0,
      "entry_ordinal": 1, "file_index": 0, "path_id": 7, "class_id": 74,
      "unity_type": "AnimationClip",
      "native_json": {"sha256": "…", "size": 4096},       // raw read_type_tree_json bytes
      "transform": {"id": "orjson.loads+orjson.dumps(OPT_INDENT_2)", "orjson": "3.x"},
      "payload": {"sha256": "…", "size": 8123}            // bytes handed to the staging writer
    }
  ],
  "outputs": [                                   // filled when publication stages artifacts
    {"key": "<bundle>/model3d-clips/0-7.anim", "role": "data", "size": 8123, "sha256": "…",
     "binding": "payload_identical", "sources": [0]},
    {"key": "<bundle>/fbx/model.fbx", "role": "data", "size": 1, "sha256": "…",
     "binding": "bytes_only", "digest_origin": "post_write_read", "sources": []},
    {"key": "<bundle>/model.json", "role": "manifest", "size": 1, "sha256": "…",
     "binding": "derived", "inputs": ["<bundle>/fbx/model.fbx"], "sources": []}
  ],
  "writes": [                                    // one per upload() call
    {"order": 0, "target_digest": "…", "key": "…", "sha256": "…", "size": 8123,
     "outcome": "returned"}                      // "returned" | "raised"; not remote durability
  ],
  "coverage": {"proven": false},
  "limits": ["…fixed non-claims, see §5…"]
}
```

Invariants the validator enforces (each is a test):

- **I1** `snapshot.sha256` = loader digest = digest of the bytes read; sizes equal.
- **I2** For every object, `entries[entry_ordinal].kind == "serialized_file"` and
  its `file_index` equals the row's `file_index`; the ordinal comes from the
  loader mapping, never from an index formula.
- **I3** `(file_index, path_id)` unique across rows; rows reference no resource entry.
- **I4** `payload.sha256` is computed on the very `bytes` object passed to the
  writing call, in the same scope as the write (no recomputation from disk).
- **I5** `native_json` and `payload` are distinct fields; the validator never
  claims they are equal. `transform` is mandatory.
- **I6** `payload_identical` ⇒ exactly one source row and
  `output.sha256 == objects[row].payload.sha256`. `bytes_only` ⇒ no sources and a
  `digest_origin` of `post_write_read`. `derived` ⇒ no object sources.
- **I7** Output keys unique (also case-folded, as publication does).
- **I8** `coverage.proven` must be `false`; a document with `true` is invalid.
- **I9** `evidence_sha256 = sha256(canonical bytes)`, computed by the consumer.
- **I10** Last-writer-wins: a later write to the same output path supersedes the
  earlier object row (mirrors the fact filtering at `unity_objects.py:801-808`).

### 4.4 Capture sites

- **Snapshot / entries** — at the opt-in load in `_extract_bundle_files_sync`
  (`sync_worker.py:665`), replacing only the construction of the environment;
  `UnityRsEnvironment(snapshot.studio)` keeps every downstream call unchanged.
- **Object rows + payload digest** — at the two serialization sites. Both must be
  changed to *serialize once and write those bytes*: non-container clips
  (`_prepare_animation_clip_exports` → `_PreparedAnimationClip.payload` →
  `:398`) already do; container clips and other typetree objects re-serialize in
  `_extract_unknown_object` (`:605`), so that function must take or return the
  payload it hashes. The `native_json` digest is taken from the raw bytes returned
  by `read_type_tree_json` before `orjson.loads` (`unity_rs_adapter.py:544`);
  `UnityRsObject.read_typetree()` returns only the parsed dict today, so the
  adapter needs an opt-in variant that also returns that digest.
- **Rows are recorded after the write succeeds**, with the same rollback rule as
  `_write_non_container_animation_clips` (`:433-435`).
- **Output rows** — in `model3d_publication` right after `_make_artifact`
  (`:416`) and for the manifest and index payloads, so the digests come from the
  exact `_Artifact` objects that will be staged. The staged `intent.json` already
  records `{role,key,size,sha256}` per artifact (`:126-136`); the evidence output
  rows must equal those.
- **Writes** — see 4.5.

### 4.5 Writer-boundary verification

`_upload_callback` (`model3d_pipeline.py:1305`) is the last point where the exact
`payload` object is known. When evidence is on it is wrapped by a verifier that,
for every `(target_digest, key, payload)`:

1. rejects a non-`bytes` payload (same rule as `model3d_rclone.py:786`);
2. computes `sha256(payload)` and `len(payload)` on that object;
3. requires exactly one output row for `key` with equal digest and size, else
   raises `Model3DEvidenceError` **before** calling `_write_payload_to_target`;
4. calls the writer with the same object, then appends a `writes` row
   (`returned` or `raised`).

`bytes` is immutable, so hash-then-pass on one object has no TOCTOU. A receipt
means "these bytes were handed to this target's writer", not that the remote now
holds them.

### 4.6 Producer reread (H5)

Today: `validate_contained_file(root, rel).read_bytes()`. On the evidence path,
replace with one pinned open (4.2 steps 1–2, relative to the extraction root),
read, then require `sha256(read) == recorded payload/output digest` and equal
size; otherwise raise. Replacement with different content, in-place modification,
truncation and symlink swaps all fail the digest or the open. Replacement with
identical bytes passes and is harmless by construction.

Alternative considered: skip the reread and build `BundlePublication.files` from
the in-memory payloads. Rejected for v1: it changes the producer's contract and
holds every payload (including FBX) in memory; the verified reread keeps the
producer shape and fails closed.

### 4.7 Race matrix

| Window | Today | With the evidence path | Residual |
| --- | --- | --- | --- |
| Download validate → open by parser | header check only; unobserved replacement | digest recorded at read; with `download_stream` origin, compared to the download digest | with only `extraction_read`, replacement before extraction is **not** detected |
| Path-mode parse reads the file lazily | in-place change mid-parse is not detected | parser sees one owned `bytes`; digest covers exactly it | none within the process |
| Producer validate → `read_bytes` | two resolutions, no digest | one pinned open + digest compare | same-content replacement (harmless) |
| Output file replaced between write and reread | undetected | digest mismatch → fail | none |
| Later writer overwrites an output path (FBX, post-processing) | facts filtered by path | reread digest ≠ recorded digest → fail; I10 | a later writer with identical bytes |
| `upload()` argument differs from evidenced bytes | no check | verifier fails before the writer is called | none |
| Two updater hosts/processes share an extraction root | unprotected | unprotected | out of scope (step 5) |
| Same-uid process rewriting bundle **and** sidecar | unprotected | unprotected | out of threat model; evidence is a hash record, not a signature |

### 4.8 Failure matrix (opt-in on)

| Event | Result |
| --- | --- |
| Short read, growth, stat tuple changed, declared size ≠ length | `Model3DEvidenceError`; no evidence file |
| Loader `DigestMismatch` / `BudgetExceeded` / `UnsupportedInput` / `Load` | `Model3DEvidenceError` carrying the category; no fallback load |
| Row cannot be mapped to a `serialized_file` entry | error |
| Writer-verifier or producer-reread mismatch | error, nothing handed to the writer |
| Everything verifies | candidate produced as today; `require_proven_animation_coverage` still refuses |

## 5. What this does not prove

Carried verbatim into `limits` in every document:

- The mapping is a position, not an identity or a completeness statement.
- Native TypeTree JSON is not the final payload; `transform` is recorded, not proven equivalent.
- Entry paths, names and payload hashes are not identities; duplicates are separate rows.
- Resources are not resolved to the serialized files that reference them.
- Serialized externals and `AssetBundle.dependencies` are not interpreted.
- The bundle, any object set and the AnimationClip set are **not** claimed complete.
- Budget figures are logical reservations, not process memory.
- A `writes` receipt is not remote durability.
- `bytes_only` artifacts have no object binding and a post-hoc digest.

## 6. Acceptance tests (mutation-style)

Each must fail when the corresponding guard is removed:

1. Mapping: a reordered fixture (resource first, two serialized entries) yields
   ordinals `1/2` and `file_index` `0/1`; an evidence builder that uses the
   ordinal as `file_index` fails I2.
2. Duplicate entry paths and identical payloads stay separate rows.
3. Replace the bundle file after the read: evidence still describes the read bytes
   (digest of the original), and the producer reread of a replaced *output* fails.
4. Flip one byte of an output between write and reread → digest mismatch.
5. Make `upload()` receive different bytes than evidenced → verifier raises before
   the writer runs.
6. Container clip: the bytes hashed are the bytes written (no second
   serialization).
7. Overwrite of an output path by a later object supersedes the earlier row (I10).
8. Opt-in off: extraction outputs and facts identical to `main` (golden compare);
   the snapshot loader is never called.
9. `coverage.proven=true` document is rejected by the validator; the pipeline
   still raises `Model3DPipelineError` for unproven coverage with evidence present.
10. Real local JP bundles (skipped when absent, like the PR #98 samples): for every
    row `entry_ordinal_for_file(file_index)` is set and `snapshot.sha256` equals
    the file's SHA-256.

## 7. Rollout slices

1. **unity-rs**: Python binding (§4.1), version `0.8.0` by the maintainer. Independent.
2. **updater / pure**: `updater/model3d_evidence.py` (dataclasses, canonical JSON,
   validator, pinned-read helper, verifier) with tests on fakes. No wiring.
3. **updater / extraction seam**: opt-in capture in `unity_objects.py` /
   `sync_worker.py` (serialize-once), offline harness over the local cache.
4. **updater / publication seam**: output rows and writer verifier, producer
   verified reread. Still behind the flag and the default-off publication switch.
5. Separate decisions: `download_stream` origin; binding `evidence_sha256` into
   `intent.json`; live-pipeline failure policy; A2 (Rust-side read).

## 8. Open questions

1. **Decided:** D1 uses A1 (Python passes `bytes` plus the expected digest); the
   Rust-side read (A2) stays a later optimisation.
2. **Decided:** D3 is strict failure. The opt-in lane raises out of
   `_extract_bundle_files_sync`; a failed bundle does not degrade to "no model3d
   lane" and there is no fallback to the path loader.
3. **Decided:** D5 gives FBX and texture artifacts byte-level evidence only
   (`bytes_only`, no object rows).
4. Should slice 1 include a `default_budget()` accessor, or are the effective
   limits read back from the loaded snapshot enough?
5. Memory: the pool runs several extract workers; A1 holds the bundle at least
   twice. Not measured; needs a measurement on the largest cached bundle before
   the live-wiring slice.
6. Does the bundle cache directory have to satisfy the rclone-style "no
   group/world-writable ancestor" rule for the pinned read, or only be a real
   directory chain without symlinks (what `validate_contained_file` checks today)?
