# Model3D opt-in Python evidence path (Issue #100, step 4) — design

Status: **updater slices 2–4 are implemented behind explicit opt-in parameters
(§7); the unity-rs binding (slice 1) and every live caller (slice 5) are not.**
D1 (A1), D3 (strict failure) and D5 (byte-level FBX evidence) were decided in
review; §8 lists what is still open. Written against `origin/main` at `920034e`
(updater, `unity-rs==0.7.1`) and unity-rs `main`. Line numbers are from that
updater commit; they describe the code before this work.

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

1. `model3d_evidence.read_pinned_file(root, relative)` opens every component below
   `root` relative to its parent with `O_NOFOLLOW | O_CLOEXEC` (a symlink anywhere
   below `root` is refused), `fstat` must be a regular file and its size at most
   `MAXIMUM_SNAPSHOT_BYTES` (512 MiB). The helper lives in `model3d_evidence.py`
   rather than `updater/security.py`; it does not check `root`'s own ancestors (the
   caller's job, as for `validate_contained_file`) and it accepts an empty file,
   because a zero-length bundle is already refused by the UnityFS header check in
   step 3. rclone's mode, ownership and group/world-writable-ancestor policy is not
   applied (open question §8.6).
2. Read exactly `size` bytes, then require a further read to return EOF
   (detects growth). Re-`fstat`; `st_dev`, `st_ino`, `st_size`, `st_mtime_ns`
   must be unchanged. This is a best-effort tripwire; **the digest is what is
   trusted**, not the stat tuple.
3. `data = bytes(...)`, `digest = sha256(data)`. The UnityFS header must be valid and
   its declared size must equal `len(data)` (`net/integrity.validate_unityfs_header`,
   the rule `validate_unityfs_bundle` applies to a download).
