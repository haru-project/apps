from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
STRAWBERRY_TTS_IMAGE = 'ghcr.io/haru-project/strawberry-tts:feature-multilingual'
REASONER_IMAGE = 'ghcr.io/haru-project/haru-agent-reasoner:feature-multilingual'
STRAWBERRY_TTS_API_IMAGE = (
    "ghcr.io/haru-project/strawberry-tts-api:v0.3.2-cu126"
)


def compose_image(
    compose_file: str,
    env_file: str,
    service: str,
    *,
    profile: str | None = None,
) -> str:
    command = [
        "docker",
        "compose",
        "-f",
        str(ROOT / compose_file),
        "--env-file",
        str(ROOT / env_file),
    ]
    if profile is not None:
        command.extend(("--profile", profile))
    command.extend(("config", "--format", "json", service))
    result = subprocess.run(
        command,
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    return json.loads(result.stdout)["services"][service]["image"]


@pytest.mark.parametrize("service", ("tts-client", "ros-node", "cerevoice-api"))
def test_strawberry_services_use_multilingual_image(service: str) -> None:
    assert (
        compose_image(
            "apps/docker-compose-tts.yaml",
            "envs/tts.env",
            service,
            profile="all",
        )
        == STRAWBERRY_TTS_IMAGE
    )


@pytest.mark.parametrize(
    "service",
    ("bt-forest", "reasoner", "context-manager", "execute-task-scenario", "execute-task-test"),
)
@pytest.mark.parametrize(
    ("env_file", "expected_image"),
    (
        ("envs/reasoner.env", REASONER_IMAGE),
        (
            "envs/demo-microphone-management.env",
            "ghcr.io/haru-project/haru-agent-reasoner:feature-perception-attention",
        ),
    ),
)
def test_reasoner_services_share_default_or_feature_image(
    service: str, env_file: str, expected_image: str
) -> None:
    assert (
        compose_image(
            "apps/docker-compose-reasoner.yaml",
            env_file,
            service,
            profile="*",
        )
        == expected_image
    )


def test_strawberry_api_stays_on_validated_v032_image() -> None:
    assert (
        compose_image(
            "apps/docker-compose-tts.yaml",
            "envs/tts.env",
            "gpt-sovits",
            profile="all",
        )
        == STRAWBERRY_TTS_API_IMAGE
    )


def test_multilingual_images_are_pullable_refs_and_no_local_builds_remain():
    assert not (ROOT / 'docker/multilingual').exists()
    assert not (ROOT / 'scripts/build_multilingual.sh').exists()
    assert not (ROOT / 'envs/demo.env').exists()
    assert not (ROOT / 'apps/docker-compose-tts-ukrainian.yaml').exists()
    for language in ('es', 'uk'):
        command = ['bash', str(ROOT / 'scripts/compose.sh'), 'all', '--language', language,
                   '--profile', '*', 'config', '--format', 'json']
        services = json.loads(subprocess.check_output(command, text=True))['services']
        for name in ('recognition', 'tts-client', 'ros-node', 'action-args', 'reasoner', 'episode-builder'):
            assert services[name]['image'].startswith('ghcr.io/haru-project/')
            assert services[name]['image'].endswith(':feature-multilingual')
            assert 'build' not in services[name]
