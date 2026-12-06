"""Where recorded capabilities live, and how every entry point loads them."""

from pathlib import Path

from src.schema import Artifact

ARTIFACTS_DIR = Path(__file__).resolve().parents[1] / "artifacts"


def artifact_path(capability: str) -> Path:
    return ARTIFACTS_DIR / f"{capability}.json"


def load_artifact(capability: str) -> Artifact:
    return Artifact.model_validate_json(artifact_path(capability).read_text())


def load_all_artifacts() -> dict[str, Artifact]:
    artifacts = [Artifact.model_validate_json(p.read_text()) for p in sorted(ARTIFACTS_DIR.glob("*.json"))]
    return {a.capability_id: a for a in artifacts}
