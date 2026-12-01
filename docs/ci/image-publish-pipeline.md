# CI image publishing and promotion

`publish-images.yml` builds the Accounts and Keycloak images on native amd64
and arm64 runners. `build-multiarch-image.yml` pushes each architecture to GHCR
by digest, then publishes the multi-architecture index under the commit SHA,
`v<version>`, and `latest`. A regular manual run rebuilds both images from the
selected ref and updates the shared tags. Manual runs do not create draft
releases.

## Choose the images to build

On a push to `main`, `select-image-builds.sh` compares each image's inputs
between the source revision in the current record and the pushed commit. An
image is built when its inputs changed since the image in the record was built,
or when that revision is not an ancestor of the pushed commit. The next push
rebuilds a change that a failed or cancelled run never recorded. Until the first record exists, pushes build nothing. A manual run on
`main` builds both images and can write the first record. A change to `pyproject.toml` alone selects only
the Accounts image. A change to `package.json` and `package-lock.json` selects
both.

## Record the image pair

On `main`, the **Record image pair** job waits for all selected image jobs to
succeed and then commits `pair.yaml` to the `kargo/accounts-pairs` branch with
the pair publisher GitHub App. The job does not write a record after a failed
or cancelled image job. The publisher writes a single-file commit that
fast-forwards the branch. The branch rulesets restrict who can create, update,
delete, or rewrite it.

`pair.yaml` holds exactly these fields. The top-level `revision` is the `main`
commit that ran the workflow. `version` comes from `pyproject.toml` without the
`v` prefix, and `run` is the `publish-images` run number. The `accounts` and
`keycloak` entries each hold the GHCR repository in `image`, its `sha256:`
multi-architecture index `digest`, and the source commit in `revision`.

For each image built in the run, the job uses the index digest written by
`imagetools create`. An image not built in the run keeps the digest and source
revision from the previous record. Before writing, the job reads every digest
from GHCR by its immutable reference. It checks that each index covers
linux/amd64 and linux/arm64 and that its revision annotation matches the
record. The job refuses to write if the branch moved after the images were
selected or if the current record does not match the record schema. If a run
reproduces the current record for the same commit, the job writes nothing.

After a successful push run records a pair, `draft-release.yml` creates a
GitHub draft release pinned to that push commit, unless a bot-authored
`r-NNNN` release for that commit already exists. It assigns the next `r-NNNN`
number above existing releases and tags. Deleting an untagged draft can free
its number for reuse.

## Seed the first record

Choose the verified pair to seed: the Accounts and Keycloak index digests of a
Freight that is verified in `tb-stage` and current in `tb-dev` and `tb-stage`.
Compare both digests with the overlays that Argo CD synced in both
environments. In GitHub Actions, run `publish-images` on `main` with
`seed_pair` enabled and both `seed_accounts_digest` and `seed_keycloak_digest`
set. The run skips both image builds. It records each digest with the revision
annotation of its index, provided both revisions are ancestors of the
dispatched commit. The seed creates no draft release. With a record already on
the branch, a seed only succeeds as a no-op for the same image pair. Read
`pair.yaml` at the recorded commit and compare both digests and revisions again
before switching the Kargo Warehouse to the branch.

## Verify and promote

The `accounts-pair` Warehouse in the Kargo Accounts project polls the newest
commit on `kargo/accounts-pairs` every five minutes. It creates Freight only
for the commit at the branch tip when it polls. If two records are written
between polls, the earlier one gets no Freight. Promotions use both digests
from the record commit's `pair.yaml`. Freight from the earlier image
subscriptions still promotes with its stored image digests. Freight promotes
automatically to `tb-dev`. Once verified there, it is eligible for automatic
promotion to `tb-stage`.
[Kargo Accounts project](https://kargo.pi.thunderbird.net/project/tb-accounts)

Run `e2e-tests-browserstack-stage.yml` manually from GitHub Actions. The suite
tests the live stage endpoint. Check Kargo promotion history against the test
run times to confirm the matching Freight stayed current throughout the suite.
A new dispatch can replace one pending run while another is running.

Publish the draft after the matching Freight is verified in `tb-stage`.
`promote-release-to-tb-prod.yml` finds the record whose top-level `revision`
matches the pinned release commit. It stops if more than one record has that
revision. In that case, release a newer commit instead. The workflow requires
exactly one Freight in `tb-accounts` carrying that record commit. It waits for
that Freight to be verified in `tb-stage`. It stops at once if Kargo created
Freight from a later record instead. Before requesting promotion to `tb-prod`,
it checks that each image's source revision descends from the revision of the
same image in the current `tb-prod` Freight. If there is no matching record or
verified Freight, leave the draft unpublished and coordinate with the Kargo
operator.

GitHub runs the workflow from the tagged release commit. Drafts pinned to
commits before the record lookup was introduced still use the image-digest
lookup and cannot match record Freight. Leave those drafts unpublished.
[Release event reference](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#release)
[Workflow execution reference](https://docs.github.com/en/actions/concepts/workflows-and-actions/workflows)

## Recover a failed publish or a missing draft

In Actions, check both `publish-images` and `draft-release` for the intended
commit. A failed or cancelled image job leaves the previous record in place
even if its sibling already moved a GHCR tag. Rerun `publish-images` for that
commit, or publish the fix on `main`. The next push to `main` also rebuilds the
image whose change was never recorded. Check for newer runs before retrying,
since an old build can move shared tags back even if its record write is
refused.

A successful push that built neither image creates no record or draft. If
the push wrote a record and the draft workflow failed, rerun the draft workflow
after resolving the error. If no draft workflow ran, coordinate with the Kargo
operator before retrying the image build. A manually authored draft fails the
production author check.

GitHub rejects the draft workflow's release request if the target SHA adds
or modifies workflow files relative to the current default branch. Rerunning
the draft job with the same target and branch state will fail again. Keep the
original target SHA and coordinate with the Kargo operator.
