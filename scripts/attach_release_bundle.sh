#!/usr/bin/env bash
# Attach the deterministic operator bundle to a published stable release, once, then read it back.
# Usage: attach_release_bundle.sh vX.Y.Z sha256:<index digest> [qualification.json]
# Without a qualification record (n0 build) the record is derived from the exact registry index.
set -euo pipefail
tag=$1
digest=$2
record=${3:-}
repo=${GITHUB_REPOSITORY,,}
image="ghcr.io/$repo"
docker buildx imagetools inspect --raw "$image@$digest" > release-manifest.json
test "sha256:$(sha256sum release-manifest.json | cut -d' ' -f1)" = "$digest"
if [ -z "$record" ]; then
  record=release-qualification.json
  python - "$repo" "$tag" "$digest" > "$record" <<'PYTHON'
import json, sys
sys.path.insert(0, "scripts")
from verify_release_image import native_manifest_digest
repo, tag, digest = sys.argv[1:4]
index = json.load(open("release-manifest.json"))
print(json.dumps({"repository": repo, "tag": tag, "digest": digest,
                  "native": {a: native_manifest_digest(index, a) for a in ("amd64", "arm64")}}, indent=2))
PYTHON
fi
[ -f release-notes.md ] || gh api "repos/$repo/releases/tags/$tag" --jq .body > release-notes.md
python scripts/release_package.py --tag "$tag" --output-dir dist --image-digest "$digest" \
  --image-manifest release-manifest.json --qualification "$record" --release-notes release-notes.md
# Never replace published assets: an existing bundle stops the job.
if gh release view "$tag" --json assets --jq '.assets[].name' | grep -q '^SHA256SUMS$'; then
  echo "Bundle already attached to $tag; refusing to replace assets" >&2
  exit 1
fi
gh release upload "$tag" dist/*.tar.gz dist/SHA256SUMS dist/IMAGE_DIGEST
gh release download "$tag" --dir readback --pattern '*.tar.gz' --pattern SHA256SUMS --pattern IMAGE_DIGEST
cmp dist/SHA256SUMS readback/SHA256SUMS
cmp dist/IMAGE_DIGEST readback/IMAGE_DIGEST
for archive in dist/*.tar.gz; do cmp "$archive" "readback/$(basename "$archive")"; done
(cd readback && sha256sum -c SHA256SUMS)
