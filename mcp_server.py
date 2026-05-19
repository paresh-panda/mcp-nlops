"""
mcp_server.py — MCP Server (SSE transport, port 8001)

Exposes K8s and Prometheus tools via the MCP protocol.
The LLM (Ollama) discovers and calls these tools through the MCP client.

Run: python mcp_server.py
"""

import os, statistics, json
from datetime import datetime, timedelta
import httpx
from fastmcp import FastMCP

# ── Config ────────────────────────────────────────────────────────────────────
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090")
K8S_NAMESPACE  = os.getenv("K8S_NAMESPACE",  "default")

mcp = FastMCP("k8s-mlops-ops", version="1.0.0")

# ── K8s client ────────────────────────────────────────────────────────────────
K8S_AVAILABLE = False
k8s_v1 = k8s_apps = None

try:
    from kubernetes import client as kc, config as kcfg
    kcfg.load_incluster_config()
    k8s_v1   = kc.CoreV1Api()
    k8s_apps = kc.AppsV1Api()
    K8S_AVAILABLE = True
    print(f"✓ K8s connected — namespace: {K8S_NAMESPACE}")
except Exception as e:
    print(f"✗ K8s unavailable: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# K8S TOOLS — each decorated with @mcp.tool() to join the MCP tool registry
# The MCP client will call list_tools() to discover these at runtime
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_cluster_summary() -> dict:
    """
    Return an overview of the entire cluster: total pods, phase breakdown,
    deployment count, service count, and a list of troubled pods
    (those with restarts, not Running, or not ready).
    Use this as the first call when the user asks about cluster health or status.
    """
    if not K8S_AVAILABLE:
        return {"error": "K8s not connected — check kubeconfig"}
    try:
        pods  = k8s_v1.list_namespaced_pod(K8S_NAMESPACE)
        deps  = k8s_apps.list_namespaced_deployment(K8S_NAMESPACE)
        svcs  = k8s_v1.list_namespaced_service(K8S_NAMESPACE)

        phases: dict[str, int] = {}
        troubled = []

        for p in pods.items:
            phase = p.status.phase or "Unknown"
            phases[phase] = phases.get(phase, 0) + 1
            cs_list  = p.status.container_statuses or []
            restarts = sum(cs.restart_count for cs in cs_list)
            not_ready = any(not cs.ready for cs in cs_list)
            if phase not in ("Running","Succeeded") or restarts > 0 or not_ready:
                troubled.append({
                    "name":     p.metadata.name,
                    "phase":    phase,
                    "restarts": restarts,
                    "ready":    f"{sum(cs.ready for cs in cs_list)}/{len(cs_list)}",
                })

        return {
            "namespace":        K8S_NAMESPACE,
            "total_pods":       len(pods.items),
            "phase_breakdown":  phases,
            "deployments":      len(deps.items),
            "services":         len(svcs.items),
            "troubled_pods":    troubled[:10],
        }
    except Exception as e:
        return {"error": str(e)}


@mcp.tool()
def list_pods() -> list[dict]:
    """
    List all pods in the namespace with per-container detail:
    phase, restart count, readiness, image, and age.
    Use when the user asks about specific pods, crashes, or restarts.
    """
    if not K8S_AVAILABLE:
        return [{"error": "K8s not connected"}]
    try:
        result = []
        for p in k8s_v1.list_namespaced_pod(K8S_NAMESPACE).items:
            cs_list = p.status.container_statuses or []
            delta   = datetime.utcnow() - p.metadata.creation_timestamp.replace(tzinfo=None) \
                      if p.metadata.creation_timestamp else timedelta(0)
            age     = f"{int(delta.total_seconds()//3600)}h{int((delta.total_seconds()%3600)//60)}m"
            result.append({
                "name":       p.metadata.name,
                "phase":      p.status.phase,
                "node":       p.spec.node_name,
                "age":        age,
                "restarts":   sum(cs.restart_count for cs in cs_list),
                "ready":      f"{sum(cs.ready for cs in cs_list)}/{len(cs_list)}",
                "containers": [
                    {
                        "name":     cs.name,
                        "ready":    cs.ready,
                        "restarts": cs.restart_count,
                        "image":    cs.image.split("/")[-1],
                        "state":    next(iter(cs.state.to_dict()), "?"),
                    }
                    for cs in cs_list
                ],
            })
        return result
    except Exception as e:
        return [{"error": str(e)}]


@mcp.tool()
def list_deployments() -> list[dict]:
    """
    List all deployments: desired vs ready vs available replicas, images,
    and condition statuses. Use when the user asks about scaling, rollouts,
    or replica mismatches.
    """
    if not K8S_AVAILABLE:
        return [{"error": "K8s not connected"}]
    try:
        result = []
        for d in k8s_apps.list_namespaced_deployment(K8S_NAMESPACE).items:
            conds = {c.type: c.status for c in (d.status.conditions or [])}
            result.append({
                "name":       d.metadata.name,
                "desired":    d.spec.replicas or 0,
                "ready":      d.status.ready_replicas or 0,
                "available":  d.status.available_replicas or 0,
                "images":     [c.image.split("/")[-1] for c in d.spec.template.spec.containers],
                "available_condition": conds.get("Available", "?"),
            })
        return result
    except Exception as e:
        return [{"error": str(e)}]


@mcp.tool()
def get_recent_events(limit: int = 20) -> list[dict]:
    """
    Fetch recent Kubernetes events (warnings and normal), sorted newest first.
    Use when diagnosing crashes, OOM kills, scheduling failures, or any
    unexplained pod behaviour.
    Args:
        limit: maximum number of events to return (default 20)
    """
    if not K8S_AVAILABLE:
        return [{"error": "K8s not connected"}]
    try:
        events = k8s_v1.list_namespaced_event(K8S_NAMESPACE)
        valid  = sorted(
            [e for e in events.items if e.last_timestamp],
            key=lambda e: e.last_timestamp.replace(tzinfo=None),
            reverse=True,
        )
        return [
            {
                "time":    str(e.last_timestamp)[:19],
                "type":    e.type,
                "reason":  e.reason,
                "object":  f"{e.involved_object.kind}/{e.involved_object.name}",
                "message": (e.message or "")[:200],
                "count":   e.count or 1,
            }
            for e in valid[:limit]
        ]
    except Exception as e:
        return [{"error": str(e)}]


@mcp.tool()
def get_pod_logs(pod_name: str, tail: int = 80) -> dict:
    """
    Fetch the most recent log lines from a pod (partial name match supported).
    Use when the user asks what a specific pod printed, why it crashed,
    or what error it threw.
    Args:
        pod_name: pod name or substring to match
        tail: number of log lines to return (default 80)
    """
    if not K8S_AVAILABLE:
        return {"error": "K8s not connected"}
    try:
        pods = k8s_v1.list_namespaced_pod(K8S_NAMESPACE)
        matched = [p for p in pods.items if pod_name.lower() in p.metadata.name.lower()]
        if not matched:
            return {"error": f"No pod matching '{pod_name}'"}
        p    = matched[0]
        logs = k8s_v1.read_namespaced_pod_log(
            name=p.metadata.name, namespace=K8S_NAMESPACE,
            tail_lines=tail, timestamps=True,
        )
        return {"pod": p.metadata.name, "logs": logs}
    except Exception as e:
        return {"error": str(e)}


# ─────────────────────────────────────────────────────────────────────────────
# PROMETHEUS TOOLS
# ─────────────────────────────────────────────────────────────────────────────

def _instant(q: str) -> float | None:
    try:
        r = httpx.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": q}, timeout=5)
        res = r.json()["data"]["result"]
        return float(res[0]["value"][1]) if res else None
    except:
        return None

def _range_vals(q: str, minutes: int = 30) -> list[float]:
    try:
        end, start = datetime.utcnow(), datetime.utcnow() - timedelta(minutes=minutes)
        r = httpx.get(f"{PROMETHEUS_URL}/api/v1/query_range", params={
            "query": q, "start": start.isoformat()+"Z",
            "end": end.isoformat()+"Z", "step": "30s",
        }, timeout=8)
        res = r.json()["data"]["result"]
        return [float(v[1]) for v in (res[0]["values"] if res else [])
                if v[1] not in ("NaN","+Inf","-Inf")]
    except:
        return []

def _first_hit(candidates: list[str]) -> float | None:
    for q in candidates:
        v = _instant(q)
        if v is not None:
            return v
    return None


@mcp.tool()
def get_model_metrics() -> dict:
    """
    Return ML model health metrics from Prometheus: drift score, accuracy,
    prediction rate (per second), inference latency p99, and drift trend
    over the last 30 minutes. Use when the user asks about model performance,
    data drift, or classifier health.
    """
    drift    = _first_hit(['model_drift_score','drift_score','sms_classifier_drift_score'])
    accuracy = _first_hit(['model_accuracy','classifier_accuracy','sms_classifier_accuracy'])
    pred_rate= _first_hit(['rate(model_predictions_total[2m])','rate(predictions_total[2m])'])
    latency  = _first_hit([
        'histogram_quantile(0.99,rate(model_request_duration_seconds_bucket[2m]))',
        'histogram_quantile(0.99,rate(inference_latency_seconds_bucket[2m]))',
    ])

    trend = None
    for q in ['model_drift_score','drift_score']:
        vals = _range_vals(q, 30)
        if len(vals) >= 4:
            trend = {
                "direction":  "increasing" if vals[-1] > vals[0]*1.05 else "stable",
                "mean_30m":   round(statistics.mean(vals), 4),
                "max_30m":    round(max(vals), 4),
            }
            break

    return {
        "drift_score":        round(drift, 4)    if drift    is not None else None,
        "accuracy":           round(accuracy, 4) if accuracy is not None else None,
        "predictions_per_sec":round(pred_rate,4) if pred_rate is not None else None,
        "latency_p99_ms":     round(latency*1000,1) if latency is not None else None,
        "drift_trend_30m":    trend,
    }


@mcp.tool()
def get_resource_metrics() -> dict:
    """
    Return cluster resource usage from Prometheus: CPU cores consumed,
    memory used (MB), total pod restarts, and count of not-ready pods.
    Use when the user asks about CPU, memory, OOM kills, or resource pressure.
    """
    ns = K8S_NAMESPACE
    return {
        "cpu_cores_used":  round(v, 3) if (v := _instant(f'sum(rate(container_cpu_usage_seconds_total{{namespace="{ns}",container!=""}}[2m]))')) is not None else None,
        "memory_used_mb":  round(v, 1) if (v := _instant(f'sum(container_memory_working_set_bytes{{namespace="{ns}",container!=""}}) / 1048576')) is not None else None,
        "total_restarts":  round(v, 0) if (v := _instant(f'sum(kube_pod_container_status_restarts_total{{namespace="{ns}"}})')) is not None else None,
        "pods_not_ready":  round(v, 0) if (v := _instant(f'count(kube_pod_status_ready{{namespace="{ns}",condition="false"}}) or vector(0)')) is not None else None,
    }


@mcp.tool()
def get_redis_info() -> dict:
    """
    Return Redis health metrics from Prometheus: stream length, pending
    consumer messages, connected clients, memory usage. Use when the user
    asks about the Redis stream, message queue, or consumer lag.
    """
    return {
        "stream_length":     round(v, 0) if (v := _instant('redis_stream_length')) is not None else None,
        "pending_messages":  round(v, 0) if (v := _instant('redis_stream_pending_total')) is not None else None,
        "connected_clients": round(v, 0) if (v := _instant('redis_connected_clients')) is not None else None,
        "memory_used_mb":    round(v, 1) if (v := _instant('redis_memory_used_bytes / 1048576')) is not None else None,
        "ops_per_sec":       round(v, 2) if (v := _instant('rate(redis_commands_processed_total[1m])')) is not None else None,
    }


@mcp.tool()
def get_anomalous_metrics(sigma: float = 2.0) -> list[dict]:
    """
    Scan all Prometheus metrics and return those deviating more than
    sigma standard deviations from their 30-minute mean. Use when the user
    asks about anomalies, spikes, sudden changes, or unusual metric behaviour.
    Args:
        sigma: sensitivity threshold (default 2.0 = ~95th percentile)
    """
    try:
        r = httpx.get(f"{PROMETHEUS_URL}/api/v1/label/__name__/values", timeout=5)
        names = r.json().get("data", [])
    except:
        return [{"error": "Prometheus unreachable"}]

    hits = []
    for name in names[:60]:
        vals = _range_vals(name, 30)
        if len(vals) < 8:
            continue
        mean   = statistics.mean(vals)
        stddev = statistics.stdev(vals)
        if stddev < 1e-6:
            continue
        score = abs((vals[-1] - mean) / stddev)
        if score >= sigma:
            hits.append({
                "metric":    name,
                "current":   round(vals[-1], 4),
                "mean":      round(mean, 4),
                "sigma":     round(score, 2),
                "direction": "spike" if vals[-1] > mean else "drop",
            })
    return sorted(hits, key=lambda x: x["sigma"], reverse=True)[:15]


# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("Starting MCP Server on http://localhost:8001")
    print(f"  Transport : SSE")
    print(f"  Prometheus: {PROMETHEUS_URL}")
    print(f"  K8s ns    : {K8S_NAMESPACE}  (available={K8S_AVAILABLE})")
    mcp.run(transport="sse", host="0.0.0.0", port=8001)
