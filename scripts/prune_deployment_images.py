"""Prune superseded images after a successful UniTrack Cloud Run deployment."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
import re
import subprocess
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


TARGETS = {
    "testing": ("unitrack-testing", "university-portal-test"),
    "production": ("unitrack-61e76", "university-portal"),
}
REGION = os.environ.get("CLOUD_RUN_REGION", "asia-south1")
REPOSITORY = "cloud-run-source-deploy"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
INDEX_TYPES = {
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
}


def prune(environment):
    project, service = TARGETS[environment]
    repository = f"projects/{project}/locations/{REGION}/repositories/{REPOSITORY}"
    image = f"{REGION}-docker.pkg.dev/{project}/{REPOSITORY}/{service}"
    registry_api = "https://artifactregistry.googleapis.com/v1"
    run_api = f"https://{REGION}-run.googleapis.com/apis/serving.knative.dev/v1/namespaces/{project}"
    token = subprocess.check_output(
        ["gcloud", "auth", "print-access-token", f"--project={project}"], text=True, timeout=15
    ).strip()

    def request(url, method="GET"):
        request = Request(url, method=method, headers={"Authorization": f"Bearer {token}"})
        with urlopen(request, timeout=10) as response:
            return json.load(response)

    service_status = request(f"{run_api}/services/{service}")["status"]
    revision = service_status.get("latestReadyRevisionName")
    if not revision or revision != service_status.get("latestCreatedRevisionName"):
        raise ValueError("Cloud Run has a newer revision that is still pending or failed.")
    revision_status = request(f"{run_api}/revisions/{quote(revision, safe='')}")["status"]
    resolved = revision_status.get("imageDigest")
    if not resolved:
        containers = revision_status.get("containerStatuses", [])
        if len(containers) != 1:
            raise ValueError("Cloud Run did not report one resolved image digest.")
        resolved = containers[0]["imageDigest"]
    digest = resolved.removeprefix(f"{image}@")
    if not DIGEST.fullmatch(digest):
        raise ValueError("Cloud Run did not resolve a digest for the expected deployment image.")

    images = {}
    page_token = ""
    while True:
        query = urlencode({"pageSize": 1000, "pageToken": page_token})
        page = request(f"{registry_api}/{repository}/dockerImages?{query}")
        for item in page.get("dockerImages", []):
            uri = item["uri"]
            package_uri, _, version = uri.rpartition("@")
            if package_uri == image and DIGEST.fullmatch(version):
                images[version] = item
        page_token = page.get("nextPageToken")
        if not page_token:
            break

    package = f"{repository}/packages/{service}"
    latest = request(f"{registry_api}/{package}/tags/latest")["version"]
    if latest.rsplit("/", 1)[-1] != digest or digest not in images:
        raise ValueError("Artifact Registry's latest tag does not match the ready Cloud Run image.")

    # An OCI index can share manifests with an older image. Keep its entire tree.
    keep = {digest}
    pending = [digest]
    while pending:
        current = images[pending.pop()]
        manifests = current.get("imageManifests", [])
        if current.get("mediaType") in INDEX_TYPES and not manifests:
            raise ValueError("Artifact Registry did not return the latest image's index manifests.")
        for manifest in manifests:
            child = manifest["digest"]
            if child not in keep:
                keep.add(child)
                pending.append(child)

    cutoff = datetime.fromisoformat(images[digest]["uploadTime"].replace("Z", "+00:00"))
    candidates = [
        version for version, item in images.items()
        if version not in keep
        and not item.get("tags")
        and datetime.fromisoformat(item["uploadTime"].replace("Z", "+00:00")) < cutoff
    ]

    def delete(version):
        try:
            # Without force, the API also protects versions tagged after the listing.
            operation = request(f"{registry_api}/{package}/versions/{version}", method="DELETE")
            if "error" in operation:
                raise ValueError(f"Could not delete {version}: {operation['error']['message']}")
        except HTTPError as error:
            if error.code != 404:  # A concurrent cleanup can remove the same digest.
                raise

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = [executor.submit(delete, version) for version in candidates]
        for result in results:
            result.result()
    print(f"{service}: kept {digest} and queued deletion of {len(candidates)} superseded image(s).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=TARGETS)
    args = parser.parse_args()
    try:
        prune(args.environment)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Artifact Registry cleanup did not complete: {error}", file=sys.stderr)
        sys.exit(1)