4. `UnityFsSnapshot.load(data, digest, ...)`; the loader hashes the owned bytes
   again, and the Python side refuses a snapshot whose digest or size differs. The
   loader record (name, version, budget, usage) and the entry table are validated
   by constructing the collector inside `acquire_bundle_snapshot`, before any output
   is written; a loader that does not report its version is refused.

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
    "loader": {"name": "unity-rs.UnityFsSnapshot.load", "version": "0.8.0",
               "budget": {…effective…}, "usage": {…}},
    "unity_version": "<project UNITY_VERSION>"
  },
  "entries": [                                   // verbatim from the real loader
    {"entry_ordinal": 0, "entry_size": 99, "kind": "resource",
     "file_index": null, "resource_index": 0},
    {"entry_ordinal": 1, "entry_size": 12, "kind": "serialized_file",
     "file_index": 0, "resource_index": null}
  ],
  "objects": [                                   // only objects whose output was written
    {
      "row": 0,
      "path": "<extraction-root-relative output path>",   // links the row to its output file
      "entry_ordinal": 1, "file_index": 0, "path_id": 7, "class_id": 74,
      "unity_type": "AnimationClip",
      "native_json": {"sha256": "…", "size": 4096},       // UTF-8 of the JSON text read_type_tree_json returned
      "transform": {"id": "orjson.loads+orjson.dumps(OPT_INDENT_2)", "version": "3.x"},
      "payload": {"sha256": "…", "size": 8123}            // bytes handed to the staging writer
    }
  ],
  "outputs": [                                   // filled when publication stages artifacts
    {"key": "<bundle>/model3d-clips/0-7.anim", "role": "data", "size": 8123, "sha256": "…",
     "binding": "payload_identical", "sources": [0], "inputs": [], "digest_origin": null},
    {"key": "<bundle>/fbx/model.fbx", "role": "data", "size": 1, "sha256": "…",
     "binding": "bytes_only", "sources": [], "inputs": [], "digest_origin": "post_write_read"},
    {"key": "<bundle>/model.json", "role": "manifest", "size": 1, "sha256": "…",
     "binding": "derived", "sources": [], "inputs": ["<bundle>/fbx/model.fbx"],
     "digest_origin": null},
    {"key": "model3d-manifest/v1/index.json", "role": "index", "size": 1, "sha256": "…",
     "binding": "derived", "sources": [], "inputs": [], "digest_origin": null}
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
- **I6** `payload_identical` ⇒ exactly one source row, `output.sha256 ==
  objects[row].payload.sha256` and `output.key == objects[row].path` (a row is
  bound to the file it produced, not merely to equal bytes). `bytes_only` ⇒ no
  sources and a `digest_origin` of `post_write_read`. `derived` ⇒ no object
  sources. A `data` output is never `derived`; a `manifest` or `index` output
  always is.
- **I7** Output keys unique (also case-folded, as publication does).
- **I8** `coverage.proven` must be `false`; a document with `true` is invalid.
- **I9** `evidence_sha256 = sha256(canonical bytes)`, computed by the consumer.
- **I10** Last-writer-wins: a later write to the same output path supersedes the
  earlier object row (mirrors the fact filtering at `unity_objects.py:801-808`).
- **I11** At most one `index` output, and it is `derived`. Its `inputs` stay empty
  because the full-history index also depends on the historical inventory, which
  the evidence does not record (a fixed `limits` entry says so).
- **I12** An object row's `class_id` and `unity_type` must be one of the
  evidence-eligible pairs: 1 `GameObject`, 21 `Material`, 74 `AnimationClip`,
  90 `Avatar`.

### 4.4 Capture sites

- **Snapshot / entries** — `extract/model3d_snapshot.py::acquire_bundle_snapshot`,
  called from `_extract_bundle_files_sync` only when `collect_model3d_evidence` is
  set (which also requires `collect_model3d_facts`). It does one pinned read,
  checks the UnityFS header against `len(data)` (`net/integrity.py` now exposes
  `validate_unityfs_header`), hashes, calls `unity_rs_adapter.load_bundle_snapshot`
  and refuses a loader that reports another digest or size. Any failure raises
  `Model3DEvidenceError`; there is no path-loader fallback. The loader record is
  validated here, before extraction writes anything. The returned
  `UnityRsEnvironment` replaces the one `_load_unity_bundle` would have built, so
  every downstream call is unchanged.
- **Payload and native digests, at the write** — `_extract_unknown_object` keeps one
  `payload` object, writes it, and takes `Digest.of(payload)` in the same scope;
  non-container clips digest `_PreparedAnimationClip.payload`, the object the staged
  file was written from. The native digest comes from
  `UnityRsObject.read_typetree_with_digest()`, which digests the UTF-8 of the JSON
  text `read_type_tree_json` returned (the binding returns `str`) before
  `orjson.loads`. A container clip is read once in preflight and its digest travels
  with the tree. Digests, not bytes, are kept, so a large payload need not stay alive.
  Only `AnimationClip`, `GameObject`, `Material` and `Avatar` (`EVIDENCE_FACT_TYPES`)
  are captured; an eligible object that was not fully observed raises.
- **Rows follow the facts** — the worker returns a picklable `ExtractionCapture`
  (snapshot, entries, captures keyed by output path). After `extract_asset_bundle`
  has filtered the facts to the files that survived cleanup,
  `_finalize_model3d_evidence` builds the `EvidenceCollector` with one row per
  surviving eligible fact and refuses a fact whose capture is missing or names
  another object or type. A later writer, a cleanup or the FBX export therefore
  cannot leave a row describing bytes that are gone (I10).
- **Output rows** — data files are recorded by the producer (4.6), which knows each
  file's binding; manifests and the index are recorded by
  `model3d_publication._bind_evidence_outputs` from the very `_Artifact` objects that
  will be staged, before anything is staged. Its inputs for a manifest are the keys of
  the files the manifest references. The staged `intent.json` already records
  `{role,key,size,sha256}` per artifact (`:126-136`); the evidence rows equal those.
- **Writes** — see 4.5.

### 4.5 Writer-boundary verification

`publish_model3d_transaction(..., evidence=collector)` wraps its `upload` callable in
`VerifyingUpload` once the artifacts are final and before anything is staged. The
callable the pipeline passes (`_upload_callback`) is therefore wrapped without being
changed. The bytes it sees are the ones re-read from the staged files, so the check
also covers staging→upload. For every `(target_digest, key, payload)`:

1. rejects a non-`bytes` payload and a malformed target digest;
2. requires exactly one output row for `key` with equal digest and size, else raises
   `Model3DEvidenceError` **before** calling the writer;
3. calls the writer with the same object and appends a `writes` row (`returned`, or
   `raised` when it raised);
4. treats any non-`None` return (an awaitable included) as a failed write: it is
   receipted as `raised` and `Model3DEvidenceError` is raised.

Before staging, `_bind_evidence_outputs` also requires the recorded data keys to equal
the data artifacts exactly and every recorded digest to match the staged bytes, so a
mismatch leaves no stage and no state change. A collector describes one attempt and
cannot be reused. `bytes` is immutable, so hash-then-pass on one object has no TOCTOU.
A receipt means "these bytes were handed to this target's writer", not that the
remote now holds them. Legacy (non-model3d) uploads in the same attempt are outside it.

### 4.6 Producer reread (H5)

Today: `validate_contained_file(root, rel).read_bytes()`. On the evidence path,
replace with one pinned open (4.2 steps 1–2, relative to the extraction root),
read, then require `sha256(read) == recorded payload/output digest` and equal
size; otherwise raise. Replacement with different content, in-place modification,
truncation and symlink swaps all fail the digest or the open. Replacement with
identical bytes passes and is harmless by construction.

Implemented in `model3d_producer._read_evidenced_bytes`: an object-backed file is read
through `read_pinned_file` with the digest recorded when it was written (an object fact
without a row is refused); the FBX model and its textures have no earlier digest and are
recorded as `bytes_only` with `post_write_read`. Output rows are recorded only once the
candidate's `files` are assembled, so they equal the files published. Facts carrying an
unfinalized capture are refused. Only the rows whose file is published are read back: an
object row without a `payload_identical` output (a Material, GameObject or Avatar when no
FBX was written) is digested at write time and never re-read, which the eleventh `limits`
entry states.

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
- A derived output's inputs name only outputs of this attempt; the full-history index also
  depends on the historical inventory, which is not recorded here.
- An object row with no `payload_identical` output was digested when it was written and is
  not read back at publication.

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
   serialization). A second `orjson.dumps` would be byte-identical, so the test
   compares object identity (`is`) between what was digested and what was written.
