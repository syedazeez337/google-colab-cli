#!/usr/bin/env sh
set -eu

REPO="syedazeez337/google-colab-cli"
VERSION="${COLAB_CLI_VERSION:-latest}"
PYTHON_VERSION="${COLAB_CLI_PYTHON:-3.12}"

if ! command -v uv >/dev/null 2>&1; then
  echo "[colab] Installing prerequisite: Astral uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

if [ "$VERSION" = "latest" ]; then
  API_URL="https://api.github.com/repos/$REPO/releases/latest"
else
  case "$VERSION" in
    v*) TAG="$VERSION" ;;
    *) TAG="v$VERSION" ;;
  esac
  API_URL="https://api.github.com/repos/$REPO/releases/tags/$TAG"
fi

echo "[colab] Fetching release metadata from $REPO ($VERSION)..."
RELEASE_JSON="$(curl -fsSL -H "User-Agent: google-colab-cli-installer" -H "Accept: application/vnd.github+json" "$API_URL")"

WHEEL_URL="$(printf '%s' "$RELEASE_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(next((a["browser_download_url"] for a in d.get("assets",[]) if a["name"].endswith(".whl")), ""))')"
WHEEL_NAME="$(printf '%s' "$RELEASE_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(next((a["name"] for a in d.get("assets",[]) if a["name"].endswith(".whl")), ""))')"
SUMS_URL="$(printf '%s' "$RELEASE_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(next((a["browser_download_url"] for a in d.get("assets",[]) if a["name"] == "SHA256SUMS.txt"), ""))')"

if [ -z "$WHEEL_URL" ]; then
  echo "[colab] Error: no .whl asset found in release." >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "[colab] Downloading $WHEEL_NAME..."
curl -fsSL "$WHEEL_URL" -o "$TMP_DIR/$WHEEL_NAME"

if [ -n "$SUMS_URL" ]; then
  curl -fsSL "$SUMS_URL" -o "$TMP_DIR/SHA256SUMS.txt"
  EXPECTED="$(grep -F "$WHEEL_NAME" "$TMP_DIR/SHA256SUMS.txt" | awk '{print $1}')"
  if command -v sha256sum >/dev/null 2>&1; then
    ACTUAL="$(sha256sum "$TMP_DIR/$WHEEL_NAME" | awk '{print $1}')"
  else
    ACTUAL="$(shasum -a 256 "$TMP_DIR/$WHEEL_NAME" | awk '{print $1}')"
  fi
  if [ "$ACTUAL" != "$EXPECTED" ]; then
    echo "[colab] Error: SHA-256 mismatch! Expected $EXPECTED, got $ACTUAL" >&2
    exit 1
  fi
  echo "[colab] SHA-256 verified ($ACTUAL)."
fi

echo "[colab] Installing via uv tool (Python $PYTHON_VERSION)..."
uv tool install --force --python "$PYTHON_VERSION" "$TMP_DIR/$WHEEL_NAME"
echo "[colab] Done! Run 'colab version' (upgrade: 'colab update --install', uninstall: 'uv tool uninstall google-colab-cli')."
