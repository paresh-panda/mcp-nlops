#!/usr/bin/env bash
# setup.sh — create and configure the mlops-demo Kind cluster
set -euo pipefail

CLUSTER_NAME="mlops-demo"
IMAGE_TAG="mcp-nlops:dev"
NAMESPACE="nlops"

# ── Helpers ────────────────────────────────────────────────────────────────────
info()  { echo "▶ $*"; }
ok()    { echo "✓ $*"; }
err()   { echo "✗ $*" >&2; exit 1; }

check_prereqs() {
  info "Checking prerequisites..."
  for cmd in kind kubectl docker; do
    command -v "$cmd" &>/dev/null || err "$cmd not found — install it first"
  done
  ok "kind / kubectl / docker found"
}

create_cluster() {
  if kind get clusters 2>/dev/null | grep -q "^${CLUSTER_NAME}$"; then
    ok "Cluster '${CLUSTER_NAME}' already exists — skipping create"
  else
    info "Creating Kind cluster '${CLUSTER_NAME}'..."
    kind create cluster --config kind-config.yaml
    ok "Cluster created"
  fi
  kubectl cluster-info --context "kind-${CLUSTER_NAME}"
}

build_image() {
  info "Building Docker image ${IMAGE_TAG}..."
  docker build -t "${IMAGE_TAG}" -f k8s/Dockerfile .
  ok "Image built"

  info "Loading image into Kind..."
  kind load docker-image "${IMAGE_TAG}" --name "${CLUSTER_NAME}"
  ok "Image loaded into cluster"
}

deploy_manifests() {
  info "Applying Kubernetes manifests..."
  kubectl apply -f k8s/namespace.yaml
  kubectl apply -f k8s/prometheus.yaml
  kubectl apply -f k8s/mcp-server.yaml
  kubectl apply -f k8s/ollama.yaml
  kubectl apply -f k8s/app.yaml
  ok "Manifests applied"
}

wait_for_ready() {
  info "Waiting for deployments to become ready (this may take a few minutes)..."
  for dep in prometheus mcp-server nlops-app; do
    kubectl rollout status deployment/"${dep}" -n "${NAMESPACE}" --timeout=120s
    ok "${dep} ready"
  done
  info "Waiting for Ollama (model pull can take ~5 min on first run)..."
  kubectl rollout status deployment/ollama -n "${NAMESPACE}" --timeout=600s
  ok "ollama ready"
}

print_summary() {
  echo ""
  echo "═══════════════════════════════════════════════════════════"
  echo " MCP NL Ops — Kind cluster ready"
  echo "═══════════════════════════════════════════════════════════"
  echo ""
  echo "  UI / API  →  http://localhost:8765"
  echo "  MCP SSE   →  http://localhost:8001/sse"
  echo "  Prometheus→  http://localhost:9090"
  echo ""
  echo "  kubectl context: kind-${CLUSTER_NAME}"
  echo "  namespace:       ${NAMESPACE}"
  echo ""
  echo "  Useful commands:"
  echo "    kubectl get pods -n ${NAMESPACE}"
  echo "    kubectl logs -f deploy/mcp-server -n ${NAMESPACE}"
  echo "    kubectl logs -f deploy/nlops-app  -n ${NAMESPACE}"
  echo ""
  echo "  To tear down:"
  echo "    kind delete cluster --name ${CLUSTER_NAME}"
  echo "═══════════════════════════════════════════════════════════"
}

# ── Main ───────────────────────────────────────────────────────────────────────
case "${1:-up}" in
  up)
    check_prereqs
    create_cluster
    build_image
    deploy_manifests
    wait_for_ready
    print_summary
    ;;
  build)
    build_image
    ;;
  deploy)
    deploy_manifests
    ;;
  down)
    info "Deleting cluster '${CLUSTER_NAME}'..."
    kind delete cluster --name "${CLUSTER_NAME}"
    ok "Cluster deleted"
    ;;
  status)
    kubectl get pods -n "${NAMESPACE}"
    ;;
  *)
    echo "Usage: $0 [up|build|deploy|down|status]"
    echo "  up      — full setup (default)"
    echo "  build   — rebuild + reload Docker image only"
    echo "  deploy  — re-apply k8s manifests only"
    echo "  down    — delete the cluster"
    echo "  status  — show pod status"
    exit 1
    ;;
esac
