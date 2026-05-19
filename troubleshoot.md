# Troubleshooting Log

---

## 1. Dependency conflict during Docker build

**Error**
```
ERROR: Cannot install pydantic==2.7.1 because mcp 1.0.0 requires pydantic>=2.8.0
```

**Cause**  
`requirements.txt` pinned `pydantic==2.7.1` but `mcp 1.0.0` requires `>=2.8.0`.

**Fix**  
Loosen all pins from `==` to `>=` and bump pydantic floor to `2.8.0`:
```
pydantic>=2.8.0
fastmcp>=0.4.1
mcp>=1.0.0
```

---

## 2. MCP server readiness probe timing out (SSE endpoint)

**Error**
```
Readiness probe failed: context deadline exceeded
```

**Cause**  
The readiness probe was doing `GET /sse` — an SSE endpoint that holds the connection open forever. The probe's 1-second timeout expired every time even though the server was healthy.

**Fix**  
Switch to a TCP socket probe which just checks the port is listening:
```yaml
readinessProbe:
  tcpSocket:
    port: 8001
  initialDelaySeconds: 5
  periodSeconds: 10
```

---

## 3. MCP server binding to 127.0.0.1 (not reachable from other pods)

**Error**
```
Readiness probe failed: dial tcp 10.244.x.x:8001: connect: connection refused
```

**Cause**  
FastMCP 3.x defaults to binding `127.0.0.1`. The installed version was `3.3.1` (far newer than the `0.4.1` pinned in requirements), and its default changed from `0.0.0.0`.

**Fix**  
Pass `host="0.0.0.0"` explicitly in `mcp_server.py`:
```python
mcp.run(transport="sse", host="0.0.0.0", port=8001)
```

---

## 4. K8s unavailable inside pod — `No configuration found`

**Error**
```
✗ K8s unavailable: Invalid kube-config file. No configuration found.
```

**Cause**  
`mcp_server.py` called `load_kube_config()` which looks for a `~/.kube/config` file. Inside a pod there is no such file — the credentials come from the ServiceAccount token mounted at `/var/run/secrets/kubernetes.io/serviceaccount`.

**Fix**  
Use `load_incluster_config()` in `mcp_server.py`:
```python
kcfg.load_incluster_config()
```
The pod already has the ServiceAccount, ClusterRole, and ClusterRoleBinding defined in `k8s/mcp-server.yaml`.

---

## 5. localhost ports not reachable (pods on worker nodes)

**Error**  
`http://localhost:8765`, `http://localhost:8001`, `http://localhost:9090` all refused connection.

**Cause**  
Kind's `extraPortMappings` only apply to the node they are declared on — the **control-plane** container. Pods were being scheduled on worker nodes where those port mappings don't exist.

**Fix**  
Add `nodeSelector` + `tolerations` to pin the pods to the control-plane node in all relevant manifests (`mcp-server.yaml`, `app.yaml`, `prometheus.yaml`):
```yaml
nodeSelector:
  node-role.kubernetes.io/control-plane: ""
tolerations:
  - key: node-role.kubernetes.io/control-plane
    operator: Exists
    effect: NoSchedule
```
Also fix `kind-config.yaml` to map the NodePort numbers (not the pod ports):
```yaml
extraPortMappings:
  - containerPort: 30765   # NodePort for nlops-app
    hostPort: 8765
  - containerPort: 30001   # NodePort for mcp-server
    hostPort: 8001
  - containerPort: 30090   # NodePort for prometheus
    hostPort: 9090
```
> **Note:** Changing `kind-config.yaml` requires `./setup.sh down && ./setup.sh up` — port mappings are baked in at cluster creation time.

To test immediately without recreating the cluster, hit the worker node IP directly:
```bash
kubectl get nodes -o wide   # find worker InternalIP
curl http://<worker-ip>:30765/api/health
```

---

## 6. Unhelpful error — `unhandled errors in a TaskGroup (1 sub-exception)`

**Error shown in UI**
```
MCP/Ollama error: unhandled errors in a TaskGroup (1 sub-exception)
```

**Cause**  
Ollama was not yet running (still pulling model or pod not ready). The `httpx` call inside an `anyio.TaskGroup` threw a `ConnectError`, which surfaces as the opaque TaskGroup message.

**Fix**  
Catch and translate the error in `app.py`:
```python
except Exception as e:
    msg = str(e)
    if "TaskGroup" in msg or "ConnectError" in msg or "ConnectionRefused" in msg.replace(" ",""):
        msg = "Ollama is not reachable. Check that the ollama pod is Running and the model has finished loading."
    yield f"data: {json.dumps({'type': 'error', 'message': msg})}\n\n"
```

Check Ollama status:
```bash
kubectl get pods -n nlops -l app=ollama
kubectl logs -n nlops -l app=ollama -c pull-model -f
curl http://localhost:8765/api/health   # "ollama":"ok" when ready
```

---

## 7. Ollama model pulled repeatedly on every pod restart

**Cause**  
The volume was `emptyDir: {}` — ephemeral, wiped on every pod restart. Each restart re-downloaded the 4.9 GB model.

**Fix**  
Replace `emptyDir` with a PersistentVolumeClaim, and add a skip-if-present check in the init container:
```yaml
# k8s/ollama.yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: ollama-data
  namespace: nlops
spec:
  accessModes: [ReadWriteOnce]
  resources:
    requests:
      storage: 10Gi
```
Init container script:
```sh
if ollama list 2>/dev/null | grep -q "llama3.1"; then
  echo "llama3.1 already present, skipping pull"
  exit 0
fi
# ... rest of pull logic
```
Also pin to a specific image tag instead of `latest` to avoid unexpected upgrades:
```yaml
image: ollama/ollama:0.6.8
```

---

## 8. Ollama init container stuck — `curl`/`wget` not available in image

**Error**  
Init container looped forever on the readiness check, never started pulling.

**Cause**  
The `ollama/ollama` image is barebones — no `curl`, no `wget`. Both commands silently failed (exit 1), so the `until` loop never exited.

**Fix**  
Use the `ollama` binary itself with `OLLAMA_HOST` to check server readiness:
```sh
until OLLAMA_HOST=http://localhost:11434 ollama list > /dev/null 2>&1; do
  sleep 2
done
```

**Check what's available in the image:**
```bash
kubectl exec -n nlops <ollama-pod> -c pull-model -- which curl   # not found
kubectl exec -n nlops <ollama-pod> -c pull-model -- which wget   # not found
kubectl exec -n nlops <ollama-pod> -c pull-model -- which ollama # /usr/bin/ollama ✓
```

---

## Quick-reference commands

```bash
# Full status
./setup.sh status

# Health check
curl -s http://localhost:8765/api/health | python3 -m json.tool

# Follow Ollama model pull
kubectl logs -n nlops -l app=ollama -c pull-model -f

# Tail app errors
kubectl logs -n nlops deploy/nlops-app --tail=50

# Tail MCP server
kubectl logs -n nlops deploy/mcp-server --tail=50

# Test a question end-to-end
curl -s -N -X POST http://localhost:8765/api/ask \
  -H "Content-Type: application/json" \
  -d '{"question":"how many pods are running"}'

# Nuke and restart
./setup.sh down && ./setup.sh up
```
