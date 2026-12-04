#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_FOLDER=$DIR/../data/tts
ROOT_DIR="$(cd "$DIR/.." && pwd)"
export ROOT_DIR
source "$DIR/demo_language.sh"

source "${DIR}/download_helpers.sh"
cleanup_data_dir "$DATA_FOLDER"

# Determine the TTS image tag from docker-compose-tts.yaml (tts-client and gpt-sovits services)
TTS_COMPOSE_FILE="$DIR/../apps/docker-compose-tts.yaml"
IMAGE_TAG="$(compose_service_image "$TTS_COMPOSE_FILE" "$DIR/../envs/tts.env" tts-client)"
API_IMAGE_TAG="$(compose_service_image "$TTS_COMPOSE_FILE" "$DIR/../envs/tts.env" gpt-sovits)"
if [[ -z "${IMAGE_TAG:-}" ]]; then
  IMAGE_TAG="ghcr.io/haru-project/strawberry-tts:ros2"
fi
if [[ -z "${API_IMAGE_TAG:-}" ]]; then
  API_IMAGE_TAG="ghcr.io/haru-project/strawberry-tts-api:v0.2.1"
fi
if [[ -z "${API_IMAGE_TAG:-}" ]]; then
  IMAGE_TAG="ghcr.io/haru-project/strawberry-tts-api"
fi

mkdir -p "$DATA_FOLDER/configs"
mkdir -p "$DATA_FOLDER/ref_audio"
mkdir -p "$DATA_FOLDER/GPT_weights_mixed"
mkdir -p "$DATA_FOLDER/SoVITS_weights_mixed"

# Voices data
copy_with_tar "$IMAGE_TAG" \
  /opt/ros/jazzy/workspace/install/share/strawberry_tts_ros/configs \
  "$DATA_FOLDER/configs"
copy_with_tar "$IMAGE_TAG" \
  /opt/ros/jazzy/workspace/package_venv/lib/python3.12/site-packages/strawberry_tts/resources/ref_audio \
  "$DATA_FOLDER/ref_audio"
copy_with_tar "$IMAGE_TAG" \
  /opt/ros/jazzy/workspace/package_venv/lib/python3.12/site-packages/strawberry_tts/resources/weights/weight_refs_mixed.json \
  "$DATA_FOLDER/"

copy_with_tar "$IMAGE_TAG" /opt/ros/jazzy/workspace/package_venv/lib/python3.12/site-packages/strawberry_tts/resources/voice_gestures "$DATA_FOLDER/voice_gestures"

# Ukrainian uses its own model cache instead of the GPT-SoVITS weights below.
if [[ "$HARU_DEMO_LANGUAGE" == uk-UA ]]; then
  bash "$DIR/download_ukrainian_tts_data.sh"
  chmod -R a+rwX "$DATA_FOLDER"
  exit 0
fi

curl -L --fail -o "$DATA_FOLDER/GPT_weights_mixed/haru_default_v2_Pro-e20.ckpt" \
    "https://www.dropbox.com/scl/fi/hy8lfa46tc7zvkdkuz5w8/haru_default_v2_Pro-e20.ckpt?rlkey=ir82s0ovvvs7ldcnc36ywj9id&st=g29r7b4g&dl=1" \
    || { echo "Download failed: haru_default_v2_Pro-e20.ckpt"; exit 1; }

curl -L --fail -o "$DATA_FOLDER/GPT_weights_mixed/es_nacho_v2_pro-e15.ckpt" \
    "https://www.dropbox.com/scl/fi/y7ygc2b6991y8bnqoldk4/es_nacho_v2_pro-e15.ckpt?rlkey=vd9hhhijdus04p8dl7vui1r54&st=68kzv4av&dl=1" \
    || { echo "Download failed: haru_default_v2_Pro-e20.ckpt"; exit 1; }

curl -L --fail -o "$DATA_FOLDER/SoVITS_weights_mixed/haru_default_v2_ProPlus_e12_s492.pth" \
    "https://www.dropbox.com/scl/fi/t7tvg5h6cnpiz6vsf9io0/haru_default_v2_ProPlus_e12_s492.pth?rlkey=gbt0ldrz6ejw7rywi89ewziu3&st=0w3p20cz&dl=1" \
    || { echo "Download failed: haru_default_v2_ProPlus_e12_s492.pth"; exit 1; }

curl -L --fail -o "$DATA_FOLDER/SoVITS_weights_mixed/es_nacho_v2_pro_e8_s34752.pth" \
    "https://www.dropbox.com/scl/fi/ddttkv5mjt1625ca3rs1h/es_nacho_v2_pro_e8_s34752.pth?rlkey=uhzeanqxzzorm2hdqc5sfukcv&st=v0upet65&dl=1" \
    || { echo "Download failed: haru_default_v2_ProPlus_e12_s492.pth"; exit 1; }

# GPT‑SoVITS phoneme dictionary hotfix
docker run --rm "$API_IMAGE_TAG" cat /workspace/GPT-SoVITS/GPT_SoVITS/text/engdict-hot.rep > "$DATA_FOLDER/configs/pronunciation_dict.rep"

# Give permissions
chmod -R a+rwX "$DATA_FOLDER"