7. Overwrite of an output path by a later object supersedes the earlier row (I10).
8. Opt-in off: the legacy serialization is pinned byte for byte, the snapshot
   loader is never called, `read_typetree_with_digest` is never called, and the
   files, facts and exported paths equal those of an evidence-on run.
9. `coverage.proven=true` document is rejected by the validator; the pipeline
   still raises `Model3DPipelineError` for unproven coverage with evidence present.
10. Real local JP bundles (skipped when absent, like the PR #98 samples): for every
    row `entry_ordinal_for_file(file_index)` is set and `snapshot.sha256` equals
    the file's SHA-256. **Not implemented: it needs the slice 1 binding.**

Tests 1–2 and 9 (validator) are in `tests/model3d_evidence_test.py`; 3–4 in
`tests/model3d_evidence_producer_test.py` and `tests/model3d_evidence_extraction_test.py`;
5 in `tests/model3d_evidence_publication_test.py` and `tests/model3d_pipeline_test.py`;
6–8 and the pipeline half of 9 in `tests/model3d_evidence_extraction_test.py`. The
adapter's conversion of a snapshot and the TypeTree digest are in
`tests/model3d_evidence_adapter_test.py`. The loader in all of them is a stand-in for
the binding, so none exercises the real one.

## 7. Rollout slices

1. **unity-rs**: Python binding (§4.1), version `0.8.0` by the maintainer. Independent.
   **Not started.** `unity_rs_adapter.load_bundle_snapshot` is written against the
   placeholder names of §4.1 (`unity_rs.UnityFsSnapshot.load`, `.studio`, `.sha256`,
   `.size`, `.entries`, `.budget`, `.usage`) and raises while the installed unity-rs
   has no such class; adjust that one function when the real surface exists.
2. **updater / pure**: `updater/model3d_evidence.py` (dataclasses, canonical JSON,
   validator, pinned-read helper, verifier) with tests on fakes. **Done.**
3. **updater / extraction seam**: opt-in capture in `unity_objects.py` /
   `sync_worker.py` / `extract/bundle.py` and the snapshot acquisition. **Done**,
   reachable only through `collect_model3d_evidence=True`. The offline harness over
   the local cache is not written: it needs slice 1.
4. **updater / publication seam**: output rows and writer verifier
   (`publish_model3d_transaction(..., evidence=)`, plumbed through
   `model3d_pipeline.publish_model3d_candidate` / `upload_model3d_artifact`), producer
   verified reread. **Done**, no live caller passes `evidence`.
5. Separate decisions: `download_stream` origin; binding `evidence_sha256` into
   `intent.json`; live-pipeline failure policy and the configuration switch that
   would pass the opt-in from `extract_single_bundle`; where the document is stored;
   A2 (Rust-side read).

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
