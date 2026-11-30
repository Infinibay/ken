#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: ./install.sh [--project PATH] [--claude] [--codex] [--embed] [--embed-limit N] [--gpu|--no-gpu] [--no-bootstrap-uv]

Installs the ken CLI from this checkout using uv:

  uv tool install --editable <repo> --force --reinstall --refresh

Options:
  --project PATH      After installing the CLI, run `ken install PATH`.
  --claude            Pass `--claude` to `ken install` when --project is used.
  --codex             Pass `--codex` to `ken install` when --project is used.
  --embed             Pass `--embed` to `ken install` when --project is used.
  --embed-limit N     Pass `--embed-limit N` to `ken install` when --project is used.
  --gpu               Force installing onnxruntime-gpu alongside ken.
  --no-gpu            Disable automatic NVIDIA GPU detection (CPU-only).
  --no-bootstrap-uv   Fail if uv is not already installed.
  -h, --help          Show this help.
EOF
}

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project_path=""
install_flags=()
bootstrap_uv=1
gpu_mode="auto"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project)
      if [[ $# -lt 2 ]]; then
        echo "install.sh: --project requires a path" >&2
        exit 2
      fi
      project_path="$2"
      shift 2
      ;;
    --codex)
      install_flags+=(--codex)
      shift
      ;;
    --claude)
      install_flags+=(--claude)
      shift
      ;;
    --embed)
      install_flags+=(--embed)
      shift
      ;;
    --embed-limit)
      if [[ $# -lt 2 ]]; then
        echo "install.sh: --embed-limit requires a value" >&2
        exit 2
      fi
      install_flags+=(--embed-limit "$2")
      shift 2
      ;;
    --gpu)
      gpu_mode="on"
      shift
      ;;
    --no-gpu)
      gpu_mode="off"
      shift
      ;;
    --no-bootstrap-uv)
      bootstrap_uv=0
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "install.sh: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if ! command -v uv >/dev/null 2>&1; then
  if [[ "$bootstrap_uv" -eq 0 ]]; then
    echo "install.sh: uv is not installed; install uv or omit --no-bootstrap-uv" >&2
    exit 1
  fi
  echo "uv not found; installing uv with Astral's official installer..."
  if command -v curl >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- https://astral.sh/uv/install.sh | sh
  else
    echo "install.sh: need curl or wget to install uv" >&2
    exit 1
  fi
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

uv_extra_args=()
if [[ "$gpu_mode" == "on" ]]; then
  uv_extra_args+=(--with onnxruntime-gpu --with nvidia-cudnn-cu12)
elif [[ "$gpu_mode" == "auto" && "$(uname -s)" == "Linux" ]]; then
  if [[ -e /dev/nvidia0 ]] || command -v nvidia-smi >/dev/null 2>&1; then
    echo "NVIDIA GPU detected; enabling onnxruntime-gpu acceleration (use --no-gpu to disable)."
    uv_extra_args+=(--with onnxruntime-gpu --with nvidia-cudnn-cu12)
  fi
fi

echo "Installing ken from $repo_root..."
uv tool install --editable "$repo_root" "${uv_extra_args[@]}" --force --reinstall --refresh

# fastembed pulls the CPU `onnxruntime` package which shares the same `onnxruntime/`
# import directory as `onnxruntime-gpu`. Re-extract `onnxruntime-gpu` last so CUDA/ROCm
# providers are never clobbered by parallel wheel unpacking.
if [[ ${#uv_extra_args[@]} -gt 0 ]]; then
  ken_bin="$(command -v ken || echo "$HOME/.local/bin/ken")"
  if [[ -x "$ken_bin" ]]; then
    tool_python="$(head -n 1 "$ken_bin" | sed 's/^#!//')"
    if [[ -x "$tool_python" ]]; then
      uv pip install --python "$tool_python" --no-deps --reinstall onnxruntime-gpu >/dev/null
    fi
  fi
fi

if ! command -v ken >/dev/null 2>&1; then
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

if command -v ken >/dev/null 2>&1; then
  ken --version
else
  echo "install.sh: ken installed, but it is not on PATH." >&2
  echo "Add ~/.local/bin or ~/.cargo/bin to PATH, then run: ken --version" >&2
  exit 1
fi

if [[ -n "$project_path" ]]; then
  echo "Wiring ken into project: $project_path"
  ken install "$project_path" "${install_flags[@]}"
fi

echo "Done."
